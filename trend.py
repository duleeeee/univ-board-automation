#!/usr/bin/env python3
"""교내 게시판 트렌드 조사 도구 (수집 → 분석 → AI 주제 분류).

대상 사이트 정보(도메인·게시판 URL·전화 국번 등)는 config.json / boards.txt 에서 읽는다 (README 참고).

사용 예:
    python trend.py collect  --boards boards.txt --cookies cookies.json --months 3
    python trend.py analyze  --labels ai_labels.txt          # labels 는 선택
    python trend.py export-titles                            # 다른 AI에 붙여넣을 제목 목록 생성
    python trend.py classify-claude                          # Claude API 로 자동 분류 (API 키 필요)

필요 패키지: pip install requests beautifulsoup4 pandas openpyxl  (+ classify-claude 사용 시 anthropic)
"""
import argparse
import html
import json
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup

from site_config import load_config, read_boards

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36'}
PHONE = re.compile(r'(?<!\d)(0\d{1,2})\s?[-).]\s?(\d{3,4})\s?[-.]\s?(\d{4})(?!\d)')
EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')

# ---- 사이트 설정 (configure()에서 config.json 값으로 채움)
SITE_NAME = ''
CSS = 'univ'                     # CMS 게시판 CSS 클래스 접두어
PORTAL_HOST = 'portal.example.ac.kr'
EMAIL_DOMAIN = 'example.ac.kr'
FOOTER_PHONES = set()            # 홈페이지 하단 대표번호
CAMPUS_PHONE = re.compile(r'^$')  # 교내 국번
CAMPUS_PREFIX = re.compile(r'^$')
EXTRA_STOPWORDS = set()


def configure(cfg):
    global SITE_NAME, CSS, PORTAL_HOST, EMAIL_DOMAIN, FOOTER_PHONES, CAMPUS_PHONE, CAMPUS_PREFIX, EXTRA_STOPWORDS
    SITE_NAME, CSS, PORTAL_HOST, EMAIL_DOMAIN = cfg['site_name'], cfg['css_prefix'], cfg['portal_host'], cfg['email_domain']
    FOOTER_PHONES = set(cfg['footer_phones'])
    prefixes = '|'.join(map(re.escape, cfg['campus_phone_prefixes']))
    CAMPUS_PHONE = re.compile(rf'^({prefixes})-') if prefixes else re.compile(r'(?!)')
    campuses = '|'.join(map(re.escape, cfg['campuses']))
    CAMPUS_PREFIX = re.compile(rf'^({campuses})\s*[|·]?\s*') if campuses else re.compile(r'(?!)')
    EXTRA_STOPWORDS = set(cfg['extra_stopwords'])

STUDENT_BOARDS = ('학생회', '원우회')
DEPT_SUFFIX = re.compile(r'(팀|센터|처|원|단|과|실|관|소|학부|대학|본부|위원회|부|국|회)(\(.+\))?$')
WORKERS = 4  # 동시 요청 수 (학교 서버 부담을 줄이려면 낮게 유지)


# ---------------------------------------------------------------- 공통 유틸
def log(*a):
    print(*a, flush=True)


def get(sess, url, tries=3):
    err = None
    for _ in range(tries):
        try:
            r = sess.get(url, timeout=30)
            r.encoding = 'utf-8'
            return r.text
        except requests.RequestException as e:
            err = e
            time.sleep(2)
    raise err


def pdate(s):
    m = re.search(r'(20\d\d)[.\-/](\d{1,2})[.\-/](\d{1,2})', s or '')
    return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def months_before(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
    m += 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, m, day)
        except ValueError:
            continue


MERGE_DAYS = 10  # 기간 첫 달·마지막 달이 이 일수 이하만 포함되면 이웃 달과 합쳐 집계


def month_buckets(start, end):
    """'YYYY-MM' → 집계월 라벨. 짧은 첫 달/마지막 달은 이웃 달과 합친다 (예: '2026-07~08')."""
    groups, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        groups.append([f'{y}-{m:02d}'])
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    first_days = (months_before(date(start.year, start.month, 1), -1) - start).days  # 시작일~월말 일수
    if len(groups) > 2 and first_days <= MERGE_DAYS:
        first = groups.pop(0)
        groups[0] = first + groups[0]
    if len(groups) > 2 and end.day <= MERGE_DAYS:
        last = groups.pop()
        groups[-1] = groups[-1] + last
    return {k: g[0] if len(g) == 1 else f'{g[0]}~{g[-1][5:]}' for g in groups for k in g}


def contacts(text):
    phones, emails = [], []
    for m in PHONE.finditer(text):
        p = f'{m[1]}-{m[2]}-{m[3]}'
        if p not in FOOTER_PHONES and p not in phones:
            phones.append(p)
    for e in EMAIL.findall(text):
        e = e.rstrip('.')
        if e not in emails:
            emails.append(e)
    return phones, emails


def title_key(t):
    """게시판 간 중복 게시 판별용: 공백과 [말머리] 제거."""
    return re.sub(r'\s|\[[^\]]*\]', '', t)


def portal_session(cookie_path):
    s = requests.Session()
    s.headers.update(UA)
    for c in json.loads(Path(cookie_path).read_text(encoding='utf-8')):
        s.cookies.set(c['name'], c['value'], domain=c['domain'], path=c.get('path', '/'))
    return s


# ---------------------------------------------------------------- 수집: 대학 CMS (Liferay)
def liferay_board(sess, n, name, url, start):
    first = get(sess, url)
    tm = re.search(r'location\.href = "([^"]*view_message[^"]*)" \+ "([^"]*)"', first)
    if not tm:
        raise RuntimeError('게시판 구조를 인식하지 못함 (CMS 게시판이 아님)')
    view_base = tm[1] + tm[2]
    pm = re.search(r'href="([^"]*_cur=)2(&amp;[^"]*)"', first)
    page_tmpl = html.unescape(pm[1]) + '{}' + html.unescape(pm[2]) if pm else None
    s = BeautifulSoup(first, 'html.parser')
    h = s.select_one(f'.{CSS}-list-body-item.header')
    hdr = [c.get_text(strip=True) for c in h.select(f'.{CSS}-list-body-item-col')] if h else []
    seen, posts, page, txt = set(), [], 1, first
    while True:
        s = BeautifulSoup(txt, 'html.parser')
        new_total, regular_dates = 0, []
        for it in s.select(f'.{CSS}-list-body-item'):
            if 'header' in it.get('class', []):
                continue
            a = it.select_one('a[onclick*=viewMessage]')
            if not a:
                continue
            cols = [c.get_text(' ', strip=True) for c in it.select(f'.{CSS}-list-body-item-col')]
            row = dict(zip(hdr, cols)) if len(hdr) == len(cols) else {}
            d = pdate(row.get('작성일') or ' '.join(cols))
            pinned = not (cols and cols[0].isdigit())  # 고정 공지는 번호 대신 '공지' 배지
            if not pinned and d:
                regular_dates.append(d)
            mid = re.search(r'viewMessage\((\d+)', a['onclick'])[1]
            if mid in seen:
                continue
            seen.add(mid)
            new_total += 1
            if d and d >= start:
                cat = a.select_one('.category')
                posts.append(dict(board_no=n, board=name, id=mid, title=(a.get('title') or a.get_text(' ', strip=True)).strip(),
                                  date=d.isoformat(), author=row.get('작성자', ''), views=row.get('조회수', ''),
                                  category=cat.get_text(strip=True) if cat else '', pinned=pinned, url=view_base + mid))
        # 일반 글 중 기간 내 글이 하나도 없으면 더 이전 페이지는 볼 필요 없음
        if not page_tmpl or not regular_dates or max(regular_dates) < start or new_total == 0 or page > 80:
            break
        page += 1
        txt = get(sess, page_tmpl.format(page))
    return posts


def liferay_detail(sess, p):
    s = BeautifulSoup(get(sess, p['url']), 'html.parser')
    v = s.select_one(f'.{CSS}-bbs-view') or s
    for x in v(['script', 'style']):
        x.decompose()
    text = v.get_text('\n', strip=True)
    st = max(text.find(p['title'][:15]), 0)
    en = text.find('\n목록\n', st)
    body = text[st: en if en > 0 else None]
    am = re.search(r'작성자\n(.+)', body)
    if am and not p['author'] and re.search(r'[가-힣]', am[1]):
        p['author'] = am[1].strip()
    p['phones'], p['emails'] = contacts(body)
    return p


# ---------------------------------------------------------------- 수집: 포털 (로그인 필요)
def portal_board(sess, n, name, url, start, today):
    code = url.rstrip('/').rsplit('/', 1)[1]
    base = html.unescape(get(sess, f'https://{PORTAL_HOST}/p/{code}'))
    if 'showLayerLogout' not in base:
        raise RuntimeError('포털 로그인 세션이 만료됨 → 브라우저에서 로그인 후 cookies.json 을 다시 내보내세요')
    bm = re.search(r'/p/' + code + r'\?b=(\d+)', base)  # 게시판마다 내부 번호(b)가 다름
    if not bm:
        raise RuntimeError('포털 게시판 번호(b)를 찾지 못함')
    label = BeautifulSoup(base, 'html.parser').select_one(f'li[onclick*="{code}"] a')
    board = f'포털 – {label.get_text(strip=True)}' if label else name
    posts, ln = {}, 1
    while ln <= 50:
        s = BeautifulSoup(get(sess, f'https://{PORTAL_HOST}/p/{code}?b={bm[1]}&ls=60&ln={ln}&dm=m'), 'html.parser')
        rows = s.select('tr[data-name=post_list]')
        if not rows:
            break
        dates = []
        for tr in rows:
            def g(c):
                td = tr.select_one(f'td.bc-s-{c}')
                return td.get_text(' ', strip=True) if td else ''
            raw = g('cre_dt')
            d = today if re.match(r'^\d\d:\d\d', raw) else pdate(raw)  # 오늘 글은 시각만 표시됨
            seq = g('post_seq')
            if seq.isdigit() and d:
                dates.append(d)
            if d and d >= start:
                span = tr.select_one('td.bc-s-title span[title]')
                u = urljoin(f'https://{PORTAL_HOST}', html.unescape(tr['data-url']))
                posts.setdefault(u.split('&p=')[-1], dict(
                    board_no=n, board=board, id=seq or u, title=(span['title'] if span else g('title')).strip(),
                    date=d.isoformat(), author=g('cre_user_dept_name'), views=g('visit_cnt'), category=g('etc7'),
                    pinned=not seq.isdigit(), url=u))
        if not dates or max(dates) < start:
            break
        ln += 1
    return list(posts.values())


def portal_detail(sess, p):
    s = BeautifulSoup(get(sess, p['url']), 'html.parser')
    for x in s(['script', 'style']):
        x.decompose()
    text = s.get_text('\n', strip=True)
    i = text.find('작성자 :')
    j = text.find('\nPrint\n', i)
    block = text[i: j if j > 0 else None] if i >= 0 else ''
    hm = re.match(r'작성자 :\n(.*?)\n작성일 :\n(.*?)\n', block, re.S)
    if hm:
        p['author'] = hm[1].split('\n')[0].strip()
        d = pdate(hm[2])
        if d:
            p['date'] = d.isoformat()
    p['phones'], p['emails'] = contacts(block)
    return p


def cmd_collect(a):
    end = date.fromisoformat(a.end) if a.end else date.today()
    start = date.fromisoformat(a.start) if a.start else months_before(end, a.months)
    log(f'수집 기간: {start} ~ {end}')
    pub = requests.Session()
    pub.headers.update(UA)
    portal = None
    only = {int(x) for x in a.only.split(',')} if a.only else None
    posts, status = [], []
    for n, name, url in read_boards(a.boards):
        if only and n not in only:
            continue
        try:
            if PORTAL_HOST in url:
                portal = portal or portal_session(a.cookies)
                ps = portal_board(portal, n, name, url, start, end)
                with ThreadPoolExecutor(WORKERS) as ex:
                    ps = list(ex.map(lambda p: portal_detail(portal, p), ps))
            else:
                ps = liferay_board(pub, n, name, url, start)
                with ThreadPoolExecutor(WORKERS) as ex:
                    ps = list(ex.map(lambda p: liferay_detail(pub, p), ps))
            ps = [p for p in ps if p['date'] <= end.isoformat()]
            posts += ps
            status.append(dict(board_no=n, board=ps[0]['board'] if ps else name, url=url, posts=len(ps), note=''))
            log(f'({n}) {name}: {len(ps)}건')
        except Exception as e:  # 한 게시판이 실패해도 나머지는 계속
            status.append(dict(board_no=n, board=name, url=url, posts=0, note=f'오류: {e}'))
            log(f'({n}) {name}: 오류 - {e}')
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'posts.json').write_text(json.dumps(dict(start=start.isoformat(), end=end.isoformat(), posts=posts, status=status),
                                               ensure_ascii=False, indent=1), encoding='utf-8')
    log(f'저장: {out / "posts.json"} (총 {len(posts)}건)')


# ---------------------------------------------------------------- 주제 분류 정의
KEYWORD_THEMES = [
    ('장학·등록금', r'장학|등록금|학자금|생활비|근로'),
    ('취업·채용·창업', r'채용|취업|인턴|직무|기업|창업|면접|일자리|커리어|진로|현장실습'),
    ('학사·수업·졸업', r'수강|학사|학위|졸업|논문|휴학|복학|성적|강의|교과|시험|청구|학기|수업|등록 안내|이수|심사'),
    ('비교과·프로그램 모집', r'모집|신청|참가|참여자|선발|프로그램|캠프|멘토|튜터|서포터즈'),
    ('행사·특강·세미나', r'특강|세미나|행사|포럼|설명회|워크숍|워크샵|콘서트|축제|전시|학술대회|강연|박람회|데이|Day'),
    ('공모전·대회', r'공모|경진|대회|챌린지|해커톤|콘테스트'),
    ('국제·교환·유학생', r'국제|교환|해외|유학|외국인|어학|글로벌|Global|visa|비자|TOPIK|international'),
    ('AI·SW·디지털', r'AI|인공지능|SW|소프트웨어|디지털|데이터|코딩|ChatGPT|생성형|AX|DX'),
    ('상담·심리·인권·안전', r'상담|심리|인권|성희롱|폭력|안전|건강|예방|자살|마음'),
    ('설문·조사', r'설문|조사|만족도'),
    ('입찰·행정', r'입찰|공고|규정|개정|시행|위원회|선거'),
]

AI_TOPICS = {
    'A': ('학사·수업·졸업', '수강신청, 강의·시험·성적, 학위논문·졸업, 입학 모집, 학사일정, 교직이수, 학생증'),
    'B': ('장학·등록금', '등록금 납부·추가등록, 교내외 장학금, 국가근로, 학자금 이자 지원, 학과도우미(봉사장학)'),
    'C': ('취업·진로', '채용설명회·박람회, 직무특강, 취업컨설팅, 인턴·청년인턴, 취업동아리, 외부기업 채용 홍보'),
    'D': ('교직원·조교 채용', '교원·직원·학사조교·TA·연구원 등 학교/부속기관이 사람을 뽑는 공고, 외부 학교 교사 채용'),
    'E': ('창업·산학·연구지원', '창업 프로그램, 기술사업화, 연구과제·지원사업 공모, 학술지 원고 모집'),
    'F': ('비교과·프로그램 모집', '학습·역량 프로그램, 서포터즈·멘토링·봉사단, 평생교육원 강좌, 도서관 참여 프로그램'),
    'G': ('행사·특강·학술대회', '학술대회·세미나·포럼, 교양 특강, 축제, 전시, 설명회'),
    'H': ('공모전·대회', '공모전, 경진대회, 해커톤, 콘테스트와 그 결과 발표'),
    'I': ('국제·교환·유학생', '교환학생, 어학연수, 해외 프로그램, 외국인 유학생 대상 공지'),
    'J': ('상담·인권·건강·안전', '심리상담·집단상담, 생명존중, 인권, 예방교육, 보건·헌혈, 보안 주의(사칭 메일 등)'),
    'L': ('시스템·시설·생활 안내', '서버 점검, 셔틀버스, 주차, 시설 휴무, 도서관 운영, 식당 등 생활 정보'),
    'M': ('행정·선거·병무', '학생회 선거·임원, 예비군, 포상, 규정, 학생회비 등 행정'),
    'N': ('설문·조사·투표', '설문조사, 실태조사, 수요조사, 선호도 투표'),
}

CLASSIFY_PROMPT = """당신은 대학 공지사항 분류 담당자입니다. 아래 대학교 게시글 제목을 하나씩 읽고, 글의 '주된 목적'에 맞는 주제 코드 1개를 붙이세요.

[주제 코드]
{codes}

[규칙]
- 단어가 아니라 의미로 판단합니다. 예: '데이터베이스 패치 작업 안내' → L (행사가 아님), '신규교원 공개채용 공고' → D, '2026-2학기 OO 프로그램 신청' → F (학기라는 단어 때문에 A로 분류하지 않음).
- 애매하면 독자가 이 글을 보고 '무엇을 해야 하는가'를 기준으로 가장 가까운 하나를 고릅니다.
- AI·인공지능·생성형 AI·AX 활용이 글의 핵심 내용이면 코드 뒤에 * 를 붙입니다. (기관명에 AI가 들어갔을 뿐이면 붙이지 않음)
- 설명 없이 한 줄에 하나씩 `번호 코드` 형식으로만 답합니다. 예: `12 F` 또는 `13 G*`
- 입력된 모든 번호에 빠짐없이 답합니다.

[제목 목록]
{titles}
"""


def topic_codes_text():
    return '\n'.join(f'{c}: {name} — {desc}' for c, (name, desc) in AI_TOPICS.items())


def unique_titles(posts):
    uniq = {}
    for p in posts:
        uniq.setdefault(title_key(p['title']), re.sub(r'\s+', ' ', p['title']).strip())
    return list(uniq.items())  # [(key, title)], 번호 = 인덱스


def parse_labels(text):
    labels = {}
    for m in re.finditer(r'(?m)(?:^|;)\s*(\d+)\s*[|:.\-]?\s*([A-NL])(\*?)', text):
        if m[2] in AI_TOPICS:
            labels[int(m[1])] = m[2] + m[3]
    return labels


def load_posts(out):
    path = Path(out) / 'posts.json'
    if not path.exists():
        sys.exit(f'{path} 가 없습니다. 먼저 collect 를 실행하세요.')
    return json.loads(path.read_text(encoding='utf-8'))


def cmd_export_titles(a):
    data = load_posts(a.out)
    items = unique_titles(data['posts'])
    titles = '\n'.join(f'{i}|{t}' for i, (_, t) in enumerate(items))
    out = Path(a.out)
    (out / 'ai_titles.txt').write_text(titles + '\n', encoding='utf-8')
    (out / 'ai_prompt_full.txt').write_text(CLASSIFY_PROMPT.format(codes=topic_codes_text(), titles=titles), encoding='utf-8')
    log(f'고유 제목 {len(items)}건 → {out / "ai_titles.txt"}')
    log(f'바로 붙여넣을 프롬프트 → {out / "ai_prompt_full.txt"}  (응답을 ai_labels.txt 로 저장 후 analyze --labels)')


def cmd_classify_claude(a):
    import anthropic  # pip install anthropic, 환경변수 ANTHROPIC_API_KEY 필요
    data = load_posts(a.out)
    items = unique_titles(data['posts'])
    client = anthropic.Anthropic()
    labels = {}
    for b in range(0, len(items), a.batch):
        chunk = [(i, t) for i, (_, t) in enumerate(items) if b <= i < b + a.batch]
        for attempt in range(2):
            todo = [(i, t) for i, t in chunk if i not in labels]
            if not todo:
                break
            prompt = CLASSIFY_PROMPT.format(codes=topic_codes_text(), titles='\n'.join(f'{i}|{t}' for i, t in todo))
            resp = client.beta.messages.create(
                model=a.model,
                max_tokens=4000,
                output_config={'effort': 'low'},
                betas=['server-side-fallback-2026-07-01'],
                fallbacks='default',  # 안전 분류기가 거절하면 서버가 대체 모델로 재시도
                messages=[{'role': 'user', 'content': prompt}],
            )
            if resp.stop_reason == 'refusal':
                log(f'  {b}번대 배치 거절됨 - 건너뜀')
                break
            text = ''.join(blk.text for blk in resp.content if blk.type == 'text')
            got = {k: v for k, v in parse_labels(text).items() if any(k == i for i, _ in todo)}
            labels.update(got)
        log(f'  {min(b + a.batch, len(items))}/{len(items)} 분류 완료')
    missing = [i for i in range(len(items)) if i not in labels]
    path = Path(a.out) / 'ai_labels.txt'
    path.write_text('\n'.join(f'{i} {c}' for i, c in sorted(labels.items())) + '\n', encoding='utf-8')
    log(f'저장: {path} (누락 {len(missing)}건{": " + str(missing[:20]) if missing else ""})')


# ---------------------------------------------------------------- 분석
def dept_of(p):
    a = (p.get('author') or '').strip()
    student = any(k in p['board'] for k in STUDENT_BOARDS)
    personal = bool(re.fullmatch(r'[가-힣]{2,4}', a)) and not DEPT_SUFFIX.search(a)
    p['person'] = a if personal and not student else ''
    if a and not student and not personal and re.search(r'[가-힣]', a):
        return a
    m = re.match(r'\s*[\[【(]([^\]】)]{2,40})[\]】)]', p['title'])
    if m and not student and DEPT_SUFFIX.search(m[1].strip()) and not re.search(r'\d{4}|모집|안내|공지|마감|연장|필독|중요', m[1]):
        return CAMPUS_PREFIX.sub('', m[1].strip())
    owner = re.split(r'\s+[–-]\s+|\s*\(', p['board'])[0].strip()
    return f'{owner} 학생자치기구' if student else f'{owner} (게시판 운영부서)'


def channel(board):
    if board.startswith('포털'):
        return '포털'
    if '대학원' in board:
        return '대학원'
    return '대학 일반공지' if board == '대학 일반 공지' else '부속기관'


def autosize(writer):
    for ws in writer.book.worksheets:
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = min(60, max(len(str(c.value or '')) for c in col[:200]) * 1.6 + 2)
        ws.freeze_panes = 'A2'


def cmd_analyze(a):
    data = load_posts(a.out)
    posts, status = data['posts'], data['status']
    bucket = month_buckets(date.fromisoformat(data['start']), date.fromisoformat(data['end']))
    for p in posts:
        p['dept'] = dept_of(p)
        p['themes'] = [n for n, pat in KEYWORD_THEMES if re.search(pat, p['title'], re.I)] or ['기타']
        p['campus_phones'] = [x for x in p.get('phones', []) if CAMPUS_PHONE.match(x)]
        p['campus_emails'] = [e for e in p.get('emails', []) if e.lower().endswith(EMAIL_DOMAIN.lower())]
        p['month'] = bucket.get(p['date'][:7], p['date'][:7])

    labels = {}
    if a.labels:
        items = unique_titles(posts)
        raw = parse_labels(Path(a.labels).read_text(encoding='utf-8'))
        by_key = {k: raw[i] for i, (k, _) in enumerate(items) if i in raw}
        log(f'AI 라벨 {len(by_key)}/{len(items)}건 적용')
        for p in posts:
            c = by_key.get(title_key(p['title']))
            p['ai'] = AI_TOPICS[c[0]][0] if c else ''
            p['ai_flag'] = 'Y' if c and c.endswith('*') else ''
        labels = by_key

    df = pd.DataFrame([{
        '게시판번호': p['board_no'], '게시판': p['board'], '작성일': p['date'], '집계월': p['month'], '제목': p['title'], '분류': p.get('category', ''),
        '작성자/작성부서(원문)': p.get('author', ''), '부서(정리)': p['dept'], '게시 담당자': p['person'],
        '교내 전화': ', '.join(p['campus_phones']), '교내 이메일': ', '.join(p['campus_emails']),
        '키워드 주제': ', '.join(p['themes']), 'AI 주제': p.get('ai', ''), 'AI 관련 글': p.get('ai_flag', ''),
        '조회수': p.get('views', ''), '상단고정': 'Y' if p.get('pinned') else '', 'URL': p['url']} for p in posts])
    if not df.empty:
        df = df.sort_values(['게시판번호', '작성일'], ascending=[True, False])

    by_board = defaultdict(list)
    for p in posts:
        by_board[p['board_no']].append(p)
    summary, contact = [], []
    for s in status:
        ps = by_board.get(s['board_no'], [])
        depts = Counter(p['dept'] for p in ps)
        with_contact = sum(1 for p in ps if p['campus_phones'] or p['campus_emails'])
        summary.append({'게시판번호': s['board_no'], '게시판': s['board'], '게시물 수': len(ps), '부서 수': len(depts),
                        '주요 부서(Top3)': ', '.join(f'{k}({v})' for k, v in depts.most_common(3)),
                        '연락처 기재율': f'{with_contact / len(ps) * 100:.0f}%' if ps else '-', '비고': s.get('note', ''), 'URL': s['url']})
        agg = defaultdict(lambda: [Counter(), Counter(), 0, Counter()])
        for p in ps:
            g = agg[p['dept']]
            g[0].update(p['campus_phones']); g[1].update(p['campus_emails']); g[2] += 1
            if p['person']:
                g[3][p['person']] += 1
        for k, (ph, em, cnt, pe) in sorted(agg.items(), key=lambda x: -x[1][2]):
            contact.append({'게시판번호': s['board_no'], '게시판': s['board'], '부서': k, '게시물 수': cnt,
                            '게시 담당자(목록 표기)': ', '.join(pe), '교내 전화(빈도순)': ', '.join(x for x, _ in ph.most_common(5)),
                            '교내 이메일(빈도순)': ', '.join(x for x, _ in em.most_common(5))})

    n = max(len(posts), 1)
    months = sorted({p['month'] for p in posts})
    theme_cnt = Counter(t for p in posts for t in p['themes'])
    theme_month = defaultdict(Counter)
    for p in posts:
        for t in p['themes']:
            theme_month[t][p['month']] += 1
    kw_df = pd.DataFrame([{'주제': t, '건수': c, '비율': f'{c / n * 100:.1f}%', **{m: theme_month[t][m] for m in months}}
                          for t, c in theme_cnt.most_common()])
    stop = set('안내 신청 모집 관련 대한 및 의 공지 위한 학년도 학기 참여 개최 실시 변경 일정 결과 운영 제출 연장 공고 대상 프로그램 학생 재학생 학부생 대학원생 공지사항 알림 기간'.split()) | EXTRA_STOPWORDS
    words = Counter(w for p in posts for w in re.findall(r'[A-Za-z]{2,}|[가-힣]{2,}', re.sub(r'\[[^\]]*\]', ' ', p['title']))
                    if w not in stop and not w.endswith(('안내', '신청')) and not w.startswith('20'))
    views = []
    for p in posts:
        try:
            views.append((int(str(p.get('views', '')).replace(',', '')), p['board'], p['title']))
        except ValueError:
            pass
    sheets = {
        '1_게시판별 요약': pd.DataFrame(summary),
        '2_게시판별 부서·연락처': pd.DataFrame(contact),
        '3_키워드 주제': kw_df,
        '4_키워드 빈도': pd.DataFrame(words.most_common(50), columns=['키워드', '빈도']),
        '5_부서별 게시 수': pd.DataFrame(Counter(p['dept'] for p in posts).most_common(40), columns=['부서', '게시물 수']),
        '6_월별·채널별': pd.crosstab(df['집계월'], df['게시판'].map(channel)).reset_index() if not df.empty else pd.DataFrame(),
        '7_조회수 Top15': pd.DataFrame(sorted(views, reverse=True)[:15], columns=['조회수', '게시판', '제목']),
    }
    if labels:
        ai_cnt = Counter(p['ai'] for p in posts if p.get('ai'))
        ai_month = pd.crosstab(df['AI 주제'], df['집계월'])
        ai_month['합계'] = ai_month.sum(axis=1)
        sheets['8_AI 주제'] = pd.DataFrame([{'AI 주제': t, '건수': c, '비율': f'{c / n * 100:.1f}%'} for t, c in ai_cnt.most_common()])
        sheets['9_AI 주제 월별'] = ai_month.sort_values('합계', ascending=False).reset_index()
    sheets['10_전체 게시물'] = df

    out = Path(a.out)
    xlsx = out / '교내_게시물_트렌드_조사_결과.xlsx'
    with pd.ExcelWriter(xlsx, engine='openpyxl') as w:
        for name, sdf in sheets.items():
            sdf.to_excel(w, sheet_name=name, index=False)
        autosize(w)

    uniq = len({title_key(p['title']) for p in posts})
    lines = [f'# 교내 게시물 트렌드 조사 요약 (자동 생성 {datetime.now():%Y-%m-%d %H:%M})', '',
             f'- 기간: {data["start"]} ~ {data["end"]}', f'- 게시물: {len(posts)}건 (중복 제거 약 {uniq}건)',
             f'- 월별 (첫·마지막 달이 {MERGE_DAYS}일 이하면 이웃 달과 합산): ' + ', '.join(f'{m} {c}건' for m, c in sorted(Counter(p["month"] for p in posts).items())), '',
             '## 게시판별', '', '| # | 게시판 | 게시물 | 주요 부서 | 연락처 기재율 | 비고 |', '|---|---|---:|---|---:|---|']
    lines += [f'| {r["게시판번호"]} | {r["게시판"]} | {r["게시물 수"]} | {r["주요 부서(Top3)"]} | {r["연락처 기재율"]} | {r["비고"]} |' for r in summary]
    lines += ['', '## 키워드 주제 (복수 태그, 과대집계 가능)', '', '| 주제 | 건수 | 비율 |', '|---|---:|---:|']
    lines += [f'| {t} | {c} | {c / n * 100:.1f}% |' for t, c in theme_cnt.most_common()]
    if labels:
        lines += ['', '## AI 주제 (대표 주제 1개)', '', '| 주제 | 건수 | 비율 |', '|---|---:|---:|']
        lines += [f'| {t} | {c} | {c / n * 100:.1f}% |' for t, c in Counter(p['ai'] for p in posts if p.get('ai')).most_common()]
        lines.append(f'\n- AI 관련 글: {sum(1 for p in posts if p.get("ai_flag"))}건')
    lines += ['', '## 상위 키워드', '', ', '.join(f'{w}({c})' for w, c in words.most_common(30))]
    (out / '요약.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    log(f'저장: {xlsx}')
    log(f'저장: {out / "요약.md"}')


# ---------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser(description='교내 게시판 트렌드 조사')
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('collect', help='게시판 수집')
    c.add_argument('--boards', default=None, help='게시판 목록 (기본 boards.txt)')
    c.add_argument('--cookies', default='cookies.json', help='포털 로그인 쿠키 (브라우저 확장으로 내보낸 JSON)')
    c.add_argument('--months', type=int, default=3, help='종료일로부터 몇 개월 전까지 (기본 3)')
    c.add_argument('--start', help='시작일 YYYY-MM-DD (지정 시 --months 무시)')
    c.add_argument('--end', help='종료일 YYYY-MM-DD (기본 오늘)')
    c.add_argument('--only', help='일부 게시판 번호만 (예: 1,2,43)')
    for name, h in [('analyze', '엑셀·요약 생성'), ('export-titles', '다른 AI용 제목 목록·프롬프트 생성'),
                    ('classify-claude', 'Claude API로 주제 분류')]:
        s = sub.add_parser(name, help=h)
        if name == 'analyze':
            s.add_argument('--labels', help='AI 분류 결과 파일 (번호 코드 형식)')
        if name == 'classify-claude':
            s.add_argument('--model', default='claude-opus-5-5')
            s.add_argument('--batch', type=int, default=100)
    for s in sub.choices.values():
        s.add_argument('--out', default='output', help='결과 폴더 (기본 output)')
        s.add_argument('--config', default=None, help='사이트 설정 파일 (기본 config.json)')
    a = ap.parse_args()
    configure(load_config(a.config))
    {'collect': cmd_collect, 'analyze': cmd_analyze, 'export-titles': cmd_export_titles,
     'classify-claude': cmd_classify_claude}[a.cmd](a)


if __name__ == '__main__':
    main()

"""
교내 게시판 월간 점검 크롤러: 지난달 게시물을 모아 본문의 개인정보(주민번호·학번·휴대전화 등)와
이미지 포함 여부를 표시한 CSV를 만든다 (저작권·개인정보 월간 검토용).

대상 사이트 정보는 config.json / boards.txt 에서 읽는다 (README 참고).
cookies.json 은 브라우저에서 내보낸 포털 SSO 쿠키이며, 로그인이 필요한 포털 게시판에만 쓰인다.
"""
import argparse
import csv
import html
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from site_config import load_config, read_boards

# ─── Windows 콘솔 UTF-8 출력 설정 ────────────────────────────────────
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    sys.stdout = io.TextIOWrapper(
        sys.stdout.buffer, encoding="utf-8",
        errors="replace", line_buffering=True
    )

# ─── 설정 ───────────────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

MAX_PAGES = 30          # 최대 페이지 수 (무한 루프 방지)
REQUEST_DELAY = 0.3     # 요청 간 대기 시간 (초)
REQUEST_TIMEOUT = 15    # 요청 타임아웃 (초)
MAX_RETRIES = 3         # 일시적 오류(429/5xx/연결 오류) 재시도 횟수

# ─── 사이트 설정 (main()에서 config.json 값으로 채움) ──────────────────
SITE_NAME = ""
CSS = ""                # CMS 게시판 CSS 클래스 접두어
BBS_PORTLET_ID = ""     # Liferay BBS 포틀릿 ID ({접두어}_bbs_web_BbsPortlet)
PORTAL_HOST = ""        # eXPortal (SSO 로그인 필요)
PORTAL_DEFAULT_PAGE_SIZE = "20"


def configure(cfg: dict):
    global SITE_NAME, CSS, BBS_PORTLET_ID, PORTAL_HOST
    SITE_NAME = cfg["site_name"]
    CSS = cfg["css_prefix"]
    BBS_PORTLET_ID = f"{CSS}_bbs_web_BbsPortlet"
    PORTAL_HOST = cfg["portal_host"]
    ICON_PATTERNS.append(f"{CSS}_bbs-web/images")


# ─── 데이터 모델 ─────────────────────────────────────────────────────
@dataclass
class Post:
    source_url: str
    number: str
    title: str
    category: str
    author: str
    date: str
    views: str
    detail_url: str
    has_image: bool = False
    image_urls: list = field(default_factory=list)
    has_pii: bool = False
    pii_level: str = ""           # 상 / 중 / 참고 / ""
    pii_details: list = field(default_factory=list)
    analysis_status: str = "미분석"


@dataclass
class FetchResult:
    soup: Optional[BeautifulSoup]
    error: str = ""  # 빈 문자열이면 성공


# ─── 날짜 유틸리티 ───────────────────────────────────────────────────
def previous_month(now: datetime) -> tuple[int, int]:
    """지난달의 (year, month) - 1월이면 전년도 12월"""
    last_day_of_prev = now.replace(day=1) - timedelta(days=1)
    return last_day_of_prev.year, last_day_of_prev.month


# 기본값은 지난달. main()에서 --month 옵션으로 덮어쓸 수 있음
TARGET_YEAR, TARGET_MONTH = previous_month(datetime.now())

DATE_RE = re.compile(r'(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})')


def parse_date(text: str):
    """텍스트에서 YYYY.MM.DD 형식의 날짜를 추출하여 (year, month, day) 반환"""
    m = DATE_RE.search(text)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3))
    return None


def normalize_date(text: str) -> str:
    """날짜를 YYYY.MM.DD 형식으로 통일 (파싱 실패 시 빈 문자열)"""
    d = parse_date(text)
    return f"{d[0]}.{d[1]:02d}.{d[2]:02d}" if d else ""


def compare_to_target(date_str: str) -> Optional[int]:
    """대상 월 대비 위치: -1(과거), 0(대상 월), 1(이후), None(파싱 실패)"""
    d = parse_date(date_str)
    if not d:
        return None
    ym, target = (d[0], d[1]), (TARGET_YEAR, TARGET_MONTH)
    return (ym > target) - (ym < target)


def find_date_in_cols(cols) -> str:
    """게시물 행의 컬럼들 중 날짜 컬럼을 찾아 반환 (제목 컬럼은 제외)"""
    for col in cols:
        if 'item-title' in col.get('class', []):
            continue  # 제목에 포함된 날짜를 작성일로 오인하지 않도록
        date = normalize_date(col.get_text(strip=True))
        if date:
            return date
    return ""


# ─── 페이지 순회 종료 조건 ───────────────────────────────────────────
class StopCondition:
    """
    목록 페이지 순회 종료 판단 (고정 공지는 판단에서 제외).
    - 대상 월 글도, 대상 월 이후(최신) 글도 없는 페이지가 연속 2회 -> 종료
      (최신 글만 있는 앞쪽 페이지는 계속 탐색, 끌어올리기 대응으로 1회는 허용)
    - 이전 페이지들과 같은 글만 나오면(마지막 페이지 반복 응답) -> 종료
    """

    def __init__(self):
        self.no_target_streak = 0
        self.seen_urls = set()

    def update(self, page_urls: list[str], target_count: int, newer_count: int) -> Optional[str]:
        new_urls = set(page_urls) - self.seen_urls
        self.seen_urls.update(page_urls)
        if page_urls and not new_urls:
            return "새 게시물 없음(같은 페이지 반복)"

        if target_count == 0 and newer_count == 0:
            self.no_target_streak += 1
            if self.no_target_streak >= 2:
                return "연속 2페이지 대상 월 게시물 없음"
        else:
            self.no_target_streak = 0
        return None


# ─── 개인정보(PII) 탐지 ──────────────────────────────────────────────
# 주민등록번호
PII_RRN = re.compile(r'(?<!\d)\d{6}\s*-\s*[1-4]\d{6}(?!\d)')

# 학번/교번: 8자리 연속 숫자 (날짜 형태는 제외)
PII_STUDENT_ID = re.compile(r'(?<!\d)\d{8}(?!\d)')
DATE_LIKE_ID = re.compile(r'20[2-3]\d(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$')

# 휴대전화 번호 (사무실 대표번호는 공개 정보이므로 제외)
PII_MOBILE = re.compile(r'(?<!\d)01[016789][-.\s]?\d{3,4}[-.\s]?\d{4}(?!\d)')

# 이메일 (교직원 연락처가 대부분이므로 참고용)
PII_EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
PII_URL = re.compile(r'(?:https?://|www\.)\S+|\S+\?\S*=\S*')

# 학과/전공/학부 명칭
PII_DEPT = re.compile(r'[가-힣]{2,10}(?:학과|전공|학부)')
DEPT_EXCLUDE = {'대학과정', '입학과정', '졸업과정', '교육과정', '세부전공', '복수전공', '부전공', '연계전공'}

# 이름 + 학번 병기: 홍길동(32190000), 홍길동 (32190000)
PII_NAME_WITH_ID = re.compile(r'([가-힣]{2,4})\s*\(\s*\d{6,10}\s*\)')

# ○○○ 학생 (일반 명사가 많이 걸리므로 참고용)
PII_NAME_STUDENT = re.compile(r'([가-힣]{2,4})\s*학생')
NAME_STOPWORDS = {
    '모든', '전체', '해당', '재학', '휴학', '졸업', '신입', '편입', '대학원', '우수',
    '장학', '외국인', '참여', '신청', '대상', '일반', '학부', '본교', '타교', '선발',
    '지원', '수강', '교환', '유학', '희망', '등록', '합격', '대학',
}  # 학교명은 config.json 의 extra_stopwords 로 추가

PII_ALERT_LEVELS = ("상", "중")  # 이 위험도일 때 has_pii=True


def mask(value: str, keep_head: int = 4, keep_tail: int = 0) -> str:
    """출력/CSV에 개인정보 원문이 다시 퍼지지 않도록 마스킹"""
    digits_only = re.sub(r'\D', '', value)
    hidden = len(digits_only) - keep_head - keep_tail
    if hidden <= 0:
        return "*" * len(digits_only)
    return digits_only[:keep_head] + "*" * hidden + (digits_only[-keep_tail:] if keep_tail else "")


def mask_name(name: str) -> str:
    return name[0] + "*" * (len(name) - 1) if len(name) > 1 else "*"


def detect_pii(text: str) -> tuple[str, list[str]]:
    """
    텍스트에서 개인정보를 탐지하여 (위험도, 상세목록) 반환.
      상  : 주민등록번호, 이름+학번 병기, 학번+학과명 동시 노출
      중  : 학번 단독, 휴대전화 번호
      참고: 학과명, ○○ 학생, 이메일 (단독으로는 개인정보로 판정하지 않음)
    """
    high, mid, ref = [], [], []

    rrns = set(PII_RRN.findall(text))
    if rrns:
        high.append(f"주민등록번호 의심 {len(rrns)}건")

    names_with_id = set(PII_NAME_WITH_ID.findall(text))
    if names_with_id:
        high.append(f"이름+학번: {', '.join(sorted(mask_name(n) for n in names_with_id))}")

    # 직원 이메일(예: 12345678@example.ac.kr)·링크 주소의 숫자를 학번으로 오인하지 않도록 제거 후 탐지
    text_wo_addr = PII_URL.sub(" ", PII_EMAIL.sub(" ", text))
    ids = {s for s in PII_STUDENT_ID.findall(text_wo_addr) if not DATE_LIKE_ID.match(s)}
    depts = {d for d in PII_DEPT.findall(text) if d not in DEPT_EXCLUDE}
    if ids:
        masked_ids = ', '.join(sorted(mask(s) for s in ids))
        if depts:
            high.append(f"학번+학과 동시 노출: {masked_ids}")
        else:
            mid.append(f"학번/교번: {masked_ids}")

    mobiles = set(PII_MOBILE.findall(text))
    if mobiles:
        mid.append(f"휴대전화: {', '.join(sorted(mask(m, 3, 4) for m in mobiles))}")

    if depts:
        ref.append(f"학과/전공: {', '.join(sorted(depts))}")

    student_names = {n for n in PII_NAME_STUDENT.findall(text) if n not in NAME_STOPWORDS}
    if student_names:
        ref.append(f"○○ 학생: {', '.join(sorted(mask_name(n) for n in student_names))}")

    emails = set(PII_EMAIL.findall(text))
    if emails:
        ref.append(f"이메일 {len(emails)}건")

    level = "상" if high else "중" if mid else "참고" if ref else ""
    details = [f"[상] {d}" for d in high] + [f"[중] {d}" for d in mid] + [f"[참고] {d}" for d in ref]
    return level, details


# ─── 이미지 탐지 ─────────────────────────────────────────────────────
ICON_PATTERNS = [
    "ico_file", "ico_", "icon", "btn_", "bullet_",
    "clay/icons", "spacer.gif",  # + "{접두어}_bbs-web/images" (configure()에서 추가)
]
IMG_EXT_RE = re.compile(r'\.(?:jpe?g|png|gif|bmp|webp)(?![a-z0-9])', re.IGNORECASE)
MIN_IMAGE_SIZE = 30  # px, 이보다 작으면 아이콘으로 간주


def is_tiny_image(img) -> bool:
    for attr in ("width", "height"):
        m = re.match(r'\s*(\d+)', img.get(attr, "") or "")
        if m and int(m.group(1)) < MIN_IMAGE_SIZE:
            return True
    return False


def extract_images(content, attach_area, page_url: str) -> list[str]:
    """본문 <img> 및 첨부파일 링크(주소 또는 파일명)에서 이미지 URL 수집"""
    image_urls = []

    def add(url: str):
        if url not in image_urls:
            image_urls.append(url)

    for img in content.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        if not src or any(pat in src.lower() for pat in ICON_PATTERNS) or is_tiny_image(img):
            continue
        if src.startswith("data:"):
            add("[본문 내장 이미지(data URI)]")
        else:
            add(urljoin(page_url, src))

    # 첨부파일: 다운로드 URL에 확장자가 없는 경우가 많아 링크 텍스트(파일명)도 확인
    for a in attach_area.find_all("a", href=True):
        href = a["href"]
        if href.lower().startswith("javascript:"):
            continue
        if IMG_EXT_RE.search(urlparse(href).path) or IMG_EXT_RE.search(a.get_text(strip=True)):
            add(urljoin(page_url, href))

    return image_urls


def apply_analysis(post: Post, content, attach_area):
    """본문/첨부 영역으로 PII와 이미지를 분석해 post에 기록"""
    post.pii_level, post.pii_details = detect_pii(content.get_text(separator=" "))
    post.has_pii = post.pii_level in PII_ALERT_LEVELS
    post.image_urls = extract_images(content, attach_area, post.detail_url)
    post.has_image = bool(post.image_urls)
    post.analysis_status = "성공"


# ─── 세션 관리 ───────────────────────────────────────────────────────

def load_cookies(session: requests.Session, cookies_path: str) -> int:
    """
    cookies.json 로드. 쿠키는 export된 domain/path 범위로만 설정해서
    포털 SSO 쿠키가 다른 사이트(특히 http://)로 전송되지 않도록 함.
    """
    with open(cookies_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    # {"name": "value"} 형식도 허용 (이 경우 포털 도메인 전용으로 설정)
    if isinstance(data, dict):
        data = [{"name": k, "value": v} for k, v in data.items()]

    for c in data:
        session.cookies.set(
            c["name"], c["value"],
            domain=c.get("domain") or PORTAL_HOST,
            path=c.get("path") or "/",
            secure=bool(c.get("secure", False)),
        )
    return len(data)


def create_session() -> requests.Session:
    """세션 생성 (재시도 설정) + cookies.json 로드"""
    session = requests.Session()
    session.headers.update(HEADERS)

    retry = Retry(
        total=MAX_RETRIES,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    cookies_path = os.path.join(SCRIPT_DIR, "cookies.json")
    if os.path.exists(cookies_path):
        try:
            count = load_cookies(session, cookies_path)
            print(f"  [세션] cookies.json 로드 완료 (쿠키 {count}개)")
        except Exception as e:
            print(f"  [경고] cookies.json 로드 실패: {e}")
    else:
        print(f"  [세션] cookies.json 없음 (경로: {cookies_path})")
        print(f"         SSO 페이지({PORTAL_HOST})는 접근이 거부될 수 있습니다.")

    return session


def is_login_page(soup: BeautifulSoup) -> bool:
    """SSO 로그인 페이지로 돌려보내졌는지 (쿠키 없음/만료)"""
    return soup.select_one('input[type="password"]') is not None


def fetch_page(session: requests.Session, url: str, params=None, referer=None) -> FetchResult:
    """URL 요청 후 BeautifulSoup 반환. 실패 시 사유를 error에 담음"""
    headers = {"Referer": referer} if referer else {}
    try:
        resp = session.get(url, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as e:
        return FetchResult(None, f"요청 오류({type(e).__name__})")

    if resp.status_code != 200:
        return FetchResult(None, f"HTTP {resp.status_code}")

    soup = BeautifulSoup(resp.text, "html.parser")
    if urlparse(url).netloc == PORTAL_HOST and is_login_page(soup):
        return FetchResult(None, "로그인 필요(cookies.json 없음/만료)")
    return FetchResult(soup)


# ─── Liferay BBS 파서 ────────────────────────────────────────────────

def build_liferay_detail_url(base_url: str, title_link) -> str:
    """onclick의 viewMessage(id) 또는 href로 상세 페이지 URL 생성"""
    pid = BBS_PORTLET_ID
    msg_match = re.search(r"viewMessage\((\d+)", title_link.get("onclick", ""))
    if msg_match:
        return (
            f"{base_url}?p_p_id={pid}"
            f"&p_p_lifecycle=0&p_p_state=normal&p_p_mode=view"
            f"&_{pid}_action=view_message"
            f"&_{pid}_bbsMessageId={msg_match.group(1)}"  # 사이트 JS(viewMessage)와 동일한 파라미터명
        )
    href = title_link.get("href", "").strip()
    if not href or href == "#" or href.lower().startswith("javascript:"):
        return ""
    return urljoin(base_url, href)


def crawl_liferay_bbs(session: requests.Session, base_url: str) -> tuple[list[Post], str]:
    """
    Liferay BBS 포틀릿({접두어}_bbs_web_BbsPortlet) 구조의 게시판을 크롤링.
    대상 월(TARGET_YEAR/TARGET_MONTH)에 해당하는 게시물만 수집.
    반환: (게시물 목록, 게시판 접근 오류 사유)
    """
    pid = BBS_PORTLET_ID
    posts = []
    collected_keys = set()  # 고정 공지/끌어올리기로 인한 중복 방지
    stop = StopCondition()

    for page_num in range(1, MAX_PAGES + 1):
        params = {
            "p_p_id": pid,
            "p_p_lifecycle": "0",
            "p_p_state": "normal",
            "p_p_mode": "view",
            f"_{pid}_cur": str(page_num),
            f"_{pid}_action": "view",
            f"_{pid}_orderBy": "createDate",
        }

        res = fetch_page(session, base_url, params=params, referer=base_url)
        if not res.soup:
            print(f"    (페이지 {page_num} 접근 실패: {res.error}, 중단)")
            return posts, (res.error if page_num == 1 else "")

        items = res.soup.select(f".{CSS}-list-body-inner .{CSS}-list-body-item:not(.header)")
        if not items:
            break

        counts = {-1: 0, 0: 0, 1: 0}  # 과거 / 대상 월 / 이후
        page_urls = []                # 고정 공지 제외한 일반 글
        collected_in_page = 0

        for item in items:
            cols = item.select(f".{CSS}-list-body-item-col")
            if len(cols) < 3:
                continue

            title_link = item.select_one(".item-title a") or item.select_one("h4 a")
            if not title_link:
                continue

            full_title = title_link.get("title", "").strip() or title_link.get_text(strip=True)
            detail_url = build_liferay_detail_url(base_url, title_link)
            date = find_date_in_cols(cols)

            # 첫 번째 컬럼은 보통 번호. 숫자가 아니면(공지 아이콘 등) 고정 공지로 간주
            number = ""
            first_is_title = 'item-title' in cols[0].get('class', [])
            if not first_is_title:
                num_el = cols[0].select_one("p") or cols[0]
                number = num_el.get_text(strip=True)
            is_pinned = not first_is_title and not number.isdigit()

            position = compare_to_target(date)
            if not is_pinned:
                page_urls.append(detail_url or f"{full_title}|{date}")
                if position is not None:
                    counts[position] += 1

            key = detail_url or f"{full_title}|{date}"
            if position != 0 or key in collected_keys:
                continue
            collected_keys.add(key)

            category_el = title_link.select_one("span.category")
            category = category_el.get_text(strip=True) if category_el else ""

            # 번호/제목/날짜 컬럼을 제외한 나머지에서 작성자와 조회수 추출
            author, views = "", ""
            for i, col in enumerate(cols):
                if i == 0 or 'item-title' in col.get('class', []):
                    continue
                col_text = col.get_text(strip=True)
                if not col_text or DATE_RE.search(col_text):
                    continue
                plain = col_text.replace(",", "")
                if plain.isdigit():
                    views = plain
                elif not author:
                    author = col_text

            posts.append(Post(
                source_url=base_url,
                number=number,
                title=full_title,
                category=category,
                author=author,
                date=date,
                views=views,
                detail_url=detail_url,
            ))
            collected_in_page += 1

        print(
            f"    (페이지 {page_num}: 수집 {collected_in_page}건 | "
            f"대상 월 {counts[0]}, 이후 {counts[1]}, 과거 {counts[-1]})",
            end="", flush=True,
        )

        reason = stop.update(page_urls, counts[0], counts[1])
        if reason:
            print(f" -> {reason}, 종료")
            break
        print(flush=True)

        time.sleep(REQUEST_DELAY)

    return posts, ""


def analyze_liferay_detail(session: requests.Session, post: Post):
    """Liferay 상세 페이지에서 이미지/PII 분석"""
    res = fetch_page(session, post.detail_url, referer=post.source_url)
    if not res.soup:
        post.analysis_status = f"실패: {res.error}"
        return
    soup = res.soup

    # 접근 거부 체크
    alert = soup.select_one(".alert.alert-danger")
    if alert and "접근" in alert.get_text():
        post.analysis_status = "접근거부(로그인필요)"
        return

    # 본문 영역 탐색 (여러 셀렉터 시도)
    content = (
        soup.select_one(".r_cont")
        or soup.select_one(f".{CSS}-bbs-view")
        or soup.select_one(".portlet-body")
    )
    if not content:
        post.analysis_status = "실패: 본문 영역 없음"
        return

    # 첨부파일은 본문(.r_cont) 밖에 있을 수 있으므로 게시물 뷰 전체에서 확인
    attach_area = soup.select_one(f".{CSS}-bbs-view") or content
    apply_analysis(post, content, attach_area)


# ─── eXPortal BBS 파서 (포털 전용) ───────────────────────────────────

def crawl_exportal_bbs(session: requests.Session, base_url: str) -> tuple[list[Post], str]:
    """
    eXPortal 구조의 게시판 크롤링 (PORTAL_HOST 전용)
    첫 요청에서 boardId(b)와 페이지 크기(ls)를 감지하여 모든 페이지를 같은 파라미터로 요청.
    반환: (게시물 목록, 게시판 접근 오류 사유)
    """
    res = fetch_page(session, base_url)
    if not res.soup:
        print(f"    (접근 실패: {res.error}, 중단)")
        return [], res.error

    # data-url에서 boardId 추출 (예: /p/BOARD01?b=1&ls=20&...)
    first_row = res.soup.select_one('tr[data-name="post_list"]')
    data_url = html.unescape(first_row.get("data-url", "")) if first_row else ""
    query = parse_qs(urlparse(data_url).query)
    board_id = query.get("b", [None])[0]
    if not board_id:
        print("    [경고] boardId 감지 실패 -> 이 게시판은 건너뜀")
        return [], "boardId 감지 실패"
    page_size = query.get("ls", [PORTAL_DEFAULT_PAGE_SIZE])[0]
    print(f"    [boardId={board_id}, 페이지크기={page_size} 감지]")

    posts = []
    collected_keys = set()
    stop = StopCondition()

    for page_num in range(1, MAX_PAGES + 1):
        params = {"b": board_id, "ls": page_size, "ln": str(page_num), "dm": "m"}
        res = fetch_page(session, base_url, params=params)
        if not res.soup:
            print(f"    (페이지 {page_num} 접근 실패: {res.error}, 중단)")
            return posts, (res.error if page_num == 1 else "")

        items = res.soup.select('tr[data-name="post_list"]')
        if not items:
            break

        counts = {-1: 0, 0: 0, 1: 0}
        page_urls = []
        collected_in_page = 0

        for row in items:
            title_td = row.select_one(".bc-s-title")
            if not title_td:
                continue
            title_span = title_td.select_one("span")
            title = title_span.get_text(strip=True) if title_span else title_td.get_text(strip=True)

            date_td = row.select_one(".bc-s-cre_dt")
            date = normalize_date(date_td.get_text(strip=True)) if date_td else ""

            link = html.unescape(row.get("data-url", ""))
            detail_url = urljoin(f"https://{PORTAL_HOST}", link) if link else ""

            key = detail_url or f"{title}|{date}"
            position = compare_to_target(date)
            is_pinned = "notice" in row.get("class", [])
            if not is_pinned:
                page_urls.append(key)
                if position is not None:
                    counts[position] += 1

            if position != 0 or key in collected_keys:
                continue
            collected_keys.add(key)

            posts.append(Post(
                source_url=base_url,
                number="",
                title=title,
                category="",
                author="",
                date=date,
                views="",
                detail_url=detail_url,
            ))
            collected_in_page += 1

        print(
            f"    (페이지 {page_num}: 수집 {collected_in_page}건 | "
            f"대상 월 {counts[0]}, 이후 {counts[1]}, 과거 {counts[-1]})",
            end="", flush=True,
        )

        reason = stop.update(page_urls, counts[0], counts[1])
        if reason:
            print(f" -> {reason}, 종료")
            break
        print(flush=True)

        time.sleep(REQUEST_DELAY)

    return posts, ""


def analyze_exportal_detail(session: requests.Session, post: Post):
    """eXPortal 상세 페이지에서 이미지 유무와 개인정보를 분석"""
    res = fetch_page(session, post.detail_url, referer=post.source_url)
    if not res.soup:
        post.analysis_status = f"실패: {res.error}"
        return

    content = res.soup.select_one(".bvc_txt")
    if not content:
        post.analysis_status = "실패: 본문 영역 없음"
        return

    attach_area = res.soup.select_one(".bvf_lst") or content
    apply_analysis(post, content, attach_area)


# ─── CSV 저장 ────────────────────────────────────────────────────────

def save_to_csv(posts: list[Post], filename: str) -> str:
    out_dir = os.path.join(SCRIPT_DIR, "output")
    os.makedirs(out_dir, exist_ok=True)
    filepath = os.path.join(out_dir, filename)
    with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow([
            "수집출처URL", "번호", "카테고리", "제목", "작성자",
            "작성일", "조회수", "이미지유무", "개인정보유무", "개인정보위험도",
            "개인정보상세", "분석상태", "상세링크", "이미지URL",
        ])
        for p in posts:
            writer.writerow([
                p.source_url,
                p.number,
                p.category,
                p.title,
                p.author,
                p.date,
                p.views,
                "O" if p.has_image else "X",
                "O" if p.has_pii else "X",
                p.pii_level,
                " | ".join(p.pii_details),
                p.analysis_status,
                p.detail_url,
                " | ".join(p.image_urls),
            ])
    return filepath


# ─── 메인 ────────────────────────────────────────────────────────────

def parse_month(text: str) -> tuple[int, int]:
    m = re.fullmatch(r'(\d{4})-(\d{1,2})', text.strip())
    if not m or not 1 <= int(m.group(2)) <= 12:
        raise argparse.ArgumentTypeError("YYYY-MM 형식이어야 합니다 (예: 2026-09)")
    return int(m.group(1)), int(m.group(2))


def parse_args():
    parser = argparse.ArgumentParser(description="교내 게시판 월간 개인정보·이미지 점검 크롤러")
    parser.add_argument("limit", nargs="?", type=int, default=None,
                        help="앞에서부터 크롤링할 URL 개수 (테스트용)")
    parser.add_argument("--month", type=parse_month, default=None,
                        help="대상 월 YYYY-MM (기본: 지난달)")
    parser.add_argument("--config", default=None, help="사이트 설정 파일 (기본 config.json)")
    parser.add_argument("--boards", default=None, help="게시판 목록 파일 (기본 boards.txt)")
    return parser.parse_args()


def main():
    global TARGET_YEAR, TARGET_MONTH
    args = parse_args()
    if args.month:
        TARGET_YEAR, TARGET_MONTH = args.month

    cfg = load_config(args.config)
    configure(cfg)
    NAME_STOPWORDS.update(cfg["extra_stopwords"])
    target_urls = [url for _, _, url in read_boards(args.boards)]

    urls = target_urls[:args.limit] if args.limit else target_urls
    filename = f'crawl_results_{TARGET_YEAR}_{TARGET_MONTH:02d}.csv'

    print('=' * 70)
    print(f'  {SITE_NAME} 게시판 통합 크롤러')
    print(f'  대상 기간: {TARGET_YEAR}년 {TARGET_MONTH}월')
    print(f'  대상 URL: {len(urls)}개 (전체 {len(target_urls)}개)')
    print('=' * 70)

    session = create_session()
    all_posts: list[Post] = []
    failed_boards: list[tuple[str, str]] = []
    csv_path = ""

    for idx, url in enumerate(urls, 1):
        print(f'\n[{idx}/{len(urls)}] {url}')

        is_portal = urlparse(url).netloc == PORTAL_HOST
        if is_portal:
            posts, error = crawl_exportal_bbs(session, url)
            analyze = analyze_exportal_detail
        else:
            posts, error = crawl_liferay_bbs(session, url)
            analyze = analyze_liferay_detail

        if error:
            failed_boards.append((url, error))

        if not posts:
            print('    => 대상 월 게시물 없음')
            continue

        print(f'    => 대상 월 게시물 {len(posts)}건 수집. 상세 분석 중...', flush=True)
        for i, post in enumerate(posts, 1):
            title_short = post.title[:40] + '...' if len(post.title) > 40 else post.title

            if post.detail_url:
                analyze(session, post)
                time.sleep(REQUEST_DELAY)
            else:
                post.analysis_status = "실패: 상세 링크 없음"

            img_mark = ' [IMG]' if post.has_image else ''
            pii_mark = f' [PII:{post.pii_level}]' if post.has_pii else ''
            fail_mark = f' [{post.analysis_status}]' if post.analysis_status != "성공" else ''
            print(f'      ({i}/{len(posts)}) {title_short}{img_mark}{pii_mark}{fail_mark}', flush=True)

        all_posts.extend(posts)
        # 중간에 중단되어도 결과가 남도록 게시판마다 저장
        csv_path = save_to_csv(all_posts, filename)

    posts_with_img = sum(1 for p in all_posts if p.has_image)
    posts_with_pii = [p for p in all_posts if p.has_pii]
    posts_failed = [p for p in all_posts if p.analysis_status != "성공"]

    print('\n' + '=' * 70)
    print('  크롤링 완료!')
    print(f'  - 대상 기간: {TARGET_YEAR}년 {TARGET_MONTH}월')
    print(f'  - 조사한 URL: {len(urls)}개')
    print(f'  - 수집된 게시물: {len(all_posts)}건')
    print(f'  - 이미지 포함 게시물: {posts_with_img}건')
    print(f'  - 개인정보 탐지 게시물(위험도 상/중): {len(posts_with_pii)}건')
    print(f'  - 상세 분석 실패 게시물: {len(posts_failed)}건 (CSV 분석상태 컬럼 참고)')
    if failed_boards:
        print(f'  - 접근 실패 게시판: {len(failed_boards)}개')
        for url, error in failed_boards:
            print(f'      {url} -> {error}')
    if csv_path:
        print(f'  - 결과 파일: {csv_path}')
    print('=' * 70)

    if posts_with_pii:
        print('\n  [경고] 개인정보가 포함된 것으로 의심되는 게시물:')
        for p in posts_with_pii:
            print(f'    - [{p.date}] ({p.pii_level}) {p.title}\n'
                  f'      상세: {" | ".join(p.pii_details)}\n'
                  f'      링크: {p.detail_url}')


if __name__ == '__main__':
    main()

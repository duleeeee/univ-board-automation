"""사이트별 설정 로더.

학교 도메인·게시판 URL·전화 국번 같은 대상 사이트 정보는 코드에 두지 않고
config.json / boards.txt (둘 다 .gitignore 대상)에서 읽는다.
처음 쓸 때는 config.example.json, boards.example.txt 를 복사해서 값을 채운다.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

DEFAULTS = {
    "site_name": "OO대학교",
    "portal_host": "portal.example.ac.kr",   # SSO 로그인이 필요한 포털 호스트
    "css_prefix": "univ",                    # CMS 게시판 CSS 클래스 접두어 (예: univ-list-body-item)
    "email_domain": "example.ac.kr",
    "footer_phones": [],                     # 홈페이지 하단 대표번호 (연락처 집계에서 제외)
    "campus_phone_prefixes": [],             # 교내 전화 국번 (예: "000-1234")
    "campuses": [],                          # 캠퍼스명 (제목 말머리 정리용)
    "extra_stopwords": [],                   # 키워드 빈도에서 뺄 학교명 등
}


def load_config(path=None) -> dict:
    p = Path(path) if path else ROOT / "config.json"
    if not p.exists():
        sys.exit(f"{p} 가 없습니다. config.example.json 을 config.json 으로 복사한 뒤 값을 채우세요.")
    cfg = {**DEFAULTS, **json.loads(p.read_text(encoding="utf-8"))}
    return cfg


def read_boards(path=None) -> list[tuple[int, str, str]]:
    """'(1). 이름 (URL)' 형식의 txt 또는 '| 1 | 이름 | URL |' 형식의 md 표를 읽는다."""
    p = Path(path) if path else ROOT / "boards.txt"
    if not p.exists():
        sys.exit(f"{p} 가 없습니다. boards.example.txt 를 boards.txt 로 복사한 뒤 게시판 URL 을 채우세요.")
    out, seen = [], set()
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^\((\d+)\)\.?\s*(.+?)\s*\((https?://[^\s)]+)\)\s*$", line)
        if not m and line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) == 3 and cells[0].isdigit() and cells[2].startswith("http"):
                m = (None, *cells)
        if m:
            n, name, url = int(m[1]), m[2].strip(), m[3].strip()
            if url in seen:
                print(f"  [건너뜀] ({n}) {name}: 위 게시판과 URL 중복", flush=True)
                continue
            seen.add(url)
            out.append((n, name, url))
    if not out:
        sys.exit(f"게시판 목록을 읽지 못했습니다: {p}")
    return out

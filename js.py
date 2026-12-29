import requests
from bs4 import BeautifulSoup
import os
import re
import json
import urllib3
import time
from datetime import datetime, timedelta, timezone
from google import genai

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

LINE_TOKEN = os.environ.get('JS_LINE_TOKEN')
LINE_USER_ID = os.environ.get('JS_USER_ID')
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')

# (선택) 봇 관리자 채널. 값이 있으면 소스가 며칠째 죽어 있을 때와 매주 첫 실행 때(보통 월요일) 점검 메시지를 보냅니다.
# 비워 두면 알림 없이 Actions 로그에만 남습니다.
ADMIN_LINE_TOKEN = os.environ.get('LINE_TOKEN')
ADMIN_LINE_USER_ID = os.environ.get('LINE_USER_ID')

# 하루에 보내는 최대 건수. 소스를 늘려도 메시지가 쏟아지지 않게 막습니다.
# 못 보낸 소스는 기록을 남기지 않으므로 다음 날 다시 후보가 됩니다.
MAX_PER_RUN = int(os.environ.get('JS_MAX_PER_RUN', '4'))
# 같은 소스가 이 일수만큼 연속 실패하면 관리자에게 한 번 알립니다.
FAIL_ALERT_DAYS = 3

STATE_FILE = 'last_posts_js.json'
META_KEY = '_meta'  # 기록 파일 안에서 점검용 정보를 담는 칸 (소스 이름과 겹치지 않음)
KST = timezone(timedelta(hours=9))

HEADERS = {
    "User-Agent": "line-news-bot/1.0 (personal research feed reader; "
                  "https://github.com/sungyoungKwon85/line-news-bot)"
}
# (선택) Crossref에 연락처를 알려주면 더 안정적인 서버 풀로 배정됩니다.
CROSSREF_MAILTO = os.environ.get('CROSSREF_MAILTO')

# 논문이 아닌 항목(정정 공지, 목차 등)은 건너뜁니다.
# 'error correction' 같은 실제 연구 주제는 걸리지 않도록 좁게 잡았습니다.
SKIP_TITLE = re.compile(
    r"corrigendum|erratum|^correction( to\b|:)|^retract|^issue information"
    r"|^editorial board|^front ?matter|^back ?matter|^list of reviewers",
    re.IGNORECASE,
)
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s?#]+")


def ask_gemini(prompt, label, retries=2):
    client = genai.Client(api_key=GEMINI_API_KEY)
    for attempt in range(retries):
        try:
            response = client.models.generate_content(
                model='gemini-2.5-flash',
                contents=prompt
            )
            return response.text.strip()
        except Exception as e:
            print(f"요약 에러 ({label}) - 시도 {attempt+1}/{retries}: {e}")
            if attempt < retries - 1:
                time.sleep(15)
    return None


def summarize_post(title, content, lang, retries=2):
    if not GEMINI_API_KEY:
        return f"[{title}]"

    if len(content) < 50:
        # 초록이 없는 글은 요약을 지어내지 않도록 제목 번역만 시킵니다.
        prompt = f"""
    다음 학술 논문/기사 제목을 한국어로 번역해. 이미 한국어면 그대로 둬.
    설명이나 괄호 없이 번역된 제목 한 줄만 출력해.

    제목: {title}
    """
        translated = ask_gemini(prompt, title, retries)
        if translated is None:
            return None
        translated = translated.strip().strip('[]').strip()
        return f"[{translated}]\n- 초록이 제공되지 않아 제목만 전달합니다."

    # 박사과정 연구자를 위한 맞춤형 요약 프롬프트
    prompt = f"""
    다음은 언어학, 인지과학, 제2언어 습득(SLA) 관련 최신 학술 기사 및 논문입니다. 박사과정 연구자가 동향을 빠르게 파악할 수 있도록 메시지를 작성해.

    요구사항:
    1. 제목이 영어라면 한국어로 번역해서 첫 줄에 대괄호 `[]` 안에 적어. (한국어면 원문 그대로)
    2. 본문 내용을 파악하여 '연구 주제(대상)'와 '핵심 결과' 위주로 2~3줄로 한글로 요약해. (각 줄은 `-` 로 시작)
    3. 인사말이나 불필요한 수식어 없이 딱 제목과 요약만 출력해.
    4. 본문에 없는 내용은 지어내지 마.

    [원본 데이터]
    제목: {title}
    언어: {lang}
    본문: {content}
    """
    return ask_gemini(prompt, title, retries)


def send_line_message(text, token=None, user_id=None):
    token = token or LINE_TOKEN
    user_id = user_id or LINE_USER_ID
    url = "https://api.line.me/v2/bot/message/push"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}"
    }
    payload = {
        "to": user_id,
        "messages": [{"type": "text", "text": text}]
    }
    res = requests.post(url, headers=headers, json=payload)

    if res.status_code != 200:
        print(f"🚨 라인 전송 실패! 코드: {res.status_code}")
        return False
    return True


# 소스 목록. 두 가지 방식이 있습니다.
#   "issn": 저널. 출판사 RSS 대신 Crossref(논문 등록 기관)의 공개 API에서 최신 논문을 가져옵니다.
#           출판사 사이트가 봇을 막아도 영향이 없고, 정식 호 발행 전의 온라인 선공개 논문도 잡힙니다.
#   "url" : 블로그·뉴스. 기존처럼 RSS에서 최신 글을 가져옵니다.
FEEDS = {
    # --- 1. 제2언어 습득(SLA)·이중언어·응용언어학 저널 ---
    "Studies in Second Language Acquisition (Cambridge)": {"issn": "0272-2631", "lang": "en"},
    "Bilingualism: Language and Cognition (Cambridge)": {"issn": "1366-7289", "lang": "en"},
    "Language Learning (Wiley)": {"issn": "1467-9922", "lang": "en"},
    "The Modern Language Journal (Wiley)": {"issn": "1540-4781", "lang": "en"},
    "Second Language Research (Sage)": {"issn": "0267-6583", "lang": "en"},
    "Language Teaching Research (Sage)": {"issn": "1362-1688", "lang": "en"},
    "Applied Linguistics (Oxford)": {"issn": "0142-6001", "lang": "en"},

    # --- 2. 심리언어학·인지과학 저널 ---
    "Applied Psycholinguistics (Cambridge)": {"issn": "0142-7164", "lang": "en"},
    "Journal of Memory and Language (Elsevier)": {"issn": "0749-596X", "lang": "en"},
    "Journal of Psycholinguistic Research": {"issn": "0090-6905", "lang": "en"},
    "Cognitive Science (Wiley)": {"issn": "1551-6709", "lang": "en"},

    # --- 3. 오픈 액세스 저널 ---
    "MDPI Languages": {"issn": "2226-471X", "lang": "en"},
    "Open Linguistics (De Gruyter)": {"issn": "2300-9969", "lang": "en"},
    "Frontiers in Psychology (언어심리 섹션)": {"url": "https://www.frontiersin.org/journals/psychology/sections/language-sciences/rss", "lang": "en"},

    # --- 4. 과학 뉴스·언어학 블로그 ---
    "ScienceDaily (언어습득)": {"url": "https://www.sciencedaily.com/rss/mind_brain/language_acquisition.xml", "lang": "en"},
    "Language Log (펜실베니아대)": {"url": "https://languagelog.ldc.upenn.edu/nll/?feed=rss2", "lang": "en"},
    "All Things Linguistic": {"url": "https://allthingslinguistic.com/rss", "lang": "en"},

    # --- 5. 세부 주제에 맞으면 주석(#)을 풀어서 추가 ---
    # 교수법·교실 연구 비중이 클 때
    # "TESOL Quarterly (Wiley)": {"issn": "1545-7249", "lang": "en"},
    # "System (Elsevier)": {"issn": "0346-251X", "lang": "en"},
    # 뇌영상·ERP 연구를 할 때
    # "Language, Cognition and Neuroscience (T&F)": {"issn": "2327-3798", "lang": "en"},
    # 범위가 넓어 언어와 무관한 논문도 섞여 옴
    # "Cognition (Elsevier)": {"issn": "0010-0277", "lang": "en"},
    # 2026년에 나온 언어과학 전문 오픈 액세스 저널
    # "Frontiers in Language Sciences": {"url": "https://www.frontiersin.org/journals/language-sciences/rss", "lang": "en"},
}


def clean_html(raw):
    return BeautifulSoup(raw or "", "html.parser").get_text(separator=" ", strip=True)


def fetch_crossref(issn):
    """저널의 가장 최근 등록 논문 1건을 (제목, 링크, 초록)으로 돌려줍니다."""
    params = {
        "filter": "type:journal-article",
        "sort": "created",
        "order": "desc",
        "rows": 5,
        "select": "DOI,title,abstract,created",
    }
    if CROSSREF_MAILTO:
        params["mailto"] = CROSSREF_MAILTO
    res = requests.get(
        f"https://api.crossref.org/journals/{issn}/works",
        params=params, headers=HEADERS, timeout=20,
    )
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code}")

    for work in res.json().get("message", {}).get("items", []):
        title = " ".join(clean_html(" ".join(work.get("title") or [])).split())
        doi = work.get("DOI")
        if not title or not doi or SKIP_TITLE.search(title):
            continue
        return title, f"https://doi.org/{doi}", clean_html(work.get("abstract"))[:2000]
    raise RuntimeError("최근 논문을 찾지 못함")


def fetch_rss(rss_url):
    """RSS/Atom 피드의 최신 글 1건을 (제목, 링크, 본문)으로 돌려줍니다."""
    res = requests.get(rss_url, timeout=15, verify=False, headers=HEADERS)
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code}")
    soup = BeautifulSoup(res.content, 'xml')

    latest_item = soup.find('item') or soup.find('entry')
    if not latest_item:
        raise RuntimeError("피드에 글이 없음 (주소가 바뀌었거나 차단됨)")
    if not latest_item.title:
        raise RuntimeError("제목 없음")
    title = latest_item.title.text.strip()

    # Atom 피드는 link가 여러 개일 수 있어 본문 링크(alternate)를 우선합니다.
    link_tag = latest_item.find('link', rel='alternate') or latest_item.find('link')
    link = ""
    if link_tag:
        link = link_tag.text.strip() if link_tag.text.strip() else link_tag.get('href', '')
    if not link:
        raise RuntimeError("링크 없음")

    content_tag = (latest_item.find('content:encoded') or latest_item.find('encoded')
                   or latest_item.find('description') or latest_item.find('summary')
                   or latest_item.find('content'))
    raw_content = content_tag.text if content_tag else ""
    return title, link, clean_html(raw_content)[:2000]


def fetch_latest(info):
    if "issn" in info:
        return fetch_crossref(info["issn"])
    return fetch_rss(info["url"])


def article_key(link):
    """같은 논문인지 비교할 값. DOI가 있으면 DOI로 비교해 출판사 주소 ↔ doi.org 주소 차이를 무시합니다."""
    match = DOI_RE.search(link or "")
    if match:
        return match.group(0).lower().rstrip('/.')
    return (link or "").strip()


def load_state():
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            state = json.load(f)
            return state if isinstance(state, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def build_admin_report(first_run_today, weekly_due, failures, streaks, week_sent, total):
    """관리자에게 보낼 점검 메시지. 보낼 내용이 없으면 None."""
    if not first_run_today:
        return None
    lines = []

    newly_broken = [name for name in failures if streaks.get(name) == FAIL_ALERT_DAYS]
    if newly_broken:
        lines.append(f"⚠️ 아내 봇: {FAIL_ALERT_DAYS}일째 수신 실패")
        lines += [f"- {name}: {failures[name]}" for name in newly_broken]

    if weekly_due:
        broken = {name: days for name, days in streaks.items() if days >= FAIL_ALERT_DAYS}
        if lines:
            lines.append("")
        lines.append(f"📋 아내 봇 주간 점검: 지난 점검 이후 {week_sent}건 발송, "
                     f"소스 {total - len(broken)}/{total}개 정상")
        lines += [f"- {name}: {days}일째 실패" for name, days in broken.items()]

    return "\n".join(lines) if lines else None


def main():
    state = load_state()
    meta = state.get(META_KEY)
    if not isinstance(meta, dict):
        meta = {}
    streaks = {k: v for k, v in (meta.get('fail_streak') or {}).items() if k in FEEDS}
    week_sent = int(meta.get('week_sent') or 0)

    today = datetime.now(KST).date()
    first_run_today = meta.get('last_run') != today.isoformat()

    # 주간 점검은 '그 주의 첫 실행' 때 보냅니다. 보통 월요일이지만, GitHub 예약 실행이 밀려
    # 월요일 실행이 자정을 넘기거나 빠져도 다음 실행에서 보내도록 요일 대신 주차로 판단합니다.
    iso = today.isocalendar()
    week_id = f"{iso[0]}-W{iso[1]:02d}"
    last_weekly = meta.get('last_weekly')
    weekly_due = first_run_today and last_weekly is not None and last_weekly != week_id

    # 매일 시작 위치를 한 칸씩 옮겨, 하루 한도 때문에 특정 소스만 계속 밀리는 일을 막습니다.
    names = list(FEEDS)
    start = today.toordinal() % len(names)
    order = names[start:] + names[:start]

    sent = 0
    deferred = 0
    failures = {}

    for blog_name in order:
        info = FEEDS[blog_name]
        try:
            title, link, text_content = fetch_latest(info)
        except Exception as e:
            failures[blog_name] = str(e)[:80]
            print(f"⚠️ [{blog_name}] 가져오기 실패: {e}")
            continue

        if article_key(link) == article_key(state.get(blog_name, "")):
            continue

        if sent >= MAX_PER_RUN:
            deferred += 1
            continue

        time.sleep(6)  # 구글 API 제한 방지

        summary_message = summarize_post(title, text_content, info.get("lang", "en"))
        if summary_message is None:
            failures[blog_name] = "요약 실패"
            print(f"⚠️ [{blog_name}] 요약 실패! 라인 전송을 보류하고 내일 다시 시도합니다.")
            continue

        # 출처를 명확히 하기 위해 맨 밑에 저널/블로그 이름을 붙여줍니다.
        final_message = f"{summary_message}\n\n출처: {blog_name}\n{link}"

        if send_line_message(final_message):
            state[blog_name] = link
            sent += 1
        else:
            failures[blog_name] = "LINE 전송 실패"

    # --- 점검 정보 갱신 (하루에 한 번만 집계) ---
    if first_run_today:
        for name in FEEDS:
            if name in failures:
                streaks[name] = streaks.get(name, 0) + 1
            else:
                streaks.pop(name, None)
    week_sent += sent

    report = build_admin_report(first_run_today, weekly_due, failures, streaks, week_sent, len(FEEDS))
    if report:
        print(report)
        if ADMIN_LINE_TOKEN and ADMIN_LINE_USER_ID:
            send_line_message(report, ADMIN_LINE_TOKEN, ADMIN_LINE_USER_ID)
    if weekly_due:
        week_sent = 0
    if weekly_due or last_weekly is None:
        last_weekly = week_id

    state[META_KEY] = {
        "last_run": today.isoformat(),
        "last_weekly": last_weekly,
        "week_sent": week_sent,
        "fail_streak": streaks,
    }
    save_state(state)

    print(f"발송 {sent}건 / 한도 초과로 내일로 미룸 {deferred}건 / 실패 {len(failures)}건")


if __name__ == "__main__":
    main()

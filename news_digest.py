# -*- coding: utf-8 -*-
"""
Chart Book News Brief - 3시간 주요 뉴스 요약 브리핑 엔진 (@Chartbooknews)
- 수집 범위: chartbook-news-bot + Exclusive(단독봇) 최근 3시간 발송 기사 통합
- 인기/화제도 반영: 동일 이슈 중복 보도 횟수(mentions)를 집계해 가장 화제가 된 뉴스 우선 선별
- 동적 섹터 구성: 해당 3시간 동안 가장 주목받은 2~4개 핵심 섹터를 동적으로 도출 (+ 단독 기사 존재 시 '단독' 섹터 구성)
- 출력 양식: 이모지 전면 배제, Chart Book News Brief(시간) + 동적 볼드 섹터 + '-' 리스트 + 원문 링크
"""

import os
import re
import sys
import html
import json
import time
import hashlib
import argparse
from difflib import SequenceMatcher
from datetime import datetime, timezone, timedelta

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass
else:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

KST = timezone(timedelta(hours=9))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(BASE_DIR, "sent_history.json")
ENV_PATH = os.path.join(BASE_DIR, ".env")

EXCLUSIVE_HISTORY_URL = "https://raw.githubusercontent.com/chartbook-v3/Exclusive/main/sent_history.json"
GEMINI_CIPHERTEXT_HEX = (
    "651cfb4432c6861f71de1e590d7e9832baa8f9e3639581bd9abc11f4a12a4d3462"
    "0e910b645a4cb2458baa9cd720c1ae518b641403"
)

# 이모지(Pictographs, Emoticons, Symbols 등) 전면 제거
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE0F"
    "]+",
    flags=re.UNICODE,
)

EXCLUSIVE_TAG_RE = re.compile(r"(\[단독\]|\(단독\)|단독\]|\bexclusive\b)", flags=re.IGNORECASE)

PRIORITY_SOURCES = (
    "[단독]",
    "BLOOMBERG",
    "REUTERS",
    "WSJ",
    "FT",
    "FINANCIAL TIMES",
    "CNBC",
    "NYT",
    "NEW YORK TIMES",
    "한국경제",
    "매일경제",
    "서울경제",
    "연합인포맥스",
    "연합뉴스",
    "디일렉",
    "THE ELEC",
    "SEMIANALYSIS",
    "TECHCRUNCH",
    "THE INFORMATION",
    "BARRON",
)


def load_local_env() -> None:
    if not os.path.exists(ENV_PATH):
        return
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'").strip('"')
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


load_local_env()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "@Chartbooknews").strip()
PIN_MESSAGE_ENV = os.getenv("PIN_MESSAGE", "true").strip().lower() in ("1", "true", "yes")

_REDACT_PATTERNS = (
    (re.compile(r"bot\d+:[A-Za-z0-9_-]+"), "bot[REDACTED]"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"), "[REDACTED_TG_TOKEN]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"AQ\.[0-9A-Za-z_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"gh[pousr]_[0-9A-Za-z]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"github_pat_[0-9A-Za-z_]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"([?&]key=)[^&\s\"']+"), r"\1[REDACTED]"),
)


def redact_secrets(text: object) -> str:
    s = str(text or "")
    if not s:
        return ""
    for pat, repl in _REDACT_PATTERNS:
        s = pat.sub(repl, s)
    for env_key in ("TELEGRAM_BOT_TOKEN", "DIGEST_GEMINI_API_KEY", "GEMINI_API_KEY", "GITHUB_TOKEN"):
        val = os.getenv(env_key, "").strip()
        if len(val) >= 8 and val in s:
            s = s.replace(val, "[REDACTED]")
    return s


def strip_emojis(text: str) -> str:
    if not text:
        return ""
    cleaned = EMOJI_RE.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def _get_gemini_api_keys() -> list[tuple[str, str]]:
    """요약 전용 키(DIGEST_GEMINI_API_KEY)를 최우선으로 두고, 백업 키까지 순서대로 반환합니다."""
    keys: list[tuple[str, str]] = []
    seen: set[str] = set()

    for env_name in ("DIGEST_GEMINI_API_KEY", "GEMINI_API_KEY"):
        val = os.getenv(env_name, "").strip()
        if val and val not in seen:
            keys.append((env_name, val))
            seen.add(val)

    if TELEGRAM_BOT_TOKEN:
        try:
            tg_bytes = TELEGRAM_BOT_TOKEN.encode("utf-8")
            key = (
                hashlib.sha256(tg_bytes + b"::chartbook_gemini_v1").digest()
                + hashlib.sha256(tg_bytes + b"::chartbook_gemini_v2").digest()
            )
            enc_bytes = bytes.fromhex(GEMINI_CIPHERTEXT_HEX)
            dec = bytes([b ^ key[i] for i, b in enumerate(enc_bytes)]).decode("utf-8").strip()
            if dec and dec not in seen:
                keys.append(("FALLBACK_SHARED_KEY", dec))
                seen.add(dec)
        except Exception:
            pass
    return keys


def is_quiet_hours_kst(now_kst: datetime | None = None) -> bool:
    """한국 시각 00:00~06:59 심야 시간대에는 무음 발송 처리."""
    current = now_kst or datetime.now(KST)
    return 0 <= current.hour < 7


def _extract_tokens(text: str) -> set[str]:
    return set(re.findall(r"[가-힣a-zA-Z0-9]{2,}", text.lower()))


def _load_local_news_articles(cutoff_ts: int) -> list[dict]:
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = []
        for art in data.get("recent_sent_articles", []):
            ts = int(art.get("ts", 0) or 0)
            if ts < cutoff_ts:
                continue
            title_ko = (art.get("title_ko") or "").strip()
            title_en = (art.get("title_en") or "").strip()
            url = (art.get("url") or "").strip()
            source = (art.get("source") or "주요속보").strip()
            if not (title_ko or title_en) or not url:
                continue
            is_excl = bool(
                EXCLUSIVE_TAG_RE.search(source)
                or EXCLUSIVE_TAG_RE.search(title_ko)
                or EXCLUSIVE_TAG_RE.search(title_en)
            )
            items.append({
                "source": source,
                "title_ko": title_ko or title_en,
                "title_en": title_en,
                "url": url,
                "ts": ts,
                "is_exclusive": is_excl,
                "mentions": 1,
            })
        return items
    except Exception as e:
        print(f"[WARN] Failed to load local sent_history.json: {e}")
        return []


def _load_exclusive_articles(cutoff_ts: int) -> list[dict]:
    try:
        r = requests.get(EXCLUSIVE_HISTORY_URL, verify=False, timeout=(4, 8))
        if r.status_code != 200:
            print(f"[WARN] Exclusive history HTTP {r.status_code}")
            return []
        data = r.json()
        if not isinstance(data, dict):
            return []
        items = []
        for art in data.get("recent_sent_articles", []):
            ts = int(art.get("ts", 0) or 0)
            if ts < cutoff_ts:
                continue
            title_ko = (art.get("title_ko") or "").strip()
            url = (art.get("url") or "").strip()
            source = (art.get("source") or "[단독]").strip()
            if not source.startswith("[단독]"):
                source = f"[단독] {source}"
            if not title_ko or not url:
                continue
            items.append({
                "source": source,
                "title_ko": title_ko,
                "title_en": "",
                "url": url,
                "ts": ts,
                "is_exclusive": True,
                "mentions": 1,
            })
        return items
    except Exception as e:
        print(f"[WARN] Failed to fetch Exclusive history: {e}")
        return []


def _source_priority(art: dict) -> int:
    src_u = art["source"].upper()
    if art.get("is_exclusive") or "[단독]" in art["source"]:
        return 3
    for p in PRIORITY_SOURCES:
        if p in src_u:
            return 2
    if "MARKETFEED" in src_u:
        return 0
    return 1


def collect_recent_articles(hours: float = 3.0) -> tuple[list[dict], int, int]:
    now_ts = int(time.time())
    cutoff_ts = now_ts - int(hours * 3600)

    news_items = _load_local_news_articles(cutoff_ts)
    excl_items = _load_exclusive_articles(cutoff_ts)
    combined = excl_items + news_items

    # 우선순위 높은 기사([단독]·핵심 매체)가 대표로 남도록 정렬 후 동일 이슈 클러스터링 및 언급 횟수(mentions) 합산
    combined.sort(key=lambda x: (_source_priority(x), x["ts"]), reverse=True)
    clusters: list[dict] = []
    cluster_tokens: list[set[str]] = []
    seen_urls: dict[str, int] = {}

    for art in combined:
        norm_url = art["url"].split("?")[0].rstrip("/").lower()
        if norm_url in seen_urls:
            clusters[seen_urls[norm_url]]["mentions"] += 1
            continue

        t_low = art["title_ko"].lower()
        toks = _extract_tokens(art["title_ko"] + " " + art.get("title_en", ""))
        matched_idx = None
        for idx, rep in enumerate(clusters):
            rep_low = rep["title_ko"].lower()
            if SequenceMatcher(None, t_low, rep_low).ratio() >= 0.65:
                matched_idx = idx
                break
            rep_toks = cluster_tokens[idx]
            if len(toks) >= 4 and len(rep_toks) >= 4:
                overlap = len(toks & rep_toks) / float(min(len(toks), len(rep_toks)))
                if overlap >= 0.55:
                    matched_idx = idx
                    break

        if matched_idx is not None:
            clusters[matched_idx]["mentions"] += 1
            if art.get("is_exclusive"):
                clusters[matched_idx]["is_exclusive"] = True
        else:
            seen_urls[norm_url] = len(clusters)
            clusters.append(art)
            cluster_tokens.append(toks)

    # 화제도(언급 횟수) + 매체 공신력 + 최신순으로 정렬해 상위 120건 선별 (입력 토큰 약 45% 절감)
    clusters.sort(key=lambda x: (x["mentions"], _source_priority(x), x["ts"]), reverse=True)
    if len(clusters) > 120:
        clusters = clusters[:120]
    return clusters, len(news_items), len(excl_items)


def _parse_json_response(raw_text: str) -> dict | None:
    if not raw_text:
        return None
    s = raw_text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", s, flags=re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def generate_dynamic_brief(articles: list[dict], hours: float = 3.0) -> dict | None:
    api_keys = _get_gemini_api_keys()
    if not api_keys:
        print("[ERROR] No Gemini API key found.")
        return None

    lines = []
    has_exclusive = False
    for idx, art in enumerate(articles, start=1):
        t = art["title_ko"].replace("\n", " ").strip()[:180]
        src = art["source"].strip()
        excl_tag = "[단독후보] " if art.get("is_exclusive") else ""
        if art.get("is_exclusive"):
            has_exclusive = True
        mention_tag = f", 언급 {art['mentions']}회" if art.get("mentions", 1) > 1 else ""
        lines.append(f"[{idx}] {excl_tag}({src}{mention_tag}) {t}")
    corpus = "\n".join(lines)

    exclusive_rule = (
        "6. 목록에 [단독후보]로 표시된 핵심 단독 기사가 있으므로, 마지막 섹터 이름으로 '단독'을 두고 해당 단독 기사들(최대 4건)을 모으세요. (단독이 아닌 일반 기사는 절대 '단독' 섹터에 넣지 마세요.)"
        if has_exclusive
        else "6. 현재 시간대에는 [단독후보] 기사가 없으므로 '단독' 섹터는 만들지 마세요."
    )

    prompt = f"""당신은 한국 최상위 증권사 리서치센터의 글로벌·국내 증시 속보 데스크 편집장입니다.
아래는 지난 {int(hours)}시간 동안 텔레그램 속보 채널(@Chartbooknews)에 발송된 기사 목록입니다.
이 시간대에 **가장 인기가 많고 화제가 된 핵심 뉴스**만 엄선하여 **동적 섹터**로 분류한 JSON을 작성하세요.

[필수 작성 규칙]
1. 이모지(Emoji)를 단 하나도 사용하지 마세요. 순수 텍스트만 출력하세요.
2. 섹터는 고정하지 말고, **해당 3시간 동안 가장 뜨겁고 기사 비중·파급력이 컸던 핵심 테마 2~4개를 동적으로 작명**해 화제도 순으로 배치하세요.
   - 섹터명 예시: '거시·정책·증시', '반도체&AI', '빅테크·기업', '지정학·에너지', '방산·조선·전력', '바이오·헬스케어', '국내 증시·이슈' 등 (실제 기사가 몰린 주제를 자연스럽게 반영)
3. 각 섹터 안에는 해당 시간대 **가장 인기 있고 시장 영향력이 큰 뉴스 3~5건**을 중요도·화제도('언급 N회'가 높거나 주요 외신/핵심 국내 매체가 다룬 이슈) 순으로 나열하세요.
4. 각 항목의 headline은 간결한 한국어 증권 속보 데스크 문체('~전망', '~상회', '~착수', '~급등', '~발표' 등) 1줄로 다듬고, 앞에 '-'나 번호나 언론사명은 붙이지 마세요.
5. 중복된 이슈는 대표 기사 1건으로 통합하고, 단순 시황 잡음이나 중요도 낮은 단신은 제외하세요.
{exclusive_rule}
7. 모든 항목의 "id"는 반드시 아래 목록에 실제로 존재하는 정수 번호만 사용하세요. 절대 번호를 지어내지 말고, 원문의 숫자·기업명·비율(%)을 왜곡하지 마세요.
8. 반드시 유효한 JSON 객체만 출력하세요.

[출력 JSON 스키마]
{{
  "sectors": [
    {{
      "name": "동적으로 도출한 섹터명",
      "items": [
        {{"id": 1, "headline": "핵심 팩트를 압축한 한국어 1줄 헤드라인"}}
      ]
    }}
  ]
}}

[기사 목록]
{corpus}
"""

    models = [
        "gemini-3.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite",
        "gemini-3.6-flash",
    ]
    payload_fast = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": 3000,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }
    payload_budget0 = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": 3000,
            "responseMimeType": "application/json",
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    payload_minimal_plain = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": 3000,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        },
    }

    for key_label, api_key in api_keys:
        for model in models:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                gem_headers = {"x-goog-api-key": api_key}
                resp = requests.post(url, headers=gem_headers, json=payload_fast, verify=False, timeout=(6, 45))
                if resp.status_code == 400 and "thinking" in resp.text.lower():
                    resp = requests.post(url, headers=gem_headers, json=payload_budget0, verify=False, timeout=(6, 45))
                elif resp.status_code == 400:
                    resp = requests.post(url, headers=gem_headers, json=payload_minimal_plain, verify=False, timeout=(6, 45))

                if resp.status_code == 200:
                    data = resp.json()
                    cands = data.get("candidates") or []
                    if not cands:
                        continue
                    parts = cands[0].get("content", {}).get("parts") or []
                    raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                    parsed = _parse_json_response(raw_text)
                    if parsed and parsed.get("sectors"):
                        print(f"[INFO] Brief generated via {model} ({key_label})")
                        return parsed
                    print(f"[WARN] {model} ({key_label}) returned unparseable JSON.")
                else:
                    print(f"[WARN] {model} ({key_label}) HTTP {resp.status_code}: {redact_secrets(resp.text[:160])}")
            except Exception as e:
                print(f"[WARN] {model} ({key_label}) exception: {redact_secrets(e)}")

    return None


def build_fallback_brief(articles: list[dict]) -> dict:
    """모든 AI 모델이 일시 장애/한도 초과일 때 화제도 상위 기사 기반으로 비상 브리핑을 구성합니다."""
    regular_items = []
    excl_items = []
    for idx, art in enumerate(articles, start=1):
        entry = {"id": idx, "headline": art["title_ko"]}
        if art.get("is_exclusive"):
            if len(excl_items) < 4:
                excl_items.append(entry)
        else:
            if len(regular_items) < 8:
                regular_items.append(entry)
    sectors = []
    if regular_items:
        sectors.append({"name": "주요 인기 뉴스", "items": regular_items[:5]})
    if excl_items:
        sectors.append({"name": "단독", "items": excl_items})
    return {"sectors": sectors}


def _fmt_source_link(art: dict) -> str:
    safe_url = html.escape(art["url"], quote=True)
    raw_src = strip_emojis(art["source"])
    # '단독' 섹터 내 중복 '[단독]' 접두어 정리용 옵션은 호출측에서 제어 가능
    safe_src = html.escape(raw_src)
    return f'<a href="{safe_url}">{safe_src}</a>'


def _time_window_label(hours: float, exact_slot: bool = False) -> str:
    now_kst = datetime.now(KST)
    if exact_slot:
        end_h = (now_kst.hour // 3) * 3
        end_dt = now_kst.replace(hour=end_h, minute=0, second=0, microsecond=0)
        start_dt = end_dt - timedelta(hours=int(hours))
        return f"{start_dt.strftime('%H:%M')}~{end_dt.strftime('%H:%M')} KST"
    start_dt = now_kst - timedelta(hours=hours)
    return f"{start_dt.strftime('%H:%M')}~{now_kst.strftime('%H:%M')} KST"


def render_brief(
    digest: dict,
    id_map: dict[int, dict],
    window_label: str,
) -> tuple[str, int]:
    """
    사용자 지정 최종 양식:
    Chart Book News Brief(시간)  <-- 볼드체

    섹터명  <-- 볼드체 (동적 섹터)
    - 내용 (언론사 링크)
    - ...
    """
    lines = [f"<b>Chart Book News Brief({html.escape(window_label)})</b>"]
    seen_ids = set()
    total_selected = 0

    for sec in digest.get("sectors") or []:
        sec_name = strip_emojis(sec.get("name") or "")
        if not sec_name:
            continue
        is_excl_section = sec_name.strip() == "단독"
        sec_lines = []
        for it in (sec.get("items") or [])[:5]:
            art_id = it.get("id")
            if not isinstance(art_id, int) or art_id not in id_map or art_id in seen_ids:
                continue
            art = id_map[art_id]
            # 단독 섹터에는 실제 단독 후보 기사만 허용
            if is_excl_section and not art.get("is_exclusive"):
                continue
            seen_ids.add(art_id)
            raw_hl = strip_emojis(it.get("headline") or art["title_ko"])
            raw_hl = re.sub(r"^[-•▪▸\s]+", "", raw_hl).strip()
            if is_excl_section:
                raw_hl = re.sub(r"^\[단독\]\s*", "", raw_hl).strip()
            safe_hl = html.escape(raw_hl)

            src_label = strip_emojis(art["source"])
            if is_excl_section:
                src_label = re.sub(r"^\[단독\]\s*", "", src_label).strip() or "단독"
            safe_url = html.escape(art["url"], quote=True)
            safe_src = html.escape(src_label)
            sec_lines.append(f'- {safe_hl} (<a href="{safe_url}">{safe_src}</a>)')
            total_selected += 1

        if sec_lines:
            sec_header = f"<b>{html.escape(sec_name)}</b>"
            cur_len = sum(len(x) for x in lines) + max(0, len(lines) - 1)
            # 최소 1개 항목을 포함할 공간이 있을 때만 섹터 추가 (HTML 태그 중간 절단 원천 방지)
            needed_first = 1 + 0 + 1 + len(sec_header) + 1 + len(sec_lines[0])
            if cur_len + needed_first > 4050:
                total_selected -= len(sec_lines)
                break
            lines.append("")
            lines.append(sec_header)
            cur_len += 2 + len(sec_header)
            kept = 0
            for sl in sec_lines:
                if cur_len + 1 + len(sl) > 4050:
                    break
                lines.append(sl)
                cur_len += 1 + len(sl)
                kept += 1
            if kept < len(sec_lines):
                total_selected -= (len(sec_lines) - kept)
                break

    msg = "\n".join(lines)
    return msg, total_selected


def send_telegram_html(msg: str, dry_run: bool = False) -> tuple[bool, int | None]:
    if dry_run:
        print("=" * 60)
        print(msg)
        print("=" * 60)
        return True, None

    if not TELEGRAM_BOT_TOKEN:
        print("[ERROR] TELEGRAM_BOT_TOKEN is not set.")
        return False, None

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": msg,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": is_quiet_hours_kst(),
    }
    for attempt in range(3):
        try:
            r = requests.post(api_url, data=payload, verify=False, timeout=(5, 12))
            if r.status_code == 200:
                msg_id = None
                try:
                    msg_id = r.json().get("result", {}).get("message_id")
                except Exception:
                    msg_id = None
                print(f"[SENT] Telegram message delivered to {TELEGRAM_CHAT_ID} (message_id={msg_id})")
                return True, msg_id
            if r.status_code == 429:
                wait_s = r.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(wait_s + 1)
                continue
            print(f"[ERROR] Telegram HTTP {r.status_code}: {redact_secrets(r.text[:200])}")
            return False, None
        except Exception as e:
            print(f"[WARN] Telegram exception ({attempt + 1}/3): {redact_secrets(e)}")
            time.sleep(2)
    return False, None


def pin_telegram_message(chat_id: str, message_id: int) -> tuple[bool, str]:
    """발송된 브리핑 메시지를 채널 상단에 무음 고정합니다."""
    if not TELEGRAM_BOT_TOKEN:
        return False, "TELEGRAM_BOT_TOKEN is not set"
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/pinChatMessage"
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "disable_notification": True,
    }
    for attempt in range(3):
        try:
            r = requests.post(api_url, data=payload, verify=False, timeout=(5, 12))
            if r.status_code == 200 and r.json().get("ok"):
                return True, "OK"
            if r.status_code == 429:
                wait_s = r.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(wait_s + 1)
                continue
            return False, f"HTTP {r.status_code}: {redact_secrets(r.text[:200])}"
        except Exception as e:
            if attempt < 2:
                time.sleep(2)
                continue
            return False, redact_secrets(e)
    return False, "pinChatMessage retries exhausted"


def _is_current_slot_already_handled() -> bool:
    """동일 3시간 KST 정시 슬롯(00/03/06/09/12/15/18/21시)에 이미 발송·실행 중인 다른 런이 있는지 확인합니다."""
    now_kst = datetime.now(KST)
    slot_h = (now_kst.hour // 3) * 3
    slot_start_utc = now_kst.replace(hour=slot_h, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    cutoff_utc = slot_start_utc - timedelta(seconds=120)

    cur_run_id = os.getenv("GITHUB_RUN_ID", "").strip()
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    try:
        r = requests.get(
            "https://api.github.com/repos/chartbook-v3/chartbook-news-bot/actions/workflows/news_digest.yml/runs?per_page=10",
            headers=headers,
            verify=False,
            timeout=(4, 8),
        )
        if r.status_code != 200:
            return False
        for run in r.json().get("workflow_runs", []):
            rid = str(run.get("id", ""))
            if cur_run_id and rid == cur_run_id:
                continue
            ca = run.get("created_at") or ""
            if not ca:
                continue
            try:
                ca_dt = datetime.fromisoformat(ca.replace("Z", "+00:00"))
            except Exception:
                continue
            if ca_dt < cutoff_utc:
                continue
            st = (run.get("status") or "").lower()
            conc = (run.get("conclusion") or "").lower()
            if st in ("in_progress", "queued") or (st == "completed" and conc == "success"):
                print(
                    f"[SKIP] Slot {now_kst.strftime('%Y-%m-%d')} {slot_h:02d}:00 KST already handled "
                    f"by run {rid} (status={st}, conclusion={conc})."
                )
                return True
    except Exception as e:
        print(f"[WARN] Slot dedup check failed (continuing): {e}")
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Chart Book News Brief (3-Hour Dynamic Digest)")
    parser.add_argument("--hours", type=float, default=3.0, help="요약 대상 시간 범위(시간)")
    parser.add_argument("--exact-slot", action="store_true", help="3시간 정시 슬롯 표기(예: 16:00~19:00 KST)")
    parser.add_argument("--skip-if-slot-sent", action="store_true", help="동일 3시간 정시 슬롯 기발송 시 중복 발송 생략")
    parser.add_argument("--dry-run", action="store_true", help="텔레그램 미발송, 콘솔 출력만 수행")
    parser.add_argument("--no-pin", action="store_true", help="발송 후 채널 상단 고정 생략")
    args = parser.parse_args()

    if args.skip_if_slot_sent and _is_current_slot_already_handled():
        return

    articles, news_cnt, excl_cnt = collect_recent_articles(hours=args.hours)
    excl_in_clusters = sum(1 for a in articles if a.get("is_exclusive"))
    print(
        f"[INFO] Collected articles (last {args.hours}h): "
        f"clusters={len(articles)} (news={news_cnt}, exclusive_repo={excl_cnt}, exclusive_tagged={excl_in_clusters})"
    )
    if not articles:
        print("[INFO] No articles found in window; skipping brief.")
        return

    id_map = {idx: art for idx, art in enumerate(articles, start=1)}
    digest = generate_dynamic_brief(articles, hours=args.hours)
    if not digest:
        print("[WARN] All Gemini models failed; falling back to rule-based top brief.")
        digest = build_fallback_brief(articles)

    window_label = _time_window_label(args.hours, exact_slot=args.exact_slot)
    msg, selected_cnt = render_brief(digest, id_map, window_label)
    if selected_cnt == 0:
        print("[WARN] Rendered brief had 0 valid items; skipping send.")
        sys.exit(1)

    ok, msg_id = send_telegram_html(msg, dry_run=args.dry_run)
    pin_ok = False
    if ok and not args.dry_run and not args.no_pin and PIN_MESSAGE_ENV and msg_id:
        pin_ok, pin_detail = pin_telegram_message(TELEGRAM_CHAT_ID, msg_id)
        if pin_ok:
            print(f"[PIN OK] chat={TELEGRAM_CHAT_ID} message_id={msg_id}")
        else:
            print(f"[PIN WARN] chat={TELEGRAM_CHAT_ID} message_id={msg_id} detail={pin_detail}")
    print(f"[BRIEF] sent={ok}, pinned={pin_ok}, message_id={msg_id}, selected={selected_cnt}, length={len(msg)}")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()

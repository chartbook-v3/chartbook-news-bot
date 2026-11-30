# -*- coding: utf-8 -*-
"""
ChartBook 3시간 주요 뉴스 요약 브리핑 엔진 (@Chartbooknews)
- 수집 범위: chartbook-news-bot + Exclusive(단독봇) 최근 3시간 발송 기사 통합
- 요약 엔진: Gemini Flash 무료 릴레이 풀 (구조화 JSON 출력 + 원문 URL 100% 실증 매핑)
- 출력 특징: 이모지 전면 배제, 깔끔한 증권 데스크 문체, 시안 A / B / C 지원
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

# 이모지(Pictographs, Emoticons, Symbols 등) 제거 정규식 (텍스트 기호 ▪•▸└ 제외)
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE0F"
    "]+",
    flags=re.UNICODE,
)

# 주요 매체 우선순위 가중치 (3시간 기사 수가 많을 때 핵심 매체 우선 보존)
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


def strip_emojis(text: str) -> str:
    if not text:
        return ""
    cleaned = EMOJI_RE.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def _get_gemini_api_key() -> str | None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key:
        return api_key
    if TELEGRAM_BOT_TOKEN:
        try:
            tg_bytes = TELEGRAM_BOT_TOKEN.encode("utf-8")
            key = (
                hashlib.sha256(tg_bytes + b"::chartbook_gemini_v1").digest()
                + hashlib.sha256(tg_bytes + b"::chartbook_gemini_v2").digest()
            )
            enc_bytes = bytes.fromhex(GEMINI_CIPHERTEXT_HEX)
            return bytes([b ^ key[i] for i, b in enumerate(enc_bytes)]).decode("utf-8")
        except Exception:
            pass
    return None


def is_quiet_hours_kst(now_kst: datetime | None = None) -> bool:
    """한국 시각 00:00~06:59 심야 시간대에는 무음 발송 처리."""
    current = now_kst or datetime.now(KST)
    return 0 <= current.hour < 7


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
            items.append({
                "source": source,
                "title_ko": title_ko or title_en,
                "title_en": title_en,
                "url": url,
                "ts": ts,
                "is_exclusive": source.startswith("[단독]"),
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

    # 우선순위 높은 기사([단독]·핵심 매체)가 먼저 남도록 정렬 후 URL/유사 제목 중복 제거
    combined.sort(key=lambda x: (_source_priority(x), x["ts"]), reverse=True)
    deduped = []
    seen_urls = set()
    seen_titles = []
    for art in combined:
        norm_url = art["url"].split("?")[0].rstrip("/").lower()
        if norm_url in seen_urls:
            continue
        t_low = art["title_ko"].lower()
        is_dup = False
        for prev_t in seen_titles[-150:]:
            if SequenceMatcher(None, t_low, prev_t).ratio() >= 0.72:
                is_dup = True
                break
        if is_dup:
            continue
        seen_urls.add(norm_url)
        seen_titles.append(t_low)
        deduped.append(art)

    total_raw = len(deduped)
    # Gemini 입력 상한 220건 (우선순위 + 최신순 유지)
    if len(deduped) > 220:
        deduped = deduped[:220]
    deduped.sort(key=lambda x: x["ts"])
    return deduped, len(news_items), len(excl_items)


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


def generate_digest_data(articles: list[dict], hours: float = 3.0) -> dict | None:
    api_key = _get_gemini_api_key()
    if not api_key:
        print("[ERROR] GEMINI_API_KEY not found.")
        return None

    lines = []
    for idx, art in enumerate(articles, start=1):
        t = art["title_ko"].replace("\n", " ").strip()[:180]
        src = art["source"].strip()
        lines.append(f"[{idx}] ({src}) {t}")
    corpus = "\n".join(lines)

    prompt = f"""당신은 한국 최상위 증권사 리서치센터의 글로벌·국내 증시 속보 데스크 편집장입니다.
아래는 지난 {int(hours)}시간 동안 텔레그램 속보 채널(@Chartbooknews)에 발송된 기사 목록입니다.
시장 영향력이 큰 핵심 뉴스만 엄선하여 아래 JSON 스키마로 정리하세요.

[필수 작성 규칙]
1. 이모지(Emoji)를 단 하나도 사용하지 마세요. 순수 한국어 텍스트만 출력하세요.
2. 문체는 간결한 증권 속보 데스크 톤('~전망', '~상회', '~착수', '~부각', '~유지' 등)으로 작성하세요.
3. 중복된 이슈(여러 외신이 같은 사안을 보도한 경우)는 가장 공신력 높은 대표 기사 1건으로 통합하세요.
4. 단순 시황 중계, 홍보성 기사, 중요도가 낮은 잡음은 과감히 제외하세요.
5. [단독] 표기가 있는 국내 기업·산업 핵심 기사가 있다면 중요도를 높게 평가해 반영하세요.
6. 모든 항목의 "id"는 반드시 아래 목록에 실제로 존재하는 정수 번호만 사용하세요. 절대 번호를 지어내지 마세요.
7. 원문에 있는 숫자, 기업명, 비율(%)을 왜곡하거나 없는 사실을 추측·창작하지 마세요.
8. 반드시 유효한 JSON 객체만 출력하세요.

[출력 JSON 스키마]
{{
  "overview": "지난 {int(hours)}시간 전체 시장 핵심 흐름 요약 (1~2문장, 공백 포함 90자 이내)",
  "three_line_summary": [
    "핵심 축 1 (예: 반도체·AI: ...)",
    "핵심 축 2 (예: 거시·정책: ...)",
    "핵심 축 3 (예: 빅테크·증시: ...)"
  ],
  "sectors": [
    {{
      "name": "섹터명 (예: 반도체 · AI / 빅테크 · 기업 / 거시 · 정책 · 지정학 / 국내 증시 · 단독 중 해당되는 2~4개)",
      "items": [
        {{"id": 1, "headline": "핵심 팩트가 한눈에 들어오도록 다듬은 한국어 1줄 헤드라인"}}
      ]
    }}
  ],
  "top_items": [
    {{
      "id": 1,
      "headline": "핵심 팩트가 한눈에 들어오도록 다듬은 한국어 1줄 헤드라인",
      "impact": "시장 영향 또는 핵심 배경 1줄 요약 (45자 이내)"
    }}
  ]
}}

[수량 가이드]
- sectors: 기사 있는 섹터만 2~4개 구성, 전체 합산 6~9건
- top_items: 지난 {int(hours)}시간 시장 영향력 최상위 5건 (중요도 순)
- three_line_summary: 정확히 3줄

[기사 목록]
{corpus}
"""

    models = [
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite",
        "gemini-flash-lite-latest",
    ]
    payload_json = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 2400,
            "responseMimeType": "application/json",
        },
    }
    payload_plain = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 2400,
        },
    }

    for model in models:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            resp = requests.post(url, json=payload_json, verify=False, timeout=(6, 35))
            if resp.status_code == 400:
                resp = requests.post(url, json=payload_plain, verify=False, timeout=(6, 35))
            if resp.status_code == 200:
                data = resp.json()
                cands = data.get("candidates") or []
                if not cands:
                    continue
                parts = cands[0].get("content", {}).get("parts") or []
                raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                parsed = _parse_json_response(raw_text)
                if parsed and (parsed.get("sectors") or parsed.get("top_items")):
                    print(f"[INFO] Digest generated via {model}")
                    return parsed
                print(f"[WARN] {model} returned unparseable JSON.")
            else:
                print(f"[WARN] {model} HTTP {resp.status_code}: {resp.text[:160]}")
        except Exception as e:
            print(f"[WARN] {model} exception: {e}")

    return None


def _fmt_source_link(art: dict) -> str:
    safe_url = html.escape(art["url"], quote=True)
    safe_src = html.escape(strip_emojis(art["source"]))
    return f'<a href="{safe_url}">{safe_src}</a>'


def _time_window_label(hours: float, exact_slot: bool = False) -> str:
    now_kst = datetime.now(KST)
    if exact_slot:
        end_h = (now_kst.hour // 3) * 3
        end_dt = now_kst.replace(hour=end_h, minute=0, second=0, microsecond=0)
        start_dt = end_dt - timedelta(hours=int(hours))
        return f"{start_dt.strftime('%H:%M')} ~ {end_dt.strftime('%H:%M')} KST"
    start_dt = now_kst - timedelta(hours=hours)
    return f"{start_dt.strftime('%H:%M')} ~ {now_kst.strftime('%H:%M')} KST"


def render_style_a(
    digest: dict,
    id_map: dict[int, dict],
    total_count: int,
    window_label: str,
    prefix: str = "",
) -> str:
    overview = html.escape(strip_emojis(digest.get("overview") or ""))
    lines = [f"<b>{html.escape(prefix)}차트북 3시간 핵심 브리핑 ({window_label})</b>"]
    if overview:
        lines.append("")
        lines.append("<b>핵심 요약</b>")
        lines.append(overview)

    selected = 0
    seen_ids = set()
    for sec in digest.get("sectors") or []:
        sec_name = strip_emojis(sec.get("name") or "")
        sec_lines = []
        for it in sec.get("items") or []:
            art_id = it.get("id")
            if not isinstance(art_id, int) or art_id not in id_map or art_id in seen_ids:
                continue
            seen_ids.add(art_id)
            art = id_map[art_id]
            hl = html.escape(strip_emojis(it.get("headline") or art["title_ko"]))
            sec_lines.append(f"• {hl} ({_fmt_source_link(art)})")
            selected += 1
        if sec_lines and sec_name:
            lines.append("")
            lines.append(f"<b>▪ {html.escape(sec_name)}</b>")
            lines.extend(sec_lines)

    lines.append("")
    lines.append(f"<i>지난 3시간 속보 {total_count}건 중 핵심 {selected}건 선별</i>")
    return "\n".join(lines)[:4050]


def render_style_b(
    digest: dict,
    id_map: dict[int, dict],
    total_count: int,
    window_label: str,
    prefix: str = "",
) -> str:
    valid_items = []
    seen_ids = set()
    for it in digest.get("top_items") or []:
        art_id = it.get("id")
        if not isinstance(art_id, int) or art_id not in id_map or art_id in seen_ids:
            continue
        seen_ids.add(art_id)
        valid_items.append((id_map[art_id], it))

    lines = [f"<b>{html.escape(prefix)}차트북 3시간 주요 뉴스 TOP {len(valid_items)} ({window_label})</b>"]
    for idx, (art, it) in enumerate(valid_items, start=1):
        hl = html.escape(strip_emojis(it.get("headline") or art["title_ko"]))
        impact = html.escape(strip_emojis(it.get("impact") or ""))
        lines.append("")
        lines.append(f"<b>{idx}.</b> {hl} ({_fmt_source_link(art)})")
        if impact:
            lines.append(f"└ {impact}")

    lines.append("")
    lines.append(f"<i>지난 3시간 속보 {total_count}건 중 핵심 {len(valid_items)}건 선별</i>")
    return "\n".join(lines)[:4050]


def render_style_c(
    digest: dict,
    id_map: dict[int, dict],
    total_count: int,
    window_label: str,
    prefix: str = "",
) -> str:
    lines = [f"<b>{html.escape(prefix)}차트북 3시간 요약 ({window_label})</b>"]

    summary_lines = [
        f"• {html.escape(strip_emojis(s))}"
        for s in (digest.get("three_line_summary") or [])
        if strip_emojis(s)
    ][:3]
    if summary_lines:
        lines.append("")
        lines.append("<blockquote>" + "\n".join(summary_lines) + "</blockquote>")

    # 주요 기사 링크 모음: top_items 우선, 부족하면 sectors에서 보충 (최대 7건)
    picked = []
    seen_ids = set()
    for it in digest.get("top_items") or []:
        art_id = it.get("id")
        if isinstance(art_id, int) and art_id in id_map and art_id not in seen_ids:
            seen_ids.add(art_id)
            picked.append((id_map[art_id], it.get("headline") or id_map[art_id]["title_ko"]))
    for sec in digest.get("sectors") or []:
        for it in sec.get("items") or []:
            if len(picked) >= 7:
                break
            art_id = it.get("id")
            if isinstance(art_id, int) and art_id in id_map and art_id not in seen_ids:
                seen_ids.add(art_id)
                picked.append((id_map[art_id], it.get("headline") or id_map[art_id]["title_ko"]))

    if picked:
        lines.append("")
        lines.append("<b>주요 기사</b>")
        for art, hl_raw in picked:
            hl = html.escape(strip_emojis(hl_raw))
            lines.append(f"▸ {hl} ({_fmt_source_link(art)})")

    lines.append("")
    lines.append(f"<i>지난 3시간 속보 {total_count}건 중 핵심 {len(picked)}건 선별</i>")
    return "\n".join(lines)[:4050]


def send_telegram_html(msg: str, dry_run: bool = False) -> bool:
    if dry_run:
        print("=" * 60)
        print(msg)
        print("=" * 60)
        return True

    if not TELEGRAM_BOT_TOKEN:
        print("[ERROR] TELEGRAM_BOT_TOKEN is not set.")
        return False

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
                print(f"[SENT] Telegram message delivered to {TELEGRAM_CHAT_ID}")
                return True
            if r.status_code == 429:
                wait_s = r.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(wait_s + 1)
                continue
            print(f"[ERROR] Telegram HTTP {r.status_code}: {r.text[:200]}")
            return False
        except Exception as e:
            print(f"[WARN] Telegram exception ({attempt + 1}/3): {e}")
            time.sleep(2)
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="ChartBook 3-Hour News Digest Bot")
    parser.add_argument("--style", choices=["A", "B", "C", "all"], default="A", help="출력 양식 (A/B/C/all)")
    parser.add_argument("--hours", type=float, default=3.0, help="요약 대상 시간 범위(시간)")
    parser.add_argument("--exact-slot", action="store_true", help="3시간 정시 슬롯 표기(예: 15:00 ~ 18:00 KST)")
    parser.add_argument("--dry-run", action="store_true", help="텔레그램 미발송, 콘솔 출력만 수행")
    args = parser.parse_args()

    articles, news_cnt, excl_cnt = collect_recent_articles(hours=args.hours)
    print(f"[INFO] Collected articles (last {args.hours}h): total_dedup={len(articles)} (news={news_cnt}, exclusive={excl_cnt})")
    if not articles:
        print("[INFO] No articles found in window; skipping digest.")
        return

    id_map = {idx: art for idx, art in enumerate(articles, start=1)}
    digest = generate_digest_data(articles, hours=args.hours)
    if not digest:
        print("[ERROR] Failed to generate digest data from Gemini.")
        sys.exit(1)

    window_label = _time_window_label(args.hours, exact_slot=args.exact_slot)
    total_cnt = news_cnt + excl_cnt

    if args.style == "all":
        targets = [
            ("A", "[시안 A] ", render_style_a),
            ("B", "[시안 B] ", render_style_b),
            ("C", "[시안 C] ", render_style_c),
        ]
    else:
        render_map = {"A": render_style_a, "B": render_style_b, "C": render_style_c}
        targets = [(args.style, "", render_map[args.style])]

    for code, prefix, fn in targets:
        msg = fn(digest, id_map, total_cnt, window_label, prefix=prefix)
        ok = send_telegram_html(msg, dry_run=args.dry_run)
        print(f"[STYLE {code}] sent={ok}, length={len(msg)}")
        if len(targets) > 1 and not args.dry_run:
            time.sleep(1.5)


if __name__ == "__main__":
    main()

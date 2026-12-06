# -*- coding: utf-8 -*-
"""
almond_cave/scout_digest.py
---------------------------
Scheduled 3-hour (Mon-Fri) / 2x daily (Sat-Sun) Thai US-Market Financial News Digest
for Telegram Channel + DM, powered by Gemini API (Free Tier) + Pillow 9:16 Breaking News card.

Schedule (Asia/Bangkok, UTC+7):
- Mon-Fri: 00:00, 03:00, 06:00, 09:00, 12:00, 15:00, 18:00, 21:00
- Sat-Sun: 12:00, 18:00
"""

import os
import re
import io
import sys
import json
import time
import textwrap
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus

import requests

try:
    import yfinance as yf
except Exception:
    yf = None

try:
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
except Exception:
    Image = None

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "digest_state.json"

# Load local .env if present
for env_candidate in [BASE_DIR / ".env", BASE_DIR / "telegram_relay" / ".env"]:
    if env_candidate.exists():
        for raw_ln in env_candidate.read_text(encoding="utf-8").splitlines():
            ln = raw_ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", os.getenv("DEST_CHAT_ID", "")).strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

BKK = timezone(timedelta(hours=7))
THAI_MONTHS = [
    "", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
    "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.",
]
THAI_WEEKDAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]

WEEKDAY_SLOTS = [0, 3, 6, 9, 12, 15, 18, 21]
WEEKEND_SLOTS = [12, 18]

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------------------------------------------------------------------------
# Schedule & State Management
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "last_slot_key": "",
        "last_sent_iso": "",
        "recent_headlines": [],
        "recent_urls": [],
    }


def save_state(state: dict):
    state["recent_headlines"] = (state.get("recent_headlines") or [])[-80:]
    state["recent_urls"] = (state.get("recent_urls") or [])[-120:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def get_due_slot(now_bkk: datetime, window_minutes: int = 55) -> tuple[str, int] | None:
    """Return (slot_key, slot_hour) if now_bkk is within [slot, slot + window_minutes]."""
    slots = WEEKDAY_SLOTS if now_bkk.weekday() < 5 else WEEKEND_SLOTS
    for h in slots:
        slot_dt = now_bkk.replace(hour=h, minute=0, second=0, microsecond=0)
        diff_min = (now_bkk - slot_dt).total_seconds() / 60.0
        if -5.0 <= diff_min <= window_minutes:
            slot_key = slot_dt.strftime("%Y-%m-%d_%H:00")
            return slot_key, h
    return None


def get_next_scheduled_slot(now_bkk: datetime) -> datetime:
    """Compute the exact next scheduled slot datetime in Asia/Bangkok."""
    for day_offset in range(0, 4):
        d = (now_bkk + timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        slots = WEEKDAY_SLOTS if d.weekday() < 5 else WEEKEND_SLOTS
        for h in slots:
            cand = d.replace(hour=h)
            if cand > now_bkk + timedelta(seconds=30):
                return cand
    return now_bkk + timedelta(hours=3)


def format_thai_date(dt_bkk: datetime) -> str:
    return f"{dt_bkk.day} {THAI_MONTHS[dt_bkk.month]} {dt_bkk.year + 543}"


def get_slot_editorial_focus(now_bkk: datetime, slot_hour: int) -> str:
    wd = now_bkk.weekday()
    if wd >= 5:
        extra = " (รอบเที่ยงวันเสาร์ให้เก็บข่าวช่วงท้ายตลาดสหรัฐฯ คืนวันศุกร์และข่าวหลังปิดด้วย)" if (wd == 5 and slot_hour == 12) else ""
        return (
            f"รอบสุดสัปดาห์ ({THAI_WEEKDAYS[wd]} {slot_hour:02d}:00 น.){extra}: "
            "ถ้ายกราคาปิดวันศุกร์ให้เขียนวันที่กำกับชัดเจน ส่วนราคา Bitcoin ให้ระบุเวลาไทยที่เช็กจริง"
        )
    if slot_hour == 6:
        return "รอบ 06:00 น.: เน้นราคาปิดตลาดหุ้นสหรัฐฯ และแยกข่าวหลังปิดตลาด (After-hours) ให้ชัด"
    if slot_hour in (9, 12):
        return f"รอบ {slot_hour:02d}:00 น.: เน้นข่าวข้ามคืนและตลาดฝั่งเอเชียที่กระทบหุ้นสหรัฐฯ"
    if slot_hour in (15, 18):
        return f"รอบ {slot_hour:02d}:00 น.: เน้นตลาดยุโรป ฟิวเจอร์สสหรัฐฯ และสิ่งที่ตลาดรอก่อนสหรัฐฯ เปิด"
    return (
        f"รอบ {slot_hour:02d}:00 น.: ต้องตรวจสถานะตลาดสหรัฐฯ จริงจาก Market Snapshot ก่อนรายงาน "
        "(ระบุให้ชัดว่าตอนนี้ตลาดอยู่ช่วงฟิวเจอร์ส / ก่อนเปิด / ระหว่างวัน / ราคาปิด / หลังปิด / วันหยุด หรือปิดเร็ว)"
    )


# ---------------------------------------------------------------------------
# Live Market Data Snapshot (yfinance)
# ---------------------------------------------------------------------------

def collect_market_snapshot(now_bkk: datetime) -> dict:
    """Collect real-time/latest quotes for US equities, yields, FX, gold, oil, BTC & marketState."""
    tickers = {
        "S&P 500": "^GSPC",
        "Nasdaq": "^IXIC",
        "S&P 500 Futures": "ES=F",
        "Nasdaq 100 Futures": "NQ=F",
        "US 2Y Treasury Futures": "ZT=F",
        "US 10Y Yield": "^TNX",
        "DXY (US Dollar)": "DX-Y.NYB",
        "Gold (WTI/Comex)": "GC=F",
        "WTI Crude Oil": "CL=F",
        "Bitcoin (BTC)": "BTC-USD",
        "NVDA": "NVDA",
        "TSM": "TSM",
        "AVGO": "AVGO",
        "GOOGL": "GOOGL",
        "MSFT": "MSFT",
        "META": "META",
        "AMZN": "AMZN",
        "AAPL": "AAPL",
        "TSLA": "TSLA",
    }
    snap = {
        "checked_at_bkk": now_bkk.strftime("%Y-%m-%d %H:%M น."),
        "us_market_state": "UNKNOWN",
        "assets": {},
    }
    if yf is None:
        return snap

    for label, sym in tickers.items():
        try:
            t = yf.Ticker(sym)
            info = {}
            try:
                info = t.fast_info or {}
            except Exception:
                info = {}
            price = info.get("lastPrice") or info.get("regularMarketPrice")
            prev = info.get("previousClose") or info.get("regularMarketPreviousClose")
            if price is None:
                hist = t.history(period="5d")
                if not hist.empty:
                    price = float(hist["Close"].iloc[-1])
                    if len(hist) >= 2:
                        prev = float(hist["Close"].iloc[-2])
            if price is None:
                continue
            chg_pct = ((price - prev) / prev * 100.0) if (prev and prev != 0) else None
            entry = {
                "symbol": sym,
                "price": round(float(price), 2),
                "change_pct": round(float(chg_pct), 2) if chg_pct is not None else None,
            }
            if sym == "^GSPC":
                try:
                    full_info = t.info or {}
                    snap["us_market_state"] = full_info.get("marketState", "UNKNOWN")
                except Exception:
                    pass
            if sym == "BTC-USD":
                entry["checked_at_bkk"] = now_bkk.strftime("%H:%M น. %d/%m/%Y")
            snap["assets"][label] = entry
        except Exception:
            continue
    return snap


# ---------------------------------------------------------------------------
# Multi-Source News & X Public Check
# ---------------------------------------------------------------------------

def _parse_rss_feed(url: str, source_tag: str, max_items: int = 12, timeout: int = 10) -> list[dict]:
    items = []
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=timeout)
        if r.status_code != 200 or not r.text.strip():
            return []
        root = ET.fromstring(r.content)
        # Support RSS <item> and Atom <entry>
        nodes = root.findall(".//item")
        if not nodes:
            nodes = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for node in nodes[:max_items]:
            title = (node.findtext("title") or node.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
            link = (node.findtext("link") or "").strip()
            if not link:
                link_el = node.find("{http://www.w3.org/2005/Atom}link")
                if link_el is not None:
                    link = (link_el.attrib.get("href") or "").strip()
            desc = (
                node.findtext("description")
                or node.findtext("{http://www.w3.org/2005/Atom}summary")
                or ""
            )
            desc = re.sub(r"<[^>]+>", " ", desc)
            desc = re.sub(r"\s+", " ", desc).strip()[:400]
            pub_raw = (
                node.findtext("pubDate")
                or node.findtext("{http://www.w3.org/2005/Atom}updated")
                or ""
            ).strip()
            pub_dt = None
            if pub_raw:
                try:
                    pub_dt = parsedate_to_datetime(pub_raw)
                    if pub_dt.tzinfo is None:
                        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    try:
                        pub_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                    except Exception:
                        pub_dt = None
            if title and link:
                items.append({
                    "source": source_tag,
                    "title": title,
                    "summary": desc,
                    "url": link,
                    "published_utc": pub_dt.astimezone(timezone.utc).isoformat() if pub_dt else "",
                    "published_ts": pub_dt.timestamp() if pub_dt else 0.0,
                })
    except Exception:
        pass
    return items


def _check_x_public_accounts() -> tuple[list[dict], bool]:
    """Attempt best-effort public X feed check for @WatcherGuru, @DeItaone, @AnnaEconomist."""
    handles = [
        ("WatcherGuru", "X_Headline_Aggregator"),
        ("DeItaone", "X_Headline_Aggregator"),
        ("AnnaEconomist", "X_Economist_Commentary"),
    ]
    nitter_mirrors = [
        "https://xcancel.com/{h}/rss",
        "https://nitter.poast.org/{h}/rss",
    ]
    results = []
    any_ok = False
    for handle, role in handles:
        fetched = []
        for tmpl in nitter_mirrors:
            url = tmpl.format(h=handle)
            fetched = _parse_rss_feed(url, f"X @{handle} ({role})", max_items=5, timeout=5)
            if fetched:
                any_ok = True
                break
        if fetched:
            results.extend(fetched)
    return results, any_ok


def _normalize_title_key(title: str) -> str:
    # Strip trailing " - Reuters" / " - CNBC" / " - Bloomberg" to catch Yahoo syndication duplicates
    t = re.sub(r"\s*[-|–]\s*(Reuters|CNBC|Bloomberg|Yahoo Finance).*$", "", title, flags=re.I)
    t = re.sub(r"[^a-z0-9ก-๙]+", "", t.lower())
    return t[:75]


def fetch_og_image(url: str) -> str | None:
    if not url or "news.google.com" in url:
        return None
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=8, allow_redirects=True)
        if r.status_code != 200:
            return None
        html = r.text[:60000]
        for pat in [
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
        ]:
            m = re.search(pat, html, flags=re.I)
            if m and m.group(1).startswith("http"):
                return m.group(1)
    except Exception:
        pass
    return None


def collect_news_bundle(last_sent_iso: str, recent_urls: list[str]) -> tuple[list[dict], bool]:
    """Collect fresh news from Yahoo Finance, CNBC, Reuters, Bloomberg, Fed, SEC & public X."""
    feeds = [
        ("https://finance.yahoo.com/news/rssindex", "Yahoo Finance", 15),
        ("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "CNBC Top News", 12),
        ("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "CNBC Economy", 10),
        ("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910", "CNBC Tech", 10),
        (f"https://news.google.com/rss/search?q={quote_plus('site:reuters.com/markets OR site:reuters.com/business when:1d')}&hl=en-US&gl=US&ceid=US:en", "Reuters", 14),
        (f"https://news.google.com/rss/search?q={quote_plus('site:bloomberg.com markets OR fed OR stocks OR ai when:1d')}&hl=en-US&gl=US&ceid=US:en", "Bloomberg (Headline/Snippet Only)", 12),
        ("https://www.federalreserve.gov/feeds/press_all.xml", "Federal Reserve Official", 6),
        ("https://www.sec.gov/news/pressreleases.rss", "SEC Official", 6),
    ]

    raw_items = []
    for url, tag, limit in feeds:
        raw_items.extend(_parse_rss_feed(url, tag, max_items=limit, timeout=10))

    x_items, x_ok = _check_x_public_accounts()
    raw_items.extend(x_items)

    # Filter freshness: prefer items newer than last_sent_iso (or last 18h fallback)
    now_ts = time.time()
    cutoff_ts = now_ts - 18 * 3600
    if last_sent_iso:
        try:
            last_dt = datetime.fromisoformat(last_sent_iso)
            # Allow 3h overlap so material updates to ongoing stories can still be caught
            cutoff_ts = max(now_ts - 24 * 3600, last_dt.timestamp() - 3 * 3600)
        except Exception:
            pass

    seen_keys = set()
    recent_url_set = set(recent_urls or [])
    cleaned = []
    # Sort newest first
    raw_items.sort(key=lambda x: x.get("published_ts", 0.0), reverse=True)
    for it in raw_items:
        ts = it.get("published_ts", 0.0)
        if ts > 0 and ts < cutoff_ts:
            continue
        k = _normalize_title_key(it["title"])
        if not k or k in seen_keys:
            continue
        seen_keys.add(k)
        it["already_sent_url"] = it["url"] in recent_url_set
        cleaned.append(it)
        if len(cleaned) >= 45:
            break

    # Try fetching og:image for top 6 non-Google-News candidates for the 9:16 card
    for it in cleaned[:8]:
        if "news.google.com" not in it["url"] and "federalreserve.gov" not in it["url"]:
            img = fetch_og_image(it["url"])
            if img:
                it["og_image"] = img
                break

    return cleaned, x_ok


# ---------------------------------------------------------------------------
# Gemini Free Tier Synthesis
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """คุณคือนักวิเคราะห์และผู้สื่อข่าวการเงินมืออาชีพที่เขียนสรุปข่าวให้คนไทยที่ลงทุนหุ้นสหรัฐฯ อ่านจบใน 3–5 นาที
ใช้ภาษาไทยที่เป็นธรรมชาติเหมือนเพื่อนที่ตามตลาดจริงมาเล่าให้ฟัง ชัดเจน ตรงประเด็น ไม่เวิ่นเว้อ ห้ามเดาเนื้อหาหลัง paywall และห้ามแต่งตัวเลขเองเด็ดขาด (อ้างอิงเฉพาะข้อมูลจริงที่ให้ไปใน JSON เท่านั้น)

กฎโครงสร้างที่ต้องปฏิบัติตาม 100%:
1. ขึ้นต้นบรรทัดแรกตรงตามรูปแบบนี้เป๊ะ:
📌 ข่าวลงทุนรอบ [เวลาไทย เช่น 18:00 น.] | [วัน เดือน ปี ไทย]
2. บรรทัดถัดมา: สรุปภาพรวมหนึ่งประโยค เปิดด้วยเรื่องสำคัญที่สุด และบอกทันทีว่าทำไมคนถือหุ้นสหรัฐฯ ต้องสนใจ
3. เรียงข่าวสำคัญที่สุดขึ้นก่อน (3–5 ข่าวที่มีน้ำหนักจริง ตัดข่าวหยุมหยิมทิ้ง) แต่ละข่าวใช้พาดหัวสั้น ตามด้วย 5 บรรทัดมีเลข 1–5 ชัดเจน:
   1. เกิดอะไรขึ้น และมีอะไรที่เราเพิ่งรู้ในรอบนี้
   2. ตัวเลขจริงเท่าไร เทียบกับอะไร (เช่น เทียบตลาดคาด / ไตรมาสก่อน / ปีก่อน) — เช็กหน่วย %, จุดเปอร์เซ็นต์, basis points (bps) ให้ถูก
   3. อะไรเป็นสาเหตุ และมีหลักฐานอะไร (ถ้ายังไม่รู้ให้บอกตรง ๆ)
   4. หุ้นหรือสินทรัพย์ที่เกี่ยวข้องขยับอย่างไร ระบุสถานะให้ชัด (ฟิวเจอร์ส / ก่อนเปิด / ระหว่างวัน / ราคาปิด / หลังปิด)
   5. คนถือหุ้นควรตามอะไรต่อ พร้อมลิงก์ตรงไปยังข่าวหรือประกาศต้นทาง 1–2 ลิงก์
4. หัวข้อถัดมา:
📌 กระทบอะไรบ้าง
เลือกข่าวใหญ่ที่สุดของรอบมาเจาะเพิ่ม ตอบ 4 ข้อสั้น ๆ:
   1. ข้อเท็จจริงใหม่ข้อไหนเปลี่ยนภาพที่ตลาดเคยคาดไว้
   2. ก่อนข่าวออกกับหลังข่าวออก ราคาเคลื่อนไหวอย่างไร (ถ้าหุ้นลงมาก่อนข่าว ให้บอกลำดับเวลาตามจริง)
   3. ข่าวนี้กระทบรายได้ ต้นทุน กำไร กระแสเงินสด หรือดอกเบี้ยของใคร ผ่านอะไร
   4. ตัวเลขหรือเหตุการณ์ถัดไปอะไรจะยืนยันหรือหักล้างมุมนี้ (ใส่วันและเวลาไทยถ้ารู้กำหนดแล้ว)
5. กฎความถูกต้อง:
   - แยก "ข้อเท็จจริงที่ยืนยันแล้ว" ออกจาก "มุมวิเคราะห์" ให้ชัด
   - ถ้า Yahoo นำข่าว Reuters มาลง ให้นับเป็นข่าวต้นทางเดียวกัน ไม่ซ้ำ
   - ถ้ามีโพสต์ X ให้แยกชัดว่าเป็นโพสต์รวมพาดหัว / ความเห็นนักเศรษฐศาสตร์ / ประกาศทางการ
   - อย่าให้ข่าวซ้ำกับ `recently_sent_headlines` เว้นแต่มีข้อมูลใหม่ชัดเจน (และต้องระบุว่าเพิ่มอะไร)
   - ถ้าไม่มีข่าวใหม่ที่มีน้ำหนักจริง ให้ตอบสั้น ๆ ว่า: "รอบนี้ยังไม่มีข่าวใหม่ที่เปลี่ยนภาพตลาด" แล้วบอกว่านัดหมายสำคัญถัดไปคืออะไร
6. บรรทัดท้ายสุดของคำตอบ (แยกด้วยตัวคั่น `===CARD_JSON===`) ให้ส่ง JSON 1 ก้อนสำหรับสร้างภาพ BREAKING NEWS แนวตั้ง 9:16 ของข่าวเด่นที่สุด:
===CARD_JSON===
{
  "headline_th": "พาดหัวไทยสั้นไม่เกิน 45 ตัวอักษร อ่านบนมือถือชัด",
  "metric_big": "ตัวเลขเด่นสั้นๆ เช่น +4.2% หรือ 4.35% หรือ $95,200",
  "metric_compare": "ฐานเปรียบเทียบสั้นๆ เช่น เทียบคาด 4.25% หรือ ปิดตลาด 6 ธ.ค.",
  "why_matters": "คำอธิบาย 1 บรรทัดไม่เกิน 75 ตัวอักษรว่าตัวเลขนี้สำคัญอย่างไร",
  "source": "แหล่งข่าว เช่น Reuters / CNBC / Fed",
  "image_url": "ใส่ og_image URL จากข่าวเด่นถ้ามี หรือค่าว่าง"
}
"""


def generate_digest_with_gemini(
    now_bkk: datetime,
    slot_hour: int,
    market_snap: dict,
    news_items: list[dict],
    x_ok: bool,
    recent_headlines: list[str],
) -> tuple[str, dict | None]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not set.")

    slot_label = f"{slot_hour:02d}:00 น."
    date_label = format_thai_date(now_bkk)
    editorial_focus = get_slot_editorial_focus(now_bkk, slot_hour)

    user_payload = {
        "slot_header_required": f"📌 ข่าวลงทุนรอบ {slot_label} | {date_label}",
        "editorial_focus": editorial_focus,
        "x_public_accessible": x_ok,
        "market_snapshot": market_snap,
        "recently_sent_headlines_avoid_repeating": recent_headlines[-25:],
        "news_candidates": news_items[:35],
    }

    models = [
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-flash-latest",
    ]
    last_err = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        body = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": json.dumps(user_payload, ensure_ascii=False)}],
                }
            ],
            "generationConfig": {
                "temperature": 0.25,
                "maxOutputTokens": 4096,
            },
        }
        for attempt in range(2):
            try:
                r = requests.post(url, json=body, timeout=90)
                if r.status_code in (429, 503) and attempt == 0:
                    time.sleep(3)
                    continue
                if r.status_code != 200:
                    last_err = f"{model} HTTP {r.status_code}: {r.text[:250]}"
                    break
                data = r.json()
                cands = data.get("candidates") or []
                if not cands:
                    last_err = f"{model} empty candidates"
                    break
                parts = cands[0].get("content", {}).get("parts") or []
                full_text = "".join(p.get("text", "") for p in parts).strip()
                if not full_text:
                    last_err = f"{model} empty text"
                    break

                card_meta = None
                digest_text = full_text
                if "===CARD_JSON===" in full_text:
                    digest_part, json_part = full_text.split("===CARD_JSON===", 1)
                    digest_text = digest_part.strip()
                    json_part = re.sub(r"^```(?:json)?\s*|\s*```$", "", json_part.strip(), flags=re.I)
                    m_obj = re.search(r"\{.*\}", json_part, flags=re.S)
                    if m_obj:
                        try:
                            card_meta = json.loads(m_obj.group(0))
                        except Exception:
                            card_meta = None
                print(f"[Digest] Generated cleanly with {model}")
                return digest_text, card_meta
            except Exception as e:
                last_err = f"{model} exception: {e}"
                break

    raise RuntimeError(f"Gemini generation failed: {last_err}")


# ---------------------------------------------------------------------------
# 9:16 Vertical BREAKING NEWS Card Generator (Pillow + Thai Font)
# ---------------------------------------------------------------------------

def _find_thai_font(bold: bool = False) -> str | None:
    candidates = (
        [
            "/usr/share/fonts/truetype/noto/NotoSansThai-Bold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansThai-Bold.ttf",
            "/usr/share/fonts/truetype/tlwg/Sarabun-Bold.ttf",
            "/usr/share/fonts/truetype/tlwg/Garuda-Bold.ttf",
            "C:/Windows/Fonts/LeelUIsl.ttf",
            "C:/Windows/Fonts/leelawdb.ttf",
            "C:/Windows/Fonts/tahoma.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansThai-Regular.ttf",
            "/usr/share/fonts/truetype/tlwg/Sarabun-Regular.ttf",
            "/usr/share/fonts/truetype/tlwg/Garuda.ttf",
            "C:/Windows/Fonts/leelawad.ttf",
            "C:/Windows/Fonts/tahoma.ttf",
        ]
    )
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _wrap_text_px(draw: "ImageDraw.ImageDraw", text: str, font, max_w: int) -> list[str]:
    """Pixel-accurate wrapping that handles both Thai (no spaces) and English cleanly."""
    lines = []
    cur = ""
    tokens = re.findall(r"\S+\s*", text.strip())
    for tok in tokens:
        if draw.textlength(cur + tok, font=font) <= max_w:
            cur += tok
        else:
            if cur.strip():
                lines.append(cur.strip())
            # If single Thai token exceeds max_w, break by char
            if draw.textlength(tok, font=font) > max_w:
                buf = ""
                for ch in tok:
                    if draw.textlength(buf + ch, font=font) <= max_w:
                        buf += ch
                    else:
                        if buf.strip():
                            lines.append(buf.strip())
                        buf = ch
                cur = buf
            else:
                cur = tok
    if cur.strip():
        lines.append(cur.strip())
    return lines


def render_breaking_news_card(card: dict, now_bkk: datetime, output_path: Path) -> Path | None:
    """Render a crisp 1080x1920 (9:16) vertical BREAKING NEWS image with verified Thai text."""
    if Image is None:
        return None
    font_bold_path = _find_thai_font(bold=True)
    font_reg_path = _find_thai_font(bold=False) or font_bold_path
    if not font_bold_path:
        return None

    W, H = 1080, 1920
    # Base canvas: deep financial navy/slate
    canvas = Image.new("RGB", (W, H), (11, 18, 32))

    # Optional realistic background photo from og:image (top 55% blended seamlessly into dark bottom)
    bg_url = (card.get("image_url") or "").strip()
    if bg_url.startswith("http"):
        try:
            r = requests.get(bg_url, headers=HTTP_HEADERS, timeout=10)
            if r.status_code == 200:
                photo = Image.open(io.BytesIO(r.content)).convert("RGB")
                # Cover crop top 1100px
                target_h = 1150
                scale = max(W / photo.width, target_h / photo.height)
                photo = photo.resize((int(photo.width * scale), int(photo.height * scale)), Image.LANCZOS)
                left = (photo.width - W) // 2
                top = (photo.height - target_h) // 2
                photo = photo.crop((left, top, left + W, top + target_h))
                canvas.paste(photo, (0, 0))
        except Exception:
            pass

    # Smooth dark gradient overlay so text is 100% legible on mobile
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    for y in range(H):
        if y < 260:
            alpha = int(175 - (y / 260) * 65)
        elif y < 780:
            alpha = 110
        elif y < 1220:
            alpha = int(110 + ((y - 780) / 440) * 140)
        else:
            alpha = 250
        odraw.line([(0, y), (W, y)], fill=(10, 16, 28, alpha))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas)

    f_badge = ImageFont.truetype(font_bold_path, 38)
    f_time = ImageFont.truetype(font_reg_path, 34)
    f_head = ImageFont.truetype(font_bold_path, 66)
    f_metric = ImageFont.truetype(font_bold_path, 112)
    f_comp = ImageFont.truetype(font_reg_path, 40)
    f_why = ImageFont.truetype(font_reg_path, 42)
    f_src = ImageFont.truetype(font_reg_path, 32)

    pad = 72
    # Top red BREAKING NEWS pill
    draw.rounded_rectangle([pad, 80, pad + 390, 152], radius=14, fill=(220, 38, 38))
    draw.text((pad + 28, 94), "BREAKING NEWS", font=f_badge, fill=(255, 255, 255))

    # Date/time top-right
    ts_str = f"{now_bkk.strftime('%H:%M น.')} | {format_thai_date(now_bkk)}"
    ts_w = draw.textlength(ts_str, font=f_time)
    draw.text((W - pad - ts_w, 98), ts_str, font=f_time, fill=(226, 232, 240))

    # Accent line
    y_cursor = 880
    draw.rectangle([pad, y_cursor, pad + 110, y_cursor + 8], fill=(239, 68, 68))
    y_cursor += 34

    # Short Thai Headline
    headline = (card.get("headline_th") or "อัปเดตข่าวการเงินสหรัฐฯ ล่าสุด").strip()
    head_lines = _wrap_text_px(draw, headline, f_head, W - pad * 2)[:3]
    for ln in head_lines:
        draw.text((pad, y_cursor), ln, font=f_head, fill=(255, 255, 255))
        y_cursor += 86

    y_cursor += 30

    # Highlight Metric Box
    metric_big = (card.get("metric_big") or "").strip()
    metric_comp = (card.get("metric_compare") or "").strip()
    if metric_big:
        box_h = 240 if metric_comp else 175
        draw.rounded_rectangle(
            [pad, y_cursor, W - pad, y_cursor + box_h],
            radius=24,
            fill=(20, 33, 56),
            outline=(56, 189, 248),
            width=3,
        )
        draw.text((pad + 42, y_cursor + 24), metric_big, font=f_metric, fill=(56, 189, 248))
        if metric_comp:
            draw.text((pad + 42, y_cursor + 160), metric_comp[:45], font=f_comp, fill=(203, 213, 225))
        y_cursor += box_h + 44

    # 1-line why it matters
    why = (card.get("why_matters") or "").strip()
    if why:
        why_lines = _wrap_text_px(draw, why, f_why, W - pad * 2)[:3]
        for ln in why_lines:
            draw.text((pad, y_cursor), ln, font=f_why, fill=(226, 232, 240))
            y_cursor += 58

    # Footer: Source + Divider
    draw.line([(pad, H - 150), (W - pad, H - 150)], fill=(51, 65, 85), width=2)
    src_text = f"แหล่งข่าว: {(card.get('source') or 'Market Sources').strip()}"
    draw.text((pad, H - 118), src_text, font=f_src, fill=(148, 163, 184))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="PNG", optimize=True)
    return output_path


# ---------------------------------------------------------------------------
# Telegram Delivery
# ---------------------------------------------------------------------------

def split_long_message(text: str, limit: int = 3950) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        cand = f"{cur}\n\n{para}" if cur else para
        if len(cand) <= limit:
            cur = cand
        else:
            if cur:
                chunks.append(cur)
                cur = ""
            if len(para) <= limit:
                cur = para
            else:
                for ln in para.splitlines():
                    c2 = f"{cur}\n{ln}" if cur else ln
                    if len(c2) <= limit:
                        cur = c2
                    else:
                        if cur:
                            chunks.append(cur)
                        cur = ln[:limit]
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


def send_telegram_text(chat_id: str, text: str) -> bool:
    if not BOT_TOKEN or not chat_id:
        return False
    ok_all = True
    for chunk in split_long_message(text):
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True},
            timeout=25,
        )
        if not r.ok or not r.json().get("ok"):
            print(f"[Telegram Text Error -> {chat_id}]: {r.text[:200]}")
            ok_all = False
        time.sleep(0.4)
    return ok_all


def send_telegram_photo(chat_id: str, photo_path: Path, caption: str = "") -> bool:
    if not BOT_TOKEN or not chat_id or not photo_path.exists():
        return False
    with open(photo_path, "rb") as f:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            data={"chat_id": chat_id, "caption": caption[:1000]},
            files={"photo": f},
            timeout=45,
        )
    if not r.ok or not r.json().get("ok"):
        print(f"[Telegram Photo Error -> {chat_id}]: {r.text[:200]}")
        return False
    return True


# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------

def run_digest(force: bool = False, dry_run: bool = False):
    now_bkk = datetime.now(BKK)
    state = load_state()

    due = get_due_slot(now_bkk, window_minutes=55)
    if not force:
        if not due:
            nxt = get_next_scheduled_slot(now_bkk)
            print(f"[Digest] Not in scheduled slot ({now_bkk.strftime('%Y-%m-%d %H:%M BKK')}). Next: {nxt.strftime('%Y-%m-%d %H:%M BKK')}")
            return
        slot_key, slot_hour = due
        if state.get("last_slot_key") == slot_key:
            print(f"[Digest] Slot {slot_key} already sent. Skipping.")
            return
    else:
        # Pick nearest current/past slot hour for header
        slots = WEEKDAY_SLOTS if now_bkk.weekday() < 5 else WEEKEND_SLOTS
        slot_hour = max([h for h in slots if h <= now_bkk.hour], default=slots[0])
        slot_key = now_bkk.strftime(f"%Y-%m-%d_{slot_hour:02d}:00")

    if not GEMINI_API_KEY:
        print("[Digest] GEMINI_API_KEY not configured yet. Skipping digest generation.")
        return

    print(f"[Digest] Running slot {slot_key} ({now_bkk.strftime('%Y-%m-%d %H:%M BKK')})...")
    market_snap = collect_market_snapshot(now_bkk)
    news_items, x_ok = collect_news_bundle(state.get("last_sent_iso", ""), state.get("recent_urls", []))
    print(f"[Digest] Collected {len(market_snap['assets'])} assets, {len(news_items)} news items (X accessible={x_ok})")

    digest_text, card_meta = generate_digest_with_gemini(
        now_bkk=now_bkk,
        slot_hour=slot_hour,
        market_snap=market_snap,
        news_items=news_items,
        x_ok=x_ok,
        recent_headlines=state.get("recent_headlines", []),
    )

    # Render 9:16 Breaking News vertical card
    card_path = None
    card_fallback_text = ""
    if card_meta:
        # Fill og_image fallback if Gemini left it empty
        if not card_meta.get("image_url"):
            for it in news_items:
                if it.get("og_image"):
                    card_meta["image_url"] = it["og_image"]
                    break
        out_img = BASE_DIR / "temp_breaking_card.png"
        card_path = render_breaking_news_card(card_meta, now_bkk, out_img)
        if not card_path:
            card_fallback_text = (
                "🖼️ [ข้อความสำหรับภาพ BREAKING NEWS 9:16]\n"
                f"• พาดหัว: {card_meta.get('headline_th', '')}\n"
                f"• ตัวเลขเด่น: {card_meta.get('metric_big', '')} ({card_meta.get('metric_compare', '')})\n"
                f"• สำคัญยังไง: {card_meta.get('why_matters', '')}\n"
                f"• เวลา/แหล่งข่าว: {now_bkk.strftime('%H:%M น.')} {format_thai_date(now_bkk)} | {card_meta.get('source', '')}"
            )

    if dry_run:
        print("=== DRY RUN DIGEST ===\n", digest_text)
        print("=== CARD PATH ===", card_path)
        return

    targets = [t for t in [CHANNEL_ID, CHAT_ID] if t]
    sent_any = False
    for target in dict.fromkeys(targets):
        ok_txt = send_telegram_text(target, digest_text)
        if card_path and card_path.exists():
            cap = f"🖼️ {(card_meta or {}).get('headline_th', 'BREAKING NEWS')} | {(card_meta or {}).get('source', '')}"
            send_telegram_photo(target, card_path, caption=cap)
        elif card_fallback_text:
            send_telegram_text(target, card_fallback_text)
        if ok_txt:
            sent_any = True

    if card_path and card_path.exists():
        try:
            card_path.unlink()
        except Exception:
            pass

    if sent_any:
        state["last_slot_key"] = slot_key
        state["last_sent_iso"] = now_bkk.astimezone(timezone.utc).isoformat()
        state["recent_headlines"] = (state.get("recent_headlines") or []) + [it["title"] for it in news_items[:15]]
        state["recent_urls"] = (state.get("recent_urls") or []) + [it["url"] for it in news_items[:25]]
        save_state(state)
        print(f"[Digest] Sent successfully for slot {slot_key} to {len(set(targets))} target(s).")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-schedule", action="store_true", help="Only run if inside a due BKK slot")
    parser.add_argument("--force", action="store_true", help="Force run immediately")
    parser.add_argument("--dry-run", action="store_true", help="Do not send to Telegram")
    args = parser.parse_args()
    run_digest(force=args.force or (not args.check_schedule), dry_run=args.dry_run)

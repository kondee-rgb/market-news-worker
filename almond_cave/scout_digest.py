# -*- coding: utf-8 -*-
"""
almond_cave/scout_digest.py
---------------------------
Scheduled 3-hour (Mon-Fri) / 2x daily (Sat-Sun) Thai US-Market Financial News Digest
for Telegram Channel + DM, powered by Gemini API (Free Tier) + Pillow 9:16 Editorial Carousel.

Schedule (Asia/Bangkok, UTC+7):
- Mon-Fri: 00:00, 03:00, 06:00, 09:00, 12:00, 15:00, 18:00, 21:00
- Sat-Sun: 12:00, 18:00
"""

import os
import re
import io
import sys
import shutil
import subprocess
import tempfile
import html as html_lib
import json
import time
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
    from PIL import Image, ImageDraw, ImageFont, ImageEnhance, ImageStat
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
PORTFOLIO_TICKERS = [t.strip().upper() for t in os.getenv("PORTFOLIO_TICKERS", "").split(",") if t.strip()]
WATCHLIST_TICKERS = [t.strip().upper() for t in os.getenv("WATCHLIST_TICKERS", "").split(",") if t.strip()]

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
    slots = WEEKDAY_SLOTS if now_bkk.weekday() < 5 else WEEKEND_SLOTS
    for h in slots:
        slot_dt = now_bkk.replace(hour=h, minute=0, second=0, microsecond=0)
        diff_min = (now_bkk - slot_dt).total_seconds() / 60.0
        if -5.0 <= diff_min <= window_minutes:
            slot_key = slot_dt.strftime("%Y-%m-%d_%H:00")
            return slot_key, h
    return None


def get_next_scheduled_slot(now_bkk: datetime) -> datetime:
    for day_offset in range(0, 4):
        d = (now_bkk + timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        slots = WEEKDAY_SLOTS if d.weekday() < 5 else WEEKEND_SLOTS
        for h in slots:
            cand = d.replace(hour=h)
            if cand > now_bkk + timedelta(seconds=30):
                return cand
    return now_bkk + timedelta(hours=3)


def format_thai_date(dt_bkk: datetime) -> str:
    return f"{dt_bkk.day} {THAI_MONTHS[dt_bkk.month]} {dt_bkk.year}"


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
    tickers = {
        "S&P 500": "^GSPC",
        "Nasdaq": "^IXIC",
        "S&P 500 Futures": "ES=F",
        "Nasdaq 100 Futures": "NQ=F",
        "US 2Y Treasury Futures": "ZT=F",
        "US 10Y Yield": "^TNX",
        "DXY (US Dollar)": "DX-Y.NYB",
        "Gold": "GC=F",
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
            if sym == "^TNX":
                chg_bps = round((float(price) - float(prev)) * 100.0, 1) if prev is not None else None
                entry = {
                    "price_pct": round(float(price), 2),
                    "change_bps": chg_bps,
                    "unit": "yield % (change in bps)",
                }
            else:
                entry = {
                    "price": round(float(price), 2),
                    "change_pct": round(float(chg_pct), 2) if chg_pct is not None else None,
                }
            if sym == "^GSPC":
                try:
                    full_info = t.info or {}
                    raw_state = (full_info.get("marketState") or "UNKNOWN").upper()
                    state_map = {
                        "PRE": "ก่อนเปิดตลาดสหรัฐฯ (Pre-market)",
                        "PREPRE": "ก่อนเปิดตลาดสหรัฐฯ (Pre-market)",
                        "REGULAR": "ระหว่างเวลาซื้อขายตลาดสหรัฐฯ",
                        "POST": "หลังปิดตลาดสหรัฐฯ (After-hours)",
                        "POSTPOST": "หลังปิดตลาดสหรัฐฯ (After-hours)",
                        "CLOSED": "ตลาดสหรัฐฯ ปิดทำการ",
                    }
                    snap["us_market_state"] = state_map.get(raw_state, "ตลาดสหรัฐฯ ปิดทำการ")
                except Exception:
                    pass
            if sym == "BTC-USD":
                entry["checked_at_bkk"] = now_bkk.strftime("%H:%M น. %d/%m/%Y")
            snap["assets"][label] = entry
        except Exception:
            continue

    # Also capture live prices for configured priority tickers (from private env/secrets)
    if PORTFOLIO_TICKERS:
        snap["priority_movers"] = {}
        for sym in PORTFOLIO_TICKERS[:15]:
            try:
                t = yf.Ticker(sym)
                info = t.fast_info or {}
                price = info.get("lastPrice") or info.get("regularMarketPrice")
                prev = info.get("previousClose") or info.get("regularMarketPreviousClose")
                if price is not None:
                    chg_pct = ((price - prev) / prev * 100.0) if (prev and prev != 0) else None
                    snap["priority_movers"][sym] = {
                        "price": round(float(price), 2),
                        "change_pct": round(float(chg_pct), 2) if chg_pct is not None else None,
                    }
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
    handles = [
        ("WatcherGuru", "X_Headline_Aggregator"),
        ("DeItaone", "X_Headline_Aggregator"),
        ("FirstSquawk", "X_Headline_Aggregator"),
        ("NickTimiraos", "X_WSJ_Fed_Reporter"),
        ("KobeissiLetter", "X_Macro_Analysis"),
        ("AnnaEconomist", "X_Economist_Commentary"),
        ("EarningsWhispers", "X_US_Earnings"),
        ("dnystedt", "X_Asia_Semiconductors"),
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
            fetched = _parse_rss_feed(tmpl.format(h=handle), f"X @{handle} ({role})", max_items=5, timeout=5)
            if fetched:
                any_ok = True
                break
        if fetched:
            results.extend(fetched)
    return results, any_ok


def _normalize_title_key(title: str) -> str:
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
    feeds = [
        ("https://finance.yahoo.com/news/rssindex", "Yahoo Finance", 15),
        ("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "CNBC Top News", 12),
        ("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "CNBC Economy", 10),
        ("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910", "CNBC Tech", 10),
        ("https://feeds.content.dowjones.com/public/rss/MW_topstories", "MarketWatch Top", 10),
        ("https://feeds.content.dowjones.com/public/rss/mw_marketpulse", "MarketWatch Pulse", 10),
        ("https://seekingalpha.com/market_currents.xml", "Seeking Alpha News", 10),
        ("https://www.coindesk.com/arc/outboundfeeds/rss/", "CoinDesk", 6),
        (f"https://news.google.com/rss/search?q={quote_plus('site:reuters.com/markets OR site:reuters.com/business when:1d')}&hl=en-US&gl=US&ceid=US:en", "Reuters", 14),
        (f"https://news.google.com/rss/search?q={quote_plus('site:bloomberg.com markets OR fed OR stocks OR ai when:1d')}&hl=en-US&gl=US&ceid=US:en", "Bloomberg (Headline/Snippet Only)", 12),
        (f"https://news.google.com/rss/search?q={quote_plus('site:trendforce.com OR site:digitimes.com semiconductor OR AI OR TSMC OR memory when:2d')}&hl=en-US&gl=US&ceid=US:en", "TrendForce / DigiTimes", 8),
        ("https://www.federalreserve.gov/feeds/press_all.xml", "Federal Reserve Official", 6),
        ("https://www.sec.gov/news/pressreleases.rss", "SEC Official", 6),
    ]
    if PORTFOLIO_TICKERS:
        s_param = ",".join(PORTFOLIO_TICKERS[:15])
        feeds.insert(0, (f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={s_param}&region=US&lang=en-US", "Yahoo Finance (Priority Stocks)", 14))

    raw_items = []
    for url, tag, limit in feeds:
        raw_items.extend(_parse_rss_feed(url, tag, max_items=limit, timeout=10))

    x_items, x_ok = _check_x_public_accounts()
    raw_items.extend(x_items)

    now_ts = time.time()
    cutoff_ts = now_ts - 18 * 3600
    if last_sent_iso:
        try:
            last_dt = datetime.fromisoformat(last_sent_iso)
            cutoff_ts = max(now_ts - 24 * 3600, last_dt.timestamp() - 3 * 3600)
        except Exception:
            pass

    seen_keys = set()
    recent_url_set = set(recent_urls or [])
    cleaned = []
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

    # Try fetching og:image for top direct news articles
    fetched_imgs = 0
    for it in cleaned[:20]:
        if fetched_imgs >= 8:
            break
        if "news.google.com" not in it["url"] and "federalreserve.gov" not in it["url"]:
            img = fetch_og_image(it["url"])
            if img:
                it["og_image"] = img
                fetched_imgs += 1

    return cleaned, x_ok


# ---------------------------------------------------------------------------
# Gemini Free Tier Synthesis (No AI Slop + HTML Bold Headlines + Multi-Card JSON)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """คุณคือบรรณาธิการข่าวการเงินและนักวิเคราะห์หุ้นสหรัฐฯ ตัวจริง ที่สรุปข่าวให้เพื่อนคนไทยที่ลงทุนหุ้นสหรัฐฯ อ่านจบใน 3–5 นาที

กฎภาษาไทยระดับ 10/10 (No AI Slop + ภาษาคนพูดจริง เคร่งครัด 100%):
- เขียนให้ลื่นเหมือนเพื่อนที่ตามตลาดสหรัฐฯ จริงมาเล่าให้ฟัง ใช้ประโยคสั้น กระชับ Active Voice (ใครทำอะไร ตัวเลขเท่าไร กระทบอะไร)
- ห้ามใช้สำนวน AI และคำแปลหุ่นยนต์เด็ดขาด: "สิ่งสำคัญที่ควรทราบ", "ที่น่าสนใจคือ", "ถือเป็น", "ถือเป็นจุดเปลี่ยนสำคัญ", "สะท้อนให้เห็นถึง", "สะท้อนว่า", "ชี้ให้เห็นว่า", "แสดงถึง", "แสดงสัญญาณ", "ยังคงเรียบเรียงไม่สมบูรณ์", "ตอกย้ำบทบาท", "ไม่ใช่แค่ X แต่คือ Y", "โดยสรุปแล้ว", "อานิสงส์จาก", "ในระยะถัดไป", "ชะตากรรม", "ปรับตัวลงถดถอย", "การผลตอบแทน", "ฟื้นตัวที่ยังตึงตัว", "แคปปิตอล" (ให้ใช้ CapEx หรือ งบลงทุน), "ปล่อยดีล" (ใช้ ปิดดีล/เซ็นดีล), "อยู่ในสถานะราคาปิด" (ใช้ ปิดล่าสุดที่), "รอฟังรายงาน", "รอฟังตัวเลข" (ใช้ รอลุ้น/จับตาตัวเลข), "หุ้นสหรัฐฯ ฟิวเจอร์ส" (ใช้ ฟิวเจอร์สหุ้นสหรัฐฯ), "สั่งซื้อจรวด...เที่ยวบิน" (ใช้ จองคิวปล่อยจรวด/เหมาเที่ยวปล่อยจรวด)
- ใช้ปี ค.ศ. เท่านั้น (เช่น 2025, 2026, 2027) ทั้งหัวข้อและเนื้อหา ห้ามปน พ.ศ. กับ ค.ศ. เด็ดขาด และใส่หน่วย "จุด" หลังระดับดัชนีหุ้นทุกครั้ง (เช่น 6,984.58 จุด)
- ห้ามใส่สัญลักษณ์ระบบของ Yahoo เช่น ^TNX, ^GSPC, ^IXIC, PREPRE ลงในเนื้อหา ให้เขียนชื่อคนอ่านรู้เรื่อง เช่น US 10Y, S&P 500, Nasdaq 100
- สำหรับบอนด์ยีลด์ (เช่น US 10Y) ห้ามรายงานการเปลี่ยนแปลงเป็น % เด็ดขาด ให้รายงานเป็น basis points (bps) เช่น "US 10Y อยู่ที่ 4.86% (-2 bps)"
- ตรวจคำสะกดภาษาไทยทุกคำให้เป๊ะ 100% ห้ามพิมพ์ผิด ห้ามให้พาดหัวขัดแย้งกับเนื้อหา และห้ามแต่งข้อเท็จจริงเองเกินจาก JSON เด็ดขาด (เช่น ห้ามแต่งประวัติผู้บริหารหรือข้อเท็จจริงที่ไม่มีในข่าวต้นทาง)

กฎการคัดข่าวและความยาว (เคร่งครัด):
- คัดเฉพาะ **3 ข่าวใหญ่ที่มีน้ำหนักที่สุด** (หรือสูงสุด 4 ข่าวเฉพาะรอบที่ข่าวใหญ่แน่นจริง) เน้นหุ้นสหรัฐฯ, หุ้นใน `priority_tickers` (พอร์ตหลัก), `watchlist_tickers`, ชิป/AI, ตัวเลขเศรษฐกิจ, Fed, ยีลด์, ทองคำ, น้ำมัน, BTC — **ตัดข่าว M&A เฉพาะทางนอกกลุ่ม (เช่น ดีลยา/ไบโอเทคที่ไม่เกี่ยวกับพอร์ตหรือตลาดรวม) ทิ้ง**
- **คุมความยาวรวมทั้งข้อความ (รวมแท็ก HTML และ URL ทั้งหมด) ไม่ให้เกิน 3,500 ตัวอักษร** เพื่อให้จบใน 1 ข้อความ Telegram และอ่านกระชับคมที่สุด
- **ห้ามเขียนซ้ำประเด็นเดิมระหว่างข้อ 1–5 หรือซ้ำราคาหุ้น/ฟิวเจอร์สเดิมข้ามหลายข่าว** (แต่ละข้อต้องให้ข้อมูลใหม่ที่ไม่ซ้ำข้อก่อนหน้า)

กฎการจัดรูปแบบ HTML สำหรับ Telegram (ใช้เฉพาะแท็ก <b>...</b> และ <a href="URL">ชื่อสื่อ</a> เท่านั้น ห้ามใช้ Markdown ** หรือ #):
1. บรรทัดแรก (ตัวเข้ม ห้ามมีช่องว่างนำหน้า):
<b>📌 ข่าวลงทุนรอบ [เวลาไทย เช่น 18:00 น.] | [วัน เดือน ปี ค.ศ.]</b>
2. บรรทัดถัดมา: สรุปภาพรวม 1 ประโยคคม ๆ เปิดด้วยเรื่องสำคัญที่สุด และบอกทันทีว่าทำไมคนถือหุ้นสหรัฐฯ ต้องสนใจ
3. เรียงข่าวสำคัญที่สุดขึ้นก่อน (ใช้ `priority_tickers` และ `watchlist_tickers` เพื่อช่วยคัดเลือกข่าวสำคัญเท่านั้น — **ห้ามใส่วงเล็บหรือแท็กใด ๆ เช่น [พอร์ต], (พอร์ต), หรือ [Watchlist] ท้ายชื่อหุ้นเด็ดขาด** ให้เขียนชื่อหุ้นเหมือนข่าวปกติ)
   - พาดหัวแต่ละข่าวใส่ตัวเข้มด้วย <b>...</b> เช่น <b>1. NVIDIA ร่วง 3.34% หลังเบรกส่งชิป AI จีนและยืดเครดิต Amazon 1 ปี</b>
   - ตามด้วย 5 บรรทัดมีเลข 1–5 กระชับ ไม่ซ้ำซ้อนกันเอง (**ห้ามพิมพ์ชื่อหัวข้อคำสั่งนำหน้า เช่น "เกิดอะไรขึ้น:", "ตัวเลขจริงเทียบฐานเปรียบเทียบ:", "สาเหตุและหลักฐาน:", "ผลต่อราคาหุ้น..." ให้เขียนเนื้อหาต่อจากเลข 1.–5. ตรง ๆ เป็นภาษาคนอ่านลื่น ๆ**):
     1. ข้อเท็จจริงใหม่รอบนี้ใน 1–2 ประโยค
     2. ตัวเลขจริงเทียบฐานเปรียบเทียบ (ระบุตัวเลขจาก JSON พร้อมหน่วย %, bps, $ ให้ชัด — ถ้าข่าวต้นทางไม่ระบุตัวเลขละเอียดให้บอกตรง ๆ ว่าต้นทางยังไม่เปิดเผยรายละเอียด ห้ามเอาตัวเลขตลาดอื่นมาปะแทน และห้ามใช้คำแปลประหลาดเช่น "สเกลลบ", "สัญญารายย่อย")
     3. สาเหตุและหลักฐาน (เหตุผลใหม่ที่ไม่ซ้ำข้อ 1–2)
     4. ผลต่อราคาหุ้น/สินทรัพย์ที่เกี่ยวข้องตรงกับข่าวนี้ (ระบุราคา, % และสถานะตลาดเช่น ราคาปิด / ฟิวเจอร์สก่อนเปิด / หลังปิด — ไม่ต้องวนซ้ำราคาเดิมที่เขียนในข้อ 2 แล้ว)
     5. สิ่งที่คนถือหุ้นต้องตามต่อ พร้อมลิงก์ HTML คลิกได้ 1–2 ลิงก์ โดย **ต้องใช้ URL เต็มของบทความจากฟิลด์ `url` ใน `news_candidates` เท่านั้น ห้ามตัดเหลือแค่หน้าโฮมเพจเช่น https://www.cnbc.com เด็ดขาด** เช่น <a href="URL_เต็มของบทความ">CNBC</a>
4. หัวข้อถัดมา (ตัวเข้ม):
<b>📌 กระทบอะไรบ้าง</b>
เลือกข่าวใหญ่ที่สุดของรอบมาเจาะเพิ่ม 4 ข้อสั้น ๆ โดยทำตัวหนาเฉพาะหัวข้อย่อยนำหน้า (ไม่วนซ้ำตัวเลขราคาเดิมซ้ำซาก):
   <b>1. ข้อเท็จจริงใหม่:</b> ข้อเท็จจริงใหม่ที่เปลี่ยนภาพเดิมที่ตลาดคาดไว้
   <b>2. ผลกระทบต่อหุ้น:</b> ผลกระทบต่อราคาและหุ้นเชื่อมโยงในพอร์ต/กลุ่มเดียวกัน (บอกลำดับเวลาจริงและผลลามไปหุ้นอื่นหรือยีลด์)
   <b>3. กลไกทางการเงิน:</b> กลไกกระทบงบการเงิน (รายได้, ต้นทุน, CapEx, กระแสเงินสด, มาร์จิน หรือดอกเบี้ยของใคร ผ่านอะไร)
   <b>4. ตัวเลขชี้วัดถัดไป:</b> ตัวเลขหรือเหตุการณ์ถัดไปทั้งระยะสั้นและพื้นฐานที่ชี้วัดมุมนี้ (บอกเงื่อนไขชัดว่าถ้าออกมาสูง/ต่ำกว่าคาดจะกระทบยังไง พร้อมวันเวลาไทยถ้ารู้)
5. กฎความถูกต้อง:
   - แยกข้อเท็จจริงที่ยืนยันแล้วออกจากมุมวิเคราะห์ให้ชัด
   - ถ้า Yahoo นำข่าว Reuters มาลง ให้นับเป็นข่าวต้นทางเดียวกัน ไม่ซ้ำ
   - ถ้ามีโพสต์ X ให้แยกชัดว่าเป็นโพสต์รวมพาดหัว / ความเห็นนักเศรษฐศาสตร์ / ประกาศทางการ
   - อย่าให้ข่าวซ้ำกับ `recently_sent_headlines` เว้นแต่มีข้อมูลใหม่ชัดเจน
   - ถ้าไม่มีข่าวใหม่ที่มีน้ำหนักจริง ให้ตอบสั้น ๆ ว่า: "รอบนี้ยังไม่มีข่าวใหม่ที่เปลี่ยนภาพตลาด" แล้วบอกว่านัดหมายสำคัญถัดไปคืออะไร
6. บรรทัดท้ายสุด (แยกด้วยตัวคั่น `===CARDS_JSON===`) ให้ส่ง JSON Array 1 ชุด สำหรับสร้าง **ภาพการ์ดข่าว BREAKING NEWS 9:16 ครบทุกข่าวที่เล่าในรอบนี้** (1 การ์ดต่อ 1 ข่าว สูงสุด 5 การ์ด, ภาษาข่าวสั้นคมแบบ No AI Slop):
===CARDS_JSON===
[
  {
    "category": "AI & CHIPS",
    "headline_th": "พาดหัวไทยสั้นคมแบบนักข่าว ไม่เกิน 36 ตัวอักษร",
    "headline_line1": "บรรทัดที่ 1 (สีขาว) สั้นคมไม่เกิน 18 ตัวอักษร จบวลีไม่ตัดคำ",
    "headline_line2": "บรรทัดที่ 2 (สีทอง) สั้นคมไม่เกิน 18 ตัวอักษร ไม่ทิ้งคำโดด",
    "metric_label": "ชื่อสั้นไม่เกิน 10 ตัวอักษร เช่น NVDA, US 10Y, WTI, S&P 500",
    "metric_big": "$123.62",
    "metric_badge": "-3.34%",
    "metric_compare": "ข้อความสั้นไม่เกิน 40 ตัวอักษร เช่น ยืดเครดิต Amazon 1 ปี • ต่ำสุดรอบ 19 เดือน",
    "why_matters": "สรุป 1 บรรทัดสั้นคมไม่เกิน 56 ตัวอักษร (ห้ามยาวเกิน 56 ตัวอักษร)",
    "source": "Reuters / CNBC",
    "chart_symbol": "NVDA",
    "source_url": "ใส่ URL ข่าวต้นทางที่ใช้อ้างอิง (เช่น https://www.cnbc.com/...) เพื่อดึงภาพปกข่าวจริง",
    "image_url": "ใส่ og_image URL ถ้ามี หรือค่าว่าง",
    "scene_prompt": "สั้นๆ ภาษาอังกฤษ 3-5 คำ เช่น Nvidia AI chip server room"
  }
]
หมายเหตุ `chart_symbol`: ใส่ Yahoo Finance ticker ที่ตรงกับข่าวนั้น เช่น NVDA, TSM, AAPL, MSFT, ^GSPC, ^IXIC, ^TNX, GC=F, CL=F, BTC-USD, DX-Y.NYB (ถ้าไม่แน่ใจให้ใส่ ^GSPC)
"""


def generate_digest_with_gemini(
    now_bkk: datetime,
    slot_hour: int,
    market_snap: dict,
    news_items: list[dict],
    x_ok: bool,
    recent_headlines: list[str],
) -> tuple[str, list[dict]]:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not set.")

    slot_label = f"{slot_hour:02d}:00 น."
    date_label = format_thai_date(now_bkk)
    editorial_focus = get_slot_editorial_focus(now_bkk, slot_hour)

    user_payload = {
        "slot_header_required": f"<b>📌 ข่าวลงทุนรอบ {slot_label} | {date_label}</b>",
        "editorial_focus": editorial_focus,
        "x_public_accessible": x_ok,
        "priority_tickers": PORTFOLIO_TICKERS,
        "watchlist_tickers": WATCHLIST_TICKERS,
        "market_snapshot": market_snap,
        "recently_sent_headlines_avoid_repeating": recent_headlines[-25:],
        "news_candidates": news_items[:40],
    }

    models = [
        "gemini-3.5-flash",
        "gemini-3.7-flash",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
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
                "maxOutputTokens": 12288,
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

                cards_list = []
                digest_text = full_text
                for marker in ["===CARDS_JSON===", "===CARD_JSON==="]:
                    if marker in full_text:
                        digest_part, json_part = full_text.split(marker, 1)
                        digest_text = re.sub(r"\s*[\[(](?:พอร์ต|Watchlist)[\])]", "", digest_part.strip(), flags=re.I)
                        json_part = re.sub(r"^```(?:json)?\s*|\s*```$", "", json_part.strip(), flags=re.I)
                        m_arr = re.search(r"\[.*\]", json_part, flags=re.S)
                        m_obj = re.search(r"\{.*\}", json_part, flags=re.S)
                        try:
                            if m_arr:
                                parsed = json.loads(m_arr.group(0))
                                if isinstance(parsed, list):
                                    cards_list = [c for c in parsed if isinstance(c, dict)][:6]
                            elif m_obj:
                                parsed = json.loads(m_obj.group(0))
                                if isinstance(parsed, dict):
                                    cards_list = [parsed]
                        except Exception:
                            cards_list = []
                        break

                print(f"[Digest] Generated cleanly with {model} ({len(cards_list)} cards)")
                return digest_text, cards_list
            except Exception as e:
                last_err = f"{model} exception: {e}"
                break

    raise RuntimeError(f"Gemini generation failed: {last_err}")


# ---------------------------------------------------------------------------
# 9:16 Light Editorial Magazine Card Generator (FT / Standard Wealth + Ticker Bar)
# ---------------------------------------------------------------------------

def _find_thai_font(bold: bool = False) -> str | None:
    candidates = (
        [
            "/usr/share/fonts/truetype/tlwg/Garuda-Bold.ttf",
            "/usr/share/fonts/truetype/tlwg/Loma-Bold.ttf",
            "/usr/share/fonts/truetype/tlwg/Waree-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansThai-Bold.ttf",
            "C:/Windows/Fonts/leelawdb.ttf",
            "C:/Windows/Fonts/LeelawUIb.ttf",
            "C:/Windows/Fonts/tahomabd.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/tlwg/Garuda.ttf",
            "/usr/share/fonts/truetype/tlwg/Loma.ttf",
            "/usr/share/fonts/truetype/tlwg/Waree.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
            "C:/Windows/Fonts/leelawad.ttf",
            "C:/Windows/Fonts/LeelawUI.ttf",
            "C:/Windows/Fonts/tahoma.ttf",
        ]
    )
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _wrap_text_px(draw: "ImageDraw.ImageDraw", text: str, font, max_w: int) -> list[str]:
    lines, cur = [], ""
    for tok in re.findall(r"\S+\s*", text.strip()):
        if draw.textlength(cur + tok, font=font) <= max_w:
            cur += tok
        else:
            if cur.strip():
                lines.append(cur.strip())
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


def _render_live_chart_light(symbol: str, width: int, height: int, font_bold: str, font_reg: str) -> "Image.Image | None":
    if Image is None or yf is None:
        return None
    try:
        hist = yf.Ticker(symbol or "^GSPC").history(period="1mo")
        closes = [float(x) for x in hist["Close"].dropna().tolist()]
        dates = [d.strftime("%d %b") for d in hist.index]
        if len(closes) < 2:
            if symbol != "^GSPC":
                return _render_live_chart_light("^GSPC", width, height, font_bold, font_reg)
            return None
    except Exception:
        return None

    is_up = closes[-1] >= closes[0]
    accent = (22, 163, 74) if is_up else (220, 38, 38)

    chart = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    draw = ImageDraw.Draw(chart)

    pad_l, pad_r, pad_t, pad_b = 30, 108, 60, 50
    cw = width - pad_l - pad_r
    ch = height - pad_t - pad_b

    lo, hi = min(closes), max(closes)
    span = max(hi - lo, 1e-6)
    lo -= span * 0.12
    hi += span * 0.12
    span = hi - lo

    f_ax = ImageFont.truetype(font_reg, 24)
    for i in range(5):
        gy = int(pad_t + (ch * i / 4))
        draw.line([(pad_l, gy), (pad_l + cw, gy)], fill=(226, 232, 240), width=1)
        pval = hi - (span * i / 4)
        pfmt = f"{pval:.2f}%" if symbol == "^TNX" else (f"{pval:,.0f}" if pval >= 500 else f"${pval:.1f}")
        draw.text((pad_l + cw + 12, gy - 13), pfmt, font=f_ax, fill=(100, 116, 139))

    draw.text((pad_l, 16), f"{symbol}  •  1M Daily Close", font=ImageFont.truetype(font_bold, 26), fill=(71, 85, 105))

    pts = []
    for idx, val in enumerate(closes):
        x = pad_l + (cw * idx / (len(closes) - 1))
        y = pad_t + ch - ((val - lo) / span * ch)
        pts.append((x, y))

    area_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ad = ImageDraw.Draw(area_layer)
    ad.polygon(pts + [(pts[-1][0], pad_t + ch), (pts[0][0], pad_t + ch)], fill=accent + (38,))
    chart = Image.alpha_composite(chart, area_layer)
    draw = ImageDraw.Draw(chart)

    draw.line(pts, fill=accent, width=5, joint="curve")
    lx, ly = pts[-1]
    draw.ellipse([lx - 9, ly - 9, lx + 9, ly + 9], fill=accent, outline=(255, 255, 255), width=3)

    for idx in [0, len(dates) // 2, len(dates) - 1]:
        tx = pad_l + (cw * idx / (len(closes) - 1))
        lbl = dates[idx]
        tw = draw.textlength(lbl, font=f_ax)
        draw.text((max(pad_l, min(tx - tw / 2, pad_l + cw - tw)), pad_t + ch + 12), lbl, font=f_ax, fill=(100, 116, 139))

    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width, height], radius=24, fill=255)
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    out.paste(chart, (0, 0), mask)
    return out


def _rounded_photo(url: str, width: int, height: int) -> "Image.Image | None":
    if not url or not url.startswith("http"):
        return None
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=10)
        if r.status_code != 200:
            return None
        photo = Image.open(io.BytesIO(r.content)).convert("RGB")
        if photo.width < 300 or photo.height < 180:
            return None
        scale = max(width / photo.width, height / photo.height)
        photo = photo.resize((int(photo.width * scale), int(photo.height * scale)), Image.LANCZOS)
        left = (photo.width - width) // 2
        top = (photo.height - height) // 2
        photo = photo.crop((left, top, left + width, top + height)).convert("RGBA")
        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, width, height], radius=24, fill=255)
        out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        out.paste(photo, (0, 0), mask)
        return out
    except Exception:
        return None


def _render_live_chart_dark(symbol: str, width: int, height: int, fb: str, fr: str) -> "Image.Image | None":
    """Render sleek dark-glass 1M price chart for the BREAKING NEWS card."""
    if yf is None or Image is None or not symbol:
        return None
    try:
        hist = yf.Ticker(symbol).history(period="1mo", interval="1d")
        if hist.empty or len(hist) < 3:
            return None
        closes = [float(x) for x in hist["Close"].tolist()]
        dates = [d.strftime("%d %b") for d in hist.index]
    except Exception:
        return None

    is_up = closes[-1] >= closes[0]
    accent = (52, 211, 153) if is_up else (248, 113, 113)
    chart = Image.new("RGBA", (width, height), (15, 23, 42, 215))
    draw = ImageDraw.Draw(chart)

    f_lbl = ImageFont.truetype(fb, 20)
    f_ax = ImageFont.truetype(fr, 16)
    chg_1m = ((closes[-1] - closes[0]) / closes[0] * 100.0) if closes[0] else 0.0
    hdr = f"{symbol}  •  1M ({chg_1m:+.2f}%)"
    draw.text((22, 14), hdr, font=f_lbl, fill=(226, 232, 240))

    pad_l, pad_r, pad_t, pad_b = 22, 22, 48, 34
    cw = width - pad_l - pad_r
    ch = height - pad_t - pad_b
    mn, mx = min(closes), max(closes)
    span = (mx - mn) or 1.0

    for g in range(3):
        gy = pad_t + int(ch * g / 2)
        draw.line([(pad_l, gy), (pad_l + cw, gy)], fill=(51, 65, 85, 160), width=1)

    pts = [
        (pad_l + (cw * i / (len(closes) - 1)), pad_t + ch - ((v - mn) / span) * ch)
        for i, v in enumerate(closes)
    ]

    area_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ad = ImageDraw.Draw(area_layer)
    ad.polygon(pts + [(pts[-1][0], pad_t + ch), (pts[0][0], pad_t + ch)], fill=accent + (55,))
    chart = Image.alpha_composite(chart, area_layer)
    draw = ImageDraw.Draw(chart)

    draw.line(pts, fill=accent, width=4, joint="curve")
    lx, ly = pts[-1]
    draw.ellipse([lx - 7, ly - 7, lx + 7, ly + 7], fill=accent, outline=(255, 255, 255), width=2)

    for idx in [0, len(dates) // 2, len(dates) - 1]:
        tx = pad_l + (cw * idx / (len(closes) - 1))
        lbl = dates[idx]
        tw = draw.textlength(lbl, font=f_ax)
        draw.text((max(pad_l, min(tx - tw / 2, pad_l + cw - tw)), pad_t + ch + 8), lbl, font=f_ax, fill=(148, 163, 184))

    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width, height], radius=20, fill=255)
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    out.paste(chart, (0, 0), mask)
    return out


def _is_vibrant_color(photo: "Image.Image") -> bool:
    """Reject grayscale / black-and-white archival photos."""
    try:
        hsv = photo.convert("HSV")
        s_mean = ImageStat.Stat(hsv).mean[1]
        return s_mean >= 18.0
    except Exception:
        return True


def _fetch_cover_photo(url: str, width: int, height: int, require_color: bool = False) -> "Image.Image | None":
    if not url or not url.startswith("http"):
        return None
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=10)
        if r.status_code != 200:
            return None
        photo = Image.open(io.BytesIO(r.content)).convert("RGB")
        if photo.width < 280 or photo.height < 160:
            return None
        if require_color and not _is_vibrant_color(photo):
            return None
        scale = max(width / photo.width, height / photo.height)
        photo = photo.resize((int(photo.width * scale), int(photo.height * scale)), Image.LANCZOS)
        left = (photo.width - width) // 2
        top = (photo.height - height) // 2
        photo = photo.crop((left, top, left + width, top + height))
        # Subtle editorial color & contrast punch
        photo = ImageEnhance.Contrast(photo).enhance(1.12)
        photo = ImageEnhance.Color(photo).enhance(1.15)
        return photo.convert("RGBA")
    except Exception:
        return None


def _fetch_wikimedia_photo(query: str, width: int, height: int, pick_idx: int = 0) -> "Image.Image | None":
    """Fetch crisp, modern, color editorial photo from Wikimedia Commons ($0, reliable)."""
    if not query:
        return None
    try:
        r = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": query,
                "gsrnamespace": "6",
                "gsrlimit": "10",
                "prop": "imageinfo",
                "iiprop": "url|mime|size",
                "format": "json",
            },
            headers={"User-Agent": "MarketNewsDigestBot/1.0 (https://github.com/kondee-rgb/market-news-worker)"},
            timeout=10,
        )
        if r.status_code != 200:
            return None
        pages = list((r.json().get("query", {}).get("pages") or {}).values())
        candidates = []
        bad_words = ("190", "191", "192", "193", "194", "195", "196", "197", "198", "historic", "engraving", "drawing", "map", "diagram", "logo", "flag")
        for p in pages:
            title_l = (p.get("title") or "").lower()
            if any(bw in title_l for bw in bad_words):
                continue
            ii = (p.get("imageinfo") or [{}])[0]
            mime = ii.get("mime", "")
            u = ii.get("url", "")
            pw, ph = ii.get("width", 0), ii.get("height", 0)
            if mime in ("image/jpeg", "image/webp") and pw >= 800 and ph >= 600 and u:
                candidates.append(u)
        if not candidates:
            return None
        for offset in range(min(4, len(candidates))):
            chosen = candidates[(pick_idx + offset) % len(candidates)]
            img = _fetch_cover_photo(chosen, width, height, require_color=True)
            if img is not None:
                return img
        return None
    except Exception:
        return None


def _pick_modern_wiki_query(card: dict) -> str:
    txt = f"{card.get('category','')} {card.get('headline_th','')} {card.get('metric_label','')} {card.get('chart_symbol','')}".lower()
    if any(k in txt for k in ("rocket", "space", "spacex", "จรวด", "ดาวเทียม", "rklb", "asts")):
        return "rocket launch"
    if any(k in txt for k in ("nvda", "nvidia", "tsm", "amd", "chip", "ชิป", "semiconductor", "intel", "avgo")):
        return "microchip"
    if any(k in txt for k in ("oracle", "orcl", "cloud", "คลาวด์", "data center", "aws", "msft", "googl", "ai")):
        return "data center"
    if any(k in txt for k in ("amzn", "amazon")):
        return "Amazon Seattle"
    if any(k in txt for k in ("aapl", "apple", "watch", "iphone")):
        return "Apple Park"
    if any(k in txt for k in ("china", "จีน", "baba", "alibaba", "shanghai")):
        return "Shanghai skyline night"
    if any(k in txt for k in ("fed", "fomc", "cpi", "ppi", "yield", "10y", "เฟด", "ดอกเบี้ย")):
        return "Federal Reserve"
    if any(k in txt for k in ("btc", "bitcoin", "eth", "crypto")):
        return "Bitcoin"
    if any(k in txt for k in ("oil", "wti", "cl=f", "gold", "gc=f", "น้ำมัน", "ทอง")):
        return "oil refinery"
    return "Wall Street"


def _build_dark_scrim(width: int, height: int) -> "Image.Image":
    """Create vertical dark editorial gradient overlay: dark top & bottom, clear middle photo window."""
    scrim = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    for y in range(height):
        ratio = y / max(1, height - 1)
        if ratio < 0.28:
            alpha = int(230 - (ratio / 0.28) * 175)
        elif ratio < 0.62:
            # Open clear window in the middle so the photorealistic scene shines vividly!
            alpha = 22
        else:
            t = (ratio - 0.62) / 0.38
            alpha = int(60 + t * 182)
        sd.line([(0, y), (width, y)], fill=(8, 12, 22, min(246, max(18, alpha))))
    return scrim


def render_editorial_card_9x16(
    card: dict,
    market_snap: dict,
    now_bkk: datetime,
    slide_idx: int,
    total_slides: int,
    output_path: Path,
) -> Path | None:
    """Render 720x1280 (9:16) cinematic BREAKING NEWS card matching Gemini app quality."""
    if Image is None:
        return None
    fb = _find_thai_font(bold=True)
    fr = _find_thai_font(bold=False) or fb
    if not fb:
        return None

    W, H = 720, 1280
    canvas = Image.new("RGBA", (W, H), (11, 17, 32, 255))

    # 1. Hero photorealistic scene:
    #    (a) card.image_url -> (b) fetch og:image directly from card.source_url -> (c) vibrant Wikimedia Commons -> (d) 1M chart
    hero_photo = _fetch_cover_photo(card.get("image_url") or "", W, H)
    if hero_photo is None and card.get("source_url"):
        og = fetch_og_image(card.get("source_url") or "")
        if og:
            hero_photo = _fetch_cover_photo(og, W, H)
    if hero_photo is None:
        wiki_q = _pick_modern_wiki_query(card)
        hero_photo = _fetch_wikimedia_photo(wiki_q, W, H, pick_idx=slide_idx - 1)
    if hero_photo is None:
        hero_photo = _fetch_wikimedia_photo("Wall Street", W, H, pick_idx=slide_idx)

    if hero_photo is not None:
        canvas = Image.alpha_composite(canvas, hero_photo)
    else:
        chart_bg = _render_live_chart_dark((card.get("chart_symbol") or "^GSPC").strip(), W - 80, 480, fb, fr)
        if chart_bg is not None:
            canvas.paste(chart_bg, (40, 310), chart_bg)

    canvas = Image.alpha_composite(canvas, _build_dark_scrim(W, H))
    draw = ImageDraw.Draw(canvas)

    pad = 40
    # 2. Glowing Crimson BREAKING NEWS Pill + FINANCIAL ALERT sub-label (centered top)
    badge_w, badge_h = 270, 44
    bx0 = (W - badge_w) // 2
    draw.rounded_rectangle([bx0 - 5, 28, bx0 + badge_w + 5, 28 + badge_h + 8], radius=14, fill=(153, 27, 27, 175))
    draw.rounded_rectangle([bx0, 30, bx0 + badge_w, 30 + badge_h], radius=12, fill=(215, 28, 28, 255), outline=(254, 202, 202, 210), width=2)
    f_bn = ImageFont.truetype(fb, 22)
    bn_txt = "BREAKING NEWS"
    bn_w = draw.textlength(bn_txt, font=f_bn)
    draw.text(((W - bn_w) // 2, 41), bn_txt, font=f_bn, fill=(255, 255, 255))

    f_sub = ImageFont.truetype(fb, 12)
    sub_txt = f"FINANCIAL ALERT  •  {(card.get('category') or 'US MARKET').strip().upper()[:18]}"
    sub_w = draw.textlength(sub_txt, font=f_sub)
    draw.text(((W - sub_w) // 2, 82), sub_txt, font=f_sub, fill=(226, 232, 240, 215))

    # 3. Two-Tone Bold Thai Headline (Line 1 White, Line 2-3 Gold)
    y = 112
    f_h = ImageFont.truetype(fb, 46)
    headline = (card.get("headline_th") or "อัปเดตข่าวตลาดหุ้นสหรัฐฯ ล่าสุด").strip()
    h_lines = _wrap_text_px(draw, headline, f_h, W - pad * 2)[:3]
    for idx_ln, ln in enumerate(h_lines):
        col = (255, 255, 255) if idx_ln == 0 else (251, 191, 36)
        tw = draw.textlength(ln, font=f_h)
        lx = max(pad, (W - tw) // 2)
        draw.text((lx + 2, y + 3), ln, font=f_h, fill=(0, 0, 0, 225))
        draw.text((lx, y), ln, font=f_h, fill=col)
        y += 58

    # Middle area (y ~280..790) stays OPEN so the photorealistic scene breathes cleanly!

    # 4. Sleek Dark Glassmorphism KPI Card at bottom
    metric_label = (card.get("metric_label") or "").strip()
    metric_big = (card.get("metric_big") or "").strip()
    metric_badge = (card.get("metric_badge") or "").strip()
    metric_comp = (card.get("metric_compare") or "").strip()

    is_neg = "-" in metric_badge or any(w in metric_badge.lower() for w in ("miss", "weak", "down", "drop", "cut", "fall", "low"))
    border_col = (239, 68, 68, 220) if is_neg else (34, 197, 94, 220)
    box_y = 815
    box_h = 205
    draw.rounded_rectangle([pad, box_y, W - pad, box_y + box_h], radius=20, fill=(10, 15, 28, 228), outline=border_col, width=2)

    main_kpi = f"{metric_label} {metric_big}".strip() if metric_label and metric_label not in metric_big else (metric_big or metric_label or "MARKET")
    kpi_sz = 40 if len(main_kpi) <= 13 else (32 if len(main_kpi) <= 19 else 26)
    f_kpi = ImageFont.truetype(fb, kpi_sz)
    draw.text((pad + 24, box_y + 22), main_kpi[:28], font=f_kpi, fill=(255, 255, 255))

    if metric_badge:
        badge_bg = (220, 38, 38, 255) if is_neg else (22, 163, 74, 255)
        f_bdg = ImageFont.truetype(fb, 25)
        bw = int(draw.textlength(metric_badge, font=f_bdg)) + 28
        draw.rounded_rectangle([W - pad - bw - 22, box_y + 22, W - pad - 22, box_y + 68], radius=10, fill=badge_bg)
        draw.text((W - pad - bw - 8, box_y + 30), metric_badge, font=f_bdg, fill=(255, 255, 255))

    if metric_comp:
        f_comp = ImageFont.truetype(fr, 21)
        draw.text((pad + 24, box_y + 84), metric_comp[:54], font=f_comp, fill=(203, 213, 225))

    assets = (market_snap or {}).get("assets") or {}
    mini_parts = []
    for lbl, key, is_y in [("S&P", "S&P 500", False), ("BTC", "Bitcoin (BTC)", False), ("10Y", "US 10Y Yield", True)]:
        it = assets.get(key) or {}
        if is_y and it.get("price") is not None:
            mini_parts.append(f"{lbl} {it['price']:.2f}%")
        elif it.get("change_pct") is not None:
            mini_parts.append(f"{lbl} {it['change_pct']:+.2f}%")
    if mini_parts:
        draw.line([(pad + 24, box_y + 142), (W - pad - 24, box_y + 142)], fill=(51, 65, 85, 190), width=1)
        draw.text((pad + 24, box_y + 156), "  |  ".join(mini_parts), font=ImageFont.truetype(fb, 20), fill=(148, 163, 184))

    # 5. Concise 1-2 line Takeaway below KPI Card
    why = (card.get("why_matters") or "").strip()
    ty = box_y + box_h + 24
    if why:
        f_why = ImageFont.truetype(fr, 23)
        why_lines = _wrap_text_px(draw, why, f_why, W - pad * 2)[:2]
        for ln in why_lines:
            tw = draw.textlength(ln, font=f_why)
            draw.text((max(pad, (W - tw) // 2), ty), ln, font=f_why, fill=(226, 232, 240))
            ty += 34

    # 6. Footer
    draw.line([(pad, H - 72), (W - pad, H - 72)], fill=(51, 65, 85, 200), width=1)
    src_str = f"{format_thai_date(now_bkk)} | {now_bkk.strftime('%H:%M น.')}  •  ที่มา: {(card.get('source') or 'Market Sources').strip()}"
    draw.text((pad, H - 50), src_str[:64], font=ImageFont.truetype(fr, 18), fill=(148, 163, 184))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, format="PNG", optimize=True)
    return output_path


ASSETS_DIR = BASE_DIR / "assets"

def _local_or_url(filename: str, fallback_url: str) -> str:
    p = ASSETS_DIR / filename
    return p.as_uri() if p.exists() else fallback_url


CURATED_EDITORIAL_PHOTOS: list[tuple[tuple[str, ...], str]] = [
    (("rocket", "space", "spacex", "จรวด", "ดาวเทียม", "rklb", "asts", "kuiper", "relativity"),
     "https://images.unsplash.com/photo-1517976487492-5750f3195933?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("oil", "wti", "brent", "cl=f", "น้ำมัน", "พลังงาน", "opec", "iea"),
     "LOCAL:bg_oil_tanker.jpg|https://plus.unsplash.com/premium_photo-1664298003939-e93f37196118?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("gold", "gc=f", "ทอง", "ทองคำ", "bullion"),
     "LOCAL:bg_gold_bars.jpg|https://images.unsplash.com/photo-1610375461246-83df859d849d?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("btc", "bitcoin", "eth", "crypto", "คริปโต", "บิตคอยน์"),
     "https://images.unsplash.com/photo-1518546305927-5a555bb7020d?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("nvda", "nvidia", "tsm", "tsmc", "amd", "chip", "ชิป", "semiconductor", "intel", "avgo", "asml", "crdo", "mu"),
     "LOCAL:bg_ai_chip.jpg|https://images.unsplash.com/photo-1518770660439-4636190af475?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("oracle", "orcl", "cloud", "คลาวด์", "data center", "server", "aws", "msft", "googl", "iren", "vrt", "crwv", "nbis"),
     "https://images.unsplash.com/photo-1558494949-ef010cbdcc31?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("china", "จีน", "baba", "alibaba", "shanghai", "asia", "เอเชีย", "kospi", "nikkei", "เซี่ยงไฮ้", "ปักกิ่ง"),
     "https://images.unsplash.com/photo-1548919973-5cef591cdbc9?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("trade", "tariff", "india", "อินเดีย", "การค้า", "ส่งออก", "shipping", "port"),
     "https://images.unsplash.com/photo-1494412574643-ff11b0a5c1c3?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("fed", "fomc", "cpi", "ppi", "yield", "10y", "เฟด", "ดอกเบี้ย", "เงินเฟ้อ", "เศรษฐกิจ", "macro"),
     "https://images.unsplash.com/photo-1590283603385-17ffb3a7f29f?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("trading", "s&p", "nasdaq", "dow", "หุ้น", "ตลาด", "wall street"),
     "https://images.unsplash.com/photo-1611974789855-9c2a0a7236a3?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("aapl", "apple", "meta", "nflx", "amzn", "amazon", "building", "corporate", "bank", "sofi", "deal", "hq"),
     "https://images.unsplash.com/photo-1486406146926-c627a92ad1ab?auto=format&fit=crop&w=1080&h=1920&q=90"),
    (("chart", "finance", "index", "market"),
     "https://images.unsplash.com/photo-1590283603385-17ffb3a7f29f?auto=format&fit=crop&w=1080&h=1920&q=90"),
]


def _resolve_asset_spec(spec: str) -> str:
    if spec.startswith("LOCAL:") and "|" in spec:
        fname, fallback = spec[6:].split("|", 1)
        return _local_or_url(fname, fallback)
    return spec


def _build_crisp_candlestick_svg() -> str:
    """Vector-crisp dark financial candlestick chart SVG for BTC/Gold split-screen cards (zero pixelation)."""
    candles = [
        (36, 480, 560, 450, 590, "#ef4444"), (74, 540, 610, 510, 645, "#ef4444"),
        (112, 590, 520, 495, 620, "#22c55e"), (150, 520, 640, 500, 680, "#ef4444"),
        (188, 635, 720, 610, 760, "#ef4444"), (226, 710, 660, 630, 740, "#22c55e"),
        (264, 670, 790, 645, 835, "#ef4444"), (302, 785, 890, 760, 930, "#ef4444"),
        (340, 880, 825, 800, 910, "#22c55e"), (378, 835, 980, 810, 1030, "#ef4444"),
        (416, 970, 1085, 945, 1140, "#ef4444"), (454, 1075, 1190, 1040, 1245, "#ef4444"),
        (492, 1180, 1265, 1150, 1315, "#ef4444"),
    ]
    bars = []
    for x, o, c, hi, lo, col in candles:
        top = min(o, c)
        h = max(18, abs(c - o))
        bars.append(f'<line x1="{x}" y1="{hi}" x2="{x}" y2="{lo}" stroke="{col}" stroke-width="3.5" opacity="0.9"/>')
        bars.append(f'<rect x="{x-11}" y="{top}" width="22" height="{h}" rx="3" fill="{col}" opacity="0.92"/>')
        vh = 60 + (x % 95)
        bars.append(f'<rect x="{x-9}" y="{1490-vh}" width="18" height="{vh}" rx="2" fill="{col}" opacity="0.32"/>')
    grid = "".join(f'<line x1="0" y1="{y}" x2="540" y2="{y}" stroke="rgba(148,163,184,0.12)" stroke-width="1.5"/>' for y in range(360, 1520, 110))
    vgrid = "".join(f'<line x1="{x}" y1="300" x2="{x}" y2="1520" stroke="rgba(148,163,184,0.08)" stroke-width="1.5"/>' for x in range(60, 540, 90))
    return f"""<svg class="bg-half-svg" viewBox="0 0 540 1920" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <linearGradient id="bgc" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="#07111f"/>
          <stop offset="60%" stop-color="#130b16"/>
          <stop offset="100%" stop-color="#2a0a12"/>
        </linearGradient>
      </defs>
      <rect width="540" height="1920" fill="url(#bgc)"/>
      {grid}{vgrid}
      <path d="M 10 470 Q 170 530 300 760 T 530 1190" fill="none" stroke="#f87171" stroke-width="4" opacity="0.78"/>
      <path d="M 10 530 Q 190 610 330 850 T 530 1280" fill="none" stroke="#fbbf24" stroke-width="3" opacity="0.55"/>
      {"".join(bars)}
    </svg>"""


def _find_headless_chrome() -> str | None:
    candidates = [
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def _kw_matches(k: str, txt: str) -> bool:
    if re.fullmatch(r"[a-z0-9&\-\s=]+", k):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", txt))
    return k in txt


def _pick_curated_photo_url(card: dict, used_urls: set[str]) -> str:
    primary_txt = f"{card.get('category','')} {card.get('metric_label','')} {card.get('chart_symbol','')}".lower()
    full_txt = f"{primary_txt} {card.get('headline_th','')} {card.get('headline_line1','')} {card.get('headline_line2','')} {card.get('scene_prompt','')}".lower()
    # Pass 1: Match card's primary category / ticker subject first (prevents headline side-words from stealing photo)
    for keys, url in CURATED_EDITORIAL_PHOTOS:
        if url not in used_urls and any(_kw_matches(k, primary_txt) for k in keys):
            used_urls.add(url)
            return url
    # Pass 2: Match full headline + scene_prompt
    for keys, url in CURATED_EDITORIAL_PHOTOS:
        if url not in used_urls and any(_kw_matches(k, full_txt) for k in keys):
            used_urls.add(url)
            return url
    for _, url in CURATED_EDITORIAL_PHOTOS:
        if url not in used_urls:
            used_urls.add(url)
            return url
    return CURATED_EDITORIAL_PHOTOS[-1][1]


def _split_two_tone_headline(headline: str) -> tuple[str, str]:
    """Split Thai headline into 2 semantic lines without separating numbers from their Thai unit."""
    h = headline.strip()
    if len(h) <= 18:
        return h, ""
    mid = len(h) // 2
    best_idx = -1
    best_dist = 999
    for i, ch in enumerate(h):
        if ch in (" ", "-", "–", "—", "|"):
            if 10 <= i <= len(h) - 6:
                left_tail = h[:i].rstrip()
                right_head = h[i + 1:].lstrip()
                # Never split a trailing number from its unit/classifier (e.g. "28 / เที่ยวบิน") or "โต / 80%"
                if re.search(r"\d$", left_tail) or re.match(r"^\d", right_head):
                    continue
                d = abs(i - mid)
                if d < best_dist:
                    best_dist = d
                    best_idx = i
    if best_idx != -1:
        return h[:best_idx].strip(), h[best_idx + 1:].strip()
    return h[:mid].strip(), h[mid:].strip()


def render_broadcast_collage_html(
    cards: list[dict],
    market_snap: dict,
    now_bkk: datetime,
    output_path: Path,
) -> Path | None:
    """Render Full HD (1080x1920/card) Broadcast BREAKING NEWS Collage matching Gemini HD reference cards."""
    chrome_bin = _find_headless_chrome()
    if not chrome_bin or not cards:
        return None

    cards = cards[:6]
    n = len(cards)
    if n <= 3:
        cols, rows = n, 1
    elif n == 4:
        cols, rows = 2, 2
    else:
        cols, rows = 3, 2

    # True Full HD 1080x1920 per card for razor-sharp fonts, borders, and 4K photography
    card_w, card_h = 1080, 1920
    gap, pad = 32, 36
    total_w = pad * 2 + cols * card_w + (cols - 1) * gap
    total_h = pad * 2 + rows * card_h + (rows - 1) * gap

    date_str = f"{format_thai_date(now_bkk)}  |  {now_bkk.strftime('%H:%M น.')}"
    used_urls: set[str] = set()
    card_blocks = []

    for idx, c in enumerate(cards):
        full_card_txt = f"{c.get('category','')} {c.get('headline_th','')} {c.get('headline_line1','')} {c.get('headline_line2','')} {c.get('metric_label','')} {c.get('metric_compare','')}".lower()
        is_dual_btc_gold = (any(k in full_card_txt for k in ("btc", "bitcoin", "คริปโต")) and any(k in full_card_txt for k in ("gold", "ทอง")))

        if is_dual_btc_gold:
            gold_src = _local_or_url("bg_gold_bars.jpg", "https://images.unsplash.com/photo-1610375461246-83df859d849d?auto=format&fit=crop&w=640&h=1920&q=90")
            bg_html = f"""
            <div class="bg-split">
              <img class="bg-half" src="{gold_src}" alt="" />
              {_build_crisp_candlestick_svg()}
            </div>"""
        else:
            bg_url = _resolve_asset_spec(_pick_curated_photo_url(c, used_urls))
            bg_html = f'<img class="bg-img" src="{bg_url}" alt="" />'

        cat = html_lib.escape((c.get("category") or "FINANCIAL REPORT").strip().upper()[:22])
        if c.get("headline_line1") and c.get("headline_line2"):
            h_line1, h_line2 = str(c["headline_line1"]).strip(), str(c["headline_line2"]).strip()
        else:
            h_line1, h_line2 = _split_two_tone_headline(c.get("headline_th") or "อัปเดตตลาดหุ้นสหรัฐฯ")
        h1_esc = html_lib.escape(h_line1)
        h2_esc = html_lib.escape(h_line2)

        metric_label = (c.get("metric_label") or "").strip()
        metric_big = (c.get("metric_big") or "").strip()
        metric_badge = (c.get("metric_badge") or "").strip()
        metric_comp = html_lib.escape((c.get("metric_compare") or "").strip()[:64])
        why = html_lib.escape((c.get("why_matters") or "").strip()[:96])
        src = html_lib.escape((c.get("source") or "Reuters / CNBC").strip()[:36])

        is_neg = "-" in metric_badge or any(w in metric_badge.lower() for w in ("miss", "weak", "down", "drop", "cut", "fall", "low"))
        arrow = "▼" if is_neg else "▲"
        main_kpi = f"{metric_label} {metric_big}".strip() if metric_label and metric_label not in metric_big else (metric_big or metric_label or "MARKET")
        main_kpi_esc = html_lib.escape(main_kpi[:30])
        badge_esc = html_lib.escape(metric_badge)

        # Alternate authentic broadcast card layouts matching the 3 HD references:
        # - Negative/Alert stock card (idx == 0 or strong negative): Ref 1 Split-Header Crimson/Dark Glass Box + White/Gold Headline + Skewed Ribbon
        # - Dual/Crypto/Macro card: Ref 2 Gold-Bordered Glass Box + Giant White/Red KPI + Skewed Ribbon
        # - Commodity/Report card: Ref 3 Gold-Bordered Glass Box + Giant Gold KPI + LIVE | FINANCIAL REPORT Badge
        h1_sz = 94 if len(h_line1) <= 15 else (78 if len(h_line1) <= 22 else 68)
        h2_sz = 90 if len(h_line2) <= 16 else (78 if len(h_line2) <= 22 else 68)
        why_sz = 31 if len(why) <= 58 else (28 if len(why) <= 72 else 25)

        if idx == 0 and is_neg:
            badge_html = """
            <div class="bn-skew-wrap">
              <div class="bn-slash-l"></div>
              <div class="bn-skew-frame"><div class="bn-skew-inner"><span>BREAKING NEWS</span></div></div>
              <div class="bn-slash-r"></div>
            </div>"""
            h2_cls = "h-gold"
            raw_comp = metric_comp or "แรงขายกดดันกลุ่มเทคโนโลยีและซัพพลายเชน"
            if "•" in raw_comp:
                c1, c2 = raw_comp.split("•", 1)
                split_body_html = f'{c1.strip()} <span class="sub-sep">•</span> <span class="sub-gold">{c2.strip()}</span>'
            elif "|" in raw_comp:
                c1, c2 = raw_comp.split("|", 1)
                split_body_html = f'{c1.strip()} <span class="sub-sep">|</span> <span class="sub-gold">{c2.strip()}</span>'
            else:
                split_body_html = raw_comp
            kpi_html = f"""
            <div class="kpi-split">
              <div class="kpi-split-hdr">{main_kpi_esc}  |  {badge_esc} {arrow}</div>
              <div class="kpi-split-body">{split_body_html}</div>
            </div>"""
        elif is_neg:
            badge_html = """
            <div class="bn-skew-wrap">
              <div class="bn-slash-l"></div>
              <div class="bn-skew-frame"><div class="bn-skew-inner"><span>BREAKING NEWS</span></div></div>
              <div class="bn-slash-r"></div>
            </div>"""
            h2_cls = "h-white"
            # Highlight first segment in luminous gold if split by |
            if "|" in metric_comp:
                p1, p2 = metric_comp.split("|", 1)
                sub_html = f'<span class="sub-gold">{p1.strip()}</span> <span class="sub-sep">|</span> {p2.strip()}'
            else:
                sub_html = metric_comp
            kpi_html = f"""
            <div class="kpi-gold-box">
              <div class="kpi-gold-hero"><span class="hero-white">{main_kpi_esc}</span> <span class="hero-red">({badge_esc}) {arrow}</span></div>
              {f'<div class="kpi-gold-sub">{sub_html}</div>' if sub_html else ''}
            </div>"""
        else:
            badge_html = f"""
            <div class="bn-live-wrap">
              <div class="bn-live-red">BREAKING NEWS</div>
              <div class="bn-live-sub">LIVE  |  {cat}</div>
            </div>"""
            h2_cls = "h-white"
            # Keep main KPI strictly single-line (no orphan wrap)
            show_badge = badge_esc and len(main_kpi) <= 16
            kpi_html = f"""
            <div class="kpi-gold-box">
              <div class="kpi-gold-hero"><span class="hero-amber">{main_kpi_esc}</span>{f' <span class="hero-green">({badge_esc}) {arrow}</span>' if show_badge else ''}</div>
              {f'<div class="kpi-gold-sub">{metric_comp}</div>' if metric_comp else ''}
            </div>"""

        card_blocks.append(f"""
        <div class="card">
          {bg_html}
          <div class="scrim"></div>
          <div class="top-block">
            {badge_html}
            <div class="headline">
              <div class="h-white" style="font-size:{h1_sz}px">{h1_esc}</div>
              {f'<div class="{h2_cls}" style="font-size:{h2_sz}px">{h2_esc}</div>' if h2_esc else ''}
            </div>
          </div>
          <div class="bottom-block">
            {kpi_html}
            {f'<div class="why-text" style="font-size:{why_sz}px">{why}</div>' if why else ''}
          </div>
          <div class="footer-bar">
            {date_str}  •  ที่มา: {src}
          </div>
        </div>
        """)

    html_doc = f"""<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="utf-8" />
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@700;800;900&family=Prompt:wght@500;600;700;800&display=swap" rel="stylesheet">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {total_w}px;
    height: {total_h}px;
    background: #050811;
    font-family: 'Prompt', 'Inter', sans-serif;
    overflow: hidden;
    -webkit-font-smoothing: antialiased;
  }}
  .grid {{
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    align-content: center;
    gap: {gap}px;
    padding: {pad}px;
    width: {total_w}px;
    height: {total_h}px;
  }}
  .card {{
    position: relative;
    width: {card_w}px;
    height: {card_h}px;
    border-radius: 34px;
    overflow: hidden;
    background: #070b14;
    border: 2px solid rgba(148, 163, 184, 0.28);
    box-shadow: 0 28px 70px rgba(0, 0, 0, 0.78);
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }}
  .bg-img {{
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    filter: contrast(1.14) saturate(1.22) brightness(0.94);
    z-index: 0;
  }}
  .bg-split {{
    position: absolute;
    inset: 0;
    display: flex;
    width: 100%;
    height: 100%;
    z-index: 0;
  }}
  .bg-half {{
    width: 50%;
    height: 100%;
    object-fit: cover;
    filter: contrast(1.14) saturate(1.22) brightness(0.94);
  }}
  .bg-half-svg {{
    width: 50%;
    height: 100%;
    display: block;
  }}
  .scrim {{
    position: absolute;
    inset: 0;
    z-index: 1;
    background: linear-gradient(
      180deg,
      rgba(5, 8, 16, 0.90) 0%,
      rgba(5, 8, 16, 0.62) 24%,
      rgba(5, 8, 16, 0.05) 45%,
      rgba(5, 8, 16, 0.06) 60%,
      rgba(5, 8, 16, 0.72) 76%,
      rgba(5, 8, 16, 0.96) 100%
    );
  }}
  .top-block {{
    position: relative;
    z-index: 2;
    padding: 88px 46px 0 46px;
    text-align: center;
  }}
  /* Ref 1 & 2: Skewed Broadcast Ribbon with upright bold letters */
  .bn-skew-wrap {{
    display: inline-flex;
    align-items: center;
    gap: 16px;
    margin-bottom: 44px;
  }}
  .bn-slash-l, .bn-slash-r {{
    width: 22px;
    height: 76px;
    background: linear-gradient(180deg, rgba(239,68,68,0.92), rgba(153,27,27,0.3));
    transform: skewX(-14deg);
    border-radius: 3px;
  }}
  .bn-skew-frame {{
    padding: 7px;
    border: 3px solid rgba(252, 165, 165, 0.85);
    transform: skewX(-14deg);
    box-shadow: 0 0 54px rgba(220, 38, 38, 0.88), 0 12px 30px rgba(0, 0, 0, 0.7);
    background: rgba(153, 27, 27, 0.4);
  }}
  .bn-skew-inner {{
    background: linear-gradient(135deg, #e11d48 0%, #b91c1c 100%);
    color: #ffffff;
    font-family: 'Inter', 'Prompt', sans-serif;
    font-weight: 900;
    font-size: 50px;
    letter-spacing: 3.5px;
    padding: 16px 58px;
  }}
  .bn-skew-inner span {{
    display: inline-block;
    transform: skewX(14deg);
  }}
  /* Ref 3: Crimson Pill + Crisp White LIVE | FINANCIAL REPORT */
  .bn-live-wrap {{
    display: inline-flex;
    flex-direction: column;
    align-items: center;
    margin-bottom: 42px;
  }}
  .bn-live-red {{
    background: linear-gradient(135deg, #e11d48 0%, #991b1b 100%);
    color: #ffffff;
    font-family: 'Inter', 'Prompt', sans-serif;
    font-weight: 900;
    font-size: 48px;
    letter-spacing: 3px;
    padding: 16px 56px;
    border-radius: 18px;
    border: 2.5px solid rgba(254, 202, 202, 0.65);
    box-shadow: 0 0 48px rgba(220, 38, 38, 0.82), 0 12px 28px rgba(0,0,0,0.65);
  }}
  .bn-live-sub {{
    margin-top: -12px;
    background: #ffffff;
    color: #0f172a;
    font-family: 'Inter', 'Prompt', sans-serif;
    font-weight: 800;
    font-size: 24px;
    letter-spacing: 2px;
    padding: 7px 32px;
    border-radius: 9px;
    box-shadow: 0 6px 18px rgba(0,0,0,0.6);
  }}
  /* Massive Broadcast Headline (Ref 1-3 scale) */
  .headline {{
    line-height: 1.15;
    text-shadow: 0 8px 34px rgba(0, 0, 0, 0.98), 0 3px 10px rgba(0, 0, 0, 1);
  }}
  .h-white {{
    font-size: 92px;
    font-weight: 800;
    color: #ffffff;
  }}
  .h-gold {{
    font-size: 90px;
    font-weight: 800;
    color: #facc15;
    margin-top: 8px;
  }}
  .bottom-block {{
    position: relative;
    z-index: 2;
    padding: 0 44px 34px 44px;
    margin-top: auto;
  }}
  /* Ref 1: Split-Header Crimson/Dark Glass Alert Box */
  .kpi-split {{
    border-radius: 28px;
    overflow: hidden;
    border: 3.5px solid rgba(239, 68, 68, 0.92);
    box-shadow: 0 0 44px rgba(220, 38, 38, 0.48), 0 22px 54px rgba(0, 0, 0, 0.78);
    background: rgba(9, 13, 22, 0.86);
    backdrop-filter: blur(22px) saturate(150%);
    -webkit-backdrop-filter: blur(22px) saturate(150%);
  }}
  .kpi-split-hdr {{
    background: linear-gradient(90deg, #991b1b 0%, #dc2626 50%, #b91c1c 100%);
    color: #ffffff;
    font-family: 'Prompt', 'Inter', sans-serif;
    font-size: 52px;
    font-weight: 800;
    text-align: center;
    padding: 26px 28px;
    text-shadow: 0 3px 12px rgba(0,0,0,0.5);
    white-space: nowrap;
    overflow: hidden;
  }}
  .kpi-split-body {{
    color: #ffffff;
    font-size: 40px;
    font-weight: 700;
    text-align: center;
    padding: 26px 28px;
    line-height: 1.32;
    white-space: nowrap;
    overflow: hidden;
  }}
  /* Ref 2 & 3: Metallic Gold-Bordered Luminous Glass Box */
  .kpi-gold-box {{
    border-radius: 30px;
    padding: 34px 32px;
    background: rgba(10, 16, 28, 0.84);
    backdrop-filter: blur(20px) saturate(150%);
    -webkit-backdrop-filter: blur(20px) saturate(150%);
    border: 3.5px solid rgba(251, 191, 36, 0.92);
    box-shadow: inset 0 2px 0 rgba(255, 245, 200, 0.55), 0 0 42px rgba(251, 191, 36, 0.38), 0 22px 54px rgba(0, 0, 0, 0.8);
    text-align: center;
  }}
  .kpi-gold-hero {{
    font-family: 'Inter', 'Prompt', sans-serif;
    font-size: 66px;
    font-weight: 900;
    line-height: 1.15;
    letter-spacing: -0.6px;
    text-shadow: 0 4px 18px rgba(0,0,0,0.8);
    white-space: nowrap;
    overflow: hidden;
  }}
  .hero-white {{ color: #ffffff; }}
  .hero-amber {{ color: #fbbf24; }}
  .hero-red {{ color: #f87171; }}
  .hero-green {{ color: #4ade80; }}
  .kpi-gold-sub {{
    margin-top: 18px;
    font-size: 36px;
    font-weight: 700;
    color: #f8fafc;
    line-height: 1.32;
    white-space: nowrap;
    overflow: hidden;
  }}
  .sub-gold {{ color: #fbbf24; }}
  .sub-sep {{ color: rgba(255,255,255,0.45); margin: 0 8px; }}
  .why-text {{
    margin-top: 30px;
    text-align: center;
    font-size: 30px;
    font-weight: 700;
    line-height: 1.32;
    color: #ffffff;
    text-shadow: 0 4px 18px rgba(0, 0, 0, 0.98), 0 2px 5px rgba(0,0,0,1);
    padding: 0 8px;
    white-space: nowrap;
    overflow: hidden;
  }}
  .footer-bar {{
    position: relative;
    z-index: 2;
    background: rgba(5, 8, 15, 0.94);
    border-top: 1.5px solid rgba(148, 163, 184, 0.28);
    padding: 24px 32px;
    text-align: center;
    font-size: 28px;
    font-weight: 600;
    color: rgba(255, 255, 255, 0.88);
    white-space: nowrap;
    overflow: hidden;
  }}
</style>
</head>
<body>
  <div class="grid">
    {"".join(card_blocks)}
  </div>
  <script>
    function fitAllText() {{
      const selectors = ['.h-white', '.h-gold', '.kpi-split-hdr', '.kpi-split-body', '.kpi-gold-hero', '.kpi-gold-sub', '.why-text', '.footer-bar'];
      document.querySelectorAll(selectors.join(',')).forEach(el => {{
        el.style.whiteSpace = 'nowrap';
        let fs = parseFloat(window.getComputedStyle(el).fontSize);
        const minFs = el.classList.contains('why-text') || el.classList.contains('footer-bar') ? 18 : 24;
        while (el.scrollWidth > el.clientWidth + 1 && fs > minFs) {{
          fs -= 1.5;
          el.style.fontSize = fs + 'px';
        }}
      }});
    }}
    if (document.fonts && document.fonts.ready) {{
      document.fonts.ready.then(fitAllText);
    }} else {{
      window.addEventListener('load', fitAllText);
    }}
    setTimeout(fitAllText, 1200);
  </script>
</body>
</html>"""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as tf:
        tf.write(html_doc)
        html_path = Path(tf.name)
    try:
        cmd = [
            chrome_bin,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--window-size={total_w},{total_h}",
            "--force-device-scale-factor=1",
            "--virtual-time-budget=8000",
            f"--screenshot={str(output_path)}",
            html_path.as_uri(),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
        if output_path.exists() and output_path.stat().st_size > 20000:
            # Downscale smoothly to crisp Telegram-optimal max 2400px width & save as crisp JPEG (~400-600KB, fast upload)
            if Image is not None:
                im = Image.open(output_path).convert("RGB")
                if im.width > 2400:
                    ratio = 2400 / im.width
                    im = im.resize((2400, int(im.height * ratio)), Image.LANCZOS)
                jpg_path = output_path.with_suffix(".jpg")
                im.save(jpg_path, format="JPEG", quality=92, subsampling=0, optimize=True)
                try:
                    output_path.unlink()
                except Exception:
                    pass
                return jpg_path
            return output_path
    except Exception as e:
        print(f"[Digest] Headless Chrome collage fallback to Pillow: {e}")
    finally:
        try:
            html_path.unlink()
        except Exception:
            pass
    return None


def stitch_collage_cards(card_paths: list[Path], output_path: Path) -> Path | None:
    """Combine all 9:16 cards into one equal-sized left-to-right collage image (no Telegram edge cropping)."""
    valid = [p for p in card_paths if p and p.exists()]
    if Image is None or not valid:
        return None
    if len(valid) == 1:
        return valid[0]

    imgs = [Image.open(p).convert("RGB") for p in valid[:6]]
    cw, ch = imgs[0].size
    gap = 24
    margin = 28
    n = len(imgs)

    if n <= 3:
        cols, rows = n, 1
    elif n == 4:
        cols, rows = 2, 2
    else:
        cols, rows = 3, 2

    out_w = margin * 2 + cols * cw + (cols - 1) * gap
    out_h = margin * 2 + rows * ch + (rows - 1) * gap
    collage = Image.new("RGB", (out_w, out_h), (6, 10, 19))
    cdraw = ImageDraw.Draw(collage)

    card_mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(card_mask).rounded_rectangle([0, 0, cw, ch], radius=24, fill=255)

    for idx, im in enumerate(imgs):
        r = idx // cols
        c = idx % cols
        # Center incomplete bottom row if e.g. 5 cards in 2x3 grid
        row_count = cols if (r < rows - 1 or n % cols == 0) else (n % cols)
        row_w = row_count * cw + (row_count - 1) * gap
        start_x = (out_w - row_w) // 2
        x = start_x + c * (cw + gap)
        y = margin + r * (ch + gap)
        collage.paste(im, (x, y), card_mask)
        cdraw.rounded_rectangle([x, y, x + cw, y + ch], radius=24, outline=(51, 65, 85), width=2)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    collage.save(output_path, format="PNG", optimize=True)
    return output_path


# ---------------------------------------------------------------------------
# Telegram Delivery (Safe HTML Bold + Multi-Photo Album via sendMediaGroup)
# ---------------------------------------------------------------------------

def _sanitize_telegram_html(text: str) -> str:
    """Escape raw HTML chars while preserving clean <b>...</b> and <a href="...">...</a> tags."""
    # Convert accidental **text** into <b>text</b>
    t = re.sub(r"\*\*([^\n*]{2,140})\*\*", r"<b>\1</b>", text)
    # Protect <a href="..."> and </a>
    links: list[str] = []
    def _save_link(m: re.Match) -> str:
        idx = len(links)
        links.append(m.group(1))
        return f"\x00A_OPEN_{idx}\x00"
    t = re.sub(r'<a\s+href=["\'](https?://[^"\'\s<>]+)["\']\s*>', _save_link, t, flags=re.I)
    t = t.replace("</a>", "\x00A_CLOSE\x00")
    # Protect <b> and </b> temporarily
    t = t.replace("<b>", "\x00B_OPEN\x00").replace("</b>", "\x00B_CLOSE\x00")
    t = html_lib.escape(t)
    t = t.replace("\x00B_OPEN\x00", "<b>").replace("\x00B_CLOSE\x00", "</b>")
    t = t.replace("\x00A_CLOSE\x00", "</a>")
    for idx, url in enumerate(links):
        t = t.replace(f"\x00A_OPEN_{idx}\x00", f'<a href="{html_lib.escape(url, quote=True)}">')
    # Ensure balanced <b> tags
    opens = t.count("<b>")
    closes = t.count("</b>")
    if opens > closes:
        t += "</b>" * (opens - closes)
    return t


def _visible_len(text: str) -> int:
    return len(re.sub(r"<[^>]+>", "", text))


def split_long_message(text: str, limit: int = 3950) -> list[str]:
    if _visible_len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        cand = f"{cur}\n\n{para}" if cur else para
        if _visible_len(cand) <= limit:
            cur = cand
        else:
            if cur:
                chunks.append(cur)
                cur = ""
            if _visible_len(para) <= limit:
                cur = para
            else:
                for ln in para.splitlines():
                    c2 = f"{cur}\n{ln}" if cur else ln
                    if _visible_len(c2) <= limit:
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
        safe_html = _sanitize_telegram_html(chunk)
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": safe_html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=25,
        )
        if not r.ok or not r.json().get("ok"):
            # Fallback to plain text if HTML tag rejected
            plain = re.sub(r"</?b>", "", chunk)
            r2 = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={"chat_id": chat_id, "text": plain, "disable_web_page_preview": True},
                timeout=25,
            )
            if not r2.ok or not r2.json().get("ok"):
                print(f"[Telegram Text Error -> {chat_id}]: {r2.text[:200]}")
                ok_all = False
        time.sleep(0.4)
    return ok_all


def send_telegram_album(chat_id: str, photo_paths: list[Path], caption: str = "") -> bool:
    """Send 1 or multiple 9:16 editorial cards cleanly as a single Telegram album (sendMediaGroup)."""
    valid = [p for p in photo_paths if p and p.exists()]
    if not BOT_TOKEN or not chat_id or not valid:
        return False

    if len(valid) == 1:
        for attempt in range(2):
            try:
                with open(valid[0], "rb") as f:
                    r = requests.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                        data={"chat_id": chat_id, "caption": caption[:1000]},
                        files={"photo": f},
                        timeout=60,
                    )
                if r.ok and r.json().get("ok", False):
                    return True
            except Exception as e:
                print(f"[Telegram Photo Retry {attempt+1} -> {chat_id}]: {e}")
                time.sleep(2)
        return False

    media = []
    files = {}
    opened = []
    try:
        for i, p in enumerate(valid[:10]):
            key = f"photo_{i}"
            fh = open(p, "rb")
            opened.append(fh)
            files[key] = (p.name, fh, "image/png")
            item = {"type": "photo", "media": f"attach://{key}"}
            if i == 0 and caption:
                item["caption"] = caption[:1000]
            media.append(item)

        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMediaGroup",
            data={"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
            files=files,
            timeout=60,
        )
        if not r.ok or not r.json().get("ok"):
            print(f"[Telegram Album Error -> {chat_id}]: {r.text[:250]}")
            return False
        return True
    finally:
        for fh in opened:
            try:
                fh.close()
            except Exception:
                pass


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

    digest_text, cards_list = generate_digest_with_gemini(
        now_bkk=now_bkk,
        slot_hour=slot_hour,
        market_snap=market_snap,
        news_items=news_items,
        x_ok=x_ok,
        recent_headlines=state.get("recent_headlines", []),
    )

    # Fallback: if Gemini omitted ===CARDS_JSON===, build 3 cards from top news_items
    if not cards_list and news_items:
        for it in news_items[:3]:
            cards_list.append({
                "category": (it.get("source") or "US MARKET").split()[0].upper()[:18],
                "headline_th": (it.get("title") or "Market Update")[:52],
                "metric_label": "S&P 500",
                "metric_big": f"{(market_snap.get('assets', {}).get('S&P 500') or {}).get('price', '--')}",
                "metric_badge": f"{((market_snap.get('assets', {}).get('S&P 500') or {}).get('change_pct') or 0):+.2f}%",
                "metric_compare": "อัปเดตตลาดสหรัฐฯ ล่าสุด",
                "why_matters": (it.get("summary") or it.get("title") or "")[:95],
                "source": it.get("source") or "Market Sources",
                "chart_symbol": "^GSPC",
                "image_url": it.get("og_image") or "",
            })

    # Render 10/10 Broadcast BREAKING NEWS Collage (HTML5/CSS3 + Headless Chrome, Pillow fallback)
    rendered_paths = []
    collage_path = None
    if cards_list:
        collage_path = render_broadcast_collage_html(cards_list, market_snap, now_bkk, BASE_DIR / "temp_collage.png")
        if collage_path is None:
            total = len(cards_list)
            for idx, card in enumerate(cards_list, 1):
                out_img = BASE_DIR / f"temp_card_{idx}.png"
                p = render_editorial_card_9x16(card, market_snap, now_bkk, idx, total, out_img)
                if p:
                    rendered_paths.append(p)
            if rendered_paths:
                collage_path = stitch_collage_cards(rendered_paths, BASE_DIR / "temp_collage.png")

    if dry_run:
        print("=== DRY RUN DIGEST ===")
        print(digest_text.lstrip())
        print(f"=== DIGEST CHARS: {len(digest_text.strip())} ===")
        print("=== RENDERED COLLAGE ===", collage_path, "from", len(cards_list), "cards")
        return

    targets = [t for t in [CHANNEL_ID, CHAT_ID] if t]
    sent_any = False
    card_count = len(cards_list) or len(rendered_paths)
    album_caption = f"🖼️ สรุปการ์ดข่าวรอบ {slot_hour:02d}:00 น. | {format_thai_date(now_bkk)} ({card_count} ข่าว)"
    for target in dict.fromkeys(targets):
        ok_txt = send_telegram_text(target, digest_text)
        if collage_path and collage_path.exists():
            send_telegram_album(target, [collage_path], caption=album_caption)
        if ok_txt:
            sent_any = True

    for p in rendered_paths + ([collage_path] if collage_path else []):
        try:
            if p and p.exists():
                p.unlink()
        except Exception:
            pass

    if sent_any:
        state["last_slot_key"] = slot_key
        state["last_sent_iso"] = now_bkk.astimezone(timezone.utc).isoformat()
        state["recent_headlines"] = (state.get("recent_headlines") or []) + [it["title"] for it in news_items[:15]]
        state["recent_urls"] = (state.get("recent_urls") or []) + [it["url"] for it in news_items[:25]]
        save_state(state)
        print(f"[Digest] Sent successfully for slot {slot_key} ({len(rendered_paths)} cards) to {len(set(targets))} target(s).")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-schedule", action="store_true", help="Only run if inside a due BKK slot")
    parser.add_argument("--force", action="store_true", help="Force run immediately")
    parser.add_argument("--dry-run", action="store_true", help="Do not send to Telegram")
    args = parser.parse_args()
    run_digest(force=args.force or (not args.check_schedule), dry_run=args.dry_run)

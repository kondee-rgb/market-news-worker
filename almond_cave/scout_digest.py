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
    from PIL import Image, ImageDraw, ImageFont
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
    for it in cleaned[:12]:
        if fetched_imgs >= 4:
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

SYSTEM_PROMPT = """คุณคือบรรณาธิการข่าวการเงินตัวจริงที่เขียนสรุปข่าวให้คนไทยที่ลงทุนหุ้นสหรัฐฯ อ่านจบใน 3–5 นาที

กฎภาษาแบบ No AI Slop (เคร่งครัด 100%):
- เขียนด้วยภาษาคนทำงานข่าว/เพื่อนที่ตามตลาดจริง ตรงประเด็น กระชับ ใช้ Active Voice (ใครทำอะไร ตัวเลขเท่าไร เกิดผลอะไร)
- ห้ามใช้สำนวน AI เด็ดขาด เช่น "สิ่งสำคัญที่ควรทราบคือ", "ที่น่าสนใจคือ", "ถือเป็นจุดเปลี่ยนสำคัญ", "สะท้อนให้เห็นถึง", "ตอกย้ำบทบาท", "ไม่ใช่แค่ X แต่คือ Y", "โดยสรุปแล้ว", "ในโลกที่เปลี่ยนแปลงอย่างรวดเร็ว", "ผู้เชี่ยวชาญหลายคนมองว่า"
- Show, don't tell: ให้ตัวเลข กลไก และข้อเท็จจริงบอกความสำคัญเอง ห้ามเขียนอวยว่าข่าวนี้น่าตกใจหรือสำคัญอย่างยิ่ง
- ห้ามใช้ขีดยาว (—) พร่ำเพรื่อ และห้ามแต่งประโยคคมคายปิดท้ายแบบ AI
- ห้ามเดาเนื้อหาหลัง paywall และห้ามแต่งตัวเลขเองเด็ดขาด (อ้างอิงเฉพาะข้อมูลจริงใน JSON เท่านั้น)

กฎการจัดรูปแบบ HTML สำหรับ Telegram (ใช้เฉพาะแท็ก <b>...</b> เท่านั้น ห้ามใช้ Markdown ** หรือ #):
1. บรรทัดแรก (ตัวเข้ม):
<b>📌 ข่าวลงทุนรอบ [เวลาไทย เช่น 18:00 น.] | [วัน เดือน ปี ไทย]</b>
2. บรรทัดถัดมา: สรุปภาพรวมหนึ่งประโยค เปิดด้วยเรื่องสำคัญที่สุด และบอกทันทีว่าทำไมคนถือหุ้นสหรัฐฯ ต้องสนใจ
3. เรียงข่าวสำคัญที่สุดขึ้นก่อน (3–4 ข่าวที่มีน้ำหนักจริง ตัดข่าวหยุมหยิมทิ้ง)
   - พาดหัวแต่ละข่าวต้องใส่ตัวเข้มด้วย <b>...</b> ให้เด่นชัด เช่น <b>1. NVIDIA ร่วง 7.35% กดดันกลุ่มชิปและ Nasdaq</b>
   - ตามด้วย 5 บรรทัดมีเลข 1–5 ชัดเจน (ไม่ใส่ตัวเข้มมั่วกลางประโยค):
     1. เกิดอะไรขึ้น และมีอะไรที่เราเพิ่งรู้ในรอบนี้
     2. ตัวเลขจริงเท่าไร เทียบกับอะไร (เช่น เทียบตลาดคาด / ไตรมาสก่อน / ปีก่อน) — เช็กหน่วย %, จุดเปอร์เซ็นต์, basis points (bps) ให้ถูก
     3. อะไรเป็นสาเหตุ และมีหลักฐานอะไร (ถ้ายังไม่รู้ให้บอกตรง ๆ)
     4. หุ้นหรือสินทรัพย์ที่เกี่ยวข้องขยับอย่างไร ระบุสถานะให้ชัด (ฟิวเจอร์ส / ก่อนเปิด / ระหว่างวัน / ราคาปิด / หลังปิด)
     5. คนถือหุ้นควรตามอะไรต่อ พร้อมลิงก์ตรงไปยังข่าวหรือประกาศต้นทาง 1–2 ลิงก์
4. หัวข้อถัดมา (ตัวเข้ม):
<b>📌 กระทบอะไรบ้าง</b>
เลือกข่าวใหญ่ที่สุดของรอบมาเจาะเพิ่ม ตอบ 4 ข้อสั้น ๆ:
   1. ข้อเท็จจริงใหม่ข้อไหนเปลี่ยนภาพที่ตลาดเคยคาดไว้
   2. ก่อนข่าวออกกับหลังข่าวออก ราคาเคลื่อนไหวอย่างไร (ถ้าหุ้นลงมาก่อนข่าว ให้บอกลำดับเวลาตามจริง)
   3. ข่าวนี้กระทบรายได้ ต้นทุน กำไร กระแสเงินสด หรือดอกเบี้ยของใคร ผ่านอะไร
   4. ตัวเลขหรือเหตุการณ์ถัดไปอะไรจะยืนยันหรือหักล้างมุมนี้ (ใส่วันและเวลาไทยถ้ารู้กำหนดแล้ว)
5. กฎความถูกต้อง:
   - แยกข้อเท็จจริงที่ยืนยันแล้วออกจากมุมวิเคราะห์ให้ชัด
   - ถ้า Yahoo นำข่าว Reuters มาลง ให้นับเป็นข่าวต้นทางเดียวกัน ไม่ซ้ำ
   - ถ้ามีโพสต์ X ให้แยกชัดว่าเป็นโพสต์รวมพาดหัว / ความเห็นนักเศรษฐศาสตร์ / ประกาศทางการ
   - อย่าให้ข่าวซ้ำกับ `recently_sent_headlines` เว้นแต่มีข้อมูลใหม่ชัดเจน (และต้องระบุว่าเพิ่มอะไร)
   - ถ้าไม่มีข่าวใหม่ที่มีน้ำหนักจริง ให้ตอบสั้น ๆ ว่า: "รอบนี้ยังไม่มีข่าวใหม่ที่เปลี่ยนภาพตลาด" แล้วบอกว่านัดหมายสำคัญถัดไปคืออะไร
6. บรรทัดท้ายสุด (แยกด้วยตัวคั่น `===CARDS_JSON===`) ให้ส่ง JSON Array 1 ชุด สำหรับสร้าง **ภาพการ์ดแนวตั้ง 9:16 ครบทุกข่าวที่เล่าในรอบนี้** (1 การ์ดต่อ 1 ข่าว สูงสุด 4 การ์ด, ภาษาข่าวสั้นคมแบบ No AI Slop):
===CARDS_JSON===
[
  {
    "category": "AI & CHIPS",
    "headline_th": "พาดหัวไทยสั้นคมแบบนักข่าว ไม่เกิน 48 ตัวอักษร",
    "metric_label": "ชื่อตัวเลข เช่น NVDA หรือ US 10Y หรือ WTI",
    "metric_big": "$138.81",
    "metric_badge": "-7.35%",
    "metric_compare": "ราคาปิดศุกร์ 4 ธ.ค. เทียบวันก่อนหน้า",
    "why_matters": "สรุปสั้นตรงประเด็น 1-2 บรรทัดแบบคนพูด (ไม่เกิน 95 ตัวอักษร)",
    "source": "Reuters / CNBC",
    "chart_symbol": "NVDA",
    "image_url": "ใส่ og_image URL ถ้ามี หรือค่าว่าง"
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
        "market_snapshot": market_snap,
        "recently_sent_headlines_avoid_repeating": recent_headlines[-25:],
        "news_candidates": news_items[:35],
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

                cards_list = []
                digest_text = full_text
                for marker in ["===CARDS_JSON===", "===CARD_JSON==="]:
                    if marker in full_text:
                        digest_part, json_part = full_text.split(marker, 1)
                        digest_text = digest_part.strip()
                        json_part = re.sub(r"^```(?:json)?\s*|\s*```$", "", json_part.strip(), flags=re.I)
                        m_arr = re.search(r"\[.*\]", json_part, flags=re.S)
                        m_obj = re.search(r"\{.*\}", json_part, flags=re.S)
                        try:
                            if m_arr:
                                parsed = json.loads(m_arr.group(0))
                                if isinstance(parsed, list):
                                    cards_list = [c for c in parsed if isinstance(c, dict)][:5]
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


def render_editorial_card_9x16(
    card: dict,
    market_snap: dict,
    now_bkk: datetime,
    slide_idx: int,
    total_slides: int,
    output_path: Path,
) -> Path | None:
    """Render 1080x1920 (9:16) FT / Standard Wealth Light Magazine card with top live Market Ticker Strip."""
    if Image is None:
        return None
    fb = _find_thai_font(bold=True)
    fr = _find_thai_font(bold=False) or fb
    if not fb:
        return None

    W, H = 1080, 1920
    # Warm editorial cream paper
    img = Image.new("RGB", (W, H), (249, 246, 240))
    draw = ImageDraw.Draw(img)

    # 1. Top Crimson Editorial Strip
    draw.rectangle([0, 0, W, 16], fill=(185, 28, 28))

    # 2. Live Market Ticker Bar (Dark Navy, just like Style A!)
    draw.rectangle([0, 16, W, 138], fill=(15, 23, 42))
    assets = (market_snap or {}).get("assets") or {}
    ticker_specs = [
        ("S&P 500", "S&P 500", False),
        ("Nasdaq", "Nasdaq", False),
        ("US 10Y", "US 10Y Yield", True),
        ("Gold", "Gold", False),
        ("BTC", "Bitcoin (BTC)", False),
    ]
    f_tk_lbl = ImageFont.truetype(fr, 22)
    f_tk_val = ImageFont.truetype(fb, 26)
    col_w = (W - 60) // len(ticker_specs)
    for i, (short_lbl, key, is_yield) in enumerate(ticker_specs):
        tx = 36 + i * col_w
        item = assets.get(key) or {}
        chg = item.get("change_pct")
        price = item.get("price")
        if is_yield and price is not None:
            val_str = f"{price:.2f}%"
            val_col = (251, 191, 36)
        elif chg is not None:
            val_str = f"{chg:+.2f}%"
            val_col = (52, 211, 153) if chg >= 0 else (248, 113, 113)
        else:
            val_str = "--"
            val_col = (148, 163, 184)
        draw.text((tx, 38), short_lbl, font=f_tk_lbl, fill=(148, 163, 184))
        draw.text((tx, 74), val_str, font=f_tk_val, fill=val_col)

    pad = 64
    # 3. Masthead Row
    cat = (card.get("category") or "US MARKET").strip().upper()[:24]
    draw.text((pad, 174), f"US MARKET BRIEF  •  {cat}", font=ImageFont.truetype(fb, 28), fill=(185, 28, 28))
    ts = f"{now_bkk.strftime('%H:%M น.')} | {format_thai_date(now_bkk)}  ({slide_idx}/{total_slides})"
    f_ts = ImageFont.truetype(fr, 26)
    draw.text((W - pad - draw.textlength(ts, font=f_ts), 176), ts, font=f_ts, fill=(100, 116, 139))
    draw.line([(pad, 226), (W - pad, 226)], fill=(203, 213, 225), width=2)

    # 4. Crisp Bold Thai Headline
    y = 264
    f_h = ImageFont.truetype(fb, 60)
    headline = (card.get("headline_th") or "อัปเดตข่าวตลาดหุ้นสหรัฐฯ ล่าสุด").strip()
    for ln in _wrap_text_px(draw, headline, f_h, W - pad * 2)[:3]:
        draw.text((pad, y), ln, font=f_h, fill=(15, 23, 42))
        y += 82

    # 5. Visual Block: Live 1M Price Chart (preferred for ticker stories) or Real News Photo
    y = max(y + 24, 530)
    vis_w, vis_h = W - pad * 2, 540
    chart_sym = (card.get("chart_symbol") or "").strip()
    visual = None
    if chart_sym:
        visual = _render_live_chart_light(chart_sym, vis_w, vis_h, fb, fr)
    if visual is None and card.get("image_url"):
        visual = _rounded_photo(card.get("image_url"), vis_w, vis_h)
    if visual is None:
        visual = _render_live_chart_light("^GSPC", vis_w, vis_h, fb, fr)

    if visual is not None:
        img.paste(visual, (pad, y), visual)
        draw.rounded_rectangle([pad, y, W - pad, y + vis_h], radius=24, outline=(203, 213, 225), width=2)
    y += vis_h + 44

    # 6. High-Contrast Deep Navy KPI Box
    metric_label = (card.get("metric_label") or "").strip()
    metric_big = (card.get("metric_big") or "").strip()
    metric_badge = (card.get("metric_badge") or "").strip()
    metric_comp = (card.get("metric_compare") or "").strip()

    box_h = 228
    draw.rounded_rectangle([pad, y, W - pad, y + box_h], radius=22, fill=(15, 23, 42))
    main_kpi = f"{metric_label}  {metric_big}".strip() if metric_label and metric_label not in metric_big else (metric_big or metric_label or "MARKET UPDATE")
    f_kpi = ImageFont.truetype(fb, 66 if len(main_kpi) <= 14 else 52)
    draw.text((pad + 38, y + 32), main_kpi[:22], font=f_kpi, fill=(255, 255, 255))

    if metric_badge:
        is_neg = "-" in metric_badge
        badge_bg = (220, 38, 38) if is_neg else (22, 163, 74)
        f_bdg = ImageFont.truetype(fb, 38)
        bw = int(draw.textlength(metric_badge, font=f_bdg)) + 48
        draw.rounded_rectangle([W - pad - bw - 32, y + 36, W - pad - 32, y + 104], radius=14, fill=badge_bg)
        draw.text((W - pad - bw - 8, y + 48), metric_badge, font=f_bdg, fill=(255, 255, 255))

    if metric_comp:
        draw.text((pad + 38, y + 148), metric_comp[:54], font=ImageFont.truetype(fr, 30), fill=(203, 213, 225))
    y += box_h + 48

    # 7. Clean Newsroom Takeaway (with crimson left accent bar)
    why = (card.get("why_matters") or "").strip()
    if why:
        f_why = ImageFont.truetype(fr, 36)
        why_lines = _wrap_text_px(draw, why, f_why, W - pad * 2 - 44)[:4]
        block_h = max(130, len(why_lines) * 54 + 34)
        draw.rounded_rectangle([pad, y, pad + 10, y + block_h], radius=5, fill=(185, 28, 28))
        wy = y + 10
        for ln in why_lines:
            draw.text((pad + 34, wy), ln, font=f_why, fill=(30, 41, 59))
            wy += 54

    # 8. Footer
    draw.line([(pad, H - 125), (W - pad, H - 125)], fill=(203, 213, 225), width=2)
    src_str = f"แหล่งข่าว: {(card.get('source') or 'Market Sources').strip()}"
    draw.text((pad, H - 92), src_str, font=ImageFont.truetype(fr, 28), fill=(100, 116, 139))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, format="PNG", optimize=True)
    return output_path


# ---------------------------------------------------------------------------
# Telegram Delivery (Safe HTML Bold + Multi-Photo Album via sendMediaGroup)
# ---------------------------------------------------------------------------

def _sanitize_telegram_html(text: str) -> str:
    """Escape raw HTML chars while preserving clean <b>...</b> tags (and converting accidental **bold**)."""
    # Convert accidental **text** into <b>text</b>
    t = re.sub(r"\*\*([^\n*]{2,140})\*\*", r"<b>\1</b>", text)
    # Protect <b> and </b> temporarily
    t = t.replace("<b>", "\x00B_OPEN\x00").replace("</b>", "\x00B_CLOSE\x00")
    t = html_lib.escape(t)
    t = t.replace("\x00B_OPEN\x00", "<b>").replace("\x00B_CLOSE\x00", "</b>")
    # Ensure balanced <b> tags
    opens = t.count("<b>")
    closes = t.count("</b>")
    if opens > closes:
        t += "</b>" * (opens - closes)
    return t


def split_long_message(text: str, limit: int = 3900) -> list[str]:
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
        with open(valid[0], "rb") as f:
            r = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                data={"chat_id": chat_id, "caption": caption[:1000]},
                files={"photo": f},
                timeout=45,
            )
        return r.ok and r.json().get("ok", False)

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

    # Render 9:16 Light Magazine cards for EVERY story in the round
    rendered_paths = []
    if cards_list:
        total = len(cards_list)
        for idx, card in enumerate(cards_list, 1):
            out_img = BASE_DIR / f"temp_card_{idx}.png"
            p = render_editorial_card_9x16(card, market_snap, now_bkk, idx, total, out_img)
            if p:
                rendered_paths.append(p)

    if dry_run:
        print("=== DRY RUN DIGEST ===\n", digest_text)
        print("=== RENDERED CARDS ===", rendered_paths)
        return

    targets = [t for t in [CHANNEL_ID, CHAT_ID] if t]
    sent_any = False
    album_caption = f"🖼️ สรุปการ์ดข่าวรอบ {slot_hour:02d}:00 น. | {format_thai_date(now_bkk)} ({len(rendered_paths)} ข่าว)"
    for target in dict.fromkeys(targets):
        ok_txt = send_telegram_text(target, digest_text)
        if rendered_paths:
            send_telegram_album(target, rendered_paths, caption=album_caption)
        if ok_txt:
            sent_any = True

    for p in rendered_paths:
        try:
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

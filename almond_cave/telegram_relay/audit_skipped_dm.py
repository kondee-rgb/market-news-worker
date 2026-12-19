# -*- coding: utf-8 -*-
"""Private Telegram DM audit for recently skipped/deduped source messages.
Never prints private message text or filter words to stdout/public logs."""
import os
import sys
import json
import asyncio
import requests
from datetime import timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from telethon.tl.types import MessageMediaWebPage
from almond_cave.telegram_relay.relay_bot import (
    client,
    SOURCE_CHAT_ID,
    DEST_CHAT_ID,
    OFFICIAL_SENDERS,
    BOT_TOKEN,
    get_message_full_text,
    is_worthy_news_item,
    handle_new_message,
)

DM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
STATE_FILE = Path(__file__).resolve().parent / "relay_state.json"
BKK = timezone(timedelta(hours=7))


def _category_code(reason: str) -> str:
    r = (reason or "").lower()
    if "reply to regular" in r:
        return "REPLY_USER"
    if "empty" in r:
        return "EMPTY"
    if "ai persona" in r or "meta" in r:
        return "AI_META"
    if "opinion header" in r:
        return "OPINION_HDR"
    if "no substantive" in r:
        return "TRIMMED_EMPTY"
    if "mention" in r or "@" in r:
        return "MENTION"
    if "chat answer" in r or "conversational" in r:
        return "CHAT_ANS"
    if "banter" in r:
        return "BANTER"
    if "community" in r or "question" in r or "poll" in r or "ถาม" in r:
        return "COMMUNITY_QA"
    if "retail" in r or "advice" in r:
        return "RETAIL_ADVICE"
    if "personal" in r:
        return "PERSONAL"
    if "opinion" in r:
        return "OPINION"
    if "short" in r or "length" in r:
        return "TOO_SHORT"
    return "OTHER_FILTER"


def _send_dm(text: str):
    if not BOT_TOKEN or not DM_CHAT_ID:
        return
    # Split safely into <= 3800 char chunks
    chunks, cur = [], ""
    for blk in text.split("\n\n"):
        cand = f"{cur}\n\n{blk}" if cur else blk
        if len(cand) <= 3800:
            cur = cand
        else:
            if cur:
                chunks.append(cur)
            cur = blk[:3800]
    if cur:
        chunks.append(cur)
    for ch in chunks:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": DM_CHAT_ID, "text": ch, "disable_web_page_preview": True},
            timeout=25,
        )


async def main():
    try:
        client.remove_event_handler(handle_new_message)
    except Exception:
        pass

    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_NOT_AUTHORIZED")
        return

    msg_map = {}
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        msg_map = {int(k): int(v) for k, v in (data.get("msg_map") or {}).items()}

    dest_texts = []
    async for dm in client.iter_messages(DEST_CHAT_ID, limit=120):
        t = get_message_full_text(dm) or ""
        if t:
            dest_texts.append(t)

    src_msgs = []
    async for m in client.iter_messages(SOURCE_CHAT_ID, limit=115):
        src_msgs.append(m)
    src_msgs.reverse()

    dm_lines = ["📋 ผลตรวจข้อความที่ถูกข้าม (17–19 ธ.ค.)"]
    counts = {"FILTER": 0, "DEDUP": 0, "NON_OFFICIAL": 0, "PASSED_OR_SENT": 0}
    cat_counts = {}

    for m in src_msgs:
        dt_bkk = m.date.astimezone(BKK).strftime("%d/%m %H:%M")
        # Focus on recent ~2.5 days (ID >= 11520)
        if m.id < 11520:
            continue
        if m.id in msg_map:
            counts["PASSED_OR_SENT"] += 1
            continue

        if m.sender_id not in OFFICIAL_SENDERS:
            counts["NON_OFFICIAL"] += 1
            continue

        raw_text = get_message_full_text(m)
        is_wp = isinstance(getattr(m, "media", None), MessageMediaWebPage)
        has_media = bool(m.media) and not is_wp

        parent_sender_id = None
        is_parent_official = False
        if m.reply_to and hasattr(m.reply_to, "reply_to_msg_id"):
            try:
                pm = await m.get_reply_message()
                if pm:
                    parent_sender_id = pm.sender_id
                    is_parent_official = parent_sender_id in OFFICIAL_SENDERS
            except Exception:
                pass

        is_ok, reason, cleaned_text = is_worthy_news_item(
            raw_text, has_media=has_media, parent_sender_id=parent_sender_id, is_parent_channel=is_parent_official
        )

        preview = (raw_text or "[media only]").replace("\n", " ").strip()[:160]
        if not is_ok:
            counts["FILTER"] += 1
            cat = _category_code(reason)
            cat_counts[cat] = cat_counts.get(cat, 0) + 1
            print(f"SKIP {m.id} | {dt_bkk} | FILTER:{cat} | len={len(raw_text or '')} | media={has_media}")
            dm_lines.append(f"🚫 SRC {m.id} ({dt_bkk}) [FILTER:{cat}]\nเหตุผล: {reason}\nข้อความ: {preview}")
            continue

        lines = [
            ln.strip()
            for ln in (cleaned_text or "").splitlines()
            if len(ln.strip()) >= 12 and not set(ln.strip()).issubset({"━", "─", "-", "=", "*", " "})
        ]
        probe = lines[0][:65] if lines else (cleaned_text or "")[:65]
        matched_dest_snip = ""
        for dt in dest_texts:
            if probe and probe in dt:
                matched_dest_snip = dt.replace("\n", " ")[:90]
                break
        if matched_dest_snip:
            counts["DEDUP"] += 1
            print(f"SKIP {m.id} | {dt_bkk} | DEDUP | len={len(raw_text or '')} | media={has_media}")
            dm_lines.append(f"⏭️ SRC {m.id} ({dt_bkk}) [DEDUP]\nชนกับปลายทาง: {matched_dest_snip}\nข้อความ: {preview}")
        else:
            print(f"MISS {m.id} | {dt_bkk} | ELIGIBLE_NOT_IN_MAP | len={len(raw_text or '')} | media={has_media}")
            dm_lines.append(f"❓ SRC {m.id} ({dt_bkk}) [ELIGIBLE_NOT_SENT]\nข้อความ: {preview}")

    header_summary = f"สรุป: ผ่าน={counts['PASSED_OR_SENT']} | Filter={counts['FILTER']} | Dedup={counts['DEDUP']} | Non-official={counts['NON_OFFICIAL']}"
    dm_lines.insert(1, header_summary)
    _send_dm("\n\n".join(dm_lines))
    print(f"AUDIT_DONE | {header_summary} | cats={cat_counts}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())

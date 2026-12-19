# -*- coding: utf-8 -*-
"""One-shot safe resend for previously false-positive DEDUP skips using full-text >=92% dedup.
Never logs private message text."""
import os
import sys
import json
import asyncio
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
    PASS2_STATUS_BLOCKED,
    msg_map,
    get_message_full_text,
    is_worthy_news_item,
    _send_via_bot_status,
    _relay_text_message,
    handle_new_message,
)
from almond_cave.telegram_relay.cron_relay import (
    STATE_FILE,
    load_state,
    save_state,
    is_duplicate_of_dest,
)

TARGET_IDS = [int(x) for x in os.getenv("RESEND_IDS", "").split(",") if x.strip().isdigit()]


async def main():
    state = load_state()
    msg_map.update(state["msg_map"])
    last_src_id = state["last_src_id"]

    try:
        client.remove_event_handler(handle_new_message)
    except Exception:
        pass

    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_NOT_AUTHORIZED")
        return

    dest_texts = []
    async for dm in client.iter_messages(DEST_CHAT_ID, limit=120):
        t = get_message_full_text(dm) or ""
        if t:
            dest_texts.append(t)

    temp_dir = Path(__file__).resolve().parent / "temp_media"
    temp_dir.mkdir(exist_ok=True)

    msgs = await client.get_messages(SOURCE_CHAT_ID, ids=sorted(TARGET_IDS))
    sent_count = 0
    true_dup_count = 0
    filter_skip_count = 0

    for m in msgs:
        if not m:
            continue
        if m.id in msg_map:
            continue
        if m.sender_id not in OFFICIAL_SENDERS:
            continue

        raw_text = get_message_full_text(m)
        is_wp = isinstance(getattr(m, "media", None), MessageMediaWebPage)
        has_media = bool(m.media) and not is_wp

        parent_sender_id = None
        is_parent_official = False
        parent_src_id = None
        if m.reply_to and hasattr(m.reply_to, "reply_to_msg_id"):
            parent_src_id = m.reply_to.reply_to_msg_id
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
        if not is_ok:
            filter_skip_count += 1
            print(f"FILTER_SKIP SRC {m.id}")
            continue

        if cleaned_text and is_duplicate_of_dest(cleaned_text, dest_texts):
            true_dup_count += 1
            print(f"TRUE_DUP_SKIP SRC {m.id}")
            continue

        reply_to_id = msg_map.get(parent_src_id) if parent_src_id else None
        dest_msg_id = None
        pass2_blocked = False

        if has_media:
            file_path = await m.download_media(file=str(temp_dir))
            if file_path:
                try:
                    cap = cleaned_text if len(cleaned_text or "") <= 1020 else ""
                    send_status, dest_msg_id = _send_via_bot_status(
                        media_path=file_path,
                        caption=cap,
                        reply_to_message_id=reply_to_id,
                    )
                    if send_status == PASS2_STATUS_BLOCKED:
                        pass2_blocked = True
                    elif not dest_msg_id:
                        sent = await client.send_file(DEST_CHAT_ID, file_path, caption=cap, reply_to=reply_to_id)
                        dest_msg_id = getattr(sent, "id", None)
                    if not pass2_blocked and dest_msg_id and cleaned_text and not cap:
                        await asyncio.sleep(0.5)
                        await _relay_text_message(cleaned_text, dest_msg_id)
                finally:
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass
            elif cleaned_text:
                pass2_blocked, dest_msg_id = await _relay_text_message(cleaned_text, reply_to_id)
        elif cleaned_text:
            pass2_blocked, dest_msg_id = await _relay_text_message(cleaned_text, reply_to_id)

        if pass2_blocked:
            print(f"PASS2_BLOCKED SRC {m.id}")
            continue

        if dest_msg_id:
            msg_map[m.id] = dest_msg_id
            if cleaned_text:
                dest_texts.append(cleaned_text)
            sent_count += 1
            print(f"RESENT SRC {m.id} -> DEST {dest_msg_id}")
            await asyncio.sleep(1.2)

    save_state(max(last_src_id, max(TARGET_IDS) if TARGET_IDS else last_src_id), msg_map)
    print(f"RESEND_DONE | sent={sent_count} | true_dup={true_dup_count} | filter_skip={filter_skip_count}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())

#!/usr/bin/env python3
"""
Helper subprocess to download Telegram media >20 MB (up to 2 GB) using Telethon.
Usage: telethon_dl.py <api_id> <api_hash> <bot_token> <chat_id> <msg_id> <dest_path>
"""

import asyncio
import os
import sys
import time
from telethon import TelegramClient


async def main() -> int:
    if len(sys.argv) != 7:
        print("ERR: invalid arguments", flush=True)
        return 1

    api_id = int(sys.argv[1])
    api_hash = sys.argv[2]
    bot_token = sys.argv[3]
    chat_id = int(sys.argv[4])
    msg_id = int(sys.argv[5])
    dest_path = sys.argv[6]
    part_path = dest_path + ".part"
    session_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telethon_bot")

    client = TelegramClient(session_path, api_id, api_hash)
    await client.start(bot_token=bot_token)
    try:
        msg = await client.get_messages(chat_id, ids=msg_id)
        if not msg or not msg.media:
            print("ERR: message or media not found", flush=True)
            return 2

        last_print = 0.0
        start_t = time.time()

        def on_progress(current: int, total: int) -> None:
            nonlocal last_print
            now = time.time()
            if now - last_print < 2.0 and current < total:
                return
            last_print = now
            elapsed = max(0.1, now - start_t)
            speed = current / elapsed
            pct = (current / total * 100.0) if total else 0.0
            print(f"PROG {current} {total} {pct:.1f} {speed:.0f}", flush=True)

        await client.download_media(msg, file=part_path, progress_callback=on_progress)
        if os.path.exists(part_path):
            os.replace(part_path, dest_path)
        print("DONE", flush=True)
        return 0
    finally:
        await client.disconnect()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

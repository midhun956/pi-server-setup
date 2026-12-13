#!/usr/bin/env python3
"""
Raspberry Pi Homelab Telegram Bot
Provides interactive inline menus for system stats, Docker containers,
SSD self-healing/eject tools, safe power controls, automated alerts,
and direct link / Telegram file downloading to a dedicated SSD Downloads folder.
"""

import html
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ENV_PATH = os.environ.get("PI_BOT_ENV", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
EJECT_FLAG = "/tmp/pi-bot-ssd-eject.flag"
POWER_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".power_state.json")
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
SHUTDOWN_NOTIFIED = False


def load_env(path: str) -> dict[str, str]:
    cfg: dict[str, str] = {}
    if not os.path.exists(path):
        return cfg
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


CFG = load_env(ENV_PATH)
BOT_TOKEN = os.environ.get("BOT_TOKEN") or CFG.get("BOT_TOKEN", "")
ALLOWED_CHAT_ID = str(os.environ.get("ALLOWED_CHAT_ID") or CFG.get("ALLOWED_CHAT_ID", "")).strip()
SSD_MOUNT = os.environ.get("SSD_MOUNT") or CFG.get("SSD_MOUNT", "/mnt/music")
DOWNLOAD_DIR = (
    os.environ.get("DOWNLOAD_DIR")
    or CFG.get("DOWNLOAD_DIR")
    or (os.path.join(SSD_MOUNT, "Downloads") if SSD_MOUNT else os.path.expanduser("~/Downloads"))
)
TG_API_ID = (os.environ.get("TG_API_ID") or CFG.get("TG_API_ID", "")).strip()
TG_API_HASH = (os.environ.get("TG_API_HASH") or CFG.get("TG_API_HASH", "")).strip()
TEMP_ALERT_C = float(os.environ.get("TEMP_ALERT_C") or CFG.get("TEMP_ALERT_C", "78"))
DISK_ALERT_PCT = float(os.environ.get("DISK_ALERT_PCT") or CFG.get("DISK_ALERT_PCT", "90"))
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

DIRECT_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts",
    ".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus", ".aac",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".bz2",
    ".iso", ".img", ".bin", ".apk", ".deb", ".exe", ".dmg", ".pdf",
}

ACTIVE_DOWNLOADS: dict[str, dict] = {}
DL_LOCK = threading.Lock()
DL_SEQ = 0


def run_cmd(cmd: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = (res.stdout or res.stderr or "").strip()
        return res.returncode, out
    except Exception as exc:
        return 1, str(exc)


def tg_call(method: str, payload: dict, timeout: int = 35) -> dict | None:
    if not BOT_TOKEN:
        return None
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{API_BASE}/{method}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8")
            parsed = json.loads(body)
            desc = str(parsed.get("description", "")).lower()
            if "message is not modified" not in desc and "message to edit not found" not in desc:
                print(f"[WARN] tg_call {method} HTTP {exc.code}: {parsed.get('description')}", flush=True)
            return parsed
        except Exception:
            print(f"[WARN] tg_call {method} failed: {exc}", flush=True)
            return None
    except Exception as exc:
        print(f"[WARN] tg_call {method} failed: {exc}", flush=True)
        return None


def send_msg(chat_id: str | int, text: str, reply_markup: dict | None = None) -> int | None:
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = tg_call("sendMessage", payload)
    if res and res.get("ok"):
        return (res.get("result") or {}).get("message_id")
    return None


def edit_msg(chat_id: str | int, message_id: int | None, text: str, reply_markup: dict | None = None, fallback_send: bool = True) -> str:
    if not message_id:
        if fallback_send:
            send_msg(chat_id, text, reply_markup)
        return "not_found"
    payload: dict = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = tg_call("editMessageText", payload)
    if res and res.get("ok"):
        return "ok"
    desc = str((res or {}).get("description", "")).lower()
    if "message is not modified" in desc:
        return "not_modified"
    if "message to edit not found" in desc or "message_id_invalid" in desc:
        if fallback_send:
            send_msg(chat_id, text, reply_markup)
        return "not_found"
    if fallback_send:
        send_msg(chat_id, text, reply_markup)
    return "error"


def answer_cb(cb_id: str, text: str = "", alert: bool = False) -> None:
    tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": text, "show_alert": alert})


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} TB"


def read_cpu_percent() -> float:
    def snap() -> tuple[int, int]:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            parts = [int(x) for x in f.readline().split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        return idle, sum(parts)

    try:
        i1, t1 = snap()
        time.sleep(0.35)
        i2, t2 = snap()
        dt = t2 - t1
        return round((1.0 - (i2 - i1) / dt) * 100.0, 1) if dt > 0 else 0.0
    except Exception:
        return 0.0


def read_cpu_temp() -> float | None:
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="utf-8") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except Exception:
        return None


def read_mem() -> tuple[int, int, float, int, int]:
    info: dict[str, int] = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
        for line in f:
            k, v = line.split(":", 1)
            info[k.strip()] = int(v.strip().split()[0])
    total = info.get("MemTotal", 0) // 1024
    avail = info.get("MemAvailable", 0) // 1024
    used = max(0, total - avail)
    pct = round((used / total) * 100.0, 1) if total else 0.0
    sw_total = info.get("SwapTotal", 0) // 1024
    sw_free = info.get("SwapFree", 0) // 1024
    sw_used = max(0, sw_total - sw_free)
    return used, total, pct, sw_used, sw_total


def read_uptime() -> str:
    with open("/proc/uptime", "r", encoding="utf-8") as f:
        secs = int(float(f.read().split()[0]))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{mins}m")
    return " ".join(parts)


def disk_line(label: str, path: str) -> tuple[str, float]:
    if path != "/" and not os.path.ismount(path):
        return f"• <b>{label}</b>: 🔴 Not mounted ({path})", 0.0
    usage = shutil.disk_usage(path)
    gb = 1024 ** 3
    used_g = usage.used / gb
    total_g = usage.total / gb
    free_g = usage.free / gb
    pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
    return f"• <b>{label}</b>: {used_g:.1f}/{total_g:.1f} GB ({pct}%, {free_g:.1f} GB free)", pct


def get_ips() -> tuple[str, str, str]:
    rc_lan, out = run_cmd(["hostname", "-I"])
    lan_ip = out.split()[0] if (rc_lan == 0 and out) else "N/A"
    rc_ts, ts_ip = run_cmd(["tailscale", "ip", "-4"])
    rc_ssid, ssid = run_cmd(["iwgetid", "-r"])
    return lan_ip, (ts_ip if rc_ts == 0 and ts_ip else "N/A"), (ssid if rc_ssid == 0 and ssid else "N/A")


def is_ssd_configured() -> bool:
    return bool(SSD_MOUNT) and (os.path.exists(SSD_MOUNT) or os.path.exists("/usr/local/bin/ssd-eject"))


def main_menu_kb() -> dict:
    rows = [
        [
            {"text": "📊 System Stats", "callback_data": "stats"},
            {"text": "🐳 Containers", "callback_data": "docker"},
        ],
        [
            {"text": "📥 Downloads", "callback_data": "downloads"},
            {"text": "🌐 Network & URLs", "callback_data": "net"},
        ],
        [
            {"text": "🔄 Reboot Pi", "callback_data": "confirm_reboot"},
            {"text": "⏻ Shutdown Pi", "callback_data": "confirm_shutdown"},
        ],
    ]
    if is_ssd_configured():
        rows.insert(2, [{"text": "💾 SSD Tools", "callback_data": "ssd"}])
    return {"inline_keyboard": rows}


def sanitize_filename(name: str, fallback: str = "download.bin") -> str:
    base = os.path.basename(name or "").strip()
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", base)
    base = re.sub(r"\s+", " ", base).strip(" .")
    if not base:
        base = fallback
    if len(base) > 180:
        stem, ext = os.path.splitext(base)
        base = stem[: 180 - len(ext)] + ext
    return base


def unique_path(directory: str, filename: str) -> str:
    safe = sanitize_filename(filename)
    candidate = os.path.join(directory, safe)
    if not os.path.exists(candidate):
        return candidate
    stem, ext = os.path.splitext(safe)
    n = 1
    while True:
        cand = os.path.join(directory, f"{stem} ({n}){ext}")
        if not os.path.exists(cand):
            return cand
        n += 1


def ensure_download_ready(needed_bytes: int = 0) -> tuple[bool, str]:
    if SSD_MOUNT and DOWNLOAD_DIR.startswith(SSD_MOUNT) and not os.path.ismount(SSD_MOUNT):
        return False, f"🔴 External SSD is <b>not mounted</b> at <code>{SSD_MOUNT}</code>.\nPlug in the SSD or tap SSD Tools -> Force Heal first."
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    if needed_bytes > 0:
        free = shutil.disk_usage(DOWNLOAD_DIR).free
        if free < needed_bytes + 100 * 1024 * 1024:
            return False, f"🔴 Not enough free space in <code>{DOWNLOAD_DIR}</code>.\nNeed {fmt_bytes(needed_bytes)}, free {fmt_bytes(free)}."
    return True, ""


def cleanup_stale_temps(directory: str) -> list[str]:
    """Remove leftover partial download folders/files from interrupted runs."""
    removed: list[str] = []
    if not os.path.isdir(directory):
        return removed
    if SSD_MOUNT and directory.startswith(SSD_MOUNT) and not os.path.ismount(SSD_MOUNT):
        return removed
    try:
        for entry in os.listdir(directory):
            fp = os.path.join(directory, entry)
            if entry.startswith(".tmp_") and os.path.isdir(fp):
                shutil.rmtree(fp, ignore_errors=True)
                removed.append(entry)
            elif os.path.isfile(fp) and (entry.endswith(".aria2") or entry.endswith(".part") or entry.endswith(".ytdl")):
                os.remove(fp)
                removed.append(entry)
    except Exception as exc:
        print(f"[WARN] cleanup_stale_temps failed: {exc}", flush=True)
    return removed


def new_job(label: str, status_msg_id: int | None = None) -> tuple[str, dict]:
    global DL_SEQ
    with DL_LOCK:
        DL_SEQ += 1
        jid = str(DL_SEQ)
        job = {
            "id": jid,
            "label": label,
            "proc": None,
            "cancelled": False,
            "started": time.time(),
            "status_msg_id": status_msg_id,
            "progress": "Starting...",
            "text": "",
            "lock": threading.Lock(),
        }
        ACTIVE_DOWNLOADS[jid] = job
        return jid, job


def finish_job(jid: str) -> None:
    with DL_LOCK:
        ACTIVE_DOWNLOADS.pop(jid, None)


def cancel_kb(jid: str) -> dict:
    return {"inline_keyboard": [[
        {"text": "📥 Downloads", "callback_data": "downloads"},
        {"text": "❌ Cancel", "callback_data": f"dlcancel:{jid}"},
    ]]}


def stop_job_proc(job: dict) -> None:
    """Terminate an entire download subprocess group cleanly so no partial files remain locked."""
    job["cancelled"] = True
    proc = job.get("proc")
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            return
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def push_job_ui(chat_id: str, job: dict, text: str, reply_markup: dict | None = None, final: bool = False) -> None:
    """Update the job's live message without re-sending if the user deleted it (unless final=True)."""
    with job["lock"]:
        job["text"] = text
        mid = job.get("status_msg_id")
        if mid is None:
            if final:
                job["status_msg_id"] = send_msg(chat_id, text, reply_markup)
            return
        res = edit_msg(chat_id, mid, text, reply_markup, fallback_send=final)
        if res == "not_found" and not final:
            job["status_msg_id"] = None


def probe_url(url: str) -> tuple[str | None, str | None]:
    """Return (content_type, suggested_filename) using HEAD or 1-byte GET."""
    headers = {"User-Agent": "Mozilla/5.0"}
    for method, extra in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        req = urllib.request.Request(url, headers={**headers, **extra}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                cdisp = resp.headers.get("Content-Disposition") or ""
                fname = None
                m_star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)", cdisp)
                m_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', cdisp)
                if m_star:
                    fname = urllib.parse.unquote(m_star.group(1).strip())
                elif m_plain:
                    fname = m_plain.group(1).strip()
                if not fname:
                    path_name = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(resp.geturl()).path))
                    if path_name:
                        fname = path_name
                return ctype, fname
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (403, 405, 501):
                continue
            break
        except Exception:
            break
    path_name = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(url).path))
    return None, (path_name or None)


def is_direct_file_url(url: str, ctype: str | None, fname: str | None) -> bool:
    ext = os.path.splitext((fname or urllib.parse.urlparse(url).path).lower())[1]
    if ext in DIRECT_EXTS:
        return True
    if ctype and ctype != "text/html" and not ctype.startswith("text/"):
        return True
    if not ctype and ext:
        return True
    return False


def download_url_worker(chat_id: str, url: str) -> None:
    ok, err = ensure_download_ready()
    if not ok:
        send_msg(chat_id, err)
        return

    status_id = send_msg(chat_id, f"🔍 Checking link...\n<code>{html.escape(url[:200])}</code>")
    ctype, probed_name = probe_url(url)
    direct = is_direct_file_url(url, ctype, probed_name)
    jid, job = new_job(probed_name or url[:50], status_msg_id=status_id)
    tmp_dir = os.path.join(DOWNLOAD_DIR, f".tmp_{jid}")

    try:
        os.makedirs(tmp_dir, exist_ok=True)
        if direct and shutil.which("aria2c"):
            safe_name = sanitize_filename(probed_name or "downloaded_file")
            dest_path = unique_path(DOWNLOAD_DIR, safe_name)
            final_name = os.path.basename(dest_path)
            tmp_file = os.path.join(tmp_dir, final_name)
            job["label"] = final_name
            job["progress"] = "Connecting..."
            push_job_ui(chat_id, job, f"⬇️ <b>Downloading File</b>\n<code>{html.escape(final_name)}</code>", cancel_kb(jid))

            cmd = [
                "aria2c",
                "--user-agent=Mozilla/5.0",
                "--summary-interval=2",
                "--console-log-level=notice",
                "--file-allocation=none",
                "--allow-overwrite=true",
                "-x", "4", "-s", "4", "-k", "1M", "-c",
                "-d", tmp_dir,
                "-o", final_name,
                url,
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            job["proc"] = proc
            last_edit = 0.0
            tail_lines: list[str] = []

            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                tail_lines = (tail_lines + [line])[-8:]
                if job["cancelled"]:
                    break
                m = re.search(r"([0-9.]+[A-Za-z]+/[0-9.]+[A-Za-z]+\(\d+%\)).*?(DL:[0-9.]+[A-Za-z]+).*?(ETA:[^\s\]]+)?", line)
                if m:
                    eta = f" | {m.group(3)}" if m.group(3) else ""
                    prog_line = f"{m.group(1)} | {m.group(2)}/s{eta}"
                    job["progress"] = prog_line
                    if time.time() - last_edit >= 3.0:
                        last_edit = time.time()
                        push_job_ui(
                            chat_id,
                            job,
                            f"⬇️ <b>Downloading</b>\n<code>{html.escape(final_name)}</code>\n• {prog_line}",
                            cancel_kb(jid),
                        )
            rc = proc.wait()
            if job["cancelled"]:
                push_job_ui(chat_id, job, f"❌ Cancelled download (freed disk space): <code>{html.escape(final_name)}</code>", final=True)
                return
            if rc == 0 and os.path.exists(tmp_file):
                dest_path = unique_path(DOWNLOAD_DIR, final_name)
                os.replace(tmp_file, dest_path)
                final_name = os.path.basename(dest_path)
                sz = fmt_bytes(os.path.getsize(dest_path))
                push_job_ui(
                    chat_id,
                    job,
                    f"✅ <b>Saved to SSD Downloads</b>\n• <b>File</b>: <code>{html.escape(final_name)}</code>\n• <b>Size</b>: {sz}\n• <b>Path</b>: <code>{html.escape(dest_path)}</code>",
                    {"inline_keyboard": [[{"text": "📥 View Downloads", "callback_data": "downloads"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]},
                    final=True,
                )
            else:
                err_txt = "\n".join(tail_lines[-4:])
                push_job_ui(chat_id, job, f"❌ Download failed (exit {rc}).\n<pre>{html.escape(err_txt[-500:])}</pre>", final=True)

        elif shutil.which("yt-dlp"):
            job["progress"] = "Fetching video info..."
            push_job_ui(chat_id, job, f"🎬 <b>Downloading Video / Media</b>\n<code>{html.escape(url[:180])}</code>", cancel_kb(jid))
            cmd = [
                "yt-dlp",
                "--newline",
                "--no-playlist",
                "--restrict-filenames",
                "-P", tmp_dir,
                "-f", "bv*+ba/b",
                "--merge-output-format", "mp4",
                "--print", "after_move:FINAL_PATH:%(filepath)s",
                "-o", "%(title).120B.%(ext)s",
                url,
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            job["proc"] = proc
            last_edit = 0.0
            final_path = ""
            tail_lines = []

            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                if line.startswith("FINAL_PATH:"):
                    final_path = line.split("FINAL_PATH:", 1)[1].strip()
                    job["label"] = os.path.basename(final_path) or job["label"]
                    continue
                tail_lines = (tail_lines + [line])[-8:]
                if job["cancelled"]:
                    break
                if line.startswith("[download]") and "%" in line:
                    job["progress"] = line.replace("[download]", "").strip()[:60]
                    if time.time() - last_edit >= 3.0:
                        last_edit = time.time()
                        push_job_ui(chat_id, job, f"🎬 <b>Downloading</b>\n<code>{html.escape(line)}</code>", cancel_kb(jid))

            rc = proc.wait()
            if job["cancelled"]:
                push_job_ui(chat_id, job, "❌ Video download cancelled (freed disk space).", final=True)
                return
            if rc == 0 and final_path and os.path.exists(final_path):
                safe_out = sanitize_filename(os.path.basename(final_path), "video.mp4")
                dest_path = unique_path(DOWNLOAD_DIR, safe_out)
                os.replace(final_path, dest_path)
                sz = fmt_bytes(os.path.getsize(dest_path))
                push_job_ui(
                    chat_id,
                    job,
                    f"✅ <b>Saved to SSD Downloads</b>\n• <b>File</b>: <code>{html.escape(os.path.basename(dest_path))}</code>\n• <b>Size</b>: {sz}\n• <b>Path</b>: <code>{html.escape(dest_path)}</code>",
                    {"inline_keyboard": [[{"text": "📥 View Downloads", "callback_data": "downloads"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]},
                    final=True,
                )
            else:
                err_txt = "\n".join(tail_lines[-4:])
                push_job_ui(chat_id, job, f"❌ Video download failed (exit {rc}).\n<pre>{html.escape(err_txt[-500:])}</pre>", final=True)
        else:
            push_job_ui(chat_id, job, "❌ Neither <code>aria2c</code> nor <code>yt-dlp</code> is installed on the Pi.", final=True)
    except Exception as exc:
        push_job_ui(chat_id, job, f"❌ Download error: <code>{html.escape(str(exc))}</code>", final=True)
    finally:
        stop_job_proc(job)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        finish_job(jid)


def download_tg_media_worker(chat_id: str, msg_id: int, file_id: str, file_name: str, file_size: int) -> None:
    ok, err = ensure_download_ready(file_size)
    if not ok:
        send_msg(chat_id, err)
        return

    dest_path = unique_path(DOWNLOAD_DIR, file_name)
    final_name = os.path.basename(dest_path)

    # Large Telegram files (>20 MB) require MTProto (Telethon)
    if file_size > 20 * 1024 * 1024:
        if not (TG_API_ID and TG_API_HASH):
            send_msg(
                chat_id,
                f"⚠️ <b>{html.escape(final_name)}</b> is <b>{fmt_bytes(file_size)}</b>.\n\n"
                "Telegram's standard Bot API limits downloads to <b>20 MB</b>. "
                "To download large Telegram movie files (up to <b>2 GB</b>), add your free API credentials from "
                "<code>https://my.telegram.org</code> into <code>/home/pi/pi-telegram-bot/.env</code>:\n"
                "<pre>TG_API_ID=12345678\nTG_API_HASH=your_api_hash</pre>\n"
                "Then run: <code>sudo systemctl restart pi-telegram-bot</code>",
            )
            return

        status_id = send_msg(chat_id, f"⬇️ <b>Downloading Large Telegram File</b>\n<code>{html.escape(final_name)}</code> ({fmt_bytes(file_size)})")
        jid, job = new_job(final_name, status_msg_id=status_id)
        job["progress"] = f"0 B / {fmt_bytes(file_size)} (0.0%)"
        tmp_dir = os.path.join(DOWNLOAD_DIR, f".tmp_{jid}")
        helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telethon_dl.py")
        try:
            os.makedirs(tmp_dir, exist_ok=True)
            tmp_dest = os.path.join(tmp_dir, final_name)
            push_job_ui(
                chat_id,
                job,
                f"⬇️ <b>Downloading Large Telegram File</b>\n<code>{html.escape(final_name)}</code> ({fmt_bytes(file_size)})",
                cancel_kb(jid),
            )
            proc = subprocess.Popen(
                ["python3", helper, TG_API_ID, TG_API_HASH, BOT_TOKEN, str(chat_id), str(msg_id), tmp_dest],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            job["proc"] = proc
            last_edit = 0.0
            tail_lines: list[str] = []
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                tail_lines = (tail_lines + [line])[-6:]
                if job["cancelled"]:
                    break
                if line.startswith("PROG "):
                    _, cur, tot, pct, spd = line.split(" ", 4)
                    prog_line = f"{fmt_bytes(float(cur))} / {fmt_bytes(float(tot))} ({pct}%) | {fmt_bytes(float(spd))}/s"
                    job["progress"] = prog_line
                    if time.time() - last_edit >= 3.0:
                        last_edit = time.time()
                        push_job_ui(
                            chat_id,
                            job,
                            f"⬇️ <b>Downloading Movie / File</b>\n<code>{html.escape(final_name)}</code>\n• {prog_line}",
                            cancel_kb(jid),
                        )
            rc = proc.wait()
            if job["cancelled"]:
                push_job_ui(chat_id, job, f"❌ Cancelled (freed disk space): <code>{html.escape(final_name)}</code>", final=True)
                return
            if rc == 0 and os.path.exists(tmp_dest):
                dest_path = unique_path(DOWNLOAD_DIR, final_name)
                os.replace(tmp_dest, dest_path)
                final_name = os.path.basename(dest_path)
                sz = fmt_bytes(os.path.getsize(dest_path))
                push_job_ui(
                    chat_id,
                    job,
                    f"✅ <b>Saved to SSD Downloads</b>\n• <b>File</b>: <code>{html.escape(final_name)}</code>\n• <b>Size</b>: {sz}\n• <b>Path</b>: <code>{html.escape(dest_path)}</code>",
                    {"inline_keyboard": [[{"text": "📥 View Downloads", "callback_data": "downloads"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]},
                    final=True,
                )
            else:
                push_job_ui(chat_id, job, f"❌ Large download failed (exit {rc}).\n<pre>{html.escape(chr(10).join(tail_lines))}</pre>", final=True)
        except Exception as exc:
            push_job_ui(chat_id, job, f"❌ Large download error: <code>{html.escape(str(exc))}</code>", final=True)
        finally:
            stop_job_proc(job)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            finish_job(jid)
        return

    # Standard <= 20 MB Bot API file download
    status_id = send_msg(chat_id, f"⬇️ <b>Downloading Telegram File</b>\n<code>{html.escape(final_name)}</code>")
    jid, job = new_job(final_name, status_msg_id=status_id)
    tmp_dir = os.path.join(DOWNLOAD_DIR, f".tmp_{jid}")
    part_path = os.path.join(tmp_dir, final_name + ".part")
    try:
        os.makedirs(tmp_dir, exist_ok=True)
        push_job_ui(chat_id, job, f"⬇️ <b>Downloading Telegram File</b>\n<code>{html.escape(final_name)}</code>", cancel_kb(jid))
        info = tg_call("getFile", {"file_id": file_id})
        if not info or not info.get("ok"):
            desc = (info or {}).get("description", "getFile failed")
            push_job_ui(chat_id, job, f"❌ Telegram error: <code>{html.escape(str(desc))}</code>", final=True)
            return
        fpath = info["result"]["file_path"]
        total = int(info["result"].get("file_size") or file_size or 0)
        file_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{fpath}"
        req = urllib.request.Request(file_url, headers={"User-Agent": "PiBot/1.0"})
        got = 0
        last_edit = 0.0
        with urllib.request.urlopen(req, timeout=60) as resp, open(part_path, "wb") as out:
            while True:
                if job["cancelled"]:
                    break
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                got += len(chunk)
                if total > 0:
                    pct = got / total * 100.0
                    prog_line = f"{fmt_bytes(got)} / {fmt_bytes(total)} ({pct:.1f}%)"
                    job["progress"] = prog_line
                    if time.time() - last_edit >= 3.0:
                        last_edit = time.time()
                        push_job_ui(chat_id, job, f"⬇️ <b>Downloading</b>\n<code>{html.escape(final_name)}</code>\n• {prog_line}", cancel_kb(jid))
        if job["cancelled"]:
            push_job_ui(chat_id, job, f"❌ Cancelled (freed disk space): <code>{html.escape(final_name)}</code>", final=True)
            return
        dest_path = unique_path(DOWNLOAD_DIR, final_name)
        os.replace(part_path, dest_path)
        final_name = os.path.basename(dest_path)
        sz = fmt_bytes(os.path.getsize(dest_path))
        push_job_ui(
            chat_id,
            job,
            f"✅ <b>Saved to SSD Downloads</b>\n• <b>File</b>: <code>{html.escape(final_name)}</code>\n• <b>Size</b>: {sz}\n• <b>Path</b>: <code>{html.escape(dest_path)}</code>",
            {"inline_keyboard": [[{"text": "📥 View Downloads", "callback_data": "downloads"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]},
            final=True,
        )
    except Exception as exc:
        push_job_ui(chat_id, job, f"❌ Download failed: <code>{html.escape(str(exc))}</code>", final=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        finish_job(jid)


def render_downloads() -> tuple[str, dict]:
    mounted = (not SSD_MOUNT) or (not DOWNLOAD_DIR.startswith(SSD_MOUNT)) or os.path.ismount(SSD_MOUNT)
    lines = [
        "📥 <b>SSD Downloader</b>",
        f"• <b>Folder</b>: <code>{html.escape(DOWNLOAD_DIR)}</code>",
        f"• <b>SSD Status</b>: {'🟢 Ready' if mounted else '🔴 Unmounted'}",
    ]
    if mounted and os.path.exists(DOWNLOAD_DIR):
        free = shutil.disk_usage(DOWNLOAD_DIR).free
        lines.append(f"• <b>Free Space</b>: {fmt_bytes(free)}")

    btns = []
    with DL_LOCK:
        active = list(ACTIVE_DOWNLOADS.values())
    if active:
        lines.extend(["", "<b>Active Downloads</b>"])
        for job in active:
            elapsed = int(time.time() - job["started"])
            prog = html.escape(str(job.get("progress") or "Working..."))
            lines.append(f"⬇️ <b>{html.escape(job['label'][:42])}</b> ({elapsed}s)\n   <i>{prog}</i>")
            btns.append([
                {"text": f"📡 Live ({job['label'][:14]})", "callback_data": f"dlopen:{job['id']}"},
                {"text": "❌ Cancel", "callback_data": f"dlcancel:{job['id']}"},
            ])

    if mounted and os.path.exists(DOWNLOAD_DIR):
        files = []
        for fn in os.listdir(DOWNLOAD_DIR):
            fp = os.path.join(DOWNLOAD_DIR, fn)
            if os.path.isfile(fp) and not fn.startswith(".") and not fn.endswith(".aria2") and not fn.endswith(".part") and not fn.endswith(".ytdl"):
                files.append((os.path.getmtime(fp), fn, os.path.getsize(fp)))
        files.sort(reverse=True)
        lines.extend(["", f"<b>Downloaded Files ({len(files)})</b>"])
        if not files:
            lines.append("<i>Empty — send any file link or forward a video/document here to download it.</i>")
        else:
            for _, fn, sz in files[:10]:
                lines.append(f"• <code>{html.escape(fn[:45])}</code> ({fmt_bytes(sz)})")
            if len(files) > 10:
                lines.append(f"<i>...and {len(files) - 10} more</i>")

    mt_note = "2 GB enabled ✅" if (TG_API_ID and TG_API_HASH) else "20 MB cap (add TG_API_ID/HASH for 2 GB)"
    lines.extend(["", f"<i>Send any http/https link or Telegram file anytime.\nLarge Telegram movies: {mt_note}</i>"])
    btns.append([{"text": "🔄 Refresh", "callback_data": "downloads"}, {"text": "⬅️ Menu", "callback_data": "menu"}])
    return "\n".join(lines), {"inline_keyboard": btns}


def render_stats() -> str:
    host = socket.gethostname()
    cpu = read_cpu_percent()
    temp = read_cpu_temp()
    load1, load5, load15 = os.getloadavg()
    m_used, m_total, m_pct, sw_used, sw_total = read_mem()
    up = read_uptime()
    root_txt, _ = disk_line("MicroSD (/)", "/")
    lines = [
        f"📊 <b>{host} — System Stats</b>",
        "",
        f"• <b>CPU</b>: {cpu}%  (load {load1:.2f}, {load5:.2f}, {load15:.2f})",
        f"• <b>Temp</b>: {f'{temp}°C' if temp is not None else 'N/A'}",
        f"• <b>RAM</b>: {m_used}/{m_total} MB ({m_pct}%)",
        f"• <b>Swap</b>: {sw_used}/{sw_total} MB",
        f"• <b>Uptime</b>: {up}",
        "",
        "<b>Storage</b>",
        root_txt,
    ]
    if is_ssd_configured():
        ssd_txt, _ = disk_line(f"SSD ({SSD_MOUNT})", SSD_MOUNT)
        lines.append(ssd_txt)
    lan_ip, ts_ip, _ = get_ips()
    lines.extend(["", f"• <b>LAN</b>: <code>{lan_ip}</code> | <b>Tailscale</b>: <code>{ts_ip}</code>"])
    return "\n".join(lines)


def get_containers() -> list[tuple[str, str, str]]:
    rc, out = run_cmd(["docker", "ps", "-a", "--format", "{{.Names}}|{{.State}}|{{.Status}}"])
    if rc != 0 or not out:
        return []
    items = []
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            items.append((parts[0], parts[1], parts[2]))
    return items


def render_docker() -> tuple[str, dict]:
    items = get_containers()
    if not items:
        return "🐳 <b>Docker Containers</b>\n\nNo containers found (or Docker unreachable).", {
            "inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "docker"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]
        }
    lines = ["🐳 <b>Docker Containers</b>", ""]
    btn_rows = []
    pair = []
    for name, state, status in items:
        dot = "🟢" if state == "running" else "🔴"
        lines.append(f"{dot} <b>{name}</b> — {status}")
        pair.append({"text": f"🔄 {name}", "callback_data": f"drestart:{name}"})
        if len(pair) == 2:
            btn_rows.append(pair)
            pair = []
    if pair:
        btn_rows.append(pair)
    btn_rows.append([{"text": "🔄 Refresh", "callback_data": "docker"}, {"text": "⬅️ Menu", "callback_data": "menu"}])
    return "\n".join(lines), {"inline_keyboard": btn_rows}


def render_ssd() -> tuple[str, dict]:
    mounted = os.path.ismount(SSD_MOUNT)
    ssd_txt, _ = disk_line(f"SSD ({SSD_MOUNT})", SSD_MOUNT)
    _, tail_log = run_cmd(["tail", "-n", "5", "/var/log/ssd-self-healing.log"])
    ejected_note = "\n⚠️ Safe-eject marker active" if os.path.exists(EJECT_FLAG) else ""
    lines = [
        "💾 <b>External SSD Status</b>",
        "",
        f"• <b>Status</b>: {'🟢 Mounted' if mounted else '🔴 Unmounted'}{ejected_note}",
        ssd_txt,
    ]
    if tail_log:
        lines.extend(["", "<b>Recent Self-Heal Log</b>", f"<pre>{html.escape(tail_log[-800:])}</pre>"])
    kb = {
        "inline_keyboard": [
            [
                {"text": "🩺 Force Heal & Remount", "callback_data": "ssd_heal"},
                {"text": "⏏️ Safe Eject SSD", "callback_data": "confirm_eject"},
            ],
            [{"text": "🔄 Refresh", "callback_data": "ssd"}, {"text": "⬅️ Menu", "callback_data": "menu"}],
        ]
    }
    return "\n".join(lines), kb


def render_net() -> str:
    host = socket.gethostname()
    lan_ip, ts_ip, ssid = get_ips()
    base = lan_ip if lan_ip != "N/A" else f"{host}.local"
    lines = [
        f"🌐 <b>{host} — Network & URLs</b>",
        "",
        f"• <b>Wi-Fi SSID</b>: {ssid}",
        f"• <b>LAN IP</b>: <code>{lan_ip}</code>",
        f"• <b>Tailscale IP</b>: <code>{ts_ip}</code>",
        "",
        "<b>Services</b>",
        f"• Homepage: http://{base}:3000",
        f"• Navidrome: http://{base}:4533",
        f"• WebDAV Files: http://{base}:8085",
        f"• FileBrowser: http://{base}:8080",
        f"• Syncthing: http://{base}:8384",
        f"• Cockpit: https://{base}:9090",
    ]
    return "\n".join(lines)


def handle_message(chat_id: str, m: dict) -> None:
    media = m.get("document") or m.get("video") or m.get("audio") or m.get("voice")
    if media:
        file_id = media["file_id"]
        file_size = int(media.get("file_size") or 0)
        fname = media.get("file_name")
        if not fname:
            ext = mimetypes.guess_extension(media.get("mime_type") or "") or (".mp4" if m.get("video") else ".bin")
            fname = f"telegram_{m.get('message_id', int(time.time()))}{ext}"
        threading.Thread(
            target=download_tg_media_worker,
            args=(chat_id, m["message_id"], file_id, fname, file_size),
            daemon=True,
        ).start()
        return

    text = (m.get("text") or m.get("caption") or "").strip()
    if not text:
        return

    url_match = re.search(r"(https?://[^\s<>\"']+)", text)
    if text.lower().startswith("/dl ") and url_match:
        threading.Thread(target=download_url_worker, args=(chat_id, url_match.group(1)), daemon=True).start()
        return
    if not text.startswith("/") and url_match:
        threading.Thread(target=download_url_worker, args=(chat_id, url_match.group(1)), daemon=True).start()
        return

    cmd = text.split()[0].lower().split("@")[0]
    if cmd in ("/start", "/menu", "/help"):
        send_msg(
            chat_id,
            f"🍓 <b>{socket.gethostname()} Control Panel</b>\n"
            "Tap a button below, or send any <b>link / file</b> to download it to <code>/mnt/music/Downloads</code>:",
            main_menu_kb(),
        )
    elif cmd == "/stats":
        send_msg(chat_id, render_stats(), {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "stats"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]})
    elif cmd == "/docker":
        body, kb = render_docker()
        send_msg(chat_id, body, kb)
    elif cmd == "/downloads":
        body, kb = render_downloads()
        send_msg(chat_id, body, kb)
    elif cmd == "/ssd" and is_ssd_configured():
        body, kb = render_ssd()
        send_msg(chat_id, body, kb)
    elif cmd == "/net":
        send_msg(chat_id, render_net(), {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "net"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]})
    elif cmd == "/reboot":
        send_msg(chat_id, "⚠️ Are you sure you want to <b>REBOOT</b> the Raspberry Pi?", {
            "inline_keyboard": [[{"text": "✅ Confirm Reboot", "callback_data": "do_reboot"}, {"text": "❌ Cancel", "callback_data": "menu"}]]
        })
    elif cmd == "/shutdown":
        send_msg(chat_id, "⚠️ Are you sure you want to <b>SHUT DOWN</b> the Raspberry Pi?\n<i>You will need to power cycle it to turn it back on.</i>", {
            "inline_keyboard": [[{"text": "✅ Confirm Shutdown", "callback_data": "do_shutdown"}, {"text": "❌ Cancel", "callback_data": "menu"}]]
        })
    else:
        send_msg(chat_id, "Commands: /menu, /stats, /docker, /downloads, /ssd, /net, /dl &lt;url&gt;, /reboot, /shutdown", main_menu_kb())


def handle_callback(cb: dict) -> None:
    cb_id = cb["id"]
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    msg_id = msg.get("message_id")
    data = cb.get("data", "")

    if chat_id != ALLOWED_CHAT_ID:
        answer_cb(cb_id, "Unauthorized", alert=True)
        return

    if data == "menu":
        answer_cb(cb_id)
        edit_msg(chat_id, msg_id, f"🍓 <b>{socket.gethostname()} Control Panel</b>\nChoose an action:", main_menu_kb())
    elif data == "stats":
        answer_cb(cb_id, "Updated")
        edit_msg(chat_id, msg_id, render_stats(), {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "stats"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]})
    elif data == "docker":
        answer_cb(cb_id)
        body, kb = render_docker()
        edit_msg(chat_id, msg_id, body, kb)
    elif data.startswith("drestart:"):
        cname = data.split(":", 1)[1]
        answer_cb(cb_id, f"Restarting {cname}...")
        rc, out = run_cmd(["docker", "restart", cname], timeout=30)
        body, kb = render_docker()
        prefix = f"✅ Restarted <b>{cname}</b>\n\n" if rc == 0 else f"❌ Failed to restart <b>{cname}</b>: {out}\n\n"
        edit_msg(chat_id, msg_id, prefix + body, kb)
    elif data == "downloads":
        answer_cb(cb_id)
        body, kb = render_downloads()
        edit_msg(chat_id, msg_id, body, kb)
    elif data.startswith("dlopen:"):
        jid = data.split(":", 1)[1]
        with DL_LOCK:
            job = ACTIVE_DOWNLOADS.get(jid)
        if not job:
            answer_cb(cb_id, "Download already finished")
        else:
            with job["lock"]:
                txt = job.get("text") or f"⬇️ <b>Downloading</b>\n<code>{html.escape(job['label'])}</code>\n• {html.escape(str(job.get('progress') or 'Working...'))}"
                new_id = send_msg(chat_id, txt, cancel_kb(jid))
                if new_id:
                    job["status_msg_id"] = new_id
            answer_cb(cb_id, "Live progress reopened")
    elif data.startswith("dlcancel:"):
        jid = data.split(":", 1)[1]
        with DL_LOCK:
            job = ACTIVE_DOWNLOADS.get(jid)
        if job:
            job["cancelled"] = True
            threading.Thread(target=stop_job_proc, args=(job,), daemon=True).start()
            answer_cb(cb_id, "Cancelling & cleaning up...")
        else:
            answer_cb(cb_id, "Download already finished")
    elif data == "ssd":
        answer_cb(cb_id)
        body, kb = render_ssd()
        edit_msg(chat_id, msg_id, body, kb)
    elif data == "ssd_heal":
        answer_cb(cb_id, "Running SSD recovery...", alert=False)
        try:
            os.remove(EJECT_FLAG)
        except FileNotFoundError:
            pass
        rc, out = run_cmd(["sudo", "-n", "/usr/local/bin/ssd-hotplug-recover.sh", "--force"], timeout=60)
        body, kb = render_ssd()
        prefix = "✅ SSD heal completed.\n\n" if rc == 0 else f"❌ SSD heal failed:\n<pre>{html.escape(out[-400:])}</pre>\n\n"
        edit_msg(chat_id, msg_id, prefix + body, kb)
    elif data == "confirm_eject":
        answer_cb(cb_id)
        edit_msg(chat_id, msg_id, f"⚠️ <b>Safe Eject SSD?</b>\nThis stops containers locking the drive and unmounts <code>{SSD_MOUNT}</code>.", {
            "inline_keyboard": [[{"text": "⏏️ Confirm Eject", "callback_data": "do_eject"}, {"text": "❌ Cancel", "callback_data": "ssd"}]]
        })
    elif data == "do_eject":
        answer_cb(cb_id, "Ejecting SSD...")
        with open(EJECT_FLAG, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
        rc, out = run_cmd(["sudo", "-n", "/usr/local/bin/ssd-eject"], timeout=45)
        if rc == 0:
            edit_msg(chat_id, msg_id, "✅ <b>SSD safely ejected!</b> You can unplug it now.", {
                "inline_keyboard": [[{"text": "💾 SSD Status", "callback_data": "ssd"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]
            })
        else:
            edit_msg(chat_id, msg_id, f"❌ Eject failed:\n<pre>{html.escape(out[-500:])}</pre>", {
                "inline_keyboard": [[{"text": "⬅️ Back", "callback_data": "ssd"}]]
            })
    elif data == "net":
        answer_cb(cb_id)
        edit_msg(chat_id, msg_id, render_net(), {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "net"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]})
    elif data == "confirm_reboot":
        answer_cb(cb_id)
        edit_msg(chat_id, msg_id, "⚠️ Are you sure you want to <b>REBOOT</b> the Raspberry Pi?", {
            "inline_keyboard": [[{"text": "✅ Confirm Reboot", "callback_data": "do_reboot"}, {"text": "❌ Cancel", "callback_data": "menu"}]]
        })
    elif data == "do_reboot":
        global SHUTDOWN_NOTIFIED
        SHUTDOWN_NOTIFIED = True
        save_power_state(get_boot_id(), clean_shutdown=True)
        answer_cb(cb_id, "Rebooting now...")
        edit_msg(chat_id, msg_id, "🔄 <b>Rebooting Raspberry Pi now...</b>")
        subprocess.Popen(["sudo", "-n", "/sbin/reboot"])
    elif data == "confirm_shutdown":
        answer_cb(cb_id)
        edit_msg(chat_id, msg_id, "⚠️ Are you sure you want to <b>SHUT DOWN</b> the Raspberry Pi?\n<i>You will need to power cycle it to turn it back on.</i>", {
            "inline_keyboard": [[{"text": "✅ Confirm Shutdown", "callback_data": "do_shutdown"}, {"text": "❌ Cancel", "callback_data": "menu"}]]
        })
    elif data == "do_shutdown":
        SHUTDOWN_NOTIFIED = True
        save_power_state(get_boot_id(), clean_shutdown=True)
        answer_cb(cb_id, "Shutting down now...")
        edit_msg(chat_id, msg_id, "⏻ <b>Shutting down Raspberry Pi now...</b>")
        subprocess.Popen(["sudo", "-n", "/sbin/poweroff"])


def get_boot_id() -> str:
    try:
        with open(BOOT_ID_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def load_power_state() -> dict:
    try:
        with open(POWER_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_power_state(boot_id: str, clean_shutdown: bool, last_alive: float | None = None) -> None:
    tmp = POWER_STATE_PATH + ".tmp"
    payload = {
        "boot_id": boot_id,
        "clean_shutdown": bool(clean_shutdown),
        "last_alive": round(last_alive if last_alive is not None else time.time(), 1),
    }
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, POWER_STATE_PATH)
    except Exception as exc:
        print(f"[WARN] save_power_state failed: {exc}", flush=True)


def read_throttled_flags() -> int:
    rc, out = run_cmd(["vcgencmd", "get_throttled"], timeout=4)
    if rc == 0 and "=" in out:
        try:
            return int(out.split("=", 1)[1].strip(), 16)
        except ValueError:
            pass
    return 0


def fmt_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def collect_boot_recovery_notes(power_cut: bool, cleaned_temps: list[str]) -> list[str]:
    """Inspect current boot logs for recovery actions triggered after a power cut."""
    notes: list[str] = []

    rc, kout = run_cmd(["journalctl", "-b", "-k", "--no-pager", "-q"], timeout=8)
    if rc == 0 and kout:
        klow = kout.lower()
        if "orphan cleanup" in klow or "recovery complete" in klow or "replaying journal" in klow:
            notes.append("Root ext4 filesystem ran orphan cleanup / journal recovery")

    rc, fout = run_cmd(["journalctl", "-b", "-u", "systemd-fsck*", "--no-pager", "-q"], timeout=8)
    if rc == 0 and fout:
        flow = fout.lower()
        if "dirty bit" in flow or "repaired" in flow or "fixed" in flow or "removing dirty" in flow:
            notes.append("Boot/disk fsck repaired dirty bit or filesystem inconsistencies")

    if is_ssd_configured():
        rc, bout = run_cmd(["journalctl", "-b", "-u", "ssd-boot-heal.service", "--no-pager", "-q"], timeout=8)
        if rc == 0 and bout:
            blow = bout.lower()
            if "empty the journal" in blow or "dirty flag" in blow or "corrupt" in blow:
                notes.append("SSD pre-mount heal (ntfsfix -d) repaired NTFS dirty flag / journal")
            elif power_cut and "ntfs partition" in blow:
                notes.append("SSD pre-mount NTFS check/heal ran (ntfsfix -d)")

        rc, hout = run_cmd(["journalctl", "-b", "-u", "ssd-hotplug.service", "--no-pager", "-q"], timeout=8)
        if rc == 0 and hout and ("running ntfsfix" in hout.lower() or "explicit ntfs3 mount completed" in hout.lower()):
            notes.append("SSD hotplug recovery remounted SSD and restarted containers")

    if cleaned_temps:
        notes.append(f"Purged {len(cleaned_temps)} incomplete download temp file(s) left by interruption")

    tflags = read_throttled_flags()
    if tflags & 0x10001:
        notes.append(f"Firmware flagged under-voltage (&lt;4.63V, throttled=0x{tflags:x})")

    return notes


def register_commands() -> None:
    cmds = [
        {"command": "menu", "description": "Open control panel menu"},
        {"command": "stats", "description": "Live CPU, temp, RAM, disk & IP stats"},
        {"command": "downloads", "description": "SSD downloader & active transfers"},
        {"command": "dl", "description": "Download a link to SSD (/dl <url>)"},
        {"command": "docker", "description": "Manage & restart Docker containers"},
    ]
    if is_ssd_configured():
        cmds.append({"command": "ssd", "description": "SSD status, self-heal & safe eject"})
    cmds.extend([
        {"command": "net", "description": "Network, Wi-Fi & service URLs"},
        {"command": "reboot", "description": "Reboot Pi (with confirmation)"},
        {"command": "shutdown", "description": "Shut down Pi (with confirmation)"},
    ])
    tg_call("setMyCommands", {"commands": cmds}, timeout=10)
    tg_call("setChatMenuButton", {"menu_button": {"type": "commands"}}, timeout=10)


def handle_sigterm(signum: int, _frame: object) -> None:
    rc, jobs = run_cmd(["systemctl", "list-jobs", "--no-legend"], timeout=3)
    jlow = jobs.lower() if rc == 0 else ""
    rc_state, sstate = run_cmd(["systemctl", "is-system-running"], timeout=2)
    is_system_stop = (
        "shutdown.target" in jlow
        or "reboot.target" in jlow
        or "poweroff.target" in jlow
        or "halt.target" in jlow
        or "stopping" in sstate.lower()
    )
    if is_system_stop:
        save_power_state(get_boot_id(), clean_shutdown=True)
        if not SHUTDOWN_NOTIFIED:
            if "reboot.target" in jlow:
                send_msg(ALLOWED_CHAT_ID, f"🔄 <b>{socket.gethostname()} is rebooting...</b>")
            else:
                send_msg(ALLOWED_CHAT_ID, f"⏻ <b>{socket.gethostname()} is shutting down (power loss / poweroff)...</b>")
    raise SystemExit(0)


def monitor_loop() -> None:
    last_temp_alert = 0.0
    temp_alert_active = False
    last_uv_alert = 0.0
    uv_alert_active = False
    last_disk_alert: dict[str, float] = {}
    ssd_was_mounted = os.path.ismount(SSD_MOUNT) if is_ssd_configured() else False
    prev_running = {name for name, st, _ in get_containers() if st == "running"}
    cur_boot_id = get_boot_id()

    time.sleep(20)
    while True:
        try:
            now = time.time()
            save_power_state(cur_boot_id, clean_shutdown=False, last_alive=now)

            tflags = read_throttled_flags()
            if tflags & 0x1:
                if not uv_alert_active or now - last_uv_alert > 900:
                    send_msg(
                        ALLOWED_CHAT_ID,
                        f"⚡⚠️ <b>Power / Under-Voltage Alert!</b>\nInput voltage dropped below <b>4.63V</b> (<code>throttled=0x{tflags:x}</code>). Check power supply or impending outage.",
                    )
                    uv_alert_active = True
                    last_uv_alert = now
            elif uv_alert_active:
                send_msg(ALLOWED_CHAT_ID, "🔌 <b>Power Voltage Normal</b>\nSupply voltage stabilized above 4.63V.")
                uv_alert_active = False

            temp = read_cpu_temp()
            if temp is not None:
                if temp >= TEMP_ALERT_C and (not temp_alert_active or now - last_temp_alert > 1800):
                    send_msg(ALLOWED_CHAT_ID, f"🔥 <b>High CPU Temperature Alert</b>\nCurrent temp: <b>{temp}°C</b> (threshold {TEMP_ALERT_C}°C)")
                    temp_alert_active = True
                    last_temp_alert = now
                elif temp_alert_active and temp <= TEMP_ALERT_C - 8:
                    send_msg(ALLOWED_CHAT_ID, f"❄️ <b>CPU Temperature Normal</b>\nTemp dropped to <b>{temp}°C</b>")
                    temp_alert_active = False

            check_paths = ["/"] + ([SSD_MOUNT] if is_ssd_configured() and os.path.ismount(SSD_MOUNT) else [])
            for path in check_paths:
                txt, pct = disk_line(path, path)
                if pct >= DISK_ALERT_PCT and now - last_disk_alert.get(path, 0) > 21600:
                    send_msg(ALLOWED_CHAT_ID, f"⚠️ <b>Low Disk Space Alert</b>\n{txt}")
                    last_disk_alert[path] = now

            if is_ssd_configured():
                mounted_now = os.path.ismount(SSD_MOUNT)
                if ssd_was_mounted and not mounted_now and not os.path.exists(EJECT_FLAG):
                    send_msg(ALLOWED_CHAT_ID, f"🚨 <b>External SSD Disconnected!</b>\n<code>{SSD_MOUNT}</code> is no longer mounted.", {
                        "inline_keyboard": [[{"text": "🩺 Force Heal & Remount", "callback_data": "ssd_heal"}]]
                    })
                elif not ssd_was_mounted and mounted_now and os.path.exists(EJECT_FLAG):
                    try:
                        os.remove(EJECT_FLAG)
                    except FileNotFoundError:
                        pass
                ssd_was_mounted = mounted_now

            if not os.path.exists(EJECT_FLAG):
                current_items = get_containers()
                if current_items:
                    cur_running = {n for n, s, _ in current_items if s == "running"}
                    stopped = sorted(prev_running - cur_running)
                    if stopped:
                        names_str = ", ".join(f"<code>{n}</code>" for n in stopped)
                        send_msg(ALLOWED_CHAT_ID, f"⚠️ <b>Container Stopped Alert</b>\nStopped: {names_str}", {
                            "inline_keyboard": [[{"text": "🐳 View Containers", "callback_data": "docker"}]]
                        })
                    prev_running = cur_running
        except Exception as exc:
            print(f"[WARN] monitor_loop error: {exc}", flush=True)

        time.sleep(60)


def send_boot_alert(power_cut: bool = False, prev_state: dict | None = None, recovery_notes: list[str] | None = None) -> None:
    lan_ip, ts_ip, ssid = get_ips()
    temp = read_cpu_temp()
    ssd_status = "🟢 Mounted" if (is_ssd_configured() and os.path.ismount(SSD_MOUNT)) else ("🔴 Unmounted" if is_ssd_configured() else "N/A")
    lines = [
        f"✅ <b>{socket.gethostname()} is Online</b>",
        f"• <b>LAN IP</b>: <code>{lan_ip}</code>",
        f"• <b>Tailscale</b>: <code>{ts_ip}</code>",
        f"• <b>Wi-Fi</b>: {ssid}",
        f"• <b>CPU Temp</b>: {f'{temp}°C' if temp is not None else 'N/A'}",
        f"• <b>SSD ({SSD_MOUNT})</b>: {ssd_status}",
    ]
    if power_cut:
        last_alive = (prev_state or {}).get("last_alive")
        lines.extend(["", "⚡ <b>Unexpected Power Cut / Unclean Shutdown Detected!</b>"])
        if last_alive:
            last_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(last_alive)))
            outage = fmt_duration(time.time() - float(last_alive))
            lines.append(f"• <b>Last Alive</b>: <code>{last_str}</code> (down ~{outage})")
    if recovery_notes:
        lines.extend(["", "🛠 <b>Extra Boot Recovery Steps</b>"])
        for note in recovery_notes:
            lines.append(f"• {note}")
    send_msg(ALLOWED_CHAT_ID, "\n".join(lines), main_menu_kb())


def main() -> None:
    if not BOT_TOKEN or not ALLOWED_CHAT_ID:
        print("[ERROR] BOT_TOKEN and ALLOWED_CHAT_ID must be set in .env", flush=True)
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, handle_sigterm)
    print(f"[INFO] Starting Pi Telegram Bot for chat_id={ALLOWED_CHAT_ID}", flush=True)
    register_commands()

    cleaned_temps = cleanup_stale_temps(DOWNLOAD_DIR)
    prev_state = load_power_state()
    cur_boot_id = get_boot_id()
    is_new_boot = bool(prev_state.get("boot_id")) and prev_state.get("boot_id") != cur_boot_id
    power_cut = is_new_boot and not bool(prev_state.get("clean_shutdown", False))
    recovery_notes = collect_boot_recovery_notes(power_cut, cleaned_temps) if (is_new_boot or cleaned_temps) else []
    save_power_state(cur_boot_id, clean_shutdown=False)

    send_boot_alert(power_cut=power_cut, prev_state=prev_state, recovery_notes=recovery_notes)

    t = threading.Thread(target=monitor_loop, daemon=True)
    t.start()

    offset = 0
    while True:
        res = tg_call("getUpdates", {"offset": offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]}, timeout=40)
        if not res or not res.get("ok"):
            time.sleep(5)
            continue
        for upd in res.get("result", []):
            offset = upd["update_id"] + 1
            try:
                if "callback_query" in upd:
                    handle_callback(upd["callback_query"])
                elif "message" in upd:
                    m = upd["message"]
                    cid = str((m.get("chat") or {}).get("id", ""))
                    if cid != ALLOWED_CHAT_ID:
                        print(f"[WARN] Ignored message from unauthorized chat_id={cid}", flush=True)
                        continue
                    handle_message(cid, m)
            except Exception as exc:
                print(f"[WARN] update handling error: {exc}", flush=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Raspberry Pi Homelab Telegram Bot
Provides interactive inline menus for system stats, Docker containers,
SSD self-healing/eject tools, safe power controls, and automated alerts.
Zero external Python dependencies (stdlib only).
"""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ENV_PATH = os.environ.get("PI_BOT_ENV", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
EJECT_FLAG = "/tmp/pi-bot-ssd-eject.flag"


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
TEMP_ALERT_C = float(os.environ.get("TEMP_ALERT_C") or CFG.get("TEMP_ALERT_C", "78"))
DISK_ALERT_PCT = float(os.environ.get("DISK_ALERT_PCT") or CFG.get("DISK_ALERT_PCT", "90"))
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"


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
    except Exception as exc:
        print(f"[WARN] tg_call {method} failed: {exc}", flush=True)
        return None


def send_msg(chat_id: str | int, text: str, reply_markup: dict | None = None) -> None:
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    tg_call("sendMessage", payload)


def edit_msg(chat_id: str | int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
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
    if not res or not res.get("ok"):
        send_msg(chat_id, text, reply_markup)


def answer_cb(cb_id: str, text: str = "", alert: bool = False) -> None:
    tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": text, "show_alert": alert})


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
            {"text": "🌐 Network & URLs", "callback_data": "net"},
        ],
        [
            {"text": "🔄 Reboot Pi", "callback_data": "confirm_reboot"},
            {"text": "⏻ Shutdown Pi", "callback_data": "confirm_shutdown"},
        ],
    ]
    if is_ssd_configured():
        rows[1].insert(0, {"text": "💾 SSD Tools", "callback_data": "ssd"})
    return {"inline_keyboard": rows}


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
        f"💾 <b>External SSD Status</b>",
        "",
        f"• <b>Status</b>: {'🟢 Mounted' if mounted else '🔴 Unmounted'}{ejected_note}",
        ssd_txt,
    ]
    if tail_log:
        lines.extend(["", "<b>Recent Self-Heal Log</b>", f"<pre>{tail_log[-800:]}</pre>"])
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


def handle_text(chat_id: str, text: str) -> None:
    cmd = text.strip().split()[0].lower()
    if cmd in ("/start", "/menu", "/help"):
        send_msg(chat_id, f"🍓 <b>{socket.gethostname()} Control Panel</b>\nChoose an action:", main_menu_kb())
    elif cmd == "/stats":
        send_msg(chat_id, render_stats(), {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "stats"}, {"text": "⬅️ Menu", "callback_data": "menu"}]]})
    elif cmd == "/docker":
        body, kb = render_docker()
        send_msg(chat_id, body, kb)
    elif cmd == "/ssd" and is_ssd_configured():
        body, kb = render_ssd()
        send_msg(chat_id, body, kb)
    elif cmd == "/reboot":
        send_msg(chat_id, "⚠️ Are you sure you want to <b>REBOOT</b> the Raspberry Pi?", {
            "inline_keyboard": [[{"text": "✅ Confirm Reboot", "callback_data": "do_reboot"}, {"text": "❌ Cancel", "callback_data": "menu"}]]
        })
    elif cmd == "/shutdown":
        send_msg(chat_id, "⚠️ Are you sure you want to <b>SHUT DOWN</b> the Raspberry Pi?\n<i>You will need to power cycle it to turn it back on.</i>", {
            "inline_keyboard": [[{"text": "✅ Confirm Shutdown", "callback_data": "do_shutdown"}, {"text": "❌ Cancel", "callback_data": "menu"}]]
        })
    else:
        send_msg(chat_id, "Available commands: /menu, /stats, /docker, /ssd, /reboot, /shutdown", main_menu_kb())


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
        prefix = "✅ SSD heal completed.\n\n" if rc == 0 else f"❌ SSD heal failed:\n<pre>{out[-400:]}</pre>\n\n"
        edit_msg(chat_id, msg_id, prefix + body, kb)
    elif data == "confirm_eject":
        answer_cb(cb_id)
        edit_msg(chat_id, msg_id, "⚠️ <b>Safe Eject SSD?</b>\nThis stops containers locking the drive and unmounts <code>/mnt/music</code>.", {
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
            edit_msg(chat_id, msg_id, f"❌ Eject failed:\n<pre>{out[-500:]}</pre>", {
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
        answer_cb(cb_id, "Rebooting now...")
        edit_msg(chat_id, msg_id, "🔄 <b>Rebooting Raspberry Pi now...</b>")
        subprocess.Popen(["sudo", "-n", "/sbin/reboot"])
    elif data == "confirm_shutdown":
        answer_cb(cb_id)
        edit_msg(chat_id, msg_id, "⚠️ Are you sure you want to <b>SHUT DOWN</b> the Raspberry Pi?\n<i>You will need to power cycle it to turn it back on.</i>", {
            "inline_keyboard": [[{"text": "✅ Confirm Shutdown", "callback_data": "do_shutdown"}, {"text": "❌ Cancel", "callback_data": "menu"}]]
        })
    elif data == "do_shutdown":
        answer_cb(cb_id, "Shutting down now...")
        edit_msg(chat_id, msg_id, "⏻ <b>Shutting down Raspberry Pi now...</b>")
        subprocess.Popen(["sudo", "-n", "/sbin/poweroff"])


def monitor_loop() -> None:
    last_temp_alert = 0.0
    temp_alert_active = False
    last_disk_alert: dict[str, float] = {}
    ssd_was_mounted = os.path.ismount(SSD_MOUNT) if is_ssd_configured() else False
    prev_running = {name for name, st, _ in get_containers() if st == "running"}

    time.sleep(20)
    while True:
        try:
            now = time.time()
            # 1. CPU Temperature alert
            temp = read_cpu_temp()
            if temp is not None:
                if temp >= TEMP_ALERT_C and (not temp_alert_active or now - last_temp_alert > 1800):
                    send_msg(ALLOWED_CHAT_ID, f"🔥 <b>High CPU Temperature Alert</b>\nCurrent temp: <b>{temp}°C</b> (threshold {TEMP_ALERT_C}°C)")
                    temp_alert_active = True
                    last_temp_alert = now
                elif temp_alert_active and temp <= TEMP_ALERT_C - 8:
                    send_msg(ALLOWED_CHAT_ID, f"❄️ <b>CPU Temperature Normal</b>\nTemp dropped to <b>{temp}°C</b>")
                    temp_alert_active = False

            # 2. Disk usage alert
            check_paths = ["/"] + ([SSD_MOUNT] if is_ssd_configured() and os.path.ismount(SSD_MOUNT) else [])
            for path in check_paths:
                txt, pct = disk_line(path, path)
                if pct >= DISK_ALERT_PCT and now - last_disk_alert.get(path, 0) > 21600:
                    send_msg(ALLOWED_CHAT_ID, f"⚠️ <b>Low Disk Space Alert</b>\n{txt}")
                    last_disk_alert[path] = now

            # 3. SSD unexpected unmount alert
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

            # 4. Container crash/stop alert (skip when intentionally ejected)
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


def send_boot_alert() -> None:
    lan_ip, ts_ip, ssid = get_ips()
    temp = read_cpu_temp()
    ssd_status = "🟢 Mounted" if (is_ssd_configured() and os.path.ismount(SSD_MOUNT)) else ("🔴 Unmounted" if is_ssd_configured() else "N/A")
    msg = (
        f"✅ <b>{socket.gethostname()} is Online</b>\n"
        f"• <b>LAN IP</b>: <code>{lan_ip}</code>\n"
        f"• <b>Tailscale</b>: <code>{ts_ip}</code>\n"
        f"• <b>Wi-Fi</b>: {ssid}\n"
        f"• <b>CPU Temp</b>: {f'{temp}°C' if temp is not None else 'N/A'}\n"
        f"• <b>SSD ({SSD_MOUNT})</b>: {ssd_status}"
    )
    send_msg(ALLOWED_CHAT_ID, msg, main_menu_kb())


def main() -> None:
    if not BOT_TOKEN or not ALLOWED_CHAT_ID:
        print("[ERROR] BOT_TOKEN and ALLOWED_CHAT_ID must be set in .env", flush=True)
        raise SystemExit(1)

    print(f"[INFO] Starting Pi Telegram Bot for chat_id={ALLOWED_CHAT_ID}", flush=True)
    send_boot_alert()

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
                    text = m.get("text") or ""
                    if text:
                        handle_text(cid, text)
            except Exception as exc:
                print(f"[WARN] update handling error: {exc}", flush=True)


if __name__ == "__main__":
    main()

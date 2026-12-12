# Raspberry Pi Homelab & Self-Healing Media Server Setup

Interactive provisioning script to turn a fresh Raspberry Pi (Debian / Raspberry Pi OS) into a resilient self-hosted media & homelab server.

## Quick Start

```bash
git clone <your-repo-url>
cd pi-server-setup
chmod +x setup.sh
./setup.sh
```

The script automatically elevates with `sudo` and prompts you step-by-step with `[Y/n]` questions.

## What It Configures

### 1. System & Wi-Fi Hardening
- Optional passwordless `sudo`
- Systemd user lingering (`loginctl enable-linger`)
- Disables Wi-Fi power-save (`disable-wifi-powersave.service`)
- Optional automatic Wi-Fi Hotspot Fallback (`wifi-hotspot-fallback.service`) when disconnected from known networks

### 2. External SSD & Self-Healing Stack (NTFS & ext4)
- Prompts whether an external SSD/USB drive is connected
- Lets you keep your existing filesystem (**NTFS** or **ext4**) or format the drive cleanly
- Configures `/etc/fstab` by UUID (`ntfs3` with `force` for NTFS, or `noatime` for ext4)
- Installs automated boot repair (`ssd-boot-heal.service`), USB hotplug auto-repair & mount (`99-external-ssd.rules` + `ssd-hotplug.service`), Docker boot dependency ordering, and a safe unmount command (`sudo ssd-eject`)

### 3. Docker & Homelab Stack (Selectable `[Y/n]`)
- **Docker Engine & Compose** + `homelab` bridge network
- **Navidrome** (`:4533`) — FLAC lossless music streaming
- **FileBrowser Quantum** (`:8080`) — Web file manager with `tmpfs` cache
- **Syncthing** (`:8384` / `:22000`) — Continuous multi-device folder sync
- **WebDAV (`dufs`)** (`:8085` HTTP / `:8086` HTTPS) — Fast browser & WebDAV file/folder manager and transfer server (auto-generates local CA + SAN TLS cert)
- **Homepage + Glances** (`:3000` / `:61208`) — Glassmorphic dashboard with automatic hostname/IP link rewriting (works over LAN IP, `.local`, and Tailscale)

### 4. System Administration, Alerts & Remote Access
- **Telegram Control, Alert & Downloader Bot** — Python bot with inline buttons for live system stats (CPU, temp, RAM, disks, IPs), Docker container status/restart, SSD heal/eject, confirmed reboot/shutdown, automatic boot/thermal/disk/container/SSD alerts, plus an SSD **Downloader** (`aria2c` direct links, `yt-dlp` video links, Telegram files <=20 MB out-of-the-box, and up to **2 GB** Telegram movie files when optional `TG_API_ID` & `TG_API_HASH` from `my.telegram.org` are set) saving cleanly into `${SSD_MOUNT}/Downloads` (separate from music albums)
- **Cockpit** (`:9090`) — Web-based Linux administration console
- **Tailscale** — Mesh VPN
- **Raspberry Pi Connect Lite** — Headless remote shell

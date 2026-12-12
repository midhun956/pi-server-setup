#!/usr/bin/env bash
# ==============================================================================
# Raspberry Pi Homelab & Media Server Setup Script
# ==============================================================================
# Automates full server provisioning:
#   - Base hardening, passwordless sudo, user lingering, Wi-Fi power-save off
#   - Optional automatic Wi-Fi Hotspot Fallback service (NetworkManager AP)
#   - Optional External SSD self-healing & hotplug setup (NTFS or ext4)
#   - Docker Engine + Docker Compose + external 'homelab' bridge network
#   - Selectable Docker apps: Navidrome, FileBrowser Quantum, Syncthing,
#     Homepage Dashboard + Glances (with custom glassmorphism UI & dynamic URLs)
#   - Selectable Admin tools: Cockpit, Tailscale, Raspberry Pi Connect Lite
# ==============================================================================

set -euo pipefail

# Preserve invoking user across sudo re-exec
if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
    exec sudo -E bash "$0" "$@"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SUDO_USER:-$(id -un 1000 2>/dev/null || echo pi)}"
if [[ "$TARGET_USER" == "root" ]]; then
    TARGET_USER="$(id -un 1000 2>/dev/null || echo root)"
fi
TARGET_UID="$(id -u "$TARGET_USER")"
TARGET_GID="$(id -g "$TARGET_USER")"
TARGET_GROUP="$(id -gn "$TARGET_USER")"
TARGET_HOME="$(eval echo "~$TARGET_USER")"
PI_HOSTNAME="$(hostname)"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $*"; }
log_ok()   { echo -e "${GREEN}[OK]${NC} $*"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_err()  { echo -e "${RED}[ERROR]${NC} $*" >&2; }
section()  { echo -e "\n${CYAN}${BOLD}=== $* ===${NC}"; }

ask_yn() {
    local prompt="$1"
    local default="${2:-Y}"
    local reply hint

    if [[ "${default^^}" == "Y" ]]; then
        hint="[Y/n]"
    else
        hint="[y/N]"
    fi

    while true; do
        read -r -p "$(echo -e "${BOLD}${prompt}${NC} ${hint}: ")" reply
        reply="${reply:-$default}"
        case "${reply^^}" in
            Y|YES) return 0 ;;
            N|NO)  return 1 ;;
            *) echo "Please answer y or n." ;;
        esac
    done
}

ask_input() {
    local prompt="$1"
    local default="${2:-}"
    local reply
    if [[ -n "$default" ]]; then
        read -r -p "$(echo -e "${BOLD}${prompt}${NC} [${default}]: ")" reply
        echo "${reply:-$default}"
    else
        read -r -p "$(echo -e "${BOLD}${prompt}${NC}: ")" reply
        echo "$reply"
    fi
}

ask_secret() {
    local prompt="$1"
    local default="${2:-}"
    local reply
    if [[ -n "$default" ]]; then
        read -r -s -p "$(echo -e "${BOLD}${prompt}${NC} [press Enter for default]: ")" reply
        echo "" >&2
        echo "${reply:-$default}"
    else
        read -r -s -p "$(echo -e "${BOLD}${prompt}${NC}: ")" reply
        echo "" >&2
        echo "$reply"
    fi
}

clear
echo -e "${CYAN}${BOLD}"
echo "=============================================================="
echo "     Raspberry Pi Homelab & Self-Healing Media Server Setup   "
echo "=============================================================="
echo -e "${NC}"
echo "Target user : $TARGET_USER (uid=$TARGET_UID, gid=$TARGET_GID)"
echo "Home dir    : $TARGET_HOME"
echo "Hostname    : $PI_HOSTNAME"
echo ""

# ------------------------------------------------------------------------------
# 1. Interactive Questionnaire
# ------------------------------------------------------------------------------
section "1. System & Network Options"

DO_NOPASSWD=false
DO_LINGER=false
DO_WIFI_POWERSAVE=false
DO_HOTSPOT_FALLBACK=false

ask_yn "Enable passwordless sudo for $TARGET_USER?" "Y" && DO_NOPASSWD=true
ask_yn "Enable systemd user lingering (keeps user services running after logout)?" "Y" && DO_LINGER=true
ask_yn "Disable Wi-Fi power management (prevents SSH/Sync drops)?" "Y" && DO_WIFI_POWERSAVE=true
ask_yn "Set up automatic Wi-Fi Hotspot Fallback (starts AP when no known Wi-Fi is around)?" "N" && DO_HOTSPOT_FALLBACK=true

HOTSPOT_SSID="Pi-Hotspot"
HOTSPOT_PASS=""
HOME_WIFI_CON=""
HOME_WIFI_SSID=""
PHONE_WIFI_SSID=""
if $DO_HOTSPOT_FALLBACK; then
    HOTSPOT_SSID="$(ask_input "  Fallback Hotspot SSID" "Pi-Hotspot")"
    while true; do
        HOTSPOT_PASS="$(ask_secret "  Fallback Hotspot WPA2 password (min 8 chars)" "raspberrypi")"
        if [[ ${#HOTSPOT_PASS} -ge 8 ]]; then break; fi
        log_warn "Password must be at least 8 characters."
    done
    DETECTED_CON="$(nmcli -t -f DEVICE,CONNECTION device status 2>/dev/null | awk -F: '$1=="wlan0" {print $2; exit}' || true)"
    DETECTED_SSID="$(nmcli -t -f GENERAL.CONNECTION device show wlan0 2>/dev/null | cut -d: -f2 || true)"
    HOME_WIFI_CON="$(ask_input "  Primary Wi-Fi NetworkManager connection name" "${DETECTED_CON:-preconfigured}")"
    HOME_WIFI_SSID="$(ask_input "  Primary Wi-Fi SSID" "${DETECTED_SSID:-MyHomeWiFi}")"
    PHONE_WIFI_SSID="$(ask_input "  Secondary/Phone Hotspot SSID (optional, leave blank to skip)" "")"
fi

section "2. Storage & External SSD Setup"

HAS_SSD=false
SSD_DEV=""
SSD_CREATE_GPT=false
SSD_MOUNT="/mnt/music"
MEDIA_SUBDIR="Music"
MEDIA_DIR=""
SSD_FSTYPE=""
SSD_FORMAT_TARGET=""
DO_SSD_SELF_HEAL=false

if ask_yn "Does this Pi have an external SSD/USB drive to configure?" "N"; then
    HAS_SSD=true
    echo ""
    log_info "Scanning for external drives/partitions (excluding OS root disk)..."
    ROOT_SRC="$(findmnt -n -o SOURCE / 2>/dev/null || true)"
    ROOT_DISK="$(lsblk -no PKNAME -p "$ROOT_SRC" 2>/dev/null || true)"

    mapfile -t CANDIDATE_LINES < <(
        lsblk -Ppo NAME,TYPE,SIZE,FSTYPE,LABEL,PKNAME 2>/dev/null | while IFS= read -r line; do
            [[ "$line" =~ TYPE=\"([^\"]*)\" ]] && p_type="${BASH_REMATCH[1]}" || continue
            [[ "$line" =~ NAME=\"([^\"]*)\" ]] && p_name="${BASH_REMATCH[1]}" || continue
            [[ "$line" =~ PKNAME=\"([^\"]*)\" ]] && p_pk="${BASH_REMATCH[1]}" || p_pk=""
            [[ "$p_type" == "part" ]] || continue
            [[ -n "$ROOT_DISK" && "$p_pk" == "$ROOT_DISK" ]] && continue
            [[ "$p_name" =~ mmcblk0|loop|zram ]] && continue
            echo "$line"
        done
    )

    lsblk -o NAME,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINT -p
    echo ""

    if [[ ${#CANDIDATE_LINES[@]} -gt 0 ]]; then
        echo "Detected external partitions:"
        idx=1
        CANDIDATE_DEVS=()
        for line in "${CANDIDATE_LINES[@]}"; do
            p_name=""; p_size=""; p_fs=""; p_label=""
            [[ "$line" =~ NAME=\"([^\"]*)\" ]] && p_name="${BASH_REMATCH[1]}"
            [[ "$line" =~ SIZE=\"([^\"]*)\" ]] && p_size="${BASH_REMATCH[1]}"
            [[ "$line" =~ FSTYPE=\"([^\"]*)\" ]] && p_fs="${BASH_REMATCH[1]}"
            [[ "$line" =~ LABEL=\"([^\"]*)\" ]] && p_label="${BASH_REMATCH[1]}"
            CANDIDATE_DEVS+=("$p_name")
            echo "  ${idx}) ${p_name} (${p_size}, fs=${p_fs:-unformatted}${p_label:+, label=${p_label}})"
            idx=$((idx + 1))
        done
        echo "  0) Enter a custom device path manually"
        echo ""
        while true; do
            PICK="$(ask_input "Select partition number or enter device path" "1")"
            if [[ "$PICK" =~ ^[0-9]+$ ]] && [[ "$PICK" -ge 1 ]] && [[ "$PICK" -le ${#CANDIDATE_DEVS[@]} ]]; then
                SSD_DEV="${CANDIDATE_DEVS[$((PICK - 1))]}"
                break
            elif [[ "$PICK" == "0" ]]; then
                SSD_DEV="$(ask_input "Enter target partition path (e.g. /dev/sda1)")"
                [[ -b "$SSD_DEV" ]] && break
                log_warn "Block device '$SSD_DEV' not found."
            elif [[ -b "$PICK" ]]; then
                SSD_DEV="$PICK"
                break
            else
                log_warn "Invalid selection '$PICK'. Pick a number above or a valid /dev/... path."
            fi
        done
    else
        while true; do
            SSD_DEV="$(ask_input "No external partitions auto-detected. Enter target device/partition path (e.g. /dev/sda1)")"
            if [[ -b "$SSD_DEV" ]]; then
                break
            fi
            log_warn "Block device '$SSD_DEV' not found. Please check lsblk output above."
        done
    fi

    # If user picked a whole disk with no partitions, queue GPT partition creation after confirmation
    if [[ "$(lsblk -no TYPE "$SSD_DEV" 2>/dev/null || true)" == "disk" ]]; then
        log_warn "$SSD_DEV is a whole disk rather than a partition."
        if ask_yn "Create a single GPT partition on $SSD_DEV (ERASES ALL DATA on $SSD_DEV)?" "N"; then
            CONFIRM_GPT="$(ask_input "Type YES-PARTITION to confirm creating GPT partition on $SSD_DEV" "cancel")"
            if [[ "$CONFIRM_GPT" == "YES-PARTITION" ]]; then
                SSD_CREATE_GPT=true
            else
                log_err "Partition creation not confirmed. Aborting."
                exit 1
            fi
        fi
    fi

    SSD_MOUNT="$(ask_input "Mount point for external SSD" "/mnt/music")"
    MEDIA_SUBDIR="$(ask_input "Media subfolder inside $SSD_MOUNT (leave empty for mount root)" "Music")"
    if [[ -n "$MEDIA_SUBDIR" ]]; then
        MEDIA_DIR="${SSD_MOUNT%/}/${MEDIA_SUBDIR#/}"
    else
        MEDIA_DIR="${SSD_MOUNT%/}"
    fi
    DOWNLOADS_DIR="${SSD_MOUNT%/}/Downloads"

    DETECTED_FS="$(blkid -s TYPE -o value "$SSD_DEV" 2>/dev/null || true)"
    echo ""
    echo "Detected filesystem on $SSD_DEV: ${DETECTED_FS:-unknown}"
    echo "Choose filesystem handling:"
    echo "  1) Keep existing filesystem (${DETECTED_FS:-specify manually})"
    echo "  2) Format as ext4 (Recommended for Linux server: fastest, journaled, native permissions - ERASES ALL DATA)"
    echo "  3) Format as NTFS (Windows plug-and-play compatible - ERASES ALL DATA)"

    while true; do
        FS_CHOICE="$(ask_input "Select option (1/2/3)" "1")"
        case "$FS_CHOICE" in
            1)
                if [[ "$DETECTED_FS" == "ntfs" || "$DETECTED_FS" == "ext4" ]]; then
                    SSD_FSTYPE="$DETECTED_FS"
                    break
                else
                    SSD_FSTYPE="$(ask_input "Enter filesystem type (ntfs or ext4)" "ntfs")"
                    [[ "$SSD_FSTYPE" == "ntfs" || "$SSD_FSTYPE" == "ext4" ]] && break
                fi
                ;;
            2)
                log_warn "Formatting $SSD_DEV as ext4 will PERMANENTLY ERASE ALL DATA on $SSD_DEV!"
                CONFIRM_FMT="$(ask_input "Type YES-FORMAT to confirm" "cancel")"
                if [[ "$CONFIRM_FMT" == "YES-FORMAT" ]]; then
                    SSD_FSTYPE="ext4"
                    SSD_FORMAT_TARGET="ext4"
                    break
                fi
                ;;
            3)
                log_warn "Formatting $SSD_DEV as NTFS will PERMANENTLY ERASE ALL DATA on $SSD_DEV!"
                CONFIRM_FMT="$(ask_input "Type YES-FORMAT to confirm" "cancel")"
                if [[ "$CONFIRM_FMT" == "YES-FORMAT" ]]; then
                    SSD_FSTYPE="ntfs"
                    SSD_FORMAT_TARGET="ntfs"
                    break
                fi
                ;;
            *) echo "Invalid choice." ;;
        esac
    done

    ask_yn "Install self-healing boot repair, hotplug auto-mount, and ssd-eject utility for this SSD?" "Y" && DO_SSD_SELF_HEAL=true
else
    MEDIA_DIR="$(ask_input "Local media directory path" "$TARGET_HOME/music")"
    DOWNLOADS_DIR="${TARGET_HOME}/Downloads"
fi

section "3. Docker & Homelab Applications"

DO_DOCKER=false
DO_NAVIDROME=false
DO_FILEBROWSER=false
DO_SYNCTHING=false
DO_WEBDAV=false
DO_HOMEPAGE=false
FB_PASS="changeme123"
WEBDAV_PASS=""
HOMEPAGE_TITLE="Raspberry Pi"

ask_yn "Install Docker Engine, Docker Compose, and create 'homelab' network?" "Y" && DO_DOCKER=true

if $DO_DOCKER || command -v docker >/dev/null 2>&1; then
    ask_yn "Install Navidrome (lossless music streaming server on port 4533)?" "Y" && DO_NAVIDROME=true
    if ask_yn "Install FileBrowser Quantum (web file manager on port 8080)?" "Y"; then
        DO_FILEBROWSER=true
        FB_PASS="$(ask_secret "  Set FileBrowser admin password" "changeme123")"
    fi
    ask_yn "Install Syncthing (multi-device file sync on ports 8384/22000)?" "Y" && DO_SYNCTHING=true
    if ask_yn "Install WebDAV / dufs server (port 8085 HTTP / 8086 HTTPS)?" "Y"; then
        DO_WEBDAV=true
        WEBDAV_PASS="$(ask_secret "  Set password for user '$TARGET_USER' to enable read-write uploads/edits (Enter = guest read-only)")"
    fi
    if ask_yn "Install Homepage + Glances (homelab dashboard on port 3000 & monitor on 61208)?" "Y"; then
        DO_HOMEPAGE=true
        HOMEPAGE_TITLE="$(ask_input "  Homepage dashboard title" "Raspberry Pi")"
    fi
fi

section "4. Administration & Remote Access Tools"

DO_COCKPIT=false
DO_TAILSCALE=false
DO_RPI_CONNECT=false
DO_TELEGRAM_BOT=false
TG_BOT_TOKEN=""
TG_CHAT_ID=""
TG_API_ID=""
TG_API_HASH=""

ask_yn "Install Cockpit (web Linux system console on port 9090)?" "Y" && DO_COCKPIT=true
ask_yn "Install Tailscale (mesh VPN for remote access)?" "N" && DO_TAILSCALE=true
ask_yn "Install Raspberry Pi Connect Lite (headless remote terminal)?" "N" && DO_RPI_CONNECT=true
if ask_yn "Install Telegram Control, Alert & Downloader Bot (stats, alerts, reboot, SSD link/movie downloader)?" "N"; then
    DO_TELEGRAM_BOT=true
    TG_BOT_TOKEN="$(ask_secret "  Telegram Bot Token (from @BotFather, or Enter to configure later)")"
    TG_CHAT_ID="$(ask_input "  Your numeric Telegram User ID (from @userinfobot, or Enter for later)" "")"
    TG_API_ID="$(ask_input "  Optional Telegram API ID (my.telegram.org for >20MB/2GB movie downloads, or Enter to skip)" "")"
    if [[ -n "$TG_API_ID" ]]; then
        TG_API_HASH="$(ask_secret "  Telegram API Hash (from my.telegram.org)")"
    fi
fi

# ------------------------------------------------------------------------------
# 2. Summary Confirmation
# ------------------------------------------------------------------------------
section "Configuration Summary"
echo "  Passwordless sudo     : $DO_NOPASSWD"
echo "  User lingering        : $DO_LINGER"
echo "  Wi-Fi powersave off   : $DO_WIFI_POWERSAVE"
echo "  Wi-Fi hotspot fallback: $DO_HOTSPOT_FALLBACK"
echo "  External SSD          : $HAS_SSD (${SSD_DEV:-none} -> ${SSD_MOUNT:-n/a}, fs=${SSD_FSTYPE:-n/a}, format=${SSD_FORMAT_TARGET:-no})"
echo "  SSD self-healing      : $DO_SSD_SELF_HEAL"
echo "  Media folder          : $MEDIA_DIR"
echo "  Docker + 'homelab'    : $DO_DOCKER"
echo "  Navidrome             : $DO_NAVIDROME"
echo "  FileBrowser           : $DO_FILEBROWSER"
echo "  Syncthing             : $DO_SYNCTHING"
echo "  WebDAV                : $DO_WEBDAV"
echo "  Homepage + Glances    : $DO_HOMEPAGE"
echo "  Cockpit               : $DO_COCKPIT"
echo "  Tailscale             : $DO_TAILSCALE"
echo "  Pi Connect Lite       : $DO_RPI_CONNECT"
echo "  Telegram Control Bot  : $DO_TELEGRAM_BOT"
echo ""

if ! ask_yn "Proceed with installation?" "Y"; then
    log_warn "Aborted by user."
    exit 0
fi

# ------------------------------------------------------------------------------
# 3. Base Packages & System Configuration
# ------------------------------------------------------------------------------
section "Installing Base Dependencies"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y curl wget git ca-certificates gnupg psmisc iw avahi-daemon util-linux parted openssl

if $DO_NOPASSWD; then
    echo "${TARGET_USER} ALL=(ALL) NOPASSWD: ALL" > "/etc/sudoers.d/010_${TARGET_USER}-nopasswd"
    chmod 0440 "/etc/sudoers.d/010_${TARGET_USER}-nopasswd"
    visudo -c >/dev/null
    log_ok "Passwordless sudo enabled for $TARGET_USER."
fi

if $DO_LINGER; then
    loginctl enable-linger "$TARGET_USER"
    log_ok "User lingering enabled for $TARGET_USER."
fi

if $DO_WIFI_POWERSAVE; then
    cat > /etc/systemd/system/disable-wifi-powersave.service << 'EOF'
[Unit]
Description=Disable Wi-Fi Power Management
After=network.target

[Service]
Type=oneshot
ExecStart=/usr/sbin/iw wlan0 set power_save off
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable --now disable-wifi-powersave.service || true
    log_ok "Wi-Fi power save disabled."
fi

if $DO_HOTSPOT_FALLBACK; then
    section "Configuring Wi-Fi Hotspot Fallback"
    if ! nmcli -t -f NAME connection show | grep -Fxq "$HOTSPOT_SSID"; then
        nmcli connection add type wifi ifname wlan0 con-name "$HOTSPOT_SSID" autoconnect no ssid "$HOTSPOT_SSID" \
            wifi.mode ap wifi.band bg wifi.channel 6 wifi.powersave 2 \
            wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$HOTSPOT_PASS" \
            ipv4.method shared ipv4.addresses 10.42.0.1/24 ipv6.method disabled
        nmcli connection modify "$HOTSPOT_SSID" connection.autoconnect-priority -10
    fi

    cat > /usr/local/sbin/wifi-hotspot-fallback.sh << EOF
#!/usr/bin/env bash
set -u

IFACE="wlan0"
HOTSPOT_CON="${HOTSPOT_SSID}"
HOME_CON="${HOME_WIFI_CON}"
HOME_SSID="${HOME_WIFI_SSID}"
PHONE_SSID="${PHONE_WIFI_SSID}"

CHECK_INTERVAL=15
DISCONNECT_GRACE=45
AP_RESCAN_INTERVAL=90

not_connected_secs=0
ap_idle_secs=0

log() { echo "[\$(date '+%Y-%m-%d %H:%M:%S')] \$*"; }
get_wlan_state() { nmcli -t -f DEVICE,STATE device status 2>/dev/null | awk -F: -v dev="\$IFACE" '\$1==dev {print \$2; exit}'; }
get_active_con() { nmcli -t -f DEVICE,CONNECTION device status 2>/dev/null | awk -F: -v dev="\$IFACE" '\$1==dev {print \$2; exit}'; }
get_ap_clients() { iw dev "\$IFACE" station dump 2>/dev/null | grep -c "^Station " || true; }

connect_known_wifi() {
    nmcli device wifi rescan ifname "\$IFACE" 2>/dev/null || true
    sleep 4
    local state active_con ssids
    state="\$(get_wlan_state)"
    active_con="\$(get_active_con)"
    if [[ "\$state" == "connected" && -n "\$active_con" && "\$active_con" != "\$HOTSPOT_CON" ]]; then
        return 0
    fi
    ssids="\$(nmcli -t -f SSID device wifi list ifname "\$IFACE" 2>/dev/null || true)"
    if [[ -n "\$PHONE_SSID" ]] && grep -Fxq "\$PHONE_SSID" <<< "\$ssids"; then
        if nmcli --wait 20 connection up "\$PHONE_SSID" 2>/dev/null; then
            log "Connected to '\$PHONE_SSID'"
            return 0
        fi
    fi
    if [[ -n "\$HOME_SSID" ]] && grep -Fxq "\$HOME_SSID" <<< "\$ssids"; then
        if nmcli --wait 20 connection up "\$HOME_CON" 2>/dev/null; then
            log "Connected to '\$HOME_CON'"
            return 0
        fi
    fi
    return 1
}

start_hotspot() {
    log "No known Wi-Fi found; starting fallback hotspot '\$HOTSPOT_CON'..."
    if nmcli connection up "\$HOTSPOT_CON" 2>/dev/null; then
        log "Fallback hotspot '\$HOTSPOT_CON' active (10.42.0.1)"
        ap_idle_secs=0
        not_connected_secs=0
    fi
}

log "Started Wi-Fi hotspot fallback monitor on \$IFACE"
while true; do
    state="\$(get_wlan_state)"
    active_con="\$(get_active_con)"
    if [[ "\$active_con" == "\$HOTSPOT_CON" && "\$state" == "connected" ]]; then
        not_connected_secs=0
        clients="\$(get_ap_clients)"
        if [[ "\$clients" -gt 0 ]]; then
            ap_idle_secs=0
        else
            ap_idle_secs=\$((ap_idle_secs + CHECK_INTERVAL))
            if [[ "\$ap_idle_secs" -ge "\$AP_RESCAN_INTERVAL" ]]; then
                ap_idle_secs=0
                nmcli connection down "\$HOTSPOT_CON" 2>/dev/null || true
                sleep 2
                connect_known_wifi || start_hotspot
            fi
        fi
    elif [[ "\$state" == "connected" && -n "\$active_con" ]]; then
        not_connected_secs=0
        ap_idle_secs=0
    else
        ap_idle_secs=0
        not_connected_secs=\$((not_connected_secs + CHECK_INTERVAL))
        if [[ "\$not_connected_secs" -ge "\$DISCONNECT_GRACE" ]]; then
            connect_known_wifi || start_hotspot
        fi
    fi
    sleep "\$CHECK_INTERVAL"
done
EOF
    chmod +x /usr/local/sbin/wifi-hotspot-fallback.sh

    cat > /etc/systemd/system/wifi-hotspot-fallback.service << 'EOF'
[Unit]
Description=Automatic Wi-Fi Fallback Hotspot Monitor
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
Type=simple
ExecStart=/usr/local/sbin/wifi-hotspot-fallback.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable --now wifi-hotspot-fallback.service
    log_ok "Wi-Fi hotspot fallback enabled."
fi

# ------------------------------------------------------------------------------
# 4. External SSD Setup (NTFS or ext4) & Self-Healing Stack
# ------------------------------------------------------------------------------
SSD_MOUNT_UNIT=""
if $HAS_SSD; then
    section "Configuring External SSD ($SSD_DEV as $SSD_FSTYPE)"

    if [[ "$SSD_FSTYPE" == "ntfs" ]]; then
        apt-get install -y ntfs-3g
        modprobe ntfs3 2>/dev/null || true
    else
        apt-get install -y e2fsprogs
    fi

    # Unmount cleanly if currently mounted
    if findmnt -n "$SSD_DEV" >/dev/null 2>&1; then
        umount -l "$SSD_DEV" || true
        sleep 1
    fi

    # Create GPT partition if requested
    if $SSD_CREATE_GPT; then
        log_info "Creating GPT partition on $SSD_DEV..."
        parted -s "$SSD_DEV" mklabel gpt mkpart primary 0% 100%
        udevadm settle
        if [[ "$SSD_DEV" =~ [0-9]$ ]]; then
            SSD_DEV="${SSD_DEV}p1"
        else
            SSD_DEV="${SSD_DEV}1"
        fi
        log_ok "Created partition $SSD_DEV."
    fi

    # Format if explicitly requested
    if [[ "$SSD_FORMAT_TARGET" == "ext4" ]]; then
        log_info "Formatting $SSD_DEV as ext4..."
        mkfs.ext4 -F -L "PiStorage" "$SSD_DEV"
        udevadm settle
    elif [[ "$SSD_FORMAT_TARGET" == "ntfs" ]]; then
        log_info "Formatting $SSD_DEV as NTFS..."
        mkfs.ntfs -F -f -L "PiStorage" "$SSD_DEV"
        udevadm settle
    fi

    SSD_UUID="$(blkid -s UUID -o value "$SSD_DEV")"
    if [[ -z "$SSD_UUID" ]]; then
        log_err "Failed to read UUID from $SSD_DEV!"
        exit 1
    fi
    log_info "SSD UUID: $SSD_UUID"

    mkdir -p "$SSD_MOUNT"
    cp /etc/fstab "/etc/fstab.bak.$(date +%Y%m%d%H%M%S)"

    # Remove old entries for same UUID or mountpoint
    FSTAB_TMP="$(mktemp)"
    grep -vE "UUID=${SSD_UUID}[[:space:]]|[[:space:]]${SSD_MOUNT}[[:space:]]" /etc/fstab > "$FSTAB_TMP" || true
    mv "$FSTAB_TMP" /etc/fstab

    if [[ "$SSD_FSTYPE" == "ntfs" ]]; then
        ntfsfix -d "$SSD_DEV" || true
        echo "UUID=${SSD_UUID} ${SSD_MOUNT} ntfs3 defaults,nofail,force,uid=${TARGET_UID},gid=${TARGET_GID},umask=022 0 0" >> /etc/fstab
    else
        /usr/sbin/fsck.ext4 -p "$SSD_DEV" || [[ $? -le 1 ]]
        echo "UUID=${SSD_UUID} ${SSD_MOUNT} ext4 defaults,nofail,noatime 0 2" >> /etc/fstab
    fi

    systemctl daemon-reload
    mount "$SSD_MOUNT"
    if [[ "$SSD_FSTYPE" == "ext4" ]]; then
        chown -R "${TARGET_USER}:${TARGET_GROUP}" "$SSD_MOUNT"
    fi
    log_ok "SSD mounted at $SSD_MOUNT."

    SSD_MOUNT_UNIT="$(systemd-escape -p --suffix=mount "$SSD_MOUNT")"

    if $DO_SSD_SELF_HEAL; then
        section "Installing SSD Self-Healing & Hotplug Stack"

        if [[ "$SSD_FSTYPE" == "ntfs" ]]; then
            BOOT_REPAIR_CMD="/usr/bin/ntfsfix -d /dev/disk/by-uuid/${SSD_UUID}"
        else
            BOOT_REPAIR_CMD="/usr/sbin/fsck.ext4 -p /dev/disk/by-uuid/${SSD_UUID} || [ \$? -le 1 ]"
        fi

        cat > /usr/local/bin/ssd-hotplug-recover.sh << EOF
#!/bin/bash
set -euo pipefail

LOG_TAG="ssd-hotplug"
UUID="${SSD_UUID}"
FS_TYPE="${SSD_FSTYPE}"
MOUNT_POINT="${SSD_MOUNT}"
TARGET_USER="${TARGET_USER}"
TARGET_UID="${TARGET_UID}"
TARGET_GID="${TARGET_GID}"
CONTAINERS="navidrome filebrowser syncthing glances homepage webdav webdav-https"
LOG_FILE="/var/log/ssd-self-healing.log"
EJECT_FLAG="/tmp/pi-bot-ssd-eject.flag"

log() {
    local msg="[\$(date '+%Y-%m-%d %H:%M:%S')] \$*"
    echo "\$msg" >> "\$LOG_FILE" 2>/dev/null || true
    echo "\$msg"
    logger -t "\$LOG_TAG" "\$*" 2>/dev/null || true
}

notify_bot() {
    if [ -x /usr/local/bin/pi-bot-alert ]; then
        /usr/local/bin/pi-bot-alert "\$*" 2>/dev/null || true
    fi
}

log "=== SSD Event Triggered ==="

FORCE_RECOVER=false
if [ "\${1:-}" = "--force" ]; then
    FORCE_RECOVER=true
    log "Force recover mode activated."
fi

DEV_LINK="/dev/disk/by-uuid/\$UUID"
WAIT_COUNT=0
while [ ! -b "\$DEV_LINK" ] && [ \$WAIT_COUNT -lt 10 ]; do
    sleep 1
    WAIT_COUNT=\$((WAIT_COUNT + 1))
done

if [ ! -b "\$DEV_LINK" ]; then
    log "ERROR: Device with UUID \$UUID not found after 10s. Aborting."
    notify_bot "🚨 <b>SSD Hotplug Error</b>: Device UUID <code>\$UUID</code> did not settle after 10s."
    exit 1
fi

REAL_DEV=\$(readlink -f "\$DEV_LINK")
log "Found target device: \$DEV_LINK -> \$REAL_DEV"

CURRENT_MNT_DEV=\$(findmnt -n -o SOURCE "\$MOUNT_POINT" 2>/dev/null || true)

if [ "\$FORCE_RECOVER" = false ] && [ -n "\$CURRENT_MNT_DEV" ]; then
    if [ "\$CURRENT_MNT_DEV" = "\$REAL_DEV" ] && ls "\$MOUNT_POINT" >/dev/null 2>&1; then
        rm -f "\$EJECT_FLAG" 2>/dev/null || true
        log "SSD is already cleanly mounted at \$MOUNT_POINT. Ensuring containers are running."
        if command -v docker >/dev/null 2>&1; then
            for c in \$CONTAINERS; do
                if docker inspect "\$c" >/dev/null 2>&1 && [ "\$(docker inspect -f '{{.State.Running}}' "\$c" 2>/dev/null)" != "true" ]; then
                    log "Starting container \$c..."
                    docker start "\$c" || true
                fi
            done
        fi
        log "=== SSD Already Healthy ==="
        exit 0
    else
        log "Mount mismatch or stale mount detected (\$CURRENT_MNT_DEV vs \$REAL_DEV). Cleaning up..."
        umount -l "\$MOUNT_POINT" 2>/dev/null || true
        sleep 1
    fi
fi

if [ "\$FORCE_RECOVER" = true ] && [ -n "\$CURRENT_MNT_DEV" ]; then
    log "Unmounting \$MOUNT_POINT for forced check..."
    umount -l "\$MOUNT_POINT" 2>/dev/null || true
    sleep 1
fi

log "Running filesystem check/repair on \$REAL_DEV (\$FS_TYPE)..."
if [ "\$FS_TYPE" = "ntfs" ]; then
    if /usr/bin/ntfsfix -d "\$REAL_DEV"; then
        log "ntfsfix completed successfully."
    else
        log "WARNING: ntfsfix reported non-zero status. Proceeding with forced mount."
    fi
else
    rc=0
    /usr/sbin/fsck.ext4 -p "\$REAL_DEV" || rc=\$?
    if [ "\$rc" -le 1 ]; then
        log "fsck.ext4 completed cleanly (code=\$rc)."
    else
        log "WARNING: fsck.ext4 returned status \$rc. Attempting mount."
    fi
fi

log "Mounting \$MOUNT_POINT..."
mkdir -p "\$MOUNT_POINT"
if mount "\$MOUNT_POINT" 2>/dev/null; then
    log "Successfully mounted \$MOUNT_POINT via /etc/fstab."
else
    log "Standard mount returned error, attempting explicit mount..."
    if [ "\$FS_TYPE" = "ntfs" ]; then
        mount -t ntfs3 -o "defaults,force,uid=\${TARGET_UID},gid=\${TARGET_GID},umask=022" "\$REAL_DEV" "\$MOUNT_POINT"
    else
        mount -t ext4 -o "defaults,noatime" "\$REAL_DEV" "\$MOUNT_POINT"
    fi
    log "Explicit mount completed."
fi

if ! mountpoint -q "\$MOUNT_POINT"; then
    log "CRITICAL: \$MOUNT_POINT failed to mount! Aborting container restart."
    notify_bot "🚨 <b>CRITICAL: SSD Mount Failed!</b> <code>\$MOUNT_POINT</code> could not mount (\$REAL_DEV)."
    exit 1
fi

rm -f "\$EJECT_FLAG" 2>/dev/null || true

if command -v docker >/dev/null 2>&1; then
    log "Restarting Docker containers..."
    for c in \$CONTAINERS; do
        if docker inspect "\$c" >/dev/null 2>&1; then
            log "Restarting \$c..."
            docker restart "\$c" >/dev/null 2>&1 || docker start "\$c" >/dev/null 2>&1 || true
        fi
    done
fi

log "=== SSD Hotplug Recovery Completed Successfully ==="
notify_bot "✅ <b>SSD Self-Heal & Mount Complete</b>\n<code>\$REAL_DEV</code> mounted at <code>\$MOUNT_POINT</code> and services restarted."
exit 0
EOF
        chmod +x /usr/local/bin/ssd-hotplug-recover.sh

        cat > /usr/local/bin/ssd-eject << EOF
#!/bin/bash
set -euo pipefail

MOUNT_POINT="${SSD_MOUNT}"
CONTAINERS="navidrome filebrowser syncthing glances homepage webdav webdav-https"
EJECT_FLAG="/tmp/pi-bot-ssd-eject.flag"

touch "\$EJECT_FLAG" 2>/dev/null || true
echo "Preparing SSD at \$MOUNT_POINT for safe removal..."

if command -v docker >/dev/null 2>&1; then
    echo "Stopping dependent Docker containers..."
    for c in \$CONTAINERS; do
        if docker inspect "\$c" >/dev/null 2>&1 && [ "\$(docker inspect -f '{{.State.Running}}' "\$c" 2>/dev/null)" = "true" ]; then
            echo "  Stopping \$c..."
            docker stop "\$c" >/dev/null 2>&1 || true
        fi
    done
fi

echo "Flushing write buffers to SSD (sync)..."
sync

if mountpoint -q "\$MOUNT_POINT"; then
    echo "Unmounting \$MOUNT_POINT..."
    if ! umount "\$MOUNT_POINT" 2>/dev/null; then
        echo "Standard unmount busy; performing lazy unmount..."
        umount -l "\$MOUNT_POINT"
    fi
fi

sync
if [ -x /usr/local/bin/pi-bot-alert ]; then
    /usr/local/bin/pi-bot-alert "⏏️ <b>SSD Safely Ejected</b>\n<code>\$MOUNT_POINT</code> is unmounted and safe to unplug." 2>/dev/null || true
fi
echo ""
echo "[OK] SSD safely unmounted! You can now unplug the drive."
EOF
        chmod +x /usr/local/bin/ssd-eject

        cat > /etc/systemd/system/ssd-hotplug.service << 'EOF'
[Unit]
Description=SSD Hotplug Auto-Heal, Mount and Container Reconnect
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ssd-hotplug-recover.sh
TimeoutStartSec=60

[Install]
WantedBy=multi-user.target
EOF

        cat > /etc/systemd/system/ssd-boot-heal.service << EOF
[Unit]
Description=SSD Auto-Heal before Mount (${SSD_FSTYPE})
DefaultDependencies=no
After=systemd-udev-settle.service local-fs-pre.target
Before=${SSD_MOUNT_UNIT} local-fs.target
ConditionPathExists=/dev/disk/by-uuid/${SSD_UUID}

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'if [ -b /dev/disk/by-uuid/${SSD_UUID} ]; then ${BOOT_REPAIR_CMD}; fi'

[Install]
WantedBy=local-fs.target
EOF

        cat > /etc/udev/rules.d/99-external-ssd.rules << EOF
# Auto-heal and mount SSD when plugged in
ACTION=="add", SUBSYSTEM=="block", ENV{ID_FS_UUID}=="${SSD_UUID}", TAG+="systemd", ENV{SYSTEMD_WANTS}+="ssd-hotplug.service"

# Lazy-clean mountpoint when SSD is removed
ACTION=="remove", SUBSYSTEM=="block", ENV{ID_FS_UUID}=="${SSD_UUID}", RUN+="/usr/bin/umount -l ${SSD_MOUNT}"
EOF

        systemctl daemon-reload
        systemctl enable ssd-boot-heal.service ssd-hotplug.service
        udevadm control --reload-rules
        log_ok "Self-healing SSD services and udev rules installed."
    fi
fi

# Ensure media and downloads directories exist
mkdir -p "$MEDIA_DIR" "$DOWNLOADS_DIR"
if [[ "${SSD_FSTYPE:-ext4}" != "ntfs" ]]; then
    chown -R "${TARGET_USER}:${TARGET_GROUP}" "$MEDIA_DIR" "$DOWNLOADS_DIR"
fi

# ------------------------------------------------------------------------------
# 5. Docker Engine & Homelab Network
# ------------------------------------------------------------------------------
if $DO_DOCKER; then
    section "Installing Docker & Docker Compose"
    if ! command -v docker >/dev/null 2>&1; then
        curl -fsSL https://get.docker.com | sh
    fi
    usermod -aG docker "$TARGET_USER"
    systemctl enable --now docker
    log_ok "Docker Engine ready."
fi

if command -v docker >/dev/null 2>&1; then
    if [[ -n "$SSD_MOUNT_UNIT" ]]; then
        mkdir -p /etc/systemd/system/docker.service.d
        cat > /etc/systemd/system/docker.service.d/mount-dependency.conf << EOF
[Unit]
After=${SSD_MOUNT_UNIT}
EOF
        systemctl daemon-reload
        log_ok "Docker configured to wait for ${SSD_MOUNT_UNIT} on boot."
    fi

    if ! docker network inspect homelab >/dev/null 2>&1; then
        docker network create homelab
    fi
    log_ok "Docker 'homelab' network ready."
fi

HOMELAB_GW="$(docker network inspect homelab --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}' 2>/dev/null || echo "172.18.0.1")"
LAN_IP="$(hostname -I | awk '{print $1}' || true)"

# ------------------------------------------------------------------------------
# 6. Docker Applications
# ------------------------------------------------------------------------------
if $DO_NAVIDROME; then
    section "Deploying Navidrome"
    mkdir -p "${TARGET_HOME}/navidrome" /opt/navidrome/data
    chown -R "${TARGET_USER}:${TARGET_GROUP}" "${TARGET_HOME}/navidrome" /opt/navidrome

    cat > "${TARGET_HOME}/navidrome/compose.yaml" << EOF
services:
  navidrome:
    image: deluan/navidrome:latest
    container_name: navidrome
    user: "${TARGET_UID}:${TARGET_GID}"
    ports:
      - "4533:4533"
    restart: unless-stopped
    environment:
      ND_LOGLEVEL: info
      ND_MUSICFOLDER: /music
      ND_DATAFOLDER: /data
      ND_SCAN_SCHEDULE: "@every 1h"
      ND_BACKUP_SCHEDULE: "@every 24h"
      ND_BACKUP_COUNT: 5
      ND_BACKUP_PATH: /data/backups
      ND_IMAGECACHESIZE: 250MB
      ND_TRANSCODINGCACHESIZE: 500MB
      ND_AUTOATTACHIMAGEFILEPATTERNS: "cover.*,folder.*,front.*,artwork.*"
    volumes:
      - /opt/navidrome/data:/data
      - ${MEDIA_DIR}:/music:ro
    networks:
      - homelab

networks:
  homelab:
    external: true
EOF
    chown "${TARGET_USER}:${TARGET_GROUP}" "${TARGET_HOME}/navidrome/compose.yaml"
    (cd "${TARGET_HOME}/navidrome" && docker compose up -d)
    log_ok "Navidrome deployed on port 4533."
fi

if $DO_FILEBROWSER; then
    section "Deploying FileBrowser Quantum"
    mkdir -p "${TARGET_HOME}/filebrowser-quantum/data"
    cat > "${TARGET_HOME}/filebrowser-quantum/data/config.yaml" << 'EOF'
server:
  cacheDir: /home/filebrowser/data/tmp
  sources:
    - path: /music
      config:
        defaultEnabled: true
    - path: /downloads
      config:
        defaultEnabled: true
EOF
    cat > "${TARGET_HOME}/filebrowser-quantum/compose.yml" << EOF
services:
  filebrowser:
    image: gtstef/filebrowser:latest
    container_name: filebrowser
    environment:
      FILEBROWSER_ADMIN_PASSWORD: "${FB_PASS}"
    volumes:
      - ${MEDIA_DIR}:/music
      - ${DOWNLOADS_DIR}:/downloads
      - ./data:/home/filebrowser/data
    tmpfs:
      - /home/filebrowser/data/tmp:size=256M,uid=${TARGET_UID},gid=${TARGET_GID},mode=1777
    ports:
      - "8080:80"
    restart: unless-stopped
    networks:
      - homelab

networks:
  homelab:
    external: true
EOF
    chown -R "${TARGET_USER}:${TARGET_GROUP}" "${TARGET_HOME}/filebrowser-quantum"
    (cd "${TARGET_HOME}/filebrowser-quantum" && docker compose up -d)
    log_ok "FileBrowser deployed on port 8080."
fi

if $DO_SYNCTHING; then
    section "Deploying Syncthing"
    mkdir -p "${TARGET_HOME}/syncthing/data"
    cat > "${TARGET_HOME}/syncthing/compose.yaml" << EOF
services:
  syncthing:
    image: syncthing/syncthing:latest
    container_name: syncthing
    hostname: ${PI_HOSTNAME}-syncthing
    environment:
      - PUID=${TARGET_UID}
      - PGID=${TARGET_GID}
    volumes:
      - ./data:/var/syncthing
      - ${MEDIA_DIR}:/music
      - ${MEDIA_DIR}:${MEDIA_DIR}
    network_mode: host
    restart: unless-stopped
EOF
    chown -R "${TARGET_USER}:${TARGET_GROUP}" "${TARGET_HOME}/syncthing"
    (cd "${TARGET_HOME}/syncthing" && docker compose up -d)
    log_ok "Syncthing deployed on port 8384 (sync port 22000)."
fi

# ------------------------------------------------------------------------------
# 7. Administration & Remote Access Tools
# ------------------------------------------------------------------------------
if $DO_COCKPIT; then
    section "Installing Cockpit"
    apt-get install -y cockpit
    systemctl enable --now cockpit.socket
    log_ok "Cockpit enabled on port 9090."
fi

if $DO_TAILSCALE; then
    section "Installing Tailscale"
    if ! command -v tailscale >/dev/null 2>&1; then
        curl -fsSL https://tailscale.com/install.sh | sh
    fi
    systemctl enable --now tailscaled
    if ask_yn "Authenticate Tailscale now ('tailscale up')?" "Y"; then
        tailscale up || true
    fi
    log_ok "Tailscale installed."
fi

if $DO_RPI_CONNECT; then
    section "Installing Raspberry Pi Connect Lite"
    apt-get install -y rpi-connect-lite || apt-get install -y rpi-connect || true
    su - "$TARGET_USER" -c "XDG_RUNTIME_DIR=/run/user/${TARGET_UID} rpi-connect on" >/dev/null 2>&1 || true
    log_ok "Raspberry Pi Connect installed (run 'rpi-connect signin' as $TARGET_USER to link account)."
fi

if $DO_TELEGRAM_BOT; then
    section "Installing Telegram Control, Alert & Downloader Bot"
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq aria2 yt-dlp python3-telethon >/dev/null || log_warn "Optional downloader packages (aria2/yt-dlp/python3-telethon) failed to install cleanly."
    BOT_DIR="${TARGET_HOME}/pi-telegram-bot"
    mkdir -p "$BOT_DIR"
    for bf in bot.py telethon_dl.py; do
        if [[ -f "${SCRIPT_DIR}/assets/telegram-bot/${bf}" ]]; then
            cp "${SCRIPT_DIR}/assets/telegram-bot/${bf}" "${BOT_DIR}/${bf}"
            chmod +x "${BOT_DIR}/${bf}"
        else
            log_warn "Missing ${SCRIPT_DIR}/assets/telegram-bot/${bf}; copy ${bf} manually."
        fi
    done

    TG_DL_DIR="${DOWNLOADS_DIR}"
    mkdir -p "$TG_DL_DIR" 2>/dev/null || true
    chown "${TARGET_USER}:${TARGET_GROUP}" "$TG_DL_DIR" 2>/dev/null || true

    cat > "${BOT_DIR}/.env" << EOF
BOT_TOKEN=${TG_BOT_TOKEN}
ALLOWED_CHAT_ID=${TG_CHAT_ID}
SSD_MOUNT=${SSD_MOUNT}
DOWNLOAD_DIR=${TG_DL_DIR}
TG_API_ID=${TG_API_ID}
TG_API_HASH=${TG_API_HASH}
TEMP_ALERT_C=78
DISK_ALERT_PCT=90
EOF
    chmod 600 "${BOT_DIR}/.env"
    chown -R "${TARGET_USER}:${TARGET_GROUP}" "$BOT_DIR"

    cat > /usr/local/bin/pi-bot-alert << EOF
#!/usr/bin/env python3
import json, os, sys, urllib.request
ENV_PATH = "${BOT_DIR}/.env"
if not os.path.exists(ENV_PATH) or len(sys.argv) < 2:
    sys.exit(0)
cfg = {}
with open(ENV_PATH, "r", encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
token, chat_id = cfg.get("BOT_TOKEN", ""), cfg.get("ALLOWED_CHAT_ID", "")
if not token or not chat_id:
    sys.exit(0)
req = urllib.request.Request(
    f"https://api.telegram.org/bot{token}/sendMessage",
    data=json.dumps({"chat_id": chat_id, "text": " ".join(sys.argv[1:]), "parse_mode": "HTML"}).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)
try:
    urllib.request.urlopen(req, timeout=8)
except Exception:
    pass
EOF
    chmod +x /usr/local/bin/pi-bot-alert

    cat > /etc/systemd/system/pi-telegram-bot.service << EOF
[Unit]
Description=Raspberry Pi Homelab Telegram Bot
After=network-online.target docker.service
Wants=network-online.target
ConditionFileNotEmpty=${BOT_DIR}/.env

[Service]
Type=simple
User=${TARGET_USER}
Group=${TARGET_GROUP}
WorkingDirectory=${BOT_DIR}
EnvironmentFile=${BOT_DIR}/.env
ExecStart=/usr/bin/python3 ${BOT_DIR}/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

    cat > /etc/sudoers.d/020_pi-telegram-bot << EOF
${TARGET_USER} ALL=(ALL) NOPASSWD: /sbin/reboot, /sbin/poweroff, /usr/local/bin/ssd-eject, /usr/local/bin/ssd-hotplug-recover.sh
EOF
    chmod 0440 /etc/sudoers.d/020_pi-telegram-bot
    visudo -c >/dev/null
    systemctl daemon-reload
    systemctl enable pi-telegram-bot.service
    if [[ -n "$TG_BOT_TOKEN" && -n "$TG_CHAT_ID" ]]; then
        systemctl start pi-telegram-bot.service
        log_ok "Telegram Control Bot installed and running."
    else
        log_warn "Telegram bot installed; fill ${BOT_DIR}/.env and run 'sudo systemctl start pi-telegram-bot'."
    fi
fi

TS_IP="$(tailscale ip -4 2>/dev/null || true)"
TS_FQDN="$(tailscale status --json 2>/dev/null | python3 -c "import sys, json; print(json.load(sys.stdin).get('Self',{}).get('DNSName','').rstrip('.'))" 2>/dev/null || true)"

if $DO_WEBDAV; then
    section "Deploying WebDAV Server (HTTP :8085 & HTTPS :8086)"
    WD_DIR="${TARGET_HOME}/webdav"
    mkdir -p "${WD_DIR}/certs"

    openssl genrsa -out "${WD_DIR}/certs/ca.key" 2048 2>/dev/null
    openssl req -x509 -new -nodes -key "${WD_DIR}/certs/ca.key" -sha256 -days 3650 \
        -subj "/CN=${PI_HOSTNAME} Local Root CA" -out "${WD_DIR}/certs/ca.crt"

    {
        echo "authorityKeyIdentifier=keyid,issuer"
        echo "basicConstraints=CA:FALSE"
        echo "keyUsage = digitalSignature, nonRepudiation, keyEncipherment, dataEncipherment"
        echo "extendedKeyUsage = serverAuth"
        echo "subjectAltName = @alt_names"
        echo ""
        echo "[alt_names]"
        echo "DNS.1 = ${PI_HOSTNAME}.local"
        echo "DNS.2 = ${PI_HOSTNAME}"
        echo "DNS.3 = localhost"
        [[ -n "$TS_FQDN" ]] && echo "DNS.4 = ${TS_FQDN}"
        echo "IP.1 = 127.0.0.1"
        [[ -n "$LAN_IP" ]] && echo "IP.2 = ${LAN_IP}"
        [[ -n "$TS_IP" ]] && echo "IP.3 = ${TS_IP}"
    } > "${WD_DIR}/certs/san.ext"

    openssl genrsa -out "${WD_DIR}/certs/webdav.key" 2048 2>/dev/null
    openssl req -new -key "${WD_DIR}/certs/webdav.key" -subj "/CN=${PI_HOSTNAME}.local" -out "${WD_DIR}/certs/webdav.csr"
    openssl x509 -req -in "${WD_DIR}/certs/webdav.csr" -CA "${WD_DIR}/certs/ca.crt" -CAkey "${WD_DIR}/certs/ca.key" \
        -CAcreateserial -out "${WD_DIR}/certs/webdav.crt" -days 3650 -sha256 -extfile "${WD_DIR}/certs/san.ext"
    rm -f "${WD_DIR}/certs/webdav.csr" "${WD_DIR}/certs/san.ext" "${WD_DIR}/certs/ca.srl"
    chmod 644 "${WD_DIR}/certs/ca.crt" "${WD_DIR}/certs/webdav.crt"
    chmod 600 "${WD_DIR}/certs/ca.key" "${WD_DIR}/certs/webdav.key"

    WEBDAV_RW_FLAGS=""
    WEBDAV_AUTH_YAML=""
    WEBDAV_VOL_MODE=":ro"
    if [[ -n "$WEBDAV_PASS" ]]; then
        WEBDAV_VOL_MODE=""
        WEBDAV_RW_FLAGS="      - --allow-upload
      - --allow-delete"
        WEBDAV_AUTH_YAML="      - --auth
      - \"${TARGET_USER}:${WEBDAV_PASS}@/:rw\"
      - --auth
      - \"@/\""
    fi

    WEBDAV_ASSETS_FLAG=""
    WEBDAV_ASSETS_VOL=""
    if [[ -d "${SCRIPT_DIR}/assets/dufs" ]]; then
        mkdir -p "${WD_DIR}/assets"
        cp -r "${SCRIPT_DIR}/assets/dufs/"* "${WD_DIR}/assets/"
        WEBDAV_ASSETS_FLAG="      - --assets
      - /assets"
        WEBDAV_ASSETS_VOL="      - ./assets:/assets:ro"
    fi

    cat > "${WD_DIR}/compose.yaml" << EOF
services:
  webdav:
    image: sigoden/dufs:latest
    container_name: webdav
    user: "${TARGET_UID}:${TARGET_GID}"
    ports:
      - "8085:5000"
    command:
      - /srv
      - --port
      - "5000"
${WEBDAV_RW_FLAGS}
      - --allow-search
      - --allow-archive
      - --hidden
      - ".stfolder,.stversions,.Trash-1000,.thumbnails,.tmp_*,*.part,*.aria2"
${WEBDAV_ASSETS_FLAG}
${WEBDAV_AUTH_YAML}
    volumes:
      - ${MEDIA_DIR}:/srv/Music${WEBDAV_VOL_MODE}
      - ${DOWNLOADS_DIR}:/srv/Downloads${WEBDAV_VOL_MODE}
${WEBDAV_ASSETS_VOL}
    restart: unless-stopped
    networks:
      - homelab

  webdav-https:
    image: sigoden/dufs:latest
    container_name: webdav-https
    user: "${TARGET_UID}:${TARGET_GID}"
    ports:
      - "8086:5000"
    command:
      - /srv
      - --port
      - "5000"
${WEBDAV_RW_FLAGS}
      - --allow-search
      - --allow-archive
      - --hidden
      - ".stfolder,.stversions,.Trash-1000,.thumbnails,.tmp_*,*.part,*.aria2"
      - --tls-cert
      - /certs/webdav.crt
      - --tls-key
      - /certs/webdav.key
${WEBDAV_ASSETS_FLAG}
${WEBDAV_AUTH_YAML}
    volumes:
      - ${MEDIA_DIR}:/srv/Music${WEBDAV_VOL_MODE}
      - ${DOWNLOADS_DIR}:/srv/Downloads${WEBDAV_VOL_MODE}
${WEBDAV_ASSETS_VOL}
      - ./certs/webdav.crt:/certs/webdav.crt:ro
      - ./certs/webdav.key:/certs/webdav.key:ro
    restart: unless-stopped
    networks:
      - homelab

networks:
  homelab:
    external: true
EOF
    chown -R "${TARGET_USER}:${TARGET_GROUP}" "${WD_DIR}"
    (cd "${WD_DIR}" && docker compose up -d)
    log_ok "WebDAV deployed on HTTP :8085 and HTTPS :8086."
fi

# ------------------------------------------------------------------------------
# 8. Homepage Dashboard & Glances
# ------------------------------------------------------------------------------
if $DO_HOMEPAGE; then
    section "Deploying Homepage Dashboard + Glances"
    HP_DIR="${TARGET_HOME}/homepage"
    mkdir -p "${HP_DIR}/config" "${HP_DIR}/images"

    if [[ -f "${SCRIPT_DIR}/assets/sunset-lookout.jpg" ]]; then
        cp "${SCRIPT_DIR}/assets/sunset-lookout.jpg" "${HP_DIR}/images/sunset-lookout.jpg"
        BG_YAML="background:
  image: /images/sunset-lookout.jpg
  opacity: 65"
    else
        BG_YAML=""
    fi

    GLANCES_SSD_VOL=""
    WIDGET_SSD_DISK=""
    if $HAS_SSD; then
        GLANCES_SSD_VOL="      - ${SSD_MOUNT}:${SSD_MOUNT}:ro"
        WIDGET_SSD_DISK="      - ${SSD_MOUNT}"
    fi

    cat > "${HP_DIR}/docker-compose.yml" << EOF
services:

  homepage:
    image: ghcr.io/gethomepage/homepage:latest
    container_name: homepage
    ports:
      - "3000:3000"
    environment:
      HOMEPAGE_ALLOWED_HOSTS: "*"
    volumes:
      - ./config:/app/config
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - ./images:/app/public/images
    restart: unless-stopped
    networks:
      - homelab

  glances:
    image: nicolargo/glances:latest
    container_name: glances
    pid: host
    privileged: true
    restart: unless-stopped
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - /etc/os-release:/etc/os-release:ro
      - /proc:/host/proc:ro
      - /sys:/host/sys:ro
${GLANCES_SSD_VOL}
      - /:/rootfs:ro
    command: >
      glances
      -w
      -B 0.0.0.0
      -p 61208
    ports:
      - "61208:61208"
    networks:
      - homelab

networks:
  homelab:
    external: true
EOF

    cat > "${HP_DIR}/config/docker.yaml" << 'EOF'
my-docker:
  socket: /var/run/docker.sock
EOF

    cat > "${HP_DIR}/config/widgets.yaml" << EOF
- glances:
    url: http://glances:61208
    version: 4
    cpu: true
    mem: true
    cputemp: true
    uptime: true
    disk:
      - /rootfs
${WIDGET_SSD_DISK}
EOF

    MEDIA_COLS=3
    MEDIA_COUNT=0
    if $DO_NAVIDROME;   then MEDIA_COUNT=$((MEDIA_COUNT + 1)); fi
    if $DO_FILEBROWSER; then MEDIA_COUNT=$((MEDIA_COUNT + 1)); fi
    if $DO_SYNCTHING;   then MEDIA_COUNT=$((MEDIA_COUNT + 1)); fi
    if $DO_WEBDAV;      then MEDIA_COUNT=$((MEDIA_COUNT + 1)); fi
    if [[ $MEDIA_COUNT -ge 4 ]]; then MEDIA_COLS=4; elif [[ $MEDIA_COUNT -eq 2 ]]; then MEDIA_COLS=2; fi

    cat > "${HP_DIR}/config/settings.yaml" << EOF
title: ${HOMEPAGE_TITLE}

theme: dark
color: slate

headerStyle: clean
statusStyle: dot

fullWidth: true
useEqualHeights: true

hideVersion: true
hideErrors: true

cardBlur: md

${BG_YAML}

iconStyle: color

layout:
  Media & Storage:
    style: row
    columns: ${MEDIA_COLS}

  Infrastructure:
    style: row
    columns: 2

  System & Administration:
    style: row
    columns: 3
EOF

    # Build services.yaml dynamically based on selected services
    {
        echo "- Media & Storage:"
        if $DO_NAVIDROME; then
            cat << EOF
    - Navidrome:
        icon: navidrome.png
        href: http://${PI_HOSTNAME}.local:4533
        description: FLAC lossless music streaming
        server: my-docker
        container: navidrome
        showStats: true
EOF
        fi
        if $DO_FILEBROWSER; then
            cat << EOF
    - File Manager:
        icon: filebrowser.png
        href: http://${PI_HOSTNAME}.local:8080
        description: Web file & music library manager
        server: my-docker
        container: filebrowser
        showStats: true
EOF
        fi
        if $DO_SYNCTHING; then
            cat << EOF
    - Syncthing:
        icon: syncthing.png
        href: http://${PI_HOSTNAME}.local:8384
        siteMonitor: http://${HOMELAB_GW}:8384
        description: Continuous multi-device music sync
EOF
        fi
        if $DO_WEBDAV; then
            cat << EOF
    - WebDAV Files:
        icon: mdi-folder-network
        href: https://${PI_HOSTNAME}.local:8086
        description: Fast browser file & folder transfer
        server: my-docker
        container: webdav-https
        showStats: true
EOF
        fi

        echo ""
        echo "- Infrastructure:"
        cat << EOF
    - Homepage:
        icon: homepage.png
        href: http://${PI_HOSTNAME}.local:3000
        description: Homelab dashboard & status
        server: my-docker
        container: homepage
        showStats: true
    - Glances:
        icon: glances.png
        href: http://${PI_HOSTNAME}.local:61208
        description: Real-time hardware & process monitor
        server: my-docker
        container: glances
        showStats: true
EOF

        echo ""
        echo "- System & Administration:"
        if $DO_COCKPIT; then
            cat << EOF
    - Cockpit:
        icon: cockpit.png
        href: https://${PI_HOSTNAME}.local:9090
        description: Linux web console & host administration
EOF
        fi
        if $DO_RPI_CONNECT; then
            cat << EOF
    - Raspberry Pi Connect:
        icon: raspberry-pi.png
        href: https://connect.raspberrypi.com/
        description: Remote cloud terminal & screen sharing
EOF
        fi
        if $DO_TAILSCALE; then
            cat << EOF
    - Tailscale:
        icon: tailscale.png
        href: https://login.tailscale.com/admin/machines
EOF
            if [[ -n "$TS_IP" ]]; then
                echo "        ping: ${TS_IP}"
                echo "        description: Mesh VPN • ${TS_IP}"
            else
                echo "        description: Mesh VPN"
            fi
        fi
    } > "${HP_DIR}/config/services.yaml"

    cat > "${HP_DIR}/config/custom.css" << 'EOF'
/* ===== Global ===== */
body {
    background-color: #07111d;
}

/* ===== Glass cards ===== */
.service-card {
    background: rgba(15, 25, 40, 0.62) !important;
    border: 1px solid rgba(255, 255, 255, 0.10) !important;
    border-radius: 14px !important;
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    box-shadow: 0 8px 30px rgba(0, 0, 0, 0.20);
    transition: transform 0.15s ease, background 0.15s ease;
}

.service-card:hover {
    background: rgba(25, 38, 58, 0.72) !important;
    transform: translateY(-2px);
}

h2 {
    font-weight: 600 !important;
    letter-spacing: 0.05em !important;
    text-transform: uppercase !important;
    font-size: 0.85rem !important;
    color: #94a3b8 !important;
    margin-bottom: 0.6rem !important;
}

#information-widgets {
    background: rgba(10, 20, 32, 0.50);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 14px;
    padding: 8px 14px;
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    box-shadow: 0 8px 30px rgba(0, 0, 0, 0.25);
}

.service-card img {
    transition: transform 0.2s cubic-bezier(0.4, 0, 0.2, 1);
    filter: drop-shadow(0 4px 10px rgba(0, 0, 0, 0.25));
}

.service-card:hover img {
    transform: scale(1.08);
}

.service-card .status {
    font-weight: 600;
}

.service-card span.bg-emerald-500,
.service-card span.bg-green-500 {
    box-shadow: 0 0 8px rgba(34, 197, 94, 0.7);
}

.service-card .text-xs {
    font-variant-numeric: tabular-nums;
}

footer {
    opacity: 0.4;
}

.information-widget-glances {
    pointer-events: none;
    cursor: default;
}

.information-widget-glances .resource-usage > div {
    transition: width 250ms ease-out !important;
}

.information-widget-glances .information-widget-resource:last-child .resource-usage {
    display: none !important;
}

.information-widget-glances .information-widget-resource:last-child > div:last-child {
    min-width: 0 !important;
    width: auto !important;
}

.information-widget-glances .information-widget-resource:last-child > div:last-child > div:first-child {
    justify-content: flex-start !important;
    gap: 6px;
}

@media (max-width: 768px) {
    .information-widget-glances .information-widget-resource {
        min-width: 0 !important;
    }
    .information-widget-glances .information-widget-resource:last-child {
        justify-content: flex-start !important;
    }
}
EOF

    cat > "${HP_DIR}/config/custom.js" << EOF
/**
 * Dynamic Hostname Adapter for Homepage
 * Rewrites service card links to match the hostname used in the browser
 * (LAN IP, mDNS .local, or Tailscale MagicDNS).
 */
(function() {
  const PI_HOSTS = new Set([
    '${PI_HOSTNAME}.local',
    '${PI_HOSTNAME}',
    '${LAN_IP:-127.0.0.1}',
    '${TS_IP:-127.0.0.1}',
    'localhost',
    '127.0.0.1'
  ]);

  function isPiHost(hostname) {
    if (!hostname) return false;
    if (PI_HOSTS.has(hostname.toLowerCase())) return true;
    if (hostname.toLowerCase().endsWith('.ts.net')) return true;
    return false;
  }

  function updateAllLinks() {
    const currentHost = window.location.hostname;
    if (!currentHost) return;
    document.querySelectorAll('a[href]').forEach(function(link) {
      const originalHref = link.getAttribute('href');
      if (!originalHref) return;
      try {
        const url = new URL(originalHref, window.location.origin);
        if (isPiHost(url.hostname) && url.hostname.toLowerCase() !== currentHost.toLowerCase()) {
          url.hostname = currentHost;
          link.href = url.toString();
        }
      } catch (e) {}
    });
  }

  document.addEventListener('click', function(event) {
    const link = event.target.closest('a[href]');
    if (!link) return;
    const currentHost = window.location.hostname;
    if (!currentHost) return;
    try {
      const url = new URL(link.href);
      if (isPiHost(url.hostname) && url.hostname.toLowerCase() !== currentHost.toLowerCase()) {
        url.hostname = currentHost;
        link.href = url.toString();
      }
    } catch (e) {}
  }, true);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', updateAllLinks);
  } else {
    updateAllLinks();
  }
  setInterval(updateAllLinks, 1000);
})();
EOF

    touch "${HP_DIR}/config/bookmarks.yaml"
    chown -R "${TARGET_USER}:${TARGET_GROUP}" "$HP_DIR"
    (cd "$HP_DIR" && docker compose up -d)
    log_ok "Homepage dashboard & Glances deployed on port 3000 & 61208."
fi

# ------------------------------------------------------------------------------
# 9. Final Summary
# ------------------------------------------------------------------------------
section "Setup Complete! Overview"
ACCESS_HOST="${LAN_IP:-${PI_HOSTNAME}.local}"

echo -e "\n${BOLD}[1] Installed System & Network Tweaks${NC}"
echo "  • Base tools          : curl, wget, git, psmisc, iw, avahi-daemon (${PI_HOSTNAME}.local), parted"
if $DO_NOPASSWD;        then echo "  • Passwordless sudo   : Enabled (/etc/sudoers.d/010_${TARGET_USER}-nopasswd)"; fi
if $DO_LINGER;          then echo "  • User lingering      : Enabled for ${TARGET_USER} (user services stay alive)"; fi
if $DO_WIFI_POWERSAVE;  then echo "  • Wi-Fi power save    : Disabled (disable-wifi-powersave.service)"; fi
if $DO_HOTSPOT_FALLBACK; then
    echo "  • Wi-Fi Hotspot AP    : Enabled (SSID: ${HOTSPOT_SSID}, IP: 10.42.0.1)"
    echo "      Check status      : sudo systemctl status wifi-hotspot-fallback"
fi
if $DO_COCKPIT;         then echo "  • Cockpit             : Enabled (system admin console)"; fi
if $DO_TAILSCALE;       then echo "  • Tailscale VPN       : Installed${TS_IP:+ (IP: ${TS_IP})}"; fi
if $DO_RPI_CONNECT;     then echo "  • Pi Connect Lite     : Installed (headless remote access)"; fi
if $DO_TELEGRAM_BOT;    then echo "  • Telegram Bot        : Installed (pi-telegram-bot.service -> ${TARGET_HOME}/pi-telegram-bot, downloads -> ${TG_DL_DIR:-${SSD_MOUNT}/Downloads})"; fi

echo -e "\n${BOLD}[2] Storage & Media Path${NC}"
echo "  • Media directory     : ${MEDIA_DIR}"
if $HAS_SSD; then
    echo "  • External SSD        : ${SSD_DEV} -> ${SSD_MOUNT} (${SSD_FSTYPE}, UUID=${SSD_UUID})"
    if $DO_SSD_SELF_HEAL; then
        echo "  • Self-healing stack  : Installed & enabled"
        echo "      - Boot pre-heal   : ssd-boot-heal.service"
        echo "      - USB hotplug     : /etc/udev/rules.d/99-external-ssd.rules -> ssd-hotplug.service"
        echo "      - Docker order    : /etc/systemd/system/docker.service.d/mount-dependency.conf"
    fi
fi

if $DO_DOCKER || $DO_NAVIDROME || $DO_FILEBROWSER || $DO_SYNCTHING || $DO_WEBDAV || $DO_HOMEPAGE || $DO_COCKPIT; then
    echo -e "\n${BOLD}[3] Installed Services & URLs${NC}"
    if $DO_HOMEPAGE;    then echo "  • Homepage Dashboard  : http://${ACCESS_HOST}:3000  (or http://${PI_HOSTNAME}.local:3000)"; fi
    if $DO_NAVIDROME;   then echo "  • Navidrome Music     : http://${ACCESS_HOST}:4533  (compose: ${TARGET_HOME}/navidrome)"; fi
    if $DO_FILEBROWSER; then echo "  • FileBrowser Quantum : http://${ACCESS_HOST}:8080  (user: admin, compose: ${TARGET_HOME}/filebrowser-quantum)"; fi
    if $DO_SYNCTHING;   then echo "  • Syncthing GUI       : http://${ACCESS_HOST}:8384  (sync port 22000, compose: ${TARGET_HOME}/syncthing)"; fi
    if $DO_WEBDAV;      then
        echo "  • WebDAV Files        : https://${ACCESS_HOST}:8086 (HTTP :8085, compose: ${TARGET_HOME}/webdav)"
        echo "      Local CA cert     : ${TARGET_HOME}/webdav/certs/ca.crt"
    fi
    if $DO_HOMEPAGE;    then echo "  • Glances Monitor     : http://${ACCESS_HOST}:61208 (compose: ${TARGET_HOME}/homepage)"; fi
    if $DO_COCKPIT;     then echo "  • Cockpit Console     : https://${ACCESS_HOST}:9090"; fi
    if [[ -n "${TS_IP:-}" ]]; then
        echo "  • Tailscale IP        : ${TS_IP} (all services above also work on this IP)"
    fi
fi

echo -e "\n${BOLD}[4] Added Commands & Useful Tips${NC}"
if $HAS_SSD && $DO_SSD_SELF_HEAL; then
    echo "  • Safely unplug SSD         : sudo ssd-eject"
    echo "  • Force SSD heal & remount  : sudo /usr/local/bin/ssd-hotplug-recover.sh --force"
    echo "  • Watch SSD self-heal logs  : tail -f /var/log/ssd-self-healing.log"
fi
if $DO_HOTSPOT_FALLBACK; then
    echo "  • Watch hotspot monitor log : journalctl -u wifi-hotspot-fallback -f"
fi
if $DO_DOCKER || command -v docker >/dev/null 2>&1; then
    echo "  • Check running containers  : docker ps"
fi
if $DO_DOCKER; then
    echo "  • Use Docker without sudo   : newgrp docker  (or log out and back in)"
fi
if $DO_TAILSCALE && [[ -z "${TS_IP:-}" ]]; then
    echo "  • Connect Tailscale VPN     : sudo tailscale up"
fi
if $DO_RPI_CONNECT; then
    echo "  • Link Pi Connect account   : rpi-connect signin  (run as ${TARGET_USER})"
fi
if $DO_TELEGRAM_BOT; then
    echo "  • Telegram bot logs         : journalctl -u pi-telegram-bot -f"
    echo "  • Send test Telegram alert  : pi-bot-alert \"Hello from Pi\""
fi
echo ""

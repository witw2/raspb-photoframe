#!/usr/bin/env bash
# Installs Photo Frame as a systemd service on Raspberry Pi OS (Lite recommended).
#
#   sudo ./install.sh [--user pi] [--photos /home/pi/photos] [--port 80] [--token SECRET]
#                     [--hdmi-1080p] [--no-watchdog]
#
# The web GUI is then at http://<pi-ip>/ (port 80, so no :port needed).
# --hdmi-1080p sets HDMI output to 1080p, 32-bit color at boot (recommended; needs a reboot).
# --no-watchdog turns off the Wi-Fi watchdog (on by default; settings in
#   /etc/default/photoframe-watchdog).
#
# Re-run it any time to update the code; photos, settings and cache are kept.
set -euo pipefail

RUN_USER="${SUDO_USER:-pi}"
PHOTOS=""
PORT=80
TOKEN=""
HDMI_1080P=0
WATCHDOG=1
while [ $# -gt 0 ]; do
  case "$1" in
    --hdmi-1080p) HDMI_1080P=1; shift ;;
    --no-watchdog) WATCHDOG=0; shift ;;
    --user)   RUN_USER="$2"; shift 2 ;;
    --photos) PHOTOS="$2"; shift 2 ;;
    --port)   PORT="$2"; shift 2 ;;
    --token)  TOKEN="$2"; shift 2 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo: sudo $0 $*" >&2
  exit 1
fi
if ! id "$RUN_USER" >/dev/null 2>&1; then
  echo "User $RUN_USER does not exist (use --user NAME)" >&2
  exit 1
fi

HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
PHOTOS="${PHOTOS:-$HOME_DIR/photos}"
DATA="$HOME_DIR/.local/share/photoframe"
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/photoframe

# The service runs as $RUN_USER, so it must be able to reach the photo folder.
# (e.g. /root/... is locked to root and can never work.)
PHOTOS_PARENT="$(dirname "$PHOTOS")"
if [ -e "$PHOTOS_PARENT" ] && ! runuser -u "$RUN_USER" -- test -x "$PHOTOS_PARENT"; then
  echo "!! User $RUN_USER cannot open $PHOTOS_PARENT, so the slideshow could never see $PHOTOS." >&2
  echo "   Move the photos to a folder $RUN_USER can reach, then run this again, e.g.:" >&2
  echo "     sudo mv $PHOTOS $HOME_DIR/$(basename "$PHOTOS")" >&2
  echo "     sudo bash install.sh --photos $HOME_DIR/$(basename "$PHOTOS") ..." >&2
  exit 1
fi

echo "==> Installing packages (Pillow + pygame from apt: prebuilt, nothing to compile)"
apt-get update -qq
apt-get install -y --no-install-recommends python3 python3-pil python3-pygame python3-numpy fonts-dejavu-core iputils-ping

echo "==> Copying app to $DEST"
rm -rf "$DEST/photoframe"
install -d "$DEST"
cp -r "$SRC/photoframe" "$DEST/"
install -m 755 "$SRC/hide-console.sh" "$DEST/hide-console.sh"
find "$DEST" -name '__pycache__' -prune -exec rm -rf {} +

echo "==> Folders: photos=$PHOTOS data=$DATA"
if [ -d "$PHOTOS" ] && runuser -u "$RUN_USER" -- test -r "$PHOTOS" -a -w "$PHOTOS" -a -x "$PHOTOS"; then
  echo "    $RUN_USER can already read and write $PHOTOS - leaving its permissions as they are"
else
  # creates the folder, or makes $RUN_USER owner of the folder itself (not the files in it),
  # which is what uploading, renaming and deleting need
  install -d -o "$RUN_USER" -g "$(id -gn "$RUN_USER")" "$PHOTOS"
fi
install -d -o "$RUN_USER" -g "$(id -gn "$RUN_USER")" "$HOME_DIR/.local" "$HOME_DIR/.local/share" "$DATA"
IMG_EXPR=( \( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' -o -iname '*.webp' -o -iname '*.gif' -o -iname '*.bmp' \) )
TOP_COUNT=$(find "$PHOTOS" -maxdepth 1 -type f "${IMG_EXPR[@]}" | wc -l)
SUB_COUNT=$(find "$PHOTOS" -mindepth 2 -type f "${IMG_EXPR[@]}" | wc -l)
echo "    found $TOP_COUNT photos in $PHOTOS"
if [ "$SUB_COUNT" -gt 0 ]; then
  echo "!! $SUB_COUNT more photos are in subfolders of $PHOTOS - those are NOT shown (only the folder itself is used)."
fi

GROUPS_WANTED=""
for g in video render input; do
  if getent group "$g" >/dev/null; then
    usermod -aG "$g" "$RUN_USER"
    GROUPS_WANTED="$GROUPS_WANTED $g"
  fi
done

echo "==> Writing /etc/systemd/system/photoframe.service"
cat > /etc/systemd/system/photoframe.service <<EOF
[Unit]
Description=Photo Frame slideshow, REST API and web GUI
Wants=network-online.target
After=network-online.target systemd-user-sessions.service

[Service]
User=$RUN_USER
SupplementaryGroups=$GROUPS_WANTED
WorkingDirectory=$DEST
Environment=PYTHONUNBUFFERED=1
Environment=PHOTOFRAME_PHOTOS=$PHOTOS
Environment=PHOTOFRAME_DATA=$DATA
Environment=PHOTOFRAME_PORT=$PORT
Environment=PHOTOFRAME_TOKEN=$TOKEN
# Web GUI/API answer only local-network addresses. Add extra networks here, e.g. 100.64.0.0/10
Environment=PHOTOFRAME_ALLOW=
# "+" = run as root: detach the text console (cursor, login prompt) from the screen
# while the slideshow runs, and give it back when it stops
ExecStartPre=+/bin/sh $DEST/hide-console.sh start
ExecStopPost=+/bin/sh $DEST/hide-console.sh stop
ExecStart=/usr/bin/python3 -m photoframe
# lets the non-root service listen on port 80
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
chmod 600 /etc/systemd/system/photoframe.service

if [ "$WATCHDOG" = 1 ]; then
  echo "==> Wi-Fi watchdog: /etc/systemd/system/photoframe-watchdog.service"
  if [ ! -f /etc/default/photoframe-watchdog ]; then
    cat > /etc/default/photoframe-watchdog <<'EOF'
# Photo Frame Wi-Fi watchdog. Restart after editing: sudo systemctl restart photoframe-watchdog
# One check every INTERVAL seconds; the other numbers count failed checks in a row.
WATCHDOG_INTERVAL=30
WATCHDOG_RECONNECT_AFTER=3
WATCHDOG_RESET_AFTER=8
WATCHDOG_REBOOT_AFTER=20
# 0 = never reboot, only reconnect / reset the Wi-Fi chip
WATCHDOG_REBOOT=1
# no reboot within this many seconds after boot, and at most one per REBOOT_GAP seconds
WATCHDOG_MIN_UPTIME=900
WATCHDOG_REBOOT_GAP=3600
EOF
  fi
  cat > /etc/systemd/system/photoframe-watchdog.service <<EOF
[Unit]
Description=Photo Frame Wi-Fi watchdog (reconnects Wi-Fi, reboots as a last resort)
After=NetworkManager.service

[Service]
# runs as root: restarting Wi-Fi and rebooting need it
WorkingDirectory=$DEST
EnvironmentFile=-/etc/default/photoframe-watchdog
ExecStart=/usr/bin/python3 -m photoframe.watchdog
RuntimeDirectory=photoframe
RuntimeDirectoryMode=0755
StateDirectory=photoframe-watchdog
Nice=5
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
else
  if [ -f /etc/systemd/system/photoframe-watchdog.service ]; then
    echo "==> Turning off the Wi-Fi watchdog"
    systemctl disable --now photoframe-watchdog.service >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/photoframe-watchdog.service
  fi
fi

systemctl daemon-reload
systemctl enable photoframe.service >/dev/null
systemctl restart photoframe.service
if [ "$WATCHDOG" = 1 ]; then
  systemctl enable photoframe-watchdog.service >/dev/null
  systemctl restart photoframe-watchdog.service
fi

REBOOT_NOTE=""
if [ "$HDMI_1080P" = 1 ]; then
  # -32 = 32-bit framebuffer: the default 16-bit one shows banding on skies and gradients
  WANT="video=HDMI-A-1:1920x1080-32@60"
  CMDLINE=/boot/firmware/cmdline.txt
  [ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
  if [ -f "$CMDLINE" ]; then
    if grep -qw -- "$WANT" "$CMDLINE"; then
      echo "==> $CMDLINE already sets $WANT"
    else
      [ -f "$CMDLINE.photoframe.bak" ] || cp "$CMDLINE" "$CMDLINE.photoframe.bak"
      # replace an existing video=HDMI-A-1:... setting, or append one (the file is a single line)
      if grep -q "video=HDMI-A-1:" "$CMDLINE"; then
        sed -i -E "s/video=HDMI-A-1:[^ ]*/$WANT/" "$CMDLINE"
      else
        sed -i -E "1 s/[[:space:]]*\$/ $WANT/" "$CMDLINE"
      fi
      echo "==> Set $WANT in $CMDLINE (backup: $CMDLINE.photoframe.bak)"
      REBOOT_NOTE="  Reboot once (sudo reboot) so the TV switches to 1080p with 32-bit color."
    fi
    # no blinking console cursor under the slideshow, from the first moment of boot
    if ! grep -qw -- "vt.global_cursor_default=0" "$CMDLINE"; then
      [ -f "$CMDLINE.photoframe.bak" ] || cp "$CMDLINE" "$CMDLINE.photoframe.bak"
      sed -i -E "1 s/[[:space:]]*\$/ vt.global_cursor_default=0/" "$CMDLINE"
      echo "==> Set vt.global_cursor_default=0 in $CMDLINE (hides the console cursor at boot)"
    fi
  else
    echo "!! Could not find cmdline.txt; add $WANT to it yourself." >&2
  fi
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
SUFFIX=""
[ "$PORT" != "80" ] && SUFFIX=":$PORT"
echo
echo "Done. Photo Frame is running."
echo "  Web GUI:  http://${IP:-<pi-address>}$SUFFIX/   (or http://$(hostname).local$SUFFIX/)"
echo "  Photos:   $PHOTOS"
echo "  Logs:     journalctl -u photoframe -f"
[ -n "$REBOOT_NOTE" ] && echo "$REBOOT_NOTE"
exit 0

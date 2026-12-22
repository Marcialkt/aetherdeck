#!/usr/bin/env bash
# AetherDeck installer for Raspberry Pi OS / Debian / Ubuntu.
#
#   curl -fsSL https://raw.githubusercontent.com/Marcialkt/aetherdeck/main/install.sh | bash
#
# Options (after "bash -s --" when piping, e.g. "| bash -s -- --tailscale"):
#   --tailscale    publish the panel on your tailnet with "tailscale serve" (HTTPS, owner only)
#   --port N       local port (default 8091)
#   --uninstall    remove the service and the program (keeps your recordings)
#
# It only installs Debian packages that are missing (it never upgrades the ones you have),
# copies the program to /opt/aetherdeck and creates the "aetherdeck" systemd service.
set -euo pipefail

REPO_URL="${AETHERDECK_REPO:-https://github.com/Marcialkt/aetherdeck}"
BRANCH="${AETHERDECK_BRANCH:-main}"
PREFIX="${AETHERDECK_PREFIX:-/opt/aetherdeck}"
DATA="${AETHERDECK_DATA:-/var/lib/aetherdeck}"
SERVICE="${AETHERDECK_SERVICE:-aetherdeck}"
PORT=8091
TAILSCALE=0
UNINSTALL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --tailscale) TAILSCALE=1 ;;
    --port) PORT="${2:-}"; [ $# -gt 1 ] && shift ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help) sed -n '2,12p' "$0" 2>/dev/null || true; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
  shift
done

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

case "$PORT" in ''|*[!0-9]*) die "--port needs a number" ;; esac

if [ "$(id -u)" -eq 0 ]; then SUDO=""; else
  command -v sudo >/dev/null || die "run this as root or install sudo"
  SUDO="sudo"
fi

# The panel runs as the user who installs it (so the web terminal opens in your home).
RUN_USER="${AETHERDECK_USER:-${SUDO_USER:-$(id -un)}}"
if [ "$RUN_USER" = "root" ]; then
  RUN_USER="aetherdeck"
  if ! id "$RUN_USER" >/dev/null 2>&1; then
    say "Creating system user $RUN_USER"
    $SUDO useradd --system --create-home --home-dir "$DATA" --shell /bin/bash "$RUN_USER"
  fi
fi

if [ "$UNINSTALL" = 1 ]; then
  say "Removing the $SERVICE service and $PREFIX (your recordings in $DATA are kept)"
  $SUDO systemctl disable --now "$SERVICE" 2>/dev/null || true
  $SUDO rm -f "/etc/systemd/system/$SERVICE.service"
  $SUDO systemctl daemon-reload
  $SUDO rm -rf "$PREFIX"
  echo "Done. If you used --tailscale, unpublish it with: sudo tailscale serve --https=443 off"
  exit 0
fi

command -v apt-get >/dev/null || die "this installer needs a Debian-based system (Raspberry Pi OS, Debian, Ubuntu)"

PKGS="python3 python3-aiohttp python3-numpy python3-scipy python3-soapysdr soapysdr-tools \
soapysdr-module-hackrf soapysdr-module-rtlsdr hackrf rtl-sdr rtl-433 multimon-ng git ca-certificates"
MISSING=""
for p in $PKGS; do
  dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || MISSING="$MISSING $p"
done
if [ -n "$MISSING" ]; then
  say "Installing packages:$MISSING"
  $SUDO apt-get update -qq
  # shellcheck disable=SC2086
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends $MISSING
else
  say "All packages are already installed"
fi

# Source: this folder if the script runs from a clone, otherwise a fresh shallow clone.
SRC=""
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [ -n "$HERE" ] && [ -f "$HERE/sdrpanel.py" ] && [ -d "$HERE/static" ]; then
  SRC="$HERE"
else
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  say "Downloading $REPO_URL ($BRANCH)"
  git clone --quiet --depth 1 --branch "$BRANCH" "$REPO_URL" "$TMP/aetherdeck"
  SRC="$TMP/aetherdeck"
fi

say "Copying the program to $PREFIX"
$SUDO mkdir -p "$PREFIX" "$DATA"
$SUDO rm -rf "$PREFIX/static"
$SUDO cp "$SRC/sdrpanel.py" "$SRC/rds.py" "$PREFIX/"
$SUDO rm -f "$PREFIX/dect.py"  # left over from older versions
$SUDO cp -r "$SRC/static" "$PREFIX/static"
$SUDO chown -R "$RUN_USER" "$DATA"

say "Creating the $SERVICE service (user $RUN_USER, port $PORT)"
$SUDO tee "/etc/systemd/system/$SERVICE.service" >/dev/null <<EOF
[Unit]
Description=AetherDeck radio panel
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=$RUN_USER
SupplementaryGroups=plugdev dialout
WorkingDirectory=$PREFIX
ExecStart=/usr/bin/python3 $PREFIX/sdrpanel.py
Environment=PYTHONUNBUFFERED=1
Environment=SDR_PORT=$PORT
Environment=SDR_DATA_DIR=$DATA
Restart=always
RestartSec=3
MemoryMax=400M

[Install]
WantedBy=multi-user.target
EOF
$SUDO systemctl daemon-reload
$SUDO systemctl enable --now "$SERVICE" >/dev/null 2>&1
$SUDO systemctl restart "$SERVICE"

if [ "$TAILSCALE" = 1 ]; then
  command -v tailscale >/dev/null || die "Tailscale is not installed: see https://tailscale.com/download/linux"
  say "Publishing the panel on your tailnet (tailscale serve)"
  $SUDO tailscale serve --bg "$PORT"
fi

sleep 2
if $SUDO systemctl is-active --quiet "$SERVICE"; then
  echo
  printf '\033[1;32mAetherDeck is running.\033[0m\n'
  if [ "$TAILSCALE" = 1 ]; then
    echo "Open the HTTPS address shown by:  tailscale serve status"
  else
    echo "It listens on 127.0.0.1:$PORT only. To open it from your phone, either:"
    echo "  * re-run the installer with --tailscale (recommended), or"
    echo "  * see 'Access without Tailscale' in the README."
  fi
  echo "Logs:  journalctl -u $SERVICE -f"
else
  die "the service did not start. Look at: journalctl -u $SERVICE -n 50"
fi

#!/bin/bash
DIR="$(cd "$(dirname "$0")/.." && pwd)"
SUDO=""; [ "$(id -u)" != "0" ] && SUDO="sudo -n"
$SUDO systemctl disable --now fpp-house-scores >/dev/null 2>&1
$SUDO rm -f /etc/systemd/system/fpp-house-scores.service
$SUDO systemctl daemon-reload >/dev/null 2>&1
pkill -f "$DIR/house_scores.py" 2>/dev/null
exit 0

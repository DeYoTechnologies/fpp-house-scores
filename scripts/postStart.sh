#!/bin/bash
# Run by FPP (as root) after fppd starts, and by the status page (via sudo) after saving settings:
# (re)start the score service. It runs as root so it can write fppd's shared overlay buffer
# (/dev/shm/FPP-Model-Overlay-Buffer-*, created by fppd).
DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG=/home/fpp/media/logs/house-scores.log
touch "$LOG"; chmod 666 "$LOG" 2>/dev/null
pkill -f "$DIR/house_scores.py" 2>/dev/null
sleep 1
rm -f /tmp/house-scores.lock
nohup /usr/bin/python3 "$DIR/house_scores.py" >> "$LOG" 2>&1 &
exit 0

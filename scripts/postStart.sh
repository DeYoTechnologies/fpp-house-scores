#!/bin/bash
# Run by FPP after fppd starts (and by the status page after saving settings): (re)start the score service.
DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG=/home/fpp/media/logs/house-scores.log
pkill -f "$DIR/house_scores.py" 2>/dev/null
sleep 1
if [ "$(id -u)" = "0" ] && id fpp >/dev/null 2>&1; then
    nohup runuser -u fpp -- /usr/bin/python3 "$DIR/house_scores.py" >> "$LOG" 2>&1 &
else
    nohup /usr/bin/python3 "$DIR/house_scores.py" >> "$LOG" 2>&1 &
fi
exit 0

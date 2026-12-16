#!/bin/bash
# Run by FPP after fppd starts (and by the status page after saving settings): make sure the score
# service is installed as its own systemd service (so restarting fppd doesn't kill it) and (re)start it.
# Runs as root so it can write fppd's shared overlay buffer and FPP's overlay model list.
DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG=/home/fpp/media/logs/house-scores.log
UNIT=/etc/systemd/system/fpp-house-scores.service
SUDO=""; [ "$(id -u)" != "0" ] && SUDO="sudo -n"
$SUDO touch "$LOG"; $SUDO chmod 666 "$LOG" 2>/dev/null
pkill -f "nohup.*$DIR/house_scores.py" 2>/dev/null
if command -v systemctl >/dev/null 2>&1; then
    if ! grep -q "$DIR/house_scores.py" "$UNIT" 2>/dev/null; then
        $SUDO tee "$UNIT" >/dev/null <<UNITEOF
[Unit]
Description=House Scores (FPP plugin fpp-house-scores)
After=network-online.target fppd.service
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 $DIR/house_scores.py
Restart=always
RestartSec=30
User=root

[Install]
WantedBy=multi-user.target
UNITEOF
        $SUDO systemctl daemon-reload
        $SUDO systemctl enable fpp-house-scores >/dev/null 2>&1
    fi
    $SUDO systemctl restart fpp-house-scores
else
    $SUDO pkill -f "$DIR/house_scores.py" 2>/dev/null; sleep 1; rm -f /tmp/house-scores.lock
    nohup $SUDO /usr/bin/python3 "$DIR/house_scores.py" >/dev/null 2>&1 &
fi
exit 0

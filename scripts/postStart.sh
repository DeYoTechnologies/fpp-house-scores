#!/bin/bash
# Run by FPP after fppd starts (and by the status page after saving settings).
# IMPORTANT: fppd's startup (fppinit bootPost) WAITS for this script to finish, and fppd only counts as
# started once it has. So this script must return at once and must never wait on systemd jobs: an earlier
# version ran a blocking "systemctl restart" of a service ordered After=fppd.service -> each waited on the
# other until systemd timed fppd out (90 s), killed it and restarted it, forever (Dec 16).
# The real work runs in the background, detached, and the service no longer waits for fppd.
DIR="$(cd "$(dirname "$0")/.." && pwd)"
(
LOG=/home/fpp/media/logs/house-scores.log
UNIT=/etc/systemd/system/fpp-house-scores.service
SUDO=""; [ "$(id -u)" != "0" ] && SUDO="sudo -n"
$SUDO touch "$LOG"; $SUDO chmod 666 "$LOG" 2>/dev/null
pkill -f "nohup.*$DIR/house_scores.py" 2>/dev/null
if command -v systemctl >/dev/null 2>&1; then
    if ! grep -q "$DIR/house_scores.py" "$UNIT" 2>/dev/null || grep -q "fppd.service" "$UNIT" 2>/dev/null; then
        $SUDO tee "$UNIT" >/dev/null <<UNITEOF
[Unit]
Description=House Scores (FPP plugin fpp-house-scores)
After=network-online.target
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
    $SUDO systemctl --no-block restart fpp-house-scores
else
    $SUDO pkill -f "$DIR/house_scores.py" 2>/dev/null; sleep 1; rm -f /tmp/house-scores.lock
    nohup $SUDO /usr/bin/python3 "$DIR/house_scores.py" >/dev/null 2>&1 &
fi
) </dev/null >/dev/null 2>&1 &
disown 2>/dev/null
exit 0

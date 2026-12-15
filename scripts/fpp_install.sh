#!/bin/bash
# Run by FPP's plugin manager after install/upgrade.
DIR="$(cd "$(dirname "$0")/.." && pwd)"
chmod +x "$DIR/scripts/"*.sh
/bin/bash "$DIR/scripts/postStart.sh"

#!/bin/bash
DIR="$(cd "$(dirname "$0")/.." && pwd)"
pkill -f "$DIR/house_scores.py" 2>/dev/null
exit 0

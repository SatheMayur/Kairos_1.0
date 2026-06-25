#!/usr/bin/env bash
# ====================================================================
#  Start the AI Recruitment System (Mac / Linux). Keep it running.
# ====================================================================
set -e
cd "$(dirname "$0")"
if [ ! -f .venv/bin/activate ]; then
  echo "[X] Not set up yet. Run:  bash setup.sh"
  exit 1
fi
# shellcheck disable=SC1091
source .venv/bin/activate
LOCALIP=$(python -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(('8.8.8.8',80));print(s.getsockname()[0]);s.close()" 2>/dev/null || echo localhost)
echo "============================================================"
echo "  Open on this computer:   http://localhost:8000/ui/start"
echo "  Open from phone/other:   http://$LOCALIP:8000/ui/start  (same network)"
echo "  Press Ctrl+C to stop."
echo "============================================================"
python -m uvicorn main:app --host 0.0.0.0 --port 8000

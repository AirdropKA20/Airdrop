#!/usr/bin/env bash
# The FAST-look crypto late-rule bot, separate from start_all.sh (which is not touched):
#   bash ~/weather_no/start_fast.sh   [start|stop|status|logs]
# It runs next to the main crypto bot. `bash start_all.sh stop` does not stop it; use `bash start_fast.sh stop`.
cd "$(dirname "$0")" || exit 1
D="$HOME/weather_no_data"; mkdir -p "$D"
case "${1:-start}" in
  stop)   pkill -f crypto_fast.py; echo "fast bot stopped"; exit 0 ;;
  status) pgrep -fa 'crypto_fast.py' || echo "the fast bot is not running"; exit 0 ;;
  logs)   tail -n "${2:-15}" "$D/crypto_fast.log" 2>/dev/null || echo "no log yet"; exit 0 ;;
esac
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock   # keep the phone awake
pkill -f crypto_fast.py; sleep 2                                  # no double copies of THIS bot only
nohup python crypto_fast.py >> "$D/crypto_fast.log" 2>&1 &
sleep 8
echo "Running:"; pgrep -fa 'crypto_fast.py'
echo "--- crypto_fast.log"; tail -n 6 "$D/crypto_fast.log"

#!/bin/bash
cd "$(dirname "$0")"
sleep 0.8
pkill -f "[.]venv/bin/python app.py"
sleep 1.2
ts=$(date +%Y%m%d-%H%M%S)
if [ -d data/tdlib ]; then
  mv data/tdlib "data/tdlib.bak-$ts"
fi
nohup ./run.sh >> logs/server.log 2>&1 < /dev/null &
echo $! > server.pid

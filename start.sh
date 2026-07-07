#!/usr/bin/env bash
# start memehound watch as a persistent background process
set -e
cd "$(dirname "$0")"
if { [ -s data/watch.pid ] && kill -0 "$(cat data/watch.pid)" 2>/dev/null; } \
        || pgrep -f "[p]ython.*run.py watch" >/dev/null 2>&1; then
    echo "already running — ./stop.sh (or: systemctl --user stop memehound) first"
    exit 1
fi
mkdir -p data
if [ -f data/watch.log ] && [ "$(stat -c%s data/watch.log)" -gt 10485760 ]; then
    mv data/watch.log "data/watch.log.old"      # rotate at 10MB
fi
setsid nohup .venv/bin/python run.py watch --headless "$@" >> data/watch.log 2>&1 &
echo $! > data/watch.pid
sleep 2
if kill -0 "$(cat data/watch.pid)" 2>/dev/null; then
    echo "memehound watching (pid $(cat data/watch.pid)) — tail -f data/watch.log"
else
    echo "failed to start — check data/watch.log"
    exit 1
fi

if { [ -s data/trade-watchdog.pid ] \
        && kill -0 "$(cat data/trade-watchdog.pid)" 2>/dev/null; } \
        || pgrep -f "[p]ython.*run.py trade-watchdog" >/dev/null 2>&1; then
    echo "trade watchdog already running"
else
    setsid nohup .venv/bin/python run.py trade-watchdog --loop \
        --interval-min 15 --delay-first >> data/trade-watchdog.log 2>&1 &
    echo $! > data/trade-watchdog.pid
    echo "trade watchdog checking every 15m (pid $(cat data/trade-watchdog.pid))"
fi

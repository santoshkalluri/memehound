#!/usr/bin/env bash
# start memehound watch as a persistent background process
set -e
cd "$(dirname "$0")"
if [ -s data/watch.pid ] && kill -0 "$(cat data/watch.pid)" 2>/dev/null; then
    echo "already running (pid $(cat data/watch.pid)) — ./stop.sh first"
    exit 1
fi
mkdir -p data
setsid nohup .venv/bin/python run.py watch --headless "$@" >> data/watch.log 2>&1 &
echo $! > data/watch.pid
sleep 2
if kill -0 "$(cat data/watch.pid)" 2>/dev/null; then
    echo "memehound watching (pid $(cat data/watch.pid)) — tail -f data/watch.log"
else
    echo "failed to start — check data/watch.log"
    exit 1
fi

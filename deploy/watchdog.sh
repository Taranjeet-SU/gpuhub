#!/bin/bash
# GPU Hub watchdog (runs from cron every minute, as the portal's own user):
# starts the portal after a reboot and restarts it if it stops answering. Logs to data/watchdog.log.
cd "$(dirname "$0")/.." || exit 1
LOG=data/watchdog.log
ok() { [ "$(curl -s -o /dev/null -m 10 -w '%{http_code}' http://127.0.0.1:8095/api/me)" = "200" ]; }
ok && exit 0
sleep 20; ok && exit 0                                   # a restart may just be in progress
echo "$(date '+%F %T') portal not answering; restarting" >> "$LOG"
pid=$(cat data/server.pid 2>/dev/null)
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && grep -q 'app.py' /proc/"$pid"/cmdline 2>/dev/null; then
  kill "$pid"; for i in $(seq 1 60); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  kill -0 "$pid" 2>/dev/null && kill -9 "$pid"
fi
for i in $(seq 1 30); do ss -ltn | grep -qE ':(8095|18095) ' || break; sleep 1; done
nohup /home/gaganjot.singh/anaconda3/bin/python3 app.py serve --host 0.0.0.0 --port 8095 >> data/server.log 2>&1 &
echo $! > data/server.pid
echo "$(date '+%F %T') started pid $!" >> "$LOG"

#!/bin/bash
# Restart the live GPU Hub: stop every live instance (port 8095) run by this user from this folder, wait until ports
# 8095 and 18095 are free, start one, and check it answers. Run: bash ~/gpuhub/deploy/restart.sh
cd "$(dirname "$0")/.." || exit 1
HERE=$(pwd -P)
pids() {
  for p in $(pgrep -u "$(id -u)" -f 'app.py serve --host 0.0.0.0 --port 8095'); do
    [ "$(readlink /proc/$p/cwd)" = "$HERE" ] && echo "$p"
  done
}
old=$(pids)
[ -n "$old" ] && kill $old
for i in $(seq 1 30); do [ -z "$(pids)" ] && ! ss -ltn | grep -qE ':(8095|18095) ' && break; sleep 1; done
left=$(pids); [ -n "$left" ] && { kill -9 $left; sleep 2; }
if ss -ltn | grep -qE ':(8095|18095) '; then echo "Port 8095 or 18095 is still in use by another program; not starting."; exit 1; fi
nohup /home/gaganjot.singh/anaconda3/bin/python3 app.py serve --host 0.0.0.0 --port 8095 >> data/server.log 2>&1 &
echo $! > data/server.pid
for i in $(seq 1 30); do [ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:8095/api/me)" != "000" ] && break; sleep 1; done
n=$(pids | wc -l)
owner=$(ss -ltnp | grep ':18095 ' | grep -o 'pid=[0-9]*' | cut -d= -f2)
echo "Stopped: ${old:-none}. Running: $(pids | tr '\n' ' ')(instances: $n). Port 18095 held by pid $owner."
[ "$n" = 1 ] && [ "$owner" = "$(cat data/server.pid)" ] && echo "OK" || { echo "Check needed"; exit 1; }

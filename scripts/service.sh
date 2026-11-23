#!/bin/zsh
set -euo pipefail

PROJECT_DIR="${0:A:h:h}"
LABEL="com.videoflow.manage"
DOMAIN="gui/$(id -u)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
URL="http://127.0.0.1:5001/"
PORT=5001

loaded() {
  /bin/launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1
}

wait_ready() {
  for attempt in {1..40}; do
    if /usr/bin/curl --noproxy '*' --connect-timeout 1 --max-time 2 --fail --silent "$URL" >/dev/null; then
      print "VideoFlow：$URL"
      return 0
    fi
    /bin/sleep 0.5
  done
  print -u2 "VideoFlow 尚未就绪，请查看 logs/manage_web.stderr.log。"
  return 1
}

start() {
  if loaded; then
    if wait_ready >/dev/null 2>&1; then
      print "VideoFlow 已在运行。"
      return 0
    fi
    /bin/launchctl kickstart "$DOMAIN/$LABEL"
  else
    [[ -f "$PLIST" ]] || { print -u2 "缺少 LaunchAgent：$PLIST"; return 1; }
    if /usr/sbin/lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
      print -u2 "端口 $PORT 已被未受管进程占用，未启动或覆盖它。"
      return 1
    fi
    /bin/launchctl bootstrap "$DOMAIN" "$PLIST"
  fi
  wait_ready
}

case "${1:-status}" in
  start) start ;;
  stop)
    if loaded; then
      /bin/launchctl bootout "$DOMAIN/$LABEL"
    fi
    print "VideoFlow 已停止；下次登录仍会按 LaunchAgent 启动。"
    ;;
  restart)
    if loaded; then
      /bin/launchctl kickstart -k "$DOMAIN/$LABEL"
      wait_ready
    else
      start
    fi
    ;;
  status)
    if loaded; then
      /bin/launchctl print "$DOMAIN/$LABEL" | /usr/bin/awk '/state =|pid =|last exit code/'
      /usr/bin/curl --noproxy '*' --connect-timeout 1 --max-time 3 --fail --silent "$URL" >/dev/null &&
        print "VideoFlow：$URL"
    else
      print "VideoFlow 未加载。"
      exit 3
    fi
    ;;
  *)
    print -u2 "用法：scripts/service.sh start|stop|restart|status"
    exit 2
    ;;
esac

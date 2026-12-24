#!/bin/sh
# Control script for wol-wake-proxy (installed next to wol_proxy.py).
# Usage: wol-proxy {start|stop|restart|status|logs|run|config|list|remove} [name]
# Each proxy is proxies/<name>.conf, which extends default.conf. Config files are
# read by wol_proxy.py as plain KEY=VALUE data, never executed.
# start/stop/restart/status act on every proxy when no name is given.

DIR=$(cd "$(dirname "$0")" && pwd) || exit 1
PROXY_DIR=$DIR/proxies
RUN_DIR=$DIR/run
LOG_DIR=$DIR/logs

if command -v python3 >/dev/null 2>&1; then
    PY=python3
elif command -v python >/dev/null 2>&1; then
    PY=python
else
    echo "wol-proxy: python not found (Termux: pkg install python)" >&2
    exit 1
fi

list_names() {
    for f in "$PROXY_DIR"/*.conf; do
        [ -f "$f" ] || continue
        n=${f##*/}
        printf '%s\n' "${n%.conf}"
    done
}

# Sets NAME/CONF/PID_FILE/LOG_FILE for the proxy called $1.
select_proxy() {
    NAME=$1
    case $NAME in
        ''|*[!A-Za-z0-9_-]*) echo "wol-proxy: invalid proxy name: $NAME" >&2; return 1 ;;
    esac
    CONF=$PROXY_DIR/$NAME.conf
    if [ ! -f "$CONF" ]; then
        echo "wol-proxy: no such proxy: $NAME (known: $(list_names | tr '\n' ' '))" >&2
        return 1
    fi
    PID_FILE=$RUN_DIR/$NAME.pid
    LOG_FILE=$LOG_DIR/$NAME.log
}

# True if the pid in the pid file is alive and is our proxy.
is_running() {
    [ -f "$PID_FILE" ] || return 1
    pid=$(cat "$PID_FILE" 2>/dev/null)
    case $pid in ''|*[!0-9]*) return 1 ;; esac
    kill -0 "$pid" 2>/dev/null || return 1
    if [ -r "/proc/$pid/cmdline" ]; then
        tr '\0' ' ' <"/proc/$pid/cmdline" | grep -q wol_proxy.py || return 1
    fi
    return 0
}

cmd_start() {
    select_proxy "$1" || return 1
    if is_running; then
        echo "$NAME: already running (pid $(cat "$PID_FILE"))"
        return 0
    fi
    mkdir -p "$RUN_DIR" "$LOG_DIR"
    rm -f "$PID_FILE"
    if ! msg=$("$PY" "$DIR/wol_proxy.py" --config "$CONF" --check 2>&1); then
        echo "wol-proxy: $NAME: not starting: $msg" >&2
        echo "wol-proxy: fix $CONF (or re-run the installer) and try again" >&2
        return 1
    fi
    nohup "$PY" "$DIR/wol_proxy.py" --config "$CONF" >>"$LOG_FILE" 2>&1 &
    echo $! >"$PID_FILE"
    sleep 1
    if ! is_running; then
        rm -f "$PID_FILE"
        echo "wol-proxy: $NAME: exited right after start; last log lines:" >&2
        tail -n 15 "$LOG_FILE" >&2
        return 1
    fi
    echo "$NAME: started (pid $(cat "$PID_FILE")); log: $LOG_FILE"
}

cmd_stop() {
    select_proxy "$1" || return 1
    if ! is_running; then
        rm -f "$PID_FILE"
        echo "$NAME: not running"
        return 0
    fi
    pid=$(cat "$PID_FILE")
    kill "$pid" 2>/dev/null
    i=0
    while kill -0 "$pid" 2>/dev/null && [ $i -lt 20 ]; do
        sleep 0.25
        i=$((i + 1))
    done
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null
    fi
    rm -f "$PID_FILE"
    echo "$NAME: stopped"
}

cmd_status() {
    select_proxy "$1" || return 1
    if is_running; then
        echo "$NAME: running (pid $(cat "$PID_FILE"))"
    else
        echo "$NAME: not running"
        return 3
    fi
}

# Stops the proxy, then deletes its config, pid file and log so it is not started again (boot included).
# default.conf and the other proxies are untouched.
cmd_remove() {
    select_proxy "$1" || return 1
    cmd_stop "$NAME" || return 1
    rm -f "$CONF" "$PID_FILE" "$LOG_FILE" || return 1
    echo "$NAME: removed"
}

# for_each ACTION [name]: run ACTION on one proxy or on all of them; fail if any fails.
for_each() {
    action=$1
    if [ -n "${2:-}" ]; then
        "$action" "$2"
        return $?
    fi
    names=$(list_names)
    if [ -z "$names" ]; then
        echo "wol-proxy: no proxies configured in $PROXY_DIR" >&2
        return 1
    fi
    rc=0
    for n in $names; do
        "$action" "$n" || rc=$?
    done
    return $rc
}

# A name is optional only when exactly one proxy exists.
require_one() {
    if [ -n "${1:-}" ]; then
        ONE=$1
        return 0
    fi
    names=$(list_names)
    case $names in
        '') echo "wol-proxy: no proxies configured in $PROXY_DIR" >&2; return 1 ;;
        *"
"*) echo "wol-proxy: several proxies configured; give a name: $(printf '%s' "$names" | tr '\n' ' ')" >&2; return 1 ;;
    esac
    ONE=$names
}

case ${1:-} in
    start) for_each cmd_start "${2:-}" ;;
    stop) for_each cmd_stop "${2:-}" ;;
    restart)
        for_each cmd_stop "${2:-}"
        for_each cmd_start "${2:-}"
        ;;
    status) for_each cmd_status "${2:-}" ;;
    list) list_names ;;
    remove)
        if [ -z "${2:-}" ]; then echo "wol-proxy: remove needs a proxy name" >&2; exit 2; fi
        cmd_remove "$2"
        ;;
    logs)
        require_one "${2:-}" && select_proxy "$ONE" && tail -n "${3:-50}" "$LOG_FILE"
        ;;
    run)
        require_one "${2:-}" && select_proxy "$ONE" && exec "$PY" "$DIR/wol_proxy.py" --config "$CONF"
        ;;
    config)
        require_one "${2:-}" && select_proxy "$ONE" && echo "$CONF"
        ;;
    *)
        echo "usage: $0 {start|stop|restart|status|list} [name] | remove name | {logs|run|config} [name] [lines]" >&2
        exit 2
        ;;
esac

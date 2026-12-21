#!/usr/bin/env bash
# The SAM 3.1 and BLIP-2 services, on localhost. scripts/eval.sh starts them itself.
# Usage: bash scripts/services.sh start|status|stop, or ports sam3|blip2 (of the running replicas)
#   SAM3_REPLICAS (2), BLIP2_REPLICAS (1)   processes per service; every SAM3 replica takes 7-9 GB
#   VLM_PORT0 (12100)   SAM3 replica j listens on VLM_PORT0+j, BLIP-2 replica j on VLM_PORT0+100+j
# `start` starts the replicas that are not running; stop them first after changing the code.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" ""
set -euo pipefail
PORT0=${VLM_PORT0:-12100}
LOGS=$SAFARI_LOGS/vlm.$PORT0
mkdir -p "$LOGS"
declare -A REPLICAS=([sam3]=${SAM3_REPLICAS:-2} [blip2]=${BLIP2_REPLICAS:-1})
declare -A BASE_PORT=([sam3]=$PORT0 [blip2]=$((PORT0 + 100)))
declare -A ENV=([sam3]=sam3 [blip2]=apexnav)
command_of() {
    case $1 in
        sam3) echo "python -m vlm.detector.sam3 --checkpoint $SAFARI_MODELS/sam3.1/sam3.1_multiplex.pt" ;;
        blip2) echo "python -m vlm.itm.blip2itm" ;;
    esac
}

# A replica is named <service>.<j>
port() { echo $((BASE_PORT[${1%.*}] + ${1#*.})); }
pid_file() { echo "$LOGS/$1.pid"; }
# In a container without an init process, a stopped process stays as a zombie (Z)
running() { kill -0 "$1" 2>/dev/null && ! grep -q '^State:.*Z' "/proc/$1/status" 2>/dev/null; }
alive() { [ -f "$(pid_file "$1")" ] && running "$(cat "$(pid_file "$1")")"; }
# Any HTTP answer to GET / will do
ready() { [ "$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:$(port "$1")/")" != 000 ]; }
known() {
    local f
    for f in "$LOGS"/${1:-*}.[0-9]*.pid; do
        [ ! -e "$f" ] || basename "$f" .pid
    done | sort -t. -k1,1 -k2,2n
}
halt() {
    if alive "$1"; then
        kill "$(cat "$(pid_file "$1")")"
        for _ in $(seq 30); do alive "$1" || break; sleep 1; done
        ! alive "$1" || kill -9 "$(cat "$(pid_file "$1")")"
    fi
    rm -f "$(pid_file "$1")"
}
started=()
fail() {   # leave nothing behind that this start began
    echo "$1"
    for s in "${started[@]}"; do halt "$s"; done
    exit 1
}

case ${1:-} in
start)
    wanted=()
    for n in sam3 blip2; do
        for ((j = 0; j < REPLICAS[$n]; j++)); do wanted+=("$n.$j"); done
    done
    for s in "${wanted[@]}"; do
        if alive "$s"; then echo "$s already running: pid $(cat "$(pid_file "$s")")"; continue; fi
        if ready "$s"; then fail "port $(port "$s") of $s is in use by another process"; fi
        (
            set +eu   # activation scripts read unset variables
            cd "$SAFARI_ROOT"
            source scripts/env.sh "${ENV[${s%.*}]}"
            exec setsid $(command_of "${s%.*}") --port "$(port "$s")"
        ) > "$LOGS/$s.log" 2>&1 &
        echo $! > "$(pid_file "$s")"
        started+=("$s")
    done
    for s in "${wanted[@]}"; do
        # BLIP-2 downloads its weights the first time
        for _ in $(seq 1800); do
            ready "$s" && break
            alive "$s" || { tail -n 20 "$LOGS/$s.log"; fail "$s exited, see $LOGS/$s.log"; }
            sleep 1
        done
        ready "$s" || fail "$s not ready after 1800 s, see $LOGS/$s.log"
        echo "$s ready: pid $(cat "$(pid_file "$s")"), port $(port "$s"), log $LOGS/$s.log"
    done
    ;;
status)
    for s in $(known); do
        if alive "$s" && ready "$s"; then echo "$s running: pid $(cat "$(pid_file "$s")"), port $(port "$s")"
        elif alive "$s"; then echo "$s starting: pid $(cat "$(pid_file "$s")")"
        else echo "$s stopped (stale pid file)"; fi
    done
    ;;
stop) for s in $(known); do halt "$s"; echo "$s stopped"; done ;;
ports)
    case ${2:-} in sam3 | blip2) ;; *) echo "usage: $0 ports sam3|blip2"; exit 2 ;; esac
    for s in $(known "$2"); do
        if alive "$s"; then port "$s"; fi
    done
    ;;
*) sed -n 2,7p "${BASH_SOURCE[0]}"; exit 2 ;;
esac

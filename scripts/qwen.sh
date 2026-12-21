#!/usr/bin/env bash
# The Qwen3-VL-8B-Instruct service (vLLM, OpenAI-compatible, on 127.0.0.1).
# Usage: bash scripts/qwen.sh start|status|stop
#   QWEN_PORT (8000)      port; the evaluation reads the same variable
#   QWEN_GPU_MEM (0.25)   share of the GPU's memory for vLLM: about 20 GB are needed
#   VLLM_BATCH_INVARIANT (1)  replies do not depend on what else is in the batch, so parallel
#                         evaluation workers get the replies a single one would; 0 is faster
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" ""
set -euo pipefail
PORT=${QWEN_PORT:-8000}
PID_FILE=$SAFARI_LOGS/qwen.$PORT.pid
LOG=$SAFARI_LOGS/qwen.$PORT.log
mkdir -p "$SAFARI_LOGS"

# In a container without an init process, a stopped process stays as a zombie (Z)
running() { kill -0 "$1" 2>/dev/null && ! grep -q '^State:.*Z' "/proc/$1/status" 2>/dev/null; }
alive() { [ -f "$PID_FILE" ] && running "$(cat "$PID_FILE")"; }
ready() { curl -sf "http://127.0.0.1:$PORT/v1/models" >/dev/null; }
stop() {
    if alive; then
        kill -- -"$(cat "$PID_FILE")"
        for _ in $(seq 60); do alive || break; sleep 1; done
        ! alive || kill -9 -- -"$(cat "$PID_FILE")"
    fi
    rm -f "$PID_FILE"
}

case ${1:-} in
start)
    if alive; then echo "already running: pid $(cat "$PID_FILE")"; exit 0; fi
    if ready; then echo "port $PORT is in use by another process"; exit 1; fi
    (
        set +eu   # activation scripts read unset variables
        source "$SAFARI_ROOT/scripts/env.sh" vllm
        export VLLM_BATCH_INVARIANT=${VLLM_BATCH_INVARIANT:-1}
        # The FlashInfer sampler is compiled on first use and needs nvcc; decoding is greedy
        export VLLM_USE_FLASHINFER_SAMPLER=0
        exec setsid vllm serve "$SAFARI_MODELS/Qwen3-VL-8B-Instruct" \
            --served-model-name qwen3-vl-8b-instruct --host 127.0.0.1 --port "$PORT" \
            --dtype bfloat16 --max-model-len 12288 --max-num-seqs 4 \
            --gpu-memory-utilization "${QWEN_GPU_MEM:-0.25}" \
            --limit-mm-per-prompt '{"image":5,"video":0}'
    ) > "$LOG" 2>&1 &
    echo $! > "$PID_FILE"
    echo "starting (a few minutes), log $LOG"
    for _ in $(seq 900); do
        if ready; then echo "ready: pid $(cat "$PID_FILE"), port $PORT"; exit 0; fi
        alive || { tail -n 20 "$LOG"; echo "vLLM exited, see $LOG"; rm -f "$PID_FILE"; exit 1; }
        sleep 1
    done
    stop
    echo "not ready after 900 s, see $LOG"
    exit 1
    ;;
status)
    if alive && ready; then echo "running: pid $(cat "$PID_FILE"), port $PORT"
    elif alive; then echo "starting: pid $(cat "$PID_FILE"), see $LOG"
    else echo "stopped"; fi
    ;;
stop) stop; echo "stopped" ;;
*) sed -n 2,8p "${BASH_SOURCE[0]}"; exit 2 ;;
esac

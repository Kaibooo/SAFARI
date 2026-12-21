#!/usr/bin/env bash
# Evaluate a list of episodes with parallel workers on one GPU.
# Usage: bash scripts/eval.sh <hm3dv1|hm3dv2|ovon_val_unseen> <episode list> <workers> <run name> [overrides ...]
#   episode list: one <scene>:<index in the scene> per line, # starts a comment (episodes/)
#   overrides:    of the configuration in config/, e.g. safari.mode=off for the baseline
#   VIS=1             also writes a video and the maps of every episode, and SAFARI's snapshots
#   EVAL_RESUME=1     continues a run that was stopped: same arguments, only the episodes left
#   EVAL_PORT0 (11411)  worker i has its ROS master on EVAL_PORT0+i
# Starts the SAM3 and BLIP-2 services if they are not running (scripts/services.sh); Qwen has to
# run already (scripts/qwen.sh) unless safari.mode is off.
# Writes $SAFARI_RUNS/<run name>/: episodes.jsonl (a line per episode), summary.txt, run.txt, and
# the logs and outputs of worker i in w<i>/ (of earlier attempts of a resumed run in attempt<k>/).
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" ""
set -euo pipefail

[ $# -ge 4 ] || { sed -n 2,14p "${BASH_SOURCE[0]}"; exit 2; }
DATASET=$1 LIST=$(realpath "$2") N=$3 NAME=$4
shift 4
PORT0=${EVAL_PORT0:-11411}
SCRIPTS=$SAFARI_ROOT/scripts
PY=$SAFARI_ENVS/apexnav/bin/python
OUT=$SAFARI_RUNS/$NAME
if [ -e "$OUT" ] && [ -z "${EVAL_RESUME:-}" ]; then
    echo "run $NAME exists: $OUT (EVAL_RESUME=1 continues it)"; exit 1
fi
case " $* " in
    *" safari.mode=off "*) ;;
    *) curl -sf "http://127.0.0.1:${QWEN_PORT:-8000}/v1/models" >/dev/null ||
        { echo "Qwen is not running: bash scripts/qwen.sh start"; exit 1; } ;;
esac
# On a port in use, the worker would join the ROS master of another run and disturb it
for ((i = 0; i < N; i++)); do
    if (exec 3<>"/dev/tcp/localhost/$((PORT0 + i))") 2>/dev/null; then
        echo "port $((PORT0 + i)) is in use (another run?): set EVAL_PORT0"; exit 1
    fi
done

bash "$SCRIPTS/services.sh" start
SAM3_PORTS=($(bash "$SCRIPTS/services.sh" ports sam3))
BLIP2_PORTS=($(bash "$SCRIPTS/services.sh" ports blip2))

mkdir -p "$OUT"
sed 's/#.*//' "$LIST" | awk 'NF {print $1}' > "$OUT/list.txt"
if [ -e "$OUT/episodes.txt" ]; then
    cmp -s "$OUT/list.txt" "$OUT/episodes.txt" || { echo "run $NAME was started with another list"; exit 1; }
fi
mv "$OUT/list.txt" "$OUT/episodes.txt"
TOTAL=$(wc -l < "$OUT/episodes.txt")
if compgen -G "$OUT/w*" > /dev/null; then
    k=$( (compgen -G "$OUT/attempt*" || true) | wc -l)
    mkdir "$OUT/attempt$k" && mv "$OUT"/w* "$OUT/attempt$k/"
fi

# The episodes that are not in episodes.jsonl yet
todo() {
    "$PY" - "$OUT/episodes.jsonl" "$OUT/episodes.txt" <<'PY'
import json, os, sys
path = sys.argv[1]
lines = open(path).read().splitlines() if os.path.exists(path) else []
done = {json.loads(line)["episode"] for line in lines if line.strip()}
print("".join(f"{key}\n" for key in open(sys.argv[2]).read().split() if key not in done), end="")
PY
}
todo > "$OUT/todo.txt"
TODO=$(wc -l < "$OUT/todo.txt")
[ "$TODO" -gt 0 ] || { echo "$NAME: all $TOTAL episodes done"; exit 0; }
rm -f "$OUT/summary.txt"
{
    if [ -e "$OUT/run.txt" ]; then
        echo "resume: $(date '+%F %T'), $TODO of $TOTAL episodes left"
    else
        echo "start: $(date '+%F %T')"
    fi
    echo "commit: $(git -C "$SAFARI_ROOT" log -1 --format='%H %s' 2>/dev/null || true)"
    echo "arguments: $DATASET $LIST $N $NAME $*"
} > "$OUT/run.new"
cat "$OUT/run.new" >> "$OUT/run.txt" && rm "$OUT/run.new"

# Map, frontier, object and pose topics, for basic_utils/visualization/render_maps.py
BAG_TOPICS="/grid_map/occupied /grid_map/occupied_inflate /grid_map/value_map /object/clouds
/planning_vis/frontier /habitat/odom /habitat/sensor_pose /habitat/state_seq /ros/expl_state"

# A worker: its own ROS master, planner and Habitat process
worker() {
    set +eu   # activation scripts read unset variables
    local i=$1 W=$OUT/w$1 port=$((PORT0 + $1)) pids=()
    shift
    ros_vars() { export ROS_MASTER_URI=http://localhost:$port ROS_HOME=$W/ros ROS_LOG_DIR=$W/ros; }
    source "$SCRIPTS/env.sh" ros
    ros_vars
    # rosmaster rather than roscore, which gives up after 10 s when many start at once; the
    # planner's roslaunch would start a master of its own if this one did not answer yet
    rosmaster --core -p "$port" > "$W/rosmaster.log" 2>&1 &
    local master=$!
    for _ in $(seq 300); do (exec 3<>"/dev/tcp/localhost/$port") 2>/dev/null && break; sleep 1; done
    source "$SAFARI_ROOT/devel/setup.bash"
    ros_vars
    roslaunch exploration_manager exploration.launch tsp_dir:="$W/tsp" > "$W/planner.log" 2>&1 &
    pids+=($!)
    if [ -n "${VIS:-}" ]; then
        rosbag record -q --lz4 -O "$W/maps.bag" $BAG_TOPICS > "$W/rosbag.log" 2>&1 &
        pids+=($!)
    fi
    (
        source "$SCRIPTS/env.sh" apexnav
        ros_vars
        cd "$SAFARI_ROOT"
        # Of the workspace only the generated messages, which are pure Python
        export PYTHONPATH=$(echo "$SAFARI_ROOT"/devel/lib/python3*/site-packages) CUDA_MODULE_LOADING=LAZY
        export SAM3_PORT=${SAM3_PORTS[i % ${#SAM3_PORTS[@]}]} BLIP2_PORT=${BLIP2_PORTS[i % ${#BLIP2_PORTS[@]}]}
        # The vocabulary goes to the next replica: it is asked together with the target
        export SAM3_VOCABULARY_PORT=${SAM3_PORTS[(i + 1) % ${#SAM3_PORTS[@]}]}
        python habitat_evaluation.py --dataset "$DATASET" episode_list="$W/episodes.txt" \
            video_output_path="$W/out" ${VIS:+need_video=true} "$@"
    ) > "$W/eval.log" 2>&1
    local rc=$?
    for ((k = ${#pids[@]} - 1; k >= 0; k--)); do kill -INT "${pids[k]}" 2>/dev/null; wait "${pids[k]}"; done
    kill -TERM "$master" 2>/dev/null; wait "$master"
    echo "worker $i exit $rc"
    return $rc
}

if command -v nvidia-smi > /dev/null; then
    nvidia-smi --query-gpu=timestamp,memory.used,utilization.gpu --format=csv,noheader,nounits -l 5 >> "$OUT/gpu.csv" &
    GPU_PID=$!
fi
# Ctrl+C reaches the whole group once: the evaluation processes end on SIGINT only
trap 'trap - INT TERM; [ -z "${GPU_PID:-}" ] || kill "$GPU_PID"; kill -INT 0' INT TERM

wpids=()
for ((i = 0; i < N; i++)); do
    mkdir -p "$OUT/w$i/ros" "$OUT/w$i/tsp"
    # Consecutive parts: in a list sorted by scene, a worker changes scenes less often
    awk -v i=$i -v n="$N" -v t="$TODO" 'NR > int(i * t / n) && NR <= int((i + 1) * t / n)' \
        "$OUT/todo.txt" > "$OUT/w$i/episodes.txt"
    [ -s "$OUT/w$i/episodes.txt" ] || continue
    worker "$i" "$@" > "$OUT/w$i/worker.log" 2>&1 &
    wpids+=($!)
done
echo "$NAME: $TODO of $TOTAL episodes on ${#wpids[@]} workers, results and logs in $OUT"

rc=0
for p in "${wpids[@]}"; do wait "$p" || rc=1; done
[ -z "${GPU_PID:-}" ] || kill "$GPU_PID"
cat "$OUT"/w*/out/episodes.jsonl >> "$OUT/episodes.jsonl" 2>/dev/null || true
LEFT=$(todo | wc -l)
cat "$OUT"/w*/worker.log >> "$OUT/run.txt"
if [ "$LEFT" -gt 0 ]; then
    echo "stopped: $(date '+%F %T'), $LEFT of $TOTAL episodes left" >> "$OUT/run.txt"
    echo "$NAME: $LEFT of $TOTAL episodes left, see $OUT/w*/eval.log; EVAL_RESUME=1 with the same arguments continues the run"
    exit 1
fi
echo "end: $(date '+%F %T')" >> "$OUT/run.txt"
rm "$OUT/todo.txt"
"$PY" "$SCRIPTS/summarize.py" "$OUT" | tee "$OUT/summary.txt"
exit $rc

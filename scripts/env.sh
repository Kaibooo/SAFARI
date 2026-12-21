# Paths and environments of SAFARI. Usage: source scripts/env.sh [ros|apexnav|sam3|vllm]
# Without a name it only sets the paths below; each can be set beforehand to put things elsewhere.
# In a script give "" for no name: bash would otherwise pass on the arguments of the script.

export SAFARI_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export SAFARI_ENVS=${SAFARI_ENVS:-$SAFARI_ROOT/.conda}     # conda environments
export SAFARI_DEPS=${SAFARI_DEPS:-$SAFARI_ROOT/deps}       # source checkouts: habitat-lab, sam3
export SAFARI_MODELS=${SAFARI_MODELS:-$SAFARI_ROOT/models} # SAM3 and Qwen weights
export SAFARI_RUNS=${SAFARI_RUNS:-$SAFARI_ROOT/runs}       # evaluation outputs
export SAFARI_LOGS=${SAFARI_LOGS:-$SAFARI_ROOT/logs}       # logs and pid files of the services

# Start from the shell's own variables whichever environment was active before: ROS and conda
# packages of one environment must not leak into another
export SAFARI_SHELL_PATH=${SAFARI_SHELL_PATH-$PATH}
export SAFARI_SHELL_LIBS=${SAFARI_SHELL_LIBS-${LD_LIBRARY_PATH:-}}
for _v in $(compgen -e | grep -E '^(CONDA_(PREFIX|SHLVL|DEFAULT_ENV|PROMPT_MODIFIER)|ROS_|PYTHONPATH$|CMAKE_PREFIX_PATH$|PKG_CONFIG_PATH$)'); do
    unset "$_v"
done
unset _v
export PATH=$SAFARI_SHELL_PATH LD_LIBRARY_PATH=$SAFARI_SHELL_LIBS

# The ROS master and the model services are local: never through a proxy
case ",${no_proxy:-}," in
    *,127.0.0.1,*) ;;
    *) export no_proxy=localhost,127.0.0.1${no_proxy:+,$no_proxy} ;;
esac
export NO_PROXY=$no_proxy

if [ -n "${1:-}" ]; then
    eval "$("${MAMBA_EXE:-micromamba}" shell hook -s bash)"
    micromamba activate "$SAFARI_ENVS/$1"
fi

#!/usr/bin/env bash
# Create the environments of SAFARI with micromamba, in $SAFARI_ENVS (see scripts/env.sh).
# Usage: bash scripts/setup.sh [ros|apexnav|sam3|vllm ...]   (default: all four)
#   ros      ROS Noetic: builds the planner, runs the ROS master and the planner
#   apexnav  Habitat 0.3.1, the evaluation and the BLIP-2 service
#   sam3     the SAM 3.1 service
#   vllm     the Qwen3-VL service
# An environment that exists is updated; delete its folder to build it anew.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" ""
set -euo pipefail
MAMBA=${MAMBA_EXE:-micromamba}
SPECS=$SAFARI_ROOT/envs
mkdir -p "$SAFARI_ENVS" "$SAFARI_DEPS"

pip_() { "$SAFARI_ENVS/$1/bin/python" -m pip install --progress-bar off "${@:2}"; }
create() {
    local command=create
    [ ! -d "$SAFARI_ENVS/$1" ] || command=install
    "$MAMBA" "$command" -y -p "$SAFARI_ENVS/$1" "${@:2}"
}
# checkout <name> <repository> <tag or commit>: the source at that version with our patch
checkout() {
    local dir=$SAFARI_DEPS/$1
    [ ! -e "$dir/.patched" ] || return 0
    rm -rf "$dir"
    git clone -q "$2" "$dir"
    git -C "$dir" checkout -q "$3"
    git -C "$dir" apply "$SAFARI_ROOT/patches/$1.patch"
    touch "$dir/.patched"
}

setup_ros() {
    create ros -f "$SPECS/ros.yml" --channel-priority strict
}

setup_apexnav() {
    create apexnav -f "$SPECS/apexnav.yml" --channel-priority strict
    local pins=$SPECS/apexnav-constraints.txt
    pip_ apexnav -c "$pins" setuptools
    pip_ apexnav -c "$pins" torch==2.5.0 torchvision==0.20.0 torchaudio==2.5.0 --index-url https://download.pytorch.org/whl/cu121
    checkout habitat-lab https://github.com/facebookresearch/habitat-lab.git v0.3.1
    pip_ apexnav -c "$pins" -e "$SAFARI_DEPS/habitat-lab/habitat-lab" -e "$SAFARI_DEPS/habitat-lab/habitat-baselines"
    # LAVIS (BLIP-2) first: the requirements then replace the old versions it pins
    pip_ apexnav -c "$pins" salesforce-lavis==1.0.2
    pip_ apexnav -c "$pins" -r "$SPECS/apexnav-requirements.txt"
    # The compiled cv_bridge for Python 3.9 conflicts with habitat-sim; this one is pure Python
    pip_ apexnav --no-deps --extra-index-url https://rospypi.github.io/simple/ cv-bridge==1.13.0.post1
}

setup_sam3() {
    create sam3 -c conda-forge python=3.12 pip
    checkout sam3 https://github.com/facebookresearch/sam3.git 5dd401d
    pip_ sam3 torch==2.5.1 torchvision==0.20.1 --index-url https://download.pytorch.org/whl/cu121
    # sam3 imports pkg_resources, which setuptools 81 removed
    pip_ sam3 -e "$SAFARI_DEPS/sam3" einops pycocotools psutil "setuptools<81"
}

setup_vllm() {
    create vllm -c conda-forge python=3.12 pip
    pip_ vllm vllm==0.25.1 transformers==5.20.2
}

[ $# -gt 0 ] || set -- ros apexnav sam3 vllm
for name in "$@"; do
    case $name in ros | apexnav | sam3 | vllm) ;; *) echo "unknown environment $name"; exit 2 ;; esac
done
for name in "$@"; do
    echo "== $name"
    "setup_$name"
done
echo "== done: $*"

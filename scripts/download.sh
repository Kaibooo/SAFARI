#!/usr/bin/env bash
# Download the datasets to data/ and the weights to $SAFARI_MODELS. What is there is skipped.
# Usage: bash scripts/download.sh [objectnav|ovon|hm3d|sam3|qwen ...]   (default: all)
#   objectnav  episodes of ObjectNav HM3D-v1 and HM3D-v2 (val)
#   ovon       episodes of HM3D-OVON (val splits)
#   hm3d       HM3D v0.2 val scenes; needs access to HM3D and an API token of my.matterport.com
#              in MATTERPORT_TOKEN_ID and MATTERPORT_TOKEN_SECRET
#   sam3       SAM 3.1; needs access to huggingface.co/facebook/sam3.1 and a login (HF_TOKEN)
#   qwen       Qwen3-VL-8B-Instruct
# BLIP-2 downloads its weights when its service first starts.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" ""
set -euo pipefail
DATA=$SAFARI_ROOT/data
mkdir -p "$DATA" "$SAFARI_MODELS"
TMP=$(mktemp -d "$DATA/download.XXXXXX")
trap 'rm -rf "$TMP"' EXIT

get() { curl -fL --retry 5 --retry-delay 10 -o "$@"; }   # get <file> <url> [curl options]
# hf <repository> <folder> [file ...]
hf() { "$SAFARI_ENVS/vllm/bin/hf" download "$1" "${@:3}" --local-dir "$2"; }

fetch_objectnav() {
    local v dir
    for v in 1 2; do
        dir=$DATA/datasets/objectnav/hm3d/v$v
        [ ! -e "$dir/val/val.json.gz" ] || continue
        get "$TMP/v$v.zip" "https://dl.fbaipublicfiles.com/habitat/data/datasets/objectnav/hm3d/v$v/objectnav_hm3d_v$v.zip"
        python3 -m zipfile -e "$TMP/v$v.zip" "$TMP"
        mkdir -p "$dir"
        mv "$TMP/objectnav_hm3d_v$v/val" "$dir/"
    done
}

fetch_ovon() {
    local dir=$DATA/datasets/ovon/hm3d
    [ ! -e "$dir/val_unseen" ] || return 0
    get "$TMP/ovon.tar.gz" https://huggingface.co/datasets/nyokoyama/hm3d_ovon/resolve/main/hm3d.tar.gz
    tar --no-same-owner --exclude='._*' -xzf "$TMP/ovon.tar.gz" -C "$TMP"
    mkdir -p "$dir"
    mv "$TMP"/hm3d/val_seen "$TMP"/hm3d/val_seen_synonyms "$TMP"/hm3d/val_unseen "$dir/"
}

fetch_hm3d() {
    local dir=$DATA/scene_datasets/hm3d/val
    [ ! -e "$dir" ] || return 0
    : "${MATTERPORT_TOKEN_ID:?}" "${MATTERPORT_TOKEN_SECRET:?}"
    get "$TMP/hm3d.tar" https://api.matterport.com/resources/habitat/hm3d-val-habitat-v0.2.tar \
        --config <(echo "user = \"$MATTERPORT_TOKEN_ID:$MATTERPORT_TOKEN_SECRET\"")
    mkdir "$TMP/val"
    tar --no-same-owner -xf "$TMP/hm3d.tar" -C "$TMP/val"
    mkdir -p "$DATA/scene_datasets/hm3d"
    mv "$TMP/val" "$dir"
    ln -sfn hm3d "$DATA/scene_datasets/hm3d_v0.2"
}

fetch_sam3() { hf facebook/sam3.1 "$SAFARI_MODELS/sam3.1" sam3.1_multiplex.pt; }
fetch_qwen() { hf Qwen/Qwen3-VL-8B-Instruct "$SAFARI_MODELS/Qwen3-VL-8B-Instruct"; }

[ $# -gt 0 ] || set -- objectnav ovon hm3d sam3 qwen
for item in "$@"; do
    case $item in objectnav | ovon | hm3d | sam3 | qwen) ;; *) echo "unknown item $item"; exit 2 ;; esac
done
for item in "$@"; do
    echo "== $item"
    "fetch_$item"
done
echo "== done: $*"

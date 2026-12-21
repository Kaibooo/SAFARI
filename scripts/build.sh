#!/usr/bin/env bash
# Build the planner (a catkin workspace, in build/ and devel/). Usage: bash scripts/build.sh
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" ros
set -euo pipefail
cd "$SAFARI_ROOT"
# The conda compilers pass include folders in these variables, which the packages' own flags
# would half override; without them every package uses its own flags, as on a plain ROS system
CFLAGS= CXXFLAGS= CPPFLAGS= DEBUG_CFLAGS= DEBUG_CXXFLAGS= \
    catkin_make -DPYTHON_EXECUTABLE="$CONDA_PREFIX/bin/python" -j"${JOBS:-$(nproc)}"

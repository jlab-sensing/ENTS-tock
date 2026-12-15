#!/usr/bin/env bash

set -e
set -u
set -o pipefail

bold=$(tput bold)
normal=$(tput sgr0)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
start_dir="${1:-$SCRIPT_DIR}"
start_dir_abs="$(cd "$start_dir" && pwd)"
tock_tools_build="$SCRIPT_DIR/extras/tock/tools/build"

find "$start_dir_abs" -path "$tock_tools_build" -prune -o -type d -name build -prune -exec rm -rf {} +

echo "${bold}All clean.${normal}"

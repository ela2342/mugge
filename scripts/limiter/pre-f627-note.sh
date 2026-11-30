#!/usr/bin/env bash
# pre-f627-note.sh: the F-627 deploy note (read-only, run on the Pi BEFORE
# the reboot into an F-627 generation).
#
# F-627 replaced the shared stereo mains limiter (limiter_mains) with one
# mono limiter per speaker channel (limiter_<node>). GM refuses a filter
# generation whose limiter.json still names the old instances ("these
# filters were published before the per-speaker limiters; publish them
# again"). This script reads the CURRENT generation's limiter.json and
# prints the line the deploy record and the owner summary carry.
#
# usage: pre-f627-note.sh [COEFFS_DIR]   (default /var/lib/mugge/coeffs)
# Prints one line; exit 0. Exit 2 if the current generation is unreadable.
# Writes nothing.

set -euo pipefail

dir=${1:-/var/lib/mugge/coeffs}
gen=$(readlink "$dir/current" 2>/dev/null) || { echo "F-627 note: no current coefficient generation in $dir" >&2; exit 2; }
rec="$dir/$gen/limiter.json"

if [ ! -e "$rec" ]; then
    # The seed (or a pre-F-348 generation): GM uses the shipped record,
    # which the new system generation brings in the new form.
    echo "F-627 note: $gen has no limiter.json (shipped seed): nothing to do."
elif [ ! -r "$rec" ]; then
    echo "F-627 note: $rec is not readable" >&2
    exit 2
elif grep -Eq '"limiter_(mains|sub1|sub2)"' "$rec"; then
    echo "F-627 note: $gen was published before the per-speaker limiters. Apply venue levels will ask you to publish the filters again; one click."
else
    echo "F-627 note: $gen already has the per-speaker limiters: nothing to do."
fi

#!/bin/sh
# The factory's command. Link it somewhere on your PATH as `factory` if you like.
here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
PYTHONPATH="$here" exec python3 -m factory "$@"

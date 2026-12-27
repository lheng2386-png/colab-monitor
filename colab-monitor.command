#!/bin/bash
cd "$(dirname "$0")"
exec /Users/Apple/colabcli/bin/python3.12 "$(dirname "$0")/gui.py" "$@"

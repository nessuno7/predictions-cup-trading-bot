#!/usr/bin/env bash
# Git Bash version of run_bot.bat: run src.main with the python of the conda env "sigtrading".
PY="${USERPROFILE:-$HOME}/miniconda3/envs/sigtrading/python.exe"
[ -x "$PY" ] || PY="$HOME/miniconda3/envs/sigtrading/bin/python"
cd "$(dirname "$0")/.." && exec "$PY" -m src.main "$@"

#!/bin/bash
# Вариант Б: проверка с вашего Mac (российский IP) и публикация в тот же репозиторий.
# Запуск вручную: ./run_local.sh   или по расписанию через launchd/cron.
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
git pull -q --rebase
.venv/bin/python update_iptv.py
git add playlist.m3u report.md state.json
git diff --cached --quiet || { git commit -qm "Local update $(date +'%Y-%m-%d %H:%M')"; git push -q; }

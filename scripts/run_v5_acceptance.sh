#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
test -z "$(git status --porcelain --untracked-files=no)" || { echo TRACKED_FILES_CHANGED; exit 2; }
state="$HOME/zeynal-test-isolated"
mkdir -p "$state"
exec 9>"$state/test-bot.lock"
flock -n 9 || { echo TEST_BOT_ALREADY_RUNNING; exit 2; }
py="$PWD/.venv/bin/python"
if [[ ! -x "$py" ]]; then py="$HOME/zeynal-hybrid-844/.venv/bin/python"; fi
if [[ ! -x "$py" ]]; then echo ISOLATED_PYTHON_NOT_FOUND; exit 2; fi
"$py" -c 'import telegram, aiohttp, numpy, pandas, requests, bs4'
test -f "$HOME/.zeynal-elite-test-token" || { echo TEST_TOKEN_FILE_MISSING; exit 2; }
export ZEYNAL_TEST_BOT_TOKEN="$(cat "$HOME/.zeynal-elite-test-token")"
export ZEYNAL_TEST_BOT_ID="${ZEYNAL_TEST_BOT_ID:-9126277519}"
export ZEYNAL_TEST_BOT_USERNAME="${ZEYNAL_TEST_BOT_USERNAME:-ZeynalEliteTestBot}"
export ZEYNAL_TEST_CHAT_ID="${ZEYNAL_TEST_CHAT_ID:-7032156495}"
export ZEYNAL_RELEASE_SHA="$(git rev-parse HEAD)"
export PYTHONPATH="$PWD" PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
exec "$py" -B -m hybrid_engine.v5_acceptance

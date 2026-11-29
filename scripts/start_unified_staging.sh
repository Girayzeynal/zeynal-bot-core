#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

if [[ "$#" -ne 0 ]]; then
  echo "Kullanım: bash start_unified_staging.sh" >&2
  exit 2
fi

branch=fix/unified-market-runtime-20261129
origin=https://github.com/Girayzeynal/zeynal-bot-core.git
checkout="$HOME/zeynal-unified-staging"
state="$HOME/zeynal-test-isolated"
mkdir -p -- "$state"
exec 8>"$state/unified-staging-bootstrap.lock"
flock -w 30 8

if [[ -L "$checkout" ]]; then
  echo "Test sürümü klasörü bir sembolik bağlantı. Mevcut dosyalar korundu." >&2
  exit 2
fi
if [[ ! -e "$checkout" ]]; then
  git clone --single-branch --no-tags --branch "$branch" "$origin" "$checkout"
fi
if [[ ! -d "$checkout/.git" ]] ||
   [[ "$(git -C "$checkout" config --local --get remote.origin.url)" != "$origin" ||
      "$(git -C "$checkout" branch --show-current)" != "$branch" ]]; then
  echo "Test sürümü klasöründe farklı bir kurulum var. Mevcut dosyalar korundu." >&2
  exit 2
fi
if [[ -n "$(git -C "$checkout" status --porcelain --untracked-files=no)" ]] ||
   ! git -C "$checkout" merge-base --is-ancestor HEAD "refs/remotes/origin/$branch"; then
  echo "Test sürümünde yerel değişiklik var. Mevcut dosyalar korundu; bot başlatılmadı." >&2
  exit 2
fi

if [[ ! -x "$HOME/zeynal-hybrid-844/.venv/bin/python" ]] &&
   [[ ! -x "$checkout/.venv/bin/python" || ! -f "$checkout/.venv/.zeynal-runtime-ready" ]]; then
  python3 -m venv "$checkout/.venv"
  "$checkout/.venv/bin/python" -m pip install -r "$checkout/requirements.txt"
  touch -- "$checkout/.venv/.zeynal-runtime-ready"
fi

exec 8>&-
exec bash "$checkout/scripts/run_isolated_test_bot.sh" --staging

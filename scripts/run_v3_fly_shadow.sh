#!/usr/bin/env bash
# Run on UserLAnd, from the exact checked-out C4-C7 candidate.
# No deploy, new VM, secret in command arguments, or provider requests.
set -euo pipefail
umask 077
test "$#" -ge 4 && test "$#" -le 5
PACKAGE=$1
KEY=$2
MODEL=$3
SIZE=$4
PY="${PY:-$HOME/zeynal-hybrid-844/.venv/bin/python}"
FLY="${FLY:-$HOME/.fly/bin/flyctl}"
APP=zeynal-bot-core
MACHINE=830932f77d2598
ROOT=/data/v3-compact
cd "$(git rev-parse --show-toplevel)"
HEAD=$(git rev-parse HEAD)
test -x "$PY" && test -x "$FLY"
test -z "$(git status --porcelain --untracked-files=no)"
[[ "$MODEL" =~ ^[a-f0-9]{64}$ && "$SIZE" =~ ^[0-9]+$ && "$HEAD" =~ ^[a-f0-9]{40}$ ]]
# Verify local sealed device package before any transfer. Print only public pin.
MANIFEST=$(PYTHONPATH="$PWD" "$PY" -B -c 'import sys; from pathlib import Path; from hybrid_engine.compact_generation_reader import CompactGeneration,read_key; p=Path(sys.argv[1]); r=CompactGeneration(p,key=read_key(sys.argv[2])); ok=r.manifest["model_sha256"]==sys.argv[3] and sum((p/n).stat().st_size for n in ("generation.sqlite","manifest.json"))==int(sys.argv[4]); print(r.manifest_sha256) if ok else sys.exit("LOCAL_EXPECTED_PACKAGE_MISMATCH"); r.close()' "$PACKAGE" "$KEY" "$MODEL" "$SIZE")
[[ "$MANIFEST" =~ ^[a-f0-9]{64}$ ]]
DB_SHA=$(sha256sum "$PACKAGE/generation.sqlite" | cut -d ' ' -f 1)
JSON_SHA=$(sha256sum "$PACKAGE/manifest.json" | cut -d ' ' -f 1)
ROLLBACK="${SHADOW_ROLLBACK:-0}"
[[ "$ROLLBACK" = 0 || ( "$ROLLBACK" = 1 && "$#" = 5 ) ]]
LOCAL=$(mktemp -d "$HOME/zeynal-fly-shadow.XXXXXX")
# Keep the local log; remove only our temporary source archive when finished.
trap 'rm -f -- "$LOCAL/code.tar.gz"' EXIT
mapfile -t FILES < <(git ls-tree -r --name-only "$HEAD" | grep -E '\.py$' | grep -vE '^tests/')
test "${#FILES[@]}" -gt 0
git archive --format=tar.gz "$HEAD" -- "${FILES[@]}" > "$LOCAL/code.tar.gz"
test "$(wc -c < "$LOCAL/code.tar.gz")" -lt 16777216
CODE_SHA=$(sha256sum "$LOCAL/code.tar.gz" | cut -d ' ' -f 1)
# Exact machine selection; fail rather than falling back to any machine.
HELP=$("$FLY" ssh sftp put --help 2>&1)
[[ "$HELP" = *--machine* ]]
ssh_cmd() { "$FLY" ssh console -a "$APP" --machine "$MACHINE" -C "sh -c '$1'"; }
put() { "$FLY" ssh sftp put "$1" "$2" -a "$APP" --machine "$MACHINE"; }
if [ "$#" = 5 ]; then
    SESSION=$5
    [[ "$SESSION" =~ ^zeynal-fly-shadow\.[A-Za-z0-9]+$ ]]
    REMOTE="$ROOT/incoming/$SESSION"
else
    SESSION=$(basename "$LOCAL")
    REMOTE="$ROOT/incoming/$SESSION"
    echo "SHADOW_SESSION=$SESSION"
    ssh_cmd "set -eu; umask 077; test \"\$(printenv FLY_MACHINE_ID)\" = $MACHINE; test \"\$(printenv ZEYNAL_RELEASE_SHA)\" = 177e23527c4d3a4beba8f91323360f033fd56972; grep -q \" /data \" /proc/mounts; test ! -L $ROOT; mkdir -p $ROOT; test ! -L $ROOT/incoming; test ! -L $ROOT/generations; mkdir -p $ROOT/incoming $ROOT/generations; for D in $ROOT $ROOT/incoming $ROOT/generations; do test \"\$(stat -c %a \$D)\" = 700; done; mkdir $REMOTE; mkdir $REMOTE/package"
    put "$PACKAGE/generation.sqlite" "$REMOTE/package/generation.sqlite"
    put "$PACKAGE/manifest.json" "$REMOTE/package/manifest.json"
    put "$LOCAL/code.tar.gz" "$REMOTE/code.tar.gz"
    # Separate authenticated SFTP operation; never echo or embed key bytes.
    put "$KEY" "$REMOTE/key.upload"
    ssh_cmd "set -eu; chmod 600 $REMOTE/key.upload $REMOTE/code.tar.gz; chmod 400 $REMOTE/package/generation.sqlite $REMOTE/package/manifest.json; echo \"$DB_SHA  $REMOTE/package/generation.sqlite\" | sha256sum -c -; echo \"$JSON_SHA  $REMOTE/package/manifest.json\" | sha256sum -c -; echo C4_TRANSFER_SHA_PASS"
fi
echo "SHADOW_SESSION=$SESSION"
echo "LOCAL_EVIDENCE=$LOCAL/fly-shadow.log"
# If even the small stdlib controller cannot safely start, retain incoming
# files for resume. Do not force inference into the measured 21MiB headroom.
REMOTE_COMMAND="set -eu; umask 077; test \"\$(printenv FLY_MACHINE_ID)\" = $MACHINE; test \"\$(printenv ZEYNAL_RELEASE_SHA)\" = 177e23527c4d3a4beba8f91323360f033fd56972; test ! -L $REMOTE; test -f $REMOTE/code.tar.gz; echo \"$CODE_SHA  $REMOTE/code.tar.gz\" | sha256sum -c -; set -- \$(grep \"^MemAvailable:\" /proc/meminfo); if test \"\$2\" -lt 32768; then echo C4_ADMISSION_DEFERRED_MEMORY; grep \"^MemAvailable:\" /proc/meminfo; exit 75; fi; CODE=\$(mktemp -d /tmp/zeynal-shadow.XXXXXX); trap \"rm -rf -- \$CODE\" 0; tar -xzf $REMOTE/code.tar.gz -C \"\$CODE\"; ACTION=shadow; if test -f $REMOTE/key.upload && test -f $REMOTE/package/generation.sqlite; then ACTION=admit-shadow; fi; if test $ROLLBACK = 1; then ACTION=rollback; fi; cd \"\$CODE\"; env PYTHONPATH=\"\$CODE\" PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 python -S -B scripts/v3_fly_shadow.py \"\$ACTION\" --incoming $REMOTE --expected-model $MODEL --expected-size $SIZE --expected-manifest $MANIFEST --expected-current $MANIFEST"
set +e
ssh_cmd "$REMOTE_COMMAND" 2>&1 | tee "$LOCAL/fly-shadow.log"
RC=${PIPESTATUS[0]}
set -e
echo "SHADOW_EXIT=$RC"
echo "SHADOW_SESSION=$SESSION"
echo "LOCAL_EVIDENCE=$LOCAL/fly-shadow.log"
exit "$RC"

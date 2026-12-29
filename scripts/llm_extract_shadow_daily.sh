#!/usr/bin/env bash
# Isolated DeepSeek shadow daily batch.
# Does not write the live service database or touch collector/daemon locks.
set -euo pipefail
umask 077

REPO=${PB_REPO:-/workspace/pitchboard-data-main}
ROOT=${PB_SHADOW_ROOT:-/workspace/pitchboard-llm-shadow}
CFG=${PB_SHADOW_CONFIG:-$HOME/.config/pitchboard/llm_extract.json}
OPS=${PB_SHADOW_OPS:-$HOME/.local/state/pitchboard-llm-shadow}
SERVICE_DB=${PB_SERVICE_DB:-/workspace/pitchboard/data-root/service_db/pitchboard_kg.sqlite3}
# The planner offered ~200 not_extracted URL groups per day (12-18..12-21)
# while a 40 cap left most unread; there is no call or cost cap since
# 2026-11-20, so read the full daily plan up to 200 groups.
LIMIT=${PB_SHADOW_LIMIT:-200}
# Temporary Codex route (owner order 2026-12-29 12:22 KST): while the config routes extraction to
# Codex, bound the daily plan to codex_daily_call_limit (default 50) unless PB_SHADOW_LIMIT is set.
if [ -z "${PB_SHADOW_LIMIT:-}" ]; then
  codex_limit=$(python3 -c 'import json,sys
c=json.load(open(sys.argv[1]))
print(int(c.get("codex_daily_call_limit", 50)) if c.get("extract_provider") == "codex" else "")' "$CFG" 2>/dev/null || true)
  [ -n "$codex_limit" ] && LIMIT=$codex_limit
fi
LOG=${PB_SHADOW_LOG:-$OPS/cron.log}

install -d -m 0700 "$OPS" "$OPS/tmp" "$OPS/pycache"
# Cron already holds $OPS/cron.lock around this script. Do not flock it again.
exec >>"$LOG" 2>&1
echo "$(date -Is) shadow daily start limit=$LIMIT"

export PITCHBOARD_SOCKS5_PROXY="${PITCHBOARD_SOCKS5_PROXY:-socks5h://127.0.0.1:1080}"
export PITCHBOARD_PROXY_TRAFFIC_LOG="${PITCHBOARD_PROXY_TRAFFIC_LOG:-$OPS/proxy_traffic.log}"
export PYTHONPATH=$REPO/src
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPYCACHEPREFIX=$OPS/pycache
export TMPDIR=$OPS/tmp

cd "$REPO"

# Box restores have left the experiment root and its output folders at 0755;
# the runner requires 0700 on each and otherwise stops with unsafe_path
# (2026-12-21 06:15 run). Heal only real directories we own, never symlinks.
for dir in "$ROOT" "$ROOT/data" "$ROOT/data/shadow" "$ROOT/data/shadow/source_text"; do
  if [ -d "$dir" ] && [ ! -L "$dir" ] && [ -O "$dir" ]; then
    chmod 0700 "$dir"
  fi
done

if ! python3 -m pbdata.collect.egress wait; then
  echo "$(date -Is) socks5 proxy unavailable; skipping shadow run"
  exit 0
fi

GAPS=$OPS/gaps.json
if ! python3 -B "$REPO/scripts/llm_extract_shadow_export.py" \
    --service-db "$SERVICE_DB" --output "$GAPS" --tmp-dir "$OPS/tmp"; then
  echo "$(date -Is) gap export failed; stopping"
  exit 1
fi

set +e
python3 -B "$REPO/scripts/llm_extract_shadow_batch.py" \
  --config "$CFG" \
  --shadow-root "$ROOT" \
  --gaps-json "$GAPS" \
  --limit "$LIMIT"
status=$?
set -e
echo "$(date -Is) shadow daily end status=$status"
exit "$status"

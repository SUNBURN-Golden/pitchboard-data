#!/usr/bin/env bash
# Usage: run_stage.sh <stage> <logfile> <prompt>
# Tries each runner in config/dev_lanes.json[<stage>] in order until one succeeds. Secrets never logged.
set -uo pipefail
HERE="$(cd "$(dirname "$0")/../.." && pwd)"
[ -f "$HOME/.config/pitchboard/env" ] && . "$HOME/.config/pitchboard/env"   # cron: DEEPSEEK_API_KEY (chmod 600)
stage="$1"; log="$2"; prompt="$3"
LANES_JSON="${PB_DEV_LANES:-$HERE/config/dev_lanes.json}"
mapfile -t lanes < <(python3 -c 'import json,sys;print("\n".join(json.load(open(sys.argv[1]))[sys.argv[2]]))' "$LANES_JSON" "$stage") || exit 2
: > "$log"
run_one() {
  local kind="${1%%:*}" model="${1#*:}"
  case "$kind" in
    # Codex dev lane (temporary, owner order 2026-12-29 12:22 KST): gpt-6.3-astra at medium (owner order 2026-12-30 11:02 KST). Coding stages need
    # tools, so this keeps the former dev runner's sandbox bypass; API secrets are stripped from its environment.
    codex)    local codex_bin="${PB_CODEX_BIN:-/home/box/.local/bin/codex}"
              [ -x "$codex_bin" ] || { echo "codex binary missing"; return 77; }
              printf "%s\n" "$prompt" | env -u DEEPSEEK_API_KEY -u ZAI_API_KEY -u ZAI_CODING_PLAN_API_KEY \
                -u GH_TOKEN -u GITHUB_TOKEN -u OPENAI_API_KEY -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN \
                PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH" \
                "$codex_bin" exec --dangerously-bypass-approvals-and-sandbox -m "$model" \
                -c model_reasoning_effort='"medium"' - ;;
    deepseek) [ -n "${DEEPSEEK_API_KEY:-}" ] || { echo "DEEPSEEK_API_KEY not set"; return 77; }
              mkdir -p "$HOME/.claude-deepseek"
              printf "%s\n" "$prompt" | env -u CLAUDE_CONFIG_DIR CLAUDE_CONFIG_DIR="$HOME/.claude-deepseek" \
                ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic ANTHROPIC_AUTH_TOKEN="$DEEPSEEK_API_KEY" \
                ANTHROPIC_MODEL="$model" ANTHROPIC_SMALL_FAST_MODEL="$model" ANTHROPIC_DEFAULT_HAIKU_MODEL="$model" API_TIMEOUT_MS=600000 \
                claude -p --dangerously-skip-permissions --model "$model" ;;
    qwen)     local qwen_env="${QWEN_ENV:-/workspace/qwen_env.sh}"
              [ -f "$qwen_env" ] || { echo "qwen env missing"; return 77; }
              (
                set +u
                # shellcheck disable=SC1090
                . "$qwen_env"
                printf "%s\n" "$prompt" | env \
                  ANTHROPIC_MODEL="$model" \
                  ANTHROPIC_DEFAULT_OPUS_MODEL="$model" \
                  ANTHROPIC_DEFAULT_SONNET_MODEL="$model" \
                  ANTHROPIC_DEFAULT_HAIKU_MODEL="$model" \
                  ANTHROPIC_SMALL_FAST_MODEL="$model" \
                  API_TIMEOUT_MS=600000 \
                  claude -p --dangerously-skip-permissions --model "$model"
              ) ;;
    glm)      local zai_key="${ZAI_CODING_PLAN_API_KEY:-${ZAI_API_KEY:-}}"
              [ -n "$zai_key" ] || { echo "ZAI_CODING_PLAN_API_KEY/ZAI_API_KEY not set"; return 77; }
              local glm_model="$model"
              if [ "$glm_model" = "glm" ] || [ -z "$glm_model" ]; then
                glm_model="${ZAI_GLM_MODEL:-glm-5.3}"
              fi
              local glm_fast="${ZAI_GLM_FAST_MODEL:-glm-5.3-flash}"
              mkdir -p "$HOME/.claude-glm"
              printf "%s\n" "$prompt" | env -u CLAUDE_CONFIG_DIR CLAUDE_CONFIG_DIR="$HOME/.claude-glm" \
                ANTHROPIC_BASE_URL="${ZAI_ANTHROPIC_BASE_URL:-https://api.z.ai/api/anthropic}" \
                ANTHROPIC_AUTH_TOKEN="$zai_key" \
                ANTHROPIC_MODEL="$glm_model" \
                ANTHROPIC_DEFAULT_OPUS_MODEL="$glm_model" \
                ANTHROPIC_DEFAULT_SONNET_MODEL="$glm_model" \
                ANTHROPIC_DEFAULT_HAIKU_MODEL="$glm_fast" \
                ANTHROPIC_SMALL_FAST_MODEL="$glm_fast" \
                API_TIMEOUT_MS=600000 \
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
                claude -p --dangerously-skip-permissions --model "$glm_model" --effort xhigh ;;
    devin|swe2) local pf; pf="$(mktemp)"; printf "%s\n" "$prompt" > "$pf"
              devin -p --prompt-file "$pf" --model "$model" --permission-mode dangerous --respect-workspace-trust false; local rc=$?; rm -f "$pf"; return $rc ;;
    *) echo "unknown runner $1"; return 2 ;;
  esac
}
redact_log() {
  python3 -c '
import os, pathlib, sys
log = pathlib.Path(sys.argv[1])
if not log.is_file():
    raise SystemExit(0)
text = log.read_text(errors="replace")
secrets = [
    os.environ.get("DEEPSEEK_API_KEY", ""),
    os.environ.get("ZAI_CODING_PLAN_API_KEY", ""),
    os.environ.get("ZAI_API_KEY", ""),
]
key_path = pathlib.Path("/home/box/.qwen/token_plan_key")
if key_path.is_file():
    secrets.append(key_path.read_text().strip())
for secret in secrets:
    if secret:
        text = text.replace(secret, "***")
log.write_text(text)
' "$log"
}
for lane in "${lanes[@]}"; do
  echo "[$(date -Is)] $stage -> $lane" >> "$log"
  run_one "$lane" >> "$log" 2>&1
  rc=$?
  if [ "$rc" -eq 0 ]; then echo "[$(date -Is)] $stage OK via $lane" >> "$log"; redact_log; exit 0; fi
  echo "[fallback] $lane failed (rc=$rc)" >> "$log"
done
redact_log
exit 1

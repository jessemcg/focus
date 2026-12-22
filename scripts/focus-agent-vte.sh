#!/usr/bin/env bash
set -euo pipefail

prompt_file="${FOCUS_AGENT_PROMPT_FILE:-}"
case_root="${FOCUS_AGENT_CASE_ROOT:-$PWD}"
pi_project_dir="${FOCUS_PI_PROJECT_DIR:-}"
pi_settings_file="${FOCUS_PI_SETTINGS_FILE:-$pi_project_dir/settings.json}"
answer_artifact="${FOCUS_AGENT_ANSWER_ARTIFACT:-}"
run_id="${FOCUS_AGENT_RUN_ID:-}"
runtime_dir="${FOCUS_AGENT_RUNTIME_DIR:-}"
answer_protocol="${FOCUS_AGENT_ANSWER_PROTOCOL:-}"
agent_argc="${FOCUS_AGENT_COMMAND_ARGC:-0}"
cache_root="${XDG_CACHE_HOME:-${HOME:-}/.cache}"
workspace="${FOCUS_AGENT_WORKSPACE:-}"
agent_command=()

cleanup() {
  if [[ -n "$workspace" ]]; then rm -rf -- "$workspace"; fi
  if [[ -n "$prompt_file" ]]; then rm -f -- "$prompt_file"; fi
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 129' HUP

if [[ "$agent_argc" =~ ^[0-9]+$ ]] && (( agent_argc > 0 )); then
  for ((i = 0; i < agent_argc; i++)); do
    var_name="FOCUS_AGENT_COMMAND_ARG_${i}"
    agent_command+=("${!var_name:-}")
  done
else
  agent_command=(pi)
fi

if [[ -z "$cache_root" ]]; then
  printf 'Focus Agent cache directory unavailable: set HOME or XDG_CACHE_HOME.\n' >&2
  exit 2
fi

workspace_parent="$cache_root/focus-agent-workspaces"
mkdir -p "$workspace_parent"
if [[ -n "$workspace" ]]; then
  mkdir -p "$workspace"
else
  workspace="$(mktemp -d "$workspace_parent/workspace.XXXXXX")"
fi

if [[ -z "$prompt_file" || ! -f "$prompt_file" ]]; then
  printf 'Focus Agent prompt file not found: %s\n' "$prompt_file" >&2
  exit 2
fi

if [[ ! -d "$case_root" ]]; then
  printf 'Focus Agent case root not found: %s\n' "$case_root" >&2
  exit 2
fi

if [[ -z "$pi_project_dir" ]]; then
  printf 'Focus PI project resources are unavailable.\n' >&2
  exit 2
fi

if [[ ! -s "$pi_project_dir/SYSTEM.md" ]]; then
  printf 'Focus PI system prompt not found or empty: %s\n' \
    "$pi_project_dir/SYSTEM.md" >&2
  exit 2
fi

if [[ ! -f "$pi_project_dir/skills/focus-answer-record-questions/SKILL.md" ]]; then
  printf 'Focus PI record-question skill not found: %s\n' \
    "$pi_project_dir/skills/focus-answer-record-questions/SKILL.md" >&2
  exit 2
fi

if [[ ! -s "$pi_project_dir/extensions/focus-record-agent.ts" ]]; then
  printf 'Focus record extension not found or empty: %s\n' \
    "$pi_project_dir/extensions/focus-record-agent.ts" >&2
  exit 2
fi

if [[ -z "$answer_artifact" || -z "$run_id" || -z "$runtime_dir" || ! -f "$answer_protocol" ]]; then
  printf 'Focus answer protocol resources are unavailable.\n' >&2
  exit 2
fi

if [[ ! "$answer_artifact" = "$runtime_dir"/* ]]; then
  printf 'Focus answer artifact must be under the Focus runtime directory.\n' >&2
  exit 2
fi

if [[ -z "${agent_command[0]:-}" ]] || ! command -v "${agent_command[0]}" >/dev/null 2>&1; then
  printf 'Focus Agent executable not found: %s\n' "${agent_command[0]:-}" >&2
  exit 127
fi

mkdir -p "$workspace/tmp"
mkdir -p "$workspace/.pi"
# Stage only application-owned resources, never developer .pi discovery content.
mkdir -p "$workspace/.pi/extensions" "$workspace/.pi/skills/focus-answer-record-questions"
# Stdlib-only guarded read; only mandatory skill expansion is workspace-owned.
/usr/bin/python3 "$(dirname -- "${BASH_SOURCE[0]}")/stage-pi-settings.py" \
  "$pi_settings_file" "$workspace/.pi/settings.json"
cp "$pi_project_dir/SYSTEM.md" "$workspace/.pi/SYSTEM.md"
cp "$pi_project_dir/skills/focus-answer-record-questions/SKILL.md" "$workspace/.pi/skills/focus-answer-record-questions/SKILL.md"
cp "$pi_project_dir/extensions/focus-record-agent.ts" "$workspace/.pi/extensions/"
if [[ -f "$pi_project_dir/extensions/focus-followup-bridge.ts" ]]; then
  cp "$pi_project_dir/extensions/focus-followup-bridge.ts" "$workspace/.pi/extensions/"
fi
metrics_args=()
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
export PI_RUN_METRICS_ROOT="${PI_RUN_METRICS_ROOT:-$project_root/.run-metrics/runs}"
# NUL-delimited metadata only; never eval shell text or pass prompt content.
metrics_values=()
helper="$project_root/../PiRunMetrics/launch_adapter.py"
if [[ "${PI_RUN_METRICS_ENABLED:-1}" != 0 && -r "$helper" && -x /usr/bin/python3 ]]; then
  mapfile -d '' -t metrics_values < <(/usr/bin/python3 "$helper" --shell \
    --project "$project_root" --app focus --workflow record_question -- "${agent_command[@]}")
fi
if (( ${#metrics_values[@]} )); then
  [[ -z "${metrics_values[0]}" ]] || metrics_args=(--extension "${metrics_values[0]}")
  for entry in "${metrics_values[@]:1}"; do export "$entry"; done
else
  unset PI_RUN_METRICS_APP PI_RUN_METRICS_WORKFLOW PI_RUN_METRICS_REVISION PI_RUN_METRICS_DIRTY PI_RUN_METRICS_PI_VERSION PI_RUN_METRICS_BUILD_PROVENANCE PI_RUN_METRICS_LAUNCH_CONFIGURATION
  if [[ "${PI_RUN_METRICS_ENABLED:-1}" != 0 ]]; then
    printf 'Pi run metrics: collection incomplete or unavailable.\n' >&2
  fi
fi
cd "$workspace"
export TMPDIR="$workspace/tmp"
followup_args=()
if [[ -f "$workspace/.pi/extensions/focus-followup-bridge.ts" ]]; then
  followup_args=(--extension "$workspace/.pi/extensions/focus-followup-bridge.ts")
fi
model_args=()
if [[ -n "${FOCUS_SKILL_PROVIDER:-}" && -n "${FOCUS_SKILL_MODEL:-}" ]]; then
  model_args=(--provider "$FOCUS_SKILL_PROVIDER" --model "$FOCUS_SKILL_MODEL")
  if [[ -n "${FOCUS_SKILL_EFFORT:-}" ]]; then
    model_args+=(--thinking "$FOCUS_SKILL_EFFORT")
  fi
fi
prompt="$(cat "$prompt_file")"
"${agent_command[@]}" \
  "${model_args[@]}" \
  --approve \
  --no-session \
  --no-extensions \
  "${metrics_args[@]}" \
  --extension "$workspace/.pi/extensions/focus-record-agent.ts" \
  "${followup_args[@]}" \
  --no-skills \
  --no-prompt-templates \
  --no-themes \
  --use-theme light/dark \
  --no-context-files \
  --no-mcp \
  --system-prompt "$workspace/.pi/SYSTEM.md" \
  --skill "$workspace/.pi/skills/focus-answer-record-questions/SKILL.md" \
  --tools read,focus_record,submit_focus_answer \
  "$prompt"

set -eu
cd "$HOME/Projects/codex-opencode-worker"
mkdir -p "$HOME/.agents/skills"
target="$HOME/.agents/skills/opencode-worker"
if [ ! -e "$target" ]; then ln -s "$PWD/skills/opencode-worker" "$target"; fi
test "$(readlink "$target")" = "$PWD/skills/opencode-worker"
if ! codex mcp get opencode-worker >/dev/null 2>&1; then
 codex mcp add opencode-worker -- "$(command -v python3)" -B "$PWD/scripts/worker.py"
fi
codex mcp get opencode-worker

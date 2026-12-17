#!/bin/bash
# Put Claude Code into the JupyterLab runtime of one environment. Run on the server itself, as the account that owns
# ~/gpuhub/runtime, after deploy/setup-env.sh; run again to update sessions to that account's current Claude Code.
#   bash setup-claude.sh <env> <folder with the labextension> [runtime base]
# Sessions mount the runtime read-only, so users can't change it. The login never goes here: see claude_dir() in app.py.
set -euo pipefail
ENV_NAME="${1:?env name}"; EXT="${2:?labextension folder}"; RT="${3:-$HOME/gpuhub/runtime}/$ENV_NAME"
SRC="$(readlink -f "$HOME/.local/bin/claude")"
[ -x "$SRC" ] && [ -d "$RT/venv" ] || { echo "Claude Code or the runtime is missing"; exit 1; }
mkdir -p "$RT/claude" "$RT/bin" "$RT/venv/share/jupyter/labextensions/gpuhub-claude"
cp "$SRC" "$RT/claude/claude.new" && chmod 755 "$RT/claude/claude.new" && mv -f "$RT/claude/claude.new" "$RT/claude/claude"   # a copy: auto-updates delete old versions
cp -r "$EXT/." "$RT/venv/share/jupyter/labextensions/gpuhub-claude/"
cat > "$RT/bin/claude.new" <<'W'
#!/bin/bash
if [ ! -w /claude ]; then
  echo "Claude Code isn't set up in this session. In GPU Hub, stop the session and resume it, then try again." >&2; exit 1
fi
export CLAUDE_CONFIG_DIR=/claude DISABLE_AUTOUPDATER=1
exec /opt/gpuhub/claude/claude "$@"
W
chmod 755 "$RT/bin/claude.new"; mv -f "$RT/bin/claude.new" "$RT/bin/claude"
"$RT/claude/claude" --version

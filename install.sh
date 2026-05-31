#!/usr/bin/env bash
# schatztruhe install — symlink the CLI + wire up the bashrc hook.
# Idempotent: safe to re-run.
set -e

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
BIN_TARGET="${HOME}/.local/bin/schatz"
# Wrap in `{ ... }` so `set +a` always runs even if the source fails — otherwise
# `set -a` would leak into the rest of the shell, exporting every later var.
HOOK_LINE='[ -f ~/.schatztruhe/env ] && { set -a; . ~/.schatztruhe/env; set +a; }'
HOOK_MARKER='# schatztruhe — load central key store'

mkdir -p "$(dirname "$BIN_TARGET")"

# 1. Symlink the CLI.
if [ -L "$BIN_TARGET" ] && [ "$(readlink "$BIN_TARGET")" = "$REPO/bin/schatz" ]; then
    echo "✓ $BIN_TARGET already points at this repo"
elif [ -e "$BIN_TARGET" ]; then
    echo "✗ $BIN_TARGET exists and isn't our symlink — refusing to overwrite"
    echo "  remove it manually if you want install.sh to replace it"
    exit 1
else
    ln -s "$REPO/bin/schatz" "$BIN_TARGET"
    echo "✓ symlinked $BIN_TARGET → $REPO/bin/schatz"
fi

# 2. Append the bashrc hook if not already there.
add_hook() {
    local rc="$1"
    [ -f "$rc" ] || return 0
    if grep -qF "$HOOK_MARKER" "$rc"; then
        echo "✓ hook already in $rc"
        return 0
    fi
    {
        echo ""
        echo "$HOOK_MARKER"
        echo "$HOOK_LINE"
    } >> "$rc"
    echo "✓ appended hook to $rc"
}

add_hook "$HOME/.bashrc"
add_hook "$HOME/.zshrc"

# 3. Create the root dir with safe perms.
mkdir -p "$HOME/.schatztruhe"
chmod 700 "$HOME/.schatztruhe"
echo "✓ ~/.schatztruhe ready (0700)"

echo ""
echo "Done. Next:"
echo "  schatz import                 # dry-run sweep of existing keys"
echo "  schatz import --commit        # actually apply"
echo "  schatz list"
echo ""
echo "Either open a new shell or run:"
echo "  $HOOK_LINE"
echo "to load existing keys into the current session."

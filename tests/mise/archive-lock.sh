#!/bin/sh
set -eu
cd "$(dirname "$0")/../.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp/home"
unset XDG_CONFIG_HOME MISE_GLOBAL_CONFIG_FILE MISE_CONFIG_DIR MISE_LOCKED
mkdir -p "$tmp/src/.chezmoiscripts" "$HOME/.config/mise"
cp -f .chezmoiscripts/run_once_before_00-archive-mise-lock.* "$tmp/src/.chezmoiscripts/"
touch "$tmp/config.toml"
apply_archive() {
    chezmoi --no-tty --source "$tmp/src" --destination "$HOME" --config "$tmp/config.toml" \
        --persistent-state "$tmp/$1.boltdb" apply
}
lock="$HOME/.config/mise/mise.lock"
echo original > "$lock"
MISE_LOCKED=1 apply_archive strict
test -f "$lock"
apply_archive first
test ! -e "$lock"
test "$(cat "$lock.bak")" = original
echo recreated > "$lock"
apply_archive fresh
test "$(cat "$lock.bak")" = original
test "$(cat "$lock")" = recreated
mv -f "$lock.bak" "$tmp/saved"
apply_archive first
test -f "$lock"
mv -f "$lock" "$tmp/target"
ln -s "$tmp/target" "$lock"
apply_archive linked
test -L "$lock"
test ! -e "$lock.bak"

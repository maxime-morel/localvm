#!/bin/bash
# Install localvm from this checkout: a symlink on PATH and a bash completion stub.
#
#   ./install.sh               install, or repair an existing install (idempotent)
#   ./install.sh --uninstall   remove only what this script installed
#
# The symlink keeps the command on this checkout's code, so there is nothing to
# rebuild after an edit. The completion stub regenerates from the live command.
# BIN_DIR, XDG_DATA_HOME and BASH_COMPLETION_USER_DIR override the locations.
#
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
set -euo pipefail

checkout=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source_bin="$checkout/bin/localvm"
bin_dir=${BIN_DIR:-$HOME/.local/bin}
link="$bin_dir/localvm"
completion_dir="${BASH_COMPLETION_USER_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/bash-completion}/completions"
stub="$completion_dir/localvm"
stub_text=$(printf 'source <(%q completion bash)\n' "$link")

fail() { printf 'install.sh: %s\n' "$*" >&2; exit 2; }

[[ -x $source_bin ]] || fail "$source_bin not found; run this script from the checkout"

uninstall() {
    if [[ -L $link && $(readlink -- "$link") == "$source_bin" ]]; then
        rm -- "$link"
        echo "removed $link"
    elif [[ -e $link || -L $link ]]; then
        echo "kept    $link (not a link to this checkout)"
    fi
    if [[ -f $stub && $(<"$stub") == "$stub_text" ]]; then
        rm -- "$stub"
        echo "removed $stub"
    elif [[ -e $stub ]]; then
        echo "kept    $stub (not written by this script)"
    fi
}

install() {
    mkdir -p -- "$bin_dir" "$completion_dir"
    if [[ -e $link && ! -L $link ]]; then
        fail "$link exists and is not a symlink; move it away first"
    fi
    ln -sfn -- "$source_bin" "$link"
    echo "linked  $link -> $source_bin"
    if [[ -e $stub && $(<"$stub") != "$stub_text" ]]; then
        fail "$stub exists with other content; move it away first"
    fi
    printf '%s\n' "$stub_text" > "$stub"
    echo "bash    $stub (regenerated from the command in every new shell)"
    case ":$PATH:" in
        *":$bin_dir:"*) ;;
        *) echo "note:   $bin_dir is not on PATH; add: export PATH=\"$bin_dir:\$PATH\"";;
    esac
    echo "done. Next, from your project: localvm init"
}

case "${1:-}" in
    '') [[ $# -eq 0 ]] || fail 'usage: ./install.sh [--uninstall]'; install;;
    --uninstall) [[ $# -eq 1 ]] || fail 'usage: ./install.sh [--uninstall]'; uninstall;;
    *) fail 'usage: ./install.sh [--uninstall]';;
esac

#!/bin/bash
# Copy the demo app into a NEW Git repository, write its localvm configuration, then add
# what the demo needs to it: its guest port, the Docker Hub destinations and the adapter.
#   examples/init-demo.sh DEST [--namespace NS] [--mode snapshot|clone]
#
# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
set -euo pipefail
umask 077
checkout=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
usage='usage: examples/init-demo.sh /absolute/path/for/the/demo-repo [--namespace NS] [--mode snapshot|clone]'
dest=${1:?$usage}
shift
[[ $dest == /* ]] || { echo "refused: give an absolute path; $usage" >&2; exit 2; }
[[ ! -e $dest ]] || { echo "refused: $dest already exists; choose a new path" >&2; exit 2; }
mkdir -p -- "$dest"
cp -R -- "$checkout/examples/demo-app/." "$dest/"
git -C "$dest" -c init.templateDir= init -q -b main
git -C "$dest" add --all
git -C "$dest" -c user.name='Demo' -c user.email='demo@example.invalid' -c commit.gpgsign=false \
    commit -q -m 'Demo app for localvm'
echo "demo repository: $dest ($(git -C "$dest" rev-parse --short HEAD))"
cd -- "$dest"
"$checkout/bin/localvm" init "$@"
config=$("$checkout/bin/localvm" config | sed -n 's/^config: *//p')
python3 -I - "$config" "$checkout/examples/demo-config.json" <<'PY'
import json
from pathlib import Path
import sys

path, fragment = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text())
data = json.loads(path.read_text())
data['ports']['guest'] = fragment['ports']['guest']
data.update(network=fragment['network'], adapter=fragment['adapter'])
temporary = path.with_name(path.name + '.tmp')
temporary.write_text(json.dumps(data, indent=2) + '\n')
temporary.replace(path)
PY
"$checkout/bin/localvm" config >/dev/null
echo "added the demo's guest port (9010), network and adapter to $config"

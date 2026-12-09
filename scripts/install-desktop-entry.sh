#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
template="${script_dir}/kobra-s1-osd.desktop"
install_mode="menu"
if [[ "${1:-}" == "--autostart" ]]; then
    install_mode="autostart"
elif [[ -n "${1:-}" ]]; then
    printf 'Usage: %s [--autostart]\n' "$0" >&2
    exit 2
fi
launcher="${script_dir}/.venv/bin/kobra-osd"
if [[ ! -x "${launcher}" ]]; then
    launcher="$(command -v kobra-osd || true)"
fi
if [[ -z "${launcher}" || ! -x "${launcher}" ]]; then
    printf 'Install the application first (editable venv or system package).\n' >&2
    exit 1
fi

if [[ "${install_mode}" == "autostart" ]]; then
    destination="${XDG_CONFIG_HOME:-${HOME}/.config}/autostart/kobra-s1-osd.desktop"
else
    destination="${XDG_DATA_HOME:-${HOME}/.local/share}/applications/kobra-s1-osd.desktop"
fi

python3 - "${template}" "${launcher}" "${destination}" <<'PY'
from pathlib import Path
import sys

template, executable, destination = map(Path, sys.argv[1:])
destination.parent.mkdir(parents=True, exist_ok=True)
exec_value = str(executable).replace("\\", "\\\\").replace('"', '\\"')
contents = template.read_text(encoding="utf-8").replace("Exec=kobra-osd", f'Exec="{exec_value}"')
temporary = destination.with_suffix(".desktop.tmp")
temporary.write_text(contents, encoding="utf-8")
temporary.chmod(0o644)
temporary.replace(destination)
print(f"Installed {destination}")
PY

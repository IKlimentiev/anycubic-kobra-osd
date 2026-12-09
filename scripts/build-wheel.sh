#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd -- "${script_dir}/.." && pwd)"
python_path="${PYTHON_BIN:-${repo_dir}/.venv/bin/python}"

if [[ ! -x "${python_path}" ]]; then
    python_path="${PYTHON_BIN:-python3}"
fi

# setuptools reuses build/lib between invocations. Remove only generated
# project-local artifacts so a previous dirty build cannot enter the wheel.
rm -rf "${repo_dir}/build" "${repo_dir}/dist" "${repo_dir}/kobra_s1_osd.egg-info"
exec "${python_path}" -m build --wheel --no-isolation "$@"

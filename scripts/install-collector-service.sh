#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd -- "${script_dir}/.." && pwd)"
template_path="${repo_dir}/kobra-osd-collector.service.example"
collector_path="${repo_dir}/.venv/bin/kobra-osd-collector"
config_root="${XDG_CONFIG_HOME:-${HOME}/.config}"
service_dir="${config_root}/systemd/user"
service_path="${service_dir}/kobra-osd-collector.service"

if [[ ! -f "${template_path}" ]]; then
    printf 'Service template not found: %s\n' "${template_path}" >&2
    exit 1
fi
if [[ ! -x "${collector_path}" ]]; then
    printf 'Collector entry point not found or not executable: %s\n' "${collector_path}" >&2
    printf 'Install the project first with: .venv/bin/pip install -e .\n' >&2
    exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
    printf 'systemctl is required for user-service installation\n' >&2
    exit 1
fi

mkdir -p "${service_dir}"
escaped_repo_dir="$(printf '%s' "${repo_dir}" | sed 's/[&|]/\\&/g')"
sed "s|%h/kobra-s1-osd|${escaped_repo_dir}|g" "${template_path}" >"${service_path}"
chmod 0644 "${service_path}"

systemctl --user daemon-reload
systemctl --user enable --now kobra-osd-collector.service
printf 'Installed and started %s\n' "${service_path}"

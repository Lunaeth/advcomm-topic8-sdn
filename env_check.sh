#!/usr/bin/env bash
# Verify Ubuntu, Mininet, Open vSwitch, tc/netem, iperf3, Python, and OS-Ken versions.
# Usage: bash env_check.sh [--save]

set -euo pipefail

SAVE_LOG=false
if [[ "${1:-}" == "--save" ]]; then
  SAVE_LOG=true
fi

run_checks() {
  echo "=== MITS 5200G Group 5 · Topic 8 Environment Check ==="
  echo "Timestamp : $(date -Iseconds)"
  echo "Hostname  : $(hostname)"
  echo "OS        : $(grep -E '^PRETTY_NAME=' /etc/os-release | cut -d= -f2- | tr -d '"')"
  echo "Kernel    : $(uname -r)"
  echo "Locale    : ${LANG:-unset}"
  echo "Timezone  : $(timedatectl show -p Timezone --value 2>/dev/null || echo unknown)"
  echo

  echo "--- Core Networking Packages ---"
  ovs-vsctl --version | head -n 1
  systemctl is-active openvswitch-switch | sed 's/^/openvswitch-switch service: /'
  mn --version | sed 's/^/Mininet: /'
  tc -V
  iperf3 --version | head -n 1
  tcpdump --version 2>&1 | head -n 1
  echo

  echo "--- Kernel netem Module Check ---"
  # The link-change experiments need kernel queue emulation even when Mininet and tc are already installed.
  if sudo modprobe sch_netem 2>/dev/null; then
    echo "sch_netem : OK"
  else
    echo "sch_netem : MISSING (install linux-modules-extra-$(uname -r))"
    exit 1
  fi
  echo

  echo "--- Python & OS-Ken ---"
  which python3
  python3 --version
  if command -v osken-manager >/dev/null 2>&1; then
    osken-manager --version
  else
    echo "osken-manager : NOT FOUND (activate ~/sdn-venv first)"
    exit 1
  fi
  python3 -c "import mininet, os_ken, requests, matplotlib, numpy; print('Python imports: OK')"
  echo

  echo "=== Environment Check Passed ==="
}

if [[ "$SAVE_LOG" == true ]]; then
  mkdir -p results
  run_checks | tee results/env_versions.txt
else
  run_checks
fi

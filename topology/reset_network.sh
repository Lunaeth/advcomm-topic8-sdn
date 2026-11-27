#!/usr/bin/env bash
# Group 5 Topic 8 - clean teardown between runs (Asma)
sudo mn -c > /dev/null 2>&1
left_if=$(ip -o link show | grep -cE ' (s|h)[0-9]+-eth')
left_br=$(sudo ovs-vsctl list-br | wc -l)
echo "Leftover Mininet interfaces : $left_if"
echo "Leftover OVS bridges        : $left_br"
if [ "$left_if" -eq 0 ] && [ "$left_br" -eq 0 ]; then
    echo "=== Reset OK: network is clean ==="
else
    echo "=== Reset FAILED: run it again, or reboot the VM ==="
    exit 1
fi

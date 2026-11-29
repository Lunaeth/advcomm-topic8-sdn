# M1 controller verification · Qingyuan Xue

On November 29, 2026, Codex started the M1 controller and Asma's six-switch Mininet topology in a local Kali VirtualBox guest. All six Open vSwitch bridges connected over OpenFlow 1.3. After h1 resolved h4's MAC, three ping requests crossed P1 via s1, s2 and s6. All three replies returned over the same switches. The verifier read the flow counters before and after the ping.

## Reproduce on the team VM

Start the controller from Qingyuan's branch with the project Python environment active.

```sh
osken-manager --observe-links controller/controller.py
```

In a second terminal on the same VM, activate the same environment. The following commands run the check from the repository root using Asma's tested topology revision.

```sh
git fetch origin feat/asma-topology
git worktree add --detach ../asma-m1 35d2ffce1d24e30b5f5c8dfc0acbc61a3ae5028f
sudo "$(command -v python3)" scripts/check_m1_controller.py --topology ../asma-m1/topology/topology.py
```

The checker starts and stops the topology itself. When Asma's topology is already at `topology/topology.py` (including in the companion ZIP), omit `--topology`. The P1 configuration includes 0.5% loss on s1–s2, so an individual run can lose an echo. Retain the output from each run.

## Test environment and inputs

- The run used Python 3.13.9, OS-Ken 3.1.0, Mininet 2.3.0, ovs-ofctl (Open vSwitch) 4.0.0.
- The guest ran Kali GNU/Linux Rolling.
- The guest's recorded Python dependencies were matplotlib==3.10.7+dfsg1, numpy==2.3.5, os-ken==3.1.0, pyOpenSSL==25.3.0, requests==2.32.5.
- Asma's topology came from commit `35d2ffce1d24e30b5f5c8dfc0acbc61a3ae5028f`. Both configuration files come from the project.
- During setup the kernel reported an HTB class quantum advisory. This run checked connectivity and forwarding. Application delay and bandwidth measurements belong to the later three-flow baseline.
- The Ubuntu group5sdn image still needs a repeat of this check and a direct dependency version capture. Fuyuan's existing environment record reports Ubuntu 24.04.3, Python 3.12.3, OS-Ken 3.1.0, Mininet 2.3.0, and OVS 3.3.9.

## Verifier output

```text
Connected to tcp:127.0.0.1:6653 via OpenFlow13: s1, s2, s3, s4, s5, s6
Controller table misses on s1, s2, s3, s4, s5, s6. P1 directions ready: 6
PING 10.0.0.4 (10.0.0.4) 56(84) bytes of data.
64 bytes from 10.0.0.4: icmp_seq=1 ttl=64 time=66.4 ms
64 bytes from 10.0.0.4: icmp_seq=2 ttl=64 time=14.6 ms
64 bytes from 10.0.0.4: icmp_seq=3 ttl=64 time=16.6 ms

--- 10.0.0.4 ping statistics ---
3 packets transmitted, 3 received, 0% packet loss, time 2003ms
rtt min/avg/max/mdev = 14.576/32.548/66.426/23.969 ms
h1 ARP entry: [{"dst": "10.0.0.4", "dev": "h1-eth0", "lladdr": "00:00:00:00:00:04", "state": ["REACHABLE"]}]
s1 forward cookie=0x11 packets: 0 -> 3 (+3)
s1 reverse cookie=0x11 packets: 0 -> 3 (+3)
s2 forward cookie=0x11 packets: 0 -> 3 (+3)
s2 reverse cookie=0x11 packets: 0 -> 3 (+3)
s6 forward cookie=0x11 packets: 0 -> 3 (+3)
s6 reverse cookie=0x11 packets: 0 -> 3 (+3)
No ICMP forwarding rules on s3, s4 or s5.
PASS: six controller connections and bidirectional P1 forwarding verified.
```

## Proxy ARP on the access and core links

A passive capture counted ARP requests for h4 and replies carrying h4's MAC during the test. The request and its proxy reply appeared only on h1's access link.

```text
Interface	h1 requests for h4	h4 replies to h1
s1-eth1	1	1
s1-eth4	0	0
s1-eth5	0	0
s1-eth6	0	0
s1-eth7	0	0
```

## Controller connection and discovery log

```text
OpenFlow 1.3 connected s4 (1/6); table-miss and ARP requested
OpenFlow 1.3 connected s1 (2/6); table-miss and ARP requested
OpenFlow 1.3 connected s3 (3/6); table-miss and ARP requested
OpenFlow 1.3 connected s6 (4/6); table-miss and ARP requested
OpenFlow 1.3 connected s2 (5/6); table-miss and ARP requested
OpenFlow 1.3 connected s5 (6/6); table-miss and ARP requested
LLDP s1:7 -> s5:1
LLDP s6:7 -> s5:2
LLDP s4:2 -> s6:6
LLDP s4:1 -> s1:6
LLDP s1:4 -> s2:1
LLDP s6:4 -> s2:2
LLDP s1:5 -> s3:1
LLDP s6:5 -> s3:2
LLDP s1:6 -> s4:1
LLDP s6:6 -> s4:2
LLDP s3:2 -> s6:5
LLDP s5:2 -> s6:7
LLDP s3:1 -> s1:5
LLDP s5:1 -> s1:7
LLDP s2:1 -> s1:4
LLDP s2:2 -> s6:4
Requested bidirectional M1 ICMP rules on P1: {1: (1, 4), 2: (1, 2), 6: (4, 1)}
```

## OpenFlow 1.3 tables after the ping

```text
s1
OFPST_FLOW reply (OF1.3) (xid=0x2):
 cookie=0x0, duration=5.616s, table=0, n_packets=23, n_bytes=1380, priority=65535,dl_dst=01:80:c2:00:00:0e,dl_type=0x88cc actions=CONTROLLER:65535
 cookie=0x11, duration=5.526s, table=0, n_packets=3, n_bytes=294, priority=150,icmp,in_port=1,nw_src=10.0.0.1,nw_dst=10.0.0.4 actions=output:4
 cookie=0x11, duration=5.525s, table=0, n_packets=3, n_bytes=294, priority=150,icmp,in_port=4,nw_src=10.0.0.4,nw_dst=10.0.0.1 actions=output:1
 cookie=0x10, duration=5.618s, table=0, n_packets=1, n_bytes=42, priority=100,arp actions=CONTROLLER:65535
 cookie=0x0, duration=5.618s, table=0, n_packets=13, n_bytes=1010, priority=0 actions=CONTROLLER:65535

s2
OFPST_FLOW reply (OF1.3) (xid=0x2):
 cookie=0x0, duration=5.943s, table=0, n_packets=8, n_bytes=480, priority=65535,dl_dst=01:80:c2:00:00:0e,dl_type=0x88cc actions=CONTROLLER:65535
 cookie=0x11, duration=5.905s, table=0, n_packets=3, n_bytes=294, priority=150,icmp,in_port=1,nw_src=10.0.0.1,nw_dst=10.0.0.4 actions=output:2
 cookie=0x11, duration=5.905s, table=0, n_packets=3, n_bytes=294, priority=150,icmp,in_port=2,nw_src=10.0.0.4,nw_dst=10.0.0.1 actions=output:1
 cookie=0x10, duration=5.998s, table=0, n_packets=0, n_bytes=0, priority=100,arp actions=CONTROLLER:65535
 cookie=0x0, duration=5.998s, table=0, n_packets=5, n_bytes=350, priority=0 actions=CONTROLLER:65535

s3
OFPST_FLOW reply (OF1.3) (xid=0x2):
 cookie=0x0, duration=6.405s, table=0, n_packets=10, n_bytes=600, priority=65535,dl_dst=01:80:c2:00:00:0e,dl_type=0x88cc actions=CONTROLLER:65535
 cookie=0x10, duration=6.441s, table=0, n_packets=0, n_bytes=0, priority=100,arp actions=CONTROLLER:65535
 cookie=0x0, duration=6.441s, table=0, n_packets=3, n_bytes=200, priority=0 actions=CONTROLLER:65535

s4
OFPST_FLOW reply (OF1.3) (xid=0x2):
 cookie=0x0, duration=6.480s, table=0, n_packets=10, n_bytes=600, priority=65535,dl_dst=01:80:c2:00:00:0e,dl_type=0x88cc actions=CONTROLLER:65535
 cookie=0x10, duration=6.524s, table=0, n_packets=0, n_bytes=0, priority=100,arp actions=CONTROLLER:65535
 cookie=0x0, duration=6.524s, table=0, n_packets=5, n_bytes=350, priority=0 actions=CONTROLLER:65535

s5
OFPST_FLOW reply (OF1.3) (xid=0x2):
 cookie=0x0, duration=6.848s, table=0, n_packets=10, n_bytes=600, priority=65535,dl_dst=01:80:c2:00:00:0e,dl_type=0x88cc actions=CONTROLLER:65535
 cookie=0x10, duration=6.905s, table=0, n_packets=0, n_bytes=0, priority=100,arp actions=CONTROLLER:65535
 cookie=0x0, duration=6.905s, table=0, n_packets=5, n_bytes=350, priority=0 actions=CONTROLLER:65535

s6
OFPST_FLOW reply (OF1.3) (xid=0x2):
 cookie=0x0, duration=6.959s, table=0, n_packets=26, n_bytes=1560, priority=65535,dl_dst=01:80:c2:00:00:0e,dl_type=0x88cc actions=CONTROLLER:65535
 cookie=0x11, duration=6.902s, table=0, n_packets=3, n_bytes=294, priority=150,icmp,in_port=4,nw_src=10.0.0.1,nw_dst=10.0.0.4 actions=output:1
 cookie=0x11, duration=6.901s, table=0, n_packets=3, n_bytes=294, priority=150,icmp,in_port=1,nw_src=10.0.0.4,nw_dst=10.0.0.1 actions=output:4
 cookie=0x10, duration=6.996s, table=0, n_packets=1, n_bytes=42, priority=100,arp actions=CONTROLLER:65535
 cookie=0x0, duration=6.996s, table=0, n_packets=17, n_bytes=1330, priority=0 actions=CONTROLLER:65535
```

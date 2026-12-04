# MITS 5200G — Group 5 · Topic 8：基于 SDN 的应用感知路由

[English](README.md) | **简体中文**

> **课程：** MITS 5200G Advanced Communication Networks（2026 秋季学期）  
> **仓库地址：** `https://github.com/Lunaeth/advcomm-topic8-sdn`  
> **当前状态：** 控制器、策略、拓扑和工作负载已合并

## 1. 项目简介

本项目在 **Mininet** 仿真环境中使用 **Open vSwitch（OpenFlow 1.3）** 和基于 Python 的自定义 **OS-Ken** 控制器实现应用感知路由（Application-Aware Routing）。系统不再将所有流量都发往同一条最短路径，而是按传输层协议与服务端口号识别三类并发应用，为每类流量分配满足其带宽、时延或丢包率要求的不同路径；第四条分支（`P4`）作为备用路径，在链路参数变化时承接切换流量。

### 网络拓扑与业务概要

- **网络规模：** 1 个外部控制器（`c0`）、6 台 OVS 交换机（`s1–s6`，DPID 为 `1–6`）、6 台主机（`h1–h6`）、14 条双向数据链路（6 条主机接入链路 + 8 条交换机间核心链路）。
- **四条核心候选分支：**
  - `P1`（`s1 - s2 - s6`）：20 Mbps，每跳 2 ms，`s1–s2` 首跳丢包 0.5%（理论空载 RTT ~9 ms）—— 交互消息初始路径
  - `P2`（`s1 - s3 - s6`）：60 Mbps，每跳 12 ms，0% 丢包（理论空载 RTT ~49 ms）—— 大流量 TCP 初始路径
  - `P3`（`s1 - s4 - s6`）：15 Mbps，每跳 3 ms，0% 丢包（理论空载 RTT ~13 ms）—— 传感器 UDP 初始路径
  - `P4`（`s1 - s5 - s6`）：40 Mbps，每跳 5 ms，0% 丢包（理论空载 RTT ~21 ms）—— 全能备用路径
- **三类并发应用与分支探针：**

| 流量类别 | 通信主机 | 协议与端口 | 原始设计目标 |
|---|---|---|---|
| **交互式消息（Interactive）** | `h1 (10.0.0.1) <-> h4 (10.0.0.4)` | UDP `5001` | `p95 RTT <= 30 ms`，丢包 `<= 1%`，吞吐 `>= 0.9 Mbps` |
| **大流量传输（Bulk）** | `h2 (10.0.0.2) -> h5 (10.0.0.5)` | TCP `5002`（`iperf3`） | 接收端吞吐 `>= 20 Mbps`，RTT `<= 100 ms`，探针丢包 `<= 1%` |
| **传感器数据（Sensor）** | `h3 (10.0.0.3) -> h6 (10.0.0.6)` | UDP `5003` | 前向丢包 `<= 0.2%`，`p95 RTT <= 60 ms`，吞吐 `>= 0.18 Mbps` |
| **分支主动探针（Probes）** | `h1 <-> h4`（分别固定在 `P1–P4`） | UDP `6001–6004` | 持续监测 2 s 窗口 RTT 与 5 s 窗口前向丢包率 |

12 月 4 日合并版的实验阈值见 [config/policies.json](config/policies.json)。Interactive 的 p95 RTT 上限为 38 ms，丢包率上限为 2%，Bulk 的 RTT 上限为 120 ms。上表保留原始设计目标，方便对照。

### 项目计划与详细设计文档（`docs/`）

- **项目推进计划与分工时间表：** [中文 PDF](docs/Project_Schedule_and_Task_Plan_CN.pdf) | [English PDF](docs/Project_Schedule_and_Task_Plan_EN.pdf)
- **详细设计与四人实现指南：** [中文 PDF](docs/Detailed_Design_and_Implementation_Guide_CN.pdf) | [English PDF](docs/Detailed_Design_and_Implementation_Guide_EN.pdf)
- **预配置 SDN 虚拟机（`.ova`）使用指南：** [中文 PDF](docs/SDN_VM_Setup_Guide_CN.pdf) | [English PDF](docs/SDN_VM_Setup_Guide_EN.pdf)
- **AI 使用日志：** [docs/AI_Usage_Log.md](docs/AI_Usage_Log.md)

Qingyuan 的[控制器交接说明与实测结果](results/controller_evidence/README.md)包含策略模块的接入方式和复测命令。

---

## 2. 仓库目录结构与四人分工

```text
advcomm-topic8-sdn/
├── README.md                     # English README (default)
├── README.zh-CN.md               # Chinese README
├── requirements.txt              # Python packages (os-ken, requests, matplotlib, numpy)
├── env_check.sh                  # Asma: Verify Mininet, OVS, tc, iperf3, and Python versions
├── config/
│   ├── policies.json             # Andrew: Application QoS classes and routing modes (B0/B1/B2)
│   └── scenarios.json            # Asma: Baseline link profiles and dynamic test scenarios
├── topology/
│   ├── topology.py               # Asma: Deterministic 6-switch, 6-host, 14-link TCLink topology
│   └── link_control.py           # Asma: Runtime tc bandwidth/delay/loss control + readback
├── controller/
│   ├── controller.py             # Qingyuan: OS-Ken event loop, proxy ARP and port-stat requests
│   ├── topology_state.py         # Qingyuan: Reciprocal LLDP links, host map and port-counter deltas
│   ├── flow_manager.py           # Qingyuan: Class and probe matches, cookies and per-hop rules
│   └── path_migration.py         # Qingyuan: Barrier-ordered class changes and rollback
├── policy/
│   ├── routing_policy.py         # Andrew: Feasibility filter, 24-assignment ranker, and hysteresis
│   ├── policy_api.py             # Andrew: Northbound REST endpoints (/topology, /routes, /policies, /link-events)
│   └── policy_client.py          # Andrew: CLI client to inspect routes or update class thresholds
├── workloads/
│   ├── probes.py                 # Fuyuan: Pinned UDP branch probes (ports 6001-6004)
│   ├── interactive_udp.py        # Fuyuan: UDP request/reply workload (port 5001)
│   ├── bulk_iperf.py             # Fuyuan: iperf3 TCP transfer wrapper (port 5002)
│   └── sensor_udp.py             # Fuyuan: Sequenced UDP sensor workload (port 5003)
├── scripts/
│   ├── run_experiments.py        # Fuyuan: Automated runner for Scenarios 1-6 & B0/B1/B2 modes
│   ├── analyze.py                # Fuyuan: Metric aggregation (mean/SD/p95) and chart generation
│   └── demo_commands.sh          # Team: Step-by-step live-demo command reference
├── results/                      # Summary CSV tables, flow-table evidence, and final plots
└── docs/                         # Consolidated AI Usage Log and design notes
```

| 成员 | 负责模块 | 个人开发分支 |
|---|---|---|
| **Asma Thunnisa Syed** | 网络拓扑与运行时链路变更 | `feat/asma-topology` |
| **Qingyuan Xue** | OS-Ken 控制器与 OpenFlow 1.3 流表转发 | `feat/qingyuan-controller` |
| **Andrew Yin** | 应用策略定义与路径选择算法 | `feat/andrew-policy` |
| **Fuyuan Cui** | 业务流量生成、主动探针与结果分析 | `feat/fuyuan-workloads` |

---

## 3. 环境准备

### 方式一：导入团队预配置 VirtualBox 镜像（组内开发推荐）
1. 在 Oracle VirtualBox 中导入全组共享的 Ubuntu 24.04 LTS Server `.ova` 镜像并启动（主机名 `group5sdn`）。
2. 在 Windows PowerShell 或 VS Code Remote-SSH 中连接虚拟机：
   ```powershell
   ssh mininet@127.0.0.1 -p 2222
   ```
3. 登录后 `~/sdn-venv` 虚拟环境会自动激活。按 [SDN_VM_Setup_Guide_CN.pdf](docs/SDN_VM_Setup_Guide_CN.pdf) 配置好个人 Git 署名与 GitHub SSH Key 后，通过 SSH 克隆仓库并运行环境自检：
   ```bash
   git clone git@github.com:Lunaeth/advcomm-topic8-sdn.git
   cd advcomm-topic8-sdn
   bash env_check.sh
   ```

### 方式二：从全新 Ubuntu 24.04 LTS 裸机复现（不依赖 VM 镜像）
```bash
# Install system networking tools and kernel netem modules
sudo apt update && sudo apt install -y \
  mininet openvswitch-switch openvswitch-common \
  linux-modules-extra-$(uname -r) \
  iperf3 tcpdump iproute2 iputils-ping net-tools \
  git tmux curl nano python3-pip python3-venv python3-dev build-essential
sudo systemctl enable --now openvswitch-switch

# Create Python virtual environment sharing system Mininet packages
python3 -m venv --system-site-packages ~/sdn-venv
source ~/sdn-venv/bin/activate
pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

---

## 4. 控制器与 OpenFlow 转发规则

OS-Ken 根据双向 LLDP 发现的端口安装流表。Interactive、Bulk、Sensor 分别匹配服务端口 5001、5002、5003；四路探针固定在 6001–6004。ARP 回复只从请求主机的接入端口发回。切换路径时，控制器先安装新路径的下游规则，再切换两端入口，最后等待旧路径排空并清理规则。每一步需要对应交换机确认。规则优先级、cookie 和匹配字段见[英文规则表](README.md#how-switches-distinguish-applications)。

在项目虚拟机的仓库根目录运行以下命令。先退出已打开的项目 Mininet 和控制器。实验程序会自行启动它们、运行实际负载，并记录延迟变化前后的证据。

```bash
source ~/sdn-venv/bin/activate
trial=$(mktemp -d)
sudo "$(command -v python3)" scripts/run_experiments.py --mode B2 --scenario delay --calibrate-probes --out "$trial/run"
python3 scripts/analyze.py "$trial/run" --out "$trial/analysis"
```

实验期间可在另一个终端运行 `python3 policy/policy_client.py status` 查看策略状态。详见 [M4 控制器实测结果](results/controller_evidence/m4/README.md)。

---

## 5. Git 协作与课程合规约定

- **分支规范：** `main` 始终保持可运行状态；日常在各自的 `feat/<姓名>-<模块>` 分支开发，通过 Pull Request 合并进 `main`。
- **禁止提交大文件与镜像：** 严禁提交 `.ova`/`.vmdk` 虚拟机文件、超大 `.pcap` 抓包或 `sdn-venv/`（已在 `.gitignore` 屏蔽）。
- **代码注释规范：** 所有代码注释统一使用清晰的英文编写。
- **AI 使用合规：** 允许范围内的 AI 辅助（调研、写代码、设计建议、PPT）必须随用随记在 `docs/AI_Usage_Log.md` 的 7 列表格中。**现场 Demo / Q&A 以及个人期末报告严禁使用 AI。**

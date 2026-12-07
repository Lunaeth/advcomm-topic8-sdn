# MITS 5200G — Group 5 · Topic 8：基于 SDN 的应用感知路由

[English](README.md) | **简体中文**

> **课程：** MITS 5200G Advanced Communication Networks（2026 秋季学期）  
> **仓库地址：** `https://github.com/Lunaeth/advcomm-topic8-sdn`  
> **当前状态：** 阶段 4 已完成 —— 全链路集成与验证通过（`31/31` 单元测试 PASS；Ubuntu VM `27/27` 轮 B0/B1/B2 实验全 PASS）

## 1. 项目简介

本项目在 **Mininet** 仿真环境中使用 **Open vSwitch（OpenFlow 1.3）** 和基于 Python 的自定义 **OS-Ken** 控制器实现应用感知路由（Application-Aware Routing）。系统不再将所有流量挤在同一条最短路径（`B0`），而是按传输层协议与服务端口号识别三类并发应用，为每类流量分配满足其带宽、时延或丢包率目标的独立路径（`B1`/`B2`）；第四条分支（`P4`）作为备用路径在链路退化时承接切换流量（`B2`），并通过连续 2 次违约确认、5 s 主动迁移抑制和非抢占粘滞选路机制防止路由震荡。

### 网络拓扑与业务概要

- **网络规模（`config/scenarios.json` 已冻结）：** 1 个外部控制器（`c0`）、6 台 OVS 交换机（`s1–s6`，DPID 为 `1–6`）、6 台主机（`h1–h6`）、14 条双向数据链路（6 条主机接入链路 + 8 条交换机间核心链路）。
- **四条核心候选分支：**
  - `P1`（`s1 - s2 - s6`）：20 Mbps，每跳 2 ms，`s1–s2` 首跳丢包 0.5%（理论空载 RTT ~9 ms）—— 交互消息初始路径
  - `P2`（`s1 - s3 - s6`）：60 Mbps，每跳 12 ms，0% 丢包（理论空载 RTT ~49 ms）—— 大流量 TCP 初始路径
  - `P3`（`s1 - s4 - s6`）：15 Mbps，每跳 3 ms，0% 丢包（理论空载 RTT ~13 ms）—— 传感器 UDP 初始路径
  - `P4`（`s1 - s5 - s6`）：40 Mbps，每跳 5 ms，0% 丢包（理论空载 RTT ~21 ms）—— 全能备用路径
- **三类并发应用与分支探针（`config/policies.json` 最终 VM 标定冻结版）：**

| 流量类别 | 通信主机 | 协议与端口 | 最终服务指标（`config/policies.json`） |
|---|---|---|---|
| **交互式消息（Interactive）** | `h1 (10.0.0.1) <-> h4 (10.0.0.4)` | UDP `5001` | `p95 RTT <= 38 ms`*，丢包 `<= 2.0%`*，吞吐 `>= 0.9 Mbps` |
| **大流量传输（Bulk）** | `h2 (10.0.0.2) -> h5 (10.0.0.5)` | TCP `5002`（`iperf3`） | 接收端吞吐 `>= 20 Mbps`，`p95 RTT <= 120 ms`*，探针丢包 `<= 1.0%` |
| **传感器数据（Sensor）** | `h3 (10.0.0.3) -> h6 (10.0.0.6)` | UDP `5003` | 前向丢包 `<= 0.2%`，`p95 RTT <= 60 ms`，吞吐 `>= 0.18 Mbps` |
| **分支主动探针（Probes）** | `h1 <-> h4`（分别固定在 `P1–P4`） | UDP `6001–6004` | 持续监测 2 s 窗口 RTT 与 5 s 窗口前向丢包率 |

*\*标定说明：设计初稿名义目标（`interactive`: `30 ms` / `1.0%`；`bulk`: `100 ms`）在 Ubuntu 24.04 VirtualBox 虚拟机上针对 `P4` 约 6–10 ms 的虚拟化调度尾部抖动（实测 27–31 ms）以及 `P1` 自带 0.5% 基线丢包在 5 s 短窗口内的抽样方差进行了标定（提交 `f0f6428`），在消除误触发的同时仍能稳定秒抓 `P1` 退化（~50 ms）和 5% 丢包故障。*

### 阶段 4 实测结果总览（`results/m4-final/`）

全套 27 轮验证（`steady B0/B1/B2`、`delay B0/B1/B2`、`bandwidth B2`、`loss B2` 与 `infeasible B2` 全部各 3 次重复；[checks.json](results/m4-final/checks.json) 中 **27/27 全部 PASS**，详见 [results/m4-final/README.md](results/m4-final/README.md)）：

| 实验场景 / 统计窗口 | 模式 | Interactive p95 RTT (ms) | Bulk 接收吞吐 (Mbps) | Sensor 前向丢包 (%) | 核心结论 |
|---|---|---:|---:|---:|---|
| **稳态基线 (`10–70 s`)** | `B0` | `27.32 ± 2.38` | `16.14 ± 0.38` | `0.54 ± 0.02` | 三流挤 `P1` 拥塞，Bulk 与 Sensor 均不达标 |
| **稳态基线 (`10–70 s`)** | `B1` | `13.52 ± 0.19` | `24.99 ± 0.00` | `0.00 ± 0.00` | 三流分走 `P1/P2/P3`，全部达标 |
| **稳态基线 (`10–70 s`)** | `B2` | `13.58 ± 0.12` | `25.00 ± 0.01` | `0.00 ± 0.00` | 三流分走 `P1/P2/P3`，全部达标 |
| **延迟退化 (`38–60 s`)** | `B0` | `50.13 ± 0.12` | `5.33 ± 0.43` | `0.57 ± 0.04` | 共享 `P1` 恶化导致 Bulk 与 Interactive 崩盘 |
| **延迟退化 (`38–60 s`)** | `B1` | `60.04 ± 18.26` | `24.97 ± 0.00` | `0.00 ± 0.00` | 固定 `P1` 硬扛高时延，不切路 |
| **延迟退化 (`38–60 s`)** | `B2` | **`25.63 ± 0.07`** | **`24.99 ± 0.02`** | **`0.00 ± 0.00`** | `3.84–4.86 s` 内切往 `P4`，恢复期 `0` 震荡 |
| **带宽骤降 (`38–60 s`)** | `B2` | `13.76 ± 0.06` | **`24.99 ± 0.00`** | `0.00 ± 0.00` | `s1–s3` 降至 `10 Mbps` 时 Bulk 切往 `P4` |
| **丢包飙升 (`38–60 s`)** | `B2` | `13.57 ± 0.21` | `25.02 ± 0.01` | **`0.00 ± 0.00`** | `s1–s4` 升至 `5%` 丢包时 Sensor 切往 `P4` |
| **不可行约束 (`5 ms` RTT)** | `B2` | `16.34 ± 1.45` (`DEGRADED`) | `24.99 ± 0.01` | `0.00 ± 0.00` | 3 轮均显式上报 `DEGRADED`，其余两类业务零受扰 |

汇总表与图表：[results/m4-final/README.md](results/m4-final/README.md)、[summary_metrics.csv](results/m4-final/summary_metrics.csv)、[compare_steady.png](results/m4-final/compare_steady.png)、[compare_delay.png](results/m4-final/compare_delay.png)、[time_series_delay.png](results/m4-final/time_series_delay.png)、[delay_b2_run01_evidence/](results/m4-final/delay_b2_run01_evidence/) 及 [infeasible_b2_evidence/](results/m4-final/infeasible_b2_evidence/)。

### 项目计划与详细设计文档（`docs/`）

- **项目推进计划与分工时间表：** [中文 PDF](docs/Project_Schedule_and_Task_Plan_CN.pdf) | [English PDF](docs/Project_Schedule_and_Task_Plan_EN.pdf)
- **详细设计与四人实现指南：** [中文 PDF](docs/Detailed_Design_and_Implementation_Guide_CN.pdf) | [English PDF](docs/Detailed_Design_and_Implementation_Guide_EN.pdf)
- **预配置 SDN 虚拟机（`.ova`）使用指南：** [中文 PDF](docs/SDN_VM_Setup_Guide_CN.pdf) | [English PDF](docs/SDN_VM_Setup_Guide_EN.pdf)
- **AI 使用日志：** [docs/AI_Usage_Log.md](docs/AI_Usage_Log.md)

Qingyuan 的[控制器交接说明](results/controller_evidence/README.md)与 [M4 OpenFlow 收敛证据](results/controller_evidence/m4/README.md)记录了底层 OpenFlow 1.3 Barrier 迁移事务、端口计数增量与收敛拆分。

---

## 2. 仓库目录结构与四人分工

```text
advcomm-topic8-sdn/
├── README.md                     # English README (default)
├── README.zh-CN.md               # Chinese README
├── requirements.txt              # Python packages (os-ken==3.1.0, requests, matplotlib, numpy)
├── env_check.sh                  # Asma: Verify Mininet, OVS, tc, iperf3, and Python versions
├── config/
│   ├── policies.json             # Andrew: Application QoS classes and routing modes (B0/B1/B2)
│   └── scenarios.json            # Asma: Baseline link profiles and dynamic test scenarios
├── topology/
│   ├── topology.py               # Asma: Deterministic 6-switch, 6-host, 14-link TCLink topology
│   ├── link_control.py           # Asma: Runtime tc bandwidth/delay/loss control + HTTP 200 notification
│   └── reset_network.sh          # Asma: Clean Mininet/OVS teardown check
├── controller/
│   ├── controller.py             # Qingyuan: Main OS-Ken OpenFlow 1.3 controller
│   ├── topology_state.py         # Qingyuan: LLDP discovery, host map, and 1 s port-stats polling
│   ├── flow_manager.py           # Qingyuan: Proxy ARP, 5-tuple rules, cookies, and reconciliation
│   └── path_migration.py         # Qingyuan: Barrier-ordered path migration with 1 s drain & cleanup
├── policy/
│   ├── routing_policy.py         # Andrew: Feasibility filter, 24-assignment ranker, and hysteresis
│   ├── policy_api.py             # Andrew: Northbound REST endpoints (/topology, /routes, /policies, /link-events)
│   └── policy_client.py          # Andrew: CLI client to inspect routes or update class thresholds
├── workloads/
│   ├── probes.py                 # Fuyuan: Pinned UDP branch probes (ports 6001-6004) + host relay
│   ├── interactive_udp.py        # Fuyuan: UDP request/reply workload (port 5001)
│   ├── bulk_iperf.py             # Fuyuan: iperf3 TCP transfer wrapper (port 5002)
│   ├── iperf_clock.py            # Fuyuan: Native libiperf.so.0 start-timestamp callbacks
│   └── sensor_udp.py             # Fuyuan: Sequenced UDP sensor workload (port 5003)
├── scripts/
│   ├── experiment_controller.py  # Integrated OS-Ken controller + RoutingPolicyEngine + REST API (:8080)
│   ├── experiment_network.py     # Isolated Mininet/controller/process launcher
│   ├── experiment_checks.py      # Automated pass/check gates for all 6 scenarios & B0/B1/B2
│   ├── run_experiments.py        # Automated runner for smoke, steady, delay, bandwidth, loss, infeasible
│   ├── analyze.py                # Metric aggregation (mean/SD/p50/p95) and comparison plot generator
│   ├── observe_controller.py     # Qingyuan: Live OVS transit-port counter recorder during runs
│   ├── summarize_controller_run.py # Qingyuan: Controller flow-rule, port-delta & convergence extractor
│   ├── live_demo.py              # 单终端交互式 Live Demo 控制台 + 7 幕高亮引导演示
│   └── demo_commands.sh          # Team: Step-by-step Live Demo & clean-room command cheat sheet
├── tests/                        # 31 unit tests (policy, UDP co-location, REST API, topology, barrier migration)
├── results/
│   ├── m4-final/                 # Final 27-run B0/B1/B2 tables, checks.json, PNG plots & flow evidence
│   └── controller_evidence/      # Low-level OpenFlow migration & M4 convergence evidence
└── docs/                         # Consolidated AI Usage Log, design PDFs, and slide assets
```

| 成员 | 负责模块 | 个人开发分支 |
|---|---|---|
| **Asma Thunnisa Syed** | 网络拓扑与运行时链路变更 | `feat/asma-topology` |
| **Qingyuan Xue** | OS-Ken 控制器与 OpenFlow 1.3 流表转发 | `feat/qingyuan-controller` |
| **Andrew Yin** | 应用策略定义与路径选择算法 | `feat/andrew-policy` |
| **Fuyuan Cui** | 业务流量生成、主动探针与结果分析 | `feat/fuyuan-workloads` |

---

## 3. 环境准备

### 方式一：导入团队预配置 VirtualBox 镜像（推荐）
1. 在 Oracle VirtualBox 中导入全组共享的 Ubuntu 24.04 LTS Server `.ova` 镜像并启动（主机名 `group5sdn`）。
2. 在 Windows PowerShell 或 VS Code Remote-SSH 中连接虚拟机：
   ```powershell
   ssh mininet@127.0.0.1 -p 2222
   ```
3. 登录后 `~/sdn-venv` 虚拟环境会自动激活。克隆仓库（或拉取最新 `main`），**务必先将 `iperf3` 升级至 `3.18`**（见下方必做说明），再运行 `env_check.sh`：
   ```bash
   git clone git@github.com:Lunaeth/advcomm-topic8-sdn.git
   cd advcomm-topic8-sdn
   bash env_check.sh
   ```

### 重要：将 Ubuntu 24.04 自带 `iperf 3.16` 升级至 `3.18`
Ubuntu 24.04 默认 apt 仓库的 `iperf 3.16` 在限速 TCP（`-b 25M`）模式下存在已知多线程 fd 竞态 bug，会导致服务端报 `iperf3: select failed: Bad file descriptor` 退出、客户端死等超时。在 `/tmp` 编译安装 `iperf 3.18` 到 `/usr/local`（约 30 秒，同步更新 `iperf3` 和 `libiperf.so.0`）：

```bash
mkdir -p /tmp/iperf-build && cd /tmp/iperf-build
curl -fsSLO https://github.com/esnet/iperf/releases/download/3.18/iperf-3.18.tar.gz
tar -xzf iperf-3.18.tar.gz && cd iperf-3.18
./configure --prefix=/usr/local --without-openssl
make -j"$(nproc)" && sudo make install && sudo ldconfig
hash -r && iperf3 --version | head -n 1   # 确认输出 iperf 3.18
```

### 方式二：从全新 Ubuntu 24.04 LTS 裸机复现（不依赖 VM 镜像）
```bash
sudo apt update && sudo apt install -y \
  mininet openvswitch-switch openvswitch-common \
  linux-modules-extra-$(uname -r) \
  iperf3 tcpdump iproute2 iputils-ping net-tools \
  git tmux curl nano python3-pip python3-venv python3-dev build-essential
sudo systemctl enable --now openvswitch-switch

# 先按上方命令将 iperf3 升级到 3.18，再创建虚拟环境：
python3 -m venv --system-site-packages ~/sdn-venv
source ~/sdn-venv/bin/activate
pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

---

## 4. 运行与验证方式

> **`sudo` 自动切换虚拟环境说明**：`scripts/live_demo.py` 与 `scripts/run_experiments.py` 在被普通 `sudo python3 ...` 启动时，会自动通过 `SUDO_USER` 检测并无缝切换到 `~/sdn-venv/bin/python3`，**不再需要手动设置 `PY="$(which python3)"`**。

### A. 单元测试与回环冒烟检查（无需 Mininet）
```bash
source ~/sdn-venv/bin/activate
python3 -m unittest discover -s tests -v                                      # 预期：Ran 31 tests ... OK
python3 scripts/run_experiments.py --scenario smoke --smoke-seconds 4 \
  --out results/raw/check-smoke                                               # 预期：LOCAL WORKLOADS PASS
```

### B. 交互式 Live Demo

#### 推荐方式 —— 单终端交互式演示台（`scripts/live_demo.py`）
自动拉起集成控制器、Mininet 拓扑、校准探针、中继与三类并发业务流（默认运行 60 分钟），并提供内置 **7 幕高亮引导演示（`[a]`）** 与现场自由改链路/改策略菜单：
```bash
sudo python3 scripts/live_demo.py --mode B2 --clean
# 或启动即进入 7 幕按回车推进的高亮演示：
sudo python3 scripts/live_demo.py --mode B2 --clean --auto --step
```

#### 手动四终端方式（原始命令对照）
交互式演示需启动集成入口 `scripts/experiment_controller.py`（同时挂接控制器、策略引擎和 `8080` REST 接口），而非独立 `controller/controller.py`。运行 `bash scripts/demo_commands.sh` 可查看完整命令速查单：

1. **终端 1 —— 启动集成 OS-Ken 控制器 + 策略 REST API（`:8080`）：**
   ```bash
   source ~/sdn-venv/bin/activate
   PYTHONPATH=. osken-manager --observe-links scripts/experiment_controller.py
   # 可选：自定义 TOPIC8_EVIDENCE=<目录>（默认写入 results/raw/live_demo）
   ```
2. **终端 2 —— 启动 6 交换机 / 14 链路 Mininet 拓扑与分支探针：**
   ```bash
   sudo python3 topology/topology.py
   # 进入 `mininet>` 后启动探针，让 B2 从 INITIALIZING 切入 ACTIVE：
   # h4 python3 workloads/probes.py server --run-dir results/raw/live_demo/probes --max-seconds 600 &
   # h1 python3 workloads/probes.py client --run-dir results/raw/live_demo/probes --duration 540 --calibrate &
   ```
3. **终端 3 —— 宿主机探针中继（向 `127.0.0.1:8080` 上报实时 RTT/丢包）：**
   ```bash
   # 由于 Mininet 内的探针 server/client 以 root 运行，中继需使用 sudo python3（或先 chown results/raw/live_demo）
   sudo python3 workloads/probes.py relay --run-dir results/raw/live_demo/probes --max-seconds 600 --full-windows --after-calibration
   ```
4. **终端 4 —— 查看路由、触发动态链路变更或测试不可行策略：**
   ```bash
   # 查看拓扑、各分支探针指标与当前路由分配
   python3 policy/policy_client.py status

   # 场景 4/5 链路变更示例（老师现场可任选核心链路或指标）
   sudo python3 topology/link_control.py --link s1-s2 --delay 20ms --direction both
   sudo python3 topology/link_control.py --link s1-s2 --delay 2ms  --direction both

   # 场景 6 不可行约束检查（显式上报 DEGRADED）
   python3 policy/policy_client.py set interactive --max-rtt 5
   python3 policy/policy_client.py status
   python3 policy/policy_client.py set interactive --max-rtt 38
   ```

### C. 自动化批量实验与汇总出图
`scripts/run_experiments.py` 在 `sudo python3` 下会自动切回 `~/sdn-venv`，自动拉起集成控制器、Mininet、探针及三类并发业务流（务必带 `--calibrate-probes`，且**不要**加 `--team-refs`）：

```bash
source ~/sdn-venv/bin/activate
sudo mn -c

# 可选 --scenario：smoke | steady | delay | bandwidth | loss | infeasible
# 可选 --mode：    B0 | B1 | B2
sudo python3 scripts/run_experiments.py --scenario steady --mode B2 --calibrate-probes --repeat 3 --out results/raw/repro/steady-B2
sudo mn -c
sudo python3 scripts/run_experiments.py --scenario delay  --mode B2 --calibrate-probes --repeat 3 --out results/raw/repro/delay-B2

# 跨轮次汇总 CSV、checks.json 与高清对比图：
sudo chown -R "$USER:$USER" results/raw/repro
python3 scripts/analyze.py results/raw/repro --out results/raw/repro-summary
```

### D. 每次实验结束清理 Mininet 状态
```bash
sudo mn -c
```

---

## 5. Git 协作与课程合规约定

- **分支规范：** `main` 始终保持可运行状态；日常在各自的 `feat/<姓名>-<模块>` 分支开发，验证通过后合入 `main`。
- **禁止提交大文件与镜像：** 严禁提交 `.ova`/`.vmdk` 虚拟机文件、超大 `.pcap` 抓包、`results/raw/` 或 `sdn-venv/`（已在 `.gitignore` 屏蔽）。
- **代码注释规范：** 所有代码注释统一使用清晰的英文编写。
- **AI 使用合规：** 允许范围内的 AI 辅助（调研、写代码、设计建议、PPT）必须随用随记在 `docs/AI_Usage_Log.md` 中。**现场 Demo / Q&A 以及个人期末报告严禁使用 AI。**

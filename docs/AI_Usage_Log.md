# MITS 5200G Group 5 — Topic 8 AI Usage Log

### Qingyuan Xue · Controller

| # | Date | Tool / Model | Member | Purpose | Verbatim prompt | How the output was used and verified |
|---|---|---|---|---|---|---|
| 13 | 2026-11-29 | OpenAI Codex (GPT-6) | Qingyuan Xue | Identify assigned work, develop the M1 OpenFlow controller, and check it up to the first team handoff. | 我的acn小组项目需要我的工作成果，我现在打开GitHub了，你上去看一下我（Qingyuan）具体需要做点什么，并且完成我需要做的内容吧，如果有需要和朋友交接的地方请停下并告知我。最后要告诉我做了哪些内容。 | Used AI-generated controller code and an integration checker. At commit `b974106`, Codex tested `controller/controller.py` lines 68–192 and `scripts/check_m1_controller.py` lines 68–132 in a local Kali VM using Asma's topology. The checker was revised to read the ARP entry as JSON and rerun. All 6 switch connections, 3 of 3 ping replies, 6 positive rule-counter deltas and access-only ARP were observed. See `results/m1_controller_qingyuan.md` lines 32–95. Human review, the group Ubuntu run and interface agreement are pending. |
| 14 | 2026-11-29 | OpenAI Codex (GPT-6) | Qingyuan Xue | Review progress and outstanding milestones. | 我现在是把我的部分全做完了吗 | Used as a progress update. Compared the implemented M1 milestone at `b974106` with the controller responsibilities in the team schedule, pages 3–6. |
| 15 | 2026-11-29 | OpenAI Codex (GPT-6) | Qingyuan Xue | Continue controller development and validation through the next team integration point. | 我现在的工作还能继续下去吗，还是要和组员交接完才要继续。如果可以直接继续的话，那就接着往下做呗。 | Used AI-generated controller modules, test drivers and evidence. Codex ran Asma’s topology in local Kali, checked fixed and unassigned modes, and requested a move through the controller queue (`controller/controller.py` lines 114–148). The OpenFlow transaction is in `controller/path_migration.py` from line 77. The live test in `scripts/check_m3_controller.py` from line 116 confirmed eight barriers and old-rule removal. All 11 unit checks passed. Measured traffic, timing and unsuccessful ping attempts are recorded in `results/controller_evidence/`. Policy-engine integration, team Ubuntu trials and human review are pending. |

> **Course Policy Reminder (`Final Project Instructions.pdf`):**
> - AI assistance is permitted for topic research, coding help, design advice, and presentation slides, provided **every single usage** is logged in the 7-column format below.
> - **AI tools shall NOT be used** during the **Live Demo / Q&A** or when writing the **Individual Report**.
> - Earlier planning & high-level design entries (Entries 1–7, Oct 24 – Nov 6, 2026) are archived in the Design Document folder and will be merged into the final Canvas submission log on December 7.

| # | Date | Tool / Model | Member | Purpose | Prompt (verbatim; if long, first ~100 words + transcript link) | How Output Was Used and Verified (with file/lines) |
|---|---|---|---|---|---|---|
| 8 | 2026-11-24 | OpenAI Codex (GPT-6) | Fuyuan Cui | Draft and check the M1 packet schema, UDP echo prototype and VM calibration. | 我要进行我们组的project，我们组员搭建了github的仓库，我已经把需要的环境搭建好了，也检测通过了，你从来源文件中详细阅读设计与实现指南以及Topic 8 Design Documen.docx这两个文件，所有代码文件内的注释统一使用规范、清晰的英文编写，便于老师检阅代码及现场演示讲解，研究、辅助写代码、设计建议和做 PPT 允许用 AI，你想帮我把阶段一的任务完成吧，我现在这个环境也已经用git checkout feat/fuyuan-workloads这个命令在自己的分支上了 | Adapted. The packet writer and RTT calculation are in `workloads/interactive_udp.py` lines 28–145. Loopback tests covered CSV/JSONL, timeouts, reordering, duplicates and invalid echoes. Adding 20 ms in the first delayed-peer test changed the median by 20.003 ms. VM evidence is collected separately. |
| 9 | 2026-11-24 | OpenAI Codex (GPT-6) | Fuyuan Cui | Locate the project repository. | 我从哪找GitHub 的 owner/repo | Used as-is. The read-only Git command identified the repository. The supplied URL matches the repository declaration in `README.md` lines 4–7. |
| 10 | 2026-11-24 | OpenAI Codex (GPT-6) | Fuyuan Cui | Identify the repository for integration. | https://github.com/Lunaeth/advcomm-topic8-sdn.git | Used to identify the integration target. The repository and personal branch match `README.md` lines 4–7 and 74–79. |
| 11 | 2026-11-24 | OpenAI Codex (GPT-6) | Fuyuan Cui | Check repository connection after plugin setup. | 我已经安装插件了 | Used to recheck access. The GitHub plugin was installed. The group supplied the Git archive for the integration check. |
| 12 | 2026-11-24 | OpenAI Codex (GPT-6) | Fuyuan Cui | Integrate the M1 workload and log contract with the supplied branch. | 这是你要的zip | Adapted. Checked all four measurement profiles in `docs/m1_measurement.md` lines 7–29 against the branch configuration. The calibrator reads the same endpoints and port in `scripts/check_m1_rtt.py` lines 69–96. A repeat loopback check measured a 19.999 ms change for a 20 ms change at the echo peer. Fuyuan verified the namespace RTT on the VM. The median increased by 20.048 ms for an expected 20 ms change. See `results/m1_rtt_fuyuan.json`. The two-VM version comparison is pending. |

## Andrew Yin · Code documentation

| # | Date | Tool / Model | Member | Purpose | Verbatim prompt | How the output was used and verified |
|---|---|---|---|---|---|---|
| 16 | 2026-12-05 | OpenAI Codex (GPT-6) | Andrew Yin | Make the implementation and experiment checks easier to explain. | 所有注释先补一下 | Codex added English comments across the controller, policy, topology, workloads, experiment scripts and tests. It clarified the one-time cleanup in §0 of `scripts/demo_commands.sh`. Each of the 35 changed source files was read back after commit. Non-comment lines were compared with base `7c8ab06` in the 34 other files. Examples include `PathMigration._advance` in `controller/path_migration.py` and `Run.metrics` in `scripts/analyze.py`. Unit and VM tests were not rerun for this documentation change. |
<<<<<<< Updated upstream
=======

## Asma Thunnisa Syed · Network Topology and Dynamic Link Control

| # | Date | Tool / Model | Member | Purpose | Verbatim prompt | How the output was used and verified |
|---|---|---|---|---|---|---|
| 17 | 2026-11-27 | Claude Sonnet 5.5 | Asma Thunnisa Syed | Network topology implementation and validation | Check the attached project directory structure, scenario configuration, and Mininet connectivity test output. and assist me with developing and validating the network topology based on the project requirements. | Used Claude's assistance to develop the Mininet topology. Tested it in the VM and checked the network connectivity and traffic-control configuration. |
| 18 | 2026-11-27 | Claude Sonnet 5.5 | Asma Thunnisa Syed | Dynamic link-control implementation | With the topology configuration, Open vSwitch state, and traffic-control output provided I request your assistance in implementing a runtime mechanism to modify network link characteristics, including delay, bandwidth, and packet loss. | Used Claude's assistance to implement runtime link changes. Tested changes to link characteristics and verified the applied settings using traffic-control readbacks. |
| 19 | 2026-12-04 | Claude Sonnet 5.5 | Asma Thunnisa Syed | Steady-state experiment results and performance analysis | Here are steady-state experiment results, per-branch probe RTT measurements, and information about the VirtualBox execution environment. Can you help me in interpreting the results and identify possible factors affecting experiment performance? | Used Claude's assistance to interpret the steady-state results and RTT measurements and understand how the VirtualBox execution environment could affect performance. Compared the interpretation with the experiment output and environment checks. |
>>>>>>> Stashed changes

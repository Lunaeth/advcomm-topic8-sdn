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

| # | Date | Tool / Model | Member | Purpose | Prompt (verbatim; if long, first ~100 words + transcript link) | How Output Was Used (discarded / adapted / used as-is) | Verification Performed and Where It Appears |
|---|---|---|---|---|---|---|---|
| 1 | 2026-11-24 | *(Example — replace with real entry)* | Member Name | Check OS-Ken OpenFlow 1.3 `OFPBarrierRequest` syntax | `"How do I send an OFPBarrierRequest and handle EventOFPBarrierReply in OS-Ken OpenFlow 1.3?"` | Adapted: used event handler decorator and reply callback structure | Checked against OS-Ken OpenFlow 1.3 docs and tested in Mininet (`controller/flow_manager.py` L112–L138) |

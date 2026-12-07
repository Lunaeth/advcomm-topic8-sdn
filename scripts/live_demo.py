#!/usr/bin/env python3
"""Interactive staged Live Demo console for MITS 5200G Group 5 (Topic 8).

Launches the integrated OS-Ken controller, Mininet topology, branch probes,
host probe relay, and all three concurrent workloads automatically, then
presents a step-by-step menu for live classroom demonstrations and
instructor-chosen link or policy tests.

Usage (inside Ubuntu VM):
    sudo python3 scripts/live_demo.py
    sudo python3 scripts/live_demo.py --mode B2 --duration 3600
    sudo python3 scripts/live_demo.py --auto --step
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import time
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from experiment_network import (  # noqa: E402
    Services,
    ensure_venv_python,
    load,
    request,
    start_network,
    wait_for,
)
from policy.policy_client import (  # noqa: E402
    format_policies_summary,
    format_routes_summary,
    format_topology_summary,
)
from run_experiments import endpoint, ping_all  # noqa: E402
from topology.link_control import read_state as read_tc_state  # noqa: E402
from experiment_network import stop as stop_process  # noqa: E402


PREFERENCE_CHOICES = ("lowest_rtt", "lowest_loss", "highest_capacity")


TRANSIT_SWITCHES = (
    ("s2", "P1"),
    ("s3", "P2"),
    ("s4", "P3"),
    ("s5", "P4"),
)
COOKIE_LABELS = {
    0x31: "interactive",
    0x32: "bulk",
    0x33: "sensor",
}
PROBE_COOKIES = {0x21, 0x22, 0x23, 0x24}
SWITCH_BY_BRANCH = {branch: sw for sw, branch in TRANSIT_SWITCHES}


class AnsiStyle:
    """High-contrast terminal styling for classroom projector readability."""

    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    CYAN = "\033[96m"
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    MAGENTA = "\033[95m"
    WHITE = "\033[97m"
    BG_BLUE = "\033[44m"
    BG_GREEN = "\033[42m"
    BG_YELLOW = "\033[43m"
    BG_RED = "\033[41m"

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and sys.stdout.isatty() and ("NO_COLOR" not in os.environ)

    def wrap(self, text: str, *codes: str) -> str:
        if not self.enabled or not codes:
            return text
        return f"{''.join(codes)}{text}{self.RESET}"

    def pad(self, text: str, width: int, *codes: str, align: str = "<") -> str:
        """Pad plain text to fixed visible width before applying ANSI styling."""
        formatted = f"{text:{align}{width}}"
        return self.wrap(formatted, *codes)


def _branch_codes(style: AnsiStyle, branch: str) -> tuple[str, ...]:
    mapping = {
        "P1": (style.CYAN,),
        "P2": (style.BLUE,),
        "P3": (style.MAGENTA,),
        "P4": (style.BOLD, style.GREEN),
    }
    return mapping.get(branch, (style.BOLD,))


def _class_codes(style: AnsiStyle, class_id: str) -> tuple[str, ...]:
    mapping = {
        "interactive": (style.BOLD, style.CYAN),
        "bulk": (style.BOLD, style.BLUE),
        "sensor": (style.BOLD, style.MAGENTA),
    }
    return mapping.get(class_id, (style.BOLD,))


def _status_codes(style: AnsiStyle, status: str) -> tuple[str, ...]:
    if status == "ACTIVE":
        return (style.BOLD, style.GREEN)
    if status == "DEGRADED":
        return (style.BOLD, style.RED)
    if status == "INITIALIZING":
        return (style.BOLD, style.YELLOW)
    return (style.DIM,)


def format_coloured_routes(data: dict, style: AnsiStyle) -> str:
    """Format GET /routes with semantic colour coding for branches, status, and moves."""
    if not style.enabled:
        return format_routes_summary(data)

    mode = str(data.get("mode", "-"))
    mode_c = (style.BOLD, style.GREEN) if mode == "B2" else ((style.BOLD, style.YELLOW) if mode == "B1" else (style.BOLD, style.RED))
    rule = style.wrap("-" * 92, style.DIM)
    header = (
        f"Mode: {style.wrap(mode, *mode_c)} | "
        f"B1 Locked: {data.get('b1_locked')} | "
        f"mono_ts: {style.wrap(str(data.get('mono_ts')), style.DIM)}"
    )
    cols = style.wrap(
        f"{'Class':<13} {'Branch':<8} {'Path':<13} {'Status':<13} {'RTT(ms)':<9} {'Loss(%)':<9} {'Avail(Mbps)':<12} {'Moves'}",
        style.BOLD,
        style.CYAN,
    )
    lines = [header, rule, cols, rule]
    for cid, info in data.get("classes", {}).items():
        obs = info.get("observed_metrics") or {}
        rtt = "-" if obs.get("p95_rtt_ms") is None else f"{obs['p95_rtt_ms']:.1f}"
        loss = "-" if obs.get("loss_pct") is None else f"{obs['loss_pct']:.2f}"
        bw = "-" if obs.get("avail_bw_mbps") is None else f"{obs['avail_bw_mbps']:.1f}"
        path_str = "-" if info.get("path") is None else str(info["path"])
        branch = info.get("branch_id") or "-"
        status = str(info.get("status", "-"))
        moves = int(info.get("switch_count", 0))
        moves_c = (style.BOLD, style.YELLOW) if moves > 0 else (style.DIM,)

        lines.append(
            f"{style.pad(cid, 13, *_class_codes(style, cid))} "
            f"{style.pad(branch, 8, *_branch_codes(style, branch))} "
            f"{path_str:<13} "
            f"{style.pad(status, 13, *_status_codes(style, status))} "
            f"{rtt:<9} {loss:<9} {bw:<12} "
            f"{style.wrap(str(moves), *moves_c)}"
        )
        if info.get("unmet_constraints"):
            unmet_txt = "; ".join(info["unmet_constraints"])
            lines.append(f"  {style.wrap('Unmet :', style.BOLD, style.RED)} {style.wrap(unmet_txt, style.RED)}")
        if info.get("reason"):
            reason_c = (style.YELLOW,) if status == "DEGRADED" else (style.DIM,)
            lines.append(f"  {style.wrap('Reason:', style.DIM)} {style.wrap(str(info['reason']), *reason_c)}")
    return "\n".join(lines)


def format_coloured_topology(data: dict, style: AnsiStyle) -> str:
    """Format GET /topology with semantic colours for link UP/DOWN and branch freshness."""
    if not style.enabled:
        return format_topology_summary(data)

    switches = data.get("switches", [])
    hosts = data.get("hosts", {})
    links = data.get("links", [])
    branches = data.get("branches", {})

    mono_ts = data.get("mono_ts")
    lines = [
        f"{style.wrap('Topology snapshot', style.BOLD, style.CYAN)} {style.wrap(f'(mono_ts: {mono_ts})', style.DIM)}",
        f"Switches ({len(switches)}): {switches}",
        f"Hosts ({len(hosts)}): "
        + ", ".join(f"{info['host']}({ip}@s{info['dpid']}:{info['port']})" for ip, info in hosts.items()),
        "",
        style.wrap(f"Core Links ({len(links)}):", style.BOLD, style.CYAN),
    ]
    for item in links:
        is_up = bool(item.get("up"))
        state_tag = style.wrap("[UP]", style.BOLD, style.GREEN) if is_up else style.wrap("[DOWN]", style.BOLD, style.RED)
        lines.append(
            f"  {item['link']:<7} s{item['u']}:{item['u_port']} <-> s{item['v']}:{item['v_port']}  "
            f"bw={item['configured_bw_mbps']} Mbps  {state_tag}"
        )

    lines.append("")
    lines.append(style.wrap("Branches:", style.BOLD, style.CYAN))
    for label, info in branches.items():
        rtt = "-" if info.get("p95_rtt_ms") is None else f"{info['p95_rtt_ms']:.1f} ms"
        loss = "-" if info.get("loss_pct") is None else f"{info['loss_pct']:.2f}%"
        is_up = bool(info.get("up"))
        is_stale = bool(info.get("stale"))
        freshness = "STALE" if is_stale else "FRESH"
        state = "UP" if is_up else "DOWN"
        if not is_up:
            badge = style.wrap(f"[{state}/{freshness}]", style.BOLD, style.RED)
        elif is_stale:
            badge = style.wrap(f"[{state}/{freshness}]", style.BOLD, style.YELLOW)
        else:
            badge = style.wrap(f"[{state}/{freshness}]", style.BOLD, style.GREEN)

        lines.append(
            f"  {style.pad(label, 4, *_branch_codes(style, label))} nodes={info['nodes']} {badge} "
            f"min_bw={info['min_configured_bw_mbps']} Mbps "
            f"(adm={info['admission_bw_mbps']} Mbps) "
            f"p95_rtt={rtt} loss={loss} samples={info.get('samples', 0)}"
        )
    return "\n".join(lines)


def format_coloured_policies(data: dict, style: AnsiStyle) -> str:
    """Format GET /policies with coloured class identifiers and headers."""
    if not style.enabled:
        return format_policies_summary(data)

    mode = str(data.get("mode", "-"))
    mode_c = (style.BOLD, style.GREEN) if mode == "B2" else ((style.BOLD, style.YELLOW) if mode == "B1" else (style.BOLD, style.RED))
    rule = style.wrap("-" * 88, style.DIM)
    cols = style.wrap(
        f"{'Class':<13} {'Demand(Mbps)':<13} {'MaxRTT(ms)':<12} {'MaxLoss(%)':<12} {'Primary':<18} {'Secondary'}",
        style.BOLD,
        style.CYAN,
    )
    lines = [
        f"Mode: {style.wrap(mode, *mode_c)} | Admission Budget Ratio: {data.get('admission_budget_ratio')}",
        rule,
        cols,
        rule,
    ]
    for cid, cfg in data.get("classes", {}).items():
        lines.append(
            f"{style.pad(cid, 13, *_class_codes(style, cid))} "
            f"{cfg['demand_mbps']:<13} {cfg['max_p95_rtt_ms']:<12} "
            f"{cfg['max_loss_pct']:<12} {cfg['primary_preference']:<18} {cfg['secondary_preference']}"
        )
    return "\n".join(lines)


def print_stage_banner(
    style: AnsiStyle,
    stage: int,
    total: int,
    title: str,
    action: str,
    expected: str,
) -> None:
    """Print an eye-catching stage header for classroom live demonstrations."""
    header_raw = f" STAGE {stage} / {total}  |  {title}"
    width = max(86, len(header_raw) + 3)
    top = "╔" + "═" * (width - 2) + "╗"
    mid = "╟" + "─" * (width - 2) + "╢"
    bot = "╚" + "═" * (width - 2) + "╝"

    def box_lines(label: str, body: str, label_codes: tuple[str, ...]) -> list[str]:
        inner_width = width - 2
        avail = max(20, inner_width - 1 - len(label) - 1)
        wrapped = textwrap.wrap(body, width=avail) or [""]
        blank_label = " " * len(label)
        out: list[str] = []
        for idx, chunk in enumerate(wrapped):
            prefix = label if idx == 0 else blank_label
            pad = max(0, inner_width - 1 - len(prefix) - len(chunk))
            styled_prefix = style.wrap(prefix, *label_codes) if idx == 0 else prefix
            out.append(
                style.wrap("║", style.BOLD, style.CYAN)
                + f" {styled_prefix}{chunk}{' ' * pad}"
                + style.wrap("║", style.BOLD, style.CYAN)
            )
        return out

    header_pad = max(0, width - 2 - len(header_raw))
    header_line = (
        style.wrap("║", style.BOLD, style.CYAN)
        + style.wrap(header_raw + (" " * header_pad), style.BOLD, style.WHITE, style.BG_BLUE)
        + style.wrap("║", style.BOLD, style.CYAN)
    )

    print()
    print(style.wrap(top, style.BOLD, style.CYAN))
    print(header_line)
    print(style.wrap(mid, style.CYAN))
    for ln in box_lines("ACTION   : ", action, (style.BOLD, style.YELLOW)):
        print(ln)
    for ln in box_lines("EXPECTED : ", expected, (style.BOLD, style.GREEN)):
        print(ln)
    print(style.wrap(bot, style.BOLD, style.CYAN), flush=True)


def print_callout(
    style: AnsiStyle,
    heading: str,
    bullets: list[str],
    *,
    level: str = "ok",
) -> None:
    """Print a prominent key-observation callout box after each demo action."""
    palette = {
        "ok": (style.GREEN, style.BG_GREEN, style.WHITE),
        "warn": (style.YELLOW, style.BG_YELLOW, style.WHITE),
        "alert": (style.RED, style.BG_RED, style.WHITE),
        "info": (style.CYAN, style.BG_BLUE, style.WHITE),
    }
    border_c, badge_bg, badge_fg = palette.get(level, palette["ok"])
    width = 86
    bar = "━" * width

    print()
    print(style.wrap(bar, style.BOLD, border_c))
    badge = f"  >>> {heading}  "
    print(style.wrap(badge, style.BOLD, badge_fg, badge_bg))
    for item in bullets:
        print(f"  {style.wrap('>>>', style.BOLD, border_c)} {style.wrap(item, style.BOLD)}")
    print(style.wrap(bar, style.BOLD, border_c), flush=True)


def print_showcase_scorecard(style: AnsiStyle, checks: list[tuple[str, bool, str]]) -> None:
    """Print the final PASS/CHECK scorecard across all automated showcase stages."""
    width = 86
    passed = sum(1 for _, ok, _ in checks if ok)
    total = len(checks)
    all_ok = passed == total
    border_c = style.GREEN if all_ok else style.YELLOW

    print()
    print(style.wrap("╔" + "═" * (width - 2) + "╗", style.BOLD, border_c))
    title = f" LIVE DEMO AUTOMATED SHOWCASE SUMMARY   [{passed}/{total} CHECKS PASSED]"
    pad = max(0, width - 2 - len(title))
    bg = style.BG_GREEN if all_ok else style.BG_YELLOW
    print(
        style.wrap("║", style.BOLD, border_c)
        + style.wrap(title + (" " * pad), style.BOLD, style.WHITE, bg)
        + style.wrap("║", style.BOLD, border_c)
    )
    print(style.wrap("╟" + "─" * (width - 2) + "╢", border_c))
    for label, ok, detail in checks:
        tag = style.wrap("[ PASS ]", style.BOLD, style.GREEN) if ok else style.wrap("[CHECK!]", style.BOLD, style.RED)
        print(f"  {tag}  {style.wrap(f'{label:<36}', style.BOLD)}  {detail}")
    print(style.wrap("╚" + "═" * (width - 2) + "╝", style.BOLD, border_c), flush=True)


def print_banner(title: str, style: AnsiStyle | None = None) -> None:
    """Print a visually distinct section header."""
    line = "=" * 84
    if style is not None and style.enabled:
        print(
            f"\n{style.wrap(line, style.BOLD, style.CYAN)}\n"
            f"{style.wrap(title, style.BOLD, style.WHITE)}\n"
            f"{style.wrap(line, style.BOLD, style.CYAN)}",
            flush=True,
        )
    else:
        print(f"\n{line}\n{title}\n{line}", flush=True)


def check_preflight() -> None:
    """Ensure the script runs as root and auto-switch into ~/sdn-venv if needed."""
    ensure_venv_python(("os_ken",))
    if os.name != "posix" or os.geteuid() != 0:
        sys.exit(
            "Error: live_demo.py requires root privileges for Mininet and tc.\n"
            "Run:  sudo python3 scripts/live_demo.py"
        )
    try:
        import os_ken  # noqa: F401
        import mininet  # noqa: F401
    except ImportError as exc:
        sys.exit(
            f"Error: missing required package ({exc}).\n"
            "Ensure ~/sdn-venv exists with os-ken installed, or run:\n"
            "  sudo ~/sdn-venv/bin/python3 scripts/live_demo.py"
        )


def cleanup_mininet(quiet: bool = False) -> None:
    """Clean residual Mininet interfaces and OVS bridges when no network is running."""
    if not quiet:
        print("[cleanup] Running 'mn -c' to clear residual OVS bridges and links...", flush=True)
    subprocess.run(
        ["mn", "-c"],
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=subprocess.DEVNULL if quiet else None,
        check=False,
    )


def parse_transit_counters() -> dict[str, dict[str, int]]:
    """Read packet counts per traffic class across core transit switches s2-s5."""
    counts: dict[str, dict[str, int]] = {}
    cookie_re = re.compile(r"cookie=(0x[0-9a-fA-F]+)")
    packets_re = re.compile(r"n_packets=(\d+)")
    for sw, _ in TRANSIT_SWITCHES:
        row = {"interactive": 0, "bulk": 0, "sensor": 0, "probes": 0}
        try:
            out = subprocess.check_output(
                ["ovs-ofctl", "-O", "OpenFlow13", "--no-names", "dump-flows", sw],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            counts[sw] = row
            continue
        for line in out.splitlines():
            cm = cookie_re.search(line)
            pm = packets_re.search(line)
            if not cm or not pm:
                continue
            cookie = int(cm.group(1), 16)
            pkts = int(pm.group(1))
            if cookie in COOKIE_LABELS:
                row[COOKIE_LABELS[cookie]] += pkts
            elif cookie in PROBE_COOKIES:
                row["probes"] += pkts
        counts[sw] = row
    return counts


def format_counter_table(
    current: dict[str, dict[str, int]],
    previous: dict[str, dict[str, int]] | None = None,
    style: AnsiStyle | None = None,
) -> str:
    """Format a compact transit-switch packet-count table with optional deltas and colours."""
    st = style if style is not None else AnsiStyle(enabled=False)
    header_raw = f"{'Switch':<8} {'Branch':<8} {'Interactive':<18} {'Bulk':<18} {'Sensor':<18} {'Probes'}"
    lines = [
        st.wrap(header_raw, st.BOLD, st.CYAN),
        st.wrap("-" * len(header_raw), st.DIM),
    ]

    def cell(sw: str, key: str, width: int | None = 18) -> str:
        val = current[sw][key]
        if previous is None:
            raw = f"{val:,}"
            codes = (st.BOLD, st.GREEN) if (val > 0 and key != "probes") else ((st.CYAN,) if val > 0 else (st.DIM,))
        else:
            delta = val - previous.get(sw, {}).get(key, 0)
            sign = f" (+{delta:,})" if delta > 0 else (" (0)" if delta == 0 else f" ({delta:,})")
            raw = f"{val:,}{sign}"
            if delta > 0:
                codes = (st.BOLD, st.GREEN) if key != "probes" else (st.CYAN,)
            elif delta < 0:
                codes = (st.BOLD, st.YELLOW)
            elif val == 0:
                codes = (st.DIM,)
            else:
                codes = ()
        if width is None:
            return st.wrap(raw, *codes)
        return st.pad(raw, width, *codes)

    for sw, branch in TRANSIT_SWITCHES:
        lines.append(
            f"{sw:<8} {st.pad(branch, 8, *_branch_codes(st, branch))} "
            f"{cell(sw, 'interactive', 18)} "
            f"{cell(sw, 'bulk', 18)} "
            f"{cell(sw, 'sensor', 18)} "
            f"{cell(sw, 'probes', None)}"
        )
    return "\n".join(lines)


def read_link_oper_state(intf: str) -> str:
    """Return 'UP' or 'DOWN' for a switch interface via sysfs/ip."""
    oper = Path(f"/sys/class/net/{intf}/operstate")
    if oper.is_file():
        state = oper.read_text(encoding="utf-8").strip().upper()
        if state == "UP":
            return "UP"
        if state == "DOWN":
            return "DOWN"
    try:
        out = subprocess.check_output(["ip", "link", "show", "dev", intf], text=True, timeout=2)
        return "UP" if "state UP" in out or ",UP" in out else "DOWN"
    except (OSError, subprocess.SubprocessError):
        return "?"


def format_live_links_table(cfg: dict, style: AnsiStyle | None = None) -> str:
    """Read live kernel tc shaping and link state for all 8 core links with baseline diff highlighting."""
    st = style if style is not None else AnsiStyle(enabled=False)
    header_raw = (
        f"{'Link':<7} {'Branch':<7} {'State':<6} "
        f"{'Fwd(bw/delay/loss)':<26} {'Rev(bw/delay/loss)'}"
    )
    lines = [st.wrap(header_raw, st.BOLD, st.CYAN), st.wrap("-" * 80, st.DIM)]

    def style_tc(intf: str, base_item: dict, width: int | None) -> str:
        try:
            tc = read_tc_state(intf)
            raw = f"{tc['bw_mbps']:.1f}M / {tc['delay_ms']:.2f}ms / {tc['loss_pct']:.2f}%"
            base_bw = float(base_item["bw_mbps"])
            base_delay = float(base_item["delay_ms"])
            base_loss = float(base_item["loss_pct"])
            degraded = (
                tc["bw_mbps"] < base_bw - max(0.2, 0.02 * base_bw)
                or tc["delay_ms"] > base_delay + 0.1
                or tc["loss_pct"] > base_loss + 0.05
            )
            modified = (
                abs(tc["bw_mbps"] - base_bw) > max(0.2, 0.02 * base_bw)
                or abs(tc["delay_ms"] - base_delay) > 0.1
                or abs(tc["loss_pct"] - base_loss) > 0.05
            )
            if degraded:
                codes = (st.BOLD, st.RED)
            elif modified:
                codes = (st.BOLD, st.YELLOW)
            else:
                codes = (st.GREEN,)
        except RuntimeError:
            raw = "unavailable"
            codes = (st.RED,)
        return st.wrap(raw, *codes) if width is None else st.pad(raw, width, *codes)

    for item in cfg["core_links"]:
        fwd_if = f"{item['u']}-eth{item['u_port']}"
        rev_if = f"{item['v']}-eth{item['v_port']}"
        is_up = read_link_oper_state(fwd_if) == "UP" and read_link_oper_state(rev_if) == "UP"
        state = "UP" if is_up else "DOWN"
        state_c = (st.BOLD, st.GREEN) if is_up else (st.BOLD, st.RED)
        fwd_cell = style_tc(fwd_if, item, 26)
        rev_cell = style_tc(rev_if, item, None)
        lines.append(
            f"{item['link_id']:<7} "
            f"{st.pad(item['branch'], 7, *_branch_codes(st, item['branch']))} "
            f"{st.pad(state, 6, *state_c)} "
            f"{fwd_cell} {rev_cell}"
        )
    return "\n".join(lines)


def dump_raw_flows(switches: tuple[str, ...] = ("s1", "s2", "s3", "s4", "s5", "s6")) -> None:
    """Print raw OpenFlow 1.3 flow tables for the requested OVS switches."""
    for sw in switches:
        print(f"\n=== {sw} ===")
        try:
            out = subprocess.check_output(
                ["ovs-ofctl", "-O", "OpenFlow13", "--no-names", "dump-flows", sw],
                text=True,
                timeout=3,
            )
            print(out.rstrip())
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Failed to dump flows for {sw}: {exc}")


def run_link_control(
    link: str,
    *,
    bw: float | None = None,
    delay_ms: float | None = None,
    loss_pct: float | None = None,
    direction: str = "both",
    style: AnsiStyle | None = None,
) -> bool:
    """Invoke topology/link_control.py and stream its verification output."""
    st = style if style is not None else AnsiStyle(enabled=False)
    cmd = [sys.executable, str(ROOT / "topology" / "link_control.py"), "--link", link, "--direction", direction]
    if bw is not None:
        cmd.extend(["--bw", f"{bw:g}"])
    if delay_ms is not None:
        cmd.extend(["--delay", f"{delay_ms:g}ms"])
    if loss_pct is not None:
        cmd.extend(["--loss", f"{loss_pct:g}"])

    print(st.wrap(f"\n$ {' '.join(cmd)}", st.DIM), flush=True)
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=15)
    if res.stdout.strip():
        for raw_line in res.stdout.strip().splitlines():
            if "[VERIFIED]" in raw_line:
                raw_line = raw_line.replace("[VERIFIED]", st.wrap("[VERIFIED]", st.BOLD, st.GREEN))
            elif "[MISMATCH]" in raw_line:
                raw_line = raw_line.replace("[MISMATCH]", st.wrap("[MISMATCH]", st.BOLD, st.RED))
            if "HTTP 200" in raw_line:
                raw_line = raw_line.replace("HTTP 200", st.wrap("HTTP 200", st.BOLD, st.GREEN))
            print(raw_line, flush=True)
    if res.stderr.strip():
        print(st.wrap(res.stderr.strip(), st.RED), file=sys.stderr, flush=True)
    return res.returncode == 0


def countdown(seconds: float, reason: str) -> None:
    """Wait for controller convergence while printing a compact countdown."""
    total = int(round(seconds))
    for remaining in range(total, 0, -1):
        print(f"\r[{reason}] waiting {remaining}s ... ", end="", flush=True)
        time.sleep(1.0)
    print(f"\r[{reason}] done.                    ", flush=True)


class DemoSession:
    """Manage one complete isolated Mininet + controller + workload live session."""

    def __init__(
        self,
        *,
        mode: str,
        duration_s: int,
        session_dir: Path,
        run_workloads: bool = True,
        run_pingall: bool = True,
        style: AnsiStyle | None = None,
    ) -> None:
        self.mode = mode
        self.duration_s = duration_s
        self.session_dir = session_dir
        self.run_workloads = run_workloads
        self.run_pingall = run_pingall
        self.style = style if style is not None else AnsiStyle(enabled=True)
        self.stack = ExitStack()
        self.cfg = load(ROOT / "config" / "scenarios.json")
        self.policies = load(ROOT / "config" / "policies.json")
        self.net = None
        self.base = ""
        self.services: Services | None = None
        self.started_mono = 0.0
        self.last_counters: dict[str, dict[str, int]] | None = None

        # Track interactive toggle states for convenient one-key scenario demos.
        self.p1_delay_degraded = False
        self.p2_bw_degraded = False
        self.p3_loss_degraded = False
        self.infeasible_active = False
        self.down_links: set[str] = set()
        self.bulk_round = 1
        self.bulk_rate_mbps = float(
            next(c["demand_mbps"] for c in self.policies["classes"] if c["class_id"] == "bulk")
        )

    def start(self) -> None:
        """Start controller, topology, probes, relay, and concurrent workloads."""
        self.session_dir.mkdir(parents=True, exist_ok=False)
        for name in ("policies.json", "scenarios.json"):
            (self.session_dir / name).write_bytes((ROOT / "config" / name).read_bytes())

        print_banner(f"Starting Live Demo Session — Mode {self.mode} (duration {self.duration_s}s)", self.style)
        print(f"[1/6] Launching integrated OS-Ken controller ({self.mode}) + Mininet topology...", flush=True)
        self.net, self.base = start_network(
            ROOT, self.policies, self.cfg, self.mode, self.session_dir, self.stack
        )
        print("      Topology discovered: 6 switches, 6 hosts, 8 core links UP.", flush=True)

        if self.run_pingall:
            print("[2/6] Verifying baseline reachability (pingall with 1-retry for P1 0.5% loss)...", flush=True)
            pings = ping_all(self.net, self.session_dir, max_attempts=2)
            ok = pings["sent"] - pings["failed"]
            print(f"      Connectivity: {ok}/{pings['sent']} ordered host pairs reachable.", flush=True)
        else:
            print("[2/6] Skipping pingall (--no-pingall).", flush=True)

        self.services = Services(self.net, self.session_dir, self.stack)
        hosts = {c["class_id"]: c for c in self.policies["classes"]}
        inter = hosts["interactive"]
        probe_dir = self.session_dir / "probes"
        bulk_dir = self.session_dir / "bulk"
        sensor_dir = self.session_dir / "sensor"
        probe_args = ("--run-dir", probe_dir, "--config", self.session_dir / "policies.json")

        # Keep server and relay deadlines well past client duration to prevent premature expiry.
        server_max_s = self.duration_s + 120
        probe_client_s = self.duration_s + 60

        print("[3/6] Starting pinned branch probes (P1-P4) and application servers...", flush=True)
        self.services.launch(
            "probe-server", inter["dst_host"], "probes.py", "server", *probe_args,
            "--bind", inter["dst_ip"], "--peer", inter["src_ip"], "--max-seconds", server_max_s,
        )
        self.services.ready("probe-server", "READY")

        if self.run_workloads:
            endpoint(self.services, inter, "interactive_udp.py", "server", "interactive-server")
            endpoint(
                self.services, hosts["bulk"], "bulk_iperf.py", "server", "bulk-server",
                "--run-dir", bulk_dir, "--max-seconds", server_max_s,
            )
            endpoint(
                self.services, hosts["sensor"], "sensor_udp.py", "server", "sensor-server",
                "--run-dir", sensor_dir, "--max-seconds", server_max_s,
            )
            for label in ("interactive-server", "bulk-server", "sensor-server"):
                self.services.ready(label, "Listening on ")

        print("[4/6] Starting calibrated probe client + host relay (~8-10 s calibration)...", flush=True)
        self.services.launch(
            "probe-client", inter["src_host"], "probes.py", "client", *probe_args,
            "--bind", inter["src_ip"], "--peer", inter["dst_ip"],
            "--duration", probe_client_s, "--calibrate",
        )
        self.services.launch(
            "probe-relay", None, "probes.py", "relay", *probe_args,
            "--url", self.base, "--max-seconds", server_max_s,
            "--full-windows", "--after-calibration",
        )
        marker = probe_dir / "timed-start.json"
        wait_for(
            marker.is_file,
            f"Probe calibration did not finish in time. See {self.session_dir / 'probe-client.log'}.",
            seconds=25,
        )

        print(f"[5/6] Waiting for controller ({self.mode}) to complete initial route assignment...", flush=True)

        def all_assigned() -> bool:
            try:
                routes = request(self.base, "/routes")
            except (OSError, urllib.error.URLError):
                return False
            classes = routes.get("classes", {})
            # B0 may legitimately report DEGRADED on P1, so wait until INITIALIZING finishes.
            return len(classes) == 3 and all(
                info.get("status") not in (None, "INITIALIZING") and info.get("branch_id")
                for info in classes.values()
            )

        wait_for(
            all_assigned,
            f"Controller did not finish initial routing. See {self.session_dir / 'controller.log'}.",
            seconds=20,
        )

        if self.run_workloads:
            print(f"[6/6] Launching 3 concurrent workloads for {self.duration_s} s...", flush=True)
            endpoint(
                self.services, inter, "interactive_udp.py", "client", "interactive-client",
                "--duration", self.duration_s, "--log", self.session_dir / "interactive.csv",
            )
            endpoint(
                self.services, hosts["bulk"], "bulk_iperf.py", "client", "bulk-client",
                "--duration", self.duration_s, "--rate-mbps", hosts["bulk"]["demand_mbps"],
                "--max-seconds", self.duration_s + 60, "--run-dir", bulk_dir,
            )
            endpoint(
                self.services, hosts["sensor"], "sensor_udp.py", "client", "sensor-client",
                "--duration", self.duration_s, "--run-dir", sensor_dir,
            )
            time.sleep(1.5)
        else:
            print("[6/6] Skipping application workloads (--no-workloads).", flush=True)

        self.started_mono = time.monotonic()
        self.last_counters = parse_transit_counters()
        print(self.style.wrap("\nLive Demo environment is READY.\n", self.style.BOLD, self.style.GREEN), flush=True)
        self.show_routes()

    def elapsed_s(self) -> int:
        return max(0, int(time.monotonic() - self.started_mono))

    def get_routes(self) -> dict:
        """Return the live GET /routes JSON payload."""
        return request(self.base, "/routes")

    def show_routes(self) -> dict | None:
        """Query and print GET /routes."""
        try:
            data = self.get_routes()
            print(format_coloured_routes(data, self.style), flush=True)
            return data
        except (OSError, urllib.error.URLError) as exc:
            print(self.style.wrap(f"Error querying /routes: {exc}", self.style.RED), flush=True)
            return None

    def show_dashboard(self, include_raw_flows: bool = False) -> None:
        """Print topology, policies, active routes, and transit-switch counters."""
        print_banner(f"Status Dashboard — Mode {self.mode} (elapsed {self.elapsed_s()}s)", self.style)
        try:
            print(format_coloured_topology(request(self.base, "/topology"), self.style), flush=True)
            print()
            print(format_coloured_policies(request(self.base, "/policies"), self.style), flush=True)
            print()
            print(format_coloured_routes(request(self.base, "/routes"), self.style), flush=True)
        except (OSError, urllib.error.URLError) as exc:
            print(self.style.wrap(f"Error querying controller REST API: {exc}", self.style.RED), flush=True)

        print(self.style.wrap("\nLive Core Link Kernel Parameters (tc):", self.style.BOLD, self.style.CYAN))
        print(format_live_links_table(self.cfg, self.style), flush=True)

        print(self.style.wrap("\nCore Transit Switch Packet Counters (delta since previous check):", self.style.BOLD, self.style.CYAN))
        current = parse_transit_counters()
        print(format_counter_table(current, self.last_counters, self.style), flush=True)
        self.last_counters = current
        if include_raw_flows:
            dump_raw_flows()

    def set_link_up_down(self, link_id: str, up: bool) -> bool:
        """Bring a core link administratively UP or DOWN inside Mininet."""
        match = next((item for item in self.cfg["core_links"] if item["link_id"] == link_id), None)
        if match is None or self.net is None:
            print(f"Unknown link '{link_id}'.", flush=True)
            return False
        status_word = "up" if up else "down"
        print(f"\nSetting link {link_id} ({match['u']} <-> {match['v']}) {status_word.upper()}...", flush=True)
        self.net.configLinkStatus(match["u"], match["v"], status_word)
        if up:
            self.down_links.discard(link_id)
        else:
            self.down_links.add(link_id)
        return True

    def restart_bulk_rate(self, rate_mbps: float) -> None:
        """Restart the live bulk iperf3 flow at a new offered rate without stopping other traffic."""
        if not self.run_workloads or self.services is None:
            print("Workloads are disabled in this session (--no-workloads).", flush=True)
            return
        if rate_mbps <= 0:
            print("Rate must be positive.", flush=True)
            return
        hosts = {c["class_id"]: c for c in self.policies["classes"]}
        bulk_cfg = hosts["bulk"]
        remaining = max(60, self.duration_s - self.elapsed_s())

        # Stop any active bulk client and server cleanly before spawning the new transfer.
        for key in list(self.services.procs):
            if key.startswith("bulk-client") or key.startswith("bulk-server"):
                stop_process(self.services.procs[key])
        time.sleep(0.5)

        self.bulk_round += 1
        bulk_dir = self.session_dir / f"bulk-r{self.bulk_round}"
        srv_label = f"bulk-server-r{self.bulk_round}"
        cli_label = f"bulk-client-r{self.bulk_round}"
        print(f"\nRestarting bulk TCP workload (h2 -> h5) at {rate_mbps:g} Mbps for {remaining}s...", flush=True)
        endpoint(
            self.services, bulk_cfg, "bulk_iperf.py", "server", srv_label,
            "--run-dir", bulk_dir, "--max-seconds", remaining + 120,
        )
        self.services.ready(srv_label, "Listening on ")
        endpoint(
            self.services, bulk_cfg, "bulk_iperf.py", "client", cli_label,
            "--duration", remaining, "--rate-mbps", rate_mbps,
            "--max-seconds", remaining + 60, "--run-dir", bulk_dir,
        )
        self.bulk_rate_mbps = rate_mbps
        print(f"Bulk TCP workload now running at {rate_mbps:g} Mbps.", flush=True)

    def show_after_action(self, wait_s: float, label: str, before: dict[str, dict[str, int]]) -> None:
        """Wait for convergence and display updated routes plus counter deltas."""
        if wait_s > 0:
            countdown(wait_s, label)
        print()
        self.show_routes()
        # Sample briefly after routing settles so the new transit switch shows live packet increments.
        time.sleep(1.0)
        after = parse_transit_counters()
        print(self.style.wrap("\nCore Transit Switch Packet Counters (delta across this step):", self.style.BOLD, self.style.CYAN))
        print(format_counter_table(after, before, self.style), flush=True)
        self.last_counters = after

    def set_policy(self, class_id: str, updates: dict[str, object]) -> dict | None:
        """Update a class policy via PUT /policies/{class_id} and display the result."""
        print(self.style.wrap(f"\nPUT /policies/{class_id}  payload={json.dumps(updates)}", self.style.DIM), flush=True)
        try:
            data = request(self.base, f"/policies/{class_id}", payload=updates)
            print(format_coloured_routes(data, self.style), flush=True)
            return data
        except (OSError, urllib.error.URLError) as exc:
            print(self.style.wrap(f"Policy update failed: {exc}", self.style.RED), flush=True)
            return None

    def show_decisions(self, limit: int = 15) -> None:
        """Print the tail of route_decisions.jsonl in a readable format."""
        path = self.session_dir / "route_decisions.jsonl"
        print_banner(f"Recent Route Decisions ({path})", self.style)
        if not path.is_file():
            print("No route_decisions.jsonl written yet.", flush=True)
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        if not lines:
            print("route_decisions.jsonl is empty.", flush=True)
            return
        branch_by_nodes = {
            tuple(spec["nodes"]): label
            for label, spec in self.policies["probe_branches"].items()
        }

        def fmt_path(nodes: list[int] | None) -> str:
            if not nodes:
                return "-"
            return branch_by_nodes.get(tuple(nodes), str(nodes))

        st = self.style
        event_palette = {
            "ROUTE_CHANGED": (st.BOLD, st.CYAN),
            "RECOVERED": (st.BOLD, st.GREEN),
            "DEGRADED": (st.BOLD, st.RED),
            "ROUTE_INITIALIZED": (st.DIM, st.CYAN),
            "POLICY_UPDATED": (st.YELLOW,),
        }
        for raw in lines[-limit:]:
            try:
                row = json.loads(raw)
                event = str(row.get("event", "-"))
                cls = str(row.get("class_id", "-"))
                old_b = fmt_path(row.get("old_path"))
                new_b = fmt_path(row.get("new_path"))
                status = str(row.get("status", "-"))
                reason = str(row.get("reason", ""))
                ts = row.get("wall_time") or f"mono={row.get('mono_ts', 0):.1f}"
                print(
                    f"  {st.wrap(f'[{ts}]', st.DIM)} "
                    f"{st.pad(event, 17, *event_palette.get(event, ()))} "
                    f"{st.pad(cls, 11, *_class_codes(st, cls))} "
                    f"{st.pad(old_b, 3, *_branch_codes(st, old_b), align='>')} -> "
                    f"{st.pad(new_b, 3, *_branch_codes(st, new_b))} "
                    f"({st.pad(status, 8, *_status_codes(st, status))})  {reason}"
                )
            except json.JSONDecodeError:
                print(f"  {raw}")

    def reset_links_and_policies(self) -> None:
        """Restore all 8 core links (including UP state) and all 3 class policies to defaults."""
        print_banner("Resetting all core links and class policies to baseline defaults", self.style)
        for link_id in sorted(self.down_links):
            self.set_link_up_down(link_id, up=True)
        for link in self.cfg["core_links"]:
            run_link_control(
                link["link_id"],
                bw=link["bw_mbps"],
                delay_ms=link["delay_ms"],
                loss_pct=link["loss_pct"],
                direction="both",
                style=self.style,
            )
        for cls in self.policies["classes"]:
            self.set_policy(
                cls["class_id"],
                {
                    "demand_mbps": cls["demand_mbps"],
                    "min_goodput_mbps": cls["min_goodput_mbps"],
                    "max_p95_rtt_ms": cls["max_p95_rtt_ms"],
                    "max_loss_pct": cls["max_loss_pct"],
                    "primary_preference": cls["primary_preference"],
                    "secondary_preference": cls["secondary_preference"],
                },
            )
        self.p1_delay_degraded = False
        self.p2_bw_degraded = False
        self.p3_loss_degraded = False
        self.infeasible_active = False
        print(
            "\nNote: in B2 mode, non-revertive Tier 2 intentionally keeps healthy flows on P4.\n"
            "Use option [0] and choose B2 if you want a completely fresh P1/P2/P3 initial state.",
            flush=True,
        )

    def close(self) -> None:
        """Stop all background workloads, Mininet topology, and controller cleanly."""
        print(f"\n[teardown] Stopping session ({self.mode})...", flush=True)
        self.stack.close()
        time.sleep(0.5)


def prompt_float(label: str) -> float | None:
    """Prompt for an optional numeric value; blank input returns None."""
    raw = input(f"  {label} (blank to keep current): ").strip()
    if not raw:
        return None
    raw = raw.lower().removesuffix("ms").removesuffix("mbps").removesuffix("%").strip()
    try:
        return float(raw)
    except ValueError:
        print(f"  Invalid number: {raw!r}; ignoring.")
        return None


def handle_link_editor(session: DemoSession) -> None:
    """Interactively inspect and modify any core link parameter or UP/DOWN state."""
    print_banner("Live Core Link Parameter Editor", session.style)
    print(format_live_links_table(session.cfg, session.style), flush=True)
    print(
        "\nActions:\n"
        "  [a] Edit bw / delay / loss on any core link (tc + controller notification)\n"
        "  [b] Bring a core link DOWN or UP (simulate hard link failure / recovery)\n"
        "  [c] Restore one core link to its scenarios.json baseline",
        flush=True,
    )
    sub = input("Choose [a/b/c] (Enter to cancel): ").strip().lower()
    valid = [item["link_id"] for item in session.cfg["core_links"]]

    if sub == "a":
        link = input(f"  Link ID ({', '.join(valid)}) [default s1-s2]: ").strip() or "s1-s2"
        if link not in valid:
            print(f"  Unknown link '{link}'.")
            return
        bw = prompt_float("Bandwidth in Mbps")
        delay = prompt_float("One-way delay in ms")
        loss = prompt_float("Loss in percent")
        if bw is None and delay is None and loss is None:
            print("  No metric supplied; cancelled.")
            return
        direction = input("  Direction [both/forward/reverse] (default both): ").strip().lower() or "both"
        if direction not in ("both", "forward", "reverse"):
            print("  Invalid direction; using 'both'.")
            direction = "both"
        wait_override = prompt_float("Wait seconds before reading routes (blank for auto 5-6s)")
        before = parse_transit_counters()
        if run_link_control(link, bw=bw, delay_ms=delay, loss_pct=loss, direction=direction, style=session.style):
            wait_s = wait_override if wait_override is not None else (6.0 if loss is not None else 5.0)
            session.show_after_action(wait_s, "waiting for policy evaluation", before)

    elif sub == "b":
        link = input(f"  Link ID ({', '.join(valid)}) [default s1-s2]: ").strip() or "s1-s2"
        if link not in valid:
            print(f"  Unknown link '{link}'.")
            return
        state = input("  Target state [down/up]: ").strip().lower()
        if state not in ("down", "up"):
            print("  Cancelled; expected 'down' or 'up'.")
            return
        before = parse_transit_counters()
        if session.set_link_up_down(link, up=(state == "up")):
            session.show_after_action(5.0, "waiting for LLDP / policy convergence", before)

    elif sub == "c":
        link = input(f"  Link ID to restore ({', '.join(valid)}): ").strip()
        spec = next((item for item in session.cfg["core_links"] if item["link_id"] == link), None)
        if spec is None:
            print(f"  Unknown link '{link}'.")
            return
        before = parse_transit_counters()
        if link in session.down_links:
            session.set_link_up_down(link, up=True)
        if run_link_control(
            link,
            bw=spec["bw_mbps"],
            delay_ms=spec["delay_ms"],
            loss_pct=spec["loss_pct"],
            direction="both",
            style=session.style,
        ):
            session.show_after_action(5.0, "verifying routes after link restore", before)


def handle_policy_and_runtime_editor(session: DemoSession) -> None:
    """Interactively edit class QoS policies, workload rates, or inspect logs/flows."""
    print_banner("Live Policy, Workload & Diagnostics Editor", session.style)
    print(
        "Actions:\n"
        "  [a] Edit class QoS policy (max_rtt, max_loss, demand, min_goodput, preferences)\n"
        f"  [b] Change live bulk TCP offered rate (current: {session.bulk_rate_mbps:g} Mbps)\n"
        "  [c] Show recent route decisions (route_decisions.jsonl)\n"
        "  [d] Dump full raw OpenFlow 1.3 flow tables (s1-s6)",
        flush=True,
    )
    sub = input("Choose [a/b/c/d] (Enter to cancel): ").strip().lower()

    if sub == "a":
        try:
            print(session.style.wrap("\nCurrent Policies:", session.style.BOLD, session.style.CYAN))
            print(format_coloured_policies(request(session.base, "/policies"), session.style), flush=True)
        except (OSError, urllib.error.URLError) as exc:
            print(f"Could not fetch current policies: {exc}")
        cls = input("\n  Class [interactive/bulk/sensor] (default interactive): ").strip().lower() or "interactive"
        if cls not in ("interactive", "bulk", "sensor"):
            print(f"  Unknown class '{cls}'.")
            return
        updates: dict[str, object] = {}
        rtt = prompt_float("max_p95_rtt_ms")
        loss = prompt_float("max_loss_pct")
        demand = prompt_float("demand_mbps")
        goodput = prompt_float("min_goodput_mbps")
        pref_hint = "/".join(PREFERENCE_CHOICES)
        primary = input(f"  primary_preference [{pref_hint}] (blank to keep): ").strip().lower()
        secondary = input(f"  secondary_preference [{pref_hint}] (blank to keep): ").strip().lower()
        if rtt is not None:
            updates["max_p95_rtt_ms"] = rtt
        if loss is not None:
            updates["max_loss_pct"] = loss
        if demand is not None:
            updates["demand_mbps"] = demand
        if goodput is not None:
            updates["min_goodput_mbps"] = goodput
        if primary:
            if primary in PREFERENCE_CHOICES:
                updates["primary_preference"] = primary
            else:
                print(f"  Ignoring invalid primary_preference {primary!r}.")
        if secondary:
            if secondary in PREFERENCE_CHOICES:
                updates["secondary_preference"] = secondary
            else:
                print(f"  Ignoring invalid secondary_preference {secondary!r}.")
        if not updates:
            print("  No field supplied; cancelled.")
            return
        before = parse_transit_counters()
        session.set_policy(cls, updates)
        time.sleep(1.5)
        after = parse_transit_counters()
        print(session.style.wrap("\nCore Transit Switch Packet Counters (delta):", session.style.BOLD, session.style.CYAN))
        print(format_counter_table(after, before, session.style), flush=True)
        session.last_counters = after

    elif sub == "b":
        rate = prompt_float(f"New bulk TCP offered rate in Mbps (current {session.bulk_rate_mbps:g})")
        if rate is None:
            print("  Cancelled.")
            return
        session.restart_bulk_rate(rate)
        sync = input("  Also update bulk policy demand_mbps to match? [y/N]: ").strip().lower()
        if sync == "y":
            session.set_policy("bulk", {"demand_mbps": rate})

    elif sub == "c":
        session.show_decisions(limit=20)

    elif sub == "d":
        dump_raw_flows()


def _fmt_obs_metric(info: dict, key: str, suffix: str = "", digits: int = 1) -> str:
    val = (info.get("observed_metrics") or {}).get(key)
    if val is None:
        return "-"
    return f"{val:.{digits}f}{suffix}"


def _wait_for_stage_settle(
    session: DemoSession,
    predicate,
    *,
    min_wait_s: float,
    max_wait_s: float,
    reason: str,
) -> dict:
    """Wait at least min_wait_s, then poll until predicate(routes) passes or max_wait_s expires."""
    countdown(min_wait_s, reason)
    deadline = time.monotonic() + max(0.0, max_wait_s - min_wait_s)
    routes = session.get_routes()
    while not predicate(routes) and time.monotonic() < deadline:
        remaining = max(1, int(round(deadline - time.monotonic())))
        print(
            f"\r[waiting for 5 s probe window to clear handover transient: <= {remaining}s] ",
            end="",
            flush=True,
        )
        time.sleep(0.5)
        try:
            routes = session.get_routes()
        except (OSError, urllib.error.URLError):
            continue
    print("\r" + (" " * 78) + "\r", end="", flush=True)
    return routes


def _wait_between_stages(style: AnsiStyle, step_mode: bool, pause_s: float, next_label: str) -> bool:
    """Pause between showcase stages; return False if operator cancels."""
    if step_mode:
        prompt = style.wrap(
            f"\n[Press ENTER for {next_label}, or type 'q' to return to menu]: ",
            style.BOLD,
            style.MAGENTA,
        )
        try:
            ans = input(prompt).strip().lower()
        except EOFError:
            return False
        return ans != "q"
    if pause_s > 0:
        countdown(pause_s, f"next: {next_label}")
    return True


def run_automated_showcase(
    session: DemoSession,
    style: AnsiStyle,
    *,
    step_mode: bool = False,
    pause_s: float = 3.5,
) -> bool:
    """Run a prominent 7-stage guided showcase; return True when Stage 7 completes."""
    total_stages = 7
    checks: list[tuple[str, bool, str]] = []

    if session.mode != "B2":
        print_callout(
            style,
            f"MODE WARNING: CURRENT MODE IS {session.mode}",
            [
                "The automated adaptive showcase expects mode B2 (adaptive application-aware routing).",
                "Use menu option [0] to switch to B2 first if you want dynamic rerouting demonstrated.",
            ],
            level="warn",
        )
        return False

    # Ensure links and policies start from clean baseline values before Stage 1.
    if (
        session.p1_delay_degraded
        or session.p2_bw_degraded
        or session.p3_loss_degraded
        or session.infeasible_active
        or session.down_links
    ):
        print(style.wrap("\n[pre-stage] Restoring links & policies to baseline before showcase...", style.DIM))
        session.reset_links_and_policies()
        time.sleep(2.0)

    # ------------------------------------------------------------------
    # Stage 1: Baseline steady-state separation
    # ------------------------------------------------------------------
    print_stage_banner(
        style,
        1,
        total_stages,
        "BASELINE STEADY-STATE APPLICATION SEPARATION",
        "Inspect live topology, policies, active routes & 2 s OVS data-plane deltas",
        "All 3 classes ACTIVE on isolated branches (P1 / P2 / P3) with live packet counts",
    )
    before_c = parse_transit_counters()
    time.sleep(2.0)
    routes_1 = session.show_routes() or {}
    after_c = parse_transit_counters()
    print(style.wrap("\nCore Transit Switch Packet Counters (2 s live delta):", style.BOLD, style.CYAN))
    print(format_counter_table(after_c, before_c, style), flush=True)
    session.last_counters = after_c

    c1 = routes_1.get("classes", {})
    b_int, b_blk, b_sen = (
        c1.get("interactive", {}).get("branch_id", "-"),
        c1.get("bulk", {}).get("branch_id", "-"),
        c1.get("sensor", {}).get("branch_id", "-"),
    )
    ok_1 = (
        len({b_int, b_blk, b_sen}) == 3
        and all(c1.get(k, {}).get("status") == "ACTIVE" for k in ("interactive", "bulk", "sensor"))
    )
    checks.append(("Stage 1: Steady Separation", ok_1, f"interactive={b_int}, bulk={b_blk}, sensor={b_sen}"))
    print_callout(
        style,
        "KEY OBSERVATION — STAGE 1: BASELINE TRAFFIC SEPARATION",
        [
            f"Interactive (UDP 5001) -> {b_int} [{c1.get('interactive', {}).get('status', '-')}]  "
            f"RTT={_fmt_obs_metric(c1.get('interactive', {}), 'p95_rtt_ms', ' ms')}  "
            f"OVS {SWITCH_BY_BRANCH.get(b_int, '?')} delta: "
            f"+{after_c.get(SWITCH_BY_BRANCH.get(b_int, 's2'), {}).get('interactive', 0) - before_c.get(SWITCH_BY_BRANCH.get(b_int, 's2'), {}).get('interactive', 0):,} pkts",
            f"Bulk        (TCP 5002) -> {b_blk} [{c1.get('bulk', {}).get('status', '-')}]  "
            f"Avail={_fmt_obs_metric(c1.get('bulk', {}), 'avail_bw_mbps', ' Mbps')}  "
            f"OVS {SWITCH_BY_BRANCH.get(b_blk, '?')} delta: "
            f"+{after_c.get(SWITCH_BY_BRANCH.get(b_blk, 's3'), {}).get('bulk', 0) - before_c.get(SWITCH_BY_BRANCH.get(b_blk, 's3'), {}).get('bulk', 0):,} pkts",
            f"Sensor      (UDP 5003) -> {b_sen} [{c1.get('sensor', {}).get('status', '-')}]  "
            f"Loss={_fmt_obs_metric(c1.get('sensor', {}), 'loss_pct', '%', 2)}  "
            f"OVS {SWITCH_BY_BRANCH.get(b_sen, '?')} delta: "
            f"+{after_c.get(SWITCH_BY_BRANCH.get(b_sen, 's4'), {}).get('sensor', 0) - before_c.get(SWITCH_BY_BRANCH.get(b_sen, 's4'), {}).get('sensor', 0):,} pkts",
            "Reserve branch P4 (s5) carries probes only and stays ready for failover.",
        ],
        level="ok" if ok_1 else "alert",
    )

    if not _wait_between_stages(style, step_mode, pause_s, "Stage 2 (Scenario 4: P1 delay)"):
        return False

    # ------------------------------------------------------------------
    # Stage 2: Scenario 4 — Degrade P1 delay (2 ms -> 20 ms)
    # ------------------------------------------------------------------
    print_stage_banner(
        style,
        2,
        total_stages,
        "SCENARIO 4: P1 DELAY DEGRADATION (s1-s2: 2 ms -> 20 ms)",
        "Inject +18 ms/hop delay on s1-s2 (both directions) via tc netem",
        "2-check hysteresis confirms violation -> Interactive moves to P4 (~4 s); Bulk/Sensor untouched",
    )
    before_r2 = session.get_routes().get("classes", {})
    before_c2 = parse_transit_counters()
    if run_link_control("s1-s2", delay_ms=20.0, direction="both", style=style):
        session.p1_delay_degraded = True
    countdown(5.5, "waiting for 2-check confirmation & Barrier migration")
    routes_2 = session.show_routes() or {}
    time.sleep(1.5)
    after_c2 = parse_transit_counters()
    print(style.wrap("\nCore Transit Switch Packet Counters (delta across switchover):", style.BOLD, style.CYAN))
    print(format_counter_table(after_c2, before_c2, style), flush=True)
    session.last_counters = after_c2

    c2 = routes_2.get("classes", {})
    i_old = before_r2.get("interactive", {}).get("branch_id", "-")
    i_new = c2.get("interactive", {}).get("branch_id", "-")
    i_moves_old = before_r2.get("interactive", {}).get("switch_count", 0)
    i_moves_new = c2.get("interactive", {}).get("switch_count", 0)
    s5_int_delta = after_c2["s5"]["interactive"] - before_c2["s5"]["interactive"]
    bulk_undisturbed = (
        c2.get("bulk", {}).get("switch_count", 0) == before_r2.get("bulk", {}).get("switch_count", 0)
    )
    sensor_undisturbed = (
        c2.get("sensor", {}).get("switch_count", 0) == before_r2.get("sensor", {}).get("switch_count", 0)
    )
    ok_2 = (
        i_new == "P4"
        and c2.get("interactive", {}).get("status") == "ACTIVE"
        and bulk_undisturbed
        and sensor_undisturbed
    )
    checks.append(
        ("Stage 2: Scenario 4 (P1 Delay)", ok_2, f"interactive {i_old} -> {i_new}, s5 delta=+{s5_int_delta:,} pkts")
    )
    print_callout(
        style,
        "KEY OBSERVATION — STAGE 2: ADAPTIVE FAILOVER TO BACKUP BRANCH P4",
        [
            f"ROUTE SWITCHED: interactive moved {i_old} -> {i_new} (Moves: {i_moves_old} -> {i_moves_new}, Status: {c2.get('interactive', {}).get('status', '-')})",
            f"IMPROVED QOS  : interactive p95 RTT = {_fmt_obs_metric(c2.get('interactive', {}), 'p95_rtt_ms', ' ms')} (<= 38 ms), "
            f"Loss = {_fmt_obs_metric(c2.get('interactive', {}), 'loss_pct', '%', 2)}",
            f"DATA PLANE    : backup switch s5 (P4) forwarded +{s5_int_delta:,} live interactive packets!",
            f"ZERO IMPACT   : bulk stayed on {c2.get('bulk', {}).get('branch_id', '-')} (undisturbed={bulk_undisturbed}); "
            f"sensor stayed on {c2.get('sensor', {}).get('branch_id', '-')} (undisturbed={sensor_undisturbed})",
        ],
        level="ok" if ok_2 else "alert",
    )

    if not _wait_between_stages(style, step_mode, pause_s, "Stage 3 (Scenario 5: P1 recovery)"):
        return False

    # ------------------------------------------------------------------
    # Stage 3: Scenario 5 — Restore P1 delay (20 ms -> 2 ms) & 0 flapping
    # ------------------------------------------------------------------
    print_stage_banner(
        style,
        3,
        total_stages,
        "SCENARIO 5: P1 RECOVERY & ANTI-FLAPPING STABILITY",
        "Restore s1-s2 delay back to baseline 2 ms (both directions)",
        "Non-revertive Tier 2 keeps healthy Interactive on P4 -> 0 recovery flaps",
    )
    before_r3 = session.get_routes().get("classes", {})
    before_c3 = parse_transit_counters()
    if run_link_control("s1-s2", delay_ms=2.0, direction="both", style=style):
        session.p1_delay_degraded = False
    countdown(6.0, "verifying non-revertive stability (0 flaps)")
    routes_3 = session.show_routes() or {}
    time.sleep(1.0)
    after_c3 = parse_transit_counters()
    print(style.wrap("\nCore Transit Switch Packet Counters (delta during recovery):", style.BOLD, style.CYAN))
    print(format_counter_table(after_c3, before_c3, style), flush=True)
    session.last_counters = after_c3

    c3 = routes_3.get("classes", {})
    flaps = sum(
        c3.get(k, {}).get("switch_count", 0) - before_r3.get(k, {}).get("switch_count", 0)
        for k in ("interactive", "bulk", "sensor")
    )
    ok_3 = c3.get("interactive", {}).get("branch_id") == "P4" and flaps == 0
    checks.append(("Stage 3: Scenario 5 (Recovery)", ok_3, f"interactive stayed on {c3.get('interactive', {}).get('branch_id', '-')}, flaps={flaps}"))
    print_callout(
        style,
        "KEY OBSERVATION — STAGE 3: ZERO ROUTE FLAPPING ON RECOVERY",
        [
            f"STABILITY     : Total route transitions during recovery = {flaps} (target: 0)",
            f"NON-REVERTIVE : interactive remained on healthy P4 (0.00% loss) instead of oscillating back to P1 (0.5% loss)",
            f"DATA PLANE    : s5 (P4) continued forwarding +{after_c3['s5']['interactive'] - before_c3['s5']['interactive']:,} interactive packets smoothly",
        ],
        level="ok" if ok_3 else "alert",
    )

    if not _wait_between_stages(style, step_mode, pause_s, "Stage 4 (Multi-link degradation + UDP co-location)"):
        return False

    # ------------------------------------------------------------------
    # Stage 4: Concurrent multi-link degradation (P1 delay + P2 bandwidth)
    # ------------------------------------------------------------------
    print_stage_banner(
        style,
        4,
        total_stages,
        "CONCURRENT MULTI-LINK FAULT & CONTROLLED UDP CO-LOCATION",
        "Degrade BOTH s1-s2 (delay -> 100 ms) AND s1-s3 (bandwidth -> 10 Mbps)",
        "Interactive vacates P4 to share P3 with Sensor (1.2 <= 12 Mbps); Bulk takes P4; ALL 3 ACTIVE",
    )
    before_c4 = parse_transit_counters()
    if run_link_control("s1-s2", delay_ms=100.0, direction="both", style=style):
        session.p1_delay_degraded = True
    if run_link_control("s1-s3", bw=10.0, direction="both", style=style):
        session.p2_bw_degraded = True

    def stage4_ready(data: dict) -> bool:
        cls = data.get("classes", {})
        i_b = cls.get("interactive", {}).get("branch_id")
        b_b = cls.get("bulk", {}).get("branch_id")
        s_b = cls.get("sensor", {}).get("branch_id")
        return (
            b_b == "P4"
            and i_b == s_b
            and i_b not in (None, "P4")
            and all(cls.get(k, {}).get("status") == "ACTIVE" for k in ("interactive", "bulk", "sensor"))
        )

    _wait_for_stage_settle(
        session,
        stage4_ready,
        min_wait_s=5.5,
        max_wait_s=13.0,
        reason="waiting for global rebalance (UDP co-location on P3 + Bulk on P4)",
    )
    routes_4 = session.show_routes() or {}
    time.sleep(1.5)
    after_c4 = parse_transit_counters()
    print(style.wrap("\nCore Transit Switch Packet Counters (delta under concurrent double fault):", style.BOLD, style.CYAN))
    print(format_counter_table(after_c4, before_c4, style), flush=True)
    session.last_counters = after_c4

    c4 = routes_4.get("classes", {})
    i4_b = c4.get("interactive", {}).get("branch_id", "-")
    b4_b = c4.get("bulk", {}).get("branch_id", "-")
    s4_b = c4.get("sensor", {}).get("branch_id", "-")
    all_active_4 = all(c4.get(k, {}).get("status") == "ACTIVE" for k in ("interactive", "bulk", "sensor"))
    ok_4 = all_active_4 and b4_b == "P4" and i4_b == s4_b and i4_b != "P4"
    checks.append(
        ("Stage 4: Double Fault + UDP Share", ok_4, f"interactive+sensor={i4_b}, bulk={b4_b}, all_active={all_active_4}")
    )
    shared_sw = SWITCH_BY_BRANCH.get(i4_b, "s4")
    print_callout(
        style,
        "KEY OBSERVATION — STAGE 4: ALL 3 CLASSES SAVED UNDER DOUBLE CORE FAULT",
        [
            f"UDP SHARING   : interactive + sensor cleanly share {i4_b} (1.0 + 0.2 = 1.2 Mbps <= admission budget)",
            f"TCP ISOLATED  : bulk moved onto dedicated {b4_b} ({_fmt_obs_metric(c4.get('bulk', {}), 'avail_bw_mbps', ' Mbps')} avail >= 25 Mbps); TCP never shares with UDP",
            f"DATA PLANE    : {shared_sw} ({i4_b}) forwarded +{after_c4[shared_sw]['interactive'] - before_c4[shared_sw]['interactive']:,} interactive & "
            f"+{after_c4[shared_sw]['sensor'] - before_c4[shared_sw]['sensor']:,} sensor pkts; "
            f"s5 (P4) forwarded +{after_c4['s5']['bulk'] - before_c4['s5']['bulk']:,} bulk pkts!",
            f"STATUS        : interactive={c4.get('interactive', {}).get('status', '-')}, "
            f"bulk={c4.get('bulk', {}).get('status', '-')}, sensor={c4.get('sensor', {}).get('status', '-')}",
        ],
        level="ok" if ok_4 else "alert",
    )

    print(style.wrap("\n[cleanup] Restoring s1-s2 (2 ms) and s1-s3 (60 Mbps) before Stage 5...", style.DIM))
    if run_link_control("s1-s2", delay_ms=2.0, direction="both", style=style):
        session.p1_delay_degraded = False
    if run_link_control("s1-s3", bw=60.0, direction="both", style=style):
        session.p2_bw_degraded = False
    time.sleep(2.5)

    if not _wait_between_stages(style, step_mode, pause_s, "Stage 5 (Loss spike on P3)"):
        return False

    # ------------------------------------------------------------------
    # Stage 5: Packet loss spike on P3 (s1-s4: 0% -> 5%)
    # ------------------------------------------------------------------
    print_stage_banner(
        style,
        5,
        total_stages,
        "LOSS VARIATION: P3 PACKET LOSS SPIKE (s1-s4: 0% -> 5%)",
        "Inject 5% packet loss on s1-s4 (both directions) via tc netem",
        "5 s loss window detects violation -> Sensor (and any P3 flow) evacuates P3; Bulk stays steady",
    )
    before_c5 = parse_transit_counters()
    if run_link_control("s1-s4", loss_pct=5.0, direction="both", style=style):
        session.p3_loss_degraded = True
    countdown(7.0, "waiting for 5 s loss window & 2-check confirmation")
    routes_5 = session.show_routes() or {}
    time.sleep(1.5)
    after_c5 = parse_transit_counters()
    print(style.wrap("\nCore Transit Switch Packet Counters (delta after P3 loss spike):", style.BOLD, style.CYAN))
    print(format_counter_table(after_c5, before_c5, style), flush=True)
    session.last_counters = after_c5

    c5 = routes_5.get("classes", {})
    s5_b = c5.get("sensor", {}).get("branch_id", "-")
    i5_b = c5.get("interactive", {}).get("branch_id", "-")
    b5_b = c5.get("bulk", {}).get("branch_id", "-")
    s5_loss = (c5.get("sensor", {}).get("observed_metrics") or {}).get("loss_pct")
    ok_5 = (
        s5_b != "P3"
        and all(c5.get(k, {}).get("status") == "ACTIVE" for k in ("interactive", "bulk", "sensor"))
        and (s5_loss is not None and s5_loss <= 0.2)
    )
    checks.append(
        ("Stage 5: Loss Spike Evacuation", ok_5, f"sensor -> {s5_b} (loss={_fmt_obs_metric(c5.get('sensor', {}), 'loss_pct', '%', 2)}), bulk={b5_b}")
    )
    print_callout(
        style,
        "KEY OBSERVATION — STAGE 5: CLEAN EVACUATION FROM LOSSY BRANCH P3",
        [
            f"SENSOR PROTECTED: sensor evacuated P3 -> {s5_b} with measured loss = {_fmt_obs_metric(c5.get('sensor', {}), 'loss_pct', '%', 2)} (<= 0.20%)",
            f"ALL ACTIVE      : interactive={i5_b} [{c5.get('interactive', {}).get('status', '-')}], "
            f"bulk={b5_b} [{c5.get('bulk', {}).get('status', '-')}], sensor={s5_b} [{c5.get('sensor', {}).get('status', '-')}]",
            f"DATA PLANE      : sensor switch {SWITCH_BY_BRANCH.get(s5_b, '?')} ({s5_b}) shows +{after_c5.get(SWITCH_BY_BRANCH.get(s5_b, 's3'), {}).get('sensor', 0) - before_c5.get(SWITCH_BY_BRANCH.get(s5_b, 's3'), {}).get('sensor', 0):,} pkts",
        ],
        level="ok" if ok_5 else "alert",
    )

    print(style.wrap("\n[cleanup] Restoring s1-s4 loss back to 0% before Stage 6...", style.DIM))
    if run_link_control("s1-s4", loss_pct=0.0, direction="both", style=style):
        session.p3_loss_degraded = False
    time.sleep(2.0)

    if not _wait_between_stages(style, step_mode, pause_s, "Stage 6 (Scenario 6: Infeasible constraint)"):
        return False

    # ------------------------------------------------------------------
    # Stage 6: Scenario 6 — Infeasible policy constraint (max_rtt = 5 ms)
    # ------------------------------------------------------------------
    print_stage_banner(
        style,
        6,
        total_stages,
        "SCENARIO 6: INFEASIBLE POLICY (interactive max_rtt -> 5 ms)",
        "PUT /policies/interactive with max_p95_rtt_ms = 5.0 (below physical ~9 ms minimum)",
        "Controller explicitly reports DEGRADED + unmet constraint while retaining best-effort forwarding",
    )
    routes_6_deg = session.set_policy("interactive", {"max_p95_rtt_ms": 5.0}) or {}
    session.infeasible_active = True
    c6 = routes_6_deg.get("classes", {})
    inter_6 = c6.get("interactive", {})
    unmet_6 = "; ".join(inter_6.get("unmet_constraints") or []) or "none"
    deg_ok = (
        inter_6.get("status") == "DEGRADED"
        and bool(inter_6.get("unmet_constraints"))
        and c6.get("bulk", {}).get("status") == "ACTIVE"
        and c6.get("sensor", {}).get("status") == "ACTIVE"
    )
    print_callout(
        style,
        "KEY OBSERVATION — STAGE 6: EXPLICIT DEGRADED REPORT (NO SILENT FAILURE)",
        [
            f"EXPLICIT STATUS : interactive -> {inter_6.get('status', '-')} on {inter_6.get('branch_id', '-')} (best-effort forwarding kept alive)",
            f"UNMET REASON    : {unmet_6}",
            f"ISOLATION       : bulk [{c6.get('bulk', {}).get('status', '-')}] and sensor [{c6.get('sensor', {}).get('status', '-')}] remain completely unaffected",
        ],
        level="warn" if deg_ok else "alert",
    )

    if step_mode:
        if not _wait_between_stages(style, True, 0.0, "restoring interactive max_rtt -> 38 ms"):
            return False
    else:
        countdown(3.0, "holding DEGRADED state for observation before restoring 38 ms")

    routes_6_rec = session.set_policy("interactive", {"max_p95_rtt_ms": 38.0}) or {}
    session.infeasible_active = False
    rec_status = routes_6_rec.get("classes", {}).get("interactive", {}).get("status", "-")
    ok_6 = deg_ok and rec_status == "ACTIVE"
    checks.append(("Stage 6: Scenario 6 (Infeasible)", ok_6, f"DEGRADED reported cleanly, then recovered -> {rec_status}"))
    print_callout(
        style,
        "RECOVERED — INTERACTIVE POLICY RESTORED TO 38 ms",
        [
            f"interactive status recovered immediately to {rec_status} on {routes_6_rec.get('classes', {}).get('interactive', {}).get('branch_id', '-')}",
        ],
        level="ok" if ok_6 else "alert",
    )

    if not _wait_between_stages(style, step_mode, pause_s, "Stage 7 (Audit Trail & Final Scorecard)"):
        return False

    # ------------------------------------------------------------------
    # Stage 7: Decision audit trail & final summary scorecard
    # ------------------------------------------------------------------
    print_stage_banner(
        style,
        7,
        total_stages,
        "STRUCTURED DECISION AUDIT TRAIL & SHOWCASE SCORECARD",
        "Inspect route_decisions.jsonl timeline & summarize all verified behaviours",
        "Every transition logged with timestamp, old->new branch, status, and reason",
    )
    session.show_decisions(limit=20)
    print_showcase_scorecard(style, checks)
    return True


def print_menu(session: DemoSession) -> None:
    """Display the interactive staged live demo menu."""
    st = session.style
    p2_label = "RESTORE P2 bandwidth (s1-s3: 10 -> 60 Mbps)" if session.p2_bw_degraded else "Degrade P2 bandwidth (s1-s3: 60 -> 10 Mbps)"
    p3_label = "RESTORE P3 loss (s1-s4: 5% -> 0%)" if session.p3_loss_degraded else "Degrade P3 loss (s1-s4: 0% -> 5%)"
    s6_label = "RESTORE interactive max_rtt (5 -> 38 ms)" if session.infeasible_active else "Scenario 6: Set infeasible max_rtt (38 -> 5 ms -> DEGRADED)"
    remaining = max(0, session.duration_s - session.elapsed_s())
    mode_c = (st.BOLD, st.GREEN) if session.mode == "B2" else ((st.BOLD, st.YELLOW) if session.mode == "B1" else (st.BOLD, st.RED))
    rem_c = (st.BOLD, st.RED) if remaining <= 60 else (st.GREEN,)
    bar = st.wrap("=" * 84, st.BOLD, st.CYAN)

    print(
        f"\n{bar}\n"
        f"{st.wrap('MITS 5200G Group 5 · Topic 8 Staged Live Demo', st.BOLD, st.WHITE)}   "
        f"[Mode: {st.wrap(session.mode, *mode_c)} | Up: {session.elapsed_s()}s | "
        f"Left: {st.wrap(f'~{remaining}s', *rem_c)}]\n"
        f"{bar}\n"
        f"  {st.wrap('[a]', st.BOLD, st.GREEN)} {st.wrap('Automated guided showcase (7-stage walkthrough + clean baseline reset)', st.BOLD)}\n"
        f"  {st.wrap('[0]', st.CYAN)} Switch routing mode (B0 / B1 / B2) or clean-restart current mode\n"
        f"  {st.wrap('[1]', st.CYAN)} Status dashboard (Topology + Policies + Routes + Live tc + OVS counters)\n"
        f"  {st.wrap('[2]', st.CYAN)} Scenario 4: Degrade P1 delay (s1-s2: 2ms -> 20ms) & observe switchover\n"
        f"  {st.wrap('[3]', st.CYAN)} Scenario 5: Restore P1 delay (s1-s2: 20ms -> 2ms) & verify 0 flapping\n"
        f"  {st.wrap('[4]', st.CYAN)} {p2_label}\n"
        f"  {st.wrap('[5]', st.CYAN)} {p3_label}\n"
        f"  {st.wrap('[6]', st.CYAN)} {s6_label}\n"
        f"  {st.wrap('[7]', st.CYAN)} Live link editor (edit any link bw/delay/loss, link DOWN/UP, restore 1 link)\n"
        f"  {st.wrap('[8]', st.CYAN)} Live policy, workload & diagnostics (edit QoS/prefs, bulk rate, logs, flows)\n"
        f"  {st.wrap('[r]', st.YELLOW)} Reset all core links & class policies to baseline defaults\n"
        f"  {st.wrap('[q]', st.RED)} Quit and cleanly tear down Mininet & controller\n"
        f"{bar}",
        flush=True,
    )


def interactive_loop(args: argparse.Namespace) -> int:
    """Manage session lifecycle and handle operator commands."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root_out = (args.out if args.out.is_absolute() else ROOT / args.out) / stamp
    root_out.mkdir(parents=True, exist_ok=True)
    print(f"Session logs will be saved under: {root_out}", flush=True)

    if args.clean:
        cleanup_mininet(quiet=False)

    style = AnsiStyle(enabled=not args.no_colour)
    session_index = 1

    def launch(mode: str) -> DemoSession:
        nonlocal session_index
        folder = root_out / f"session-{session_index:02d}-{mode}"
        session_index += 1
        s = DemoSession(
            mode=mode,
            duration_s=args.duration,
            session_dir=folder,
            run_workloads=not args.no_workloads,
            run_pingall=not args.no_pingall,
            style=style,
        )
        s.start()
        return s

    def reset_after_showcase(current: DemoSession, step_mode: bool) -> DemoSession:
        """Clean-restart session back to a fresh P1/P2/P3 initial state after showcase."""
        if step_mode:
            prompt = style.wrap(
                "\n[Press ENTER to clean-restart back to fresh P1/P2/P3 baseline, or type 'k' to keep current state]: ",
                style.BOLD,
                style.MAGENTA,
            )
            try:
                ans = input(prompt).strip().lower()
            except EOFError:
                return current
            if ans == "k":
                return current
        elif args.pause > 0:
            countdown(args.pause, "resetting back to fresh P1/P2/P3 baseline")

        target_mode = current.mode
        print(
            style.wrap(
                f"\n[reset] Clean-restarting {target_mode} session to restore initial P1 / P2 / P3 routes...",
                style.BOLD,
                style.CYAN,
            ),
            flush=True,
        )
        current.close()
        cleanup_mininet(quiet=True)
        fresh = launch(target_mode)
        print(
            style.wrap(
                "Clean baseline restored (P1 / P2 / P3, Moves = 0) — ready for instructor-chosen live tests ([1]-[8]).",
                style.BOLD,
                style.GREEN,
            ),
            flush=True,
        )
        return fresh

    session: DemoSession | None = None
    try:
        session = launch(args.mode)
        if args.auto:
            completed = run_automated_showcase(
                session,
                style,
                step_mode=args.step,
                pause_s=args.pause,
            )
            if completed:
                session = reset_after_showcase(session, step_mode=args.step)
        while True:
            print_menu(session)
            try:
                choice = input("Select action [a / 0-8 / r / q]: ").strip().lower()
            except EOFError:
                break

            if choice == "q":
                break

            if choice == "a":
                pacing = input(
                    "Showcase pacing — [1] Press ENTER after each stage (recommended for live talk) "
                    "or [2] Auto-advance [default 1]: "
                ).strip()
                step_mode = pacing != "2"
                completed = run_automated_showcase(
                    session,
                    style,
                    step_mode=step_mode,
                    pause_s=args.pause,
                )
                if completed:
                    session = reset_after_showcase(session, step_mode=step_mode)
                continue

            if choice == "0":
                target = input(f"Enter target mode [B0/B1/B2] (current {session.mode}): ").strip().upper()
                if target not in ("B0", "B1", "B2"):
                    print("Cancelled. Valid modes are B0, B1, or B2.")
                    continue
                session.close()
                session = None
                cleanup_mininet(quiet=True)
                session = launch(target)

            elif choice == "1":
                session.show_dashboard(include_raw_flows=False)

            elif choice == "2":
                print_banner("Scenario 4: Degrading P1 delay (s1-s2: 2ms -> 20ms)", style)
                before = parse_transit_counters()
                if run_link_control("s1-s2", delay_ms=20.0, direction="both", style=style):
                    session.p1_delay_degraded = True
                    session.show_after_action(5.0, "waiting for 2-check confirmation & migration", before)

            elif choice == "3":
                print_banner("Scenario 5: Restoring P1 delay (s1-s2: 20ms -> 2ms)", style)
                before = parse_transit_counters()
                if run_link_control("s1-s2", delay_ms=2.0, direction="both", style=style):
                    session.p1_delay_degraded = False
                    session.show_after_action(6.0, "verifying non-revertive stability (0 flaps)", before)

            elif choice == "4":
                before = parse_transit_counters()
                if not session.p2_bw_degraded:
                    print_banner("Bandwidth Variation: Dropping P2 capacity (s1-s3: 60 -> 10 Mbps)", style)
                    if run_link_control("s1-s3", bw=10.0, direction="both", style=style):
                        session.p2_bw_degraded = True
                        session.show_after_action(5.0, "waiting for bulk reroute to P4", before)
                else:
                    print_banner("Bandwidth Variation: Restoring P2 capacity (s1-s3: 10 -> 60 Mbps)", style)
                    if run_link_control("s1-s3", bw=60.0, direction="both", style=style):
                        session.p2_bw_degraded = False
                        session.show_after_action(5.0, "verifying stability after P2 restore", before)

            elif choice == "5":
                before = parse_transit_counters()
                if not session.p3_loss_degraded:
                    print_banner("Loss Variation: Raising P3 packet loss (s1-s4: 0% -> 5%)", style)
                    if run_link_control("s1-s4", loss_pct=5.0, direction="both", style=style):
                        session.p3_loss_degraded = True
                        session.show_after_action(6.0, "waiting for 5s loss window & sensor reroute", before)
                else:
                    print_banner("Loss Variation: Restoring P3 packet loss (s1-s4: 5% -> 0%)", style)
                    if run_link_control("s1-s4", loss_pct=0.0, direction="both", style=style):
                        session.p3_loss_degraded = False
                        session.show_after_action(6.0, "verifying stability after P3 restore", before)

            elif choice == "6":
                if not session.infeasible_active:
                    print_banner("Scenario 6: Setting infeasible interactive RTT limit (5 ms)", style)
                    session.set_policy("interactive", {"max_p95_rtt_ms": 5.0})
                    session.infeasible_active = True
                else:
                    print_banner("Scenario 6: Restoring interactive RTT limit (38 ms)", style)
                    session.set_policy("interactive", {"max_p95_rtt_ms": 38.0})
                    session.infeasible_active = False

            elif choice == "7":
                handle_link_editor(session)

            elif choice == "8":
                handle_policy_and_runtime_editor(session)

            elif choice == "r":
                session.reset_links_and_policies()

            else:
                print(f"Unknown selection: {choice!r}")

    except KeyboardInterrupt:
        print("\nInterrupted by operator (Ctrl+C).", flush=True)
    finally:
        if session is not None:
            session.close()
        cleanup_mininet(quiet=True)
        print("All demo processes stopped and Mininet cleaned up.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Interactive staged Live Demo console for Group 5 Topic 8 SDN."
    )
    parser.add_argument(
        "--mode",
        choices=("B0", "B1", "B2"),
        default="B2",
        help="Initial routing mode (default: B2).",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=3600,
        help="Background workload and probe duration in seconds per session (default: 3600 = 60 min).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("results/raw/live_demo_console"),
        help="Parent directory for session logs (default: results/raw/live_demo_console).",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Run 'mn -c' automatically before starting the first session.",
    )
    parser.add_argument(
        "--no-workloads",
        action="store_true",
        help="Start topology and probes only, without launching the 3 application streams.",
    )
    parser.add_argument(
        "--no-pingall",
        action="store_true",
        help="Skip the initial 30-pair pingall verification at startup.",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Run the 7-stage guided showcase automatically right after startup, then enter the menu.",
    )
    parser.add_argument(
        "--step",
        action="store_true",
        help="With --auto, pause for ENTER between showcase stages for live classroom narration.",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=3.5,
        help="Seconds to pause between stages in auto-advance showcase mode (default: 3.5).",
    )
    parser.add_argument(
        "--no-colour",
        "--no-color",
        dest="no_colour",
        action="store_true",
        help="Disable ANSI colours in showcase headers and callout boxes.",
    )
    return parser


def main() -> int:
    check_preflight()
    args = build_parser().parse_args()
    if args.duration < 30:
        sys.exit("Error: --duration must be at least 30 seconds.")
    return interactive_loop(args)


if __name__ == "__main__":
    raise SystemExit(main())

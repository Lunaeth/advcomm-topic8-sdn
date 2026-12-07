"""Prepare the team's real topology, controller and policy for an isolated Mininet run."""

import errno
import hashlib
import json
import os
import runpy
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parents[1]


def ensure_venv_python(required_modules=("os_ken",)):
    """Re-exec under ~/sdn-venv/bin/python3 when sudo resets PATH to system Python."""
    if os.name != "posix" or os.environ.get("TOPIC8_VENV_REEXEC") == "1":
        return
    missing = False
    for module_name in required_modules:
        try:
            __import__(module_name)
        except ImportError:
            missing = True
            break
    if not missing:
        return

    candidates = []
    if os.environ.get("VIRTUAL_ENV"):
        candidates.append(Path(os.environ["VIRTUAL_ENV"]) / "bin" / "python3")
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        try:
            import pwd

            candidates.append(Path(pwd.getpwnam(sudo_user).pw_dir) / "sdn-venv" / "bin" / "python3")
        except (ImportError, KeyError):
            candidates.append(Path("/home") / sudo_user / "sdn-venv" / "bin" / "python3")
    candidates.extend([
        Path.home() / "sdn-venv" / "bin" / "python3",
        ROOT / ".venv" / "bin" / "python3",
        Path("/home/mininet/sdn-venv/bin/python3"),
    ])

    current_abs = os.path.abspath(sys.executable)
    for candidate in candidates:
        cand_abs = os.path.abspath(str(candidate))
        if cand_abs == current_abs or not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        env = dict(os.environ, TOPIC8_VENV_REEXEC="1")
        env["VIRTUAL_ENV"] = str(candidate.parent.parent)
        env["PATH"] = f"{candidate.parent}{os.pathsep}{env.get('PATH', '')}"
        os.execve(cand_abs, [cand_abs, *sys.argv], env)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def git(*args):
    return subprocess.check_output(["git", "-c", f"safe.directory={ROOT}", "-C", str(ROOT), *args])


def team_sources(use_refs, stack, out):
    """Read selected remote-tracking revisions without switching or modifying any branch."""
    team = ROOT
    revisions = {}
    if use_refs:
        team = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="topic8-team-")))
        for owner, paths in (
                ("asma-topology", ("topology", "config/scenarios.json")),
                ("qingyuan-controller", ("controller",)),
                ("andrew-policy", ("policy", "config/policies.json"))):
            ref = f"refs/remotes/origin/feat/{owner}"
            sha = git("rev-parse", "--verify", ref + "^{commit}").decode().strip()
            revisions[owner] = sha
            for name in git("ls-tree", "-r", "-z", "--name-only", sha, "--", *paths).decode().split("\0"):
                if not name.endswith((".py", ".json")):
                    continue
                dest = team / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(git("show", f"{sha}:{name}"))
    required = ("topology/topology.py", "controller/controller.py",
                "policy/policy_api.py", "policy/routing_policy.py")
    for name in required:
        if not (team / name).is_file():
            raise FileNotFoundError(f"Missing {name}. Fetch the team branches, then select --team-refs.")
    for name in ("policies.json", "scenarios.json"):
        (out / name).write_bytes((team / "config" / name).read_bytes())
    files = [p for item in ("topology", "controller", "policy") for p in (team / item).glob("*.py")]
    files.extend((team / "config").glob("*.json"))
    save(out / "team_sources.json", {"revisions": revisions, "sha256": {
        str(p.relative_to(team)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}})
    return team


def request(base, path, payload=None):
    body = None if payload is None else json.dumps(payload, allow_nan=False).encode()
    req = urllib.request.Request(base + path, data=body, method="GET" if body is None else "PUT",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=1.5) as response:
        return json.load(response)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def wait_for(check, message, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise RuntimeError(message)


class Services:
    """Start, log and stop workload processes in their owning network namespace."""

    def __init__(self, net, folder, stack):
        self.net, self.folder, self.stack = net, folder, stack
        self.procs = {}

    def launch(self, label, host, script, *args):
        log = self.stack.enter_context((self.folder / f"{label}.log").open("x", encoding="utf-8"))
        start = self.net[host].popen if self.net is not None and host is not None else subprocess.Popen
        command = [sys.executable, str(ROOT / "workloads" / script), *map(str, args)]
        proc = start(command, stdout=log, stderr=subprocess.STDOUT, cwd=str(ROOT))
        self.stack.callback(stop, proc)
        self.procs[label] = proc
        return proc

    def ready(self, label, marker):
        def check():
            content = (self.folder / f"{label}.log").read_text(errors="replace")
            if self.procs[label].poll() is not None:
                raise RuntimeError(f"{label} exited during startup: {content[-1200:]}")
            return any(line.startswith(marker) for line in content.splitlines())
        wait_for(check, f"{label} did not become ready. See {self.folder / (label + '.log')}.", 10)

    def finish(self, label, timeout, allow=(0,)):
        result = self.procs[label].wait(timeout=timeout)
        if result not in allow:
            tail = (self.folder / f"{label}.log").read_text(errors="replace")[-1200:]
            raise RuntimeError(f"{label} exited {result}: {tail}")


def start_network(team, policies, cfg, mode, out, stack):
    from mininet.link import TCLink
    from mininet.net import Mininet
    from mininet.node import OVSSwitch, RemoteController

    controller = cfg["controller"]
    base = policies["controller_rest_url"].rstrip("/")
    rest = urlparse(base)
    # Reserve-check both endpoints before launching anything so the trial cannot attach to an old controller.
    for address in ((controller["ip"], controller["openflow_port"]), (rest.hostname, rest.port)):
        if address[0] != "127.0.0.1":
            raise ValueError(f"The integrated lab expects a loopback controller, got {address}.")
        with socket.socket() as guard:
            guard.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                guard.bind(address)
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    raise RuntimeError(f"Port {address[0]}:{address[1]} is in use. "
                                       "This check starts its own project controller.") from error
                raise
    names = {s["name"] for s in cfg["switches"]}
    existing = subprocess.check_output(["ovs-vsctl", "list-br"], text=True).splitlines()
    if names.intersection(existing):
        raise RuntimeError("A project switch already exists. Exit its Mininet session first.")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(team), os.environ.get("PYTHONPATH", ""))),
               SDN_ROUTING_MODE=mode, TOPIC8_EVIDENCE=str(out),
               ACN_TOPOLOGY_SNAPSHOT=str(out / "controller_snapshot.json"))
    # Clear any inherited fixture setting. Only the B0 run deliberately starts with the shared fixed path.
    env.pop("ACN_FIXED_BASELINE", None)
    if mode == "B0":
        env["ACN_FIXED_BASELINE"] = "B0"
    log = stack.enter_context((out / "controller.log").open("x"))
    proc = subprocess.Popen([sys.executable, "-m", "os_ken.cmd.manager", "--observe-links",
                             "--ofp-listen-host", controller["ip"], "--ofp-tcp-listen-port",
                             str(controller["openflow_port"]), str(ROOT / "scripts/experiment_controller.py")],
                            cwd=team, env=env, stdout=log, stderr=subprocess.STDOUT)
    stack.callback(stop, proc)

    def http_ready():
        if proc.poll() is not None:
            log.flush()
            raise RuntimeError(f"Controller exited: {(out / 'controller.log').read_text()[-1300:]}")
        try:
            return request(base, "/routes").get("mode") == mode
        except (OSError, urllib.error.URLError):
            return False

    wait_for(http_ready, f"Controller REST startup timed out. See {out / 'controller.log'}.")
    topology = runpy.run_path(str(team / "topology/topology.py"))["Group5Topo"](cfg=cfg)
    net = Mininet(topo=topology, switch=OVSSwitch, link=TCLink, controller=None, build=False)
    stack.callback(net.stop)
    net.addController(controller["name"], controller=RemoteController,
                      ip=controller["ip"], port=controller["openflow_port"])
    net.build()
    net.start()

    def discovered():
        if proc.poll() is not None:
            raise RuntimeError(f"Controller exited during discovery. See {out / 'controller.log'}.")
        try:
            state = request(base, "/topology")
        except OSError:
            return None
        if (len(state["switches"]) == len(net.switches) and len(state["hosts"]) == len(net.hosts)
                and sum(bool(link["up"]) for link in state["links"]) == len(cfg["core_links"])):
            return state
        return None

    state = wait_for(discovered, "Incomplete LLDP discovery; see the controller log.", 40)
    state["mininet_data_links"] = [[str(link.intf1), str(link.intf2)] for link in net.links]
    save(out / "s1_setup_topology.json", state)
    return net, base


def tables(net, out, label):
    """Capture switch flow counters and the traffic-control queues on switch interfaces."""
    with (out / f"flows-{label}.txt").open("x") as f:
        for switch in net.switches:
            table = subprocess.check_output(["ovs-ofctl", "-O", "OpenFlow13", "--no-names",
                                            "dump-flows", switch.name], text=True)
            f.write(f"=== {switch.name} ===\n{table}\n")
    ports = {intf.name for switch in net.switches for intf in switch.intfList() if intf.name != "lo"}
    snapshot = {"mono_ts": time.monotonic()}
    try:
        raw = subprocess.run(["tc", "-j", "-s", "qdisc", "show"], capture_output=True, text=True,
                             check=True, timeout=3)
        snapshot["qdiscs"] = [q for q in json.loads(raw.stdout) if q.get("dev") in ports]
        if not snapshot["qdiscs"]:
            snapshot["error"] = "No switch queues were returned."
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # A missing diagnostic must not discard a completed traffic measurement.
        snapshot["error"] = str(getattr(error, "stderr", None) or error).strip()
    save(out / f"qdiscs-{label}.json", snapshot)

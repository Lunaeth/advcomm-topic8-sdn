#!/usr/bin/env python3
"""Group 5 Topic 8 - 6 switch / 6 host / 14 link Mininet topology (Asma).
All numbers come from config/scenarios.json."""
import json
import os

from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import setLogLevel, info
from mininet.net import Mininet
from mininet.node import OVSSwitch, RemoteController
from mininet.topo import Topo

CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "..", "config", "scenarios.json")


def load_config():
    with open(CONFIG) as f:
        return json.load(f)


class Group5Topo(Topo):
    def build(self, cfg):
        # 6 switches with fixed DPIDs, OpenFlow 1.3, no standalone learning
        for sw in cfg["switches"]:
            self.addSwitch(sw["name"], dpid=sw["dpid"],
                           protocols="OpenFlow13", failMode="secure")

        # 6 hosts with fixed IP and MAC
        for h in cfg["hosts"]:
            self.addHost(h["name"], ip=h["ip"], mac=h["mac"])

        # 6 access links (explicit switch port numbers)
        a = cfg["access_link_defaults"]
        for h in cfg["hosts"]:
            self.addLink(h["name"], h["switch"], port2=h["switch_port"],
                         cls=TCLink, bw=a["bw_mbps"],
                         delay="%sms" % a["delay_ms"], loss=a["loss_pct"],
                         max_queue_size=a["max_queue_size"])

        # 8 core links (explicit ports on both ends)
        # Explicit port numbers keep OpenFlow matches and tc interface names consistent across independent VM runs.
        for L in cfg["core_links"]:
            self.addLink(L["u"], L["v"], port1=L["u_port"], port2=L["v_port"],
                         cls=TCLink, bw=L["bw_mbps"],
                         delay="%sms" % L["delay_ms"], loss=L["loss_pct"],
                         max_queue_size=L["max_queue_size"])


def run():
    cfg = load_config()
    c = cfg["controller"]
    net = Mininet(topo=Group5Topo(cfg=cfg), switch=OVSSwitch, link=TCLink,
                  controller=None, autoSetMacs=False)
    net.addController(RemoteController(c["name"], ip=c["ip"],
                                       port=c["openflow_port"]))
    net.start()
    info("*** %d switches, %d hosts, %d links\n"
         % (len(net.switches), len(net.hosts), len(net.links)))
    CLI(net)
    net.stop()


if __name__ == "__main__":
    setLogLevel("info")
    run()

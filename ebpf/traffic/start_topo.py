#!/usr/bin/env python3
"""Start Mininet (tree topology, no controller needed), compile flows.c, load it once and attach
it to every switch port. Writes topology.json for server.py. Run with sudo:  sudo python3 start_topo.py"""
import argparse, json, os, shutil, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC, OBJ = os.path.join(HERE, "flows.c"), os.path.join(HERE, "flows.o")
TOPO_JSON = os.path.join(HERE, "topology.json")
PIN = "/sys/fs/bpf/nntps_flows"


def run(cmd, check=True):
    print("+ " + " ".join(cmd))
    return subprocess.run(cmd, check=check)


def find_bpftool():
    for cand in (shutil.which("bpftool"), "/usr/sbin/bpftool", "/usr/local/sbin/bpftool", "/usr/bin/bpftool"):
        if cand and os.access(cand, os.X_OK):
            return cand
    sys.exit("bpftool not found: sudo dnf install bpftool")


def compile_prog():
    if not shutil.which("clang"):
        sys.exit("clang not found: sudo dnf install clang libbpf-devel")
    run(["clang", "-O2", "-g", "-target", "bpf", "-c", SRC, "-o", OBJ])


def collect_topology(net):
    nodes = [{"name": s.name, "type": "switch"} for s in net.switches]
    nodes += [{"name": h.name, "type": "host", "ip": h.IP(), "mac": h.MAC()} for h in net.hosts]
    links = [{"a": l.intf1.node.name, "a_if": l.intf1.name, "b": l.intf2.node.name, "b_if": l.intf2.name} for l in net.links]
    return {"nodes": nodes, "links": links}


def switch_interfaces(topo):
    sw = {n["name"] for n in topo["nodes"] if n["type"] == "switch"}
    out = []
    for l in topo["links"]:
        for node, ifn in ((l["a"], l["a_if"]), (l["b"], l["b_if"])):
            if node in sw:
                out.append(ifn)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--depth", type=int, default=3)
    ap.add_argument("--fanout", type=int, default=2)
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("Run with sudo: sudo python3 start_topo.py")

    from mininet.cli import CLI              # imported here so the helpers above can be tested without Mininet
    from mininet.log import setLogLevel
    from mininet.net import Mininet
    from mininet.node import OVSBridge
    from mininet.topolib import TreeTopo

    bpftool = find_bpftool()
    compile_prog()
    try:
        os.unlink(PIN)
    except FileNotFoundError:
        pass
    run([bpftool, "prog", "load", OBJ, PIN])          # load ONCE: all interfaces share one program and one map

    setLogLevel("info")
    # standalone learning switches (a tree has no loops), fixed host MACs 00:00:00:00:00:NN
    net = Mininet(topo=TreeTopo(depth=a.depth, fanout=a.fanout), switch=OVSBridge, controller=None, autoSetMacs=True)
    ifaces = []
    try:
        net.start()
        topo = collect_topology(net)
        with open(TOPO_JSON, "w") as f:
            json.dump(topo, f, indent=1)
        os.chmod(TOPO_JSON, 0o644)
        ifaces = switch_interfaces(topo)
        for ifn in ifaces:
            run([bpftool, "net", "attach", "xdpgeneric", "pinned", PIN, "dev", ifn])
        print("\nXDP program attached to %d switch ports (see: sudo bpftool net show)." % len(ifaces))
        print("In a SECOND terminal start the web page:   sudo python3 server.py   ->  http://127.0.0.1:8000")
        print("Then try here:  h1 ping -c 20 h8     |   h1 iperf -s &  then  h8 iperf -c h1 -t 10   |   pingall\n")
        CLI(net)
    finally:
        for ifn in ifaces:
            run([bpftool, "net", "detach", "xdpgeneric", "dev", ifn], check=False)
        try:
            os.unlink(PIN)
        except FileNotFoundError:
            pass
        net.stop()


if __name__ == "__main__":
    main()

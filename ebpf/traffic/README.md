# Live traffic map: eBPF/XDP counters per protocol on a Mininet tree

- `flows.c`: XDP program, counts packets and bytes per (receiving interface, protocol, destination host). It only observes (`XDP_PASS`).
- `start_topo.py`: compiles `flows.c`, starts Mininet (tree, 3 levels, fanout 2: 7 switches, 8 hosts, no controller needed), loads the program once, attaches it to all 20 switch ports and writes `topology.json`.
- `server.py`: reads the map with `bpftool` and draws the topology in a web page; dots flow along the links, coloured by protocol (ICMP, TCP, UDP, ARP, other).

## Requirements
    sudo dnf install clang libbpf-devel bpftool      # Mininet and Open vSwitch are already in the VM

## Run (two terminals)
Terminal 1 (leave the Mininet prompt open):

    sudo python3 start_topo.py                        # options: --depth 3 --fanout 2

Terminal 2:

    sudo python3 server.py                            # http://127.0.0.1:8000  (--interval 1 saves CPU)

Generate traffic at the `mininet>` prompt:

    h1 ping -c 30 h8
    h8 iperf -s &
    h1 iperf -c h8 -t 10
    pingall

Leave with `exit`: the program is detached and Mininet stopped. After a crash run `sudo mn -c`.
Check the attachments yourself: `sudo bpftool net show`, `sudo bpftool map dump name flow_stats`.

## How it works
- XDP sees only frames **received** by an interface. For a link between two switches, the receiving port of each direction counts that direction. For a host -> switch lane the switch port counts it.
- The switch -> host direction cannot be seen by XDP on the host (inside its own namespace). Instead the program remembers the destination host (the last byte of the Mininet MAC `00:00:00:00:00:NN`), and the server adds up the frames entering a switch that are addressed to that host.
- Because the MAC addresses are fixed (`autoSetMacs`), broadcast ARP requests show up on host -> switch and switch -> switch lanes, but not on the last hop to the hosts.
- IPv6 (e.g. ICMPv6 router solicitations) counts as "other", so "ICMP" means IPv4 ping.
- The program is loaded once and shared by all ports, so there is a single map and the server needs only one `bpftool` call per sample.

## Server GUI
![Live traffic map](img/traffic.png)

## If something fails
- `bpftool prog load` cannot pin: `sudo mount -t bpf bpf /sys/fs/bpf`
- The page shows "topology.json not found": start `start_topo.py` first.
- Verifier or compile error: send the message, the program is deliberately small.

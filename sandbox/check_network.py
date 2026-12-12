"""Exercise the host forwarding policy with two simulated guests and an upstream."""

import os
import subprocess as sp
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import host


def cmd(*args):
    sp.run(args, check=True)


def ns(name, *args):
    return ["ip", "netns", "exec", name, *args]


def link(name, external, internal, addr, dst):
    cmd("ip", "netns", "add", name)
    cmd("ip", "link", "add", external, "type", "veth", "peer", "name", internal)
    cmd("ip", "link", "set", internal, "netns", name)
    cmd("ip", "addr", "add", addr, "dev", external)
    cmd("ip", "link", "set", external, "up")
    for args in [
        ["link", "set", "lo", "up"],
        ["addr", "add", dst, "dev", internal],
        ["link", "set", internal, "up"],
        ["route", "add", "default", "via", addr.split("/")[0]],
    ]:
        cmd(*ns(name, "ip", *args))


if sys.argv[1:] != ["--isolated"]:
    # All addresses, routes, namespace handles and nftables rules are private
    # to this test. Never alter the runner's default network namespace.
    sp.run(
        [
            "unshare",
            "--net",
            "--mount",
            "--propagation",
            "private",
            sys.executable,
            __file__,
            "--isolated",
        ],
        check=True,
    )
    sys.exit(0)
if os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net"):
    raise RuntimeError("expected a disposable network namespace")
cmd("mount", "-t", "tmpfs", "tmpfs", "/run")
cmd("sysctl", "-qw", "net.ipv4.ip_forward=1")
cmd("ip", "link", "set", "lo", "up")
link("internet", "wstest", "uplink", "11.42.0.2/30", "11.42.0.1/30")
for address in ("10.77.0.1/32", "169.254.169.254/32"):
    cmd(*ns("internet", "ip", "addr", "add", address, "dev", "lo"))
    cmd("ip", "route", "add", address, "via", "11.42.0.1")
for slot in (0, 1):
    tap, gateway, guest = host.net_values(slot)
    host.network(dict(dns="11.42.0.1", blocked_cidrs=[]), slot, 200000 + slot)
    cmd("ip", "link", "del", tap)
    link("guest" + str(slot), tap, "ethguest", gateway + "/30", guest + "/30")
server = """import socket
s=socket.socket(type=socket.SOCK_DGRAM);s.bind(('',53))
while True:
 data,addr=s.recvfrom(1024);s.sendto(data,addr)
"""
query = """import socket,sys
s=socket.socket(type=socket.SOCK_DGRAM);s.settimeout(.75);s.sendto(b'dns', (sys.argv[1],53))
try: sys.exit(0 if s.recv(3)==b'dns' else 1)
except TimeoutError: sys.exit(2)
"""
services = [
    sp.Popen(ns(name, "python3", "-c", server))
    for name in ("internet", "guest0", "guest1")
]
services.append(sp.Popen(["python3", "-c", server]))
try:
    time.sleep(0.25)
    for name, address, want in [
        ("internet", "10.77.0.1", 0),
        ("guest1", "10.231.0.6", 0),
        ("guest0", "11.42.0.1", 0),
        ("guest0", "10.231.0.1", 2),
        ("guest0", "10.231.0.6", 2),
        ("guest0", "10.77.0.1", 2),
        ("guest0", "169.254.169.254", 2),
        ("internet", "10.231.0.2", 2),
    ]:
        got = sp.run(ns(name, "python3", "-c", query, address)).returncode
        print(name, address, got, flush=True)
        assert got == want
finally:
    for s in services:
        s.terminate()
        s.wait()
    for slot in (0, 1):
        host.remove_network(slot)

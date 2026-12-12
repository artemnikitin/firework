"""One systemd transient unit and Firecracker jail per immutable runtime ID."""

import base64
import ipaddress
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import time
from pathlib import Path

from storage import root_disk


def run(*args, timeout=30, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, timeout=timeout, **kwargs)


def output(*args):
    return run(*args, stdout=subprocess.PIPE, text=True).stdout.strip()


def volume(cfg):
    path = Path(cfg["mount"])
    if (
        output("findmnt", "-n", "-M", path, "-o", "UUID") != cfg["volume_uuid"]
        or not cfg["volume_uuid"]
    ):
        raise RuntimeError("expected workspace filesystem is not mounted")
    return path


def jail(cfg, r):
    return volume(cfg) / "jails" / "firecracker" / r["runtime_id"] / "root"


def workspace(cfg, r):
    return volume(cfg) / "workspaces" / r["id"] / (r["workspace_id"] + ".ext4")


def net_values(slot):
    base = ipaddress.IPv4Address("10.231.0.0") + 4 * slot
    return f"fwsb{slot}", str(base + 1), str(base + 2)


def network(cfg, slot, uid):
    tap, gateway, guest = net_values(slot)
    # A private routed TAP per guest eliminates a shared L2 broadcast domain.
    # Drop IPv6 before routing. Never accept packets addressed to the host.
    rules = [
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
    ]
    rules += [str(ipaddress.IPv4Network(c)) for c in cfg["blocked_cidrs"]]
    dns = ipaddress.IPv4Address(cfg["dns"])
    if not dns.is_global or any(dns in ipaddress.ip_network(c) for c in rules):
        raise ValueError("sandbox DNS must be public")
    blocked = ", ".join(
        str(c) for c in ipaddress.collapse_addresses(map(ipaddress.IPv4Network, rules))
    )
    upstream = output("ip", "-j", "route", "get", str(dns))
    uplink = json.loads(upstream)[0]["dev"]
    import re

    if not re.fullmatch(r"[a-zA-Z0-9._-]+", uplink):
        raise ValueError("unexpected uplink name")
    policy = f"""table inet {tap} {{
      chain input {{ type filter hook input priority -100; policy accept;
        iifname "{tap}" drop
      }}
      chain forward {{ type filter hook forward priority -100; policy accept;
        iifname "{tap}" meta nfproto != ipv4 drop
        iifname "{tap}" ip saddr != {guest} drop
        iifname "{tap}" ip daddr {{ {blocked} }} drop
        iifname "{tap}" oifname != "{uplink}" drop
        oifname "{tap}" iifname "{uplink}" ct state {{ established, related }} accept
        oifname "{tap}" drop
      }}
      chain nat {{ type nat hook postrouting priority srcnat; policy accept;
        iifname "{tap}" oifname "{uplink}" ip saddr {guest} masquerade
      }}
    }}"""
    run("nft", "-f", "-", input=policy, text=True)
    run("ip", "tuntap", "add", "dev", tap, "mode", "tap", "user", uid)
    run("sysctl", "-qw", f"net.ipv6.conf.{tap}.disable_ipv6=1")
    run("ip", "addr", "add", gateway + "/30", "dev", tap)
    run("ip", "link", "set", tap, "up")
    if output("sysctl", "-n", "net.ipv4.ip_forward") != "1":
        raise RuntimeError("IPv4 forwarding is disabled")
    return (
        tap,
        f" ip={guest}::{gateway}:255.255.255.252::eth0:off firework.env.SANDBOX_DNS={dns}",
    )


def remove_network(slot):
    tap, _, _ = net_values(slot)
    if Path("/sys/class/net", tap).exists():
        run("ip", "link", "delete", tap)
    if "table inet " + tap in output("nft", "list", "tables").splitlines():
        run("nft", "delete", "table", "inet", tap)


def prepare(cfg, r, w):
    d = r["definition"]
    uid = 200000 + r["slot"]
    root = jail(cfg, r)
    root.mkdir(parents=True, exist_ok=True)
    ws = workspace(cfg, r)
    ws.parent.mkdir(parents=True, exist_ok=True)
    if not ws.exists():
        if w["state"] != "allocating":
            raise RuntimeError("recorded workspace missing")
        tmp = ws.with_suffix(".creating")
        with tmp.open("wb") as disk:
            os.posix_fallocate(disk.fileno(), 0, w["size"])
        run("mkfs.ext4", "-q", "-F", "-E", "nodiscard", tmp, timeout=120)
        run("sync", "-f", tmp)
        tmp.replace(ws)
        run("sync", "-f", ws.parent)
    if (
        ws.stat().st_size != w["size"]
        or output("blkid", "-p", "-s", "TYPE", "-o", "value", ws) != "ext4"
    ):
        raise RuntimeError("recorded workspace size or format mismatch")
    root_disk(cfg, d, root / "root.ext4")
    shutil.copyfile(cfg["kernel"], root / "vmlinux")
    os.chown(root / "root.ext4", uid, uid)
    os.chown(ws, uid, uid)
    link = root / "workspace.ext4"
    if link.exists():
        if not link.samefile(ws):
            raise RuntimeError("workspace identity mismatch")
    else:
        os.link(ws, link)
    payload = {
        "version": 1,
        "volumes": [
            {
                "name": "workspace",
                "device": "/dev/vdb",
                "type": "local",
                "mount_path": "/workspace",
            }
        ],
    }
    args = "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw init=/sbin/fc-init firework.volumes64="
    args += base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    vm = {
        "drives": [
            {
                "drive_id": name,
                "path_on_host": name + ".ext4",
                "is_root_device": name == "root",
                "is_read_only": False,
            }
            for name in ("root", "workspace")
        ],
        "machine-config": {"vcpu_count": d["cpu"], "mem_size_mib": d["memory_mib"]},
        "vsock": {"guest_cid": 3, "uds_path": "guest.sock"},
    }
    if d["network"]:
        remove_network(r["slot"])
        tap, extra = network(cfg, r["slot"], uid)
        args += extra
        vm["network-interfaces"] = [{"iface_id": "eth0", "host_dev_name": tap}]
    vm["boot-source"] = {"kernel_image_path": "vmlinux", "boot_args": args}
    (root / "config.json").write_text(json.dumps(vm))
    for f in ("config.json", "vmlinux"):
        (root / f).chmod(0o444)


def unit(r):
    return "firework-sandbox-" + r["runtime_id"] + ".service"


def launch(cfg, r):
    remaining = math.ceil(r["deadline"] - time.time())
    if remaining <= 0:
        raise RuntimeError("runtime deadline elapsed")
    uid = 200000 + r["slot"]
    run(
        "systemd-run",
        "--unit",
        unit(r),
        "--service-type=exec",
        "--property=Restart=no",
        "--property=TimeoutStopSec=5s",
        f"--property=RuntimeMaxSec={remaining + 1}s",
        "/usr/bin/jailer",
        "--id",
        r["runtime_id"],
        "--uid",
        uid,
        "--gid",
        uid,
        "--exec-file",
        "/usr/bin/firecracker",
        "--chroot-base-dir",
        volume(cfg) / "jails",
        "--",
        "--no-api",
        "--config-file",
        "config.json",
    )


def observation(cfg, r):
    result = subprocess.run(
        [
            "systemctl",
            "show",
            unit(r),
            "-p",
            "LoadState",
            "-p",
            "ActiveState",
            "-p",
            "MainPID",
            "-p",
            "Job",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    props = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    if result.returncode and props.get("LoadState") != "not-found":
        raise RuntimeError("systemd unavailable")
    if props.get("Job"):
        return "pending"
    if (
        props.get("ActiveState") in ("inactive", "failed")
        and props.get("MainPID") == "0"
    ):
        return "gone"
    if props.get("ActiveState") == "active" and int(props["MainPID"]):
        proc = Path("/proc") / props["MainPID"]
        args = (proc / "cmdline").read_bytes().split(b"\0")
        expected = r["runtime_id"].encode()
        root = jail(cfg, r)
        if (
            (proc / "root").samefile(root)
            and (proc / "exe").samefile(root / "firecracker")
            and any(pair == (b"--id", expected) for pair in zip(args, args[1:]))
        ):
            return "live"
    return "pending"


def ready(r):
    lines = output(
        "journalctl", "-b", "-u", unit(r), "-n", "100", "--no-pager", "-o", "cat"
    ).splitlines()
    for line in lines:
        if line.strip() in (
            "FIREWORK_WORKSPACE_READY marker=false",
            "FIREWORK_WORKSPACE_READY marker=true",
        ):
            return line.strip().endswith("true")
    return None


def quiesce(path):
    request = json.dumps(
        dict(
            version=2,
            operation="quiesce",
            application_timeout_ms=2000,
            flush_timeout_ms=2000,
        )
    ).encode()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(6)
        sock.connect(str(path))
        sock.sendall(b"CONNECT 4050\n")
        deadline = time.monotonic() + 6

        def receive(count):
            data = bytearray()
            while len(data) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("guest quiesce deadline")
                sock.settimeout(remaining)
                chunk = sock.recv(count - len(data))
                if not chunk:
                    raise EOFError("guest closed vsock")
                data.extend(chunk)
            return bytes(data)

        ack = bytearray()
        while len(ack) < 64 and not ack.endswith(b"\n"):
            ack.extend(receive(1))
        if not ack.startswith(b"OK ") or not ack.endswith(b"\n"):
            return False
        sock.sendall(struct.pack(">I", len(request)) + request)
        (length,) = struct.unpack(">I", receive(4))
        if not 0 < length <= 32768:
            return False
        reply = json.loads(receive(length))
    return (
        reply.get("version") == 2
        and reply.get("operation") == "quiesce"
        and reply.get("app_exited") is True
        and reply.get("sync_done") is True
        and not reply.get("error_code")
        and reply.get("mounts")
        == [{"name": "workspace", "path": "/workspace", "unmounted": True}]
    )

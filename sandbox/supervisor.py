"""Reconcile durable intents independently of the HTTP service."""

import fcntl
import json
import logging
import shutil
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

import host
from state import ACTIVE, State
from storage import catalog


def configure():
    cfg = json.loads(Path("/etc/firework/sandbox.json").read_text())
    cfg["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return cfg


def open_state(cfg):
    return State(
        host.volume(cfg) / "state" / "lifecycle.sqlite", cfg, lambda: catalog(cfg)
    )


class Supervisor:
    def __init__(self, state):
        self.state = state
        self.cfg = state.config

    def update(self, runtime, **fields):
        with self.state.transaction() as db:
            db.execute(
                "UPDATE runtimes SET "
                + ",".join(k + "=?" for k in fields)
                + " WHERE runtime_id=?",
                (*fields.values(), runtime),
            )

    def remove_workspace(self, w):
        ws = host.workspace(self.cfg, w)
        if ws.exists():
            if ws.stat().st_nlink != 1:
                raise RuntimeError("workspace still linked to a jail")
            ws.unlink()
        ws.with_suffix(".creating").unlink(missing_ok=True)
        if ws.parent.exists():
            ws.parent.rmdir()
        host.run("sync", "-f", host.volume(self.cfg))

    def tick(self, r, w):
        cfg, rid, phase = self.cfg, r["runtime_id"], r["state"]
        if phase == "cleanup":
            if host.observation(cfg, r) != "gone":
                raise RuntimeError("waiting for confirmed unit exit")
            parent = host.jail(cfg, r).parent
            if parent.exists():
                shutil.rmtree(parent)
            if r["definition"]["network"]:
                host.remove_network(r["slot"])
            retain = w["persist"] and (
                w["state"] != "allocating" or host.workspace(cfg, w).exists()
            )
            if not retain:
                self.remove_workspace(w)
            with self.state.transaction() as db:
                db.execute(
                    "UPDATE workspaces SET state=? WHERE workspace_id=?",
                    ("detached" if retain else "deleted", w["workspace_id"]),
                )
                db.execute(
                    "UPDATE runtimes SET state=? WHERE runtime_id=?",
                    (
                        "failed" if r["message"].startswith("failed:") else "stopped",
                        rid,
                    ),
                )
            return
        expired = time.time() >= r["deadline"] - min(5, self.cfg["max_seconds"] / 10)
        cancel = r["stop"] or expired
        lost = r["boot"] != cfg["boot_id"]
        if phase in ("queued", "preparing"):
            if cancel or lost or time.time() >= r["boot_deadline"]:
                self.update(
                    rid,
                    state="cleanup",
                    message="cancelled before launch"
                    if cancel
                    else "failed: boot expired or host restarted",
                )
                return
            self.update(rid, state="preparing")
            try:
                host.prepare(cfg, r, w)
            except Exception as exc:
                self.update(rid, state="cleanup", message="failed: " + str(exc))
                return
            # This decision is the launch boundary. A stop accepted before it
            # cancels launch; a later stop targets this specific systemd unit.
            with self.state.transaction() as db:
                stop = db.execute(
                    "SELECT stop FROM runtimes WHERE runtime_id=?", (rid,)
                ).fetchone()[0]
                if stop or time.time() >= min(r["boot_deadline"], r["deadline"]):
                    db.execute(
                        "UPDATE runtimes SET state='cleanup' WHERE runtime_id=?", (rid,)
                    )
                    return
                db.execute(
                    "UPDATE runtimes SET state='launching' WHERE runtime_id=?", (rid,)
                )
                db.execute(
                    "UPDATE workspaces SET state='attached' WHERE workspace_id=?",
                    (w["workspace_id"],),
                )
            host.launch(cfg, r)
            self.update(rid, state="booting")
            return
        observed = host.observation(cfg, r)
        if observed == "gone":
            if phase == "launching" and not lost:
                self.update(
                    rid,
                    message="launch outcome uncertain; reservation held until host reboot",
                )
                return
            message = (
                r["message"]
                if phase == "stopping"
                else "failed: runtime lost; guest flush unconfirmed"
            )
            self.update(rid, state="cleanup", message=message)
            return
        if observed != "live" or lost:
            self.update(
                rid, message="VMM identity or systemd job pending; reservation held"
            )
            return
        missed = phase in ("launching", "booting") and time.time() >= r["boot_deadline"]
        if cancel or missed or phase == "stopping":
            message = (
                "failed: boot confirmation timed out"
                if missed
                else ("expired" if expired else "stopped")
            )
            self.update(
                rid, state="stopping", message=message + "; guest flush unconfirmed"
            )
            confirmed = False
            with suppress(OSError, ValueError, EOFError, TimeoutError, struct.error):
                confirmed = host.quiesce(host.jail(cfg, r) / "guest.sock")
            self.update(
                rid,
                message=message
                + (
                    "; guest flush confirmed"
                    if confirmed
                    else "; guest flush unconfirmed"
                ),
            )
            host.run("systemctl", "stop", host.unit(r))
            return
        if phase != "running":
            marker = host.ready(r)
            if marker is not None:
                with self.state.transaction() as db:
                    db.execute(
                        "UPDATE runtimes SET state='running',marker=?,message='' WHERE runtime_id=? AND stop=0",
                        (marker, rid),
                    )
            elif phase == "launching":
                self.update(rid, state="booting")

    def reconcile(self, name):
        with self.state.transaction() as db:
            row = db.execute(
                "SELECT * FROM runtimes WHERE id=? ORDER BY rowid DESC LIMIT 1", (name,)
            ).fetchone()
            r = self.state.describe(row) if row else None
            w = db.execute(
                "SELECT * FROM workspaces WHERE id=? AND state!='deleted'", (name,)
            ).fetchone()
        if r and r["state"] in ACTIVE:
            self.tick(r, w)
        elif w and w["state"] == "deleting":
            self.remove_workspace(w)
            with self.state.transaction() as db:
                db.execute(
                    "UPDATE workspaces SET state='deleted' WHERE workspace_id=?",
                    (w["workspace_id"],),
                )

    def loop(self):
        pending = {}
        with ThreadPoolExecutor(max_workers=32) as pool:
            while True:
                for name, job in list(pending.items()):
                    if job.done():
                        try:
                            job.result()
                        except Exception:
                            logging.exception("reconcile %s", name)
                        del pending[name]
                with self.state.transaction() as db:
                    names = [
                        row[0]
                        for row in db.execute(
                            "SELECT DISTINCT id FROM workspaces WHERE state!='deleted'"
                        )
                    ]
                for name in names:
                    if name not in pending:
                        pending[name] = pool.submit(self.reconcile, name)
                time.sleep(0.5)


if __name__ == "__main__":
    cfg = configure()
    with (host.volume(cfg) / "supervisor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        Supervisor(open_state(cfg)).loop()

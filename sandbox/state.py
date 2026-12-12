"""Transactional host admission and identity-bound lifecycle requests."""

import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
import shutil

ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
ACTIVE = (
    "queued",
    "preparing",
    "launching",
    "booting",
    "running",
    "stopping",
    "cleanup",
)
MIB = 1024**2


class Conflict(ValueError):
    pass


def compatible(d):
    integers = (
        "cpu",
        "memory_mib",
        "workspace_bytes",
        "root_bytes",
        "root_image_bytes",
    )
    return (
        d.get("platform") == "linux/amd64"
        and all(type(d.get(k)) is int and 0 < d[k] < 2**63 for k in integers)
        and d["cpu"] <= 32
        and d["root_image_bytes"] == ((d["root_bytes"] + MIB - 1) // MIB) * MIB
        and all(type(d.get(k)) is bool for k in ("network", "persist"))
        and all(
            re.fullmatch(r"[a-f0-9]{64}", d.get(k, ""))
            for k in ("root_sha256", "init_sha256")
        )
        and re.fullmatch(r"[a-f0-9]{40}", d.get("init_commit", ""))
        and re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", d.get("source_image", ""))
    )


class State:
    def __init__(self, path, config, catalog):
        self.path, self.config, self.catalog = path, config, catalog
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runtimes (
                    runtime_id TEXT PRIMARY KEY, id TEXT NOT NULL, definition TEXT NOT NULL,
                    workspace_id TEXT NOT NULL, state TEXT NOT NULL, stop INTEGER DEFAULT 0,
                    deadline REAL NOT NULL, boot_deadline REAL NOT NULL, boot TEXT NOT NULL,
                    slot INTEGER NOT NULL, message TEXT DEFAULT '', marker INTEGER);
                CREATE INDEX IF NOT EXISTS runtime_environment ON runtimes(id);
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT NOT NULL, request_id TEXT NOT NULL, runtime_id TEXT NOT NULL,
                    PRIMARY KEY(id, request_id));
                CREATE TABLE IF NOT EXISTS workspaces (
                    workspace_id TEXT PRIMARY KEY, id TEXT NOT NULL, size INTEGER NOT NULL,
                    persist INTEGER NOT NULL, state TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS allocated ON workspaces(id) WHERE state != 'deleted';
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    @staticmethod
    def describe(row):
        result = dict(row)
        result["definition"] = json.loads(row["definition"])
        return result

    def start(self, name, request_id):
        if not ID.fullmatch(name) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", request_id
        ):
            raise ValueError("invalid environment or request ID")

        # Retry before reading external catalog, including during an outage.
        def existing(db):
            return db.execute(
                """SELECT r.* FROM requests q JOIN runtimes r USING(runtime_id)
                WHERE q.id=? AND request_id=?""",
                (name, request_id),
            ).fetchone()

        with self.transaction() as db:
            prior = existing(db)
            if prior:
                return self.describe(prior)
        catalog = self.catalog()
        with self.transaction() as db:
            prior = existing(db)
            if prior:
                return self.describe(prior)
            if name not in catalog["environments"]:
                raise KeyError(name)
            previous = db.execute(
                "SELECT * FROM runtimes WHERE id=? ORDER BY rowid DESC LIMIT 1", (name,)
            ).fetchone()
            ws = db.execute(
                "SELECT * FROM workspaces WHERE id=? AND state!='deleted'", (name,)
            ).fetchone()
            if ws and ws["state"] == "deleting":
                raise Conflict("workspace deletion pending")
            if previous and previous["state"] in ACTIVE:
                if previous["stop"] or previous["state"] in ("stopping", "cleanup"):
                    raise Conflict("stop or cleanup pending")
                runtime = previous["runtime_id"]
            else:
                d = dict(catalog["environments"][name], revision=catalog["revision"])
                if not compatible(d):
                    raise Conflict("incompatible definition or artifact")
                if ws and (
                    not ws["persist"]
                    or not d["persist"]
                    or ws["size"] != d["workspace_bytes"]
                ):
                    raise Conflict(
                        "retained workspace incompatible; delete it explicitly"
                    )
                active = [
                    r
                    for r in db.execute("SELECT slot, definition,state FROM runtimes")
                    if r["state"] in ACTIVE
                ]
                defs = [json.loads(r["definition"]) for r in active] + [d]
                slots = {r["slot"] for r in active}
                disk = db.execute(
                    "SELECT coalesce(sum(size),0) FROM workspaces WHERE state!='deleted'"
                ).fetchone()[0]
                disk += sum(item["root_image_bytes"] for item in defs) + (
                    0 if ws else d["workspace_bytes"]
                )
                if (
                    sum(item["cpu"] for item in defs) > self.config["cpu"]
                    or sum(item["memory_mib"] for item in defs)
                    > self.config["memory_mib"]
                    or disk > self.config["disk_bytes"]
                    or (
                        d["root_image_bytes"] + (0 if ws else d["workspace_bytes"])
                        > shutil.disk_usage(self.path).free
                    )
                    or len(slots) >= 1024
                ):
                    raise Conflict("host capacity exhausted")
                slot = next(i for i in range(1024) if i not in slots)
                runtime = secrets.token_hex(16)
                workspace = ws["workspace_id"] if ws else secrets.token_hex(16)
                if not ws:
                    db.execute(
                        "INSERT INTO workspaces VALUES(?,?,?,?,?)",
                        (
                            workspace,
                            name,
                            d["workspace_bytes"],
                            d["persist"],
                            "allocating",
                        ),
                    )
                else:
                    db.execute(
                        "UPDATE workspaces SET state='reserved' WHERE workspace_id=?",
                        (workspace,),
                    )
                now = time.time()
                db.execute(
                    """INSERT INTO runtimes(runtime_id,id,definition,workspace_id,state,
                    deadline,boot_deadline,boot,slot) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        runtime,
                        name,
                        json.dumps(d),
                        workspace,
                        "queued",
                        now + self.config["max_seconds"],
                        now + self.config["boot_seconds"],
                        self.config["boot_id"],
                        slot,
                    ),
                )
            db.execute(
                "INSERT INTO requests VALUES(?,?,?)", (name, request_id, runtime)
            )
            return self.describe(
                db.execute(
                    "SELECT * FROM runtimes WHERE runtime_id=?", (runtime,)
                ).fetchone()
            )

    def stop(self, name, target):
        with self.transaction() as db:
            r = db.execute(
                "SELECT * FROM runtimes WHERE id=? AND runtime_id=?", (name, target)
            ).fetchone()
            if not r:
                raise Conflict("unknown runtime target")
            db.execute("UPDATE runtimes SET stop=1 WHERE runtime_id=?", (target,))
            return dict(runtime_id=target, state=r["state"], stop=True)

    def delete(self, name, target):
        with self.transaction() as db:
            w = db.execute(
                "SELECT * FROM workspaces WHERE id=? AND workspace_id=?", (name, target)
            ).fetchone()
            if not w:
                raise Conflict("unknown workspace target")
            if w["state"] not in ("detached", "deleting", "deleted"):
                raise Conflict("workspace in use")
            if w["state"] != "deleted":
                db.execute(
                    "UPDATE workspaces SET state='deleting' WHERE workspace_id=?",
                    (target,),
                )
            return dict(
                workspace_id=target,
                state="deleted" if w["state"] == "deleted" else "deleting",
            )

    def items(self):
        catalog = self.catalog()
        with self.transaction() as db:
            items = {
                k: dict(
                    id=k,
                    definition=dict(v, revision=catalog["revision"]),
                    state="not started",
                )
                for k, v in catalog["environments"].items()
            }
            for row in db.execute("""SELECT r.* FROM runtimes r JOIN
                    (SELECT max(rowid) AS last FROM runtimes GROUP BY id) latest ON r.rowid=latest.last"""):
                w = db.execute(
                    "SELECT * FROM workspaces WHERE id=? AND state!='deleted'",
                    (row["id"],),
                ).fetchone()
                removed = row["id"] not in items
                if removed and not w and row["state"] not in ACTIVE:
                    continue
                item = self.describe(row)
                item.update(removed=removed, workspace=dict(w) if w else None)
                items[row["id"]] = item
            return [items[k] for k in sorted(items)]

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import host
from api import application
from state import Conflict, State
from storage import root_disk
from supervisor import Supervisor


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        cfg = dict(
            cpu=1,
            memory_mib=256,
            disk_bytes=300 * 1024**2,
            max_seconds=600,
            boot_seconds=120,
            boot_id="boot-a",
            origin="https://sandbox.example.com",
        )
        d = dict(
            cpu=1,
            memory_mib=256,
            root_bytes=1024**2,
            root_image_bytes=1024**2,
            workspace_bytes=1024**2,
            persist=True,
            network=False,
            platform="linux/amd64",
            root_sha256="a" * 64,
            init_sha256="b" * 64,
            init_commit="c" * 40,
            source_image="local@sha256:" + "d" * 64,
        )
        self.data = dict(
            version=1, revision="e" * 40, environments=dict(dev=d, other=d.copy())
        )
        self.state = State(self.tmp / "state", cfg, lambda: self.data)
        self.worker = Supervisor(self.state)

    def advance(self, observed="live", marker=True):
        with (
            patch("host.prepare"),
            patch("host.launch"),
            patch("host.observation", return_value=observed),
            patch("host.ready", return_value=marker),
            patch("host.jail", return_value=self.tmp / "jail" / "root"),
            patch("host.workspace", return_value=self.tmp / "disk"),
            patch("host.run") as run,
        ):
            self.worker.reconcile("dev")
            return run

    def test_capacity_and_retries(self):
        with ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(lambda i: self.state.start("dev", str(i)), range(4)))
        r = rows[0]
        self.assertEqual(len({row["runtime_id"] for row in rows}), 1)
        with self.assertRaises(Conflict):
            self.state.start("other", "first")
        self.advance()
        self.advance()
        self.assertEqual(self.state.items()[0]["state"], "running")
        del self.data["environments"]["dev"]
        self.assertTrue(self.state.items()[0]["removed"])
        self.assertEqual(self.state.start("dev", "0")["runtime_id"], r["runtime_id"])
        self.state.stop("dev", r["runtime_id"])
        self.advance().assert_called_once_with("systemctl", "stop", host.unit(r))
        self.assertEqual(self.state.items()[0]["state"], "stopping")
        self.advance("gone")
        (self.tmp / "disk").touch()
        self.advance("gone")
        self.assertIn("flush unconfirmed", self.state.start("dev", "0")["message"])
        self.data["environments"]["dev"] = self.data["environments"]["other"].copy()
        self.data["environments"]["dev"]["persist"] = False
        with self.assertRaises(Conflict):
            self.state.start("dev", "replacement")
        self.data["environments"]["dev"]["persist"] = True
        replacement = self.state.start("dev", "replacement")
        self.assertEqual(replacement["workspace_id"], r["workspace_id"])
        self.assertNotEqual(replacement["runtime_id"], r["runtime_id"])
        self.state.stop("dev", r["runtime_id"])
        self.assertFalse(self.state.items()[0]["stop"])
        with self.assertRaises(Conflict):
            self.state.delete("dev", r["workspace_id"])

    def test_stop_before_dispatch_and_reboot(self):
        r = self.state.start("dev", "1")
        self.state.stop("dev", r["runtime_id"])
        with patch("host.launch") as launch:
            self.worker.reconcile("dev")
            launch.assert_not_called()
        self.assertEqual(self.state.items()[0]["state"], "cleanup")
        self.worker.update(r["runtime_id"], state="launching")
        self.advance("gone")
        self.assertIn("uncertain", self.state.items()[0]["message"])
        self.state.config["boot_id"] = "boot-b"
        self.advance("gone")
        self.assertEqual(self.state.items()[0]["state"], "cleanup")

    def test_only_one_id_obtains_last_slot(self):
        def start(name):
            try:
                return self.state.start(name, "1")["id"]
            except Conflict:
                return None

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(start, ["dev", "other"])).count(None), 1)

    def test_workspace_drive_honors_flushes_and_uses_main_init(self):
        r = self.state.start("dev", "1")
        cfg = {"kernel": self.tmp / "kernel"}
        cfg["kernel"].touch()
        with patch("host.volume", return_value=self.tmp):
            disk = host.workspace(cfg, r)
            disk.parent.mkdir(parents=True)
            disk.touch()
            with (
                patch(
                    "host.root_disk",
                    side_effect=lambda cfg, definition, path: path.touch(),
                ),
                patch("host.output", return_value="ext4"),
                patch("host.os.chown"),
            ):
                host.prepare(cfg, r, {"state": "reserved", "size": 0})
            vm = json.loads((host.jail(cfg, r) / "config.json").read_text())
        self.assertEqual(vm["drives"][1]["cache_type"], "Writeback")
        self.assertNotIn("vsock", vm)
        self.assertIn("init=/sbin/fc-init ", vm["boot-source"]["boot_args"])

    def test_expiry_requests_stop_without_confirming_guest_flush(self):
        r = self.state.start("dev", "1")
        self.advance()
        self.advance()
        self.worker.update(r["runtime_id"], deadline=0)
        self.advance().assert_called_once_with("systemctl", "stop", host.unit(r))
        self.advance("pending").assert_not_called()
        self.assertEqual(
            self.state.items()[0]["message"], "expired; guest flush unconfirmed"
        )
        self.advance("gone")
        (self.tmp / "disk").touch()
        self.advance("gone")
        item = self.state.items()[0]
        self.assertEqual(item["state"], "stopped")
        self.assertEqual(item["message"], "expired; guest flush unconfirmed")

    def test_artifact_mismatch(self):
        disk = self.tmp / "root"
        disk.write_bytes(b"corrupt")
        with patch("storage.download"), self.assertRaises(ValueError):
            root_disk({}, self.data["environments"]["dev"], disk)

    def test_ui_api_credentials_and_csrf(self):
        client = application(self.state, lambda: "sandbox-token").test_client()
        origin = self.state.config["origin"]

        def post(path, **kwargs):
            return client.post(
                path, base_url=origin, headers={"Origin": origin}, **kwargs
            )

        for token in ("", "Bearer status-token"):
            self.assertEqual(
                client.get("/sandbox", headers={"Authorization": token}).status_code,
                401,
            )
        self.assertEqual(
            post("/login", data=dict(token="sandbox-token")).status_code, 302
        )
        page = client.get("/", base_url=origin)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"environments/dev.yaml", page.data)
        self.assertEqual(client.get("/sandbox", base_url=origin).status_code, 401)
        self.assertEqual(
            post("/ui/dev/start", data=dict(request_id="1")).status_code, 403
        )
        import re

        csrf = re.search(rb'name="csrf" value="([^"]+)"', page.data)[1].decode()
        self.assertEqual(
            post("/ui/dev/start", data=dict(request_id="1", csrf=csrf)).status_code, 302
        )
        data = client.get(
            "/sandbox/dev", headers={"Authorization": "Bearer sandbox-token"}
        ).json
        self.assertEqual(data["runtime_id"], self.state.start("dev", "1")["runtime_id"])

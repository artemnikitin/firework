"""Read the active catalog and copy only verified disks into a runtime jail."""

import hashlib
import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from state import ID, compatible


def download(config, key, path):
    uri = config["bucket"].rstrip("/") + "/sandbox/" + key
    cmd = (
        ["aws", "s3", "cp", "--only-show-errors"]
        if uri.startswith("s3://")
        else ["gcloud", "storage", "cp", "--quiet"]
    )
    subprocess.run([*cmd, uri, str(path)], check=True, timeout=240)


def catalog(config):
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "catalog"
        download(config, "catalog.json", path)
        data = json.loads(path.read_bytes())
    if (
        data.get("version") != 1
        or not re.fullmatch(r"[a-f0-9]{40}", data.get("revision", ""))
        or not isinstance(data.get("environments"), dict)
        or not all(
            ID.fullmatch(k) and compatible(v) for k, v in data["environments"].items()
        )
    ):
        raise ValueError("invalid catalog")
    return data


def root_disk(config, definition, path):
    sha = definition["root_sha256"]
    download(config, "objects/" + sha, path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            digest.update(chunk)
    if (
        path.stat().st_size != definition["root_image_bytes"]
        or digest.hexdigest() != sha
    ):
        raise ValueError("root image size or digest mismatch")

# Dedicated operator sandboxes

The deployment example installs the `sandbox/` host service on a dedicated
Linux x86-64 KVM machine. The HTTPS process and the host supervisor share a
SQLite database on the expected workspace filesystem. Each runtime gets a
systemd unit, a jail, a private writable root disk and an independently
identified ext4 workspace. A reboot loses running VMs. A fresh request can
reuse a detached persistent workspace on the same host.

The host downloads `sandbox/catalog.json` from its configured S3 or GCS image
bucket. The GitOps sandbox workflow publishes its digests and revision. Each
start pins that catalog entry, verifies the downloaded size and SHA-256 and
boots the separate workspace as /dev/vdb. The guest init from Firework main mounts it
at /workspace. The fixture writes a bounded console marker before readiness.
Stop and deadline expiry terminate the VMM and report an unconfirmed guest
flush. A retained workspace can be reopened after the stop, and recent work
that was still buffered in the guest can be lost. The workspace drive uses
Firecracker Writeback mode so guest flushes reach the backing file.

Configure the operator CLI separately from the visibility endpoint:

```yaml
sandbox_endpoint: https://sandbox.example.com
sandbox_token_file: /path/to/sandbox-token
```

```sh
fireworkctl sandbox get
fireworkctl sandbox start --request-id my-first-boot dev
fireworkctl sandboxes get dev
fireworkctl sandbox stop --runtime-id RUNTIME_ID dev
fireworkctl sandbox workspace delete --workspace-id WORKSPACE_ID dev
```

The optional global `--sandbox-endpoint` overrides the URL. Keep the printed
mutation ID when retrying an uncertain response. The bearer API accepts GET
on /sandbox or /sandbox/ID, POST on /sandbox/ID/start or /stop, and DELETE on
/sandbox/ID/workspace. Send a JSON object with request_id, runtime_id, or
workspace_id respectively. Accepted mutations return HTTP 202. Inspect
observed progress with GET. Browser sessions last 15 minutes. Set sandbox_url
in the status control-plane configuration to link to the dedicated origin.

Run host contract and HTTP tests from the repository root with
`python3 -m pip install -r sandbox/requirements.txt` in a virtual environment,
then `python3 -m unittest discover -s sandbox`. These tests use injected host
observations. Verify jailed boot, network isolation, expiry, filesystem
durability and guest flush propagation on a KVM host before rollout.

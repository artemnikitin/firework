# Firework Configuration Reference

This document is the source of truth for Firework configuration formats.

## Configuration Surfaces

There are three main config surfaces:

1. **Agent config** (`/etc/firework/agent.yaml`) - how each node runs.
2. **Enricher input repo** (`defaults.yaml`, `services/*.yaml`, optional `tenants/*`) - user-facing desired state.
3. **Resolved node configs** (`nodes/<node>.yaml`) - fully resolved service assignments consumed by agents.

## 1) Agent Config (`agent.yaml`)

Examples:

- [`examples/agent.yaml`](../../examples/agent.yaml) (Git mode)
- [`examples/agent-s3.yaml`](../../examples/agent-s3.yaml) (S3 mode)
- [`examples/agent-gcs.yaml`](../../examples/agent-gcs.yaml) (GCS mode)
- [`examples/agent-demo.yaml`](../../examples/agent-demo.yaml) (multi-label demo)

### Required rules

- `store_type: "git"` requires `store_url`.
- `store_type: "s3"` requires `s3_bucket`.
- `store_type: "gcs"` requires `gcs_bucket`.
- If `node_name` is empty and `node_names` is empty, hostname is used.
- If `node_names` is empty but `node_name` is set, `node_names` becomes `[node_name]`.
- Each `node_labels` value must be a canonical node label: 1-63 lower-case
  letters, digits, or internal `-` characters. Values are de-duplicated and
  sorted, never coerced.

### Field reference

| Field | Required | Default | Notes |
|---|---|---|---|
| `node_id` | no | derived from `node_name` | Stable registry identity for mTLS control-plane integration. Max 128 bytes when `registry_url` is set (rejected, not truncated, since it is matched for exact equality against reported volume `bound_node`) |
| `node_name` | no | host name | Display/identity name for this node |
| `node_names` | no | derived from `node_name` | Config objects to fetch and merge (`nodes/<label>.yaml`). Reported as scheduling labels only when `node_labels` is empty |
| `node_labels` | no | `node_names` | Scheduling labels reported to the control-plane registry and matched against service `node_type`. No effect without a control plane. See [Node types and scheduling labels](#node-types-and-scheduling-labels) |
| `store_type` | no | `git` | `git`, `s3`, or `gcs` |
| `store_url` | git mode | - | Git repository URL |
| `store_branch` | no | `main` | Git branch |
| `s3_bucket` | s3 mode | - | S3 config bucket |
| `s3_prefix` | no | empty | Prefix before `nodes/` |
| `s3_region` | no | AWS default chain | Region for config bucket |
| `s3_endpoint_url` | no | empty | Custom S3 endpoint (LocalStack/MinIO) |
| `gcs_bucket` | gcs mode | - | GCS config bucket |
| `gcs_prefix` | no | empty | Prefix before `nodes/` |
| `gcs_project` | no | ADC project | GCP project containing the bucket |
| `gcs_credentials_file` | no | ADC | Service-account credentials file; omit on GCE |
| `poll_interval` | no | `30s` | Poll cadence |
| `guest_application_shutdown_timeout` | no | `15s` | Budget for application shutdown and descendant reaping; `1s` through `5m` |
| `guest_flush_timeout` | no | `15s` | Separate budget for guest sync and all persistent-volume unmounts together; `1s` through `5m`. The total host wait adds 15s for transport. The obsolete `guest_quiesce_timeout` key is rejected |
| `firecracker_bin` | no | `/usr/bin/firecracker` | Firecracker binary path |
| `state_dir` | no | `/var/lib/firework` | Runtime state (VM sockets/logs) |
| `images_dir` | no | `/var/lib/images` | Local image cache directory |
| `s3_images_bucket` | no | empty | Enables image sync from S3. Holds every architecture; see [image object layout](#image-object-layout) |
| `gcs_images_bucket` | no | empty | Enables native image sync from GCS. Holds every architecture; see [image object layout](#image-object-layout) |
| `log_level` | no | `info` | `debug`, `info`, `warn`, `error` |
| `api_listen_addr` | no | empty | Enables local API server when set |
| `enable_health_checks` | no | `true` | Health monitor toggle |
| `enable_network_setup` | no | `true` | TAP/bridge/iptables management toggle |
| `vm_subnet` | no | `172.16.0.0/24` | Guest subnet |
| `vm_gateway` | no | `172.16.0.1` | Bridge gateway IP |
| `vm_bridge` | no | `br-firework` | Shared bridge name |
| `out_interface` | no | empty | Outbound NIC for masquerade |
| `enable_capacity_check` | no | `true` | Hold services whose desired CPU or memory does not fit node capacity; the rest still reconcile and the node reports `capacity_exceeded` |
| `update_strategy` | no | `all-at-once` | `all-at-once` or `rolling` |
| `update_delay` | no | `0s` | Delay between updates in rolling mode |
| `traefik_config_dir` | no | empty | Enables Traefik dynamic config management for local and remote service routes |
| `traefik_unit` | no | `traefik.service` when `traefik_config_dir` is set | systemd unit whose main process serves `traefik_config_dir`. A guest address withdrawn from one service's route is given to another service only once this process has restarted or stopped, so it must be the only process serving that directory. If the unit cannot be inspected, such addresses stay held and status names the unit |
| `ingress_domain` | no | empty | Deployment-owned DNS suffix for `metadata.subdomain`. Final hostname is `<subdomain>.<ingress_domain>`. A bare domain only — no `*.`, scheme, port, or path. Validated/normalized at load (a trailing root dot is stripped) |
| `registry_url` | no | empty | Enables node register/heartbeat to control-plane registry |
| `registry_server_name` | no | empty | Optional TLS server name override for registry endpoint |
| `registry_cert_file` | when `registry_url` set | - | Node mTLS cert path |
| `registry_key_file` | when `registry_url` set | - | Node mTLS key path |
| `registry_ca_file` | when `registry_url` set | - | CA bundle for registry TLS validation (pre-provisioned trust anchor) |
| `registry_bootstrap_token` | no | empty | Bootstrap token used for automated cert enrollment (supports `${ENV_VAR}` expansion) |
| `registry_bootstrap_token_file` | no | empty | File path containing bootstrap token (trimmed; mutually exclusive with `registry_bootstrap_token`) |
| `registry_cert_renew_before` | no | `6h` | Proactive cert renewal window |
| `storage.local.path` | local volumes | - | Operator-mounted local storage pool; must be an actual mount point |
| `storage.local.capacity` | local volumes | - | Logical admission budget (`Mi`, `Gi`, or `Ti`) |
| `storage.shared.backend_id` | shared volumes | - | Stable deployment-wide backend identity. Max 128 bytes (rejected, not truncated, since it is matched for exact equality against reported volume `shared_backend_id`) |
| `storage.shared.path` | shared volumes | - | Operator-mounted shared storage root; must be an actual mount point |
| `storage.shared.capacity` | no | empty | Optional aggregate shared admission budget |

Notes for cert lifecycle:

- The bootstrap token is optional for steady-state renewals.
- If mTLS renew is rejected and no bootstrap token is configured, automatic recovery is not possible; rotate/provision node certs manually.

### Image object layout

One images bucket per cloud holds every architecture. Objects are stored under
an architecture prefix using the Go vocabulary (`amd64`, `arm64`) — not the AWS
`x86_64` spelling:

```text
<images-bucket>/
  amd64/tenant-1-kibana-rootfs.ext4
  amd64/vmlinux-5.10
  arm64/tenant-1-kibana-rootfs.ext4
  arm64/vmlinux-5.10
```

The agent resolves that prefix from the architecture of the running agent
binary, which is built for the node it runs on. It is not configurable: a node
can only ever address images built for its own architecture.

Local paths stay unprefixed. `images_dir` keeps the flat layout
(`/var/lib/images/tenant-1-kibana-rootfs.ext4`), and image paths in node configs
carry no architecture, so a single desired state serves a mixed-architecture
fleet — each node resolves the same logical image to its own build.

An architecture that has not been published yet fails at sync time with a
missing-object error, rather than booting a guest built for another
architecture — but only on a node that has no local copy of the image. A node
that already cached the image keeps using it and logs at debug level, because
sync falls back to the local copy whenever an object is absent. That fallback
predates the architecture prefix and is not specific to it.

The practical consequence: a node that already holds an image will not report
that its prefix is missing or incomplete in the bucket, so verify bucket
contents directly rather than relying on nodes to surface the gap. A freshly
provisioned node has no cache and does fail loudly.

## 2) Enricher Input Repository

Base layout:

```text
defaults.yaml            # optional
services/
  <service>.yaml         # optional, but typically present
tenants/
  <tenant-id>/
    <service>.yaml       # optional tenant expansion/override
```

### 2.1 `defaults.yaml` (optional)

Supported fields:

- `kernel`
- `vcpus`
- `memory_mb`
- `kernel_args`
- `health_check` (`type`, `port`, `path`, `interval`, `timeout`, `retries`)
- `volume_defaults` (`local_size`, `shared_size`)

Fallback precedence for each service field:

`service value` -> `defaults.yaml value` -> `built-in fallback`

Built-in fallbacks:

- `kernel`: `/var/lib/images/vmlinux-5.10`
- `vcpus`: `1`
- `memory_mb`: `256`
- `kernel_args`: `console=ttyS0 reboot=k panic=1 pci=off init=/sbin/fc-init`
- `health_check.interval`: `10s`
- `health_check.timeout`: `5s`
- `health_check.retries`: `3`
- `volume_defaults.local_size`: `10Gi`
- `volume_defaults.shared_size`: `10Gi`

### 2.2 `services/*.yaml`

Required fields (validated):

- `name`
- `image`
- `node_type`

Supported fields:

| Field | Required | Notes |
|---|---|---|
| `name` | yes | Service name (unique) |
| `image` | yes | Rootfs path used by runtime |
| `node_type` | yes | Hard placement requirement: the control-plane scheduler places the service only on a node whose registered labels include it. Also the group key, and so the `nodes/<node_type>.yaml` name, of direct enricher output. Canonical node-label syntax (1-63 lower-case letters, digits, or internal `-`). See [Node types and scheduling labels](#node-types-and-scheduling-labels) |
| `kernel` | no | Kernel path |
| `vcpus` | no | vCPU count |
| `memory_mb` | no | Memory in MiB |
| `kernel_args` | no | Kernel boot args |
| `network` | no | When true, networking is configured |
| `port_forwards` | no | Host-to-guest DNAT mappings; required for remote Traefik routing. Reachable from external traffic and from co-located guests addressing the host IP (hairpin). Each `host_port` is a node-exclusive claim — see [Host-port claims](#host-port-claims) |
| `health_check` | no | `type` supports `http` or `tcp` |
| `env` | no | Env vars injected via kernel args; values with whitespace are encoded |
| `links` | no | Same-node service links (`env` gets resolved URL) |
| `metadata` | no | Arbitrary key/value tags. Public routing: set **either** `subdomain` (one DNS label; final host is `<subdomain>.<ingress_domain>`) **or** `host` (exact hostname, used verbatim). Setting both is an error |
| `anti_affinity_group` | no | Scheduler anti-affinity preference |
| `cross_node_links` | no | Cross-node env injection (`host_ip:host_port`); set `protocol` on a link to inject a full URL such as `http://host_ip:host_port`. Links sharing the same `env` join into a comma-separated list in spec order (e.g. a multi-peer `discovery.seed_hosts`); unresolvable links are skipped |
| `node_host_ip_env` | no | Env var name to inject current node host IP |
| `volumes` | no | Persistent-volume declarations (`name`, `type`, `mount_path`, optional `size`) |

Volume `size` accepts positive integer `Mi` and `Gi` values. Names must be
DNS-label-like, mount paths must be clean absolute paths of at most 256 bytes
(the limit the registry enforces on reported volume status; a longer path is
rejected here rather than accepted only to later drop the whole node's status
telemetry), and duplicate or overlapping mount paths are rejected. A
non-empty tenant `volumes` list replaces the inherited list. See
[Persistent Volumes](../persistent-volumes.md)
for lifecycle and safety semantics.

#### Host-port claims

A `host_port` is a node-scoped exclusive resource: the agent installs one DNAT
rule per claim, and two colocated services claiming the same port would produce
rules with identical match criteria and different guest destinations, so only
one of them would ever receive traffic.

- Repeating a `host_port` inside one service is always invalid and is rejected
  by `configcheck` and by the enricher.
- Repeating a `host_port` across services is valid only while placement keeps
  them on different nodes. `configcheck` reports it as a `repeated_host_port`
  warning because it cannot know the placement.
- The scheduler treats a service's claims atomically: it places the service
  only on a node where every claim is free, and otherwise leaves it `pending`
  with reason `host_port_conflict` (or `duplicate_host_port_claims` for a
  service that repeats its own port).
- The agent rejects a rendered node config whose services conflict on a host
  port before changing any networking or service state, reporting
  `host_port_conflict` and leaving the revision unapplied.

#### Node types and scheduling labels

`node_type` is a hard requirement; `anti_affinity_group` is a preference.

- An agent registers its `node_labels` (or, when that is empty, its
  `node_names`) with the control-plane registry. A service with
  `node_type: compute` is eligible only for a ready node advertising the
  `compute` label; matching is exact.
- The label filter runs before capacity, host-port, and storage checks, and
  anti-affinity is evaluated among eligible nodes only. A node with spare
  capacity but without the label is never used.
- When no active node advertises the label the service stays `pending` with
  reason `no_matching_node_type`. When matching nodes exist but none fits, the
  usual reason (`insufficient_compute_capacity`, `host_port_conflict`, or a
  storage reason) is reported for the matching nodes. A service whose local
  volumes are bound to a node that lacks the label is also
  `no_matching_node_type`, because its data cannot move.
- An existing placement is kept only while its node still advertises the
  label. If the label disappears the service moves to another matching node,
  or, if there is none, becomes pending — and a pending service is omitted from
  the rendered configs, so its VM is stopped.
- Labels are read at registration, so changing `node_labels` takes effect when
  the agent restarts and re-registers.
- Desired revisions published before `node_type` was carried into the resolved
  service have no `node_type` and remain unconstrained until the events role
  republishes.
- A service held because its volume record is unreadable keeps running at its
  last placement, without the label check, until the record is repaired.
- Direct Git and object-storage modes are unchanged: the agent fetches the
  `node_names` objects and `node_labels` has no effect.

Deployments whose `node_names` are instance IDs must set `node_labels` to the
node types they serve before services can be placed on them.

### 2.3 `tenants/*` (optional)

Tenant files support two modes:

- **Override mode:** base `services/<name>.yaml` exists -> tenant file overrides non-zero fields.
- **Standalone mode:** no matching base service and `node_type` is set -> tenant file becomes full service spec.

Standalone mode defaults `image` to:

`/var/lib/images/<tenant-id>-<base-file-name>-rootfs.ext4`

Tenant expansions rewrite links to tenant-prefixed service names automatically.

## 3) Control Plane Config (`controlplane.yaml`)

`cmd/controlplane` and the operator-only `firework-node-maintenance` command
use YAML config files with these important fields:

| Field | Required | Description |
|---|---|---|
| `role` | no | `registry`, `events`, `controller`, `api`, `node-maintenance`, or `all` (default `all`). The maintenance command requires `node-maintenance` |
| `registry_listen_addr` | registry/all | HTTPS bind address for registry APIs |
| `events_listen_addr` | events/all | HTTPS bind address for GitHub webhook API |
| `api_listen_addr` | api/all | HTTPS bind address for the read-only operator API and UI |
| `operator_token` | api/all | Dedicated operator bearer token; mutually exclusive with `operator_token_file` |
| `operator_token_file` | api/all | File containing the dedicated operator token |
| `ingress_domain` | no | Deployment-owned DNS suffix used by api/all to resolve `metadata.subdomain` into a public service URL; exact `metadata.host` values do not require it |
| `state.backend` | no | `s3` (default) or `gcs` |
| `state.prefix` | no | Prefix for control-plane state objects (default `cp/v1`) |
| `state.s3.bucket` | S3 mode | Bucket for control-plane state and rendered configs |
| `state.s3.region` | no | S3 region |
| `state.s3.endpoint_url` | no | Custom S3 endpoint (MinIO/LocalStack) |
| `state.s3.force_path_style` | no | Force path-style S3 requests |
| `state.gcs.bucket` | GCS mode | Bucket for control-plane state and rendered configs |
| `state.gcs.project` | no | GCP project containing the state bucket |
| `state.gcs.credentials_file` | no | Service-account credentials file; omit for Application Default Credentials |
| `leader_lease_ttl` | controller/all | Controller leadership lease TTL |
| `leader_renew_interval` | controller/all | Leadership renewal interval |
| `node_stale_ttl` | controller/all | Freshness threshold for schedulable nodes |
| `node_down_retention` | no | How long an explicitly down node stays visible before retirement is eligible (default `24h`; must exceed `node_stale_ttl`) |
| `node_stale_retention` | no | How long an unexpectedly stale node stays visible before retirement is eligible (default `168h`; must exceed `node_stale_ttl`) |
| `node_retirement_enabled` | no | Enables registry retirement after explicit-empty read-back and generation fencing (default `false`) |
| `node_retirement_dry_run` | no | Logs eligible retirement decisions without writing tombstones or deleting records (default `true`) |
| `controller_tick` | controller/all | Scheduling/publish loop tick |
| `api_snapshot_ttl` | no | How long the read-only API reuses one deployment snapshot (default `5s`; `0` rebuilds on every request). The controller never uses it |
| `target_branch` | events/all | Git branch filter (default `main`) |
| `config_dir` | no | Optional subdirectory in cloned repo for enrichment input |
| `github_webhook_secret` | events/all | Validates `X-Hub-Signature-256`; mutually exclusive with `github_webhook_secret_file` |
| `github_webhook_secret_file` | events/all | File containing the GitHub webhook secret; mutually exclusive with `github_webhook_secret` |
| `reconcile_on_start` | no | Reconcile `git_repo_url` when the events role starts |
| `git_repo_url` | when `reconcile_on_start` | Git repository used for startup reconciliation |
| `tls.cert_file` | role with HTTPS | Server TLS cert |
| `tls.key_file` | role with HTTPS | Server TLS key |
| `tls.client_ca_file` | registry/all | Client cert CA for node mTLS validation |
| `enrollment.ca_file` | registry/all | Node client-cert signing CA cert |
| `enrollment.ca_key_file` | registry/all | Node client-cert signing CA key |
| `enrollment.node_cert_ttl` | no | Issued node cert lifetime |
| `enrollment.bootstrap_tokens` | registry/all | Token list for automated node enrollment |

See [`examples/controlplane.yaml`](../../examples/controlplane.yaml).
The separate maintenance config can be minimal; see
[`examples/node-maintenance.yaml`](../../examples/node-maintenance.yaml).

## 4) Resolved Node Configs (`nodes/<node>.yaml`)

Agents consume this schema:

```yaml
node: "node-or-instance-id"
host_ip: "10.0.1.42"   # optional, used for cross-node links and remote Traefik routing
desired_revision: "desired-..."       # control-plane generated
placement_revision: "placement-..."   # control-plane generated
rendered_revision: "rendered-..."     # control-plane generated
services:
  - name: "svc-a"
    image: "/var/lib/images/svc-a-rootfs.ext4"
    kernel: "/var/lib/images/vmlinux-5.10"
    vcpus: 1
    memory_mb: 256
    volumes:
      - name: "data"
        type: "local"
        mount_path: "/var/lib/svc-a"
        size_bytes: 10737418240
        bound_node: "node-or-instance-id"
        resize_generation: 1
```

Notes:

- `host_ip` is optional and usually added in scheduled multi-node flows. It is used for
  cross-node links and for remote Traefik routes to services on peer nodes.
- Traefik route generation requires `traefik_config_dir` on the agent and a routing key on
  the service — either `metadata.subdomain` or `metadata.host`. Local routes proxy to the
  VM guest IP; remote routes proxy to the peer node's `host_ip` and the first
  `port_forwards[].host_port`.
- `services` is required. `services: []` declares a node that runs nothing; see
  [empty and unknown desired state](#empty-and-unknown-desired-state).
- revision fields are emitted by the controller and let registry-enabled agents
  acknowledge a stable rendered revision. Direct-Git configs may omit them.
- `size_bytes`, `bound_node`, `shared_backend_id`, and `resize_generation` are
  resolved/system-owned volume fields. Direct-Git local configs must contain a
  `bound_node` matching the agent's stable `node_id`. When editing these files,
  **bump `resize_generation` whenever `size_bytes` changes** to identify each
  request explicitly; the control plane does this automatically. The runtime
  compares both size and generation, so a size change can still trigger a
  resize at an unchanged or zero generation. `configcheck --node-config <file>`
  warns about a declared size with no generation; it does not reject it or
  compare the file with previous revisions. See
  [persistent volumes](../persistent-volumes.md).
- `metadata.subdomain` is the portable, deployment-neutral form: it is exactly one DNS
  label and the agent forms the final hostname as `<subdomain>.<ingress_domain>`. It
  requires the agent's `ingress_domain` to be set and `traefik_config_dir` to be enabled;
  otherwise the revision fails rather than silently producing no route. Because deployments
  provision a single-label wildcard certificate (`*.<ingress_domain>`), only one label is
  allowed — `myservice.mysub` is rejected.
- `metadata.host` is an exact hostname used verbatim, retained for backward compatibility
  and custom/internal-host routing. Exact custom hosts require separately compatible DNS and
  TLS configuration that the deployment does not manage. On an installation that leaves
  Traefik management disabled, a legacy `metadata.host` generates no route (historical
  no-op); `metadata.subdomain` is rejected in that mode.
- The same resolver is used for local and remote routes, so a given service resolves to an
  identical `Host(...)` rule regardless of where it is scheduled. Two services that resolve
  to the same hostname are rejected by enricher input validation. At the agent, a hostname
  conflict among the node's own services fails the revision; a conflict involving a peer
  service is resolved deterministically (local services win, then peers in node-name order)
  and the losing route is skipped with a warning, so a stale peer config from an in-flight
  reschedule cannot fail the sync cluster-wide.
- If the peer node configs cannot be listed, the agent keeps the existing `remote-*.yaml`
  files as last-known-good, still applies local routes, and retries on the next poll. The
  degraded state is exposed as the `firework_agent_remote_route_sync_degraded` gauge.
- Remote Traefik routing is available when the config store can list peer node
  configs, such as the S3- or GCS-backed control-plane flow.
- `health_check.target` can be set directly, but enriched configs usually use `port`/`path` and let the agent compose the target from guest IP.

### Empty and unknown desired state

An agent distinguishes a node that should run nothing from a node whose desired
state it cannot read, and only the first stops workloads:

| Config as read by the agent | Meaning | Agent behavior |
| --- | --- | --- |
| `services: []` | Explicit empty desired state | Reconcile normally: stop and remove every local VM, its health check, port forwards, and network devices, and sync local Traefik routes to empty |
| Missing object or file, read failure, or invalid YAML | Unknown | Keep every running service and route; report `config_fetch_failed` or `config_parse_failed` and retry |
| Empty file, empty document, `services` omitted, or `services: null` | Unknown (not empty) | Same as above, reported as `config_parse_failed` |

With several `node_names`, the agent reconciles only when every label was
fetched and parsed; one unknown label keeps the whole node at its last applied
state.

In the control-plane flow, the controller never deletes `cp/v1/nodes/<node>.yaml`:

- an active node with no assignment receives `services: []` for the current
  revision;
- a registered node outside the placement (draining, down, or stale) receives
  `services: []` once every service in its current config has been removed from
  desired state or placed on an active node. A config that still holds a desired
  service with no active placement is left as it is, so a fleet-wide registry
  outage cannot empty every node;
- a missing or unreadable config, or one with no registry record, is left
  untouched. Missing is unknown, not empty: an older controller deleted the
  config of a node that left the placement, and that node may still be running
  the only copies of its services.

**Direct Git mode:** to stop everything a label runs, commit its file with
`services: []`. Deleting `nodes/<label>.yaml` does not stop anything — the agent
reports a fetch failure and keeps the last applied services running. Keep the
empty file for as long as any agent may still read that label.

## 5) CI-Only Fields (Not Used By Firework Runtime)

Some repositories (for example `firework-gitops-example`) include extra fields for image-build pipelines, such as:

- `source_image`
- `rootfs_size_mb`

These are not part of Firework runtime config structs; they are ignored by Firework and consumed by external CI/build tooling.

## See Also

- High-level overview: [`../../README.md`](../../README.md)
- Architecture: [`../architecture/README.md`](../architecture/README.md)

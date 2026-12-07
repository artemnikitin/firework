# Deployment visibility

Firework exposes a provider-neutral, read-only deployment API from the
control-plane `api` role. The same process serves a small web UI and the API
consumed by `fireworkctl`.

## API

The API is HTTPS-only and requires a dedicated operator bearer token. This
token must be different from webhook secrets, node bootstrap tokens, and node
certificates.

```text
Authorization: Bearer <operator-token>
```

Endpoints:

```text
GET /healthz
GET /v1/status
GET /v1/nodes
GET /v1/nodes/{node_id}
GET /v1/services
GET /v1/services/{service_name}
GET /v1/volumes?state=STATE&limit=N&offset=N
GET /v1/volumes/{service}/{volume}
```

`/healthz` is unauthenticated. List responses contain `api_version`,
`observed_at`, `count`, and a deterministically sorted `items` array. Supported
filters are `state` for nodes and `state`, `health`, and `node` for services.
The retired-node state is available only when requested explicitly with
`state=retired`; ordinary node lists remain active registry records only.
Volume list states are `active`, `pending`, `node_unavailable`,
`backend_unavailable`, `retained`, `orphaned`, and `invalid`. Volume list
responses accept an optional state filter and bounded `limit` (default 100,
maximum 500) and `offset`, and return `total` and `has_more` metadata.

Node capacity is requested capacity, not measured utilization. CPU and memory
`allocated` values are the sum of desired services assigned to the node.
Storage allocation is the durable persistent-volume reservation used by the
scheduler, including retained volumes and the larger of effective/applied size
during a shrink. `available` is capacity minus allocated with a floor of zero;
these values do not represent filesystem I/O or blocks written by guests.
Node storage reports `configured: false` for a pool the node does not have,
so it is never shown as zero capacity; a shared pool configured without an
aggregate capacity (for example, elastic storage) reports `unbounded: true`,
and its capacity and available bytes are not meaningful.

Service list and detail responses build their volume view through one merge,
so their counts and desired, applied, and allocated bytes always agree for
the same snapshot. The merge starts from the durable records, which are kept
when an agent observation is empty or covers only some of the service's
volumes, and overlays the placed node's observation only when it is current.
A zero or omitted observed applied size never replaces a positive durable
one.

The controller folds an agent's volume observation into the durable record
only when it is current evidence: the node is not down, the status is
supported and was received within `node_stale_ttl`, it was made against the
currently published placement and rendered revisions, and it comes from the
node that placement assigns the service to. So neither a stale heartbeat nor
a previous placement of a shared volume can change its resize state.

Missing data fails closed:

- expired leases of `ready` or `draining` nodes become `stale`; a node whose
  current agent reported an explicit shutdown stays `down` after its lease
  ages, because shutdown is a lifecycle fact rather than a transport
  observation;
- unplaced desired services are `pending`, carrying the scheduler's reason code
  (for example `insufficient_compute_capacity`, `volume_capacity_unavailable`,
  `node_storage_exhausted`, `storage_capacity_unknown`, `volume_record_invalid`,
  `no_matching_node_type`, which names the required `node_type`, or
  `host_port_conflict`, which names the contested port and the service
  already holding it). See [fireworkctl](fireworkctl.md) for what each storage
  reason means and how to resolve it;
- placed services with missing, stale, or unsupported agent status are
  `unknown`;
- VM state and health remain separate, so a service can be `running` and
  `unhealthy`;
- an absent health check is `not_configured` only when fresh agent status is
  available.

The API returns image and kernel basenames, never environment values, kernel
arguments, credentials, full logs, or unbounded errors.

Every endpoint reads one immutable deployment snapshot. It is rebuilt from
object storage at most once per `api_snapshot_ttl` (default 5 s), and
concurrent requests during a rebuild share it, so the overview's parallel
requests and several polling operators cost one scan. `observed_at` is the
snapshot's build time. A failed rebuild is never cached and an older snapshot
is never served in its place. The controller does not use this cache.

A node or volume record that cannot be read or decoded, or whose identity
does not match its key, is left out of the normal snapshot and listed in
`problems` (`kind`, the identifier from its key, and `record_unreadable` or
`record_invalid`) on list and status responses, instead of failing every
endpoint. Invalid node records leave their node configs untouched and create
no separate durable quarantine metadata. Such a fleet
is never `converged`: it is `degraded` with
`projection_incomplete`, or `unknown` with `node_record_unreadable` when the
desired revision is empty and the unreadable node could still be running old
workloads. Failing to list records, or to read the desired, placement, or
rendered state, still fails the request.

Node and service lists remain unpaginated. Volume summaries use bounded pages
after lifecycle filtering; each snapshot still reads every volume record,
which is intended for deployments of a few thousand retained volumes.

`/v1/volumes` and `/v1/volumes/{service}/{volume}` expose desired and retained
data from the same merged snapshot as service detail. `active` means a desired
volume has a usable bound node or advertised shared backend and is prepared or
durably applied. `pending` means preparation or resize is incomplete.
`node_unavailable` and `backend_unavailable` preserve the binding while the
required resource cannot currently be used. `retained` means the volume record
outlived its desired declaration; `orphaned` means it is attached to a retired
node or a shared backend no longer advertised by the active fleet. `invalid`
means the record needs repair; malformed payload contents are not echoed into
the response. List `problems` identifies unreadable or invalid source keys.

Node retirement is a metadata operation: it leaves the explicit empty node
config and every volume record in place. It cannot stop a disconnected VM. See
[node retirement and recovery](node-lifecycle.md) for the disabled-by-default
retention settings and the externally fenced tombstone recovery procedure.

## Agent convergence status

Registry heartbeats include a bounded `agent_status` schema shared with the
agent-local `/status` endpoint. It reports agent version, observation time,
desired/placement/rendered/applied revisions, reconciliation phase, typed
conditions, and fixed-shape service summaries.

The control plane accepts status schema v1 and v2. V2 adds a separately
bounded `actual_only_services` list containing every VM manager record that is
not in the node's desired config. Each entry reports the service name, VM
state, running PID, and a bounded VM or volume error; actual-only entries do
not include volume summaries. V2 always sends an explicit list, including
`[]` when there are no tracked actual-only records. The registry preserves the
old v1 wire shape and treats its omitted inventory as unknown.

The list is capped at 256 entries. `actual_only_services_truncated: true`
means the snapshot cannot prove absence. `actual_only_services_incomplete:
true` independently reports an unavailable process scan or a process that no
service accounts for, even if the list is empty. Such telemetry is accepted
by the registry but cannot prove absence. An entry for the service blocks its
absence claim, including `failed`, `stopped`, or `recovery_pending`; a failure
state by itself does not prove execution ended. Node detail returns the fresh
inventory and both completeness flags.

Actual-only inventory completeness does not determine fleet health. An
incomplete scan by itself does not make a healthy node unknown. The fleet
still uses the reported desired workloads, revisions, and conditions:
`VMRecoveryReady: false` keeps its recovery degradation, and service holds
such as `unaccounted_vm` or `resource_held` keep their existing reasons and
messages in service and node detail. Incompleteness only prevents a claim
that a former service is absent.

When a service moves, service detail and `/v1/status` report
`previous_node_unconfirmed` until the former node freshly reports a complete
v2 inventory matching its applied current node config, with the service absent
from both that config and both status lists. The node can keep other services.
V1, truncated, incomplete, or stale telemetry cannot establish this proof.

The wait also ends when the former node is retired or reaches its configured
down/stale retention threshold, with retirement enabled or disabled. This is
a waiting policy, not evidence of VM termination or permission to reuse data.
Unresolved executions of services removed from desired state remain in the
fleet's warning list until proof or expiry; they do not inflate desired counts.
Registry retirement fences later control-plane writes and cannot stop a
disconnected VM. See [node lifecycle](node-lifecycle.md) for timing and recovery.

The same ownership wait applies to any removal or move on a healthy node
running a v1 agent. Continued heartbeats prevent stale expiry, and v1 cannot
prove absence, so the marker remains until the agent is upgraded or another
retirement condition applies. This is expected during the control-plane-first
rollout; see the [rollout limits](node-lifecycle.md#agent-rollout-and-owner-history-limit).
With v2 agents, a removal or move normally causes two placement publications:
the first changes the assignment, and a later pass drops the former owner
after its complete absence acknowledgement. Nodes then acknowledge the new
rendered revision as usual; the fleet can briefly show publication progress.

The wire payload accepts at most 16 unique conditions, 256 service summaries,
and 25 volumes per service. Messages are sanitized and capped at 256
characters; revisions, names, condition types, reason codes, agent version,
per-service state/health/network fields, and per-volume identifier/path
fields are all length-bounded too, since 256 services x 25 volumes multiplies
a single unbounded field into megabytes. When an agent has more than 256
desired services it sets
`services_truncated` and reports the full desired count, but that snapshot
cannot prove convergence. Older heartbeats which omit `agent_status` remain
valid and are represented as unknown.

Every request body is capped before it is read or decoded, and a body over
its endpoint's cap receives `413 request_too_large`:

| Endpoint | Cap |
| --- | --- |
| `POST /v1/nodes/enroll` (pre-authentication) | 64 KiB |
| `POST /v1/nodes/renew`, `register`, `{id}/state` | 256 KiB |
| `POST /v1/nodes/heartbeat` | 16 MiB, above the largest valid status |
| `POST /v1/events/github` (before signature verification) | 25 MiB, GitHub's delivery ceiling |
| `POST /login` | 4 KiB |

An oversized login form returns HTTP 413 with `{"error":"request_too_large"}`
without a redirect or session cookie. Forms at or below the cap retain the
usual login success or failure redirects.

Status validation is closed-world: `vm_state`, `health`, and volume `type`
and `state` must be values from the published vocabularies, condition types,
service names, and volume IDs within a service must be unique, and sizes must
not be negative. A schema version newer than the control plane supports is
rejected rather than stored. A heartbeat whose envelope is valid but whose
`agent_status` is not still updates liveness, capacity, storage, and host IP;
the stored status is cleared and the response is
`422 invalid_agent_status`, so the agent keeps its registration and the
rejection is visible instead of silent. An agent whose heartbeat is refused
with `413` resends it once without `agent_status` so liveness still lands.

Blocking stages are reported separately: config fetch/parse, capacity, image
sync, host networking, VM reconciliation, and local route publication. Peer
route refresh is non-blocking; failure preserves last-known-good remote routes,
allows the revision to apply, and sets `PeerRoutesReady=false` with a bounded
reason/message.

The local `/status` response, heartbeat payload, and
`firework_agent_status_phase`/`firework_agent_status_condition` gauges are
derived from the same status snapshot. Metric labels contain only the bounded
phase, condition type, and condition status; free-form messages never become
labels.

Agent reconciliation phases are `unknown`, `reconciling`, `ready`, and
`failed`. A service summary is reported as fully current only when the current
desired and placement revisions match and the reporting agent has both observed
and applied the current rendered revision. During publication or rollout
transitions, mismatched placement fails closed to `pending` instead of
presenting an older VM as the current desired service. Stale/down nodes remain
separate lifecycle states and are never inferred to be failed or healthy.

A node that has observed the current rendered revision but not applied it keeps
`reason_code: agent_status_revision_mismatch` on every service placed on it. Its
per-service VM state and health are still projected, because they are fresh and
self-consistent: one service that cannot converge must not erase visibility into
the rest of the node. A service whose own VM state is outside the published
vocabulary — `recovery_pending`, for example — is still reported as `unknown`,
so the service that actually cannot converge remains the one that stands out.
Service detail keeps the stricter rule: runtime fields such as the actual node,
applied revision, PID, and network address appear only for an applied revision.

Older heartbeats without `agent_status` continue to register normally. Their
actual service state is reported as `unknown` until the agent is upgraded.

`GET /v1/status` derives the current fleet revision state from desired,
placement, rendered, and fresh registry snapshots. It does not persist a
second state machine:

- `published`: desired/rendered state exists, but no relevant fresh agent has
  observed the current rendered revision yet;
- `progressing`: at least one relevant agent is applying the current revision,
  or every node converged but a running service's configured health check has
  not passed yet (`service_health_pending`) or a desired service is not
  running (`service_not_running`);
- `converged`: every relevant node is fresh and has applied it with no false or
  unknown blocking condition, and every desired service is running and healthy
  or without a health check;
- `degraded`: convergence criteria are met, but at least one node reports a
  non-blocking condition false — the peer-route condition
  (`peer_routes_degraded`), or `VolumeSizesApplied`
  (`volume_size_rejected`), meaning a volume is running at an effective size
  because the requested one was refused. The revision itself also reports
  `volume_size_rejected` while any retained record carries a standing refusal:
  once the refusal is acknowledged the rendered config carries the effective
  size, so the record is the only thing that still knows the operator's request
  stands. A service whose retained volume record could not be read is likewise
  degraded rather than converged: it keeps running its last applied
  configuration, but the desired revision was not applied to it. A fleet
  whose nodes converged but which runs an unhealthy service is degraded with
  `service_unhealthy`;
- `failed`: scheduling left a service pending, or a relevant agent reports a
  blocking failure for the current revision;
- `unknown`: required node status is missing, unsupported, truncated, stale,
  or down.

The response includes deterministic node sets for converged, degraded,
progressing, failed, stale, down, and unknown nodes, plus `services` counts
(`desired`, `running`, `ready`, `pending`, `unhealthy`, `unknown`) taken from
the same per-service projection as `/v1/services` and the sorted
`unhealthy_services` names, so the overview needs no per-node or per-service
request to show what is not serving. `ready` counts running services whose
health check passed or that have none; the agent's own `ready_services` uses
the same rule, so a configured check that has not succeeded yet is never
counted as ready.

Status freshness uses the control plane's receipt clock: a node's status is
current only while both its last heartbeat and the receipt of that status are
within `node_stale_ttl`. The agent's `observed_at` is diagnostic and does not
gate freshness, so agent clock skew cannot hold status open or expire it
early. When a node's status cannot be used, its reason code says why:

| Reason | Meaning |
| --- | --- |
| `node_down` | The current agent reported an explicit shutdown |
| `node_stale` | No heartbeat within `node_stale_ttl` |
| `agent_status_invalid` | The latest heartbeat's status failed validation and was refused with `422` |
| `agent_status_unsupported_schema` | The agent sends a status schema this control plane does not support |
| `agent_status_missing` | The heartbeat carried no status (for example, an older agent) |
| `agent_status_stale` | The stored status is older than `node_stale_ttl` |
| `agent_status_revision_mismatch` | Status is fresh but describes a different revision | A rendered revision with
zero relevant nodes can converge only when the desired service set is also
empty, and even then only once every node the control plane has a record for
confirms it via a fresh heartbeat that has actually observed the empty
revision. Active nodes receive an explicit empty config, but a node outside
the placement (draining, down, or stale) is emptied only when nothing in its
current config is still desired and unplaced, and its agent may not be polling
at all; treating every known node as relevant here is what stops an empty
desired state from reporting converged while old workloads may still be up.
See [empty desired state](configs/README.md#empty-and-unknown-desired-state).

## CLI

For a first-time walkthrough, see the concise [`fireworkctl` user guide](fireworkctl.md).

Run `fireworkctl` without a command, or with `--help`, to list the available
commands and global options.

```text
fireworkctl nodes
fireworkctl status
fireworkctl node <node-id>
fireworkctl services --health unhealthy
fireworkctl service <service-name> --output json
```

Commands support `--output table|json`; list commands accept the documented
state and health values shown by their subcommand help. All commands accept
`--watch 5s`. Table watch mode refreshes the terminal; JSON watch mode emits
one compact JSON object per line without terminal control sequences. Global
configuration flags must precede the command and support both `--config path`
and `--config=path` forms:

```text
fireworkctl --endpoint https://status.example.com \
  --ca-file /path/to/ca.pem \
  --token-file /path/to/operator-token \
  nodes
```

Configuration precedence is command-line flags, `FIREWORK_API_*` environment
variables, then `~/.config/firework/config.yaml`:

```yaml
endpoint: https://status.example.com
ca_file: /path/to/ca.pem
token_file: /path/to/operator-token
```

Authentication failures exit with code 3 and unknown resources with code 4.

Service detail JSON exposes `observed_at` for the API snapshot and
`service_observed_at` for the latest agent service observation. Port-forward
objects use `host_port` and `vm_port` field names consistently with the rest of
the API. `network_address` reflects the runtime-assigned guest address only
when the reporting agent has applied the current rendered revision.

## Web UI

Open the API origin in a browser and enter the operator token. The server
derives an HTTP-only, secure, same-site session cookie; the token is not stored
in local storage or exposed to JavaScript. The default overview groups node and
service totals by lifecycle state. Each state links to its filtered list, and
the Nodes and Services views link to fixed-order detail tables. Node CPU,
memory, and local-volume storage are shown with allocated/available values and
capacity bars; a pool the node does not have reads "Not configured", never
0 B / 0 B. Node details also show the node's shared pool and backend. Service
lists show a prominent disk summary, and
details show local/shared reservation and applied size plus the per-volume
table, which carries requested, effective, and applied sizes so a refused
request is visible rather than left to a revision diff. Service details also
include a clickable HTTPS public URL when routing
metadata resolves through the API role's `ingress_domain` (or uses an exact
`metadata.host`). The overview's convergence table includes service counts and
links to unhealthy services, and every list and the overview show a notice
naming any record the API skipped. The Services view filters by state,
health, and node, matching the API and CLI filters. All views refresh
automatically. The next refresh is scheduled only after the current load
finishes, so polling never cancels a slow page; navigation cancels the
previous request, and a response that arrives after a newer one started is
discarded, so a slow load can never overwrite the view you navigated to.

Rotate access by replacing the operator token secret and restarting the API
role. Existing browser sessions become invalid because their derived session
value no longer matches.

An applied node revision acknowledges processing the desired configuration; it
does not assert that every VM is healthy. A `recovery_pending` service keeps its
individual status and makes fleet status degraded with `vm_recovery_pending`.
Quarantined survivors removed from desired configuration remain reported until
their runtime ownership is resolved. Independent services continue reconciling.
A desired service waiting on resources retained by an unresolved VM reports
`resource_held` on the applied revision, and fleet status stays degraded until
the hold clears. That applies only to holds that need no capacity: a service
that waits for capacity, including capacity a quarantined VM keeps, keeps the
revision reconciling, and its hold says whether the quarantine keeps the
capacity or the node needs headroom.

When a service has a failing health check and a hold of any kind, its reason
code stays `health_check_failed`. The message includes excerpts of both the
health failure and the hold reason within the 256-character limit.

Guest shutdown adds these service-level observations:

- `resource_held` with a `guest_quiesce_required` message means an accepted
  resize is waiting for guest confirmation. The same revision retries.
- `guest_application_stopped` means quiesce confirmed that the app exited and
  the resize-attempt reason has cleared while that same VM remains. The app
  does not count as ready, even with a cached passing health result or no
  configured check. A same-generation withdrawal leaves it stopped; a new
  generation follows the normal VM restart.

An ordinary-stop quiesce fallback uses the existing `volume_failed`/volume-error
channel. The controller may temporarily report that volume's resize state as
`failed` until a new prepared observation arrives. Read its error message: this
can describe a stop fallback rather than a failed filesystem resize.

Other holds do not let the revision apply. `VMsReconciled` reports
`resource_held` and names every held service in its message:

- Desired services whose combined CPU or memory exceeds node capacity, or more
  networked desired services than `vm_subnet` has guest addresses, fail the node with
  `capacity_exceeded` or `guest_addresses_exhausted` on `CapacityReady`. The
  other services still converge as far as admission in service-name order and
  the claims of held VMs allow.
- A service waiting on another VM's start or stop, on a host port, address or
  device another VM still uses, or on capacity or a guest address still held by
  VMs that are starting, stopping, being removed or kept by other holds keeps
  the node reconciling,
  and the next poll retries it. A guest address kept by a quarantined VM is a
  recovery hold.
- A create or growth takes only capacity that is free when it runs: a VM
  being removed or shrunk keeps its capacity until that succeeds, so the
  growth waits for a later poll. When nothing pending frees the capacity, as
  when two VMs trade sizes on a full node, the hold's reason asks for headroom
  or a desired configuration staged so that one service shrinks first.
- A guest address or host port still held by a removed VM's ownership record,
  host rules or route keeps the node reconciling until they are gone; each
  hold names what it waits for. A rule firework did not install holds starts
  at its address or port, naming the rule, until an operator removes it.

Some holds only an operator can end. They fail the revision with their own
reason code on `Reconciled`, and the held service reports the same code:

| Reason code | Cause | Action |
| --- | --- | --- |
| `host_port_reuse_blocked` | Desired state gives a host port to another service than the one that used it on this node (L6), as in a port swap between services. Peers may still send the first service's traffic to it. | Change the configuration to a fresh host port, or place the service on a node without this history. Waiting never resolves it. |
| `network_history_incomplete` | On a migrated or repaired node, a host port this node has no record of (L6). | Use a port this node already gives the service, or a node without earlier history. |
| `guest_address_withdrawal_unconfirmed` | The only free guest addresses were withdrawn from other services' routes, and the running Traefik may still serve them (L7). Reported on `CapacityReady`, or on `Reconciled` for a static address. | Restart Traefik (`traefik_unit`). The agent releases the addresses on its next poll and never restarts Traefik itself. |
| `vm_state_missing` | A VM the agent recorded as running has no state it can track, as when its directory was removed by hand. | Stop the VM if it still runs, check its leftover host networking, then run `firework-agent clear-recovery --forget SERVICE`. |
| `unaccounted_vm` | A Firecracker process or `firework-vm-*` unit under the state directory that no tracked VM accounts for. Its address is unknown, so no service gets a new one. | Stop it. Its traces are then cleaned up or, for a service, resolved with `--forget`. |

The agent reports the nonblocking `VMRecoveryReady` condition from its complete
runtime inventory. A false value carries `vm_recovery_pending`, including when
survivor summaries exceed the status limit. Desired services take priority in
that list. Truncated survivor summaries permit degraded classification only
when all desired summaries remain present and the recovery condition explains
the truncation; missing desired telemetry remains unknown.

Upgrade the control plane before agents. Agents always report
`VMRecoveryReady`, even when it is true, and an older control plane treats any
condition type it does not know as unknown. Until the control plane is
upgraded, every node running the new agent, including healthy ones, shows as
`unknown`, and fleet status cannot converge. An older agent works with the new
control plane unchanged.

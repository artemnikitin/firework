# Firework Design Decisions

This document explains the key architectural choices behind Firework: what was considered,
what was rejected, and why the current design is the way it is. It's intended for anyone
who wants to understand the tradeoffs rather than just the mechanics.

## Why Firecracker

Firecracker provides VM-level isolation with startup times and resource overhead close to
containers. The original use case for Firework was multi-tenant workloads where container
isolation is not sufficient: different tenants running the same software stack on shared infrastructure, with a hard isolation boundary between them.

Kubernetes with namespaces solves the scheduling and lifecycle problem, but the isolation
boundary is the container, not the VM. Firecracker gives you both: the operational
simplicity of a process + the isolation guarantee of a VM.

The tradeoff is that Firecracker requires `/dev/kvm`. AWS supports this on
bare-metal instances and on supported Intel virtual instances with
[nested virtualization enabled](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nested-virtualization.html).

## Pull-Based Reconciliation

Firework agents pull the desired state rather than receiving it pushed from a controller.

The alternative (central controller that pushes config to each node) introduces a
stateful coordination problem: the controller needs to track which nodes have received
which config, handle retries, deal with nodes that are temporarily unreachable, and
maintain a consistent view of the cluster state. That's a significant operational burden.

The cost is eventual consistency and a polling delay (30s by default). 

## Role-Based Control Plane

The enrichment and scheduling problems are meaningfully different, but we still ship
them as a single control-plane binary. The runtime is split by role:

**Events** is a pure transformation trigger: take GitHub push input, clone config,
apply defaults/validation, publish desired revision. It's deterministic given the
same input. 

**Controller** is an optimization loop: given a desired revision and live nodes,
find placement that respects constraints and publish rendered node configs.

**Registry** is the node-lifecycle API: enrollment, register, heartbeat, state transitions.

**API** is a read-only projection: join desired state, placement, registry
leases, and bounded agent snapshots into authenticated node and service views.
It never participates in reconciliation and needs only object-storage read
permissions.

This gives operational flexibility (you can run roles separately) without forcing a
multi-service deployment model.

## Node Discovery via Registry Leases

The controller needs to know which nodes exist and what capacity they have.
Node discovery is based on explicit registry records with lease freshness:

1. Nodes enroll with mTLS certs and register identity/capacity.
2. Nodes send periodic heartbeats with current capacity/usage.
3. Controller schedules only nodes with `state=ready` and non-expired lease,
   and places a service only on nodes whose registered labels include its
   `node_type`.

Every lifecycle mutation is fenced by the agent's process generation (a
wall-clock value proposed at agent start). Registration is the only request
that creates a record or advances its generation; a strictly newer generation
replaces the record, an equal one is idempotent, and an older one is rejected.

Registry state is persisted in S3 or GCS objects under
`cp/v1/registry/nodes/*.json`.
This keeps discovery semantics cloud-agnostic.

## Stable Network Assignment

Guest IPs, MACs, and TAP device names are not stored in any database. A service whose
VM the agent tracks keeps that VM's address, whatever its state: running, failed,
stopped, restarting, or quarantined. Every other service takes the lowest free
address, in service-name order.

This means:
- No separate network allocation store; addresses come from VM ownership records
- Removing a service or a crash does not shift the addresses of existing VMs

The implication is that the layout depends on history: the same set of services can hold
different addresses on two nodes, and a service created after a removal can take the freed
address.

## Static Service Linking

Services that depend on each other (e.g. UI → backend) are linked while desired
state is resolved, not through a runtime discovery service. The agent resolves
same-node links after assigning guest IPs; the controller resolves cross-node
links after scheduling. The resulting addresses are injected as environment
variables into the dependent service's kernel args.

The alternative — runtime service discovery (DNS, Consul, etc.) — requires running
additional infrastructure inside the VM network, adds latency to startup, and introduces
a dependency on a service that must itself be highly available.

Static linking is simpler and eliminates the runtime dependency entirely. The
constraint is that service addresses are fixed during each reconciliation and
are not looked up dynamically by the guest. 

## Traefik with File Provider for Dynamic Routing

Each node runs Traefik as a reverse proxy. Firework writes Traefik dynamic config files
(one per service) that Traefik watches and reloads automatically.

The alternative: managing cloud load-balancer routing rules programmatically. It would require the control plane to call provider APIs after scheduling changes,
handle rule limits, and manage ordering. Traefik with file provider is simpler:
the agent writes a file, Traefik picks it up, and no provider API calls are
needed.

Traefik was chosen primarily for integration simplicity — since the agent already manages
files on disk, a proxy that watches config files required no additional API surface compared
to alternatives like nginx or Envoy.

## VM Process Isolation

On Linux hosts where the agent runs as root under systemd, each Firecracker
process is launched as a transient `firework-vm-<instance-id>.service` in
`firework-vms.slice`. This keeps the VM outside the agent service's process
lifecycle. Local development, non-systemd hosts, and unprivileged agents use a
separate process group instead, because creating a system-scope transient unit
as a non-root user is refused by polkit. The launcher actually used is recorded
in the manifest, so stopping and adopting a VM never depends on re-deriving it.

Before launch, the agent atomically writes
`<state_dir>/vms/<service>/instance.json`. The manifest records the resolved
service config and hash, a unique Firecracker `--id`, launcher details, and a
process identity composed of the host boot ID, PID start ticks, executable
device/inode, and exact command-line paths. On restart the agent validates all
of those fields plus the API socket before adopting a survivor. It then
re-establishes idempotent TAP, forwarding, and health-monitor state without
restarting a VM whose resolved configuration is unchanged.

The identity is recorded only once the launched PID is running the command line
Firework launched for it. systemd reports a transient unit's `MainPID` at fork,
so a PID inspected any earlier is still systemd, and a manifest written from
that inspection describes a process that never existed at that identity and can
never be validated again. A launch whose identity cannot be confirmed within a
short bound is killed rather than recorded; its state directory is removed once
the process is proven gone. If it cannot be proven gone, it is retained as
`recovery_pending` and keeps ownership of its host networking so reconciliation
cannot tear resources down around a potentially live microVM.

Ambiguous cases — including PID reuse, mismatched command lines, corrupt
manifests, and a live process with a missing or invalid socket — enter
`recovery_pending`. Firework does not signal the process, delete its files, or
launch a duplicate in that state. Agent status exposes the condition and the
recovery log names the supported command.

Run `firework-agent clear-recovery SERVICE` on the node as root or as the agent's
Unix user. Pass `--config PATH` when the agent uses a nondefault config file.
The command connects to `<state_dir>/control/recovery.sock`, which the agent
creates with a private directory and owner-only socket permissions. The command
rechecks the named service through the running manager, so memory and the
ownership manifest change together. When ownership cannot be proved, the
command changes nothing and exits with an error naming why the service remains
`recovery_pending`, such as a live process still using the VM's paths, and
saying to resolve that and run the command again. If ownership is settled but
recording or removing state then fails, the command reports an incomplete
resolution instead: part of the state may already have changed, the service
stays held, and the running agent retries the rest. Check the service's status
before running the command again; run it again if the service is still held
after an agent restart.

The optional `--forget`
flag restricts the command to absence-verified cleanup; it never adopts or kills
a live process. Neither cleanup nor adoption proves guest quiesce or filesystem
consistency. Issue #49's offline filesystem/resize validation remains independent.

If proof fails, inspect the VM logs, ownership manifest, and recorded systemd
unit. Stop/fence the actual owner before retrying. For corrupt metadata, preserve
it for diagnosis and restore a trusted ownership record before retrying; the
agent must not guess a new owner. A restored record is used on the next retry
without restarting the agent. Untrusted metadata (an unreadable or mismatched
manifest, VM state without a manifest, a symlinked service entry, or a
directory that went missing) never authorizes adoption. Its absence proof uses
only the service's canonical paths. Recovery never clears such state on its
own, even once absence is proven, because nothing in it identifies what a dead
owner left on the host. It stays fenced until an operator restores a trusted
record or runs `--forget`, which deletes it after the same proof; for a
symlinked entry, only the link is removed. The exception is state that an
operation of the agent's own explains. Before the manager creates or removes a
VM directory it durably writes an intent marker, `<state_dir>/.firework-intent-<service>`,
and removes it once the directory has its ownership manifest or is gone.
A restart records that intent before reclaiming the old manifest, so a crash
during volume preparation or a preparation failure also recovers without
`--forget`. A directory without a manifest, or a missing directory, that has a
marker is an interrupted create or removal: recovery clears it after the absence proof,
across agent restarts. A missing directory the agent removed itself in this
process, such as a failed start racing an inventory, is cleared the same way.
Without such evidence, state without a manifest stays quarantined at startup,
on retry and for a plain `clear-recovery`, even when no process uses its
paths; only `--forget` clears it. Start applies the same requirement when it
discovers a directory after the tick's recovery inventory.

Rules the agent did not install are never deleted. Before running `--forget`,
unless the host has rebooted since the VM ran, find any untagged port forward
and any TAP the old VM used and remove them by hand: an untagged rule toward a
guest address or a host port holds starts there, naming the rule, until it is
gone. On a host that ran an agent from before ownership manifests or tagged
rules, check for such leftovers too. Stopping the agent does not stop surviving
VMs. Do not delete ownership records while a claimant may be alive.

## What Was Left Out

Several things were considered and deliberately not implemented in the initial version:

**Health-gated rolling updates / canary deployments**: The agent supports a
`rolling` update strategy that applies service updates one at a time with an
optional delay. It is still stop-then-start for each updated service: it does
not wait for health before continuing, create surge capacity, or implement
canary traffic shifting.

**Automatic rollback**: A failed reconciliation leaves partial state; the system converges
on the next tick rather than rolling back. Adding rollback would require snapshotting
desired state before apply and tracking which operations succeeded — significant complexity
for a marginal benefit given the pull-based self-healing loop.

**Autoscaling**: Node count is managed externally, for example by an AWS Auto
Scaling Group or a GCP managed instance group. Firework does not scale the node
fleet — it only schedules services onto existing nodes. Autoscaling would
require the scheduler to reason about provisioning latency, node startup costs,
and fleet topology, which is a separate problem.

**Service mesh / workload mTLS**: Communication between services is unencrypted
within the VM network. Networked VMs on a host currently share the Firework
bridge, and the scheduler does not yet enforce tenant-to-node separation. Any
deployment that requires network-level tenant isolation must provide additional
controls. Adding workload mTLS would require a sidecar or library inside each
VM.

## Network ownership

Contract C4 and limitations L6 and L7. The design, with the experiments behind
it, is in [recovery-network-ownership.md](recovery-network-ownership.md).

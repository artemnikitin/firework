# Firework Design Decisions

Firework is a lightweight orchestrator for Firecracker microVMs. These are its
main architectural choices and the tradeoffs behind them. See the
[architecture overview](README.md) for the components and reconciliation flow.

## Why Firecracker

The original workload runs the same software stack for different tenants on
shared infrastructure. Firecracker puts each workload behind a VM boundary
with its own guest kernel. Container namespaces share the host kernel, which
was a weaker isolation boundary than this workload called for.

The cost is a host with KVM support and a compatible guest kernel and image.
The VM boundary covers compute isolation. Network-level tenant isolation
requires additional deployment controls.

## Pull-Based Reconciliation

Agents poll for desired state and use what is running locally to decide what
to change. A controller that pushed updates directly would have to track
delivery and retries for each node, including nodes it could not reach. With
pull, an agent that misses an update can fetch the latest desired state when
it returns. In control-plane mode, object storage is the handoff between the
controller and agents.

The tradeoff is eventual consistency. Agents pick up changes on a later
poll, and a failed fetch provides no evidence that workloads should stop.
Stopping everything requires an explicit empty config. See
[empty and unknown desired state](../configs/README.md#empty-and-unknown-desired-state).

## Role-Based Control Plane

The control plane ships as one binary with independently runnable roles.
Events transforms Git input into desired state, the controller places
workloads, the registry tracks nodes, and the API reads state for operators.
These roles have different work and access needs. Separating them lets a
deployment run the public-facing or read-only roles with only the permissions
they need, while maintaining a single build artifact.

The roles coordinate through shared object storage. Each role can observe
updates on its own cadence, and the read-only API can report state without
participating in reconciliation.

## Node Discovery via Registry Leases

Nodes register their capacity and renew leases with heartbeats. This lets the
scheduler decide which nodes are eligible without a static inventory or
cloud-specific discovery. The tradeoff is that a missed lease signals lost
contact. A VM may still run on that node.

Registry generations ensure that a previous agent process cannot update the
record of its replacement. This prevents a late shutdown from marking the
replacement down. See [node lifecycle and fencing](../node-lifecycle.md#registry-generation-fencing).

## Stable Network Assignment

The agent keeps guest addresses with tracked VMs and assigns free addresses
to new services. This avoids a separate allocation service and keeps existing
addresses steady as services come and go. The same desired service list can
produce a different address layout on nodes with different histories.

An address or host port may keep receiving traffic after a VM is gone.
Retaining ownership until old paths are accounted for prevents that traffic
from reaching another service. The tradeoff is that a replacement can wait
for cleanup or require a different endpoint. See the
[network ownership design](recovery-network-ownership.md#invariant).

## Static Service Linking

Firework resolves service links while reconciling desired state and passes
endpoints into the guest at boot. This avoids operating a discovery service
inside the VM network and removes a runtime dependency from each guest.

A running guest keeps the endpoint it received at boot, so changes to a
resolved dependency reach it through reconciliation. See the
[service configuration reference](../configs/README.md#22-servicesyaml).

## Traefik with File Provider for Dynamic Routing

Agents publish dynamic files for Traefik on each node. A proxy that watches
files fits the agent's local reconciliation loop and keeps scheduling changes
independent of cloud load-balancer routing APIs. When agents can list peer
configs, each node can proxy to services running elsewhere in the cluster.

Peer routes depend on the peer configurations the agent can read. A failed
peer listing leaves the previous routes in place while local work proceeds.
Traefik's file provider also gives Firework no acknowledgment that a withdrawn
route has stopped serving traffic, which limits when an address can be reused.
See the [route withdrawal design](recovery-network-ownership.md#proving-that-a-route-is-withdrawn).

## VM Process Isolation

On systemd hosts where the agent can create system units, Firecracker VMs run
in separate transient units. This lets workloads survive an agent restart.
The agent persists ownership and validates it before adopting a survivor.
Cleaning up every VM on restart would be simpler, but would interrupt healthy
workloads during agent maintenance.

Uncertain ownership leaves the service and its resources held. This can delay
one workload's recovery, but avoids signalling an unrelated process, starting
a duplicate VM, or reassigning its network resources while it may still be
alive. See the [VM recovery guide](../vm-recovery.md).

## What Was Left Out

- **Health-gated rollouts and canaries.** Rolling updates sequence
  stop-and-start operations. Health gates, surge capacity, and traffic
  shifting would require coordination beyond that sequence.
- **Automatic rollback.** A partial apply is retried against desired state.
  Rollback would require recording the prior state and reversing operations
  that may already have taken effect.
- **Fleet autoscaling.** Infrastructure manages node count. The scheduler
  places workloads on existing nodes, leaving provisioning lead times and
  fleet topology to the infrastructure layer.
- **Service mesh and workload mTLS.** Guest traffic uses direct network paths.
  Deployments that need workload authentication, encryption, or network-level
  tenant separation supply those controls separately.

# Recover a quarantined microVM

The agent reports `recovery_pending` when it cannot safely adopt a VM or
clean up its runtime state. The VM may still be alive, so the agent holds the
service and its resource claims. Other services can continue when their work
does not depend on those claims.

## Inspect the affected service

1. Use [deployment visibility](deployment-visibility.md) to identify the
   service, owning node, and reported reason. Check that node's agent log.
2. Inspect the VM logs and the ownership manifest at
   `<state_dir>/vms/<service>/instance.json`, if present. If the manifest
   records a systemd unit, check its state and pending jobs. The agent can
   also report a process or queued launch using the VM's paths.
3. Keep the runtime directory intact. Removing it by hand leaves the VM's
   ownership unresolved, and stopping the agent may leave the VM running.

## Retry recovery

Run the command on the owning node as root or as the agent's Unix user. The
agent must be running. The CLI uses its protected local socket at
`<state_dir>/control/recovery.sock`. Supply `--config PATH` if the running
agent uses a nondefault config file.

```bash
firework-agent clear-recovery SERVICE
```

The agent rechecks the service using the same ownership checks as automatic
recovery. It can re-adopt a live VM with a validated manifest, launch identity,
and API socket. It can also clear trusted stale state once it proves the VM
and any queued launch are gone. If a valid record was damaged, preserve it
for diagnosis and restore a known-good copy for the same VM instance before
retrying adoption.

## Clear untrusted or missing state

For state the agent cannot trust, such as a missing or corrupt manifest or a
runtime directory removed by hand, use `--forget` when the VM is gone. An
interrupted directory operation the agent recorded can recover automatically
once the agent proves the VM absent.

If the old VM is still running, first identify and stop the actual owner. If
the host has not rebooted since the VM ran, check for untagged port forwards
and TAP devices left by that VM. Remove only leftovers you can attribute to
it. The agent can account for its own tagged rules, while older or foreign
rules may need manual cleanup.

```bash
firework-agent clear-recovery --forget SERVICE
```

`--forget` clears state only after the agent proves absence. A live process,
queued launch, or unreadable ownership evidence keeps the service held. A
successful clear hands recorded networking off to cleanup. Address reuse
still depends on rule cleanup and any retained Traefik route, and host-port
history still applies. See [network ownership](architecture/recovery-network-ownership.md#cross-node-exposure-and-route-history-l6-l7).

## Check the result

- **Re-adopted or cleared.** Check service status and health after the next
  reconciliation. Recovery settles runtime ownership. Check application and
  [persistent-volume](persistent-volumes.md) health separately.
- **Refused.** The agent leaves state held and reports the proof it could not
  obtain. Resolve the cause it reports, then retry.
- **Incomplete or no response.** Check status and the agent log before
  retrying. Some changes may already have taken effect. The running agent
  retries incomplete cleanup. If it restarts before an incomplete `--forget`
  finishes, run the command again if the service is still held.

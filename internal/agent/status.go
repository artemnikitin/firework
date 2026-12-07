package agent

import (
	"context"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/artemnikitin/firework/internal/config"
	"github.com/artemnikitin/firework/internal/healthcheck"
	"github.com/artemnikitin/firework/internal/reconciler"
	"github.com/artemnikitin/firework/internal/statusmodel"
	"github.com/artemnikitin/firework/internal/version"
	"github.com/artemnikitin/firework/internal/vm"
	"github.com/artemnikitin/firework/internal/volume"
)

// beginTickStatus starts tracking which conditions the current tick evaluates.
// Conditions are observations of the current attempt, not durable failure
// latches; unevaluated conditions are finalized as unknown at tick completion.
func (a *Agent) beginTickStatus() {
	a.statusMu.Lock()
	a.evaluatedConditions = make(map[string]struct{}, len(statusmodel.ReconciliationConditionTypes()))
	a.statusMu.Unlock()
	a.refreshAgentStatus(statusmodel.PhaseReconciling, "", "")
}

func (a *Agent) finishTickStatus() {
	a.statusMu.Lock()
	evaluated := a.evaluatedConditions
	a.evaluatedConditions = nil
	a.statusMu.Unlock()
	if evaluated == nil {
		return
	}
	// Shared with the control plane so the two cannot drift apart.
	for _, conditionType := range statusmodel.ReconciliationConditionTypes() {
		if _, ok := evaluated[conditionType]; !ok {
			a.setStatusCondition(conditionType, statusmodel.ConditionUnknown, "not_reached", "")
		}
	}
	// Conditions just changed. failAgentStatus already snapshotted metrics
	// earlier in the tick, before these were finalized, so without refreshing
	// here Prometheus keeps reporting conditions that /status and the registry
	// have since reported as unknown — or omits them entirely on a first
	// failing tick. All three must describe the same tick.
	a.metrics.setAgentStatusSnapshot(a.agentStatusSnapshot())
}

// markUnchangedRevisionReady records the stages covered by the unchanged
// revision fast path before it publishes PhaseReady. This keeps phase and
// conditions from disagreeing after an earlier failed attempt.
//
// The stages are not all verified equally, and the control plane treats every
// one of them as positive evidence for convergence, so the difference matters:
//   - NetworkReady is genuinely re-asserted — the fast path converges port
//     forwards and only reaches here when that succeeded.
//   - CapacityReady and ImagesReady are inferred from the revision being
//     unchanged: the same revision demands the same capacity and the same
//     images, both already satisfied when it was first applied.
//   - VMsReconciled and Reconciled describe work whose *inputs* have not
//     changed, which is not the same as its outputs still holding. A VM can
//     fail after the revision was applied, and this path skips reconciliation
//     entirely, so those two are asserted only after checking that no VM has
//     actually failed. Without that check a crashed workload keeps reporting
//     converged: the service summary says failed, but the fleet view only
//     requires the service to be present with true conditions.
//
// Returns false when it could not honestly claim readiness, so the caller
// does not go on to publish PhaseReady over the top of a failed condition.
func (a *Agent) markUnchangedRevisionReady() bool {
	return a.markUnchangedRevisionReadyWith(a.failedVMNames())
}

// markUnchangedRevisionReadyWith is markUnchangedRevisionReady's decision,
// separated from the VM state it reads so it can be exercised directly.
func (a *Agent) markUnchangedRevisionReadyWith(failed []string) bool {
	ready := []string{"NetworkReady", "CapacityReady", "ImagesReady", "VMsReconciled", "Reconciled"}
	if len(failed) > 0 {
		message := fmt.Sprintf("VMs in a failed state: %s", strings.Join(failed, ", "))
		for _, conditionType := range []string{"NetworkReady", "CapacityReady", "ImagesReady"} {
			if a.statusConditionIs(conditionType, statusmodel.ConditionTrue) {
				a.markConditionEvaluated(conditionType)
				continue
			}
			a.setStatusCondition(conditionType, statusmodel.ConditionTrue, "unchanged_revision", "")
		}
		// Same condition vocabulary the reconciling path uses for a failed VM,
		// so the two cannot describe the same state differently.
		a.setStatusCondition("VMsReconciled", statusmodel.ConditionFalse, "vm_reconcile_failed", message)
		a.failAgentStatus("Reconciled", "vm_reconcile_failed", message)
		return false
	}
	for _, conditionType := range ready {
		if a.statusConditionIs(conditionType, statusmodel.ConditionTrue) {
			a.markConditionEvaluated(conditionType)
			continue
		}
		a.setStatusCondition(conditionType, statusmodel.ConditionTrue, "unchanged_revision", "")
	}
	return true
}

// failedVMNames lists the running services whose VM is in a failed state, in
// deterministic order.
func (a *Agent) failedVMNames() []string {
	if a.vmManager == nil {
		return nil
	}
	return failedVMNamesFrom(a.vmManager.List())
}

func failedVMNamesFrom(instances map[string]*vm.Instance) []string {
	var failed []string
	for name, instance := range instances {
		if instance != nil && instance.State == vm.StateFailed {
			failed = append(failed, name)
		}
	}
	sort.Strings(failed)
	return failed
}

func (a *Agent) setStatusServices(node config.NodeConfig, fallbackRevision string) {
	services := make([]config.ServiceConfig, len(node.Services))
	for i := range node.Services {
		services[i] = node.Services[i]
		if node.Services[i].Network != nil {
			network := *node.Services[i].Network
			services[i].Network = &network
		}
		if node.Services[i].HealthCheck != nil {
			healthCheck := *node.Services[i].HealthCheck
			services[i].HealthCheck = &healthCheck
		}
		services[i].Volumes = append([]config.VolumeConfig(nil), node.Services[i].Volumes...)
	}
	a.statusMu.Lock()
	defer a.statusMu.Unlock()
	a.statusServices = services
	a.currentStatus.DesiredRevision = node.DesiredRevision
	a.currentStatus.PlacementRevision = node.PlacementRevision
	a.currentStatus.ObservedRevision = node.RenderedRevision
	if a.currentStatus.ObservedRevision == "" {
		a.currentStatus.ObservedRevision = fallbackRevision
	}
}

func (a *Agent) recordRestart(name string) {
	a.statusMu.Lock()
	a.restartCounts[name]++
	a.statusMu.Unlock()
}

func (a *Agent) setStatusCondition(kind string, value statusmodel.ConditionStatus, code, message string) {
	a.statusMu.Lock()
	defer a.statusMu.Unlock()
	a.setStatusConditionLocked(kind, value, code, message)
}

func (a *Agent) setStatusConditionLocked(kind string, value statusmodel.ConditionStatus, code, message string) {
	now := time.Now().UTC()
	message = statusmodel.BoundedMessage(message)
	if a.evaluatedConditions != nil {
		a.evaluatedConditions[kind] = struct{}{}
	}
	for i := range a.currentStatus.Conditions {
		condition := &a.currentStatus.Conditions[i]
		if condition.Type != kind {
			continue
		}
		if condition.Status != value || condition.ReasonCode != code || condition.Message != message {
			condition.LastTransitionAt = now
		}
		condition.Status = value
		condition.ReasonCode = code
		condition.Message = message
		return
	}
	a.currentStatus.Conditions = append(a.currentStatus.Conditions, statusmodel.Condition{
		Type: kind, Status: value, ReasonCode: code, Message: message, LastTransitionAt: now,
	})
	sort.Slice(a.currentStatus.Conditions, func(i, j int) bool {
		return a.currentStatus.Conditions[i].Type < a.currentStatus.Conditions[j].Type
	})
}

func (a *Agent) markConditionEvaluated(kind string) {
	a.statusMu.Lock()
	defer a.statusMu.Unlock()
	if a.evaluatedConditions != nil {
		a.evaluatedConditions[kind] = struct{}{}
	}
}

func (a *Agent) statusConditionIs(kind string, want statusmodel.ConditionStatus) bool {
	a.statusMu.RLock()
	defer a.statusMu.RUnlock()
	for _, condition := range a.currentStatus.Conditions {
		if condition.Type == kind {
			return condition.Status == want
		}
	}
	return false
}

func (a *Agent) failAgentStatus(condition, code, message string) {
	a.setStatusCondition(condition, statusmodel.ConditionFalse, code, message)
	a.refreshAgentStatus(statusmodel.PhaseFailed, code, message)
	a.metrics.setAgentStatusSnapshot(a.agentStatusSnapshot())
}

// reportVolumeSizeConvergence publishes whether this node is running every
// volume at the size the desired revision asked for.
//
// A standing rejection is deliberately not a failure: the service is running
// and healthy, and failing the node would be a worse outcome than the wrong
// quota. But the tick that follows one runs clean to the end — advancing the
// revision and marking it applied — so without this the node reports ordinary
// convergence while running a size nobody requested. The non-blocking
// condition degrades it instead.
func (a *Agent) reportVolumeSizeConvergence() {
	rejections := a.vmManager.VolumeRejections()
	if len(rejections) == 0 {
		a.setStatusCondition("VolumeSizesApplied", statusmodel.ConditionTrue, "", "")
		return
	}
	names := make([]string, 0, len(rejections))
	for logicalID := range rejections {
		names = append(names, logicalID)
	}
	sort.Strings(names)
	a.setStatusCondition("VolumeSizesApplied", statusmodel.ConditionFalse, "volume_size_rejected",
		fmt.Sprintf("running at an effective size for: %s", strings.Join(names, ", ")))
}

// incompleteAgentStatus records a stage that neither succeeded nor failed. The
// node stays in the reconciling phase and retries, rather than being published
// as failed for what is a benign race.
func (a *Agent) incompleteAgentStatus(condition, code, message string) {
	a.setStatusCondition(condition, statusmodel.ConditionUnknown, code, message)
	a.refreshAgentStatus(statusmodel.PhaseReconciling, code, message)
	a.metrics.setAgentStatusSnapshot(a.agentStatusSnapshot())
}

func (a *Agent) markAgentStatusApplied(revision string) {
	a.statusMu.Lock()
	if observed := a.currentStatus.ObservedRevision; observed != "" {
		revision = observed
	}
	a.currentStatus.AppliedRevision = revision
	a.currentStatus.LastAppliedAt = time.Now().UTC()
	a.statusMu.Unlock()
	a.refreshAgentStatus(statusmodel.PhaseReady, "", "")
	a.metrics.setAgentStatusSnapshot(a.agentStatusSnapshot())
}

func (a *Agent) refreshAgentStatus(phase statusmodel.Phase, code, message string) {
	instances := a.vmManager.List()
	scan := a.scanUnaccountedVMs
	if scan == nil {
		scan = a.vmManager.UnaccountedVMs
	}
	scanCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	unaccounted, scanErr := scan(scanCtx)
	cancel()
	results := make(map[string]healthcheck.Result)
	if a.healthMon != nil {
		results = a.healthMon.Results()
	}
	// Reconciler queries can inspect runtime ownership. Resolve holds before
	// taking statusMu so status readers cannot invert the runtime lock order.
	a.statusMu.RLock()
	desiredServices := append([]config.ServiceConfig(nil), a.statusServices...)
	a.statusMu.RUnlock()
	var held map[string]reconciler.Hold
	if a.reconciler != nil {
		held = a.reconciler.HeldServiceHolds(config.NodeConfig{Services: desiredServices})
	}

	a.statusMu.Lock()
	defer a.statusMu.Unlock()
	now := time.Now().UTC()
	previous := make(map[string]statusmodel.ServiceStatus, len(a.currentStatus.Services))
	for _, service := range a.currentStatus.Services {
		previous[service.Name] = service
	}

	// The refusal snapshot is read from the volume manager directly rather
	// than inferred from a running instance's prepared volumes. A preflight
	// rejection produces no fresh preparation to read — it refuses the update
	// before anything is stopped, so the instance still describes the previous
	// one — and that coupling is what used to break the preflight path.
	rejections := a.vmManager.VolumeRejections()

	services := make([]statusmodel.ServiceStatus, 0, len(a.statusServices))
	ready := 0
	desiredNames := make(map[string]struct{}, len(a.statusServices))
	for _, desired := range a.statusServices {
		desiredNames[desired.Name] = struct{}{}
		service := statusmodel.ServiceStatus{Name: desired.Name, VMState: "unknown", Health: "unknown"}
		if desired.Network != nil {
			service.NetworkAddress = desired.Network.GuestIP
		}
		if desired.HealthCheck == nil {
			service.Health = "not_configured"
		} else {
			service.HealthCheckType = desired.HealthCheck.Type
		}
		if instance := instances[desired.Name]; instance != nil {
			service.VMState = string(instance.State)
			if instance.State == vm.StateRunning {
				service.PID = instance.PID
			}
			if instance.State == vm.StateFailed {
				service.ReasonCode = "vm_failed"
				service.Message = statusmodel.BoundedMessage(instance.LastError)
			}
			if instance.State == vm.StateRecoveryPending {
				service.ReasonCode = "vm_recovery_pending"
				service.Message = statusmodel.BoundedMessage(instance.LastError)
			}
			preparedByID := make(map[string]volume.PreparedVolume, len(instance.Volumes))
			for _, prepared := range instance.Volumes {
				preparedByID[prepared.LogicalID] = prepared
			}
			service.Volumes = BuildVolumeStatusesWithRejections(desired, preparedByID, rejections)
		} else {
			service.Volumes = BuildVolumeStatusesWithRejections(desired, nil, rejections)
		}
		if volumeError := a.vmManager.VolumeError(desired.Name); volumeError != "" {
			service.ReasonCode = "volume_failed"
			service.Message = statusmodel.BoundedMessage(volumeError)
			desiredGeneration := make(map[string]int64, len(desired.Volumes))
			for _, desiredVolume := range desired.Volumes {
				desiredGeneration[desired.Name+"/"+desiredVolume.Name] = desiredVolume.ResizeGeneration
			}
			for i := range service.Volumes {
				// A refused size is not a failure, and a genuine failure on
				// one volume must not relabel a rejection on another.
				if service.Volumes[i].State == "rejected" {
					continue
				}
				service.Volumes[i].State = "error"
				service.Volumes[i].LastError = statusmodel.BoundedMessage(volumeError)
				service.Volumes[i].ResizeGeneration = desiredGeneration[service.Volumes[i].LogicalID]
			}
		}
		if result, ok := results[desired.Name]; ok && service.VMState == string(vm.StateRunning) {
			service.Health = string(result.Status)
			service.HealthLastCheckedAt = result.LastChecked.UTC()
			service.HealthFailures = result.Failures
			service.Message = statusmodel.BoundedMessage(result.LastError)
			if result.LastError != "" {
				service.ReasonCode = "health_check_failed"
			}
		}
		applyGuestQuiesceObservation(&service, held[desired.Name])
		applyServiceHold(&service, held[desired.Name])
		if serviceReady(service) {
			ready++
		}
		service.RestartCount = a.restartCounts[desired.Name]
		prev, existed := previous[desired.Name]
		if !existed || prev.VMState != service.VMState || prev.Health != service.Health {
			service.LastTransitionAt = now
		} else {
			service.LastTransitionAt = prev.LastTransitionAt
		}
		services = append(services, service)
	}
	sort.Slice(services, func(i, j int) bool { return services[i].Name < services[j].Name })
	var recoveryPending []string
	for name, instance := range instances {
		if instance != nil && instance.State == vm.StateRecoveryPending {
			recoveryPending = append(recoveryPending, name)
		}
	}
	if len(recoveryPending) > 0 {
		sort.Strings(recoveryPending)
		a.setStatusConditionLocked("VMRecoveryReady", statusmodel.ConditionFalse, "vm_recovery_pending",
			fmt.Sprintf("VM ownership recovery pending for: %s", strings.Join(recoveryPending, ", ")))
	} else {
		a.setStatusConditionLocked("VMRecoveryReady", statusmodel.ConditionTrue, "", "")
	}
	servicesTruncated := len(services) > statusmodel.MaxServices
	if servicesTruncated {
		services = services[:statusmodel.MaxServices]
	}
	volumeErrors := make(map[string]string)
	for name := range instances {
		if volumeError := a.vmManager.VolumeError(name); volumeError != "" {
			volumeErrors[name] = volumeError
		}
	}
	actualOnly, actualOnlyTruncated := buildActualOnlyServiceStatuses(instances, desiredNames, volumeErrors)

	a.currentStatus.SchemaVersion = statusmodel.SchemaVersion
	a.currentStatus.AgentVersion = version.Version
	a.currentStatus.NodeID = a.cfg.NodeID
	a.currentStatus.ObservedAt = now
	a.currentStatus.Phase = phase
	a.currentStatus.DesiredServices = len(a.statusServices)
	a.currentStatus.ReadyServices = ready
	a.currentStatus.ServicesTruncated = servicesTruncated
	a.currentStatus.ReasonCode = code
	a.currentStatus.Message = statusmodel.BoundedMessage(message)
	a.currentStatus.Services = services
	a.currentStatus.ActualOnlyServices = actualOnly
	a.currentStatus.ActualOnlyServicesTruncated = actualOnlyTruncated
	a.currentStatus.ActualOnlyServicesIncomplete = scanErr != nil || len(unaccounted) > 0
}

func buildActualOnlyServiceStatuses(instances map[string]*vm.Instance, desiredNames map[string]struct{}, volumeErrors map[string]string) ([]statusmodel.ServiceStatus, bool) {
	actualOnly := make([]statusmodel.ServiceStatus, 0, len(instances))
	for name, instance := range instances {
		if instance == nil {
			continue
		}
		if _, desired := desiredNames[name]; desired {
			continue
		}
		service := statusmodel.ServiceStatus{Name: name, VMState: string(instance.State), Health: "unknown"}
		if instance.State == vm.StateRunning {
			service.PID = instance.PID
		}
		switch instance.State {
		case vm.StateFailed:
			service.ReasonCode = "vm_failed"
			service.Message = statusmodel.BoundedMessage(instance.LastError)
		case vm.StateRecoveryPending:
			service.ReasonCode = "vm_recovery_pending"
			service.Message = statusmodel.BoundedMessage(instance.LastError)
		}
		if volumeError := volumeErrors[name]; volumeError != "" {
			service.ReasonCode = "volume_failed"
			service.Message = statusmodel.BoundedMessage(volumeError)
		}
		actualOnly = append(actualOnly, service)
	}
	sort.Slice(actualOnly, func(i, j int) bool { return actualOnly[i].Name < actualOnly[j].Name })
	truncated := len(actualOnly) > statusmodel.MaxActualOnlyServices
	if truncated {
		actualOnly = actualOnly[:statusmodel.MaxActualOnlyServices]
	}
	return actualOnly, truncated
}

// BuildVolumeStatuses builds the reported volume statuses for a service from
// its desired config and (if the VM is running) its prepared volumes.
// Exported so other packages can construct a status through the same path a
// real agent uses, rather than hand-building a statusmodel.VolumeStatus and
// only coincidentally matching what this function actually sends.
func BuildVolumeStatuses(service config.ServiceConfig, prepared map[string]volume.PreparedVolume) []statusmodel.VolumeStatus {
	return BuildVolumeStatusesWithRejections(service, prepared, nil)
}

// BuildVolumeStatusesWithRejections additionally reports a refused size
// request as its own state.
//
// A rejection cannot ride on the "prepared" branch: after a refusal Prepare
// succeeds at the old size, so the volume looks prepared, but the control
// plane's acknowledgement requires the observed applied size to equal the
// record's desired size — which is exactly what a rejection makes false. It
// therefore gets a third state alongside pending and prepared, carrying the
// *requested* generation so it matches the record it has to converge.
func BuildVolumeStatusesWithRejections(service config.ServiceConfig, prepared map[string]volume.PreparedVolume, rejections map[string]volume.Rejection) []statusmodel.VolumeStatus {
	statuses := make([]statusmodel.VolumeStatus, 0, len(service.Volumes))
	for _, desired := range service.Volumes {
		// logicalID (untruncated) is the map key shared with volume.Manager's
		// PreparedVolume.LogicalID, so the prepared lookup below must use it
		// as-is; only the reported field is bounded for the wire.
		logicalID := service.Name + "/" + desired.Name
		status := statusmodel.VolumeStatus{
			LogicalID: statusmodel.BoundedLogicalID(logicalID), Type: string(desired.Type), MountPath: statusmodel.BoundedPath(desired.MountPath),
			BoundNode: desired.BoundNode, SharedBackendID: desired.SharedBackendID,
			DesiredSizeBytes: desired.SizeBytes, ResizeGeneration: desired.ResizeGeneration,
			State: "pending",
		}
		if applied, ok := prepared[logicalID]; ok {
			status.AppliedSizeBytes = applied.SizeBytes
			status.ResizeGeneration = applied.ResizeGeneration
			status.State = "prepared"
		}
		// Matched by logical ID alone. The desired config reaching status has
		// already been normalized to the effective generation, so comparing
		// generations here would never match — and the snapshot is the durable
		// truth either way: it is rebuilt from the manifests, and a resize that
		// actually applies clears it.
		if rejection, ok := rejections[logicalID]; ok {
			status.State = "rejected"
			status.AppliedSizeBytes = rejection.AppliedSizeBytes
			status.RequestedSizeBytes = rejection.RequestedSizeBytes
			status.Rejected = true
			status.RejectedReason = "shrink_below_minimum"
			// The requested generation, not the manifest's applied one: the
			// usual override would report a generation the record cannot match.
			status.ResizeGeneration = rejection.ResizeGeneration
			status.LastError = statusmodel.BoundedMessage(fmt.Sprintf(
				"requested %d bytes is below the safe minimum %d for the current contents",
				rejection.RequestedSizeBytes, rejection.MinimumSizeBytes))
		}
		statuses = append(statuses, status)
	}
	sort.Slice(statuses, func(i, j int) bool { return statuses[i].LogicalID < statuses[j].LogicalID })
	return statuses
}

func (a *Agent) agentStatusSnapshot() statusmodel.AgentStatus {
	a.refreshAgentStatusFromRuntime()
	a.statusMu.RLock()
	defer a.statusMu.RUnlock()
	out := a.currentStatus
	out.Conditions = append([]statusmodel.Condition(nil), a.currentStatus.Conditions...)
	out.Services = append([]statusmodel.ServiceStatus(nil), a.currentStatus.Services...)
	out.ActualOnlyServices = append(make([]statusmodel.ServiceStatus, 0, len(a.currentStatus.ActualOnlyServices)), a.currentStatus.ActualOnlyServices...)
	return out
}

func applyServiceHold(service *statusmodel.ServiceStatus, hold reconciler.Hold) {
	if hold.Reason == "" {
		return
	}
	if service.ReasonCode == "health_check_failed" {
		health := []rune(statusmodel.BoundedMessage(service.Message))
		reason := []rune(statusmodel.BoundedMessage(hold.Reason))
		const separator = "; hold: "
		budget := statusmodel.MaxMessageLen - len(separator)
		healthBudget := min(len(health), budget/2)
		reasonBudget := min(len(reason), budget-healthBudget)
		healthBudget = min(len(health), budget-reasonBudget)
		service.Message = string(health[:healthBudget]) + separator + string(reason[:reasonBudget])
		return
	}
	// Other failures retain their primary diagnosis. A passing health check
	// still leaves the deferred change visible as its resource hold.
	if service.ReasonCode != "" {
		return
	}
	service.ReasonCode = "resource_held"
	if hold.Action != "" {
		service.ReasonCode = hold.Action
	}
	service.Message = statusmodel.BoundedMessage(hold.Reason)
}

func applyGuestQuiesceObservation(service *statusmodel.ServiceStatus, observation reconciler.Hold) {
	if !observation.ApplicationExited {
		return
	}
	if service.Health != "unhealthy" {
		service.Health = "unknown"
	}
	if observation.Reason == "" && service.ReasonCode == "" {
		service.ReasonCode = "guest_application_stopped"
		service.Message = "application exited during guest quiesce; a VM restart is required to run it again"
	}
}

// serviceReady reports whether a service counts toward ready_services: it is
// running and either has no health check or a passing one. A configured check
// that has not succeeded yet is not ready, even though it is not known to be
// unhealthy either.
func serviceReady(service statusmodel.ServiceStatus) bool {
	return service.VMState == "running" && (service.Health == "healthy" || service.Health == "not_configured")
}

func (a *Agent) refreshAgentStatusFromRuntime() {
	a.statusMu.RLock()
	phase := a.currentStatus.Phase
	code := a.currentStatus.ReasonCode
	message := a.currentStatus.Message
	a.statusMu.RUnlock()
	a.refreshAgentStatus(phase, code, message)
}

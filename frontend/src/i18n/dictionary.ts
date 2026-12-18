export type Locale = "en" | "zh";

export interface Dictionary {
  locale: Locale;
  appName: string;
  navOverview: string;
  navMyJobs: string;
  navInbox: string;
  navAdmin: string;
  navWorkstations: string;
  readOnlyMode: string;
  pairBrowserShort: string;
  updatedJustNow: string;
  updatedAgo: (seconds: number) => string;
  refreshing: string;
  staleDemoActive: (nodeId: string) => string;
  clearStaleDemo: string;
  helpQuickStart: string;
  themeLight: string;
  themeDark: string;

  // Onboarding
  onboardingBadge: (seconds: number) => string;
  onboardingTitle: string;
  onboardingDismiss: string;
  onboardingStepsZh: Array<{ title: string; summary: string }>;

  // KPI strip (no "(Batch / Dev)" suffix)
  kpiOnlineOffline: string;
  kpiFreeTotalGpus: string;
  kpiRunning: string;
  kpiExclusiveReserved: string;

  // Overview
  freeGpusOnly: string;
  noWorkstationsConfigured: string;
  noNodesMatchFilter: string;
  showAllWorkstations: string;
  colGpuOwnerState: string;
  colVramCompute: string;
  gpusFree: (count: number) => string;
  noFreeGpus: string;
  staleUnavailableBanner: string;
  offlineUnavailableBanner: string;
  unknownUnavailableBanner: string;

  // Health & GPU states
  healthOnline: string;
  healthStale: string;
  healthOffline: string;
  healthUnknown: string;
  stateFree: string;
  stateBatch: string;
  stateDev: string;
  stateReserved: string;
  stateExternal: string;
  stateOffline: string;
  stateUnknown: string;
  statePending: string;
  stateRunning: string;
  stateCompleted: string;
  stateFailed: string;
  stateCancelled: string;
  stateTimeout: string;
  stateOutOfMemory: string;
  available: string;
  qosDev: string;
  qosNormal: string;
  qosLong: string;
  qosLongBadge: string;
  qosPriority: string;
  youBadge: string;
  inboxUnreadAria: (count: number) => string;
  fairshareTitle: string;
  fairshareExplainLabel: string;

  // Node detail page
  backToOverview: string;
  launchJob: string;
  requestReservation: string;
  upcomingReservationsTitle: string;
  upcomingReservationBadge: (count: number) => string;
  startsAt: string;
  liveGpusTitle: string;
  hostResourcesTitle: string;
  hostCpuOwnershipTitle: string;
  hostMemAllocationTitle: string;
  hostAllocatedCoresSummary: (
    allocated: number,
    allocatable: number,
    free: number,
    osReserved: number,
  ) => string;
  hostAllocatedMemSummary: (
    allocatedGb: number,
    allocatableGb: number,
    freeGb: number,
    osReservedGb: number,
  ) => string;
  hostCpuOnlyPoolSummary: (
    usedCpus: number,
    maxCpus: number | null,
    usedMemGb: number,
    maxMemGb: number | null,
  ) => string;
  hostCpuOnlyPoolTooltip: (
    maxCpus: number | null,
    maxMemGb: number | null,
    allocatableCpus: number,
    allocatableMemGb: number,
  ) => string;
  hostObservedMemLabel: (gb: number | null) => string;
  hostOsReservedLabel: string;
  hostOsReservedUnpinnedNote: (count: number) => string;
  hostFreeLabel: string;
  hostNoActiveJobs: string;
  hostPendingCoreAffinity: (jobId: string, cores: number) => string;
  hostWholeNodeReservationPill: string;
  hostCpuQueueTitle: (count: number) => string;
  hostLegendShowMore: (count: number) => string;
  hostLegendShowLess: string;
  hostPopoverCpuCoresLabel: string;
  hostPopoverMemoryLabel: string;
  hostPopoverObservedText: (gb: number | null) => string;
  hostPopoverClickInspect: string;
  hostUnavailableReadout: string;
  overviewCpuJobsSummary: (runningCount: number, queuedCount: number) => string;
  overviewCpuStripTooltip: (
    allocated: number,
    free: number,
    osReserved: number,
    cpuOnlyRunning: number,
  ) => string;
  overviewMemStripTooltip: (
    allocatedGb: number,
    freeGb: number,
    osReservedGb: number,
  ) => string;
  timelineTitle: string;
  legendRunning: string;
  legendDev: string;
  legendReserved: string;
  legendProjected: string;
  legendExternal: string;
  timelineNow: string;
  timelineEmpty: string;
  timelineUnscheduledTitle: string;
  sparklineCaption: (count: number) => string;
  sparklineUnavailable: string;
  vramLabel: string;
  computeLabel: string;
  powerLabel: string;
  tempLabel: string;
  sampledAgo: (seconds: number) => string;
  sampledUnavailable: string;
  queuedCount: (count: number) => string;

  // Launch Job Modal
  launchModalTitle: (nodeName: string) => string;
  launchRerunModalTitle: (refLabel: string) => string;
  launchRerunWorkstationLabel: string;
  launchRerunExecModeLabel: string;
  launchRerunModeScript: string;
  launchRerunModeCommand: string;
  launchRerunCommandLabel: string;
  launchRerunCommandRequired: string;
  launchRerunSubmitBtn: string;
  launchRerunSubmitFailed: string;
  launchRerunSubmitSuccess: (
    jobId: string,
    nodeId: string,
    cpus: number,
    memGb: number,
    isCpuOnly: boolean,
  ) => string;
  launchModeDev: string;
  launchModeBatch: string;
  launchGpuCount: string;
  launchGpuZeroCpuOnly: string;
  launchWalltime: string;
  launchCommandOptional: string;
  launchCommandPlaceholder: string;
  launchQuotaHeading: string;
  launchQuotaPerGpu: (cpus: number, memGb: number) => string;
  launchQuotaCpuOnlyHeading: string;
  launchQuotaPerCpu: (memGbPerCpu: number, partition: string) => string;
  launchQuotaCpuOnlyCap: (
    maxCpus: number | null,
    maxMemGb: number | null,
    maxWalltimeLabel: string,
  ) => string;
  launchQuotaSelected: (gpus: number, cpus: number, memGb: number) => string;
  launchQuotaSelectedCpuOnly: (cpus: number, memGb: number, partition: string) => string;
  launchCustomizeQuotas: string;
  launchHideQuotas: string;
  launchCpuCoresOptional: string;
  launchHostRamOptional: string;
  launchWorkDirLabel: string;
  launchWorkDirHint: (nodeId: string) => string;
  launchScriptPathLabel: string;
  launchArgsLabel: string;
  launchQueueNotice: (requestedGpus: number, freeGpus: number) => string;
  launchCpuCapExceededWarning: (
    maxCpus: number | null,
    maxMemGb: number | null,
  ) => string;
  launchWorkDirRequired: string;
  launchScriptRequired: string;
  launchSubmitFailed: string;
  launchChooseResources: string;
  launchSubmitSuccess: (
    jobId: string,
    localUser: string,
    cpus: number,
    memGb: number,
    isCpuOnly: boolean,
  ) => string;
  launchViewJobCta: (jobId: string) => string;
  launchSubmitting: string;
  launchSubmitBtn: string;
  launchCopyCli: string;
  launchCopySlurm: string;
  launchPairingHint: string;
  launchPairNowBtn: string;
  launchPairInlineCodeLabel: string;
  close: string;
  copy: string;
  copied: string;

  // Reservation Request Modal
  resModalTitle: string;
  resModalAria: (nodeName: string) => string;
  resWorkstationLabel: string;
  resWholeNodeLockedTitle: (nodeId: string, slurmVersion: string) => string;
  resWholeNodeLockedBody: string;
  resScopeLabel: string;
  resScopePartial: string;
  resScopeWhole: (gpus: number) => string;
  resGpuCountLabel: string;
  resWholeNodeCount: (gpus: number) => string;
  resDurationLabel: (maxHours: number, maxDays: number) => string;
  resCollaboratorsLabel: string;
  resStartTimeLabel: string;
  resReasonLabel: string;
  resReasonPlaceholder: string;
  resNonPreemptiveNote: string;
  resErrCollaborators: string;
  resErrDuration: (maxHours: number, maxDays: number) => string;
  resErrReason: string;
  resErrStartTime: string;
  resErrSubmitFailed: string;
  resSubmittedMsg: (requestId: string) => string;
  resCancelBtn: string;
  resSubmitBtn: string;
  resSubmittingBtn: string;

  // Detail Drawer
  drawerObservedTitle: string;
  drawerObservedNote: string;
  drawerReservedTitle: string;
  drawerEnforceableTitle: string;
  drawerVramPolicyLabel: string;
  drawerVramPolicy: string;
  drawerGpuIsolation: string;
  drawerGpuExclusive: string;
  drawerGpuShared: string;
  drawerScopeLabel: string;
  drawerEndsLabel: string;
  drawerTimeLeft: (formatted: string) => string;
  drawerCpuLimit: string;
  drawerCpuCoresLabel: string;
  drawerCpuCoresPending: string;
  drawerMemLimit: string;
  drawerObservedMemLabel: string;
  drawerObservedMemUnavailable: string;
  drawerPartitionLabel: string;
  drawerCpuOnlyBadge: string;
  drawerSubmitOnNodeCta: string;
  drawerSampledAt: string;
  drawerMemCtrl: string;
  drawerNoActiveReservation: string;
  drawerNotEnforcedYet: string;
  drawerQuickDebugTitle: string;
  drawerUseLabCmd: string;
  drawerUseSlurmCmd: string;
  drawerActionsTitle: string;
  drawerActionsLockedNote: string;
  actionYield: string;
  actionUndoYield: string;
  actionYieldRequeue: string;
  actionSwap: string;
  actionRequestHandover: string;
  actionWalltimeExtension: string;
  badgeYieldedRequeued: string;
  actionPriority: string;
  actionPriorityPendingOpt: string;
  drawerTotalWalltimeLabel: string;
  drawerWalltimeError: string;
  actionCancel: string;
  actionReleaseEarly: string;
  drawerPriorityFormTitle: string;
  drawerRequestedQosLabel: string;
  drawerRequestedWalltimeLabel: string;
  drawerRequestReasonPlaceholder: string;
  drawerSubmitRequest: string;
  drawerSubmitting: string;
  drawerCancelAction: string;
  drawerConfirmAction: string;
  drawerConfirmCancelJob: string;
  drawerConfirmReleaseRes: string;
  drawerOnlyOwnerNote: string;
  drawerSwapNotTransferable: string;
  drawerActionWorking: string;
  drawerRawSlurmTitle: string;
  drawerLoadingDiagnostics: string;
  drawerNoRawDiagnostics: string;
  drawerNextStep: string;
  drawerQueueRank: (rank: number) => string;
  drawerEstimatedStart: string;
  drawerNotEstimated: string;
  drawerElapsedWalltime: string;
  drawerReservationWindow: string;
  drawerNonPreemptive: string;
  drawerWholeNodeScope: string;
  drawerPartialNodeScope: string;
  drawerOwners: string;
  drawerReason: string;
  drawerAttentionExternal: string;
  drawerAttentionLowCompute: string;

  // My Jobs & Inbox
  pairingTitle: string;
  pairingSubtitle: string;
  pairingSteps: Array<{ title: string; detail: string }>;
  pairingCommandLabel: string;
  pairingCodeLabel: string;
  pairingCodePlaceholder: string;
  pairingCodeSubmit: string;
  pairingCodeSubmitting: string;
  pairingErrorPrefix: string;
  pairedAs: (name: string) => string;
  adminBadge: string;
  manageSessions: string;
  sessionsModalTitle: string;
  sessionsModalSubtitle: string;
  sessionsEmpty: string;
  sessionCurrentBadge: string;
  sessionRevokedBadge: string;
  sessionRevoke: string;
  sessionRevoking: string;
  logout: string;
  mintTokenTitle: string;
  mintTokenLabelPlaceholder: string;
  mintTokenCli: string;
  mintTokenAgent: string;
  mintTokenCreate: string;
  mintTokenOnceNote: string;
  adminPlaceholderTitle: string;
  adminPlaceholderDesc: string;
  adminRestrictedDesc: string;
  myJobsSectionTitle: string;
  myJobsGridPlaceholder: string;
  myJobsColStatus: string;
  myJobsColTime: string;
  myJobsColActions: string;
  myJobsReservationBadge: (name: string) => string;
  myJobsConfirmCancelPrompt: (
    jobId: string,
    nodeId: string,
    isRunning: boolean,
  ) => string;
  myJobsConfirmCancelBtn: string;
  myJobsKeepJobBtn: string;
  myJobsCpuOnlyLabel: string;
  myJobsQueueEtaCol: string;
  myJobsQuotaCol: string;
  myJobsInspectHint: string;
  myJobsOwnerPrivateBadge: string;
  myJobsOwnerPrivateTooltip: string;
  myJobsSavedTemplatesTitle: string;
  myJobsCompletedJobsTitle: string;
  myJobsTemplateLastRun: (jobId: string) => string;
  myJobsRefreshLabel: string;
  myJobsLoadError: string;
  myJobsCancelSuccess: (jobId: string, nodeId: string) => string;
  myJobsCancelFailed: string;
  myJobsCancelling: string;
  myJobsQosMaxJobsExplain: string;
  myJobsEmptyAuthed: string;
  jobHistoryTitle: string;
  jobHistoryPlaceholder: string;
  jobHistoryRerun: string;
  inboxSectionTitle: string;
  inboxPrivacyNote: string;
  inboxEmptyLocked: string;
  swapAgree: string;
  swapNotNow: string;
  swapComparisonYours: string;
  swapComparisonRequester: string;
  swapComparisonReason: string;
  swapComparisonNote: string;

  // Loading & errors
  loadingFleet: string;
  backendErrorTitle: string;
  retry: string;
  nodeNotFound: (nodeId: string) => string;
}

const en: Dictionary = {
  locale: "en",
  appName: "Lab GPU",
  navOverview: "Overview",
  navMyJobs: "My Jobs",
  navInbox: "Inbox",
  navAdmin: "Admin",
  navWorkstations: "Workstations",
  readOnlyMode: "Read-only",
  pairBrowserShort: "Pair browser",
  updatedJustNow: "Updated just now",
  updatedAgo: (s) => `Updated ${s}s ago`,
  refreshing: "Syncing…",
  staleDemoActive: (id) => `Demo stale: ${id}`,
  clearStaleDemo: "Reset",
  helpQuickStart: "60s Quick Start",
  themeLight: "Light",
  themeDark: "Dark",

  onboardingBadge: (s) => `${s}s Quick Start`,
  onboardingTitle: "Get started in 3 steps",
  onboardingDismiss: "Dismiss",
  onboardingStepsZh: [],

  kpiOnlineOffline: "Online / Offline Nodes",
  kpiFreeTotalGpus: "Free / Total GPUs",
  kpiRunning: "Running",
  kpiExclusiveReserved: "Exclusive Reserved",

  freeGpusOnly: "Free GPUs only",
  noWorkstationsConfigured: "No workstations are registered in this fleet yet.",
  noNodesMatchFilter: "No workstations currently have free GPUs.",
  showAllWorkstations: "Show all workstations",
  colGpuOwnerState: "GPU / Owner & State",
  colVramCompute: "VRAM · Compute",
  gpusFree: (n) => (n === 1 ? "1 GPU free" : `${n} GPUs free`),
  noFreeGpus: "No free GPUs",
  staleUnavailableBanner:
    "Telemetry is stale — GPUs on this workstation are never treated as free.",
  offlineUnavailableBanner:
    "Workstation is offline — GPUs are unavailable for scheduling.",
  unknownUnavailableBanner:
    "Workstation state is unconfirmed — GPUs are not treated as free.",

  healthOnline: "Online",
  healthStale: "Stale",
  healthOffline: "Offline",
  healthUnknown: "Unknown",
  stateFree: "Free",
  stateBatch: "Batch",
  stateDev: "Dev",
  stateReserved: "Reserved",
  stateExternal: "External",
  stateOffline: "Offline",
  stateUnknown: "Unknown",
  statePending: "Queued",
  stateRunning: "Running",
  stateCompleted: "Completed",
  stateFailed: "Failed",
  stateCancelled: "Cancelled",
  stateTimeout: "Timed Out",
  stateOutOfMemory: "Out of Memory",
  available: "Available",
  qosDev: "Interactive Dev",
  qosNormal: "Normal",
  qosLong: "Extended (Long)",
  qosLongBadge: "Extended (long)",
  qosPriority: "Priority",
  youBadge: "You",
  inboxUnreadAria: (count) => `${count} unread notifications`,
  fairshareTitle: "Fairshare Priority",
  fairshareExplainLabel: "Queue fairness context",

  backToOverview: "Overview",
  launchJob: "Launch Job",
  requestReservation: "Request Exclusive Reservation",
  upcomingReservationsTitle: "Upcoming Scheduled Reservations",
  upcomingReservationBadge: (n) => (n === 1 ? "1 upcoming res" : `${n} upcoming res`),
  startsAt: "Starts",
  liveGpusTitle: "Live GPUs",
  hostResourcesTitle: "CPU & Memory",
  hostCpuOwnershipTitle: "CPU Core Ownership",
  hostMemAllocationTitle: "Memory Allocation",
  hostAllocatedCoresSummary: (alloc, allocatable, free, osRes) =>
    osRes > 0
      ? `Allocated ${alloc} / ${allocatable} cores · ${free} free (+ ${osRes} OS)`
      : `Allocated ${alloc} / ${allocatable} cores · ${free} free`,
  hostAllocatedMemSummary: (allocGb, allocatableGb, freeGb, osResGb) =>
    osResGb > 0
      ? `Allocated ${allocGb} / ${allocatableGb} GB · ${freeGb} GB free (+ ${osResGb} GB OS)`
      : `Allocated ${allocGb} / ${allocatableGb} GB · ${freeGb} GB free`,
  hostCpuOnlyPoolSummary: (usedCpus, maxCpus, usedMemGb, maxMemGb) => {
    const parts: string[] = [];
    if (maxCpus !== null) parts.push(`${usedCpus} / ${maxCpus} cores`);
    if (maxMemGb !== null) parts.push(`${usedMemGb} / ${Math.round(maxMemGb)} GB`);
    return `CPU-only pool: ${parts.join(" · ")} max`;
  },
  hostCpuOnlyPoolTooltip: (maxCpus, maxMemGb, allocCpus, allocMemGb) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} cores` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return `CPU-only jobs are capped at ${caps} combined to prevent GPU starvation; GPU jobs can use all ${allocCpus} cores / ${Math.round(allocMemGb)} GB.`;
  },
  hostObservedMemLabel: (gb) =>
    gb !== null ? `Host observed: ${gb.toFixed(1)} GB` : "Host observed: — (unavailable)",
  hostOsReservedLabel: "OS / SSH",
  hostOsReservedUnpinnedNote: (count) =>
    `${count} cores reserved for OS / SSH (count-based CoreSpecCount, unpinned core IDs)`,
  hostFreeLabel: "Free",
  hostNoActiveJobs: "No active jobs on this workstation.",
  hostPendingCoreAffinity: (jobId, cores) =>
    `#${jobId} (${cores} cores): core affinity mapping pending from Slurm`,
  hostWholeNodeReservationPill: "Whole-node reservation",
  hostCpuQueueTitle: (count) => `CPU Queue (${count})`,
  hostLegendShowMore: (count) => `+${count} more`,
  hostLegendShowLess: "Show less",
  hostPopoverCpuCoresLabel: "CPU cores",
  hostPopoverMemoryLabel: "Memory",
  hostPopoverObservedText: (gb) =>
    gb !== null ? `${gb.toFixed(1)} GB observed` : "Observed unavailable",
  hostPopoverClickInspect: "Click to inspect job details",
  hostUnavailableReadout: "Telemetry unavailable — never treated as free capacity.",
  overviewCpuJobsSummary: (running, queued) => {
    const parts: string[] = [];
    if (running > 0) parts.push(`${running} CPU ${running === 1 ? "job" : "jobs"}`);
    if (queued > 0) parts.push(`${queued} CPU queued`);
    return parts.join(" · ");
  },
  overviewCpuStripTooltip: (alloc, free, osRes, cpuOnlyRunning) => {
    const base = `${alloc} allocated · ${free} free${osRes > 0 ? ` · ${osRes} OS reserved` : ""}`;
    return cpuOnlyRunning > 0
      ? `${base} · ${cpuOnlyRunning} CPU-only ${cpuOnlyRunning === 1 ? "job" : "jobs"}`
      : base;
  },
  overviewMemStripTooltip: (allocGb, freeGb, osResGb) =>
    `${allocGb} GB allocated · ${freeGb} GB free${osResGb > 0 ? ` · ${osResGb} GB OS reserved` : ""}`,
  timelineTitle: "GPU Timeline",
  legendRunning: "Batch",
  legendDev: "Dev",
  legendReserved: "Exclusive",
  legendProjected: "Projected",
  legendExternal: "External",
  timelineNow: "Now",
  timelineEmpty: "All GPUs are currently free across this window.",
  timelineUnscheduledTitle: "Unscheduled",
  sparklineCaption: (n) => `Last ${n} poll${n === 1 ? "" : "s"}`,
  sparklineUnavailable: "Live trend unavailable",
  vramLabel: "VRAM",
  computeLabel: "Compute",
  powerLabel: "Power",
  tempLabel: "Temp",
  sampledAgo: (s) => `${s}s ago`,
  sampledUnavailable: "No fresh sample",
  queuedCount: (n) => (n === 1 ? "1 queued" : `${n} queued`),

  launchModalTitle: (name) => `Launch on ${name}`,
  launchRerunModalTitle: (refLabel) => `Re-run ${refLabel}`,
  launchRerunWorkstationLabel: "Workstation",
  launchRerunExecModeLabel: "Execution Target",
  launchRerunModeScript: "Script Path",
  launchRerunModeCommand: "Command",
  launchRerunCommandLabel: "Command",
  launchRerunCommandRequired: "Enter a command to execute on this workstation.",
  launchRerunSubmitBtn: "Submit Now",
  launchRerunSubmitFailed: "Failed to re-run job",
  launchRerunSubmitSuccess: (jobId, nodeId, cpus, memGb, isCpuOnly) =>
    isCpuOnly
      ? `Re-submitted CPU-only job #${jobId} on ${nodeId} (${cpus} vCPU · ${memGb} GB RAM)`
      : `Re-submitted #${jobId} on ${nodeId} (${cpus} vCPU · ${memGb} GB RAM)`,
  launchModeDev: "Interactive Dev",
  launchModeBatch: "Batch Job",
  launchGpuCount: "GPUs",
  launchGpuZeroCpuOnly: "0 (CPU)",
  launchWalltime: "Walltime",
  launchCommandOptional: "Command",
  launchCommandPlaceholder: "python train.py",
  launchQuotaHeading: "Default per-GPU quota (slurm.conf)",
  launchQuotaPerGpu: (cpus, mem) => `${cpus} vCPU · ${mem} GB RAM per GPU`,
  launchQuotaCpuOnlyHeading: "CPU-only pool defaults (slurm.conf)",
  launchQuotaPerCpu: (memPerCpu, partition) =>
    `${memPerCpu} GB RAM per CPU · routes to partition "${partition}"`,
  launchQuotaCpuOnlyCap: (maxCpus, maxMemGb, maxWallLabel) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} cores` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return caps
      ? `CPU-only pool limit: ${caps} max · walltime up to ${maxWallLabel}`
      : `CPU-only partition walltime limit: up to ${maxWallLabel}`;
  },
  launchQuotaSelected: (gpus, cpus, mem) =>
    `${gpus} GPU${gpus > 1 ? "s" : ""} → ${cpus} vCPU · ${mem} GB RAM (cgroup enforced)`,
  launchQuotaSelectedCpuOnly: (cpus, mem, partition) =>
    `CPU-only (${partition}) → ${cpus} vCPU · ${mem} GB RAM (cgroup enforced)`,
  launchCustomizeQuotas: "Customize CPU / RAM",
  launchHideQuotas: "Use default CPU / RAM",
  launchCpuCoresOptional: "CPU Cores",
  launchHostRamOptional: "Host RAM (GB)",
  launchWorkDirLabel: "Working Directory",
  launchWorkDirHint: (nodeId) => `Existing directory path on ${nodeId}.`,
  launchScriptPathLabel: "Existing Local Script Path",
  launchArgsLabel: "Optional Args",
  launchQueueNotice: (reqGpus, freeGpus) =>
    `Requested ${reqGpus} GPU${reqGpus > 1 ? "s" : ""}, currently ${freeGpus} free — this job will enter the queue.`,
  launchCpuCapExceededWarning: (maxCpus, maxMemGb) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} cores` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return `Exceeds CPU-only pool ceiling (${caps}) and may be rejected or held by Slurm.`;
  },
  launchWorkDirRequired: "Enter an existing working directory path on this workstation.",
  launchScriptRequired:
    "Direct Web submission requires an existing local script path on this workstation.",
  launchSubmitFailed: "Job submission failed",
  launchChooseResources: "Choose GPUs or CPU only, then choose a time limit.",
  launchSubmitSuccess: (jobId, localUser, cpus, memGb, isCpuOnly) =>
    isCpuOnly
      ? `Submitted CPU-only job #${jobId} as ${localUser} (${cpus} vCPU · ${memGb} GB RAM)`
      : `Submitted #${jobId} as ${localUser} (${cpus} vCPU · ${memGb} GB RAM)`,
  launchViewJobCta: (jobId) => `View Job #${jobId}`,
  launchSubmitting: "Submitting…",
  launchSubmitBtn: "Submit Job",
  launchCopyCli: "Copy lab command",
  launchCopySlurm: "Copy srun/sbatch",
  launchPairingHint:
    "Direct Web launch unlocks after 10-second browser pairing (`lab auth web`).",
  launchPairNowBtn: "Pair now",
  launchPairInlineCodeLabel: "Enter 8-character code from `lab auth web`",
  close: "Close",
  copy: "Copy",
  copied: "Copied",

  resModalTitle: "Request Exclusive Reservation",
  resModalAria: (name) => `Request Exclusive Reservation — ${name}`,
  resWorkstationLabel: "Workstation",
  resWholeNodeLockedTitle: (nodeId, slurmVersion) =>
    `${nodeId} (Slurm ${slurmVersion}) requires whole-node reservations`,
  resWholeNodeLockedBody:
    "Whole-node mode is locked automatically for this host. For single-GPU urgent deadlines, submit a normal job and request Priority QOS instead.",
  resScopeLabel: "Reservation Scope",
  resScopePartial: "Partial GPU",
  resScopeWhole: (gpus) => `Whole Node (${gpus} GPUs)`,
  resGpuCountLabel: "GPU Count",
  resWholeNodeCount: (gpus) => `${gpus} / ${gpus} GPU (Whole node)`,
  resDurationLabel: (maxHours, maxDays) =>
    `Duration (hours, max ${maxHours}h / ${maxDays}d)`,
  resCollaboratorsLabel:
    "Collaborators (1–3 canonical user IDs, comma-separated)",
  resStartTimeLabel:
    "Scheduled Start Time (optional; leave blank to start on approval)",
  resReasonLabel: "Purpose & Reason (required)",
  resReasonPlaceholder: "e.g. Paper camera-ready ablation sprint",
  resNonPreemptiveNote:
    "Non-preemptive guarantee: Slurm reservations always use Flags=IGNORE_JOBS and never kill running jobs.",
  resErrCollaborators:
    "Collaborators must be between 1 and 3 canonical user IDs (including you).",
  resErrDuration: (maxHours, maxDays) =>
    `Duration must be between 1 and ${maxHours} hours (${maxDays} days max; permanent reservations are not permitted).`,
  resErrReason: "Provide a clear reason for this Exclusive Reservation.",
  resErrStartTime: "Invalid scheduled start time.",
  resErrSubmitFailed: "Failed to submit reservation request",
  resSubmittedMsg: (requestId) =>
    `Submitted request ${requestId} for admin approval.`,
  resCancelBtn: "Cancel",
  resSubmitBtn: "Submit Request",
  resSubmittingBtn: "Submitting…",

  drawerObservedTitle: "Observed Usage",
  drawerObservedNote: "Point-in-time telemetry — never treated as free capacity.",
  drawerReservedTitle: "Resource Reservations",
  drawerEnforceableTitle: "Enforceable Limits",
  drawerVramPolicyLabel: "VRAM Policy",
  drawerVramPolicy: "Whole-GPU exclusive (observed, not sliced)",
  drawerGpuIsolation: "GPU Isolation",
  drawerGpuExclusive: "exclusive",
  drawerGpuShared: "shared",
  drawerScopeLabel: "Scope",
  drawerEndsLabel: "Ends",
  drawerTimeLeft: (formatted) => `${formatted} left`,
  drawerCpuLimit: "CPU Cores",
  drawerCpuCoresLabel: "Allocated CPU Cores",
  drawerCpuCoresPending: "Mapping pending from Slurm",
  drawerMemLimit: "Host RAM Limit",
  drawerObservedMemLabel: "Observed Memory",
  drawerObservedMemUnavailable: "— (unavailable)",
  drawerPartitionLabel: "Partition",
  drawerCpuOnlyBadge: "CPU-only",
  drawerSubmitOnNodeCta: "Submit job on this workstation",
  drawerSampledAt: "Sampled",
  drawerMemCtrl: "Mem Ctrl",
  drawerNoActiveReservation: "No active job or Exclusive Reservation.",
  drawerNotEnforcedYet: "Enforced by cgroups once the job starts.",
  drawerQuickDebugTitle: "Quick Interactive Lease",
  drawerUseLabCmd: "lab CLI",
  drawerUseSlurmCmd: "Slurm",
  drawerActionsTitle: "Actions",
  drawerActionsLockedNote: "Pair browser (`lab auth web`) to unlock actions.",
  actionYield: "Step Back",
  actionUndoYield: "Undo Step Back",
  actionYieldRequeue: "Yield & Re-queue",
  actionSwap: "Request Swap",
  actionRequestHandover: "Request Handover (#0)",
  actionWalltimeExtension: "Extend Walltime",
  badgeYieldedRequeued: "Yielded & re-queued",
  actionPriority: "Priority / Walltime",
  actionPriorityPendingOpt: "Priority QOS",
  drawerTotalWalltimeLabel: "New total time limit (minutes)",
  drawerWalltimeError: "Enter a whole number from 1 to 10080 minutes.",
  actionCancel: "Cancel Job",
  actionReleaseEarly: "Release Early",
  drawerPriorityFormTitle: "Request Priority QOS or Extended Walltime",
  drawerRequestedQosLabel: "Request type",
  drawerRequestedWalltimeLabel: "Requested Walltime (minutes, optional)",
  drawerRequestReasonPlaceholder: "Reason (e.g. paper deadline or >72h run)…",
  drawerSubmitRequest: "Submit Request",
  drawerSubmitting: "Submitting…",
  drawerCancelAction: "Keep",
  drawerConfirmAction: "Confirm",
  drawerConfirmCancelJob: "Confirm cancelling this job?",
  drawerConfirmReleaseRes: "Confirm releasing this Exclusive Reservation early?",
  drawerOnlyOwnerNote: "Actions unlock for your own jobs or reservations.",
  drawerSwapNotTransferable:
    "Step Back and Peer Swap apply to queued non-reservation batch jobs (normal, long, priority); dev leases and reservations cannot swap.",
  drawerActionWorking: "Working…",
  drawerRawSlurmTitle: "Raw Slurm Diagnostics",
  drawerLoadingDiagnostics: "Loading diagnostics…",
  drawerNoRawDiagnostics: "No raw Slurm job diagnostics for this slot.",
  drawerNextStep: "Next step",
  drawerQueueRank: (rank) => `Queue #${rank}`,
  drawerEstimatedStart: "Estimated start",
  drawerNotEstimated: "Not yet scheduled (EST_START N/A)",
  drawerElapsedWalltime: "Elapsed / Walltime",
  drawerReservationWindow: "Reservation window",
  drawerNonPreemptive: "Non-preemptive (active jobs finish naturally)",
  drawerWholeNodeScope: "Whole workstation",
  drawerPartialNodeScope: "Partial GPU reservation",
  drawerOwners: "Collaborators",
  drawerReason: "Purpose",
  drawerAttentionExternal:
    "Unmanaged process detected outside Slurm. Excluded from scheduling; never auto-killed.",
  drawerAttentionLowCompute:
    "Sustained low compute utilization observed. Never auto-killed.",

  pairingTitle: "Pair your browser in 10 seconds",
  pairingSubtitle:
    "Zero passwords. Run one command on any logged-in Ubuntu workstation to sign in securely with a browser session.",
  pairingSteps: [
    {
      title: "Run pairing command",
      detail: "Execute `lab auth web` in your workstation terminal.",
    },
    {
      title: "Open link or enter code",
      detail: "Click the one-time `#bind=` link or enter the 8-character code.",
    },
    {
      title: "Unlock personal actions",
      detail: "View your jobs, 1-click re-run history, and respond to 1-to-1 cards.",
    },
  ],
  pairingCommandLabel: "Run on any workstation",
  pairingCodeLabel: "Or enter 8-character pairing code",
  pairingCodePlaceholder: "ABCD2345",
  pairingCodeSubmit: "Pair Browser",
  pairingCodeSubmitting: "Pairing…",
  pairingErrorPrefix: "Pairing failed",
  pairedAs: (name) => name,
  adminBadge: "Admin",
  manageSessions: "Sessions & Tokens",
  sessionsModalTitle: "Sessions & API Tokens",
  sessionsModalSubtitle:
    "Revoking a session or Bearer token immediately invalidates write access.",
  sessionsEmpty: "No sessions or API tokens found.",
  sessionCurrentBadge: "Current browser",
  sessionRevokedBadge: "Revoked",
  sessionRevoke: "Revoke",
  sessionRevoking: "Revoking…",
  logout: "Log out",
  mintTokenTitle: "Create personal CLI or Agent Bearer token",
  mintTokenLabelPlaceholder: "e.g. Laptop CLI or Coding Agent",
  mintTokenCli: "CLI",
  mintTokenAgent: "Agent",
  mintTokenCreate: "Create token",
  mintTokenOnceNote: "Copy now — this plaintext token is never shown again.",
  adminPlaceholderTitle: "Admin Workspace",
  adminPlaceholderDesc:
    "Exclusive Reservation approvals, priority requests, drain controls, and immutable audit logs appear here.",
  adminRestrictedDesc:
    "Administrator allowlist access is required to view this workspace.",
  myJobsSectionTitle: "My Jobs",
  myJobsGridPlaceholder:
    "Your active and queued jobs will appear here as #JobID cards with live GPU usage, Status, Time / Walltime, and inline Actions.",
  myJobsColStatus: "Status",
  myJobsColTime: "Time / Walltime",
  myJobsColActions: "Actions",
  myJobsReservationBadge: (name) => `Res: ${name}`,
  myJobsConfirmCancelPrompt: (jobId, nodeId, isRunning) =>
    isRunning
      ? `Stop running job #${jobId} on ${nodeId}? Unsaved progress will be lost.`
      : `Remove queued job #${jobId} on ${nodeId} from the queue?`,
  myJobsConfirmCancelBtn: "Confirm Cancel",
  myJobsKeepJobBtn: "Keep",
  myJobsCpuOnlyLabel: "CPU-only",
  myJobsQueueEtaCol: "Queue / ETA",
  myJobsQuotaCol: "Quota",
  myJobsInspectHint: "Click card for details & actions",
  myJobsOwnerPrivateBadge: "Owner-private",
  myJobsOwnerPrivateTooltip:
    "Strictly owner-private; never exposed on the public dashboard",
  myJobsSavedTemplatesTitle: "Reusable Templates",
  myJobsCompletedJobsTitle: "Completed History",
  myJobsTemplateLastRun: (jobId) => `Last #${jobId}`,
  myJobsRefreshLabel: "Refresh",
  myJobsLoadError: "Failed to load personal jobs",
  myJobsCancelSuccess: (jobId, nodeId) => `Cancelled job #${jobId} on ${nodeId}`,
  myJobsCancelFailed: "Failed to cancel job",
  myJobsCancelling: "Cancelling…",
  myJobsQosMaxJobsExplain:
    "You have reached the per-user concurrent job limit for this QOS; this job will start automatically once one of your running jobs finishes.",
  myJobsEmptyAuthed:
    "You have no active or queued jobs right now. Launch a job from any workstation page or re-run a template below.",
  jobHistoryTitle: "Job History",
  jobHistoryPlaceholder:
    "Completed jobs and owner-private reusable templates appear here after pairing. Click Re-run to submit immediately or tweak parameters first.",
  jobHistoryRerun: "Re-run",
  inboxSectionTitle: "Inbox",
  inboxPrivacyNote: "Strictly 1-to-1 private cards — never public group @ mentions.",
  inboxEmptyLocked:
    "Peer Queue Swaps, Walltime reminders, gentle idle nudges, and Exclusive Reservation decisions will appear here once paired.",
  swapAgree: "Agree",
  swapNotNow: "Not now",
  swapComparisonYours: "Your / Target Job",
  swapComparisonRequester: "Requester",
  swapComparisonReason: "Reason",
  swapComparisonNote: "Note",

  loadingFleet: "Loading workstations…",
  backendErrorTitle: "Unable to reach Lab GPU helper",
  retry: "Retry",
  nodeNotFound: (id) => `Workstation "${id}" was not found.`,
};

const zh: Dictionary = {
  locale: "zh",
  appName: "实验室算力",
  navOverview: "资源总览",
  navMyJobs: "我的任务",
  navInbox: "信箱",
  navAdmin: "管理员",
  navWorkstations: "工作站",
  readOnlyMode: "只读浏览",
  pairBrowserShort: "配对浏览器",
  updatedJustNow: "刚刚更新",
  updatedAgo: (s) => `${s} 秒前更新`,
  refreshing: "同步中…",
  staleDemoActive: (id) => `演示过期节点: ${id}`,
  clearStaleDemo: "恢复正常",
  helpQuickStart: "60 秒上手指南",
  themeLight: "浅色",
  themeDark: "深色",

  onboardingBadge: (s) => `${s} 秒上手`,
  onboardingTitle: "三步开始使用算力",
  onboardingDismiss: "收起",
  onboardingStepsZh: [
    {
      title: "10 秒零密码配对浏览器",
      summary: "在任意已登录工作站执行一条命令绑定身份，解锁我的任务与一键操作。",
    },
    {
      title: "交互式调试或发起训练",
      summary: "申请短时交互 GPU 租约用于调试，或直接提交按卡自动配比 CPU/内存的训练任务。",
    },
    {
      title: "温和透明的队列协作",
      summary: "不急可一键让位，紧急实验可发起透明换位，所有提醒均为一对一私信。",
    },
  ],

  kpiOnlineOffline: "在线 / 离线节点",
  kpiFreeTotalGpus: "空闲 / 总 GPU",
  kpiRunning: "运行中",
  kpiExclusiveReserved: "独占预留",

  freeGpusOnly: "仅看有空闲 GPU",
  noWorkstationsConfigured: "当前集群尚未配置任何工作站。",
  noNodesMatchFilter: "当前没有包含空闲 GPU 的工作站。",
  showAllWorkstations: "显示全部工作站",
  colGpuOwnerState: "设备 / 归属与状态",
  colVramCompute: "显存 · 算力",
  gpusFree: (n) => `${n} 张 GPU 空闲`,
  noFreeGpus: "暂无空闲 GPU",
  staleUnavailableBanner: "监控数据已过期 — 该工作站 GPU 绝不视为空闲。",
  offlineUnavailableBanner: "工作站已离线 — 当前不可调度。",
  unknownUnavailableBanner: "工作站状态未确认 — 当前不视为空闲。",

  healthOnline: "在线",
  healthStale: "数据过期",
  healthOffline: "离线",
  healthUnknown: "未知",
  stateFree: "空闲",
  stateBatch: "Batch",
  stateDev: "Dev",
  stateReserved: "独占预留",
  stateExternal: "外部占用",
  stateOffline: "离线",
  stateUnknown: "未知",
  statePending: "排队中",
  stateRunning: "运行中",
  stateCompleted: "已完成",
  stateFailed: "失败",
  stateCancelled: "已取消",
  stateTimeout: "超时",
  stateOutOfMemory: "内存超限",
  available: "可用",
  qosDev: "交互调试 (Dev)",
  qosNormal: "常规 (Normal)",
  qosLong: "长时 (Long)",
  qosLongBadge: "长时 (long)",
  qosPriority: "高优 (Priority)",
  youBadge: "我",
  inboxUnreadAria: (count) => `${count} 条未读通知`,
  fairshareTitle: "公平调度权重",
  fairshareExplainLabel: "排队优先级说明",

  backToOverview: "资源总览",
  launchJob: "发起任务",
  requestReservation: "申请独占预留",
  upcomingReservationsTitle: "已排程的未来独占预留",
  upcomingReservationBadge: (n) => `${n} 个待生效预留`,
  startsAt: "开始于",
  liveGpusTitle: "实时 GPU 状态",
  hostResourcesTitle: "CPU 与内存分配",
  hostCpuOwnershipTitle: "CPU 核心归属",
  hostMemAllocationTitle: "内存配额分段",
  hostAllocatedCoresSummary: (alloc, allocatable, free, osRes) =>
    osRes > 0
      ? `已分配 ${alloc} / ${allocatable} 核 · 空闲 ${free} 核（+${osRes} 核 OS 预留）`
      : `已分配 ${alloc} / ${allocatable} 核 · 空闲 ${free} 核`,
  hostAllocatedMemSummary: (allocGb, allocatableGb, freeGb, osResGb) =>
    osResGb > 0
      ? `已分配 ${allocGb} / ${allocatableGb} GB · 空闲 ${freeGb} GB（+${osResGb} GB OS 预留）`
      : `已分配 ${allocGb} / ${allocatableGb} GB · 空闲 ${freeGb} GB`,
  hostCpuOnlyPoolSummary: (usedCpus, maxCpus, usedMemGb, maxMemGb) => {
    const parts: string[] = [];
    if (maxCpus !== null) parts.push(`${usedCpus} / ${maxCpus} 核`);
    if (maxMemGb !== null) parts.push(`${usedMemGb} / ${Math.round(maxMemGb)} GB`);
    return `纯 CPU 池：${parts.join(" · ")} 上限`;
  },
  hostCpuOnlyPoolTooltip: (maxCpus, maxMemGb, allocCpus, allocMemGb) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} 核` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return `纯 CPU 任务合计上限为 ${caps} 以防止 GPU 饥饿；GPU 任务可使用全部 ${allocCpus} 核 / ${Math.round(allocMemGb)} GB。`;
  },
  hostObservedMemLabel: (gb) =>
    gb !== null ? `主机总实测：${gb.toFixed(1)} GB` : "主机总实测：—（暂不可读）",
  hostOsReservedLabel: "OS / SSH 预留",
  hostOsReservedUnpinnedNote: (count) =>
    `${count} 核预留给 OS / SSH（按数量预留 CoreSpecCount，未绑定固定核号）`,
  hostFreeLabel: "空闲",
  hostNoActiveJobs: "当前工作站没有运行中的任务。",
  hostPendingCoreAffinity: (jobId, cores) =>
    `#${jobId}（${cores} 核）：核心绑核映射等待 Slurm 上报`,
  hostWholeNodeReservationPill: "整机独占预留",
  hostCpuQueueTitle: (count) => `CPU 队列 (${count})`,
  hostLegendShowMore: (count) => `展开其余 ${count} 个`,
  hostLegendShowLess: "收起",
  hostPopoverCpuCoresLabel: "CPU 核心",
  hostPopoverMemoryLabel: "主机内存",
  hostPopoverObservedText: (gb) =>
    gb !== null ? `实测 ${gb.toFixed(1)} GB` : "实测暂不可读",
  hostPopoverClickInspect: "点击查看任务详情",
  hostUnavailableReadout: "监控数据不可用 — 绝不视为空闲可调度容量。",
  overviewCpuJobsSummary: (running, queued) => {
    const parts: string[] = [];
    if (running > 0) parts.push(`${running} 个 CPU 任务`);
    if (queued > 0) parts.push(`${queued} 个 CPU 排队`);
    return parts.join(" · ");
  },
  overviewCpuStripTooltip: (alloc, free, osRes, cpuOnlyRunning) => {
    const base = `已分配 ${alloc} 核 · 空闲 ${free} 核${osRes > 0 ? ` · ${osRes} 核 OS 预留` : ""}`;
    return cpuOnlyRunning > 0 ? `${base} · ${cpuOnlyRunning} 个纯 CPU 任务` : base;
  },
  overviewMemStripTooltip: (allocGb, freeGb, osResGb) =>
    `已分配 ${allocGb} GB · 空闲 ${freeGb} GB${osResGb > 0 ? ` · ${osResGb} GB OS 预留` : ""}`,
  timelineTitle: "GPU 时间轴",
  legendRunning: "训练中",
  legendDev: "交互调试",
  legendReserved: "独占预留",
  legendProjected: "预计开始",
  legendExternal: "外部占用",
  timelineNow: "现在",
  timelineEmpty: "该时间窗口内全部 GPU 均为空闲。",
  timelineUnscheduledTitle: "暂未排定时间",
  sparklineCaption: (n) => `近 ${n} 次采样`,
  sparklineUnavailable: "暂无实时趋势",
  vramLabel: "显存",
  computeLabel: "算力",
  powerLabel: "功耗",
  tempLabel: "温度",
  sampledAgo: (s) => `${s} 秒前`,
  sampledUnavailable: "无新鲜采样",
  queuedCount: (n) => `${n} 个排队`,

  launchModalTitle: (name) => `在 ${name} 发起任务`,
  launchRerunModalTitle: (refLabel) => `复用并编辑 ${refLabel}`,
  launchRerunWorkstationLabel: "目标工作站",
  launchRerunExecModeLabel: "执行方式",
  launchRerunModeScript: "脚本路径",
  launchRerunModeCommand: "直接命令",
  launchRerunCommandLabel: "执行命令",
  launchRerunCommandRequired: "请填写要在目标工作站上执行的命令。",
  launchRerunSubmitBtn: "立即提交",
  launchRerunSubmitFailed: "复用提交失败",
  launchRerunSubmitSuccess: (jobId, nodeId, cpus, memGb, isCpuOnly) =>
    isCpuOnly
      ? `已复用提交纯 CPU 任务 #${jobId}（${nodeId}，${cpus} vCPU · ${memGb} GB 内存）`
      : `已复用提交任务 #${jobId}（${nodeId}，${cpus} vCPU · ${memGb} GB 内存）`,
  launchModeDev: "交互式调试 (Dev)",
  launchModeBatch: "批量任务 (Batch)",
  launchGpuCount: "GPU 数量",
  launchGpuZeroCpuOnly: "0 (纯 CPU)",
  launchWalltime: "最长时长",
  launchCommandOptional: "执行命令",
  launchCommandPlaceholder: "python train.py",
  launchQuotaHeading: "每卡默认配额（slurm.conf）",
  launchQuotaPerGpu: (cpus, mem) => `每卡默认 ${cpus} vCPU · ${mem} GB 内存`,
  launchQuotaCpuOnlyHeading: "纯 CPU 池默认配额（slurm.conf）",
  launchQuotaPerCpu: (memPerCpu, partition) =>
    `每核默认 ${memPerCpu} GB 内存 · 自动路由至 "${partition}" 分区`,
  launchQuotaCpuOnlyCap: (maxCpus, maxMemGb, maxWallLabel) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} 核` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return caps
      ? `纯 CPU 池总上限：${caps} · 最长时长 ${maxWallLabel}`
      : `纯 CPU 分区最长时长：${maxWallLabel}`;
  },
  launchQuotaSelected: (gpus, cpus, mem) =>
    `${gpus} 卡 → ${cpus} vCPU · ${mem} GB 内存（cgroup 硬隔离）`,
  launchQuotaSelectedCpuOnly: (cpus, mem, partition) =>
    `纯 CPU (${partition}) → ${cpus} vCPU · ${mem} GB 内存（cgroup 硬隔离）`,
  launchCustomizeQuotas: "自定义 CPU / 内存",
  launchHideQuotas: "使用默认 CPU / 内存",
  launchCpuCoresOptional: "CPU 核数",
  launchHostRamOptional: "主机内存 (GB)",
  launchWorkDirLabel: "工作目录",
  launchWorkDirHint: (nodeId) => `请填写 ${nodeId} 上已存在的本地目录路径。`,
  launchScriptPathLabel: "本地脚本路径",
  launchArgsLabel: "可选参数 / 命令",
  launchQueueNotice: (reqGpus, freeGpus) =>
    `申请 ${reqGpus} 张 GPU，当前仅空闲 ${freeGpus} 张 — 提交后将进入队列等待。`,
  launchCpuCapExceededWarning: (maxCpus, maxMemGb) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} 核` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return `超出纯 CPU 池上限（${caps}），可能被 Slurm 拒绝或长时间挂起。`;
  },
  launchWorkDirRequired: "请填写目标工作站上的工作目录路径（work_dir）。",
  launchScriptRequired:
    "网页直接提交需要填写目标工作站上已有的本地脚本路径（script_path）。",
  launchSubmitFailed: "提交任务失败",
  launchChooseResources: "请选择 GPU 数量或纯 CPU，再选择时限。",
  launchSubmitSuccess: (jobId, localUser, cpus, memGb, isCpuOnly) =>
    isCpuOnly
      ? `已提交纯 CPU 任务 #${jobId}（${localUser}，${cpus} vCPU · ${memGb} GB 内存）`
      : `已提交任务 #${jobId}（${localUser}，${cpus} vCPU · ${memGb} GB 内存）`,
  launchViewJobCta: (jobId) => `查看任务 #${jobId}`,
  launchSubmitting: "提交中…",
  launchSubmitBtn: "提交任务",
  launchCopyCli: "复制 lab 命令",
  launchCopySlurm: "复制 Slurm 命令",
  launchPairingHint:
    "通过 `lab auth web` 完成 10 秒浏览器配对后，将解锁网页端直接提交。",
  launchPairNowBtn: "立即配对",
  launchPairInlineCodeLabel: "输入 `lab auth web` 生成的 8 位配对码",
  close: "关闭",
  copy: "复制",
  copied: "已复制",

  resModalTitle: "申请独占预留",
  resModalAria: (name) => `申请独占预留 — ${name}`,
  resWorkstationLabel: "目标工作站",
  resWholeNodeLockedTitle: (nodeId, slurmVersion) =>
    `${nodeId}（Slurm ${slurmVersion}）仅支持整机预留`,
  resWholeNodeLockedBody:
    "已自动锁定为整机独占（全部 GPU）。若只需单卡加急实验，建议改为提交常规任务并申请 Priority QOS。",
  resScopeLabel: "预留范围",
  resScopePartial: "按卡部分预留",
  resScopeWhole: (gpus) => `整机 (${gpus} GPU)`,
  resGpuCountLabel: "GPU 数量",
  resWholeNodeCount: (gpus) => `${gpus} / ${gpus} GPU（整机）`,
  resDurationLabel: (maxHours, maxDays) =>
    `时长（小时，上限 ${maxHours}h / ${maxDays} 天）`,
  resCollaboratorsLabel: "协作成员 user_id（1–3 人，逗号或空格分隔）",
  resStartTimeLabel: "计划开始时间（可选，留空则在审批通过时立即生效）",
  resReasonLabel: "申请用途与原因（必填）",
  resReasonPlaceholder: "例如：CVPR 截稿前消融实验冲刺",
  resNonPreemptiveNote:
    "非抢占规则：Slurm 独占预留始终附带 IGNORE_JOBS，绝不强杀正在运行的任务；闲置超过 6 小时将发送一对一释放提醒。",
  resErrCollaborators: "协作成员人数必须为 1 至 3 人（包含申请人本人）。",
  resErrDuration: (maxHours, maxDays) =>
    `独占预留时长必须为 1 至 ${maxHours} 小时（最长 ${maxDays} 天，不允许永久预留）。`,
  resErrReason: "请填写申请独占预留的实验原因或截止时间说明。",
  resErrStartTime: "开始时间格式无效。",
  resErrSubmitFailed: "提交独占预留申请失败",
  resSubmittedMsg: (requestId) =>
    `已提交申请 ${requestId}，等待管理员审批。`,
  resCancelBtn: "取消",
  resSubmitBtn: "提交预留申请",
  resSubmittingBtn: "提交中…",

  drawerObservedTitle: "观测使用量",
  drawerObservedNote: "瞬时观测数据，绝不作为空闲可分配容量。",
  drawerReservedTitle: "调度预留与归属",
  drawerEnforceableTitle: "内核强制上限",
  drawerVramPolicyLabel: "显存策略",
  drawerVramPolicy: "整卡独占（仅观测，不切分显存）",
  drawerGpuIsolation: "GPU 隔离",
  drawerGpuExclusive: "整卡独占",
  drawerGpuShared: "共享",
  drawerScopeLabel: "预留范围",
  drawerEndsLabel: "结束时间",
  drawerTimeLeft: (formatted) => `剩余 ${formatted}`,
  drawerCpuLimit: "CPU 核数",
  drawerCpuCoresLabel: "已绑物理核",
  drawerCpuCoresPending: "等待 Slurm 上报核号",
  drawerMemLimit: "主机内存上限",
  drawerObservedMemLabel: "实测内存",
  drawerObservedMemUnavailable: "—（暂不可读）",
  drawerPartitionLabel: "分区",
  drawerCpuOnlyBadge: "纯 CPU",
  drawerSubmitOnNodeCta: "在此工作站提交任务",
  drawerSampledAt: "采样时间",
  drawerMemCtrl: "显存带宽",
  drawerNoActiveReservation: "当前无运行任务或独占预留。",
  drawerNotEnforcedYet: "任务启动后由内核 cgroup 强制生效。",
  drawerQuickDebugTitle: "一键交互调试租约",
  drawerUseLabCmd: "lab 命令",
  drawerUseSlurmCmd: "Slurm",
  drawerActionsTitle: "协作操作",
  drawerActionsLockedNote: "使用 `lab auth web` 配对浏览器后解锁操作。",
  actionYield: "主动让位",
  actionUndoYield: "撤回让位",
  actionYieldRequeue: "存盘让位并顺延",
  actionSwap: "申请换位",
  actionRequestHandover: "申请运行中交接 (#0)",
  actionWalltimeExtension: "申请延长时长",
  badgeYieldedRequeued: "已让位顺延",
  actionPriority: "高优 / 延长时长",
  actionPriorityPendingOpt: "高优 QOS (Priority)",
  drawerTotalWalltimeLabel: "新的总时限（分钟）",
  drawerWalltimeError: "请输入 1 到 10080 之间的整数分钟数。",
  actionCancel: "取消任务",
  actionReleaseEarly: "提前释放",
  drawerPriorityFormTitle: "申请高优 QOS 或延长运行时间",
  drawerRequestedQosLabel: "申请类型",
  drawerRequestedWalltimeLabel: "申请时长（分钟，可选）",
  drawerRequestReasonPlaceholder: "请填写原因（例如：论文截稿冲刺或长周期训练）…",
  drawerSubmitRequest: "提交申请",
  drawerSubmitting: "提交中…",
  drawerCancelAction: "保留",
  drawerConfirmAction: "确认",
  drawerConfirmCancelJob: "确认取消该任务？",
  drawerConfirmReleaseRes: "确认提前释放该独占预留？",
  drawerOnlyOwnerNote: "仅可操作本人名下的任务或独占预留。",
  drawerSwapNotTransferable:
    "主动让位与队列换位适用于无预留的排队中批处理任务（normal / long / priority），dev 交互调试与独占预留不可换位。",
  drawerActionWorking: "处理中…",
  drawerRawSlurmTitle: "原始 Slurm 诊断信息",
  drawerLoadingDiagnostics: "正在加载诊断信息…",
  drawerNoRawDiagnostics: "该卡槽暂无对应的 Slurm 任务诊断。",
  drawerNextStep: "建议操作",
  drawerQueueRank: (rank) => `队列第 ${rank} 位`,
  drawerEstimatedStart: "预计开始",
  drawerNotEstimated: "暂未排定预计时间 (EST_START N/A)",
  drawerElapsedWalltime: "已运行 / 上限",
  drawerReservationWindow: "预留窗口",
  drawerNonPreemptive: "非抢占（运行中任务自然结束后进入）",
  drawerWholeNodeScope: "整机预留",
  drawerPartialNodeScope: "按卡预留",
  drawerOwners: "协作成员",
  drawerReason: "用途说明",
  drawerAttentionExternal:
    "检测到非 Slurm 托管的外部进程。已自动排除调度，绝不自动强杀。",
  drawerAttentionLowCompute: "观测到持续低算力占用。仅温和提醒，绝不自动强杀。",

  pairingTitle: "10 秒零密码配对浏览器",
  pairingSubtitle:
    "无需注册密码。在任意已登录 Ubuntu 工作站执行一条命令，即可安全绑定当前浏览器会话。",
  pairingSteps: [
    {
      title: "终端运行配对命令",
      detail: "在工作站终端输入 `lab auth web`。",
    },
    {
      title: "点击链接或输入配对码",
      detail: "打开一次性 `#bind=` 链接，或输入 8 位短码。",
    },
    {
      title: "解锁个人功能",
      detail: "查看我的任务卡片、历史一键复用与一对一信箱操作。",
    },
  ],
  pairingCommandLabel: "在任意工作站运行",
  pairingCodeLabel: "或输入 8 位配对短码",
  pairingCodePlaceholder: "ABCD2345",
  pairingCodeSubmit: "配对浏览器",
  pairingCodeSubmitting: "正在配对…",
  pairingErrorPrefix: "配对失败",
  pairedAs: (name) => name,
  adminBadge: "管理员",
  manageSessions: "会话与令牌",
  sessionsModalTitle: "会话与 API 令牌",
  sessionsModalSubtitle: "撤销任意会话或 Bearer 令牌后，对应写入权限立即失效。",
  sessionsEmpty: "暂无会话或令牌记录。",
  sessionCurrentBadge: "当前浏览器",
  sessionRevokedBadge: "已撤销",
  sessionRevoke: "撤销",
  sessionRevoking: "撤销中…",
  logout: "退出登录",
  mintTokenTitle: "创建个人 CLI 或 Agent 令牌",
  mintTokenLabelPlaceholder: "例如：工作站 CLI 或 AI Agent",
  mintTokenCli: "CLI",
  mintTokenAgent: "Agent",
  mintTokenCreate: "生成令牌",
  mintTokenOnceNote: "请立即复制 — 明文令牌仅显示这一次。",
  adminPlaceholderTitle: "管理员工作台",
  adminPlaceholderDesc: "独占预留审批、高优与延长时间审批、节点排水及不可变审计日志将展示于此。",
  adminRestrictedDesc: "仅管理员白名单成员可访问此工作台。",
  myJobsSectionTitle: "我的任务",
  myJobsGridPlaceholder:
    "配对后，你的运行中与排队中任务将以 #JobID 方块卡片展示于此，直观呈现状态、时长、操作与单卡实时资源条。",
  myJobsColStatus: "状态",
  myJobsColTime: "时长 / 上限",
  myJobsColActions: "操作",
  myJobsReservationBadge: (name) => `预留：${name}`,
  myJobsConfirmCancelPrompt: (jobId, nodeId, isRunning) =>
    isRunning
      ? `确认终止 ${nodeId} 上运行中的任务 #${jobId}？未保存的进度将丢失。`
      : `确认从 ${nodeId} 队列中取消任务 #${jobId}？`,
  myJobsConfirmCancelBtn: "确认取消",
  myJobsKeepJobBtn: "保留",
  myJobsCpuOnlyLabel: "纯 CPU",
  myJobsQueueEtaCol: "队列 / 预计",
  myJobsQuotaCol: "配额",
  myJobsInspectHint: "点击卡片查看详情与操作",
  myJobsOwnerPrivateBadge: "仅本人可见",
  myJobsOwnerPrivateTooltip: "仅本人可见，绝不在公开总览展示",
  myJobsSavedTemplatesTitle: "可复用模板",
  myJobsCompletedJobsTitle: "已完成历史",
  myJobsTemplateLastRun: (jobId) => `上次 #${jobId}`,
  myJobsRefreshLabel: "刷新",
  myJobsLoadError: "加载个人任务失败",
  myJobsCancelSuccess: (jobId, nodeId) => `已取消 ${nodeId} 上的任务 #${jobId}`,
  myJobsCancelFailed: "取消任务失败",
  myJobsCancelling: "取消中…",
  myJobsQosMaxJobsExplain:
    "已达到当前 QOS 单用户并发任务上限，待你现有运行任务完成后将自动启动。",
  myJobsEmptyAuthed:
    "当前没有运行中或排队中的任务。你可以前往任意工作站发起任务，或在下方一键复用历史模板。",
  jobHistoryTitle: "历史任务",
  jobHistoryPlaceholder:
    "已完成任务及仅本人可见的可复用模板将显示在下方，点击复用可快速确认或微调参数后重新提交。",
  jobHistoryRerun: "复用",
  inboxSectionTitle: "信箱",
  inboxPrivacyNote: "严格一对一私信卡片 — 绝不在公开群内 @ 提醒。",
  inboxEmptyLocked:
    "配对后，换位协商、到期提醒、温和低算力提示与独占预留审批结果将汇总于此。",
  swapAgree: "同意换位",
  swapNotNow: "暂不换位",
  swapComparisonYours: "你的 / 目标任务",
  swapComparisonRequester: "请求方任务",
  swapComparisonReason: "原因",
  swapComparisonNote: "附言",

  loadingFleet: "正在加载工作站状态…",
  backendErrorTitle: "暂时无法连接到算力助手服务",
  retry: "重试",
  nodeNotFound: (id) => `未找到工作站「${id}」。`,
};

export function getDictionary(locale: Locale): Dictionary {
  return locale === "zh" ? zh : en;
}

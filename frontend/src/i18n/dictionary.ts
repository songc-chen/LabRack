export type Locale = "en" | "zh";

export interface Dictionary {
  locale: Locale;
  appName: string;
  navOverview: string;
  navMe: string;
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
  githubRepoLabel: string;
  themeLight: string;
  themeDark: string;

  // Onboarding
  onboardingBadge: (seconds: number) => string;
  onboardingTitle: string;
  onboardingDismiss: string;
  onboardingStepsZh: Array<{ title: string; summary: string }>;
  onboardingPairInlinePlaceholder: string;
  onboardingPairInlineSubmit: string;

  // KPI strip
  kpiOnlineNodes: string;
  kpiOfflineBadge: (count: number) => string;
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
  startsAt: string;
  liveGpusTitle: string;
  hostResourcesTitle: string;
  hostCpuOwnershipTitle: string;
  hostMemAllocationTitle: string;
  hostAllocatedCoresSimple: (allocated: number, allocatable: number, free: number) => string;
  hostOsReservedTooltip: (cores: number, memGb: number, unpinned: boolean) => string;
  hostSharedPoolReadout: (liveGb: number | null, maxGb: number) => string;
  hostSharedPoolSoftLimitTooltip: (
    maxGb: number,
    highGb: number | null,
    hostObservedGb: number | null,
  ) => string;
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
  hostSharedPoolTitle: string;
  hostSharedPoolSummary: (
    liveGb: number | null,
    highGb: number | null,
    maxGb: number,
  ) => string;
  hostSharedPoolUnavailable: string;
  hostSharedPoolStale: string;
  hostSharedPoolOtherLabel: string;
  hostSharedPoolThrottleMarker: (highGb: number) => string;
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
  legendMaintenance: string;
  legendExternal: string;
  timelineNow: string;
  timelineEmpty: string;
  timelineUnscheduledTitle: string;
  timelineOffScreenTitle: string;
  maintActiveBadge: string;
  maintScheduledBadge: string;
  maintStartsIn: (duration: string) => string;
  maintTimeLeft: (duration: string) => string;
  maintInShort: (duration: string) => string;
  maintPillLabel: (dateTime: string) => string;
  maintImpactTitle: string;
  maintImpactActive: string;
  maintImpactRunningSafe: string;
  maintImpactShortBackfill: (duration: string) => string;
  maintImpactLongDeferred: string;
  maintBlockedZoneTitle: string;
  maintTimelineHint: (startDateTime: string, duration: string) => string;
  maintTimelineActiveHint: (endDateTime: string) => string;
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
  launchSharedRamNotice: string;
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
  launchRequiredCue: string;
  launchApprovalTag: string;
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
  drawerSwapUsedLabel: string;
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
  extensionTitle: string;
  extensionUnit: string;
  extensionCustom: string;
  extensionNoLimit: string;
  durationSuffixes: [string, string, string];
  drawerPriorityFormTitle: string;
  extensionUnits: (amount: number) => Record<"h" | "d" | "m", string>;
  extensionDeadline: string;
  extensionTotal: string;
  extensionNote: string;
  extensionOptional: string;
  extensionCancel: string;
  extensionInvalid: string;
  extensionMax: (value: string) => string;
  extensionUnavailable: string;
  extensionChanged: string;
  extensionPending: (value: string, total: string) => string;
  extensionApplied: (value: string, target: string) => string;
  drawerWalltimeError: string;
  actionCancel: string;
  actionReleaseEarly: string;
  drawerRequestedQosLabel: string;
  drawerRequestedWalltimeLabel: string;
  drawerRequestReasonPlaceholder: string;
  drawerSubmitRequest: string;
  drawerSubmitting: string;
  drawerCancelAction: string;
  drawerConfirmAction: string;
  drawerConfirmCancelJob: string;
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
  drawerNonPreemptive: string;
  drawerWholeNodeScope: string;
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
  pairingModalSubtitle: string;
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
  mcpGuideTitle: string;
  mcpGuideSummary: string;
  mcpGuideRevokeHint: string;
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

  // Unified Me workspace (Variant A1)
  meFilterAll: string;
  meFilterRunning: (count: number) => string;
  meFilterQueued: (count: number) => string;
  meQueuedHeading: (count: number) => string;
  meShowMoreRunning: (count: number) => string;
  meShowFewerRunning: string;
  meShowMoreQueued: (count: number) => string;
  meShowFewerQueued: string;
  meHistoryTemplatesTab: (count: number) => string;
  meHistoryCompletedTab: (count: number) => string;
  meHistorySearchPlaceholder: string;
  meHistoryNoMatches: string;
  meHistoryShowMore: (count: number) => string;
  meHistoryShowFewer: string;
  meTaskMemLabel: string;
  meSharedPoolLabel: string;
  meMemCapLabel: string;
  meCpuMemTooltip: (
    ownGb: number,
    capGb: number,
    poolUsedGb: number | null,
    poolMaxGb: number | null,
  ) => string;
  meCopyCommandLabel: string;
  meCopiedCommandNotice: string;
  meInboxActiveTab: string;
  meInboxAllTab: string;
  meInboxAllCaughtUp: string;
  meInboxShowMore: (count: number) => string;
  meInboxShowFewer: string;
  meQuickAccessTitle: string;
  meQuickAccessSubtitle: string;
  meWechatTitle: string;
  meWechatDisabled: string;
  meWechatUnbound: string;
  meWechatPending: string;
  meWechatBound: string;
  meWechatSingleSlotWarning: string;
  meWechatPairBtn: string;
  meWechatRefreshBtn: string;
  meWechatUnbindBtn: string;
  meWechatScanHint: string;
  meWechatBoundHint: string;
  meWechatExpired: string;
  meWechatDisabledHint: string;
  meWechatCopyLinkBtn: string;
  meTokensTitle: string;
  meTokensTooltip: string;
  meTokensActiveSummary: (count: number) => string;
  meTokensManage: string;
  meTokensDone: string;
  meTokensCurrentShort: string;
  meTokensRevokedGroup: (count: number) => string;
  meTokensCreateShort: string;
  meMcpCardHeadline: string;
  meMcpCardBody: string;
  meCancelShort: string;
  meConfirmShort: string;
  meEtaPrefix: string;
  meHistorySelfMetricsTooltip: string;
  meHistoryInteractiveBadge: string;
  meHistoryOverReqTooltip: (
    requested: string,
    elapsed: string,
    fillPct: string,
  ) => string;
  meHistoryVramTooltip: (
    usedGb: number,
    totalGb: number,
    pct: number | null,
  ) => string;
  meHistoryCpuTooltip: (
    effectiveCores: number | null,
    allocatedCpus: number,
    maxRssGb: number | null,
  ) => string;
  meHistoryScrollCountHint: (total: number) => string;

  // Admin Usage Overview & Workspace
  adminUsageTitle: string;
  adminUsageScopeTooltip: string;
  adminUsageWorkloadAll: string;
  adminUsageWorkloadGpu: string;
  adminUsageWorkloadCpu: string;
  adminUsageFilterAria: string;
  adminUsageWindowAria: string;
  adminUsagePartialOutage: (nodeIds: string[]) => string;
  adminUsageSearchPlaceholder: (count: number) => string;
  adminUsageNoUsers: string;
  adminUsageNoMatches: string;
  adminUsageNoJobs: string;
  adminUsageLoading: string;
  adminUsageLoadingJobs: string;
  adminUsageLoadError: string;
  adminUsageJobsCount: (count: number) => string;
  adminUsageGpuHoursUnit: string;
  adminUsageCoreHoursUnit: string;
  adminUsageRowGpuLabel: string;
  adminUsageRowOverReqLabel: string;
  adminUsageGradeAttention: string;
  adminUsageGradeWatch: string;
  adminUsageGradeHealthy: string;
  adminUsageGradeLowSample: string;
  adminUsageGradeHealthyTip: (gpuPct: number, overReqPct: number) => string;
  adminUsageReasonInsufficient: (minJobs: number) => string;
  adminUsageReasonLowGpu: (watchPct: number) => string;
  adminUsageReasonWatchGpu: (watchPct: number, healthyPct: number) => string;
  adminUsageReasonHighOverReq: (watchPct: number) => string;
  adminUsageReasonWatchOverReq: (healthyPct: number, watchPct: number) => string;
  adminUsageMetricGpuUtil: string;
  adminUsageMetricGpuUtilShort: string;
  adminUsageMetricGpuUtilTip: string;
  adminUsageMetricGpuActive: string;
  adminUsageMetricGpuActiveShort: string;
  adminUsageMetricGpuActiveTip: string;
  adminUsageMetricVram: string;
  adminUsageMetricVramSub: string;
  adminUsageMetricVramTip: string;
  adminUsageMetricCpuUtil: string;
  adminUsageMetricCpuUtilShort: string;
  adminUsageMetricCpuUtilTip: string;
  adminUsageMetricWalltime: string;
  adminUsageMetricWalltimeShort: string;
  adminUsageMetricWalltimeSub: (completed: number) => string;
  adminUsageMetricWalltimeTip: string;
  adminUsageMetricOverReq: string;
  adminUsageMetricOverReqShort: string;
  adminUsageMetricOverReqTip: (minHours: number, maxFillPct: number) => string;
  adminUsageJobCpuRssLabel: string;
  adminUsageCpuOnlySpec: (cpus: number) => string;
  adminUsageJobStateRunning: string;
  adminUsageJobStateCompleted: string;
  adminUsageJobStateCancelled: string;
  adminUsageJobStateTimeout: string;
  adminUsageJobStateFailed: string;
  adminUsageJobOverReqBadge: string;
  adminUsageJobOverReqTip: (
    requested: string,
    elapsed: string,
    fillPct: string,
    minHours: number,
    maxFillPct: number,
  ) => string;
  adminUsageNullGpuTip: string;
  adminUsageNullCpuRunningTip: string;
  adminUsageNullCpuTip: string;
  adminWorkspaceTitle: string;
  adminWorkspaceRefresh: string;
  adminWorkspacePendingTitle: string;
  adminWorkspacePendingEmpty: string;
  adminWorkspaceHistoryTitle: string;
  adminWorkspaceHistoryEmpty: string;
  adminWorkspaceLeaseKind: string;
  adminWorkspaceLeaseExtKind: string;
  adminWorkspaceLeaseRequestVerb: string;
  adminWorkspaceLeaseExtendVerb: string;
  adminWorkspaceCpuOnlyCores: (cpus: number | null) => string;
  adminWorkspaceNodesTitle: string;
  adminWorkspaceNodesCount: (count: number) => string;
  adminWorkspaceAuditTitle: string;
  adminWorkspaceAuditEmpty: string;
  adminNodeRunningShowMore: (count: number) => string;
  adminNodeRunningShowFewer: string;
  adminNodeDrainConfirmBtn: string;
  adminNodeDrainEtaShort: (formatted: string) => string;
  adminNodeIdleShort: string;
  adminMaintBtn: string;
  adminMaintDisabledOnePerNodeTip: string;
  adminMaintScheduleTip: string;
  adminMaintActiveLabel: string;
  adminMaintUpcomingLabel: string;
  adminMaintExternalBadge: string;
  adminMaintExternalTip: (reservationName: string) => string;
  adminMaintCancelBtn: string;
  adminMaintModalTitle: string;
  adminMaintModalDesc: string;
  adminMaintSuggestedDrainPrefix: string;
  adminMaintSuggestedIdleHint: string;
  adminMaintUsePostDrainBtn: string;
  adminMaintStartLabel: string;
  adminMaintPresetTonight: string;
  adminMaintPresetEarlyMorning: string;
  adminMaintDurationLabel: string;
  adminMaintDurationUnitMin: string;
  adminMaintCustomMinutesAria: string;
  adminMaintReasonLabel: string;
  adminMaintReasonPlaceholder: string;
  adminMaintPreviewLabel: string;
  adminMaintSubmitBtn: string;
  adminMaintErrStartInvalid: string;
  adminMaintErrStartPast: string;
  adminMaintErrDurationRange: string;
  adminMaintErrReasonRequired: string;
  adminMaintCreatedNotice: (nodeId: string, reservationName: string) => string;
  adminMaintCancelTitle: string;
  adminMaintCancelWarning: (nodeId: string) => string;
  adminMaintCancelKeepBtn: string;
  adminMaintCancelConfirmBtn: string;
  adminMaintDeletedNotice: (nodeId: string, reservationName: string) => string;

  // Loading & errors
  loadingFleet: string;
  backendErrorTitle: string;
  retry: string;
  nodeNotFound: (nodeId: string) => string;
}

const en: Dictionary = {
  locale: "en",
  appName: "LabRack",
  navOverview: "Overview",
  navMe: "Me",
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
  githubRepoLabel: "GitHub Repository",
  themeLight: "Light",
  themeDark: "Dark",

  onboardingBadge: (s) => `${s}s Quick Start`,
  onboardingTitle: "Get started in 3 steps",
  onboardingDismiss: "Dismiss",
  onboardingStepsZh: [],
  onboardingPairInlinePlaceholder: "8-char code",
  onboardingPairInlineSubmit: "Pair",

  kpiOnlineNodes: "Online Nodes",
  kpiOfflineBadge: (n) => `${n} offline`,
  kpiOnlineOffline: "Online Nodes",
  kpiFreeTotalGpus: "Free / Total GPUs",
  kpiRunning: "Running",
  kpiExclusiveReserved: "Exclusive Reserved",

  freeGpusOnly: "Free GPUs only",
  noWorkstationsConfigured: "No workstations are registered in this fleet yet.",
  noNodesMatchFilter: "No workstations currently have free GPUs.",
  showAllWorkstations: "Show all workstations",
  colGpuOwnerState: "GPU / Owner & State",
  colVramCompute: "VRAM · GPU-Util",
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
  startsAt: "Starts",
  liveGpusTitle: "Live GPUs",
  hostResourcesTitle: "CPU & Memory",
  hostCpuOwnershipTitle: "CPU Core Ownership",
  hostMemAllocationTitle: "Memory Allocation",
  hostAllocatedCoresSimple: (alloc, allocatable, free) =>
    `${alloc} / ${allocatable} cores used · ${free} free`,
  hostOsReservedTooltip: (cores, memGb, unpinned) =>
    unpinned
      ? `${cores} cores & ${Math.round(memGb)} GB reserved for OS / SSH (unpinned core IDs).`
      : `${cores} cores & ${Math.round(memGb)} GB reserved for OS / SSH.`,
  hostSharedPoolReadout: (liveGb, maxGb) =>
    liveGb !== null
      ? `${liveGb.toFixed(1)} / ${Math.round(maxGb)} GB`
      : `— / ${Math.round(maxGb)} GB`,
  hostSharedPoolSoftLimitTooltip: (maxGb, highGb, hostObservedGb) => {
    const base =
      highGb !== null
        ? `GPU jobs share ${Math.round(maxGb)} GB of host RAM. Above the ${Math.round(highGb)} GB soft limit, the system applies gentle pressure to reclaim idle memory and keep jobs stable.`
        : `GPU jobs share ${Math.round(maxGb)} GB of host RAM.`;
    return hostObservedGb !== null
      ? `${base} Host total observed: ${hostObservedGb.toFixed(1)} GB.`
      : base;
  },
  hostAllocatedCoresSummary: (alloc, allocatable, free, osRes) =>
    osRes > 0
      ? `${alloc} / ${allocatable} cores used · ${free} free (+ ${osRes} OS)`
      : `${alloc} / ${allocatable} cores used · ${free} free`,
  hostAllocatedMemSummary: (allocGb, allocatableGb, freeGb, osResGb) =>
    osResGb > 0
      ? `Allocated ${allocGb} / ${allocatableGb} GB · ${freeGb} GB free (+ ${osResGb} GB OS)`
      : `Allocated ${allocGb} / ${allocatableGb} GB · ${freeGb} GB free`,
  hostSharedPoolTitle: "Shared Host RAM Pool",
  hostSharedPoolSummary: (liveGb, _highGb, maxGb) =>
    liveGb !== null
      ? `${liveGb.toFixed(1)} / ${Math.round(maxGb)} GB`
      : `— / ${Math.round(maxGb)} GB`,
  hostSharedPoolUnavailable: "Shared RAM pool telemetry unavailable",
  hostSharedPoolStale: "Shared RAM pool telemetry stale",
  hostSharedPoolOtherLabel: "Other",
  hostSharedPoolThrottleMarker: (highGb) =>
    `Soft shared RAM limit: ${Math.round(highGb)} GB`,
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
    return `CPU-only jobs can use up to ${caps} combined so GPU training keeps full host headroom; GPU jobs can use all ${allocCpus} cores / ${Math.round(allocMemGb)} GB.`;
  },
  hostObservedMemLabel: (gb) =>
    gb !== null ? `Host observed: ${gb.toFixed(1)} GB` : "Host observed: — (unavailable)",
  hostOsReservedLabel: "OS / SSH",
  hostOsReservedUnpinnedNote: (count) =>
    `${count} cores reserved for OS / SSH (unpinned core IDs)`,
  hostFreeLabel: "Free",
  hostNoActiveJobs: "No active jobs on this workstation.",
  hostPendingCoreAffinity: (jobId, cores) =>
    `#${jobId} (${cores} cores): core affinity mapping pending from Slurm`,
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
  legendMaintenance: "Maintenance",
  legendExternal: "External",
  timelineNow: "Now",
  timelineEmpty: "All GPUs are currently free across this window.",
  timelineUnscheduledTitle: "Unscheduled",
  timelineOffScreenTitle: "Not on timeline",
  maintActiveBadge: "Maintenance Active",
  maintScheduledBadge: "Scheduled Maintenance",
  maintStartsIn: (dur) => `Starts in ${dur}`,
  maintTimeLeft: (dur) => `${dur} left`,
  maintInShort: (dur) => `Maint in ${dur}`,
  maintPillLabel: (dt) => `Maint ${dt}`,
  maintImpactTitle: "Scheduling impact",
  maintImpactActive:
    "Node is in maintenance; normal jobs pause and resume automatically after.",
  maintImpactRunningSafe: "Running jobs are not interrupted",
  maintImpactShortBackfill: (dur) =>
    `Short jobs (≤ ${dur}) still backfill before maintenance`,
  maintImpactLongDeferred:
    "Longer jobs crossing the window start automatically after",
  maintBlockedZoneTitle: "Maintenance Blocked Zone (MAINT)",
  maintTimelineHint: (dt, dur) =>
    `Due to the ${dt} maintenance window, queued jobs longer than ${dur} will start after maintenance.`,
  maintTimelineActiveHint: (dt) =>
    `Node is currently in maintenance until ${dt}; queued jobs will resume automatically after.`,
  sparklineCaption: (n) => `Last ${n} poll${n === 1 ? "" : "s"}`,
  sparklineUnavailable: "Live trend unavailable",
  vramLabel: "VRAM",
  computeLabel: "GPU-Util",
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
  launchQuotaHeading: "Default per-GPU quota",
  launchQuotaPerGpu: (cpus, mem) => `${cpus} vCPU · ${mem} GB RAM per GPU`,
  launchQuotaCpuOnlyHeading: "CPU-only pool defaults",
  launchQuotaPerCpu: (memPerCpu, partition) =>
    `${memPerCpu} GB RAM per CPU · routes to "${partition}" pool`,
  launchQuotaCpuOnlyCap: (maxCpus, maxMemGb, maxWallLabel) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} cores` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return caps
      ? `CPU-only pool limit: ${caps} max · walltime up to ${maxWallLabel}`
      : `CPU-only pool walltime limit: up to ${maxWallLabel}`;
  },
  launchQuotaSelected: (gpus, cpus, mem) =>
    `${gpus} GPU${gpus > 1 ? "s" : ""} → ${cpus} vCPU · ${mem} GB RAM`,
  launchQuotaSelectedCpuOnly: (cpus, mem, partition) =>
    `CPU-only (${partition}) → ${cpus} vCPU · ${mem} GB RAM`,
  launchCustomizeQuotas: "Customize CPU / RAM",
  launchHideQuotas: "Use default CPU / RAM",
  launchCpuCoresOptional: "CPU Cores",
  launchHostRamOptional: "Host RAM (GB)",
  launchSharedRamNotice:
    "GPU jobs on this workstation share host RAM (no per-job RAM request needed).",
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
  launchRequiredCue: "Required",
  launchApprovalTag: "Approval",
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

  drawerObservedTitle: "Observed Usage",
  drawerObservedNote: "Live snapshot of current device usage.",
  drawerReservedTitle: "Resource Reservations",
  drawerEnforceableTitle: "Resource Limits",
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
  drawerSwapUsedLabel: "Swap Used",
  drawerObservedMemUnavailable: "— (unavailable)",
  drawerPartitionLabel: "Partition",
  drawerCpuOnlyBadge: "CPU-only",
  drawerSubmitOnNodeCta: "Submit job on this workstation",
  drawerSampledAt: "Sampled",
  drawerMemCtrl: "Mem Ctrl",
  drawerNoActiveReservation: "No active scheduled job on this GPU.",
  drawerNotEnforcedYet: "Applied automatically once the job starts.",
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
  actionWalltimeExtension: "Request extra time",
  badgeYieldedRequeued: "Yielded & re-queued",
  actionPriority: "Priority / Walltime",
  actionPriorityPendingOpt: "Priority QOS",
  extensionTitle: "Request extra time",
  extensionUnit: "Time unit",
  extensionCustom: "Custom",
  extensionNoLimit: "This job has no known finite time limit to extend.",
  durationSuffixes: ["d", "h", "m"],
  drawerPriorityFormTitle: "Request Priority QOS or Extended Walltime",
  extensionUnits: (amount) => amount === 1
    ? { h: "hour", d: "day", m: "minute" }
    : { h: "hours", d: "days", m: "minutes" },
  extensionDeadline: "Deadline if approved",
  extensionTotal: "Total if approved",
  extensionNote: "Note",
  extensionOptional: "Optional",
  extensionCancel: "Cancel",
  extensionInvalid: "Enter at least one whole minute, e.g. 1h30m.",
  extensionMax: (value) => `You can add up to ${value}.`,
  extensionUnavailable: "This job is already at its time limit cap.",
  extensionChanged: "The time limit changed. Review the updated preview and submit again.",
  extensionPending: (value, total) => `+${value} requested (total ${total}). The current limit applies until approval.`,
  extensionApplied: (value, target) => `+${value} applied (new limit: ${target}).`,
  drawerWalltimeError: "Enter a whole number of at least 1 minute.",
  actionCancel: "Cancel Job",
  actionReleaseEarly: "Release Early",
  drawerRequestedQosLabel: "Request type",
  drawerRequestedWalltimeLabel: "Requested Walltime (minutes, optional)",
  drawerRequestReasonPlaceholder: "Reason (e.g. paper deadline or >72h run)…",
  drawerSubmitRequest: "Submit Request",
  drawerSubmitting: "Submitting…",
  drawerCancelAction: "Keep",
  drawerConfirmAction: "Confirm",
  drawerConfirmCancelJob: "Confirm cancelling this job?",
  drawerOnlyOwnerNote: "Actions unlock for your own jobs.",
  drawerSwapNotTransferable:
    "Step Back and Peer Swap apply to queued batch jobs (normal, long, priority); interactive leases cannot swap.",
  drawerActionWorking: "Working…",
  drawerRawSlurmTitle: "Raw Slurm Diagnostics",
  drawerLoadingDiagnostics: "Loading diagnostics…",
  drawerNoRawDiagnostics: "No raw Slurm job diagnostics for this slot.",
  drawerNextStep: "Next step",
  drawerQueueRank: (rank) => `Queue #${rank}`,
  drawerEstimatedStart: "Estimated start",
  drawerNotEstimated: "Not yet scheduled (EST_START N/A)",
  drawerElapsedWalltime: "Elapsed / Walltime",
  drawerNonPreemptive: "Non-preemptive (active jobs finish naturally)",
  drawerWholeNodeScope: "Whole workstation",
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
  pairingModalSubtitle:
    "Run `lab auth web` on any workstation and paste the 8-character code below.",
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
  mcpGuideTitle: "Connect AI Agent (MCP)",
  mcpGuideSummary:
    "Run this command on a lab node to mint an isolated MCP credential and print copy-paste configs for Codex, Cursor, Claude Code, Antigravity, etc.",
  mcpGuideRevokeHint:
    "Agent tokens appear in the list below for one-click revocation, or run `lab mcp revoke` on the node.",
  adminPlaceholderTitle: "Admin Workspace",
  adminPlaceholderDesc:
    "Interactive Lease approvals, priority requests, drain controls, and immutable audit logs appear here.",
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
    "Peer Queue Swaps, Walltime reminders, gentle idle nudges, and Interactive Lease decisions will appear here once paired.",
  swapAgree: "Agree",
  swapNotNow: "Not now",
  swapComparisonYours: "Your / Target Job",
  swapComparisonRequester: "Requester",
  swapComparisonReason: "Reason",
  swapComparisonNote: "Note",

  meFilterAll: "All",
  meFilterRunning: (n) => `Run (${n})`,
  meFilterQueued: (n) => `Queue (${n})`,
  meQueuedHeading: (n) => `Queued (${n})`,
  meShowMoreRunning: (n) => `Show ${n} more running`,
  meShowFewerRunning: "Show fewer running",
  meShowMoreQueued: (n) => `Show ${n} more queued`,
  meShowFewerQueued: "Show fewer queued",
  meHistoryTemplatesTab: (n) => `Templates (${n})`,
  meHistoryCompletedTab: (n) => `Completed (${n})`,
  meHistorySearchPlaceholder: "Filter by command, script, or node…",
  meHistoryNoMatches: "No matching history entries",
  meHistoryShowMore: (n) => `Show ${n} more`,
  meHistoryShowFewer: "Show fewer",
  meTaskMemLabel: "Task",
  meSharedPoolLabel: "Pool",
  meMemCapLabel: "Cap",
  meCpuMemTooltip: (ownGb, capGb, poolUsedGb, poolMaxGb) =>
    poolUsedGb !== null && poolMaxGb !== null
      ? `Blue: this job's live memory (${ownGb.toFixed(1)} GB of ${Math.round(capGb)} GB cap). Gray: rest of shared pool (${poolUsedGb.toFixed(1)} / ${Math.round(poolMaxGb)} GB total).`
      : `This job's live memory (${ownGb.toFixed(1)} GB of ${Math.round(capGb)} GB cap).`,
  meCopyCommandLabel: "Copy command",
  meCopiedCommandNotice: "Command copied",
  meInboxActiveTab: "Active",
  meInboxAllTab: "All",
  meInboxAllCaughtUp: "All caught up",
  meInboxShowMore: (n) => `Show ${n} more messages`,
  meInboxShowFewer: "Show fewer messages",
  meQuickAccessTitle: "Quick Access",
  meQuickAccessSubtitle: "Reach LabRack from your AI Agent or WeChat",
  meWechatTitle: "Personal WeChat",
  meWechatDisabled: "Disabled",
  meWechatUnbound: "Not paired",
  meWechatPending: "Waiting for scan",
  meWechatBound: "Paired",
  meWechatSingleSlotWarning:
    "Personal WeChat supports only 1 ClawBot. Scanning here replaces any existing personal ClawBot — use Tokens (MCP) below instead.",
  meWechatPairBtn: "Pair with QR",
  meWechatRefreshBtn: "Refresh QR",
  meWechatUnbindBtn: "Unbind",
  meWechatScanHint:
    "Scan with personal WeChat and confirm on your phone. Auto-detects pairing.",
  meWechatBoundHint: "Message the bot anytime in WeChat to check GPUs",
  meWechatExpired: "QR expired — generate a new code to pair.",
  meWechatDisabledHint: "WeChat ClawBot is disabled on this Hub.",
  meWechatCopyLinkBtn: "Copy link",
  meTokensTitle: "Tokens",
  meTokensTooltip:
    "Keeps this browser signed in without passwords and authorizes CLI (lab) or AI Agents (MCP) to act on your behalf. Revoking takes effect immediately.",
  meTokensActiveSummary: (n) => `${n} active · Browser, CLI & Agent access`,
  meTokensManage: "Manage",
  meTokensDone: "Done",
  meTokensCurrentShort: "Current",
  meTokensRevokedGroup: (n) => `Revoked (${n})`,
  meTokensCreateShort: "Create",
  meMcpCardHeadline: "Want your AI Agent to check GPUs or submit jobs?",
  meMcpCardBody:
    "Run this once on any workstation to generate ready-to-paste MCP configs.",
  meCancelShort: "Cancel",
  meConfirmShort: "Confirm",
  meEtaPrefix: "ETA",
  meHistorySelfMetricsTooltip:
    "Click any completed job card to inspect your private resource efficiency metrics; interactive sessions are never flagged.",
  meHistoryInteractiveBadge: "Interactive",
  meHistoryOverReqTooltip: (requested, elapsed, fillPct) =>
    `Requested ${requested}, ran ${elapsed} (${fillPct} used). Closer walltime estimates help Slurm backfill your jobs sooner. Visible only to you.`,
  meHistoryVramTooltip: (usedGb, totalGb, pct) =>
    `Mean VRAM ${usedGb.toFixed(1)} / ${Math.round(totalGb)} GB${pct !== null ? ` (${Math.round(pct)}% of card)` : ""}`,
  meHistoryCpuTooltip: (effectiveCores, allocatedCpus, maxRssGb) => {
    const cores =
      effectiveCores !== null
        ? `${effectiveCores.toFixed(1)}/${allocatedCpus}`
        : `—/${allocatedCpus}`;
    const rss = maxRssGb !== null ? `${maxRssGb.toFixed(1)} GB` : "—";
    return `Effective ${cores} cores · Peak RSS ${rss}`;
  },
  meHistoryScrollCountHint: (total) => `${total} total (scrollable)`,

  adminUsageTitle: "Usage Overview",
  adminUsageScopeTooltip:
    "Batch sbatch jobs (≥ 1m) only; excludes Interactive Leases and srun/salloc. Read-only indicator — never auto-kills jobs.",
  adminUsageWorkloadAll: "All",
  adminUsageWorkloadGpu: "GPU",
  adminUsageWorkloadCpu: "CPU-only",
  adminUsageFilterAria: "Workload filter",
  adminUsageWindowAria: "Observation window",
  adminUsagePartialOutage: (nodeIds) =>
    `Partial data (${nodeIds.join(", ")} unreachable)`,
  adminUsageSearchPlaceholder: (count) => `Filter ${count} users…`,
  adminUsageNoUsers: "No qualifying batch jobs in this window.",
  adminUsageNoMatches: "No matching users.",
  adminUsageNoJobs: "No matching batch jobs for this user.",
  adminUsageLoading: "Loading usage overview…",
  adminUsageLoadingJobs: "Loading user jobs…",
  adminUsageLoadError: "Failed to load usage overview",
  adminUsageJobsCount: (count) => (count === 1 ? "1 job" : `${count} jobs`),
  adminUsageGpuHoursUnit: "GPU-h",
  adminUsageCoreHoursUnit: "Core-h",
  adminUsageRowGpuLabel: "GPU",
  adminUsageRowOverReqLabel: "Over",
  adminUsageGradeAttention: "Attention",
  adminUsageGradeWatch: "Watch",
  adminUsageGradeHealthy: "Healthy",
  adminUsageGradeLowSample: "Low sample",
  adminUsageGradeHealthyTip: (gpuPct, overReqPct) =>
    `Avg GPU utilization ≥ ${Math.round(gpuPct)}% and over-request rate < ${Math.round(overReqPct)}%`,
  adminUsageReasonInsufficient: (minJobs) =>
    `Fewer than ${minJobs} qualifying batch jobs in window`,
  adminUsageReasonLowGpu: (watchPct) =>
    `Avg GPU utilization < ${Math.round(watchPct)}%`,
  adminUsageReasonWatchGpu: (watchPct, healthyPct) =>
    `Avg GPU utilization ${Math.round(watchPct)}%–${Math.round(healthyPct)}%`,
  adminUsageReasonHighOverReq: (watchPct) =>
    `Over-request rate ≥ ${Math.round(watchPct)}%`,
  adminUsageReasonWatchOverReq: (healthyPct, watchPct) =>
    `Over-request rate ${Math.round(healthyPct)}%–${Math.round(watchPct)}%`,
  adminUsageMetricGpuUtil: "GPU Util",
  adminUsageMetricGpuUtilShort: "GPU Util",
  adminUsageMetricGpuUtilTip:
    "Mean NVML GPU compute utilization across sampled batch jobs; sub-caption shows sampled/total GPU jobs.",
  adminUsageMetricGpuActive: "GPU Active",
  adminUsageMetricGpuActiveShort: "GPU Active",
  adminUsageMetricGpuActiveTip:
    "Share of samples showing useful GPU activity (compute >10%, mem_ctrl >10%, or power >30% TDP).",
  adminUsageMetricVram: "Avg VRAM",
  adminUsageMetricVramSub: "of VRAM",
  adminUsageMetricVramTip:
    "Mean VRAM usage normalized to card capacity across 24G / 48G / 86G GPUs; job cards show concrete GB.",
  adminUsageMetricCpuUtil: "CPU Util",
  adminUsageMetricCpuUtilShort: "CPU Util",
  adminUsageMetricCpuUtilTip:
    "TotalCPU divided by AllocCPUS × Elapsed across all GPU and CPU-only batch jobs.",
  adminUsageMetricWalltime: "Walltime Used",
  adminUsageMetricWalltimeShort: "Walltime",
  adminUsageMetricWalltimeSub: (completed) => `${completed} done`,
  adminUsageMetricWalltimeTip:
    "Median Elapsed / Timelimit across completed batch jobs (≥ 1m).",
  adminUsageMetricOverReq: "Over-Requested",
  adminUsageMetricOverReqShort: "Over-Req",
  adminUsageMetricOverReqTip: (minHours, maxFillPct) =>
    `Share of completed jobs with Timelimit ≥ ${Math.round(minHours)}h and Elapsed/Timelimit < ${Math.round(maxFillPct)}%, which blocks Slurm backfill.`,
  adminUsageJobCpuRssLabel: "CPU / RSS",
  adminUsageCpuOnlySpec: (cpus) => `${cpus}c CPU`,
  adminUsageJobStateRunning: "Running",
  adminUsageJobStateCompleted: "Completed",
  adminUsageJobStateCancelled: "Cancelled",
  adminUsageJobStateTimeout: "Timeout",
  adminUsageJobStateFailed: "Failed",
  adminUsageJobOverReqBadge: "Over-requested",
  adminUsageJobOverReqTip: (requested, elapsed, fillPct, minHours, maxFillPct) =>
    `Requested ${requested}, ran ${elapsed} (${fillPct}) — meets ≥ ${Math.round(minHours)}h and < ${Math.round(maxFillPct)}% over-request threshold.`,
  adminUsageNullGpuTip:
    "CPU-only job or pre-rollout run without GPU metric samples.",
  adminUsageNullCpuRunningTip:
    "Job is still running; CPU and MaxRSS settle upon completion.",
  adminUsageNullCpuTip: "No CPU/RSS accounting reported by Slurm.",
  adminWorkspaceTitle: "Admin Workspace",
  adminWorkspaceRefresh: "Refresh",
  adminWorkspacePendingTitle: "Pending Approvals",
  adminWorkspacePendingEmpty: "No pending approval requests.",
  adminWorkspaceHistoryTitle: "Approval History",
  adminWorkspaceHistoryEmpty: "No resolved approval history yet.",
  adminWorkspaceLeaseKind: "Interactive Lease",
  adminWorkspaceLeaseExtKind: "Lease Extension",
  adminWorkspaceLeaseRequestVerb: "requested",
  adminWorkspaceLeaseExtendVerb: "extended",
  adminWorkspaceCpuOnlyCores: (cpus) =>
    cpus ? `CPU-only (${cpus}c)` : "CPU-only",
  adminWorkspaceNodesTitle: "Node Controls",
  adminWorkspaceNodesCount: (count) =>
    count === 1 ? "1 node" : `${count} nodes`,
  adminWorkspaceAuditTitle: "Immutable Audit Log",
  adminWorkspaceAuditEmpty: "No audit events recorded yet.",
  adminNodeRunningShowMore: (count) =>
    count === 1 ? "Show 1 more running job" : `Show ${count} more running jobs`,
  adminNodeRunningShowFewer: "Show fewer running jobs",
  adminNodeDrainConfirmBtn: "Confirm Drain",
  adminNodeDrainEtaShort: (formatted) => `Drain ~${formatted}`,
  adminNodeIdleShort: "Idle",
  adminMaintBtn: "Schedule Maintenance",
  adminMaintDisabledOnePerNodeTip:
    "At most 1 LabRack maintenance window per node. Cancel the existing window first.",
  adminMaintScheduleTip:
    "Schedule a future Slurm MAINT window without interrupting running jobs.",
  adminMaintActiveLabel: "In Maintenance",
  adminMaintUpcomingLabel: "Scheduled MAINT",
  adminMaintExternalBadge: "External",
  adminMaintExternalTip: (name) =>
    `External non-LabRack Slurm reservation (${name}). Read-only here.`,
  adminMaintCancelBtn: "Cancel",
  adminMaintModalTitle: "Schedule Maintenance",
  adminMaintModalDesc:
    "Creates a native Slurm MAINT reservation: short jobs finishing before start still run, active jobs are untouched, and overlapping jobs wait until maintenance ends.",
  adminMaintSuggestedDrainPrefix: "Running jobs clear around: ",
  adminMaintSuggestedIdleHint:
    "Node is currently idle — any future start time works.",
  adminMaintUsePostDrainBtn: "Use post-drain time",
  adminMaintStartLabel: "Start time (local)",
  adminMaintPresetTonight: "Tonight 22:00",
  adminMaintPresetEarlyMorning: "01:00 AM",
  adminMaintDurationLabel: "Duration (15m – 7d)",
  adminMaintDurationUnitMin: "min",
  adminMaintCustomMinutesAria: "Custom duration in minutes",
  adminMaintReasonLabel: "Reason (logged to audit trail)",
  adminMaintReasonPlaceholder:
    "e.g. C1/C2 Slurm cutover or NVIDIA driver update",
  adminMaintPreviewLabel: "Window preview",
  adminMaintSubmitBtn: "Schedule Maintenance",
  adminMaintErrStartInvalid: "Choose a valid start time.",
  adminMaintErrStartPast: "Start time must be strictly in the future.",
  adminMaintErrDurationRange:
    "Duration must be between 15 minutes and 7 days (10,080m).",
  adminMaintErrReasonRequired:
    "Enter a single-line maintenance reason (1–200 characters).",
  adminMaintCreatedNotice: (nodeId, name) =>
    `Scheduled maintenance window ${name} on ${nodeId}.`,
  adminMaintCancelTitle: "Cancel Maintenance Window",
  adminMaintCancelWarning: (nodeId) =>
    `Delete this Slurm maintenance reservation on ${nodeId}? Jobs spanning this window will be schedulable immediately and the action is audited.`,
  adminMaintCancelKeepBtn: "Keep Window",
  adminMaintCancelConfirmBtn: "Cancel Maintenance",
  adminMaintDeletedNotice: (nodeId, name) =>
    `Cancelled maintenance window ${name} on ${nodeId}.`,

  loadingFleet: "Loading workstations…",
  backendErrorTitle: "Unable to reach Lab GPU helper",
  retry: "Retry",
  nodeNotFound: (id) => `Workstation "${id}" was not found.`,
};

const zh: Dictionary = {
  locale: "zh",
  appName: "LabRack",
  navOverview: "资源总览",
  navMe: "我的",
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
  githubRepoLabel: "GitHub 仓库",
  themeLight: "浅色",
  themeDark: "深色",

  onboardingBadge: (s) => `${s} 秒上手`,
  onboardingTitle: "三步开始使用实验室工作站",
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
  onboardingPairInlinePlaceholder: "输入 8 位配对码",
  onboardingPairInlineSubmit: "配对",

  kpiOnlineNodes: "在线节点",
  kpiOfflineBadge: (n) => `${n} 离线`,
  kpiOnlineOffline: "在线节点",
  kpiFreeTotalGpus: "空闲 / 总 GPU",
  kpiRunning: "运行中",
  kpiExclusiveReserved: "独占预留",

  freeGpusOnly: "仅看有空闲 GPU",
  noWorkstationsConfigured: "当前集群尚未配置任何工作站。",
  noNodesMatchFilter: "当前没有包含空闲 GPU 的工作站。",
  showAllWorkstations: "显示全部工作站",
  colGpuOwnerState: "设备 / 归属与状态",
  colVramCompute: "显存 · 利用率",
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
  stateBatch: "训练中",
  stateDev: "交互调试",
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
  startsAt: "开始于",
  liveGpusTitle: "实时 GPU 状态",
  hostResourcesTitle: "CPU 与内存分配",
  hostCpuOwnershipTitle: "CPU 核心归属",
  hostMemAllocationTitle: "内存配额分段",
  hostAllocatedCoresSimple: (alloc, allocatable, free) =>
    `${alloc} / ${allocatable} 核已用 · ${free} 核空闲`,
  hostOsReservedTooltip: (cores, memGb, unpinned) =>
    unpinned
      ? `为系统与 SSH 预留 ${cores} 核与 ${Math.round(memGb)} GB 内存（未绑定固定核号）。`
      : `为系统与 SSH 预留 ${cores} 核与 ${Math.round(memGb)} GB 内存。`,
  hostSharedPoolReadout: (liveGb, maxGb) =>
    liveGb !== null
      ? `${liveGb.toFixed(1)} / ${Math.round(maxGb)} GB`
      : `— / ${Math.round(maxGb)} GB`,
  hostSharedPoolSoftLimitTooltip: (maxGb, highGb, hostObservedGb) => {
    const base =
      highGb !== null
        ? `所有 GPU 任务共享 ${Math.round(maxGb)} GB 主机内存。软共享上限为 ${Math.round(highGb)} GB，超过上限时系统会温和施加压力促使进程回收闲置内存，保持运行稳定。`
        : `所有 GPU 任务共享 ${Math.round(maxGb)} GB 主机内存。`;
    return hostObservedGb !== null
      ? `${base} 当前主机总实测内存：${hostObservedGb.toFixed(1)} GB。`
      : base;
  },
  hostAllocatedCoresSummary: (alloc, allocatable, free, osRes) =>
    osRes > 0
      ? `${alloc} / ${allocatable} 核已用 · ${free} 核空闲（+${osRes} 核 OS 预留）`
      : `${alloc} / ${allocatable} 核已用 · ${free} 核空闲`,
  hostAllocatedMemSummary: (allocGb, allocatableGb, freeGb, osResGb) =>
    osResGb > 0
      ? `已分配 ${allocGb} / ${allocatableGb} GB · 空闲 ${freeGb} GB（+${osResGb} GB OS 预留）`
      : `已分配 ${allocGb} / ${allocatableGb} GB · 空闲 ${freeGb} GB`,
  hostSharedPoolTitle: "共享主机内存池",
  hostSharedPoolSummary: (liveGb, _highGb, maxGb) =>
    liveGb !== null
      ? `${liveGb.toFixed(1)} / ${Math.round(maxGb)} GB`
      : `— / ${Math.round(maxGb)} GB`,
  hostSharedPoolUnavailable: "共享内存池遥测不可用",
  hostSharedPoolStale: "共享内存池遥测已过期",
  hostSharedPoolOtherLabel: "其他",
  hostSharedPoolThrottleMarker: (highGb) =>
    `软共享内存上限：${Math.round(highGb)} GB`,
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
    return `纯 CPU 任务合计最多使用 ${caps}，为 GPU 训练留出充足的系统余量；GPU 任务可使用全部 ${allocCpus} 核 / ${Math.round(allocMemGb)} GB。`;
  },
  hostObservedMemLabel: (gb) =>
    gb !== null ? `主机总实测：${gb.toFixed(1)} GB` : "主机总实测：—（暂不可读）",
  hostOsReservedLabel: "OS / SSH",
  hostOsReservedUnpinnedNote: (count) =>
    `${count} 核预留给 OS / SSH（未绑定固定核号）`,
  hostFreeLabel: "空闲",
  hostNoActiveJobs: "当前工作站没有运行中的任务。",
  hostPendingCoreAffinity: (jobId, cores) =>
    `#${jobId}（${cores} 核）：核心绑核映射等待 Slurm 上报`,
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
  legendMaintenance: "维护窗口",
  legendExternal: "外部占用",
  timelineNow: "现在",
  timelineEmpty: "该时间窗口内全部 GPU 均为空闲。",
  timelineUnscheduledTitle: "暂未排定时间",
  timelineOffScreenTitle: "未在时间轴上显示",
  maintActiveBadge: "维护进行中",
  maintScheduledBadge: "已预约维护",
  maintStartsIn: (dur) => `${dur} 后开始`,
  maintTimeLeft: (dur) => `剩余 ${dur}`,
  maintInShort: (dur) => `距维护 ${dur}`,
  maintPillLabel: (dt) => `维护 ${dt}`,
  maintImpactTitle: "对当前调度的影响",
  maintImpactActive: "节点处于维护窗口，普通作业暂停调度，结束后自动恢复。",
  maintImpactRunningSafe: "运行中的任务不会被打断",
  maintImpactShortBackfill: (dur) => `时限 ≤ ${dur} 的短作业仍可插空运行`,
  maintImpactLongDeferred: "跨越维护窗口的长作业将自动顺延至维护后启动",
  maintBlockedZoneTitle: "维护阻塞区 (MAINT)",
  maintTimelineHint: (dt, dur) =>
    `受 ${dt} 维护窗口约束，时限超出 ${dur} 的排队作业将在维护结束后自动启动。`,
  maintTimelineActiveHint: (dt) =>
    `节点正在维护中（预计 ${dt} 结束），排队作业将在维护结束后自动恢复。`,
  sparklineCaption: (n) => `近 ${n} 次采样`,
  sparklineUnavailable: "暂无实时趋势",
  vramLabel: "显存",
  computeLabel: "利用率",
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
  launchQuotaHeading: "每卡默认配额",
  launchQuotaPerGpu: (cpus, mem) => `每卡默认 ${cpus} vCPU · ${mem} GB 内存`,
  launchQuotaCpuOnlyHeading: "纯 CPU 池默认配额",
  launchQuotaPerCpu: (memPerCpu, partition) =>
    `每核默认 ${memPerCpu} GB 内存 · 自动路由至「${partition}」池`,
  launchQuotaCpuOnlyCap: (maxCpus, maxMemGb, maxWallLabel) => {
    const caps = [
      maxCpus !== null ? `${maxCpus} 核` : null,
      maxMemGb !== null ? `${Math.round(maxMemGb)} GB` : null,
    ]
      .filter(Boolean)
      .join(" / ");
    return caps
      ? `纯 CPU 池总上限：${caps} · 最长时长 ${maxWallLabel}`
      : `纯 CPU 池最长时长：${maxWallLabel}`;
  },
  launchQuotaSelected: (gpus, cpus, mem) =>
    `${gpus} 卡 → ${cpus} vCPU · ${mem} GB 内存`,
  launchQuotaSelectedCpuOnly: (cpus, mem, partition) =>
    `纯 CPU (${partition}) → ${cpus} vCPU · ${mem} GB 内存`,
  launchCustomizeQuotas: "自定义 CPU / 内存",
  launchHideQuotas: "使用默认 CPU / 内存",
  launchCpuCoresOptional: "CPU 核数",
  launchHostRamOptional: "主机内存 (GB)",
  launchSharedRamNotice:
    "此工作站的 GPU 作业共享主机内存（无需填写内存申请）。",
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
  launchWorkDirRequired: "请填写目标工作站上的工作目录路径。",
  launchScriptRequired:
    "网页直接提交需要填写目标工作站上已有的本地脚本路径。",
  launchSubmitFailed: "提交任务失败",
  launchChooseResources: "请选择 GPU 数量或纯 CPU，再选择时限。",
  launchRequiredCue: "请选择",
  launchApprovalTag: "需审批",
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

  drawerObservedTitle: "实时观测",
  drawerObservedNote: "当前实时读数，仅反映此刻使用情况。",
  drawerReservedTitle: "调度预留与归属",
  drawerEnforceableTitle: "资源配额上限",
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
  drawerSwapUsedLabel: "已用 Swap",
  drawerObservedMemUnavailable: "—（暂不可读）",
  drawerPartitionLabel: "分区",
  drawerCpuOnlyBadge: "纯 CPU",
  drawerSubmitOnNodeCta: "在此工作站提交任务",
  drawerSampledAt: "采样时间",
  drawerMemCtrl: "显存带宽",
  drawerNoActiveReservation: "当前该卡无运行中的调度任务。",
  drawerNotEnforcedYet: "任务开始运行后自动生效。",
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
  actionWalltimeExtension: "申请延期",
  badgeYieldedRequeued: "已让位顺延",
  actionPriority: "高优 / 延长时长",
  actionPriorityPendingOpt: "高优 QOS (Priority)",
  extensionTitle: "申请延长运行时间",
  extensionUnit: "时间单位",
  extensionCustom: "自定义",
  extensionNoLimit: "任务不限时或时限未知，无法延期。",
  durationSuffixes: [" 天", " 小时", " 分钟"],
  drawerPriorityFormTitle: "申请高优 QOS 或延长运行时间",
  extensionUnits: () => ({ h: "小时", d: "天", m: "分钟" }),
  extensionDeadline: "获批后截止时间",
  extensionTotal: "获批后总时长",
  extensionNote: "说明",
  extensionOptional: "选填",
  extensionCancel: "取消",
  extensionInvalid: "请填写至少 1 分钟的时长，精确到分钟，例如 1小时30分钟。",
  extensionMax: (value) => `最多还可延长 ${value}。`,
  extensionUnavailable: "已达到时长上限，无法继续延期。",
  extensionChanged: "任务时限已变化，请核对最新预览后重新提交。",
  extensionPending: (value, total) => `已申请延长 ${value}，获批后总时长为 ${total}。审批通过前仍按原时限运行。`,
  extensionApplied: (value, target) => `已延长 ${value}（新时限：${target}）。`,
  drawerWalltimeError: "请输入大于等于 1 的整数分钟数。",
  actionCancel: "取消任务",
  actionReleaseEarly: "提前释放",
  drawerRequestedQosLabel: "申请类型",
  drawerRequestedWalltimeLabel: "申请时长（分钟，可选）",
  drawerRequestReasonPlaceholder: "请填写原因（例如：论文截稿冲刺或长周期训练）…",
  drawerSubmitRequest: "提交申请",
  drawerSubmitting: "提交中…",
  drawerCancelAction: "保留",
  drawerConfirmAction: "确认",
  drawerConfirmCancelJob: "确认取消该任务？",
  drawerOnlyOwnerNote: "仅可操作本人名下的任务。",
  drawerSwapNotTransferable:
    "主动让位与队列换位适用于排队中批处理任务（normal / long / priority），交互式租期不可换位。",
  drawerActionWorking: "处理中…",
  drawerRawSlurmTitle: "原始 Slurm 诊断信息",
  drawerLoadingDiagnostics: "正在加载诊断信息…",
  drawerNoRawDiagnostics: "该卡槽暂无对应的 Slurm 任务诊断。",
  drawerNextStep: "建议操作",
  drawerQueueRank: (rank) => `队列第 ${rank} 位`,
  drawerEstimatedStart: "预计开始",
  drawerNotEstimated: "暂未排定预计时间 (EST_START N/A)",
  drawerElapsedWalltime: "已运行 / 上限",
  drawerNonPreemptive: "非抢占（运行中任务自然结束后进入）",
  drawerWholeNodeScope: "整机预留",
  drawerOwners: "协作成员",
  drawerReason: "用途说明",
  drawerAttentionExternal:
    "检测到非 Slurm 托管的外部进程。已自动排除调度，绝不自动强杀。",
  drawerAttentionLowCompute: "观测到持续低利用率。仅温和提醒，绝不自动强杀。",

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
  pairingModalSubtitle: "在任意工作站运行 `lab auth web`，将 8 位配对码填入下方即可。",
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
  mcpGuideTitle: "连接 AI Agent (MCP)",
  mcpGuideSummary:
    "在实验节点运行下方命令，即可签发独立隔离的 MCP 令牌并打印 Codex、Cursor、Claude Code、Antigravity 等通用配置。",
  mcpGuideRevokeHint:
    "签发后的 Agent 令牌会显示在下方列表中，可随时一键撤销，或在节点执行 `lab mcp revoke`。",
  adminPlaceholderTitle: "管理员工作台",
  adminPlaceholderDesc: "交互式租期审批、高优与延长时间审批、节点排水及不可变审计日志将展示于此。",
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
    "配对后，换位协商、到期提醒、温和低算力提示与交互式租期审批结果将汇总于此。",
  swapAgree: "同意换位",
  swapNotNow: "暂不换位",
  swapComparisonYours: "你的 / 目标任务",
  swapComparisonRequester: "请求方任务",
  swapComparisonReason: "原因",
  swapComparisonNote: "附言",

  meFilterAll: "全部",
  meFilterRunning: (n) => `运行 (${n})`,
  meFilterQueued: (n) => `排队 (${n})`,
  meQueuedHeading: (n) => `排队中 (${n})`,
  meShowMoreRunning: (n) => `展开其余 ${n} 个运行中任务`,
  meShowFewerRunning: "收起运行中任务",
  meShowMoreQueued: (n) => `展开其余 ${n} 个排队任务`,
  meShowFewerQueued: "收起排队列表",
  meHistoryTemplatesTab: (n) => `模板 (${n})`,
  meHistoryCompletedTab: (n) => `已完成 (${n})`,
  meHistorySearchPlaceholder: "按命令、脚本或节点快速筛选…",
  meHistoryNoMatches: "没有匹配的历史任务",
  meHistoryShowMore: (n) => `展开其余 ${n} 条记录`,
  meHistoryShowFewer: "收起历史列表",
  meTaskMemLabel: "本任务",
  meSharedPoolLabel: "共享池",
  meMemCapLabel: "上限",
  meCpuMemTooltip: (ownGb, capGb, poolUsedGb, poolMaxGb) =>
    poolUsedGb !== null && poolMaxGb !== null
      ? `蓝色为本任务当前实测内存（${ownGb.toFixed(1)} GB，配额 ${Math.round(capGb)} GB）；灰色为所在节点共享内存池其余占用（总计 ${poolUsedGb.toFixed(1)} / ${Math.round(poolMaxGb)} GB）。`
      : `本任务当前实测内存为 ${ownGb.toFixed(1)} GB（配额 ${Math.round(capGb)} GB）。`,
  meCopyCommandLabel: "复制命令",
  meCopiedCommandNotice: "已复制进程命令",
  meInboxActiveTab: "待处理",
  meInboxAllTab: "全部",
  meInboxAllCaughtUp: "已全部处理，暂无新消息",
  meInboxShowMore: (n) => `展开其余 ${n} 条消息`,
  meInboxShowFewer: "收起部分消息",
  meQuickAccessTitle: "快捷接入",
  meQuickAccessSubtitle: "通过 AI Agent 或个人微信随时访问 LabRack",
  meWechatTitle: "个人微信",
  meWechatDisabled: "未启用",
  meWechatUnbound: "未绑定",
  meWechatPending: "等待扫码",
  meWechatBound: "已绑定",
  meWechatSingleSlotWarning:
    "个人微信仅支持绑定 1 个 ClawBot。若你已有自己的个人 ClawBot，在此扫码会覆盖原机器人——可改用下方「令牌（MCP）」接入。",
  meWechatPairBtn: "扫码绑定微信",
  meWechatRefreshBtn: "刷新二维码",
  meWechatUnbindBtn: "解除绑定",
  meWechatScanHint: "请用个人微信扫一扫并在手机上确认，系统会自动完成绑定。",
  meWechatBoundHint: "随时在微信向机器人发消息即可查卡",
  meWechatExpired: "二维码已过期，请重新生成后再扫。",
  meWechatDisabledHint: "管理员暂未在当前 Hub 启用微信 ClawBot。",
  meWechatCopyLinkBtn: "复制链接",
  meTokensTitle: "令牌",
  meTokensTooltip:
    "用于保持当前浏览器免密登录，以及授权命令行工具（lab）或 AI 助手（MCP）代表你查询与提交任务。撤销后对应权限立即失效。",
  meTokensActiveSummary: (n) => `${n} 个生效 · 管理浏览器、CLI 与 Agent 授权`,
  meTokensManage: "管理",
  meTokensDone: "收起",
  meTokensCurrentShort: "当前",
  meTokensRevokedGroup: (n) => `已撤销记录 (${n})`,
  meTokensCreateShort: "生成",
  meMcpCardHeadline: "想让 AI Agent 帮你查卡、提交作业或发起申请？",
  meMcpCardBody:
    "在任意工作站终端运行下方命令，即可自动生成 MCP 配置（支持 Codex、Cursor、Claude Code、Antigravity）。",
  meCancelShort: "取消",
  meConfirmShort: "确认",
  meEtaPrefix: "预计",
  meHistorySelfMetricsTooltip:
    "点击任意已完成任务卡片可展开本人资源效率指标（仅本人可见）；交互式会话不标高报。",
  meHistoryInteractiveBadge: "交互式",
  meHistoryOverReqTooltip: (requested, elapsed, fillPct) =>
    `本次申请 ${requested}，实际运行 ${elapsed}（使用率 ${fillPct}）。下次贴近实际耗时申请，可让任务更快通过 backfill 排入。仅本人可见。`,
  meHistoryVramTooltip: (usedGb, totalGb, pct) =>
    `运行期间平均显存占用 ${usedGb.toFixed(1)} / ${Math.round(totalGb)} GB${pct !== null ? `（约占卡容量 ${Math.round(pct)}%）` : ""}`,
  meHistoryCpuTooltip: (effectiveCores, allocatedCpus, maxRssGb) => {
    const cores =
      effectiveCores !== null
        ? `${effectiveCores.toFixed(1)}/${allocatedCpus}`
        : `—/${allocatedCpus}`;
    const rss = maxRssGb !== null ? `${maxRssGb.toFixed(1)} GB` : "—";
    return `等效使用 ${cores} 核 · 峰值内存 (MaxRSS) ${rss}`;
  },
  meHistoryScrollCountHint: (total) => `共 ${total} 条（框内可滚动）`,

  adminUsageTitle: "使用情况观测",
  adminUsageScopeTooltip:
    "仅统计运行 ≥ 1 分钟的 sbatch 批处理作业，不含交互式租约与 srun/salloc。仅作只读观测，不自动终止任务。",
  adminUsageWorkloadAll: "全部",
  adminUsageWorkloadGpu: "GPU",
  adminUsageWorkloadCpu: "仅 CPU",
  adminUsageFilterAria: "作业类型筛选",
  adminUsageWindowAria: "统计时间窗口",
  adminUsagePartialOutage: (nodeIds) =>
    `部分节点离线（${nodeIds.join("、")}），仅统计在线节点`,
  adminUsageSearchPlaceholder: (count) => `搜索成员（共 ${count} 人）…`,
  adminUsageNoUsers: "当前时间窗口内暂无符合条件的批处理作业。",
  adminUsageNoMatches: "没有匹配的成员。",
  adminUsageNoJobs: "当前筛选条件下暂无作业记录。",
  adminUsageLoading: "正在加载使用情况观测…",
  adminUsageLoadingJobs: "正在加载该成员作业明细…",
  adminUsageLoadError: "加载使用情况观测失败",
  adminUsageJobsCount: (count) => `${count} 作业`,
  adminUsageGpuHoursUnit: "卡时",
  adminUsageCoreHoursUnit: "核时",
  adminUsageRowGpuLabel: "GPU 利用",
  adminUsageRowOverReqLabel: "高报",
  adminUsageGradeAttention: "需关注",
  adminUsageGradeWatch: "留意",
  adminUsageGradeHealthy: "健康",
  adminUsageGradeLowSample: "样本不足",
  adminUsageGradeHealthyTip: (gpuPct, overReqPct) =>
    `平均 GPU 利用率 ≥ ${Math.round(gpuPct)}% 且时长高报率 < ${Math.round(overReqPct)}%`,
  adminUsageReasonInsufficient: (minJobs) =>
    `窗口内有效批处理作业不足 ${minJobs} 个`,
  adminUsageReasonLowGpu: (watchPct) =>
    `平均 GPU 利用率低于 ${Math.round(watchPct)}%`,
  adminUsageReasonWatchGpu: (watchPct, healthyPct) =>
    `平均 GPU 利用率在 ${Math.round(watchPct)}%–${Math.round(healthyPct)}%`,
  adminUsageReasonHighOverReq: (watchPct) =>
    `时长高报率 ≥ ${Math.round(watchPct)}%`,
  adminUsageReasonWatchOverReq: (healthyPct, watchPct) =>
    `时长高报率在 ${Math.round(healthyPct)}%–${Math.round(watchPct)}%`,
  adminUsageMetricGpuUtil: "GPU 利用率",
  adminUsageMetricGpuUtilShort: "GPU 利用",
  adminUsageMetricGpuUtilTip:
    "批处理作业期间 NVML GPU 算力利用率的平均值；小字为有采样作业数/总 GPU 作业数。",
  adminUsageMetricGpuActive: "GPU 活跃占比",
  adminUsageMetricGpuActiveShort: "GPU 活跃",
  adminUsageMetricGpuActiveTip:
    "采样中 GPU 处于有效工作状态（算力 >10%、显存控制器 >10% 或功耗 >30% TDP）的时间占比，用于区分真在算与占卡空转。",
  adminUsageMetricVram: "平均显存",
  adminUsageMetricVramSub: "占卡容量",
  adminUsageMetricVramTip:
    "平均显存占用占所用显卡总容量的比例，便于跨 24G / 48G / 86G 显卡横向对比；下方作业卡片展示具体 GB。",
  adminUsageMetricCpuUtil: "CPU 利用率",
  adminUsageMetricCpuUtilShort: "CPU 利用",
  adminUsageMetricCpuUtilTip:
    "实际消耗 CPU 核数 ÷ 申请核数（合并统计 GPU 与纯 CPU 批处理作业）。",
  adminUsageMetricWalltime: "时长使用率",
  adminUsageMetricWalltimeShort: "时长使用",
  adminUsageMetricWalltimeSub: (completed) => `${completed} 已完成`,
  adminUsageMetricWalltimeTip:
    "已完成作业（≥ 1 分钟）实际耗时 ÷ 申请时限的中位数，越接近 100% 说明时限预估越准确。",
  adminUsageMetricOverReq: "时长高报率",
  adminUsageMetricOverReqShort: "时长高报",
  adminUsageMetricOverReqTip: (minHours, maxFillPct) =>
    `已完成作业中，申请时限 ≥ ${Math.round(minHours)}h 但实际耗时不足申请时限 ${Math.round(maxFillPct)}% 的比例；严重高报会阻塞 Slurm 回填调度。`,
  adminUsageJobCpuRssLabel: "CPU / 内存",
  adminUsageCpuOnlySpec: (cpus) => `${cpus} 核 CPU`,
  adminUsageJobStateRunning: "进行中",
  adminUsageJobStateCompleted: "已完成",
  adminUsageJobStateCancelled: "已取消",
  adminUsageJobStateTimeout: "已超时",
  adminUsageJobStateFailed: "异常结束",
  adminUsageJobOverReqBadge: "时长高报",
  adminUsageJobOverReqTip: (requested, elapsed, fillPct, minHours, maxFillPct) =>
    `申请时限 ${requested}，实际运行 ${elapsed}（仅占 ${fillPct}），满足申请 ≥ ${Math.round(minHours)}h 且利用率 < ${Math.round(maxFillPct)}% 的高报阈值。`,
  adminUsageNullGpuTip: "纯 CPU 作业或早于观测上线，无 GPU 采样数据。",
  adminUsageNullCpuRunningTip:
    "作业仍在运行中，CPU 与峰值内存将在作业结束后由 Slurm 结算。",
  adminUsageNullCpuTip: "Slurm 未上报该作业的 CPU/内存统计。",
  adminWorkspaceTitle: "管理员工作台",
  adminWorkspaceRefresh: "刷新",
  adminWorkspacePendingTitle: "待审批",
  adminWorkspacePendingEmpty: "暂无待审批申请。",
  adminWorkspaceHistoryTitle: "历史审批",
  adminWorkspaceHistoryEmpty: "暂无已处理的审批记录。",
  adminWorkspaceLeaseKind: "交互式租约",
  adminWorkspaceLeaseExtKind: "交互式租约续期",
  adminWorkspaceLeaseRequestVerb: "申请",
  adminWorkspaceLeaseExtendVerb: "续期",
  adminWorkspaceCpuOnlyCores: (cpus) =>
    cpus ? `纯 CPU（${cpus} 核）` : "纯 CPU",
  adminWorkspaceNodesTitle: "节点控制",
  adminWorkspaceNodesCount: (count) => `${count} 节点`,
  adminWorkspaceAuditTitle: "不可变审计日志",
  adminWorkspaceAuditEmpty: "暂无审计记录。",
  adminNodeRunningShowMore: (count) => `展开其余 ${count} 个运行中任务`,
  adminNodeRunningShowFewer: "收起运行中任务",
  adminNodeDrainConfirmBtn: "确认排水",
  adminNodeDrainEtaShort: (formatted) => `排空约 ${formatted}`,
  adminNodeIdleShort: "当前空闲",
  adminMaintBtn: "预约维护",
  adminMaintDisabledOnePerNodeTip:
    "每个节点最多保留 1 个 LabRack 预约维护窗口，请先取消当前预约。",
  adminMaintScheduleTip:
    "预约未来 Slurm MAINT 维护窗口，不中断当前运行中任务。",
  adminMaintActiveLabel: "维护进行中",
  adminMaintUpcomingLabel: "已预约维护",
  adminMaintExternalBadge: "外部只读",
  adminMaintExternalTip: (name) =>
    `外部非 LabRack Slurm 预留（${name}），仅只读展示。`,
  adminMaintCancelBtn: "取消",
  adminMaintModalTitle: "预约维护窗口",
  adminMaintModalDesc:
    "创建 Slurm 原生 MAINT 维护窗口：能在开始前完成的短任务仍正常调度，不会中断运行中任务；跨维护边界的新任务自动延后。",
  adminMaintSuggestedDrainPrefix: "当前任务预计排空：",
  adminMaintSuggestedIdleHint: "节点当前空闲，可随时预约未来维护窗口。",
  adminMaintUsePostDrainBtn: "填入排空后时间",
  adminMaintStartLabel: "开始时间（本地时区）",
  adminMaintPresetTonight: "今晚 22:00",
  adminMaintPresetEarlyMorning: "明早 01:00",
  adminMaintDurationLabel: "持续时长（15 分钟 – 7 天）",
  adminMaintDurationUnitMin: "分钟",
  adminMaintCustomMinutesAria: "自定义分钟数",
  adminMaintReasonLabel: "维护原因（写入不可变审计日志）",
  adminMaintReasonPlaceholder: "例如：C1/C2 Slurm 切流或 NVIDIA 驱动升级",
  adminMaintPreviewLabel: "预约窗口预览",
  adminMaintSubmitBtn: "确认预约维护",
  adminMaintErrStartInvalid: "请选择有效的开始时间。",
  adminMaintErrStartPast: "开始时间必须晚于当前时间。",
  adminMaintErrDurationRange:
    "持续时长须在 15 分钟至 7 天（10080 分钟）之间。",
  adminMaintErrReasonRequired: "请填写简短的单行维护原因（1–200 字）。",
  adminMaintCreatedNotice: (nodeId, name) =>
    `已为 ${nodeId} 预约维护窗口 ${name}。`,
  adminMaintCancelTitle: "取消维护预约",
  adminMaintCancelWarning: (nodeId) =>
    `确认删除 ${nodeId} 上的 Slurm 维护预留？删除后节点立即恢复正常跨时段作业调度，并写入不可变审计日志。`,
  adminMaintCancelKeepBtn: "保留预约",
  adminMaintCancelConfirmBtn: "确认取消预约",
  adminMaintDeletedNotice: (nodeId, name) =>
    `已取消 ${nodeId} 的维护预约 ${name}。`,

  loadingFleet: "正在加载工作站状态…",
  backendErrorTitle: "暂时无法连接到算力助手服务",
  retry: "重试",
  nodeNotFound: (id) => `未找到工作站「${id}」。`,
};

export function getDictionary(locale: Locale): Dictionary {
  return locale === "zh" ? zh : en;
}

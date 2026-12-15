import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  Briefcase,
  History,
  Lock,
  RefreshCw,
  RotateCcw,
  Trash2,
} from "lucide-react";
import { fetchFleet } from "@/api/client";
import {
  cancelJob,
  fetchMyHistory,
  fetchMyJobs,
  JobsApiError,
  type CompletedJobView,
  type JobTemplateView,
} from "@/api/jobsClient";
import { LaunchJobModal } from "@/components/LaunchJobModal";
import { LeasePanel } from "@/components/LeasePanel";
import { PairingCard } from "@/components/PairingCard";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Pill, type PillTone } from "@/components/ui/pill";
import { ProgressBar } from "@/components/ui/progress-bar";
import type { Dictionary } from "@/i18n/dictionary";
import type {
  FleetStatusResponse,
  GpuSlotView,
  PublicJobView,
} from "@/types/api";
import {
  clampPct,
  formatEtaWindow,
  formatMinutes,
  formatShortDateTime,
} from "@/utils/format";
import {
  formatCoreRanges,
  formatGbCompact,
  isCpuOnlyJob,
} from "@/utils/resourceColors";

export interface JobHistoryEntry {
  jobId: string;
  nodeId: string;
  gpuCount: number;
  finishedLabel: string;
  commandPreview: string;
}

interface MyJobsPageProps {
  ownerId?: string;
  dict: Dictionary;
  /** Populated by Ticket #04/#05 once authenticated browser session exists. */
  isAuthenticated?: boolean;
  activeJobs?: PublicJobView[];
  historyEntries?: JobHistoryEntry[];
  onRerun?: (entry: JobHistoryEntry) => void;
  fleet?: FleetStatusResponse | null;
  refreshVersion?: number;
  onJobsChanged?: () => void;
  onSelectJob?: (nodeId: string, jobId: string) => void;
}

const ACTIVE_SACCT_STATES = new Set([
  "running",
  "r",
  "pending",
  "pd",
  "starting",
  "configuring",
  "cf",
  "completing",
  "cg",
  "suspended",
  "s",
  "stopped",
  "st",
]);

function normalizeHistoryStateToken(raw: string): string {
  return raw.trim().toLowerCase().split(/[\s+]/)[0] ?? "";
}

function isNonTerminalState(raw: string): boolean {
  return ACTIVE_SACCT_STATES.has(normalizeHistoryStateToken(raw));
}

function terminalStateMeta(
  rawState: string,
  dict: Dictionary,
): { tone: PillTone; label: string } {
  const token = normalizeHistoryStateToken(rawState);
  switch (token) {
    case "completed":
    case "cd":
      return { tone: "green", label: dict.stateCompleted };
    case "out_of_memory":
    case "oom":
      return { tone: "red", label: dict.stateOutOfMemory };
    case "failed":
    case "f":
    case "node_fail":
    case "nf":
    case "boot_fail":
    case "bf":
      return { tone: "red", label: dict.stateFailed };
    case "timeout":
    case "to":
    case "deadline":
    case "dl":
      return { tone: "amber", label: dict.stateTimeout };
    case "cancelled":
    case "ca":
    case "preempted":
    case "pr":
      return { tone: "gray", label: dict.stateCancelled };
    case "unknown":
    case "":
      return { tone: "gray", label: dict.stateUnknown };
    default:
      return { tone: "gray", label: rawState.trim().toUpperCase() };
  }
}

function statePillTone(job: PublicJobView): PillTone {
  if (job.state === "running" || job.state === "starting") {
    return job.qos === "dev" ? "teal" : "blue";
  }
  if (job.state === "pending") return "amber";
  if (job.state === "completing") return "purple";
  return "gray";
}

export function MyJobsPage({
  dict,
  isAuthenticated = false,
  ownerId,
  activeJobs,
  historyEntries,
  onRerun,
  fleet: externalFleet,
  refreshVersion = 0,
  onJobsChanged,
  onSelectJob,
}: MyJobsPageProps) {
  const [fetchedJobs, setFetchedJobs] = useState<PublicJobView[]>([]);
  const [templates, setTemplates] = useState<JobTemplateView[]>([]);
  const [completedJobs, setCompletedJobs] = useState<CompletedJobView[]>([]);
  const [fetchedFleet, setFetchedFleet] = useState<FleetStatusResponse | null>(
    null,
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [cancellingKey, setCancellingKey] = useState<string | null>(null);
  const [confirmCancelKey, setConfirmCancelKey] = useState<string | null>(null);
  const [rerunTarget, setRerunTarget] = useState<JobTemplateView | null>(null);
  const hasLoadedOnceRef = useRef<boolean>(false);

  const usesExternalJobs = activeJobs !== undefined;
  const usesExternalHistory = historyEntries !== undefined;
  const effectiveFleet = externalFleet ?? fetchedFleet;

  const loadPersonalData = useCallback(
    async (silent = false) => {
      if (!isAuthenticated || (usesExternalJobs && usesExternalHistory)) return;
      if (!silent) setLoading(true);
      try {
        const [jobsRes, histRes, fleetRes] = await Promise.all([
          usesExternalJobs ? Promise.resolve(null) : fetchMyJobs(),
          usesExternalHistory ? Promise.resolve(null) : fetchMyHistory(),
          externalFleet ? Promise.resolve(null) : fetchFleet(null),
        ]);
        if (jobsRes) {
          setFetchedJobs(jobsRes.jobs);
        }
        if (histRes) {
          setTemplates(histRes.templates);
          setCompletedJobs(histRes.completed_jobs);
        }
        if (fleetRes) {
          setFetchedFleet(fleetRes);
        }
        setError(null);
      } catch (err) {
        if (err instanceof JobsApiError && err.status === 404) {
          // Router not mounted in partial preview builds; keep empty placeholder cleanly.
          setError(null);
        } else if (!silent) {
          setError(
            err instanceof Error ? err.message : dict.myJobsLoadError,
          );
        }
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [
      isAuthenticated,
      usesExternalJobs,
      usesExternalHistory,
      externalFleet,
      dict.myJobsLoadError,
    ],
  );

  useEffect(() => {
    if (!isAuthenticated) {
      hasLoadedOnceRef.current = false;
      setFetchedJobs([]);
      setTemplates([]);
      setCompletedJobs([]);
      setRerunTarget(null);
      return;
    }
    const silent = hasLoadedOnceRef.current;
    hasLoadedOnceRef.current = true;
    void loadPersonalData(silent);
    const timer = window.setInterval(() => {
      void loadPersonalData(true);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [isAuthenticated, refreshVersion, loadPersonalData]);

  const gpuSlotIndex = useMemo(() => {
    const map = new Map<string, GpuSlotView>();
    if (!effectiveFleet) return map;
    for (const node of effectiveFleet.nodes) {
      for (const gpu of node.gpus) {
        map.set(`${node.node_id}:${gpu.index}`, gpu);
      }
    }
    return map;
  }, [effectiveFleet]);

  const allJobs = activeJobs ?? fetchedJobs;
  const displayedJobs = useMemo(() => allJobs.filter((job) => !job.badges.includes("Interactive Lease")), [allJobs]);

  const activeJobKeys = useMemo(() => {
    const keys = new Set<string>();
    for (const job of allJobs) {
      keys.add(`${job.node_id}:${job.job_id}`);
    }
    return keys;
  }, [allJobs]);

  // Exclude templates whose latest job is still active (RUNNING / PENDING) so
  // live jobs in My Jobs above are never duplicated into the History section.
  const filteredTemplates = useMemo(
    () =>
      templates.filter(
        (tpl) =>
          !(
            tpl.last_job_id &&
            activeJobKeys.has(`${tpl.node_id}:${tpl.last_job_id}`)
          ),
      ),
    [templates, activeJobKeys],
  );

  // Exclude active jobs and any non-terminal sacct entries from Completed History.
  const filteredCompletedJobs = useMemo(
    () =>
      completedJobs.filter(
        (cj) =>
          !activeJobKeys.has(`${cj.node_id}:${cj.job_id}`) &&
          !isNonTerminalState(cj.state),
      ),
    [completedJobs, activeJobKeys],
  );

  // Lookup map so reusable templates can surface their last run's terminal badge too.
  const completedStateByKey = useMemo(() => {
    const map = new Map<string, string>();
    for (const cj of filteredCompletedJobs) {
      map.set(`${cj.node_id}:${cj.job_id}`, cj.state);
    }
    return map;
  }, [filteredCompletedJobs]);

  const rerunInitialNode = useMemo(() => {
    if (!rerunTarget || !effectiveFleet) return null;
    return (
      effectiveFleet.nodes.find((n) => n.node_id === rerunTarget.node_id) ??
      effectiveFleet.nodes[0] ??
      null
    );
  }, [rerunTarget, effectiveFleet]);

  const handleCancel = async (job: PublicJobView) => {
    const key = `${job.node_id}:${job.job_id}`;
    setCancellingKey(key);
    setError(null);
    setNotice(null);
    try {
      await cancelJob(job.node_id, job.job_id);
      setNotice(dict.myJobsCancelSuccess(job.job_id, job.node_id));
      await loadPersonalData(true);
      onJobsChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : dict.myJobsCancelFailed);
    } finally {
      setCancellingKey(null);
      setConfirmCancelKey((prev) => (prev === key ? null : prev));
    }
  };

  if (!isAuthenticated) {
    return <PairingCard dict={dict} />;
  }

  return (
    <>
      {error && (
        <div
          role="alert"
          className="flex items-center gap-2.5 rounded-[var(--radius-lg)] border border-tone-red-solid bg-surface px-[18px] py-3 shadow-[var(--shadow-card)]"
        >
          <AlertCircle
            size={15}
            className="shrink-0 text-tone-red"
            aria-hidden="true"
          />
          <span className="text-[13px] text-tone-red">{error}</span>
        </div>
      )}

      {notice && (
        <div
          role="status"
          className="flex items-center justify-between rounded-[var(--radius-lg)] border border-tone-blue-solid bg-surface px-[18px] py-[11px] shadow-[var(--shadow-card)]"
        >
          <span className="text-[13px] font-medium text-tone-blue">{notice}</span>
        </div>
      )}

      <LeasePanel dict={dict} ownerId={ownerId} refreshVersion={refreshVersion} onChanged={onJobsChanged} />

      {/* Top section: #JobID square card grid (Status, Time / Walltime, Actions, GPU resource bars) */}
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
        aria-label={dict.myJobsSectionTitle}
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Briefcase size={16} aria-hidden="true" />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {dict.myJobsSectionTitle}
            </h2>
          </div>
          {isAuthenticated && (
            <div className="flex items-center gap-2">
              <Pill tone="gray" className="tabular-nums">
                {displayedJobs.length}
              </Pill>
              <Button
                type="button"
                variant="outline"
                size="icon"
                onClick={() => void loadPersonalData(false)}
                aria-label={dict.myJobsRefreshLabel}
                title={dict.myJobsRefreshLabel}
              >
                <RefreshCw size={14} />
              </Button>
            </div>
          )}
        </div>

        {isAuthenticated && loading && displayedJobs.length === 0 ? (
          <EmptyState>{dict.drawerLoadingDiagnostics}</EmptyState>
        ) : isAuthenticated && displayedJobs.length > 0 ? (
          <div className="grid grid-cols-[repeat(auto-fill,minmax(280px,1fr))] gap-4">
            {displayedJobs.map((job) => {
              const key = `${job.node_id}:${job.job_id}`;
              const isCancelling = cancellingKey === key;
              const liveSlots = job.allocated_gpu_indices
                .map((idx) => gpuSlotIndex.get(`${job.node_id}:${idx}`))
                .filter((slot): slot is GpuSlotView => Boolean(slot));
              const eta =
                effectiveFleet && job.estimated_start_at
                  ? formatEtaWindow(
                      job.estimated_start_at,
                      effectiveFleet.generated_at,
                    )
                  : null;

              const isCpuOnly = isCpuOnlyJob(job);
              const rawReason = job.state_explanation.raw_reason ?? "";
              const pendingHeadline =
                rawReason === "QOSMaxJobsPerUserLimit"
                  ? dict.myJobsQosMaxJobsExplain
                  : job.state_explanation.headline;
              const memLimitGb =
                job.enforceable_limit?.mem_gb ?? job.requested_mem_gb;
              const memObsGb = job.mem_observed_used_gb ?? null;
              const memObsPct =
                memObsGb !== null && memLimitGb > 0
                  ? clampPct((memObsGb / memLimitGb) * 100)
                  : 0;

              return (
                <article
                  key={key}
                  onClick={() => onSelectJob?.(job.node_id, job.job_id)}
                  className={
                    onSelectJob
                      ? "flex cursor-pointer flex-col gap-3 rounded-[var(--radius-lg)] border border-hairline bg-surface-subtle px-[18px] py-4 transition-colors duration-150 hover:border-strong hover:bg-surface-hover/60"
                      : "flex flex-col gap-3 rounded-[var(--radius-lg)] border border-hairline bg-surface-subtle px-[18px] py-4"
                  }
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-[7px]">
                      <strong className="font-mono text-foreground">
                        #{job.job_id}
                      </strong>
                      <Pill tone="gray">{job.node_id}</Pill>
                      {isCpuOnly && (
                        <Pill tone="gray" size="sm">
                          {dict.myJobsCpuOnlyLabel}
                        </Pill>
                      )}
                    </div>
                    <Pill tone={statePillTone(job)}>
                      {job.state === "pending"
                        ? dict.statePending
                        : job.state === "running"
                          ? dict.stateRunning
                          : job.state}
                    </Pill>
                  </div>

                  <div className="grid grid-cols-3 gap-2 text-[12px] text-text-secondary tabular-nums">
                    <div>
                      <div className="text-[11px] font-semibold tracking-[0.03em] text-text-tertiary uppercase">
                        {dict.myJobsColStatus}
                      </div>
                      <div className="mt-0.5 text-foreground">
                        {isCpuOnly
                          ? `${dict.myJobsCpuOnlyLabel} · ${job.requested_cpus}c / ${formatGbCompact(memLimitGb)} GB`
                          : `${job.qos} · ${job.gpu_count} GPU`}
                      </div>
                    </div>
                    <div>
                      <div className="text-[11px] font-semibold tracking-[0.03em] text-text-tertiary uppercase">
                        {dict.myJobsColTime}
                      </div>
                      <div className="mt-0.5 text-foreground">
                        {formatMinutes(job.elapsed_minutes)} /{" "}
                        {formatMinutes(job.walltime_limit_minutes)}
                      </div>
                    </div>
                    <div>
                      <div className="text-[11px] font-semibold tracking-[0.03em] text-text-tertiary uppercase">
                        {job.state === "pending"
                          ? dict.myJobsQueueEtaCol
                          : dict.myJobsQuotaCol}
                      </div>
                      <div className="mt-0.5 text-foreground">
                        {job.state === "pending"
                          ? `${job.queue_position ? `#${job.queue_position}` : "—"}${eta ? ` (${eta})` : ""}`
                          : `${job.requested_cpus}c · ${formatGbCompact(memLimitGb)} GB`}
                      </div>
                    </div>
                  </div>

                  {job.state === "pending" ? (
                    <div className="rounded-[9px] border border-hairline bg-surface px-2.5 py-2 text-[12px] leading-[1.45] text-text-secondary">
                      {pendingHeadline}
                    </div>
                  ) : isCpuOnly ? (
                    <div className="flex flex-col gap-1.5">
                      <div className="flex items-center justify-between text-[12px] text-text-secondary tabular-nums">
                        <span>
                          {dict.drawerObservedMemLabel}:{" "}
                          <strong className="text-foreground">
                            {memObsGb !== null
                              ? `${memObsGb.toFixed(1)} / ${formatGbCompact(memLimitGb)} GB`
                              : dict.drawerObservedMemUnavailable}
                          </strong>
                        </span>
                        {job.allocated_cpu_cores &&
                          job.allocated_cpu_cores.length > 0 && (
                            <span className="font-mono text-[11px] text-text-tertiary">
                              {formatCoreRanges(job.allocated_cpu_cores, 2)}
                            </span>
                          )}
                      </div>
                      <ProgressBar
                        value={memObsGb !== null ? memObsPct : 0}
                        tone={memObsGb !== null ? "blue" : "gray"}
                      />
                    </div>
                  ) : liveSlots.length > 0 ? (
                    <div className="flex flex-col gap-1.5">
                      {liveSlots.map((slot) => {
                        const usage = slot.observed_usage;
                        const vramPct = usage
                          ? clampPct(
                              (usage.vram_used_gb /
                                Math.max(1, usage.vram_total_gb)) *
                                100,
                            )
                          : 0;
                        const compPct = usage
                          ? clampPct(usage.compute_utilization_pct)
                          : 0;
                        return (
                          <div key={slot.index} className="flex flex-col gap-[5px]">
                            <div className="flex items-center justify-between text-[12px] text-text-secondary tabular-nums">
                              <span>
                                GPU {slot.index} · {dict.vramLabel}{" "}
                                {usage
                                  ? `${usage.vram_used_gb.toFixed(1)} / ${usage.vram_total_gb.toFixed(0)} GB`
                                  : "—"}
                              </span>
                              <span className="font-semibold text-foreground">
                                {dict.computeLabel} {compPct.toFixed(0)}%
                              </span>
                            </div>
                            <ProgressBar
                              value={vramPct}
                              tone={job.qos === "dev" ? "teal" : "blue"}
                            />
                          </div>
                        );
                      })}
                    </div>
                  ) : null}

                  <div
                    className="flex flex-wrap items-center justify-between gap-2 pt-1"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                      {job.reservation_name && (
                        <Pill tone="purple">
                          {dict.myJobsReservationBadge(job.reservation_name)}
                        </Pill>
                      )}
                      {job.badges.map((badge) => (
                        <Pill key={badge} tone="blue">
                          {badge === "Yielded & re-queued"
                            ? dict.badgeYieldedRequeued
                            : badge}
                        </Pill>
                      ))}
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {confirmCancelKey !== key && (
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={isCancelling}
                          onClick={() => setConfirmCancelKey(key)}
                        >
                          <Trash2 size={13} />
                          <span>{dict.actionCancel}</span>
                        </Button>
                      )}
                    </div>
                  </div>
                  {confirmCancelKey === key && (
                    <div
                      className="flex flex-col gap-2 rounded-[10px] border border-tone-red-solid/30 bg-tone-red-soft px-3 py-2.5 text-[12.5px] text-foreground"
                      role="alert"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <span className="leading-[1.45] text-tone-red">
                        {dict.myJobsConfirmCancelPrompt(
                          job.job_id,
                          job.node_id,
                          job.state === "running" || job.state === "starting",
                        )}
                      </span>
                      <div className="flex flex-wrap items-center justify-end gap-1.5">
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={isCancelling}
                          onClick={() => setConfirmCancelKey(null)}
                        >
                          {dict.myJobsKeepJobBtn}
                        </Button>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          className="border-tone-red-solid/40 text-tone-red hover:border-tone-red-solid/70 hover:text-tone-red"
                          disabled={isCancelling}
                          onClick={() => void handleCancel(job)}
                        >
                          <Trash2 size={13} />
                          <span>
                            {isCancelling
                              ? dict.myJobsCancelling
                              : dict.myJobsConfirmCancelBtn}
                          </span>
                        </Button>
                      </div>
                    </div>
                  )}
                </article>
              );
            })}
          </div>
        ) : (
          <EmptyState>
            <span className="max-w-[520px]">{dict.myJobsEmptyAuthed}</span>
          </EmptyState>
        )}
      </section>

      {/* Bottom section: Owner-private Job History (Reusable Templates + Completed History) */}
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
        aria-label={dict.jobHistoryTitle}
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <History size={16} aria-hidden="true" />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {dict.jobHistoryTitle}
            </h2>
          </div>
          {isAuthenticated && (
            <Pill
              tone="gray"
              size="sm"
              className="text-[11.5px]"
              title={dict.myJobsOwnerPrivateTooltip}
            >
              <Lock size={11} aria-hidden="true" />
              <span>{dict.myJobsOwnerPrivateBadge}</span>
            </Pill>
          )}
        </div>

        {isAuthenticated && usesExternalHistory && historyEntries!.length > 0 ? (
          <div className="flex flex-col gap-2.5">
            {historyEntries!.map((entry) => (
              <div
                key={entry.jobId}
                className="flex flex-wrap items-center justify-between gap-3 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle px-3.5 py-2.5"
              >
                <div className="min-w-0 flex-1">
                  <div className="font-mono font-semibold text-foreground">
                    #{entry.jobId} · {entry.nodeId} ({entry.gpuCount} GPU)
                  </div>
                  <code className="block truncate font-mono text-[12px] text-text-secondary">
                    {entry.commandPreview}
                  </code>
                </div>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() => onRerun?.(entry)}
                >
                  <RotateCcw size={13} />
                  <span>{dict.jobHistoryRerun}</span>
                </Button>
              </div>
            ))}
          </div>
        ) : isAuthenticated &&
          (filteredTemplates.length > 0 || filteredCompletedJobs.length > 0) ? (
          <div className="flex flex-col gap-5">
            {filteredTemplates.length > 0 && (
              <div className="flex flex-col gap-2.5">
                <div className="flex items-center gap-2">
                  <h3 className="m-0 text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
                    {dict.myJobsSavedTemplatesTitle}
                  </h3>
                  <Pill tone="gray" size="sm" className="tabular-nums">
                    {filteredTemplates.length}
                  </Pill>
                </div>
                {filteredTemplates.map((tpl) => {
                  const cmdPreview =
                    tpl.script_path && tpl.command
                      ? `${tpl.script_path} ${tpl.command}`
                      : tpl.script_path || tpl.command || "—";
                  const tplIsCpuOnly = tpl.gpu_count === 0;
                  const lastState = tpl.last_job_id
                    ? completedStateByKey.get(`${tpl.node_id}:${tpl.last_job_id}`)
                    : undefined;
                  const lastStatusMeta = lastState
                    ? terminalStateMeta(lastState, dict)
                    : null;
                  return (
                    <div
                      key={tpl.template_id}
                      className="flex flex-col gap-2.5 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle px-3.5 py-2.5 sm:flex-row sm:items-center sm:justify-between sm:gap-3"
                    >
                      <div className="flex min-w-0 flex-1 flex-col gap-1">
                        <div className="flex flex-wrap items-center gap-1.5 font-mono text-[12.5px] font-semibold text-foreground tabular-nums">
                          <span>{tpl.node_id}</span>
                          {tpl.last_job_id && (
                            <span className="font-sans text-[11.5px] font-medium text-text-tertiary">
                              {dict.myJobsTemplateLastRun(tpl.last_job_id)}
                            </span>
                          )}
                          {lastStatusMeta && (
                            <Pill tone={lastStatusMeta.tone} size="sm">
                              {lastStatusMeta.label}
                            </Pill>
                          )}
                          <Pill
                            tone="gray"
                            size="sm"
                            className="max-w-full whitespace-normal break-words"
                          >
                            {tplIsCpuOnly
                              ? `${dict.myJobsCpuOnlyLabel} · ${tpl.cpus}c · ${formatGbCompact(tpl.mem_gb)} GB · ${formatMinutes(tpl.walltime_minutes)}`
                              : `${tpl.qos} · ${tpl.gpu_count} GPU · ${tpl.cpus}c · ${formatGbCompact(tpl.mem_gb)} GB · ${formatMinutes(tpl.walltime_minutes)}`}
                          </Pill>
                        </div>
                        <code
                          className="block truncate font-mono text-[12px] text-text-secondary"
                          title={cmdPreview}
                        >
                          {cmdPreview}
                        </code>
                        <span className="truncate font-mono text-[11px] text-text-tertiary">
                          cwd: {tpl.work_dir} ·{" "}
                          {formatShortDateTime(tpl.updated_at, dict.locale)}
                        </span>
                      </div>
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        className="shrink-0 self-end sm:self-center"
                        disabled={!effectiveFleet || effectiveFleet.nodes.length === 0}
                        onClick={() => setRerunTarget(tpl)}
                      >
                        <RotateCcw size={13} />
                        <span>{dict.jobHistoryRerun}</span>
                      </Button>
                    </div>
                  );
                })}
              </div>
            )}

            {filteredCompletedJobs.length > 0 && (
              <div className="flex flex-col gap-2.5">
                <div className="flex items-center gap-2">
                  <h3 className="m-0 text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
                    {dict.myJobsCompletedJobsTitle}
                  </h3>
                  <Pill tone="gray" size="sm" className="tabular-nums">
                    {filteredCompletedJobs.length}
                  </Pill>
                </div>
                {filteredCompletedJobs.map((cj) => {
                  const statusMeta = terminalStateMeta(cj.state, dict);
                  const cjPreview =
                    cj.script_path && cj.command
                      ? `${cj.script_path} ${cj.command}`
                      : cj.script_path || cj.command || cj.work_dir || "—";
                  const cjIsCpuOnly = cj.gpu_count === 0;
                  return (
                    <div
                      key={`${cj.node_id}-${cj.job_id}`}
                      className="flex flex-wrap items-center justify-between gap-3 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle px-3.5 py-2.5"
                    >
                      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                        <div className="flex flex-wrap items-center gap-2 font-mono text-[12.5px] font-semibold text-foreground tabular-nums">
                          <span>#{cj.job_id}</span>
                          <Pill tone="gray" size="sm">
                            {cj.node_id}
                          </Pill>
                          <Pill tone={statusMeta.tone} size="sm">
                            {statusMeta.label}
                          </Pill>
                          <span className="font-sans text-[12px] font-medium text-text-secondary">
                            {cjIsCpuOnly
                              ? `${dict.myJobsCpuOnlyLabel} · ${cj.cpus}c · ${formatGbCompact(cj.mem_gb)} GB`
                              : `${cj.qos} · ${cj.gpu_count} GPU · ${cj.cpus}c · ${formatGbCompact(cj.mem_gb)} GB`}{" "}
                            · {formatMinutes(cj.elapsed_minutes)}
                          </span>
                        </div>
                        <code
                          className="block truncate font-mono text-[12px] text-text-secondary"
                          title={cjPreview}
                        >
                          {cjPreview}
                        </code>
                        <span className="font-mono text-[11px] text-text-tertiary">
                          {cj.work_dir ? `cwd: ${cj.work_dir} · ` : ""}
                          {formatShortDateTime(cj.submitted_at, dict.locale)}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        ) : (
          <EmptyState>
            <span className="max-w-[540px]">{dict.jobHistoryPlaceholder}</span>
          </EmptyState>
        )}
      </section>

      <LaunchJobModal
        node={rerunInitialNode}
        nodes={effectiveFleet?.nodes ?? []}
        rerunTemplate={rerunTarget}
        dict={dict}
        isAuthenticated={isAuthenticated}
        onJobSubmitted={() => {
          void loadPersonalData(true);
          onJobsChanged?.();
        }}
        onViewSubmittedJob={(nodeId, jobId) => {
          setRerunTarget(null);
          onSelectJob?.(nodeId, jobId);
        }}
        onClose={() => setRerunTarget(null)}
      />
    </>
  );
}

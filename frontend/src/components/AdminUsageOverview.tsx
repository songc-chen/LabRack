import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Activity, AlertTriangle, ChevronRight } from "lucide-react";
import {
  fetchAdminUsageSummary,
  fetchAdminUsageUserDetail,
} from "@/api/adminClient";
import { CommandChip } from "@/components/ui/command-chip";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Pill, type PillTone } from "@/components/ui/pill";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { InfoTooltip, SimpleTooltip } from "@/components/ui/tooltip";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type {
  AdminUsageGrade,
  AdminUsageJobDetail,
  AdminUsageSummaryResponse,
  AdminUsageThresholds,
  AdminUsageUserDetailResponse,
  AdminUsageUserSummary,
  AdminUsageWindowDays,
  AdminUsageWorkload,
} from "@/types/api";

export const DEFAULT_USAGE_THRESHOLDS: AdminUsageThresholds = {
  min_sample_jobs: 3,
  gpu_util_healthy_pct: 50,
  gpu_util_watch_pct: 20,
  over_req_healthy_pct: 20,
  over_req_watch_pct: 50,
  over_req_min_walltime_hours: 24,
  over_req_max_fill_pct: 20,
};

export function formatUsagePct(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  return `${Math.round(value)}%`;
}

export function formatUsageHours(hours: number): string {
  if (!Number.isFinite(hours) || hours <= 0) return "—";
  if (hours >= 100) return Math.round(hours).toLocaleString("en-US");
  return hours.toFixed(1);
}

export function formatUsageMinutes(minutes: number | null | undefined): string {
  if (minutes === null || minutes === undefined || !Number.isFinite(minutes)) {
    return "—";
  }
  const rounded = Math.max(0, Math.round(minutes));
  if (rounded < 60) return `${rounded}m`;
  const h = Math.floor(rounded / 60);
  const m = rounded % 60;
  return m === 0 ? `${h}h` : `${h}h ${m}m`;
}

export function formatFullDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function formatUsageTimeRange(
  startedAt: string | null,
  endedAt: string | null,
  state: string,
  runningLabel: string,
): string {
  if (!startedAt) return "—";
  const s = new Date(startedAt);
  if (Number.isNaN(s.getTime())) return startedAt;
  const pad = (n: number) => String(n).padStart(2, "0");
  const sDate = `${s.getFullYear()}-${pad(s.getMonth() + 1)}-${pad(s.getDate())}`;
  const sTime = `${pad(s.getHours())}:${pad(s.getMinutes())}`;
  const startStr = `${sDate} ${sTime}`;

  if (state.toUpperCase().startsWith("RUNNING")) {
    return `${startStr} → ${runningLabel}`;
  }
  if (!endedAt) {
    return startStr;
  }
  const e = new Date(endedAt);
  if (Number.isNaN(e.getTime())) return `${startStr} → ${endedAt}`;
  const eDate = `${e.getFullYear()}-${pad(e.getMonth() + 1)}-${pad(e.getDate())}`;
  const eTime = `${pad(e.getHours())}:${pad(e.getMinutes())}`;
  return eDate === sDate
    ? `${startStr} → ${eTime}`
    : `${startStr} → ${eDate} ${eTime}`;
}

const GRADE_DOT_CLASS: Record<AdminUsageGrade, string> = {
  red: "bg-tone-red-solid",
  amber: "bg-tone-amber-solid",
  green: "bg-tone-green-solid",
  gray: "bg-tone-gray",
};

const GRADE_PILL_TONE: Record<AdminUsageGrade, PillTone> = {
  red: "red",
  amber: "amber",
  green: "green",
  gray: "gray",
};

export function usageGradeLabel(
  grade: AdminUsageGrade,
  dict: Dictionary,
): string {
  switch (grade) {
    case "red":
      return dict.adminUsageGradeAttention;
    case "amber":
      return dict.adminUsageGradeWatch;
    case "green":
      return dict.adminUsageGradeHealthy;
    default:
      return dict.adminUsageGradeLowSample;
  }
}

export function usageGradeReasonText(
  reason: string,
  thresholds: AdminUsageThresholds,
  dict: Dictionary,
): string {
  switch (reason) {
    case "insufficient_sample":
      return dict.adminUsageReasonInsufficient(thresholds.min_sample_jobs);
    case "low_gpu_util":
      return dict.adminUsageReasonLowGpu(thresholds.gpu_util_watch_pct);
    case "watch_gpu_util":
      return dict.adminUsageReasonWatchGpu(
        thresholds.gpu_util_watch_pct,
        thresholds.gpu_util_healthy_pct,
      );
    case "high_over_request":
      return dict.adminUsageReasonHighOverReq(thresholds.over_req_watch_pct);
    case "watch_over_request":
      return dict.adminUsageReasonWatchOverReq(
        thresholds.over_req_healthy_pct,
        thresholds.over_req_watch_pct,
      );
    default:
      return reason;
  }
}

export function buildUsageGradeTooltip(
  user: AdminUsageUserSummary,
  thresholds: AdminUsageThresholds,
  dict: Dictionary,
): string {
  if (user.grade_reasons.length > 0) {
    const sep = dict.locale === "zh" ? "；" : "; ";
    return user.grade_reasons
      .map((reason) => usageGradeReasonText(reason, thresholds, dict))
      .join(sep);
  }
  return dict.adminUsageGradeHealthyTip(
    thresholds.gpu_util_healthy_pct,
    thresholds.over_req_healthy_pct,
  );
}

function utilToneClass(
  pct: number | null,
  thresholds: AdminUsageThresholds,
): string {
  if (pct === null) return "text-text-tertiary";
  if (pct < thresholds.gpu_util_watch_pct) return "font-semibold text-tone-red";
  if (pct < thresholds.gpu_util_healthy_pct) return "font-medium text-tone-amber";
  return "text-foreground";
}

function overReqToneClass(
  pct: number | null,
  thresholds: AdminUsageThresholds,
): string {
  if (pct === null) return "text-text-tertiary";
  if (pct >= thresholds.over_req_watch_pct) return "font-semibold text-tone-red";
  if (pct >= thresholds.over_req_healthy_pct) return "font-medium text-tone-amber";
  return "text-text-secondary";
}

function jobStateBadge(
  state: string,
  dict: Dictionary,
): { label: string; tone: PillTone } {
  const upper = state.toUpperCase();
  if (upper.startsWith("RUNNING")) {
    return { label: dict.adminUsageJobStateRunning, tone: "blue" };
  }
  if (upper.startsWith("COMPLETED")) {
    return { label: dict.adminUsageJobStateCompleted, tone: "green" };
  }
  if (upper.startsWith("CANCELLED")) {
    return { label: dict.adminUsageJobStateCancelled, tone: "gray" };
  }
  if (upper.startsWith("TIMEOUT")) {
    return { label: dict.adminUsageJobStateTimeout, tone: "amber" };
  }
  return { label: dict.adminUsageJobStateFailed, tone: "red" };
}

function UsageJobCard({
  job,
  thresholds,
  dict,
}: {
  job: AdminUsageJobDetail;
  thresholds: AdminUsageThresholds;
  dict: Dictionary;
}) {
  const isRunning = job.state.toUpperCase().startsWith("RUNNING");
  const stateMeta = jobStateBadge(job.state, dict);
  const nullCpuTip = isRunning
    ? dict.adminUsageNullCpuRunningTip
    : dict.adminUsageNullCpuTip;

  return (
    <article
      className={cn(
        "flex shrink-0 flex-col gap-2 rounded-[12px] border px-3.5 py-2.5",
        job.is_severe_over_request
          ? "border-tone-amber-solid/40 bg-tone-amber-soft/35"
          : isRunning
            ? "border-tone-blue-solid/35 bg-tone-blue-soft/25"
            : "border-hairline bg-surface-subtle/60",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-mono text-[13px] font-semibold text-foreground">
            #{job.job_id}
          </span>
          <Pill tone={stateMeta.tone}>{stateMeta.label}</Pill>
          <Pill tone="gray" className="font-mono">
            {job.node_id}
          </Pill>
          <Pill tone={job.workload_type === "gpu" ? "blue" : "gray"}>
            {job.workload_type === "gpu"
              ? `${job.gpu_count} GPU${job.gpu_model ? ` · ${job.gpu_model}` : ""}`
              : dict.adminUsageCpuOnlySpec(job.cpus_allocated)}
          </Pill>
          {job.is_severe_over_request && (
            <SimpleTooltip
              content={dict.adminUsageJobOverReqTip(
                formatUsageMinutes(job.timelimit_minutes),
                formatUsageMinutes(job.elapsed_minutes),
                formatUsagePct(job.walltime_fill_pct),
                thresholds.over_req_min_walltime_hours,
                thresholds.over_req_max_fill_pct,
              )}
            >
              <span className="inline-flex cursor-help">
                <Pill tone="amber">{dict.adminUsageJobOverReqBadge}</Pill>
              </span>
            </SimpleTooltip>
          )}
        </div>
        <span className="text-[11.5px] text-text-secondary tabular-nums">
          {formatUsageTimeRange(
            job.started_at,
            job.ended_at,
            job.state,
            dict.adminUsageJobStateRunning,
          )}
        </span>
      </div>

      {/* 5-column flat metrics row */}
      <div className="grid grid-cols-2 gap-x-3 gap-y-1.5 text-[11.5px] tabular-nums sm:grid-cols-5">
        <div>
          <span className="text-text-tertiary">
            {dict.adminUsageMetricGpuUtil}
          </span>
          <div
            className={cn(
              "mt-0.5 text-[12.5px]",
              utilToneClass(job.avg_gpu_util_pct, thresholds),
            )}
          >
            {job.avg_gpu_util_pct === null ? (
              <SimpleTooltip content={dict.adminUsageNullGpuTip}>
                <span className="cursor-help border-b border-dashed border-text-tertiary/40">
                  —
                </span>
              </SimpleTooltip>
            ) : (
              formatUsagePct(job.avg_gpu_util_pct)
            )}
          </div>
        </div>

        <div>
          <span className="text-text-tertiary">
            {dict.adminUsageMetricGpuActive}
          </span>
          <div className="mt-0.5 text-[12.5px] text-foreground">
            {job.active_gpu_ratio_pct === null ? (
              <SimpleTooltip content={dict.adminUsageNullGpuTip}>
                <span className="cursor-help border-b border-dashed border-text-tertiary/40 text-text-tertiary">
                  —
                </span>
              </SimpleTooltip>
            ) : (
              formatUsagePct(job.active_gpu_ratio_pct)
            )}
          </div>
        </div>

        <div>
          <span className="text-text-tertiary">
            {dict.adminUsageMetricVram}
          </span>
          <div className="mt-0.5 text-[12.5px] text-foreground">
            {job.avg_vram_used_gb !== null && job.vram_total_gb !== null ? (
              `${job.avg_vram_used_gb.toFixed(1)}/${Math.round(job.vram_total_gb)}G`
            ) : (
              <SimpleTooltip content={dict.adminUsageNullGpuTip}>
                <span className="cursor-help border-b border-dashed border-text-tertiary/40 text-text-tertiary">
                  —
                </span>
              </SimpleTooltip>
            )}
          </div>
        </div>

        <div>
          <span className="text-text-tertiary">
            {dict.adminUsageJobCpuRssLabel}
          </span>
          <div className="mt-0.5 text-[12.5px] text-foreground">
            {job.effective_cpu_cores !== null ? (
              <>
                {job.effective_cpu_cores.toFixed(1)}/{job.cpus_allocated}c
                <span className="text-text-tertiary">
                  {" "}
                  · {job.max_rss_gb !== null ? `${job.max_rss_gb.toFixed(1)}G` : "—"}
                </span>
              </>
            ) : (
              <SimpleTooltip content={nullCpuTip}>
                <span className="cursor-help border-b border-dashed border-text-tertiary/40 text-text-tertiary">
                  —
                </span>
              </SimpleTooltip>
            )}
          </div>
        </div>

        <div>
          <span className="text-text-tertiary">
            {dict.adminUsageMetricWalltime}
          </span>
          <div className="mt-0.5 text-[12.5px] text-foreground">
            {formatUsagePct(job.walltime_fill_pct)}{" "}
            <span className="text-[11px] text-text-tertiary">
              ({formatUsageMinutes(job.elapsed_minutes)}/
              {formatUsageMinutes(job.timelimit_minutes)})
            </span>
          </div>
        </div>
      </div>

      {/* Fixed single-line SubmitLine command bar with full-command hover tooltip */}
      {job.submit_line && (
        <SimpleTooltip
          content={job.submit_line}
          contentClassName="max-w-[480px] break-all font-mono text-[11.5px]"
        >
          <div>
            <CommandChip
              command={job.submit_line}
              copyLabel={dict.copy}
              copiedLabel={dict.copied}
              className="bg-surface/90"
            />
          </div>
        </SimpleTooltip>
      )}
    </article>
  );
}

export interface AdminUsageOverviewProps {
  dict: Dictionary;
  refreshVersion?: number;
  /** Optional static seed data for SSR/unit tests without network fetches. */
  initialSummary?: AdminUsageSummaryResponse | null;
  initialDetail?: AdminUsageUserDetailResponse | null;
}

export function AdminUsageOverview({
  dict,
  refreshVersion = 0,
  initialSummary = null,
  initialDetail = null,
}: AdminUsageOverviewProps) {
  const [days, setDays] = useState<AdminUsageWindowDays>(
    initialSummary?.window_days ?? 14,
  );
  const [workload, setWorkload] = useState<AdminUsageWorkload>(
    initialSummary?.workload ?? "all",
  );
  const [summary, setSummary] = useState<AdminUsageSummaryResponse | null>(
    initialSummary,
  );
  const [summaryLoading, setSummaryLoading] = useState<boolean>(
    initialSummary === null,
  );
  const [summaryError, setSummaryError] = useState<string | null>(null);

  const [selectedUserId, setSelectedUserId] = useState<string | null>(
    initialDetail?.summary.user_id ?? initialSummary?.users[0]?.user_id ?? null,
  );
  const [userQuery, setUserQuery] = useState<string>("");

  const [detail, setDetail] = useState<AdminUsageUserDetailResponse | null>(
    initialDetail,
  );
  const [detailLoading, setDetailLoading] = useState<boolean>(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const summaryGen = useRef(0);
  const detailGen = useRef(0);

  const loadSummary = useCallback(
    async (
      targetDays: AdminUsageWindowDays,
      targetWorkload: AdminUsageWorkload,
      signal?: AbortSignal,
    ) => {
      const version = ++summaryGen.current;
      setSummaryLoading(true);
      setSummaryError(null);
      try {
        const res = await fetchAdminUsageSummary(
          targetDays,
          targetWorkload,
          signal,
        );
        if (signal?.aborted || version !== summaryGen.current) return;
        setSummary(res);
        setSelectedUserId((prev) => {
          if (prev && res.users.some((u) => u.user_id === prev)) return prev;
          return res.users[0]?.user_id ?? null;
        });
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (version !== summaryGen.current) return;
        setSummaryError(
          err instanceof Error ? err.message : dict.adminUsageLoadError,
        );
      } finally {
        if (!signal?.aborted && version === summaryGen.current) {
          setSummaryLoading(false);
        }
      }
    },
    [dict.adminUsageLoadError],
  );

  useEffect(() => {
    if (
      initialSummary &&
      refreshVersion === 0 &&
      days === initialSummary.window_days &&
      workload === initialSummary.workload
    ) {
      return;
    }
    const controller = new AbortController();
    void loadSummary(days, workload, controller.signal);
    return () => controller.abort();
  }, [days, workload, refreshVersion, initialSummary, loadSummary]);

  const users = summary?.users ?? [];
  const thresholds = summary?.thresholds ?? DEFAULT_USAGE_THRESHOLDS;
  const unavailableNodes = summary?.unavailable_node_ids ?? [];

  const filteredUsers = useMemo(() => {
    const q = userQuery.trim().toLowerCase();
    if (!q) return users;
    return users.filter(
      (u) =>
        u.display_name.toLowerCase().includes(q) ||
        u.user_id.toLowerCase().includes(q),
    );
  }, [users, userQuery]);

  const activeUser: AdminUsageUserSummary | null = useMemo(() => {
    if (filteredUsers.length === 0) return null;
    if (selectedUserId) {
      const exact = filteredUsers.find((u) => u.user_id === selectedUserId);
      if (exact) return exact;
    }
    return filteredUsers[0] ?? null;
  }, [filteredUsers, selectedUserId]);

  const activeUserId = activeUser?.user_id ?? null;
  const summaryMatchesParams =
    summary !== null &&
    summary.window_days === days &&
    summary.workload === workload;

  useEffect(() => {
    if (!summaryMatchesParams) {
      return;
    }
    if (!activeUserId) {
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      return;
    }
    if (
      initialDetail &&
      refreshVersion === 0 &&
      initialDetail.summary.user_id === activeUserId &&
      initialDetail.window_days === days &&
      initialDetail.workload === workload
    ) {
      setDetail(initialDetail);
      return;
    }
    const version = ++detailGen.current;
    const controller = new AbortController();
    setDetailLoading(true);
    setDetailError(null);
    fetchAdminUsageUserDetail(activeUserId, days, workload, controller.signal)
      .then((res) => {
        if (controller.signal.aborted || version !== detailGen.current) return;
        setDetail(res);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (version !== detailGen.current) return;
        setDetailError(
          err instanceof Error ? err.message : dict.adminUsageLoadError,
        );
      })
      .finally(() => {
        if (!controller.signal.aborted && version === detailGen.current) {
          setDetailLoading(false);
        }
      });
    return () => controller.abort();
  }, [
    summaryMatchesParams,
    activeUserId,
    days,
    workload,
    refreshVersion,
    initialDetail,
    dict.adminUsageLoadError,
  ]);

  const detailMatchesActive =
    detail !== null &&
    activeUser !== null &&
    detail.summary.user_id === activeUser.user_id &&
    detail.window_days === days &&
    detail.workload === workload;

  const inspectorUser = detailMatchesActive ? detail.summary : activeUser;
  const inspectorJobs = detailMatchesActive ? detail.jobs : [];

  return (
    <section
      className="overflow-hidden rounded-[var(--radius-lg)] border border-hairline bg-surface shadow-[var(--shadow-card)]"
      aria-label={dict.adminUsageTitle}
    >
      {/* Unified Level-1 Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-hairline px-5 py-3.5">
        <div className="flex flex-wrap items-center gap-2">
          <Activity
            size={16}
            className="text-tone-blue"
            aria-hidden="true"
          />
          <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
            {dict.adminUsageTitle}
          </h2>
          <InfoTooltip content={dict.adminUsageScopeTooltip} />
          {unavailableNodes.length > 0 && (
            <Pill tone="amber">
              {dict.adminUsagePartialOutage(unavailableNodes)}
            </Pill>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <SegmentedControl
            ariaLabel={dict.adminUsageFilterAria}
            value={workload}
            onChange={setWorkload}
            options={[
              { value: "all", label: dict.adminUsageWorkloadAll },
              { value: "gpu", label: dict.adminUsageWorkloadGpu },
              { value: "cpu", label: dict.adminUsageWorkloadCpu },
            ]}
          />
          <SegmentedControl
            ariaLabel={dict.adminUsageWindowAria}
            tabular
            value={days}
            onChange={setDays}
            options={[
              { value: 7, label: "7d" },
              { value: 14, label: "14d" },
              { value: 30, label: "30d" },
            ]}
          />
        </div>
      </div>

      {summaryError ? (
        <div className="p-5">
          <div
            role="alert"
            className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3.5 py-2.5 text-[13px] text-tone-red"
          >
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span>{summaryError}</span>
          </div>
        </div>
      ) : summaryLoading && users.length === 0 ? (
        <div className="p-5">
          <EmptyState>{dict.adminUsageLoading}</EmptyState>
        </div>
      ) : users.length === 0 ? (
        <div className="p-5">
          <EmptyState>{dict.adminUsageNoUsers}</EmptyState>
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-12">
          {/* Left Master List — uniform row format, bounded height with optional search */}
          <div className="flex flex-col border-b border-hairline lg:col-span-5 lg:max-h-[600px] lg:border-r lg:border-b-0">
            {users.length > 6 && (
              <div className="border-b border-hairline/70 px-3.5 py-2.5">
                <Input
                  type="text"
                  value={userQuery}
                  onChange={(e) => setUserQuery(e.target.value)}
                  placeholder={dict.adminUsageSearchPlaceholder(users.length)}
                  className="h-8 text-[12.5px]"
                />
              </div>
            )}

            {filteredUsers.length === 0 ? (
              <div className="p-5 text-center text-[13px] text-text-secondary">
                {dict.adminUsageNoMatches}
              </div>
            ) : (
              <div className="flex flex-1 flex-col divide-y divide-hairline/60 overflow-y-auto">
                {filteredUsers.map((user) => {
                  const selected = activeUser?.user_id === user.user_id;
                  const label = user.display_name || user.user_id;
                  const tooltip = buildUsageGradeTooltip(user, thresholds, dict);
                  return (
                    <button
                      key={user.user_id}
                      type="button"
                      aria-pressed={selected}
                      onClick={() => setSelectedUserId(user.user_id)}
                      className={cn(
                        "flex w-full cursor-pointer items-center justify-between gap-3 border-0 px-4 py-3 text-left transition-colors",
                        selected
                          ? "bg-tone-blue-soft/60"
                          : "bg-transparent hover:bg-surface-subtle/70",
                      )}
                    >
                      <div className="flex min-w-0 flex-1 items-center gap-2.5">
                        <SimpleTooltip content={tooltip}>
                          <span
                            className={cn(
                              "size-2.5 shrink-0 rounded-full",
                              GRADE_DOT_CLASS[user.grade] ?? GRADE_DOT_CLASS.gray,
                            )}
                            aria-hidden="true"
                          />
                        </SimpleTooltip>
                        <div className="min-w-0 flex-1">
                          <div className="truncate text-[13.5px] font-semibold text-foreground">
                            {label}
                          </div>
                          <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11.5px] text-text-secondary tabular-nums">
                            <span>
                              {formatUsageHours(user.gpu_hours)}{" "}
                              {dict.adminUsageGpuHoursUnit}
                            </span>
                            <span className="text-text-tertiary">·</span>
                            <span
                              className={utilToneClass(
                                user.avg_gpu_util_pct,
                                thresholds,
                              )}
                            >
                              {dict.adminUsageRowGpuLabel}{" "}
                              {formatUsagePct(user.avg_gpu_util_pct)}
                            </span>
                            <span className="text-text-tertiary">·</span>
                            <span
                              className={overReqToneClass(
                                user.severe_over_req_pct,
                                thresholds,
                              )}
                            >
                              {dict.adminUsageRowOverReqLabel}{" "}
                              {formatUsagePct(user.severe_over_req_pct)}
                            </span>
                          </div>
                        </div>
                      </div>

                      <div className="flex shrink-0 items-center gap-1.5 text-[11.5px] text-text-secondary tabular-nums">
                        <span>
                          {dict.adminUsageJobsCount(user.qualifying_job_count)}
                        </span>
                        <ChevronRight
                          size={14}
                          aria-hidden="true"
                          className={cn(
                            selected ? "text-tone-blue" : "text-text-tertiary",
                          )}
                        />
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          {/* Right Live Inspector */}
          <div className="flex flex-col gap-3 p-4 lg:col-span-7 lg:max-h-[600px]">
            {inspectorUser && (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <h3 className="m-0 text-[15.5px] font-[650] text-foreground">
                      {inspectorUser.display_name || inspectorUser.user_id}
                    </h3>
                    <SimpleTooltip
                      content={buildUsageGradeTooltip(
                        inspectorUser,
                        thresholds,
                        dict,
                      )}
                    >
                      <span className="inline-flex cursor-help">
                        <Pill tone={GRADE_PILL_TONE[inspectorUser.grade] ?? "gray"}>
                          {usageGradeLabel(inspectorUser.grade, dict)}
                        </Pill>
                      </span>
                    </SimpleTooltip>
                  </div>
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[12px] text-text-secondary tabular-nums">
                    <span>
                      {formatUsageHours(inspectorUser.gpu_hours)}{" "}
                      {dict.adminUsageGpuHoursUnit}
                    </span>
                    <span className="text-text-tertiary">·</span>
                    <span>
                      {formatUsageHours(inspectorUser.cpu_core_hours)}{" "}
                      {dict.adminUsageCoreHoursUnit}
                    </span>
                    <span className="text-text-tertiary">·</span>
                    <span>
                      {dict.adminUsageJobsCount(inspectorUser.qualifying_job_count)}
                    </span>
                  </div>
                </div>

                {/* Compact 6-Metric Symmetrical Ribbon — every ratio shows basis sub-line + tooltip */}
                <div className="grid grid-cols-3 divide-x divide-y divide-hairline/60 overflow-hidden rounded-[10px] border border-hairline bg-surface-subtle/50 text-center tabular-nums sm:grid-cols-6 sm:divide-y-0">
                  {[
                    {
                      label: dict.adminUsageMetricGpuUtilShort,
                      val: formatUsagePct(inspectorUser.avg_gpu_util_pct),
                      sub:
                        inspectorUser.gpu_job_count > 0
                          ? `${inspectorUser.gpu_metrics_job_count}/${inspectorUser.gpu_job_count}`
                          : "—",
                      cls: utilToneClass(
                        inspectorUser.avg_gpu_util_pct,
                        thresholds,
                      ),
                      tip: dict.adminUsageMetricGpuUtilTip,
                    },
                    {
                      label: dict.adminUsageMetricGpuActiveShort,
                      val: formatUsagePct(inspectorUser.active_gpu_ratio_pct),
                      sub:
                        inspectorUser.gpu_metrics_job_count > 0
                          ? dict.adminUsageJobsCount(
                              inspectorUser.gpu_metrics_job_count,
                            )
                          : "—",
                      cls: "text-foreground",
                      tip: dict.adminUsageMetricGpuActiveTip,
                    },
                    {
                      label: dict.adminUsageMetricVram,
                      val: formatUsagePct(inspectorUser.avg_vram_pct),
                      sub:
                        inspectorUser.gpu_metrics_job_count > 0
                          ? dict.adminUsageMetricVramSub
                          : "—",
                      cls: "text-foreground",
                      tip: dict.adminUsageMetricVramTip,
                    },
                    {
                      label: dict.adminUsageMetricCpuUtilShort,
                      val: formatUsagePct(inspectorUser.avg_cpu_util_pct),
                      sub: dict.adminUsageJobsCount(
                        inspectorUser.qualifying_job_count,
                      ),
                      cls: "text-foreground",
                      tip: dict.adminUsageMetricCpuUtilTip,
                    },
                    {
                      label: dict.adminUsageMetricWalltimeShort,
                      val: formatUsagePct(inspectorUser.median_walltime_fill_pct),
                      sub: dict.adminUsageMetricWalltimeSub(
                        inspectorUser.completed_job_count,
                      ),
                      cls: "text-foreground",
                      tip: dict.adminUsageMetricWalltimeTip,
                    },
                    {
                      label: dict.adminUsageMetricOverReqShort,
                      val: formatUsagePct(inspectorUser.severe_over_req_pct),
                      sub:
                        inspectorUser.severe_over_req_total > 0
                          ? `${inspectorUser.severe_over_req_count}/${inspectorUser.severe_over_req_total}`
                          : "—",
                      cls: overReqToneClass(
                        inspectorUser.severe_over_req_pct,
                        thresholds,
                      ),
                      tip: dict.adminUsageMetricOverReqTip(
                        thresholds.over_req_min_walltime_hours,
                        thresholds.over_req_max_fill_pct,
                      ),
                    },
                  ].map((metric) => (
                    <SimpleTooltip key={metric.label} content={metric.tip}>
                      <div className="cursor-help px-1.5 py-2 transition-colors hover:bg-surface-hover/70">
                        <div className="inline-block border-b border-dashed border-text-tertiary/40 text-[11px] text-text-secondary">
                          {metric.label}
                        </div>
                        <div
                          className={cn(
                            "mt-0.5 text-[14.5px] font-bold leading-tight",
                            metric.cls,
                          )}
                        >
                          {metric.val}
                        </div>
                        <div className="mt-0.5 text-[11px] text-text-tertiary">
                          {metric.sub}
                        </div>
                      </div>
                    </SimpleTooltip>
                  ))}
                </div>

                {/* Per-user Jobs & SubmitLine Drill-Down */}
                {detailError ? (
                  <div
                    role="alert"
                    className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12.5px] text-tone-red"
                  >
                    <AlertTriangle size={14} aria-hidden="true" />
                    <span>{detailError}</span>
                  </div>
                ) : (detailLoading || !summaryMatchesParams) && !detailMatchesActive ? (
                  <div className="py-8 text-center text-[13px] text-text-secondary">
                    {dict.adminUsageLoadingJobs}
                  </div>
                ) : inspectorJobs.length === 0 ? (
                  <div className="py-8 text-center text-[13px] text-text-secondary">
                    {dict.adminUsageNoJobs}
                  </div>
                ) : (
                  <div className="flex flex-1 flex-col gap-2 overflow-y-auto pr-0.5">
                    {inspectorJobs.map((job) => (
                      <UsageJobCard
                        key={`${job.node_id}:${job.job_id}`}
                        job={job}
                        thresholds={thresholds}
                        dict={dict}
                      />
                    ))}
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}

import { useMemo } from "react";
import { Clock, ShieldAlert, Wrench } from "lucide-react";
import { gpuStatePillMeta } from "@/components/WorkstationCard";
import { Pill } from "@/components/ui/pill";
import { SimpleTooltip } from "@/components/ui/tooltip";
import type { Dictionary } from "@/i18n/dictionary";
import { leaseCopy } from "@/i18n/leases";
import { cn } from "@/lib/utils";
import type {
  DrawerSelection,
  NodeStatusView,
  PublicJobView,
} from "@/types/api";
import { formatClockTime, formatEtaWindow, formatMinutes } from "@/utils/format";
import {
  formatMaintDateTime,
  formatMaintRange,
  selectPrimaryMaintenanceWindow,
} from "@/utils/maintenance";
import { isCpuOnlyJob } from "@/utils/resourceColors";

const HORIZON_LADDER_HOURS = [
  4, 8, 12, 24, 36, 48, 72, 96, 120, 144, 168, 240, 336,
] as const;

export const TIMELINE_AUTOSCALE_MAX_MINUTES = 7 * 24 * 60;

interface TimelineSegment {
  id: string;
  kind: "batch" | "dev" | "reserved" | "projected" | "external" | "unavailable";
  startPct: number;
  widthPct: number;
  clippedRight?: boolean;
  label: string;
  subLabel: string;
  tooltipLines: string[];
  selection: DrawerSelection;
}

interface PlannedSegment {
  id: string;
  gpuIndex: number;
  kind: TimelineSegment["kind"];
  startMin: number;
  endMin: number;
  label: string;
  subLabel: string;
  tooltipLines: string[];
  selection: DrawerSelection;
}

interface GpuTimelineProps {
  node: NodeStatusView;
  referenceTimeIso: string;
  dict: Dictionary;
  onSelect: (selection: DrawerSelection) => void;
}

const SEGMENT_KIND_CLASSES: Record<TimelineSegment["kind"], string> = {
  batch: "border-0 bg-tone-blue-solid text-white",
  dev: "border-0 bg-tone-teal-solid text-white",
  reserved: "border-0 bg-tone-purple-solid text-white",
  external: "border border-tone-red-solid bg-tone-red-soft text-tone-red",
  unavailable: "border-0 bg-tone-gray-soft text-tone-gray",
  projected:
    "border-[1.5px] border-dashed border-tone-blue bg-tone-blue-soft text-tone-blue",
};

function minutesBetween(startMs: number, endMs: number): number {
  return (endMs - startMs) / 60000;
}

export function pickHorizonHours(maxSpanMinutes: number, hasActivity: boolean): number {
  if (!hasActivity || !Number.isFinite(maxSpanMinutes) || maxSpanMinutes <= 0) {
    return 12;
  }
  const spanHours = maxSpanMinutes / 60;
  for (const candidate of HORIZON_LADDER_HOURS) {
    if (spanHours <= candidate) return candidate;
  }
  // Beyond 14d (336h), step cleanly in multiples of 4d (96h) so 4 ticks are exact integers.
  return Math.ceil(spanHours / 96) * 96;
}

export function buildTimelineTicks(
  horizonHours: number,
  nowLabel: string,
): Array<{ pct: number; label: string }> {
  if (horizonHours <= 48) {
    const steps = 4;
    return Array.from({ length: steps + 1 }, (_, i) => {
      const hours = Math.round((horizonHours / steps) * i);
      return {
        pct: (i / steps) * 100,
        label: i === 0 ? nowLabel : `+${hours}h`,
      };
    });
  }

  const totalDays = Math.round(horizonHours / 24);
  let stepDays = 1;
  if (totalDays > 14) {
    stepDays = Math.max(1, Math.round(totalDays / 4));
  } else if (totalDays === 6 || totalDays === 10 || totalDays === 14) {
    stepDays = 2;
  }

  const steps = Math.max(1, Math.round(totalDays / stepDays));
  return Array.from({ length: steps + 1 }, (_, i) => {
    const days = stepDays * i;
    return {
      pct: (i / steps) * 100,
      label: i === 0 ? nowLabel : `+${days}d`,
    };
  });
}

export function GpuTimeline({
  node,
  referenceTimeIso,
  dict,
  onSelect,
}: GpuTimelineProps) {
  const nowMs = useMemo(() => {
    const parsed = new Date(referenceTimeIso).getTime();
    return Number.isNaN(parsed) ? Date.now() : parsed;
  }, [referenceTimeIso]);

  const maintWindow = useMemo(
    () =>
      selectPrimaryMaintenanceWindow(node.maintenance_windows, referenceTimeIso),
    [node.maintenance_windows, referenceTimeIso],
  );

  const { laneSegments, offTimelineJobs, ticks, maintGeometry, minsUntilMaint } =
    useMemo(() => {
    const segmentsByGpu = new Map<number, TimelineSegment[]>();
    const laneBusyUntilMin = new Map<number, number>();
    const planned: PlannedSegment[] = [];

    for (const gpu of node.gpus) {
      segmentsByGpu.set(gpu.index, []);
      laneBusyUntilMin.set(gpu.index, 0);
    }

    const isOnline = node.health === "online";
    const gpuQueue = node.queue.filter((job) => !isCpuOnlyJob(job));
    const projected = new Set<PublicJobView>();
    const plannedPending: Array<{
      job: PublicJobView;
      startMin: number;
      segments: PlannedSegment[];
    }> = [];
    let maxSpanMin = 0;
    let hasTimedActivity = false;

    if (isOnline) {
      // 1. Plan running GPU jobs (solid blue for batch, solid teal for interactive/dev).
      // Jobs with >7d remaining fill their lane to 100% without stretching the dynamic axis.
      for (const job of node.running_jobs) {
        if (isCpuOnlyJob(job) || job.allocated_gpu_indices.length === 0) continue;
        const remaining = Math.max(
          15,
          job.remaining_minutes ??
            Math.max(15, job.walltime_limit_minutes - job.elapsed_minutes),
        );
        const kind =
          job.qos === "dev" || job.badges.includes("Interactive Lease")
            ? "dev"
            : "batch";
        const gpuLabel = `${job.gpu_count} GPU`;
        const durationLabel = formatMinutes(remaining);
        if (remaining <= TIMELINE_AUTOSCALE_MAX_MINUTES) {
          hasTimedActivity = true;
          maxSpanMin = Math.max(maxSpanMin, remaining);
        }

        for (const gpuIdx of job.allocated_gpu_indices) {
          if (!segmentsByGpu.has(gpuIdx)) continue;
          planned.push({
            id: `run-${job.job_id}-${gpuIdx}`,
            gpuIndex: gpuIdx,
            kind,
            startMin: 0,
            endMin: remaining,
            label: `#${job.job_id} · ${job.owner.display_name}`,
            subLabel: durationLabel,
            tooltipLines: [
              `#${job.job_id} · ${job.owner.display_name}`,
              `${gpuLabel} · ${dict.drawerTimeLeft(durationLabel)}`,
            ],
            selection: {
              kind: "job",
              nodeId: node.node_id,
              jobId: job.job_id,
            },
          });
          laneBusyUntilMin.set(
            gpuIdx,
            Math.max(laneBusyUntilMin.get(gpuIdx) ?? 0, remaining),
          );
        }
      }

      // 2. Plan queued GPU jobs with estimated_start_at != null (all-or-nothing multi-GPU).
      // Jobs starting beyond 7d or exceeding 7d duration never stretch the axis past 7d.
      for (const job of gpuQueue) {
        if (!job.estimated_start_at) continue;
        const estMs = new Date(job.estimated_start_at).getTime();
        const startMin = Math.max(0, minutesBetween(nowMs, estMs));
        if (!Number.isFinite(startMin)) continue;

        const durationMin = Math.max(20, job.walltime_limit_minutes);

        const sortedLanes = [...node.gpus]
          .filter(
            (g) =>
              g.state !== "externally_occupied" &&
              g.state !== "reserved" &&
              g.state !== "offline" &&
              g.state !== "unknown",
          )
          .sort(
            (a, b) =>
              (laneBusyUntilMin.get(a.index) ?? 0) -
              (laneBusyUntilMin.get(b.index) ?? 0),
          );
        const chosen = sortedLanes.slice(0, job.gpu_count);
        if (chosen.length !== job.gpu_count) continue;

        // Multi-GPU gang start: all requested lanes start together once the last chosen lane frees.
        const gangBusyUntil = chosen.reduce(
          (acc, gpu) => Math.max(acc, laneBusyUntilMin.get(gpu.index) ?? 0),
          0,
        );
        const actualStartMin = Math.max(startMin, gangBusyUntil);
        const actualEndMin = actualStartMin + durationMin;

        if (actualStartMin < TIMELINE_AUTOSCALE_MAX_MINUTES) {
          if (durationMin <= TIMELINE_AUTOSCALE_MAX_MINUTES) {
            hasTimedActivity = true;
            maxSpanMin = Math.max(
              maxSpanMin,
              Math.min(actualEndMin, TIMELINE_AUTOSCALE_MAX_MINUTES),
            );
          } else if (actualStartMin > 0) {
            hasTimedActivity = true;
            maxSpanMin = Math.max(
              maxSpanMin,
              Math.min(actualStartMin + 60, TIMELINE_AUTOSCALE_MAX_MINUTES),
            );
          }
        }

        const etaText = formatEtaWindow(job.estimated_start_at, referenceTimeIso);
        const etaClock = formatClockTime(job.estimated_start_at);
        const durText = formatMinutes(job.walltime_limit_minutes);
        const jobSegments: PlannedSegment[] = [];

        for (const laneGpu of chosen) {
          jobSegments.push({
            id: `proj-${job.job_id}-${laneGpu.index}`,
            gpuIndex: laneGpu.index,
            kind: "projected",
            startMin: actualStartMin,
            endMin: actualEndMin,
            label: `#${job.job_id} · ${job.owner.display_name}`,
            subLabel: etaText ? `${etaText} · ${job.gpu_count}G` : `${job.gpu_count}G`,
            tooltipLines: [
              `#${job.job_id} · ${job.owner.display_name}`,
              `${job.gpu_count} GPU · ${durText}`,
              `${dict.drawerEstimatedStart}: ${etaText ?? "—"} (${etaClock})`,
            ],
            selection: {
              kind: "job",
              nodeId: node.node_id,
              jobId: job.job_id,
            },
          });
          laneBusyUntilMin.set(laneGpu.index, actualEndMin);
        }
        plannedPending.push({
          job,
          startMin: actualStartMin,
          segments: jobSegments,
        });
      }
    }

      // Include active/upcoming maintenance window (within 7d) in auto-scaling horizon
      let maintStartMin: number | null = null;
      let maintEndMin: number | null = null;
      if (maintWindow) {
        const sMin = minutesBetween(nowMs, new Date(maintWindow.start_time).getTime());
        const eMin = minutesBetween(nowMs, new Date(maintWindow.end_time).getTime());
        if (Number.isFinite(eMin) && eMin > 0) {
          maintStartMin = Math.max(0, Number.isFinite(sMin) ? sMin : 0);
          maintEndMin = eMin;
          if (maintStartMin < TIMELINE_AUTOSCALE_MAX_MINUTES) {
            hasTimedActivity = true;
            maxSpanMin = Math.max(
              maxSpanMin,
              Math.min(eMin + 60, TIMELINE_AUTOSCALE_MAX_MINUTES),
            );
          }
        }
      }

    const horizonHours = pickHorizonHours(maxSpanMin, hasTimedActivity);
    const horizonMinutes = horizonHours * 60;

    // Only project pending jobs whose gang start fits inside the resolved horizon.
    for (const entry of plannedPending) {
      if (entry.startMin < horizonMinutes) {
        projected.add(entry.job);
        planned.push(...entry.segments);
      }
    }

    // 3. Place non-online / externally occupied lane markers.
    for (const gpu of node.gpus) {
      const list = segmentsByGpu.get(gpu.index) ?? [];
      if (!isOnline) {
        const label = gpuStatePillMeta(gpu.state, dict).label;
        list.push({
          id: `unavail-${gpu.index}`,
          kind: "unavailable",
          startPct: 0,
          widthPct: 100,
          label,
          subLabel: "",
          tooltipLines: [`GPU ${gpu.index} · ${label}`],
          selection: { kind: "gpu", nodeId: node.node_id, gpuIndex: gpu.index },
        });
      } else if (gpu.state === "externally_occupied") {
        list.push({
          id: `ext-${gpu.index}`,
          kind: "external",
          startPct: 0,
          widthPct: 35,
          label: dict.stateExternal,
          subLabel: "",
          tooltipLines: [`GPU ${gpu.index} · ${dict.stateExternal}`],
          selection: { kind: "gpu", nodeId: node.node_id, gpuIndex: gpu.index },
        });
      }
      segmentsByGpu.set(gpu.index, list);
    }

    // 4. Convert planned segments into percentage positions with minimum clickable floor.
    for (const seg of planned) {
      const list = segmentsByGpu.get(seg.gpuIndex);
      if (!list) continue;
      const clippedRight = seg.endMin > horizonMinutes;
      const startPct = Math.min(96, Math.max(0, (seg.startMin / horizonMinutes) * 100));
      const rawWidthPct = ((seg.endMin - seg.startMin) / horizonMinutes) * 100;
      const widthPct = clippedRight
        ? Math.max(4, 100 - startPct)
        : Math.max(4, Math.min(100 - startPct, rawWidthPct));
      list.push({
        id: seg.id,
        kind: seg.kind,
        startPct,
        widthPct,
        clippedRight,
        label: seg.label,
        subLabel: clippedRight && seg.subLabel ? `${seg.subLabel} →` : seg.subLabel,
        tooltipLines: seg.tooltipLines,
        selection: seg.selection,
      });
    }

    let geometry: { startPct: number; widthPct: number } | null = null;
    if (
      maintStartMin !== null &&
      maintEndMin !== null &&
      maintStartMin < horizonMinutes
    ) {
      const startPct = Math.min(
        98,
        Math.max(0, (maintStartMin / horizonMinutes) * 100),
      );
      const endPct = Math.min(100, (maintEndMin / horizonMinutes) * 100);
      geometry = {
        startPct,
        widthPct: Math.max(1.8, endPct - startPct),
      };
    }

    return {
      laneSegments: segmentsByGpu,
      offTimelineJobs: gpuQueue.filter((job) => !projected.has(job)),
      ticks: buildTimelineTicks(horizonHours, dict.timelineNow),
      maintGeometry: geometry,
      minsUntilMaint: maintStartMin !== null ? Math.round(maintStartMin) : null,
    };
  }, [node, nowMs, referenceTimeIso, dict, maintWindow]);

  return (
    <section
      className="flex flex-col gap-[18px] rounded-[var(--radius-xl)] border border-hairline bg-surface px-6 pt-[22px] pb-5 shadow-[var(--shadow-card)]"
      aria-label={dict.timelineTitle}
    >
      {/* Calm header: title, legend, and on-demand maintenance countdown pill */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3.5">
          <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
            {dict.timelineTitle}
          </h2>
          <div className="flex flex-wrap items-center gap-4 text-[12px] text-text-secondary">
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2 w-3 rounded-[3px] bg-tone-blue-solid" aria-hidden="true" />
              {dict.legendRunning}
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2 w-3 rounded-[3px] bg-tone-teal-solid" aria-hidden="true" />
              {dict.legendDev}
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span
                className="h-2 w-3 rounded-[3px] border-[1.5px] border-dashed border-tone-blue bg-tone-blue-soft"
                aria-hidden="true"
              />
              {dict.legendProjected}
            </span>
            {maintWindow && (
              <span className="inline-flex items-center gap-1.5 font-medium text-tone-purple">
                <span
                  className="h-2 w-3 rounded-[3px] border border-tone-purple-solid bg-tone-purple-fill"
                  aria-hidden="true"
                />
                {dict.legendMaintenance}
              </span>
            )}
          </div>
        </div>

        {maintWindow && (
          <Pill tone="purple" className="tabular-nums">
            <Clock size={12} aria-hidden="true" />
            {maintWindow.state === "ACTIVE"
              ? dict.maintActiveBadge
              : dict.maintInShort(formatMinutes(minsUntilMaint ?? 0))}
          </Pill>
        )}
      </div>

      <div className="grid grid-cols-[92px_1fr] items-end gap-3.5 max-[640px]:grid-cols-[68px_1fr] max-[640px]:gap-2.5">
        <div />
        <div className="relative h-[22px] tabular-nums">
          {ticks.map((tick, idx) => (
            <span
              key={tick.label}
              className={cn(
                "absolute bottom-0 whitespace-nowrap text-[11.5px]",
                idx === 0
                  ? "translate-x-0 font-[650] text-foreground"
                  : idx === ticks.length - 1
                    ? "-translate-x-full font-medium text-text-tertiary"
                    : "-translate-x-1/2 font-medium text-text-tertiary",
              )}
              style={{ left: `${tick.pct}%` }}
            >
              {tick.label}
            </span>
          ))}
        </div>
      </div>

      <div className="flex flex-col gap-3">
        {node.gpus.map((gpu) => {
          const segments = laneSegments.get(gpu.index) ?? [];
          const stateMeta = gpuStatePillMeta(gpu.state, dict);

          return (
            <div
              key={gpu.index}
              className="grid grid-cols-[92px_1fr] items-center gap-3.5 max-[640px]:grid-cols-[68px_1fr] max-[640px]:gap-2.5"
            >
              <button
                type="button"
                className="flex flex-col items-start border-0 bg-transparent px-0.5 py-1 text-left"
                onClick={() =>
                  onSelect({
                    kind: "gpu",
                    nodeId: node.node_id,
                    gpuIndex: gpu.index,
                  })
                }
              >
                <span className="text-[13.5px] font-[650] text-foreground tabular-nums">
                  GPU {gpu.index}
                </span>
                <span className="text-[11.5px] text-text-tertiary">
                  {stateMeta.label}
                </span>
              </button>

              <div className="relative h-[52px] overflow-hidden rounded-[12px] border border-hairline bg-surface-subtle">
                {ticks.slice(1, -1).map((tick) => (
                  <span
                    key={tick.pct}
                    className="pointer-events-none absolute inset-y-0 w-px bg-hairline"
                    style={{ left: `${tick.pct}%` }}
                    aria-hidden="true"
                  />
                ))}

                {maintWindow && maintGeometry && (
                  <SimpleTooltip
                    content={
                      <div className="flex flex-col gap-0.5 tabular-nums">
                        <span className="font-semibold text-tone-purple">
                          {dict.maintBlockedZoneTitle}
                        </span>
                        <span className="text-foreground">
                          {formatMaintRange(
                            maintWindow.start_time,
                            maintWindow.end_time,
                          )}{" "}
                          ({formatMinutes(maintWindow.duration_minutes)})
                        </span>
                        {maintWindow.reason && (
                          <span className="text-text-secondary">
                            {maintWindow.reason}
                          </span>
                        )}
                      </div>
                    }
                  >
                    <div
                      className="absolute inset-y-0 z-[1] border-l-2 border-dashed border-tone-purple-solid"
                      style={{
                        left: `${maintGeometry.startPct}%`,
                        width: `${maintGeometry.widthPct}%`,
                        minWidth: "10px",
                        backgroundImage:
                          "repeating-linear-gradient(-45deg, rgba(175,82,222,0.22), rgba(175,82,222,0.22) 5px, rgba(175,82,222,0.06) 5px, rgba(175,82,222,0.06) 10px)",
                      }}
                    />
                  </SimpleTooltip>
                )}

                {segments.length === 0 ? (
                  <button
                    type="button"
                    className="absolute inset-0 z-0 flex w-full items-center border-0 bg-transparent pl-3.5 text-left text-[12.5px] font-medium text-tone-green"
                    onClick={() =>
                      onSelect({
                        kind: "gpu",
                        nodeId: node.node_id,
                        gpuIndex: gpu.index,
                      })
                    }
                  >
                    {dict.stateFree}
                  </button>
                ) : (
                  segments.map((seg) => {
                    const showSubLabel = Boolean(seg.subLabel) && seg.widthPct >= 14;
                    const showLabel = seg.widthPct >= 6;
                    return (
                      <SimpleTooltip
                        key={seg.id}
                        content={
                          <div className="flex flex-col gap-0.5 tabular-nums">
                            {seg.tooltipLines.map((line, i) => (
                              <span
                                key={i}
                                className={
                                  i === 0
                                    ? "font-semibold text-foreground"
                                    : "text-text-secondary"
                                }
                              >
                                {line}
                              </span>
                            ))}
                          </div>
                        }
                      >
                        <button
                          type="button"
                          aria-label={seg.tooltipLines.join(" · ")}
                          className={cn(
                            "absolute inset-y-1.5 z-[2] flex items-center justify-between gap-2 overflow-hidden text-[12.5px] font-semibold whitespace-nowrap transition-[transform,filter] duration-150 hover:-translate-y-px hover:brightness-[1.04]",
                            seg.clippedRight ? "rounded-l-[9px] rounded-r-[3px]" : "rounded-[9px]",
                            showLabel ? "px-[11px]" : "px-1",
                            SEGMENT_KIND_CLASSES[seg.kind],
                          )}
                          style={{
                            left: `${seg.startPct}%`,
                            width: `${seg.widthPct}%`,
                          }}
                          onClick={() => onSelect(seg.selection)}
                        >
                          {showLabel && <span className="truncate">{seg.label}</span>}
                          {showSubLabel && (
                            <span className="shrink-0 text-[11.5px] opacity-88 tabular-nums">
                              {seg.subLabel}
                            </span>
                          )}
                        </button>
                      </SimpleTooltip>
                    );
                  })
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* On-demand maintenance footer: Maint pill aligned to cutoff + aligned scheduling hint below */}
      {maintWindow && (
        <div className="-mt-1.5 flex flex-col gap-1.5">
          {maintGeometry && (
            <div className="grid grid-cols-[92px_1fr] items-start gap-3.5 max-[640px]:grid-cols-[68px_1fr] max-[640px]:gap-2.5">
              <div />
              <div className="relative h-[24px] tabular-nums">
                <SimpleTooltip
                  content={
                    <div className="flex flex-col gap-0.5 tabular-nums">
                      <span className="font-semibold text-tone-purple">
                        {dict.maintBlockedZoneTitle}
                      </span>
                      <span className="text-foreground">
                        {formatMaintRange(
                          maintWindow.start_time,
                          maintWindow.end_time,
                        )}{" "}
                        ({formatMinutes(maintWindow.duration_minutes)})
                      </span>
                      {maintWindow.reason && (
                        <span className="text-text-secondary">
                          {maintWindow.reason}
                        </span>
                      )}
                    </div>
                  }
                >
                  <span
                    className="absolute top-0 inline-flex -translate-x-1/2 cursor-default items-center gap-1 rounded-full bg-tone-purple-solid px-2 py-0.5 text-[10.5px] font-semibold whitespace-nowrap text-white shadow-xs"
                    style={{
                      left: `${Math.min(90, Math.max(10, maintGeometry.startPct))}%`,
                    }}
                  >
                    <Wrench size={10} aria-hidden="true" />
                    {dict.maintPillLabel(
                      formatMaintDateTime(maintWindow.start_time),
                    )}
                  </span>
                </SimpleTooltip>
              </div>
            </div>
          )}

          <div className="grid grid-cols-[92px_1fr] items-start gap-3.5 max-[640px]:grid-cols-[68px_1fr] max-[640px]:gap-2.5">
            <div />
            <div className="inline-flex items-start gap-1.5 text-[12px] text-tone-purple tabular-nums">
              <ShieldAlert size={13} className="mt-0.5 shrink-0" aria-hidden="true" />
              <span>
                {maintWindow.state === "ACTIVE"
                  ? dict.maintTimelineActiveHint(
                      formatMaintDateTime(maintWindow.end_time),
                    )
                  : dict.maintTimelineHint(
                      formatMaintDateTime(maintWindow.start_time),
                      formatMinutes(minsUntilMaint ?? 0),
                    )}
              </span>
            </div>
          </div>
        </div>
      )}

      {offTimelineJobs.length > 0 && (
        <div className="flex flex-wrap items-center gap-2.5 border-t border-hairline pt-3.5">
          <span className="whitespace-nowrap text-[12px] font-semibold text-text-tertiary">
            {offTimelineJobs.some((job) => job.estimated_start_at)
              ? dict.timelineOffScreenTitle
              : dict.timelineUnscheduledTitle}
          </span>
          {offTimelineJobs.map((job) => (
            <button
              key={job.job_id}
              type="button"
              className={cn(
                "inline-flex items-center gap-2 rounded-full border border-dashed border-strong bg-surface-subtle px-3 py-[7px] text-[12.5px] text-foreground transition-colors duration-150 hover:border-tone-blue-solid hover:bg-surface-hover",
                job.estimated_start_at && "max-w-full flex-wrap rounded-xl",
              )}
              onClick={() =>
                onSelect({
                  kind: "job",
                  nodeId: node.node_id,
                  jobId: job.job_id,
                })
              }
            >
              <span className="font-mono">#{job.job_id}</span>
              <span>{job.owner.display_name}</span>
              <Pill tone="gray" className="tabular-nums">
                {job.gpu_count} GPU
              </Pill>
              {job.queue_position !== null && (
                <span className="text-text-tertiary tabular-nums">
                  #{job.queue_position}
                </span>
              )}
              {job.estimated_start_at && (
                <span className="whitespace-nowrap tabular-nums text-tone-blue">
                  {formatEtaWindow(job.estimated_start_at, referenceTimeIso)}
                </span>
              )}
              {job.badges.map((badge) => (
                <Pill key={badge} tone={badge === "Interactive Lease" ? "amber" : "blue"}>
                  {badge === "Interactive Lease" ? leaseCopy(dict).queued : badge}
                </Pill>
              ))}
            </button>
          ))}
        </div>
      )}
    </section>
  );
}

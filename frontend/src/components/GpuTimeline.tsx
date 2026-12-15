import { useMemo, useState } from "react";
import { gpuStatePillMeta } from "@/components/WorkstationCard";
import { Pill } from "@/components/ui/pill";
import { SegmentedControl } from "@/components/ui/segmented-control";
import type { Dictionary } from "@/i18n/dictionary";
import { leaseCopy } from "@/i18n/leases";
import { cn } from "@/lib/utils";
import type {
  DrawerSelection,
  NodeStatusView,
  PublicJobView,
} from "@/types/api";
import { formatEtaWindow, formatMinutes } from "@/utils/format";
import { isCpuOnlyJob } from "@/utils/resourceColors";

type HorizonHours = 12 | 24 | 72;

const HORIZON_OPTIONS: Array<{ value: HorizonHours; label: string }> = [
  { value: 12, label: "12h" },
  { value: 24, label: "24h" },
  { value: 72, label: "72h" },
];

interface TimelineSegment {
  id: string;
  kind: "batch" | "dev" | "reserved" | "projected" | "external" | "unavailable";
  startPct: number;
  widthPct: number;
  label: string;
  subLabel: string;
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

export function GpuTimeline({
  node,
  referenceTimeIso,
  dict,
  onSelect,
}: GpuTimelineProps) {
  const [horizon, setHorizon] = useState<HorizonHours>(24);
  const horizonMinutes = horizon * 60;
  const nowMs = useMemo(() => {
    const parsed = new Date(referenceTimeIso).getTime();
    return Number.isNaN(parsed) ? Date.now() : parsed;
  }, [referenceTimeIso]);

  const ticks = useMemo(() => {
    const steps = 4;
    return Array.from({ length: steps + 1 }, (_, i) => {
      const hours = (horizon / steps) * i;
      return {
        pct: (i / steps) * 100,
        label: i === 0 ? dict.timelineNow : `+${hours}h`,
      };
    });
  }, [horizon, dict.timelineNow]);

  const { laneSegments, unscheduledJobs } = useMemo(() => {
    const segmentsByGpu = new Map<number, TimelineSegment[]>();
    const laneBusyUntilMin = new Map<number, number>();

    for (const gpu of node.gpus) {
      segmentsByGpu.set(gpu.index, []);
      laneBusyUntilMin.set(gpu.index, 0);
    }

    const isOnline = node.health === "online";

    // 1. Place non-online or externally occupied indicators.
    for (const gpu of node.gpus) {
      const list = segmentsByGpu.get(gpu.index) ?? [];
      if (!isOnline) {
        list.push({
          id: `unavail-${gpu.index}`,
          kind: "unavailable",
          startPct: 0,
          widthPct: 100,
          label: gpuStatePillMeta(gpu.state, dict).label,
          subLabel: "",
          selection: { kind: "gpu", nodeId: node.node_id, gpuIndex: gpu.index },
        });
        laneBusyUntilMin.set(gpu.index, horizonMinutes);
      } else if (gpu.state === "externally_occupied") {
        list.push({
          id: `ext-${gpu.index}`,
          kind: "external",
          startPct: 0,
          widthPct: 35,
          label: dict.stateExternal,
          subLabel: "",
          selection: { kind: "gpu", nodeId: node.node_id, gpuIndex: gpu.index },
        });
        laneBusyUntilMin.set(gpu.index, horizonMinutes);
      }
      segmentsByGpu.set(gpu.index, list);
    }

    if (isOnline) {
      // 2. Place active Exclusive Reservations (solid purple bars).
      for (const res of node.active_reservations) {
        const startMin = Math.max(
          0,
          minutesBetween(nowMs, new Date(res.start_time).getTime()),
        );
        if (startMin >= horizonMinutes) continue;
        const parsedEndMin = minutesBetween(
          nowMs,
          new Date(res.end_time).getTime(),
        );
        const rawEndMin = Number.isFinite(parsedEndMin)
          ? parsedEndMin
          : startMin + res.remaining_minutes;
        const endMin = Math.min(
          horizonMinutes,
          Math.max(startMin + 15, rawEndMin),
        );
        const startPct = (startMin / horizonMinutes) * 100;
        const widthPct = Math.max(
          6,
          Math.min(100 - startPct, ((endMin - startMin) / horizonMinutes) * 100),
        );
        const targetGpus = res.whole_node
          ? node.gpus.map((g) => g.index)
          : res.gpu_indices;
        const ownerNames = res.owners.map((o) => o.display_name).join(", ");

        for (const gpuIdx of targetGpus) {
          const list = segmentsByGpu.get(gpuIdx);
          if (!list) continue;
          list.push({
            id: `res-${res.reservation_name}-${gpuIdx}`,
            kind: "reserved",
            startPct,
            widthPct,
            label: `${res.reservation_name} · ${ownerNames}`,
            subLabel: formatMinutes(res.remaining_minutes),
            selection: {
              kind: "reservation",
              nodeId: node.node_id,
              reservationName: res.reservation_name,
            },
          });
          laneBusyUntilMin.set(
            gpuIdx,
            Math.max(laneBusyUntilMin.get(gpuIdx) ?? 0, rawEndMin),
          );
        }
      }

      // 3. Place running GPU jobs (solid blue for batch, solid teal for dev); exclude CPU-only jobs.
      for (const job of node.running_jobs) {
        if (isCpuOnlyJob(job) || job.allocated_gpu_indices.length === 0) continue;
        const remaining =
          job.remaining_minutes ??
          Math.max(15, job.walltime_limit_minutes - job.elapsed_minutes);
        const clampedEnd = Math.min(horizonMinutes, Math.max(20, remaining));
        const widthPct = Math.max(7, (clampedEnd / horizonMinutes) * 100);
        const kind = job.qos === "dev" || job.badges.includes("Interactive Lease") ? "dev" : "batch";

        for (const gpuIdx of job.allocated_gpu_indices) {
          const list = segmentsByGpu.get(gpuIdx);
          if (!list) continue;
          list.push({
            id: `run-${job.job_id}-${gpuIdx}`,
            kind,
            startPct: 0,
            widthPct,
            label: `#${job.job_id} · ${job.owner.display_name}`,
            subLabel: formatMinutes(remaining),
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

      // 4. Place scheduled pending GPU jobs (estimated_start_at !== null) as dashed projected bars;
      //    collect GPU jobs with estimated_start_at === null for the compact Unscheduled strip.
      //    CPU-only pending jobs render in HostResourcesCard's CPU Queue instead.
      const scheduledPending: PublicJobView[] = [];
      const unscheduled: PublicJobView[] = [];
      for (const job of node.queue) {
        if (isCpuOnlyJob(job)) continue;
        if (job.estimated_start_at) {
          scheduledPending.push(job);
        } else {
          unscheduled.push(job);
        }
      }

      for (const job of scheduledPending) {
        const estMs = new Date(job.estimated_start_at as string).getTime();
        const startMin = Math.max(0, minutesBetween(nowMs, estMs));
        if (startMin >= horizonMinutes) continue;

        const durationMin = Math.max(20, job.walltime_limit_minutes);

        // Pick the earliest-available GPU lanes matching requested gpu_count.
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
        const chosen = sortedLanes.slice(
          0,
          Math.min(job.gpu_count, sortedLanes.length),
        );
        const etaText = formatEtaWindow(job.estimated_start_at, referenceTimeIso);

        for (const laneGpu of chosen) {
          const list = segmentsByGpu.get(laneGpu.index);
          if (!list) continue;
          const busyUntil = laneBusyUntilMin.get(laneGpu.index) ?? 0;
          const actualStartMin = Math.max(startMin, busyUntil);
          if (actualStartMin >= horizonMinutes) continue;

          const laneEndMin = Math.min(horizonMinutes, actualStartMin + durationMin);
          const adjustedStartPct = (actualStartMin / horizonMinutes) * 100;
          const adjustedWidthPct = Math.max(
            6,
            Math.min(
              100 - adjustedStartPct,
              ((laneEndMin - actualStartMin) / horizonMinutes) * 100,
            ),
          );

          list.push({
            id: `proj-${job.job_id}-${laneGpu.index}`,
            kind: "projected",
            startPct: adjustedStartPct,
            widthPct: adjustedWidthPct,
            label: `#${job.job_id} · ${job.owner.display_name}`,
            subLabel: etaText
              ? `${etaText} · ${job.gpu_count}G`
              : `${job.gpu_count}G`,
            selection: {
              kind: "job",
              nodeId: node.node_id,
              jobId: job.job_id,
            },
          });
          laneBusyUntilMin.set(
            laneGpu.index,
            Math.max(busyUntil, actualStartMin + durationMin),
          );
        }
      }

      return { laneSegments: segmentsByGpu, unscheduledJobs: unscheduled };
    }

    return {
      laneSegments: segmentsByGpu,
      unscheduledJobs: node.queue.filter(
        (j) => !isCpuOnlyJob(j) && !j.estimated_start_at,
      ),
    };
  }, [node, horizonMinutes, nowMs, referenceTimeIso, dict]);

  return (
    <section
      className="flex flex-col gap-[18px] rounded-[var(--radius-xl)] border border-hairline bg-surface px-6 pt-[22px] pb-5 shadow-[var(--shadow-card)]"
      aria-label={dict.timelineTitle}
    >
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
              <span className="h-2 w-3 rounded-[3px] bg-tone-purple-solid" aria-hidden="true" />
              {dict.legendReserved}
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span
                className="h-2 w-3 rounded-[3px] border-[1.5px] border-dashed border-tone-blue bg-tone-blue-soft"
                aria-hidden="true"
              />
              {dict.legendProjected}
            </span>
          </div>
        </div>

        <SegmentedControl
          options={HORIZON_OPTIONS}
          value={horizon}
          onChange={setHorizon}
          ariaLabel="Timeline horizon"
          tabular
        />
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

                {segments.length === 0 ? (
                  <button
                    type="button"
                    className="absolute inset-0 flex w-full items-center border-0 bg-transparent pl-3.5 text-left text-[12.5px] font-medium text-tone-green"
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
                  segments.map((seg) => (
                    <button
                      key={seg.id}
                      type="button"
                      className={cn(
                        "absolute inset-y-1.5 flex items-center justify-between gap-2 overflow-hidden rounded-[9px] px-[11px] text-[12.5px] font-semibold whitespace-nowrap transition-[transform,filter] duration-150 hover:-translate-y-px hover:brightness-[1.04]",
                        SEGMENT_KIND_CLASSES[seg.kind],
                      )}
                      style={{
                        left: `${seg.startPct}%`,
                        width: `${seg.widthPct}%`,
                      }}
                      title={`${seg.label}${seg.subLabel ? ` (${seg.subLabel})` : ""}`}
                      onClick={() => onSelect(seg.selection)}
                    >
                      <span className="truncate">{seg.label}</span>
                      {seg.subLabel && (
                        <span className="shrink-0 text-[11.5px] opacity-88 tabular-nums">
                          {seg.subLabel}
                        </span>
                      )}
                    </button>
                  ))
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* On-demand compact Unscheduled strip: rendered ONLY when queued jobs lack EST_START. */}
      {unscheduledJobs.length > 0 && (
        <div className="flex flex-wrap items-center gap-2.5 border-t border-hairline pt-3.5">
          <span className="whitespace-nowrap text-[12px] font-semibold text-text-tertiary">
            {dict.timelineUnscheduledTitle}
          </span>
          {unscheduledJobs.map((job) => (
            <button
              key={job.job_id}
              type="button"
              className="inline-flex items-center gap-2 rounded-full border border-dashed border-strong bg-surface-subtle px-3 py-[7px] text-[12.5px] text-foreground transition-colors duration-150 hover:border-tone-blue-solid hover:bg-surface-hover"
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

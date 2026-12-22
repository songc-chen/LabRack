import { useContext, useEffect, useMemo, useState } from "react";
import { Cpu, Info } from "lucide-react";
import { CurrentUserContext } from "@/components/WorkstationCard";
import { Pill } from "@/components/ui/pill";
import { InfoTooltip, SimpleTooltip } from "@/components/ui/tooltip";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type {
  DrawerSelection,
  JobOwnerRef,
  NodeStatusView,
  PublicJobView,
} from "@/types/api";
import {
  assignJobColors,
  formatCoreRanges,
  formatGbCompact,
  isCpuOnlyJob,
  resolveJobCpuLimit,
  resolveJobMemLimitGb,
  type JobColorSlot,
} from "@/utils/resourceColors";

interface HostResourcesCardProps {
  node: NodeStatusView;
  dict: Dictionary;
  currentUser?: JobOwnerRef | null;
  hoveredJobId: string | null;
  onHoverJob: (jobId: string | null) => void;
  onSelect: (selection: DrawerSelection) => void;
}

const MAX_DEFAULT_LEGEND_JOBS = 8;

type CoreOwner =
  | { kind: "os" }
  | { kind: "job"; job: PublicJobView; color: JobColorSlot }
  | { kind: "free" };

function useIsCompactViewport(): boolean {
  const [compact, setCompact] = useState<boolean>(() =>
    typeof window !== "undefined"
      ? window.matchMedia("(max-width: 640px)").matches
      : false,
  );

  useEffect(() => {
    if (typeof window === "undefined") return;
    const mq = window.matchMedia("(max-width: 640px)");
    const onChange = (e: MediaQueryListEvent) => setCompact(e.matches);
    setCompact(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  return compact;
}

function Swatch({
  kind,
  tokenVar,
  active,
}: {
  kind: "gpu" | "cpu" | "os" | "free";
  tokenVar?: string;
  active?: boolean;
}) {
  if (kind === "os") {
    return (
      <span
        className="alloc-os-hatch inline-block size-2.5 shrink-0 rounded-[2.5px] border border-strong/40"
        aria-hidden="true"
      />
    );
  }
  if (kind === "free") {
    return (
      <span
        className="inline-block size-2.5 shrink-0 rounded-[2.5px] border border-strong bg-[var(--alloc-free-bg)]"
        aria-hidden="true"
      />
    );
  }
  if (kind === "cpu") {
    return (
      <span
        className="inline-block size-2.5 shrink-0 rounded-[2.5px]"
        style={{
          border: `1.5px solid ${tokenVar}`,
          backgroundColor: `color-mix(in srgb, ${tokenVar} ${
            active ? "var(--alloc-cpu-mix-hover-pct)" : "var(--alloc-cpu-mix-pct)"
          }, transparent)`,
        }}
        aria-hidden="true"
      />
    );
  }
  return (
    <span
      className="inline-block size-2.5 shrink-0 rounded-[2.5px]"
      style={{ backgroundColor: tokenVar }}
      aria-hidden="true"
    />
  );
}

export function HostResourcesCard({
  node,
  dict,
  currentUser,
  hoveredJobId,
  onHoverJob,
  onSelect,
}: HostResourcesCardProps) {
  const contextUser = useContext(CurrentUserContext);
  const activeUser = currentUser !== undefined ? currentUser : contextUser;
  const activeUserId = activeUser?.user_id ?? null;
  const isCompact = useIsCompactViewport();
  const [legendExpanded, setLegendExpanded] = useState(false);

  const isOnline = node.health === "online";

  const totalCores = Math.max(
    0,
    node.cpus_total || node.host_resources.total_cpus || 0,
  );
  const allocatableCores = Math.max(
    0,
    node.allocatable_cpus || node.host_resources.allocatable_cpus || 0,
  );
  const osReservedCores = Math.max(0, node.os_reserved_cpus ?? 0);
  const osCoreSet = useMemo(
    () => new Set<number>(node.os_reserved_cpu_cores ?? []),
    [node.os_reserved_cpu_cores],
  );
  const hasUnpinnedOsCores = osReservedCores > 0 && osCoreSet.size === 0;

  const totalMemGb = Math.max(
    0,
    node.mem_total_gb || node.host_resources.total_mem_gb || 0,
  );
  const allocatableMemGb = Math.max(
    0,
    node.allocatable_mem_gb || node.host_resources.allocatable_mem_gb || 0,
  );
  const osReservedMemGb = Math.max(0, node.os_reserved_mem_gb ?? 0);
  const hostObservedMemGb = isOnline ? (node.mem_observed_used_gb ?? null) : null;

  const runningJobs = useMemo(
    () => (isOnline ? node.running_jobs : []),
    [isOnline, node.running_jobs],
  );
  const cpuQueueJobs = useMemo(
    () => node.queue.filter((j) => isCpuOnlyJob(j)),
    [node.queue],
  );

  const jobColors = useMemo(() => assignJobColors(runningJobs), [runningJobs]);

  const gpuRunningJobs = useMemo(
    () =>
      runningJobs
        .filter((j) => !isCpuOnlyJob(j))
        .sort((a, b) => {
          const aGpu = a.allocated_gpu_indices[0] ?? Number.MAX_SAFE_INTEGER;
          const bGpu = b.allocated_gpu_indices[0] ?? Number.MAX_SAFE_INTEGER;
          if (aGpu !== bGpu) return aGpu - bGpu;
          return Number(a.job_id) - Number(b.job_id) || a.job_id.localeCompare(b.job_id);
        }),
    [runningJobs],
  );

  const cpuRunningJobs = useMemo(
    () =>
      runningJobs
        .filter((j) => isCpuOnlyJob(j))
        .sort((a, b) => {
          const aTime = a.started_at ?? a.submitted_at;
          const bTime = b.started_at ?? b.submitted_at;
          if (aTime !== bTime) return aTime.localeCompare(bTime);
          return Number(a.job_id) - Number(b.job_id) || a.job_id.localeCompare(b.job_id);
        }),
    [runningJobs],
  );

  const allocatedCpusSum = useMemo(
    () => runningJobs.reduce((sum, j) => sum + resolveJobCpuLimit(j), 0),
    [runningJobs],
  );
  const freeCpus = Math.max(0, allocatableCores - allocatedCpusSum);

  const allocatedMemSum = useMemo(
    () => runningJobs.reduce((sum, j) => sum + resolveJobMemLimitGb(j), 0),
    [runningJobs],
  );
  const freeMemGb = Math.max(0, allocatableMemGb - allocatedMemSum);

  const cpuOnlyUsedCpus = useMemo(
    () => cpuRunningJobs.reduce((sum, j) => sum + resolveJobCpuLimit(j), 0),
    [cpuRunningJobs],
  );
  const cpuOnlyUsedMemGb = useMemo(
    () => cpuRunningJobs.reduce((sum, j) => sum + resolveJobMemLimitGb(j), 0),
    [cpuRunningJobs],
  );

  const hasCpuPoolCap =
    node.cpu_partition_max_cpus !== null || node.cpu_partition_max_mem_gb !== null;
  const cpuPoolNearCap =
    isOnline &&
    cpuQueueJobs.length > 0 &&
    ((node.cpu_partition_max_cpus !== null &&
      node.cpu_partition_max_cpus > 0 &&
      cpuOnlyUsedCpus / node.cpu_partition_max_cpus >= 0.9) ||
      (node.cpu_partition_max_mem_gb !== null &&
        node.cpu_partition_max_mem_gb > 0 &&
        cpuOnlyUsedMemGb / node.cpu_partition_max_mem_gb >= 0.9));

  const coreOwners = useMemo<CoreOwner[]>(() => {
    const arr: CoreOwner[] = Array.from({ length: totalCores }, () => ({
      kind: "free",
    }));
    if (!isOnline) return arr;

    for (const coreIdx of osCoreSet) {
      if (coreIdx >= 0 && coreIdx < totalCores) {
        arr[coreIdx] = { kind: "os" };
      }
    }

    for (const job of runningJobs) {
      const color = jobColors.get(job.job_id);
      if (!color) continue;
      for (const coreIdx of job.allocated_cpu_cores ?? []) {
        if (coreIdx >= 0 && coreIdx < totalCores) {
          arr[coreIdx] = { kind: "job", job, color };
        }
      }
    }
    return arr;
  }, [totalCores, isOnline, osCoreSet, runningJobs, jobColors]);

  const pendingCoreAffinityJobs = useMemo(
    () =>
      runningJobs.filter(
        (j) => !j.allocated_cpu_cores || j.allocated_cpu_cores.length === 0,
      ),
    [runningJobs],
  );

  const colsPerRow = isCompact
    ? totalCores <= 16
      ? Math.max(1, Math.min(8, totalCores))
      : 16
    : totalCores <= 16
      ? Math.max(1, totalCores)
      : totalCores <= 64
        ? 16
        : 32;

  const matrixRows = useMemo(() => {
    const rows: Array<{ start: number; end: number; clusters: number[][] }> = [];
    for (let start = 0; start < totalCores; start += colsPerRow) {
      const end = Math.min(totalCores - 1, start + colsPerRow - 1);
      const clusters: number[][] = [];
      for (let c = start; c <= end; c += 8) {
        const chunk: number[] = [];
        const chunkEnd = Math.min(end, c + 7);
        for (let idx = c; idx <= chunkEnd; idx += 1) {
          chunk.push(idx);
        }
        clusters.push(chunk);
      }
      rows.push({ start, end, clusters });
    }
    return rows;
  }, [totalCores, colsPerRow]);

  const legendJobs = useMemo(() => {
    const isMine = (j: PublicJobView) =>
      Boolean(activeUserId && j.owner.user_id === activeUserId);
    return [...runningJobs].sort((a, b) => {
      const aMine = isMine(a) ? 0 : 1;
      const bMine = isMine(b) ? 0 : 1;
      if (aMine !== bMine) return aMine - bMine;
      const aCpu = isCpuOnlyJob(a) ? 1 : 0;
      const bCpu = isCpuOnlyJob(b) ? 1 : 0;
      if (aCpu !== bCpu) return aCpu - bCpu;
      if (!isCpuOnlyJob(a) && !isCpuOnlyJob(b)) {
        const aGpu = a.allocated_gpu_indices[0] ?? Number.MAX_SAFE_INTEGER;
        const bGpu = b.allocated_gpu_indices[0] ?? Number.MAX_SAFE_INTEGER;
        if (aGpu !== bGpu) return aGpu - bGpu;
      }
      const coreDiff = resolveJobCpuLimit(b) - resolveJobCpuLimit(a);
      if (coreDiff !== 0) return coreDiff;
      return Number(a.job_id) - Number(b.job_id) || a.job_id.localeCompare(b.job_id);
    });
  }, [runningJobs, activeUserId]);

  const visibleLegendJobs = legendExpanded
    ? legendJobs
    : legendJobs.slice(0, MAX_DEFAULT_LEGEND_JOBS);
  const hiddenLegendCount = Math.max(0, legendJobs.length - visibleLegendJobs.length);

  const hoveredJob = useMemo(
    () =>
      hoveredJobId
        ? (runningJobs.find((j) => j.job_id === hoveredJobId) ?? null)
        : null,
    [hoveredJobId, runningJobs],
  );
  const hoveredColor = hoveredJob ? jobColors.get(hoveredJob.job_id) ?? null : null;

  const hasSpotlight = Boolean(hoveredJob);
  const isSharedRamMode = Boolean(
    node.gpu_shared_ram_mode || node.host_resources.gpu_shared_ram_mode,
  );
  const sharedPoolMaxGb =
    typeof node.host_resources.shared_pool_mem_max_gb === "number" &&
    node.host_resources.shared_pool_mem_max_gb > 0
      ? node.host_resources.shared_pool_mem_max_gb
      : null;
  const sharedPoolHighGb =
    typeof node.host_resources.shared_pool_mem_high_gb === "number" &&
    node.host_resources.shared_pool_mem_high_gb > 0
      ? node.host_resources.shared_pool_mem_high_gb
      : null;
  const sharedPoolLiveGb =
    typeof node.host_resources.shared_pool_mem_live_gb === "number" &&
    node.host_resources.shared_pool_mem_live_gb >= 0
      ? node.host_resources.shared_pool_mem_live_gb
      : null;
  const hasValidSharedPoolTelemetry =
    isOnline && sharedPoolMaxGb !== null && sharedPoolLiveGb !== null;
  const sharedPoolJobsLiveSum = useMemo(
    () =>
      runningJobs.reduce(
        (sum, j) =>
          sum +
          (typeof j.mem_observed_used_gb === "number" && j.mem_observed_used_gb > 0
            ? j.mem_observed_used_gb
            : 0),
        0,
      ),
    [runningJobs],
  );
  const sharedPoolOtherGb =
    hasValidSharedPoolTelemetry && sharedPoolLiveGb !== null
      ? Math.max(0, sharedPoolLiveGb - sharedPoolJobsLiveSum)
      : 0;
  const sharedPoolFreeGb =
    hasValidSharedPoolTelemetry &&
    sharedPoolMaxGb !== null &&
    sharedPoolLiveGb !== null
      ? Math.max(0, sharedPoolMaxGb - sharedPoolLiveGb)
      : null;
  const sharedPoolThrottlePct =
    hasValidSharedPoolTelemetry &&
    sharedPoolMaxGb !== null &&
    sharedPoolHighGb !== null &&
    sharedPoolHighGb < sharedPoolMaxGb
      ? Math.min(100, Math.max(0, (sharedPoolHighGb / sharedPoolMaxGb) * 100))
      : null;

  const memDenominator = Math.max(
    1,
    totalMemGb || osReservedMemGb + allocatableMemGb,
  );
  const osMemPct = (osReservedMemGb / memDenominator) * 100;
  const cellHeightClass = isCompact
    ? "h-[11px] rounded-[2.5px]"
    : totalCores > 64
      ? "h-[15px] rounded-[3px]"
      : "h-[18px] rounded-[4px]";

  const matrixAriaLabel = isOnline
    ? `${dict.hostCpuOwnershipTitle}: ${dict.hostAllocatedCoresSimple(
        allocatedCpusSum,
        allocatableCores,
        freeCpus,
      )}`
    : `${dict.hostCpuOwnershipTitle}: ${dict.hostUnavailableReadout}`;

  const cpuPoolTooltip = hasCpuPoolCap
    ? dict.hostCpuOnlyPoolTooltip(
        node.cpu_partition_max_cpus,
        node.cpu_partition_max_mem_gb,
        allocatableCores,
        allocatableMemGb,
      )
    : undefined;

  const sharedPoolTooltip =
    sharedPoolMaxGb !== null
      ? dict.hostSharedPoolSoftLimitTooltip(
          sharedPoolMaxGb,
          sharedPoolHighGb,
          hostObservedMemGb,
        )
      : undefined;

  return (
    <section
      className="relative flex flex-col gap-5 rounded-[var(--radius-xl)] border border-hairline bg-surface px-6 pt-[22px] pb-5 shadow-[var(--shadow-card)] max-[640px]:px-4"
      aria-label={dict.hostResourcesTitle}
    >
      {/* Card Header */}
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-2.5">
          <Cpu size={16} className="text-text-secondary" aria-hidden="true" />
          <h3 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
            {dict.hostResourcesTitle}
          </h3>
        </div>
        {!isSharedRamMode && (
          <span className="text-[12px] text-text-tertiary tabular-nums whitespace-nowrap">
            {dict.hostObservedMemLabel(hostObservedMemGb)}
          </span>
        )}
      </div>

      {/* 1. CPU Core Ownership Matrix */}
      <div className="flex flex-col gap-2.5">
        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
          <span className="text-[12.5px] font-semibold text-foreground">
            {dict.hostCpuOwnershipTitle}
          </span>
          <div className="flex flex-wrap items-center justify-end gap-x-3 gap-y-0.5 text-[12px] tabular-nums">
            <span className="inline-flex items-center gap-1 text-text-secondary whitespace-nowrap">
              <span>
                {isOnline
                  ? dict.hostAllocatedCoresSimple(
                      allocatedCpusSum,
                      allocatableCores,
                      freeCpus,
                    )
                  : `— / ${allocatableCores} cores`}
              </span>
              {isOnline && osReservedCores > 0 && (
                <InfoTooltip
                  content={dict.hostOsReservedTooltip(
                    osReservedCores,
                    osReservedMemGb,
                    hasUnpinnedOsCores,
                  )}
                />
              )}
            </span>
            {hasCpuPoolCap && node.cpu_partition_max_cpus !== null && isOnline && (
              <SimpleTooltip content={cpuPoolTooltip}>
                <button
                  type="button"
                  className={cn(
                    "inline-flex cursor-help items-center gap-1 border-0 bg-transparent p-0 text-[12px] whitespace-nowrap",
                    cpuPoolNearCap
                      ? "font-semibold text-tone-amber"
                      : "text-text-tertiary hover:text-foreground",
                  )}
                >
                  <span>
                    {dict.hostCpuOnlyPoolSummary(
                      cpuOnlyUsedCpus,
                      node.cpu_partition_max_cpus,
                      cpuOnlyUsedMemGb,
                      null,
                    )}
                  </span>
                  <Info size={12} aria-hidden="true" />
                </button>
              </SimpleTooltip>
            )}
          </div>
        </div>

        <div
          role="region"
          aria-label={matrixAriaLabel}
          className="flex flex-col gap-[4px] max-[640px]:gap-[3px]"
          onMouseLeave={() => onHoverJob(null)}
        >
          {matrixRows.map((row) => (
            <div key={row.start} className="flex items-center gap-2.5">
              {!isCompact && (
                <span className="w-[44px] shrink-0 text-right font-mono text-[11px] text-text-tertiary tabular-nums">
                  {row.start}–{row.end}
                </span>
              )}
              <div className="flex flex-1 items-center gap-2 max-[640px]:gap-1.5">
                {row.clusters.map((cluster, cIdx) => (
                  <div
                    key={`${row.start}-${cIdx}`}
                    className="grid gap-[3px] max-[640px]:gap-[2px]"
                    style={{
                      flex: `${cluster.length} 1 0%`,
                      gridTemplateColumns: `repeat(${cluster.length}, minmax(0, 1fr))`,
                    }}
                  >
                    {cluster.map((coreIdx) => {
                      const owner = coreOwners[coreIdx];

                      if (!isOnline) {
                        return (
                          <span
                            key={coreIdx}
                            className={cn(
                              "block border border-hairline bg-tone-gray-fill",
                              cellHeightClass,
                            )}
                          />
                        );
                      }

                      if (owner.kind === "os") {
                        return (
                          <span
                            key={coreIdx}
                            className={cn(
                              "alloc-os-hatch block border border-strong/40 transition-opacity duration-150",
                              cellHeightClass,
                              hasSpotlight && "opacity-55",
                            )}
                          />
                        );
                      }

                      if (owner.kind === "free") {
                        return (
                          <span
                            key={coreIdx}
                            className={cn(
                              "block border border-hairline bg-[var(--alloc-free-bg)]",
                              cellHeightClass,
                            )}
                          />
                        );
                      }

                      const { job, color } = owner;
                      const isActive = hoveredJobId === job.job_id;
                      const isDimmed = hasSpotlight && !isActive;

                      return (
                        <span
                          key={coreIdx}
                          role="presentation"
                          className={cn(
                            "block cursor-pointer transition-opacity duration-150",
                            cellHeightClass,
                            isDimmed && "opacity-24",
                          )}
                          style={
                            color.kind === "gpu"
                              ? {
                                  backgroundColor: color.tokenVar,
                                  boxShadow: isActive
                                    ? `0 0 0 1.5px var(--bg-surface), 0 0 0 3px ${color.tokenVar}`
                                    : undefined,
                                }
                              : {
                                  border: `1.5px solid ${color.tokenVar}`,
                                  backgroundColor: `color-mix(in srgb, ${color.tokenVar} ${
                                    isActive
                                      ? "var(--alloc-cpu-mix-hover-pct)"
                                      : "var(--alloc-cpu-mix-pct)"
                                  }, transparent)`,
                                  boxShadow: isActive
                                    ? `0 0 0 1.5px var(--bg-surface), 0 0 0 3px ${color.tokenVar}`
                                    : undefined,
                                }
                          }
                          onMouseEnter={() => onHoverJob(job.job_id)}
                          onClick={() =>
                            onSelect({
                              kind: "job",
                              nodeId: node.node_id,
                              jobId: job.job_id,
                            })
                          }
                        />
                      );
                    })}
                  </div>
                ))}
              </div>
            </div>
          ))}
        </div>

        {/* Honest disclosure notes for unpinned OS cores or pending Slurm CPU_IDs */}
        {isOnline && hasUnpinnedOsCores && (
          <div className="flex items-center gap-1.5 text-[11.5px] text-text-tertiary">
            <Info size={11.5} className="shrink-0" aria-hidden="true" />
            <span>{dict.hostOsReservedUnpinnedNote(osReservedCores)}</span>
          </div>
        )}
        {isOnline &&
          pendingCoreAffinityJobs.map((job) => (
            <div
              key={`pending-aff-${job.job_id}`}
              className="flex items-center gap-1.5 text-[11.5px] text-text-tertiary"
            >
              <Info size={11.5} className="shrink-0" aria-hidden="true" />
              <span>
                {dict.hostPendingCoreAffinity(job.job_id, resolveJobCpuLimit(job))}
              </span>
            </div>
          ))}
      </div>

      {/* 2. Job-Segmented Memory Bar */}
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
          <span className="text-[12.5px] font-semibold text-foreground">
            {isSharedRamMode ? dict.hostSharedPoolTitle : dict.hostMemAllocationTitle}
          </span>
          <div className="flex flex-wrap items-center justify-end gap-x-3 gap-y-0.5 text-[12px] tabular-nums">
            <span className="inline-flex items-center gap-1 text-text-secondary whitespace-nowrap">
              <span>
                {isSharedRamMode
                  ? hasValidSharedPoolTelemetry && sharedPoolMaxGb !== null
                    ? dict.hostSharedPoolReadout(sharedPoolLiveGb, sharedPoolMaxGb)
                    : node.health === "stale"
                      ? dict.hostSharedPoolStale
                      : dict.hostSharedPoolUnavailable
                  : isOnline
                    ? dict.hostAllocatedMemSummary(
                        Math.round(allocatedMemSum),
                        Math.round(allocatableMemGb),
                        Math.round(freeMemGb),
                        Math.round(osReservedMemGb),
                      )
                    : `— / ${Math.round(allocatableMemGb)} GB`}
              </span>
              {isSharedRamMode && sharedPoolTooltip && (
                <InfoTooltip content={sharedPoolTooltip} />
              )}
            </span>
            {hasCpuPoolCap && node.cpu_partition_max_mem_gb !== null && isOnline && (
              <SimpleTooltip content={cpuPoolTooltip}>
                <button
                  type="button"
                  className={cn(
                    "inline-flex cursor-help items-center gap-1 border-0 bg-transparent p-0 text-[12px] whitespace-nowrap",
                    cpuPoolNearCap
                      ? "font-semibold text-tone-amber"
                      : "text-text-tertiary hover:text-foreground",
                  )}
                >
                  <span>
                    {dict.hostCpuOnlyPoolSummary(
                      cpuOnlyUsedCpus,
                      null,
                      Math.round(cpuOnlyUsedMemGb),
                      node.cpu_partition_max_mem_gb,
                    )}
                  </span>
                  <Info size={12} aria-hidden="true" />
                </button>
              </SimpleTooltip>
            )}
          </div>
        </div>

        <div
          className={cn(
            "relative flex h-4 w-full items-stretch overflow-hidden rounded-[6px] border border-hairline",
            isSharedRamMode
              ? hasValidSharedPoolTelemetry
                ? "bg-[var(--alloc-free-bg)]"
                : "bg-tone-gray-fill"
              : isOnline
                ? "bg-[var(--alloc-free-bg)]"
                : "bg-tone-gray-fill",
          )}
          onMouseLeave={() => onHoverJob(null)}
        >
          {isSharedRamMode ? (
            hasValidSharedPoolTelemetry && sharedPoolMaxGb !== null ? (
              <>
                {gpuRunningJobs.map((job) => {
                  const liveGb =
                    typeof job.mem_observed_used_gb === "number" &&
                    job.mem_observed_used_gb > 0
                      ? job.mem_observed_used_gb
                      : 0;
                  const pct = Math.min(100, (liveGb / sharedPoolMaxGb) * 100);
                  const color = jobColors.get(job.job_id);
                  if (!color || liveGb <= 0) return null;
                  const isActive = hoveredJobId === job.job_id;
                  const isDimmed = hasSpotlight && !isActive;

                  return (
                    <button
                      key={`shared-mem-${job.job_id}`}
                      type="button"
                      aria-label={`#${job.job_id} ${job.owner.display_name} ${formatGbCompact(liveGb)} GB`}
                      className={cn(
                        "h-full border-0 border-r border-surface p-0 transition-opacity duration-150 focus-visible:z-10",
                        isCompact ? "min-w-[4px]" : "min-w-[6px]",
                        isDimmed && "opacity-24",
                      )}
                      style={{
                        width: `${pct}%`,
                        backgroundColor: color.tokenVar,
                        boxShadow: isActive
                          ? `inset 0 0 0 1.5px var(--bg-surface)`
                          : undefined,
                      }}
                      onMouseEnter={() => onHoverJob(job.job_id)}
                      onFocus={() => onHoverJob(job.job_id)}
                      onBlur={() => onHoverJob(null)}
                      onClick={() =>
                        onSelect({
                          kind: "job",
                          nodeId: node.node_id,
                          jobId: job.job_id,
                        })
                      }
                    />
                  );
                })}

                {cpuRunningJobs.map((job) => {
                  const liveGb =
                    typeof job.mem_observed_used_gb === "number" &&
                    job.mem_observed_used_gb > 0
                      ? job.mem_observed_used_gb
                      : 0;
                  const reservedGb = resolveJobMemLimitGb(job);
                  const pct = Math.min(100, (liveGb / sharedPoolMaxGb) * 100);
                  const color = jobColors.get(job.job_id);
                  if (!color || liveGb <= 0) return null;
                  const isActive = hoveredJobId === job.job_id;
                  const isDimmed = hasSpotlight && !isActive;

                  return (
                    <button
                      key={`shared-mem-${job.job_id}`}
                      type="button"
                      aria-label={`#${job.job_id} ${job.owner.display_name} ${formatGbCompact(liveGb)} GB (reserved ${formatGbCompact(reservedGb)} GB)`}
                      className={cn(
                        "h-full p-0 transition-opacity duration-150 focus-visible:z-10",
                        isCompact ? "min-w-[4px]" : "min-w-[6px]",
                        isDimmed && "opacity-24",
                      )}
                      style={{
                        width: `${pct}%`,
                        border: `1.5px dashed ${color.tokenVar}`,
                        backgroundColor: `color-mix(in srgb, ${color.tokenVar} ${
                          isActive
                            ? "var(--alloc-cpu-mix-hover-pct)"
                            : "var(--alloc-cpu-mix-pct)"
                        }, transparent)`,
                      }}
                      onMouseEnter={() => onHoverJob(job.job_id)}
                      onFocus={() => onHoverJob(job.job_id)}
                      onBlur={() => onHoverJob(null)}
                      onClick={() =>
                        onSelect({
                          kind: "job",
                          nodeId: node.node_id,
                          jobId: job.job_id,
                        })
                      }
                    />
                  );
                })}

                {sharedPoolOtherGb > 0.05 && (
                  <SimpleTooltip
                    content={`${dict.hostSharedPoolOtherLabel}: ${formatGbCompact(sharedPoolOtherGb)} GB`}
                  >
                    <div
                      tabIndex={0}
                      className={cn(
                        "h-full shrink-0 border-r border-surface bg-text-tertiary/30 transition-opacity duration-150",
                        hasSpotlight && "opacity-45",
                      )}
                      style={{
                        width: `${Math.min(100, (sharedPoolOtherGb / sharedPoolMaxGb) * 100)}%`,
                      }}
                    />
                  </SimpleTooltip>
                )}

                {/* Interactive amber soft-limit line with 10px transparent hover/focus hit area */}
                {sharedPoolThrottlePct !== null && sharedPoolHighGb !== null && (
                  <SimpleTooltip content={sharedPoolTooltip}>
                    <button
                      type="button"
                      className="absolute top-0 bottom-0 z-10 flex w-2.5 -translate-x-1/2 cursor-help items-stretch justify-center border-0 bg-transparent p-0 focus-visible:z-20"
                      style={{ left: `${sharedPoolThrottlePct}%` }}
                      aria-label={dict.hostSharedPoolThrottleMarker(sharedPoolHighGb)}
                    >
                      <span
                        className="block h-full w-[2px] bg-tone-amber-solid"
                        aria-hidden="true"
                      />
                    </button>
                  </SimpleTooltip>
                )}
              </>
            ) : (
              <div className="flex h-full w-full items-center justify-center text-[10.5px] font-medium text-text-tertiary">
                {node.health === "stale"
                  ? dict.hostSharedPoolStale
                  : dict.hostSharedPoolUnavailable}
              </div>
            )
          ) : (
            isOnline && (
              <>
                {osReservedMemGb > 0 && (
                  <SimpleTooltip
                    content={`${dict.hostOsReservedLabel}: ${formatGbCompact(osReservedMemGb)} GB`}
                  >
                    <div
                      tabIndex={0}
                      className={cn(
                        "alloc-os-hatch h-full shrink-0 border-r border-surface transition-opacity duration-150",
                        hasSpotlight && "opacity-55",
                      )}
                      style={{ width: `${Math.min(100, osMemPct)}%` }}
                    />
                  </SimpleTooltip>
                )}

                {gpuRunningJobs.map((job) => {
                  const memGb = resolveJobMemLimitGb(job);
                  const pct = (memGb / memDenominator) * 100;
                  const color = jobColors.get(job.job_id);
                  if (!color || memGb <= 0) return null;
                  const isActive = hoveredJobId === job.job_id;
                  const isDimmed = hasSpotlight && !isActive;

                  return (
                    <button
                      key={`mem-${job.job_id}`}
                      type="button"
                      aria-label={`#${job.job_id} ${job.owner.display_name} ${formatGbCompact(memGb)} GB`}
                      className={cn(
                        "h-full border-0 border-r border-surface p-0 transition-opacity duration-150 focus-visible:z-10",
                        isCompact ? "min-w-[4px]" : "min-w-[6px]",
                        isDimmed && "opacity-24",
                      )}
                      style={{
                        width: `${pct}%`,
                        backgroundColor: color.tokenVar,
                        boxShadow: isActive
                          ? `inset 0 0 0 1.5px var(--bg-surface)`
                          : undefined,
                      }}
                      onMouseEnter={() => onHoverJob(job.job_id)}
                      onFocus={() => onHoverJob(job.job_id)}
                      onBlur={() => onHoverJob(null)}
                      onClick={() =>
                        onSelect({
                          kind: "job",
                          nodeId: node.node_id,
                          jobId: job.job_id,
                        })
                      }
                    />
                  );
                })}

                {gpuRunningJobs.length > 0 && cpuRunningJobs.length > 0 && (
                  <span
                    className="h-full w-[2px] shrink-0 bg-surface"
                    aria-hidden="true"
                  />
                )}

                {cpuRunningJobs.map((job) => {
                  const memGb = resolveJobMemLimitGb(job);
                  const pct = (memGb / memDenominator) * 100;
                  const color = jobColors.get(job.job_id);
                  if (!color || memGb <= 0) return null;
                  const isActive = hoveredJobId === job.job_id;
                  const isDimmed = hasSpotlight && !isActive;

                  return (
                    <button
                      key={`mem-${job.job_id}`}
                      type="button"
                      aria-label={`#${job.job_id} ${job.owner.display_name} ${formatGbCompact(memGb)} GB`}
                      className={cn(
                        "h-full p-0 transition-opacity duration-150 focus-visible:z-10",
                        isCompact ? "min-w-[4px]" : "min-w-[6px]",
                        isDimmed && "opacity-24",
                      )}
                      style={{
                        width: `${pct}%`,
                        border: `1.5px solid ${color.tokenVar}`,
                        backgroundColor: `color-mix(in srgb, ${color.tokenVar} ${
                          isActive
                            ? "var(--alloc-cpu-mix-hover-pct)"
                            : "var(--alloc-cpu-mix-pct)"
                        }, transparent)`,
                      }}
                      onMouseEnter={() => onHoverJob(job.job_id)}
                      onFocus={() => onHoverJob(job.job_id)}
                      onBlur={() => onHoverJob(null)}
                      onClick={() =>
                        onSelect({
                          kind: "job",
                          nodeId: node.node_id,
                          jobId: job.job_id,
                        })
                      }
                    />
                  );
                })}
              </>
            )
          )}
        </div>
      </div>

      {/* Hover / Focus Popover (centered calmly at top so top-right header readouts stay completely unobstructed) */}
      {hoveredJob && hoveredColor && isOnline && (
        <div
          className="pointer-events-none absolute top-2.5 left-1/2 z-20 w-[min(340px,calc(100%-32px))] -translate-x-1/2 rounded-[12px] border border-strong bg-surface px-3.5 py-2.5 shadow-[var(--shadow-card-hover)] max-[640px]:left-4 max-[640px]:right-4 max-[640px]:translate-x-0"
          role="status"
          aria-live="polite"
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2">
              <Swatch
                kind={hoveredColor.kind}
                tokenVar={hoveredColor.tokenVar}
                active
              />
              <span className="truncate font-mono text-[12px] font-semibold text-foreground">
                #{hoveredJob.job_id}
              </span>
              <span className="truncate text-[12.5px] font-medium text-foreground">
                {hoveredJob.owner.display_name}
              </span>
            </div>
            <span className="shrink-0 font-mono text-[11px] text-text-tertiary">
              {isCpuOnlyJob(hoveredJob)
                ? `CPU · ${hoveredJob.partition}`
                : `GPU ${hoveredJob.allocated_gpu_indices.join(",")} · ${
                    hoveredJob.qos === "dev" ? dict.stateDev : dict.stateBatch
                  }`}
            </span>
          </div>

          <div className="mt-1.5 grid grid-cols-[78px_1fr] gap-x-2 gap-y-0.5 text-[12px] tabular-nums">
            <span className="text-text-tertiary">{dict.hostPopoverCpuCoresLabel}</span>
            <span className="text-foreground">
              {resolveJobCpuLimit(hoveredJob)} cores
              {hoveredJob.allocated_cpu_cores &&
              hoveredJob.allocated_cpu_cores.length > 0
                ? ` (${formatCoreRanges(hoveredJob.allocated_cpu_cores)})`
                : ` (${dict.drawerCpuCoresPending})`}
            </span>

            <span className="text-text-tertiary">{dict.hostPopoverMemoryLabel}</span>
            <span className="text-foreground">
              {isSharedRamMode ? (
                <span>
                  {dict.hostPopoverObservedText(hoveredJob.mem_observed_used_gb ?? null)}
                </span>
              ) : (
                <>
                  {formatGbCompact(resolveJobMemLimitGb(hoveredJob))} GB ·{" "}
                  <span className="text-text-secondary">
                    {dict.hostPopoverObservedText(hoveredJob.mem_observed_used_gb ?? null)}
                  </span>
                </>
              )}
            </span>
          </div>

          <div className="mt-1 text-[11px] text-tone-blue">
            {dict.hostPopoverClickInspect}
          </div>
        </div>
      )}

      {/* 3. Minimalist Interactive Legend Pills (full breakdowns live in hover popover & tooltips) */}
      <div className="flex flex-wrap items-center gap-2">
        {!isOnline ? (
          <span className="text-[12.5px] text-text-tertiary">
            {dict.hostUnavailableReadout}
          </span>
        ) : (
          <>
            {visibleLegendJobs.map((job) => {
              const color = jobColors.get(job.job_id);
              if (!color) return null;
              const isMine = Boolean(
                activeUserId && job.owner.user_id === activeUserId,
              );
              const isActive = hoveredJobId === job.job_id;

              return (
                <button
                  key={`legend-${job.job_id}`}
                  type="button"
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-[9px] border px-2.5 py-1.5 text-[12px] transition-colors duration-150 max-[640px]:min-h-[36px]",
                    isActive
                      ? "border-strong bg-surface-hover"
                      : isMine
                        ? "border-tone-blue-solid/45 bg-surface-subtle hover:border-tone-blue-solid hover:bg-surface-hover"
                        : "border-hairline bg-surface-subtle hover:border-strong hover:bg-surface-hover",
                  )}
                  onMouseEnter={() => onHoverJob(job.job_id)}
                  onMouseLeave={() => onHoverJob(null)}
                  onFocus={() => onHoverJob(job.job_id)}
                  onBlur={() => onHoverJob(null)}
                  onClick={() =>
                    onSelect({
                      kind: "job",
                      nodeId: node.node_id,
                      jobId: job.job_id,
                    })
                  }
                >
                  <Swatch
                    kind={color.kind}
                    tokenVar={color.tokenVar}
                    active={isActive}
                  />
                  <span className="font-mono font-semibold text-foreground">
                    #{job.job_id}
                  </span>
                  <span className="font-medium text-foreground">
                    {job.owner.display_name}
                  </span>
                  {isMine && (
                    <Pill tone="blue" size="sm">
                      {dict.youBadge}
                    </Pill>
                  )}
                </button>
              );
            })}

            {hiddenLegendCount > 0 && !legendExpanded && (
              <button
                type="button"
                className="inline-flex items-center rounded-[9px] border border-hairline bg-surface px-2.5 py-1.5 text-[12px] font-medium text-tone-blue transition-colors hover:border-strong hover:bg-surface-hover max-[640px]:min-h-[36px]"
                onClick={() => setLegendExpanded(true)}
              >
                {dict.hostLegendShowMore(hiddenLegendCount)}
              </button>
            )}

            {legendExpanded && legendJobs.length > MAX_DEFAULT_LEGEND_JOBS && (
              <button
                type="button"
                className="inline-flex items-center rounded-[9px] border border-hairline bg-surface px-2.5 py-1.5 text-[12px] font-medium text-text-secondary transition-colors hover:border-strong hover:bg-surface-hover max-[640px]:min-h-[36px]"
                onClick={() => setLegendExpanded(false)}
              >
                {dict.hostLegendShowLess}
              </button>
            )}

            {/* Minimalist system anchor chips (numeric breakdowns disclosed on hover/focus) */}
            {(osReservedCores > 0 || osReservedMemGb > 0) && (
              <SimpleTooltip
                content={dict.hostOsReservedTooltip(
                  osReservedCores,
                  osReservedMemGb,
                  hasUnpinnedOsCores,
                )}
              >
                <span
                  tabIndex={0}
                  className="inline-flex cursor-default items-center gap-1.5 rounded-[9px] border border-hairline bg-surface px-2.5 py-1.5 text-[12px] text-text-secondary"
                >
                  <Swatch kind="os" />
                  <span>{dict.hostOsReservedLabel}</span>
                </span>
              </SimpleTooltip>
            )}

            {isSharedRamMode && hasValidSharedPoolTelemetry && sharedPoolOtherGb > 0.05 && (
              <SimpleTooltip
                content={`${dict.hostSharedPoolOtherLabel}: ${formatGbCompact(sharedPoolOtherGb)} GB`}
              >
                <span
                  tabIndex={0}
                  className="inline-flex cursor-default items-center gap-1.5 rounded-[9px] border border-hairline bg-surface px-2.5 py-1.5 text-[12px] text-text-secondary"
                >
                  <span
                    className="inline-block size-2.5 shrink-0 rounded-[2.5px] bg-text-tertiary/35"
                    aria-hidden="true"
                  />
                  <span>{dict.hostSharedPoolOtherLabel}</span>
                </span>
              </SimpleTooltip>
            )}

            <SimpleTooltip
              content={`${dict.hostFreeLabel}: ${freeCpus}c · ${
                isSharedRamMode
                  ? sharedPoolFreeGb !== null
                    ? `${formatGbCompact(sharedPoolFreeGb)} GB`
                    : "—"
                  : `${formatGbCompact(freeMemGb)} GB`
              }`}
            >
              <span
                tabIndex={0}
                className="inline-flex cursor-default items-center gap-1.5 rounded-[9px] border border-hairline bg-surface px-2.5 py-1.5 text-[12px] text-text-secondary"
              >
                <Swatch kind="free" />
                <span>{dict.hostFreeLabel}</span>
              </span>
            </SimpleTooltip>

            {runningJobs.length === 0 && (
              <span className="text-[12.5px] text-text-tertiary">
                {dict.hostNoActiveJobs}
              </span>
            )}
          </>
        )}
      </div>

      {/* 4. On-Demand CPU Queue Footer (only when CPU-only pending jobs exist) */}
      {cpuQueueJobs.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 border-t border-hairline pt-3.5">
          <span className="text-[12px] font-semibold text-text-secondary tabular-nums">
            {dict.hostCpuQueueTitle(cpuQueueJobs.length)}
          </span>
          {cpuQueueJobs.map((job) => {
            const isMine = Boolean(
              activeUserId && job.owner.user_id === activeUserId,
            );
            return (
              <button
                key={`cpu-q-${job.job_id}`}
                type="button"
                className="inline-flex items-center gap-1.5 rounded-[9px] border border-dashed border-tone-amber-solid/70 bg-tone-amber-soft/60 px-2.5 py-1.5 text-[12px] text-foreground transition-colors hover:border-tone-amber-solid hover:bg-tone-amber-soft max-[640px]:min-h-[36px]"
                onClick={() =>
                  onSelect({
                    kind: "job",
                    nodeId: node.node_id,
                    jobId: job.job_id,
                  })
                }
              >
                <span className="font-mono font-semibold">#{job.job_id}</span>
                <span>{job.owner.display_name}</span>
                {isMine && (
                  <Pill tone="blue" size="sm">
                    {dict.youBadge}
                  </Pill>
                )}
                <span className="text-text-secondary tabular-nums whitespace-nowrap">
                  {job.requested_cpus}c · {formatGbCompact(job.requested_mem_gb)} GB
                </span>
                {job.queue_position !== null && (
                  <span className="font-mono text-[11px] text-tone-amber tabular-nums">
                    #{job.queue_position}
                  </span>
                )}
                {job.state_explanation?.headline && (
                  <span className="max-w-[180px] truncate text-[11.5px] text-text-tertiary">
                    · {job.state_explanation.headline}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}

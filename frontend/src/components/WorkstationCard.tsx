import { createContext, useContext } from "react";
import { AlertTriangle, ChevronRight, Wrench } from "lucide-react";
import { Pill, type PillTone } from "@/components/ui/pill";
import { StatusDot } from "@/components/ui/status-dot";
import { SimpleTooltip } from "@/components/ui/tooltip";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type {
  DrawerSelection,
  GpuSlotState,
  JobOwnerRef,
  NodeHealth,
  NodeStatusView,
} from "@/types/api";
import { clampPct, cleanNodeTitle, formatMinutes } from "@/utils/format";
import {
  formatMaintRange,
  selectPrimaryMaintenanceWindow,
} from "@/utils/maintenance";
import {
  isCpuOnlyJob,
  resolveJobCpuLimit,
  resolveJobMemLimitGb,
} from "@/utils/resourceColors";

export const CurrentUserContext = createContext<JobOwnerRef | null>(null);

interface WorkstationCardProps {
  node: NodeStatusView;
  dict: Dictionary;
  currentUser?: JobOwnerRef | null;
  onOpenNode: (nodeId: string) => void;
  onSelect: (selection: DrawerSelection) => void;
}

export function healthPillMeta(
  health: NodeHealth,
  dict: Dictionary,
): { label: string; tone: PillTone; className: string } {
  switch (health) {
    case "online":
      return { label: dict.healthOnline, tone: "green", className: "pill pill-green" };
    case "stale":
      return { label: dict.healthStale, tone: "amber", className: "pill pill-amber" };
    case "offline":
      return { label: dict.healthOffline, tone: "red", className: "pill pill-red" };
    default:
      return { label: dict.healthUnknown, tone: "gray", className: "pill pill-gray" };
  }
}

export function gpuStatePillMeta(
  state: GpuSlotState,
  dict: Dictionary,
): { label: string; tone: PillTone; className: string } {
  switch (state) {
    case "free":
      return { label: dict.stateFree, tone: "green", className: "pill pill-green" };
    case "busy_batch":
      return { label: dict.stateBatch, tone: "blue", className: "pill pill-blue" };
    case "busy_dev":
      return { label: dict.stateDev, tone: "teal", className: "pill pill-teal" };
    case "reserved":
      return { label: dict.stateReserved, tone: "purple", className: "pill pill-purple" };
    case "externally_occupied":
      return { label: dict.stateExternal, tone: "red", className: "pill pill-red" };
    case "offline":
      return { label: dict.stateOffline, tone: "gray", className: "pill pill-gray" };
    default:
      return { label: dict.stateUnknown, tone: "gray", className: "pill pill-gray" };
  }
}

function gpuRowFillBgClass(state: GpuSlotState): string {
  switch (state) {
    case "busy_batch":
      return "bg-tone-blue-fill";
    case "busy_dev":
      return "bg-tone-teal-fill";
    case "reserved":
      return "bg-tone-purple-fill";
    case "externally_occupied":
      return "bg-tone-red-fill";
    default:
      return "";
  }
}

export function WorkstationCard({
  node,
  dict,
  currentUser,
  onOpenNode,
  onSelect,
}: WorkstationCardProps) {
  const contextUser = useContext(CurrentUserContext);
  const activeUser = currentUser !== undefined ? currentUser : contextUser;
  const activeUserId = activeUser?.user_id ?? null;

  const healthMeta = healthPillMeta(node.health, dict);
  const isOnline = node.health === "online";

  // Aggregated CPU & RAM breakdown for the compact dual micro-segmented strip (below GPU rows)
  const totalCores = Math.max(
    1,
    node.cpus_total || node.host_resources.total_cpus || 1,
  );
  const allocatableCores = Math.max(
    0,
    node.allocatable_cpus || node.host_resources.allocatable_cpus || 0,
  );
  const osReservedCores = Math.max(0, node.os_reserved_cpus ?? 0);

  const totalMemGb = Math.max(
    1,
    node.mem_total_gb || node.host_resources.total_mem_gb || 1,
  );
  const allocatableMemGb = Math.max(
    0,
    node.allocatable_mem_gb || node.host_resources.allocatable_mem_gb || 0,
  );
  const osReservedMemGb = Math.max(0, node.os_reserved_mem_gb ?? 0);

  const gpuRunningJobs = isOnline
    ? node.running_jobs.filter((j) => !isCpuOnlyJob(j))
    : [];
  const cpuRunningJobs = isOnline
    ? node.running_jobs.filter((j) => isCpuOnlyJob(j))
    : [];
  const cpuQueuedCount = isOnline
    ? node.queue.filter((j) => isCpuOnlyJob(j)).length
    : 0;

  const gpuCpus = gpuRunningJobs.reduce((sum, j) => sum + resolveJobCpuLimit(j), 0);
  const cpuOnlyCpus = cpuRunningJobs.reduce((sum, j) => sum + resolveJobCpuLimit(j), 0);
  const allocatedCpus = gpuCpus + cpuOnlyCpus;
  const freeCpus = Math.max(0, allocatableCores - allocatedCpus);

  const gpuMemGb = gpuRunningJobs.reduce((sum, j) => sum + resolveJobMemLimitGb(j), 0);
  const cpuOnlyMemGb = cpuRunningJobs.reduce((sum, j) => sum + resolveJobMemLimitGb(j), 0);
  const allocatedMemGb = gpuMemGb + cpuOnlyMemGb;
  const freeMemGb = Math.max(0, allocatableMemGb - allocatedMemGb);

  const cpuDenom = Math.max(1, totalCores);
  const osCpuPct = clampPct((osReservedCores / cpuDenom) * 100);
  const gpuCpuPct = clampPct((gpuCpus / cpuDenom) * 100);
  const cpuOnlyCpuPct = clampPct((cpuOnlyCpus / cpuDenom) * 100);

  const memDenom = Math.max(1, totalMemGb);
  const osMemPct = clampPct((osReservedMemGb / memDenom) * 100);
  const gpuMemPct = clampPct((gpuMemGb / memDenom) * 100);
  const cpuOnlyMemPct = clampPct((cpuOnlyMemGb / memDenom) * 100);

  const cpuActivityFooter =
    isOnline && (cpuRunningJobs.length > 0 || cpuQueuedCount > 0)
      ? dict.overviewCpuJobsSummary(cpuRunningJobs.length, cpuQueuedCount)
      : null;

  const myNodeJobCount = activeUserId
    ? node.running_jobs.filter((j) => j.owner.user_id === activeUserId).length +
      node.queue.filter((j) => j.owner.user_id === activeUserId).length
    : 0;
  const hasMyGpu = activeUserId
    ? node.gpus.some(
        (gpu) =>
          gpu.owner?.user_id === activeUserId ||
          Boolean(
            gpu.reservation?.owners.some((o) => o.user_id === activeUserId),
          ),
      )
    : false;
  const hasMyActivity = myNodeJobCount > 0 || hasMyGpu;

  const unavailableBanner =
    node.health === "stale"
      ? dict.staleUnavailableBanner
      : node.health === "offline"
        ? dict.offlineUnavailableBanner
        : node.health === "unknown"
          ? dict.unknownUnavailableBanner
          : null;

  const maintWindow = selectPrimaryMaintenanceWindow(
    node.maintenance_windows,
    node.telemetry_sampled_at ?? new Date().toISOString(),
  );

  return (
    <article
      className={cn(
        "rounded-[var(--radius-xl)] border bg-surface px-6 pt-[22px] pb-[18px] shadow-[var(--shadow-card)] transition-[box-shadow,border-color] duration-200 hover:border-strong hover:shadow-[var(--shadow-card-hover)]",
        hasMyActivity ? "border-tone-blue-solid/35" : "border-hairline",
      )}
    >
      {maintWindow && (
        <div
          className={cn(
            "-mx-6 -mt-[22px] mb-4 flex flex-wrap items-center justify-between gap-2 rounded-t-[var(--radius-xl)] border-b px-6 py-2.5 text-[12px] font-medium",
            maintWindow.state === "ACTIVE"
              ? "border-tone-purple-solid/30 bg-tone-purple-fill text-tone-purple"
              : "border-tone-purple-solid/20 bg-tone-purple-soft text-tone-purple",
          )}
          role="status"
        >
          <span className="inline-flex items-center gap-1.5 font-semibold">
            <Wrench size={13} aria-hidden="true" />
            {maintWindow.state === "ACTIVE"
              ? dict.maintActiveBadge
              : dict.maintScheduledBadge}
          </span>
          <span className="tabular-nums opacity-90">
            {formatMaintRange(maintWindow.start_time, maintWindow.end_time)} (
            {formatMinutes(maintWindow.duration_minutes)})
            {maintWindow.reason ? ` · ${maintWindow.reason}` : ""}
          </span>
        </div>
      )}
      <button
        type="button"
        className="group flex w-full cursor-pointer items-start justify-between gap-3 border-0 bg-transparent p-0 text-left"
        onClick={() => onOpenNode(node.node_id)}
      >
        <div>
          <div className="flex flex-wrap items-center gap-[9px]">
            <StatusDot health={node.health} />
            <h2 className="m-0 text-[16.5px] font-[650] tracking-[-0.02em] text-foreground transition-colors duration-150 group-hover:text-tone-blue">
              {cleanNodeTitle(node.display_name)}
            </h2>
            <span className="font-mono text-[12.5px] text-text-tertiary">
              {node.node_id}
            </span>
          </div>
          {/* Less Is More: hardware count & model only; never OS, Slurm, or cgroup versions. */}
          <div className="mt-[3px] text-[13px] text-text-secondary tabular-nums">
            {node.gpu_count}× {node.gpu_model} · {node.gpu_vram_gb} GB
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2 text-text-tertiary">
          {myNodeJobCount > 0 && (
            <Pill tone="blue" className="tabular-nums">
              {dict.youBadge} · {myNodeJobCount}
            </Pill>
          )}
          {node.queue.length > 0 && isOnline && (
            <Pill tone="gray" className="tabular-nums">
              {dict.queuedCount(node.queue.length)}
            </Pill>
          )}
          {!isOnline && <Pill tone={healthMeta.tone}>{healthMeta.label}</Pill>}
          <ChevronRight
            size={17}
            className="transition-transform duration-150 group-hover:translate-x-0.5 group-hover:text-foreground"
            aria-hidden="true"
          />
        </div>
      </button>

      {unavailableBanner && (
        <div
          className={cn(
            "mt-3 flex items-center gap-2 rounded-[10px] px-3 py-[9px] text-[12.5px] font-medium",
            node.health === "stale"
              ? "bg-tone-amber-soft text-tone-amber"
              : "bg-tone-red-soft text-tone-red",
          )}
          role="status"
        >
          <AlertTriangle size={15} className="shrink-0" aria-hidden="true" />
          <span>{unavailableBanner}</span>
        </div>
      )}

      <div className="mt-3.5 mb-2 flex items-center justify-between text-[11.5px] font-semibold text-text-tertiary">
        <span>{dict.colGpuOwnerState}</span>
        <span>{dict.colVramCompute}</span>
      </div>

      <div className="flex flex-col gap-[9px]">
        {node.gpus.map((gpu) => {
          const stateMeta = gpuStatePillMeta(gpu.state, dict);
          const obs = isOnline ? gpu.observed_usage : null;
          const vramPct =
            obs && obs.vram_total_gb > 0
              ? clampPct((obs.vram_used_gb / obs.vram_total_gb) * 100)
              : 0;
          const computePct = obs
            ? Math.round(clampPct(obs.compute_utilization_pct))
            : null;
          const isOwnedGpu = Boolean(
            activeUserId &&
              (gpu.owner?.user_id === activeUserId ||
                gpu.reservation?.owners.some((o) => o.user_id === activeUserId)),
          );

          return (
            <button
              key={gpu.index}
              type="button"
              className={cn(
                "relative grid min-h-[54px] w-full grid-cols-[minmax(145px,1.15fr)_minmax(140px,1.4fr)_auto] items-center gap-3 overflow-hidden rounded-[12px] border px-3.5 py-[9px] text-left transition-[border-color,transform] duration-150 hover:-translate-y-px hover:border-strong max-[640px]:grid-cols-1 max-[640px]:gap-2",
                gpu.state === "free"
                  ? "bg-tone-green-fill"
                  : gpu.state === "offline" || gpu.state === "unknown"
                    ? "bg-tone-gray-fill"
                    : "bg-surface-subtle",
                isOwnedGpu
                  ? "border-tone-blue-solid shadow-[inset_0_0_0_1px_rgba(0,122,255,0.2)]"
                  : "border-hairline",
              )}
              onClick={() =>
                onSelect({
                  kind: "gpu",
                  nodeId: node.node_id,
                  gpuIndex: gpu.index,
                })
              }
            >
              {gpu.state !== "free" &&
                isOnline &&
                (gpu.state === "reserved" || vramPct > 0) && (
                  <span
                    className={cn(
                      "pointer-events-none absolute inset-y-0 left-0 transition-[width] duration-350 ease-out",
                      gpuRowFillBgClass(gpu.state),
                    )}
                    style={{
                      width: `${gpu.state === "reserved" ? 100 : vramPct}%`,
                    }}
                    aria-hidden="true"
                  />
                )}

              <div className="relative z-1 min-w-0">
                <div className="text-[13.5px] font-[650] text-foreground tabular-nums">
                  GPU {gpu.index}
                </div>
                <div className="text-[12px] text-text-tertiary tabular-nums">
                  {gpu.model} · {gpu.vram_total_gb} GB
                </div>
              </div>

              <div className="relative z-1 flex min-w-0 flex-wrap items-center gap-2">
                {gpu.owner && (
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {gpu.owner.display_name}
                  </span>
                )}
                {isOwnedGpu && <Pill tone="blue">{dict.youBadge}</Pill>}
                <Pill tone={stateMeta.tone}>{stateMeta.label}</Pill>
                {gpu.attention_flag === "low_compute" && gpu.attention_label && (
                  <Pill tone="amber">{gpu.attention_label}</Pill>
                )}
              </div>

              <div className="relative z-1 flex min-w-0 items-center justify-end gap-[18px] text-right tabular-nums max-[640px]:justify-start max-[640px]:text-left">
                <div className="min-w-[48px]">
                  <div className="text-[13.5px] font-[650] text-foreground">
                    {obs ? `${Math.round(vramPct)}%` : "—"}
                  </div>
                  <div className="text-[11.5px] text-text-tertiary">
                    {obs ? `${obs.vram_used_gb.toFixed(1)} GB` : "—"}
                  </div>
                </div>
                <div className="min-w-[48px]">
                  <div
                    className={cn(
                      "text-[13.5px] font-[650]",
                      gpu.attention_flag === "low_compute"
                        ? "text-tone-amber"
                        : computePct !== null && computePct >= 70
                          ? "text-tone-blue"
                          : "text-foreground",
                    )}
                  >
                    {computePct !== null ? `${computePct}%` : "—"}
                  </div>
                  <div className="text-[11.5px] text-text-tertiary">
                    {obs && obs.temperature_c !== null ? `${obs.temperature_c}°C` : "—"}
                  </div>
                </div>
              </div>
            </button>
          );
        })}
      </div>

      {/* Compact dual CPU + RAM micro-segmented bar (DESIGN.md D5: below GPU rows, above footer) */}
      <div className="mt-3.5 grid grid-cols-2 items-center gap-x-5 gap-y-2 border-t border-hairline pt-3 max-[640px]:grid-cols-1">
        <SimpleTooltip
          content={
            isOnline
              ? dict.overviewCpuStripTooltip(
                  allocatedCpus,
                  freeCpus,
                  osReservedCores,
                  cpuRunningJobs.length,
                )
              : dict.hostUnavailableReadout
          }
        >
          <div className="flex cursor-default items-center gap-2.5" tabIndex={0}>
            <span className="w-[32px] shrink-0 text-[11.5px] font-semibold text-text-secondary">
              CPU
            </span>
            <div
              className={cn(
                "flex h-1.5 flex-1 items-stretch overflow-hidden rounded-full border border-hairline",
                isOnline ? "bg-[var(--alloc-free-bg)]" : "bg-tone-gray-fill",
              )}
            >
              {isOnline && osCpuPct > 0 && (
                <span
                  className="alloc-os-hatch h-full shrink-0"
                  style={{ width: `${osCpuPct}%` }}
                  aria-hidden="true"
                />
              )}
              {isOnline && gpuCpuPct > 0 && (
                <span
                  className="h-full shrink-0 bg-[var(--alloc-gpu-0)] transition-[width] duration-350 ease-out"
                  style={{ width: `${gpuCpuPct}%` }}
                  aria-hidden="true"
                />
              )}
              {isOnline && cpuOnlyCpuPct > 0 && (
                <span
                  className="h-full shrink-0 transition-[width] duration-350 ease-out"
                  style={{
                    width: `${cpuOnlyCpuPct}%`,
                    border: "1px solid var(--alloc-cpu-0)",
                    backgroundColor:
                      "color-mix(in srgb, var(--alloc-cpu-0) var(--alloc-cpu-mix-pct), transparent)",
                  }}
                  aria-hidden="true"
                />
              )}
            </div>
            <span className="min-w-[58px] text-right text-[12px] text-text-secondary tabular-nums whitespace-nowrap">
              {isOnline ? `${allocatedCpus}/${allocatableCores}c` : `—/${allocatableCores}c`}
            </span>
          </div>
        </SimpleTooltip>

        <SimpleTooltip
          content={
            isOnline
              ? dict.overviewMemStripTooltip(
                  Math.round(allocatedMemGb),
                  Math.round(freeMemGb),
                  Math.round(osReservedMemGb),
                )
              : dict.hostUnavailableReadout
          }
        >
          <div className="flex cursor-default items-center gap-2.5" tabIndex={0}>
            <span className="w-[32px] shrink-0 text-[11.5px] font-semibold text-text-secondary">
              RAM
            </span>
            <div
              className={cn(
                "flex h-1.5 flex-1 items-stretch overflow-hidden rounded-full border border-hairline",
                isOnline ? "bg-[var(--alloc-free-bg)]" : "bg-tone-gray-fill",
              )}
            >
              {isOnline && osMemPct > 0 && (
                <span
                  className="alloc-os-hatch h-full shrink-0"
                  style={{ width: `${osMemPct}%` }}
                  aria-hidden="true"
                />
              )}
              {isOnline && gpuMemPct > 0 && (
                <span
                  className="h-full shrink-0 bg-[var(--alloc-gpu-0)] transition-[width] duration-350 ease-out"
                  style={{ width: `${gpuMemPct}%` }}
                  aria-hidden="true"
                />
              )}
              {isOnline && cpuOnlyMemPct > 0 && (
                <span
                  className="h-full shrink-0 transition-[width] duration-350 ease-out"
                  style={{
                    width: `${cpuOnlyMemPct}%`,
                    border: "1px solid var(--alloc-cpu-0)",
                    backgroundColor:
                      "color-mix(in srgb, var(--alloc-cpu-0) var(--alloc-cpu-mix-pct), transparent)",
                  }}
                  aria-hidden="true"
                />
              )}
            </div>
            <span className="min-w-[74px] text-right text-[12px] text-text-secondary tabular-nums whitespace-nowrap">
              {isOnline
                ? `${Math.round(allocatedMemGb)}/${Math.round(allocatableMemGb)} GB`
                : `—/${Math.round(allocatableMemGb)} GB`}
            </span>
          </div>
        </SimpleTooltip>
      </div>

      {/* Less Is More: clean availability summary + optional CPU-only activity note */}
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-hairline pt-2.5 text-[12.5px] text-text-secondary tabular-nums">
        <span>
          {isOnline
            ? node.free_gpu_count > 0
              ? dict.gpusFree(node.free_gpu_count)
              : dict.noFreeGpus
            : healthMeta.label}
        </span>
        {cpuActivityFooter && (
          <span className="text-[12px] text-text-tertiary">
            {cpuActivityFooter}
          </span>
        )}
      </div>
    </article>
  );
}

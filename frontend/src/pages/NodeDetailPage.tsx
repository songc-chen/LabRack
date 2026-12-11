import { useState } from "react";
import { AlertTriangle, ArrowLeft, CalendarClock, Plus, Shield } from "lucide-react";
import { GpuLiveCard } from "@/components/GpuLiveCard";
import { GpuTimeline } from "@/components/GpuTimeline";
import { HostResourcesCard } from "@/components/HostResourcesCard";
import { healthPillMeta } from "@/components/WorkstationCard";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Pill } from "@/components/ui/pill";
import { StatusDot } from "@/components/ui/status-dot";
import { sparkKey, type SparklineHistoryMap } from "@/hooks/useFleetPolling";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type {
  DrawerSelection,
  FleetStatusResponse,
  NodeStatusView,
} from "@/types/api";
import { cleanNodeTitle, formatShortDateTime } from "@/utils/format";

interface NodeDetailPageProps {
  nodeId: string;
  fleet: FleetStatusResponse;
  sparklines: SparklineHistoryMap;
  dict: Dictionary;
  isAuthenticated?: boolean;
  onBack: () => void;
  onOpenLaunch: (node: NodeStatusView) => void;
  onOpenReservation?: (node: NodeStatusView) => void;
  onSelect: (selection: DrawerSelection) => void;
}

export function NodeDetailPage({
  nodeId,
  fleet,
  sparklines,
  dict,
  isAuthenticated = false,
  onBack,
  onOpenLaunch,
  onOpenReservation,
  onSelect,
}: NodeDetailPageProps) {
  const [hoveredJobId, setHoveredJobId] = useState<string | null>(null);
  const node = fleet.nodes.find((n) => n.node_id === nodeId);

  if (!node) {
    return (
      <EmptyState>
        <span>{dict.nodeNotFound(nodeId)}</span>
        <Button type="button" variant="secondary" size="sm" onClick={onBack}>
          {dict.backToOverview}
        </Button>
      </EmptyState>
    );
  }

  const healthMeta = healthPillMeta(node.health, dict);
  const isOnline = node.health === "online";

  const unavailableBanner =
    node.health === "stale"
      ? dict.staleUnavailableBanner
      : node.health === "offline"
        ? dict.offlineUnavailableBanner
        : node.health === "unknown"
          ? dict.unknownUnavailableBanner
          : null;

  return (
    <>
      <section className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <button
            type="button"
            className="mb-1.5 inline-flex items-center gap-[5px] border-0 bg-transparent p-0 text-[13px] font-medium text-tone-blue transition-opacity hover:opacity-80"
            onClick={onBack}
          >
            <ArrowLeft size={15} aria-hidden="true" />
            <span>{dict.backToOverview}</span>
          </button>
          <div className="flex flex-wrap items-center gap-2.5">
            <StatusDot health={node.health} />
            <h2 className="m-0 text-[24px] font-bold tracking-[-0.025em] text-foreground">
              {cleanNodeTitle(node.display_name)}
            </h2>
            <span className="font-mono text-[12.5px] text-text-tertiary">
              {node.node_id}
            </span>
            <Pill tone={healthMeta.tone}>{healthMeta.label}</Pill>
          </div>
          {/* Less Is More: clean hardware summary only; no OS/Slurm/cgroup or default-quota clutter. */}
          <div className="mt-1 flex flex-wrap items-center gap-3 text-[13px] text-text-secondary tabular-nums">
            <span>
              {node.gpu_count}× {node.gpu_model} · {node.gpu_vram_gb} GB
            </span>
            <span>
              {node.host_resources.allocatable_cpus} vCPU ·{" "}
              {Math.round(node.host_resources.allocatable_mem_gb)} GB RAM
            </span>
            {isOnline && (
              <span>
                {node.free_gpu_count > 0
                  ? dict.gpusFree(node.free_gpu_count)
                  : dict.noFreeGpus}
              </span>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2.5">
          {isAuthenticated && onOpenReservation && (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={() => onOpenReservation(node)}
            >
              <Shield size={15} />
              <span>{dict.requestReservation}</span>
            </Button>
          )}
          <Button
            type="button"
            disabled={!isOnline}
            onClick={() => onOpenLaunch(node)}
          >
            <Plus size={16} />
            <span>{dict.launchJob}</span>
          </Button>
        </div>
      </section>

      {unavailableBanner && (
        <div
          className={cn(
            "flex items-center gap-2 rounded-[10px] px-3 py-[9px] text-[12.5px] font-medium",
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

      {/* Upper band: nvitop-style horizontal live GPU cards with browser-RAM sparklines */}
      <section className="flex flex-col gap-3.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h3 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
            {dict.liveGpusTitle}
          </h3>
        </div>
        <div className="grid grid-cols-2 gap-4 max-[960px]:grid-cols-1">
          {node.gpus.map((gpu) => (
            <GpuLiveCard
              key={gpu.index}
              nodeId={node.node_id}
              nodeHealth={node.health}
              telemetryAgeSeconds={node.telemetry_age_seconds}
              gpu={gpu}
              samples={sparklines[sparkKey(node.node_id, gpu.index)] ?? []}
              dict={dict}
              isHighlighted={Boolean(hoveredJobId && gpu.job_id === hoveredJobId)}
              onHoverJob={setHoveredJobId}
              onSelect={onSelect}
            />
          ))}
        </div>
      </section>

      {/* Middle band: CPU Core Ownership Matrix + Job-Segmented Memory Bar + on-demand CPU Queue */}
      <HostResourcesCard
        node={node}
        dict={dict}
        hoveredJobId={hoveredJobId}
        onHoverJob={setHoveredJobId}
        onSelect={onSelect}
      />

      {/* Lower band: wide GPU Timeline Swimlanes + on-demand Unscheduled strip (no redundant queue table) */}
      <GpuTimeline
        node={node}
        referenceTimeIso={fleet.generated_at}
        dict={dict}
        onSelect={onSelect}
      />

      {node.upcoming_reservations && node.upcoming_reservations.length > 0 && (
        <section
          className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
          aria-label={dict.upcomingReservationsTitle}
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <CalendarClock size={16} className="text-tone-purple" aria-hidden="true" />
              <h3 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
                {dict.upcomingReservationsTitle}
              </h3>
            </div>
            <Pill tone="purple" className="tabular-nums">
              {node.upcoming_reservations.length}
            </Pill>
          </div>
          <div className="flex flex-col gap-2">
            {node.upcoming_reservations.map((res) => (
              <button
                key={res.reservation_name}
                type="button"
                className="flex w-full flex-wrap items-center justify-between gap-2.5 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle px-3.5 py-[11px] text-left transition-colors duration-150 hover:border-strong"
                onClick={() =>
                  onSelect({
                    kind: "reservation",
                    nodeId: node.node_id,
                    reservationName: res.reservation_name,
                  })
                }
              >
                <div className="flex flex-col gap-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <Pill tone="purple" className="font-mono">
                      {res.reservation_name}
                    </Pill>
                    <span className="text-[13px] font-semibold text-foreground">
                      {res.owners.map((o) => o.display_name).join(", ")}
                    </span>
                    <Pill tone="gray" className="tabular-nums">
                      {res.whole_node
                        ? dict.drawerWholeNodeScope
                        : `${res.gpu_count} GPU`}
                    </Pill>
                  </div>
                  {res.reason && (
                    <span className="text-[12.5px] text-text-secondary">
                      {res.reason}
                    </span>
                  )}
                </div>
                <div className="text-right text-[12px] text-text-tertiary tabular-nums">
                  <div>
                    {dict.startsAt}: {formatShortDateTime(res.start_time)}
                  </div>
                  <div>
                    {dict.drawerEndsLabel}: {formatShortDateTime(res.end_time)}
                  </div>
                </div>
              </button>
            ))}
          </div>
        </section>
      )}
    </>
  );
}

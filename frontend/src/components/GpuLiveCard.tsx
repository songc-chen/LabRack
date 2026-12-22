import { Flame, Thermometer } from "lucide-react";
import { gpuStatePillMeta } from "@/components/WorkstationCard";
import { Pill, type PillTone } from "@/components/ui/pill";
import { ProgressBar } from "@/components/ui/progress-bar";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type {
  DrawerSelection,
  GpuSlotView,
  GpuSparkSample,
  NodeHealth,
} from "@/types/api";
import { clampPct } from "@/utils/format";

interface GpuLiveCardProps {
  nodeId: string;
  nodeHealth: NodeHealth;
  telemetryAgeSeconds: number | null;
  gpu: GpuSlotView;
  samples: GpuSparkSample[];
  dict: Dictionary;
  isHighlighted?: boolean;
  onHoverJob?: (jobId: string | null) => void;
  onSelect: (selection: DrawerSelection) => void;
}

function buildPolylinePoints(values: number[], width: number, height: number): string {
  if (values.length === 0) return "";
  if (values.length === 1) {
    const y = height - (clampPct(values[0]) / 100) * height;
    return `0,${y.toFixed(1)} ${width},${y.toFixed(1)}`;
  }
  const stepX = width / (values.length - 1);
  return values
    .map((val, idx) => {
      const x = idx * stepX;
      const y = height - (clampPct(val) / 100) * height;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

function barTone(state: GpuSlotView["state"]): PillTone {
  switch (state) {
    case "free":
      return "green";
    case "busy_batch":
      return "blue";
    case "busy_dev":
      return "teal";
    case "reserved":
      return "purple";
    case "externally_occupied":
      return "red";
    default:
      return "gray";
  }
}

export function GpuLiveCard({
  nodeId,
  nodeHealth,
  telemetryAgeSeconds,
  gpu,
  samples,
  dict,
  isHighlighted = false,
  onHoverJob,
  onSelect,
}: GpuLiveCardProps) {
  const isOnline = nodeHealth === "online";
  const obs = isOnline ? gpu.observed_usage : null;
  const pillMeta = gpuStatePillMeta(gpu.state, dict);

  const vramPct =
    obs && obs.vram_total_gb > 0
      ? clampPct((obs.vram_used_gb / obs.vram_total_gb) * 100)
      : 0;
  const computePct = obs ? clampPct(obs.compute_utilization_pct) : 0;

  const svgWidth = 220;
  const svgHeight = 36;
  const computePoints = buildPolylinePoints(
    samples.map((s) => s.computePct),
    svgWidth,
    svgHeight,
  );
  const vramPoints = buildPolylinePoints(
    samples.map((s) => s.vramPct),
    svgWidth,
    svgHeight,
  );

  const areaPoints =
    computePoints && samples.length > 0
      ? `0,${svgHeight} ${computePoints} ${svgWidth},${svgHeight}`
      : "";

  const slotTone = barTone(gpu.state);
  const showSampleAge =
    !isOnline || (telemetryAgeSeconds !== null && telemetryAgeSeconds > 15);

  return (
    <button
      type="button"
      className={cn(
        "flex flex-col gap-3.5 rounded-[var(--radius-lg)] border bg-surface px-5 py-[18px] text-left shadow-[var(--shadow-card)] transition-[border-color,box-shadow,transform] duration-150 hover:-translate-y-px hover:border-strong hover:shadow-[var(--shadow-card-hover)]",
        isHighlighted
          ? "border-tone-blue-solid/60 shadow-[var(--shadow-card-hover)]"
          : "border-hairline",
      )}
      onMouseEnter={() => {
        if (gpu.job_id) onHoverJob?.(gpu.job_id);
      }}
      onMouseLeave={() => {
        if (gpu.job_id) onHoverJob?.(null);
      }}
      onClick={() => onSelect({ kind: "gpu", nodeId, gpuIndex: gpu.index })}
    >
      <div className="flex items-start justify-between gap-2.5">
        <div>
          <div className="text-[15px] font-[650] text-foreground tabular-nums">
            GPU {gpu.index}
          </div>
          <div className="text-[12px] text-text-tertiary tabular-nums">
            {gpu.model} · {gpu.vram_total_gb} GB
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-end gap-1.5">
          <Pill tone={pillMeta.tone}>{pillMeta.label}</Pill>
          {gpu.attention_flag === "low_compute" && gpu.attention_label && (
            <Pill tone="amber">{gpu.attention_label}</Pill>
          )}
        </div>
      </div>

      <div className="flex items-center justify-between text-[13px] text-text-secondary">
        <span>
          {gpu.owner
            ? gpu.owner.display_name
            : gpu.state === "free"
              ? dict.available
              : pillMeta.label}
        </span>
        {gpu.job_id && <span className="font-mono">#{gpu.job_id}</span>}
      </div>

      <div className="flex flex-col gap-[9px]">
        <div className="flex flex-col gap-[5px]">
          <div className="flex items-center justify-between text-[12px] text-text-secondary tabular-nums">
            <span>{dict.vramLabel}</span>
            <span className="font-semibold text-foreground">
              {obs
                ? `${obs.vram_used_gb.toFixed(1)} / ${obs.vram_total_gb.toFixed(0)} GB (${Math.round(vramPct)}%)`
                : "—"}
            </span>
          </div>
          <ProgressBar value={obs ? vramPct : 0} tone={slotTone} />
        </div>

        <div className="flex flex-col gap-[5px]">
          <div className="flex items-center justify-between text-[12px] text-text-secondary tabular-nums">
            <span>{dict.computeLabel}</span>
            <span className="font-semibold text-foreground">
              {obs ? `${Math.round(computePct)}%` : "—"}
            </span>
          </div>
          <ProgressBar
            value={obs ? computePct : 0}
            tone={gpu.attention_flag === "low_compute" ? "amber" : slotTone}
          />
        </div>
      </div>

      {/* Browser-RAM-only sliding-window SVG sparkline (zero backend TSDB). */}
      <div className="flex flex-col gap-[5px] rounded-[10px] bg-surface-subtle px-3 pt-[9px] pb-[7px]">
        {isOnline && samples.length > 0 ? (
          <>
            <svg
              className="block h-9 w-full overflow-visible"
              viewBox={`0 0 ${svgWidth} ${svgHeight}`}
              preserveAspectRatio="none"
              aria-hidden="true"
            >
              <line
                x1="0"
                y1={svgHeight * 0.5}
                x2={svgWidth}
                y2={svgHeight * 0.5}
                stroke="var(--border-hairline)"
                strokeDasharray="3 3"
              />
              {areaPoints && (
                <polygon
                  points={areaPoints}
                  fill="var(--color-blue-soft)"
                  opacity="0.7"
                />
              )}
              <polyline
                points={vramPoints}
                fill="none"
                stroke="var(--text-tertiary)"
                strokeWidth="1.25"
                strokeDasharray="3 3"
              />
              <polyline
                points={computePoints}
                fill="none"
                stroke="var(--color-blue-solid)"
                strokeWidth="1.8"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            <div className="flex items-center justify-end gap-3 text-[11px] text-text-tertiary">
              <span className="inline-flex items-center gap-1.5">
                <svg width="14" height="6" viewBox="0 0 14 6" aria-hidden="true">
                  <line
                    x1="0"
                    y1="3"
                    x2="14"
                    y2="3"
                    stroke="var(--color-blue-solid)"
                    strokeWidth="2"
                    strokeLinecap="round"
                  />
                </svg>
                <span>{dict.computeLabel}</span>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <svg width="14" height="6" viewBox="0 0 14 6" aria-hidden="true">
                  <line
                    x1="0"
                    y1="3"
                    x2="14"
                    y2="3"
                    stroke="var(--text-tertiary)"
                    strokeWidth="1.5"
                    strokeDasharray="3 2.5"
                  />
                </svg>
                <span>{dict.vramLabel}</span>
              </span>
            </div>
          </>
        ) : (
          <div className="flex items-center justify-between text-[11px] text-text-tertiary">
            {dict.sparklineUnavailable}
          </div>
        )}
      </div>

      <div className="flex items-center justify-between gap-2.5 border-t border-hairline pt-2.5 text-[12px] text-text-secondary tabular-nums">
        <div className="flex items-center gap-3.5">
          <span className="inline-flex items-center gap-1">
            <Thermometer size={13} aria-hidden="true" />
            <span>
              {obs && obs.temperature_c !== null ? `${obs.temperature_c}°C` : "—"}
            </span>
          </span>
          <span className="inline-flex items-center gap-1">
            <Flame size={13} aria-hidden="true" />
            <span>
              {obs
                ? `${Math.round(obs.power_watts)} / ${Math.round(obs.power_limit_watts)} W`
                : "—"}
            </span>
          </span>
        </div>
        {showSampleAge && (
          <span className={!isOnline ? "text-tone-amber" : "text-text-tertiary"}>
            {isOnline && telemetryAgeSeconds !== null
              ? dict.sampledAgo(telemetryAgeSeconds)
              : dict.sampledUnavailable}
          </span>
        )}
      </div>
    </button>
  );
}

import { ChevronDown } from "lucide-react";
import {
  formatFullDateTime,
  formatUsageMinutes,
  formatUsagePct,
  formatUsageTimeRange,
} from "@/components/AdminUsageOverview";
import { Pill, type PillTone } from "@/components/ui/pill";
import { SimpleTooltip } from "@/components/ui/tooltip";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type { CompletedJobView } from "@/types/api";

export function isCompletedOverRequestFlagged(job: CompletedJobView): boolean {
  return Boolean(job.is_severe_over_request && !job.is_interactive);
}

export function completedGpuUtilTone(
  pct: number | null | undefined,
  isInteractive?: boolean,
): string {
  if (pct === null || pct === undefined) return "text-text-tertiary";
  if (isInteractive) return "text-foreground";
  if (pct < 20) return "font-semibold text-tone-red";
  if (pct < 50) return "font-medium text-tone-amber";
  return "text-foreground";
}

export function formatCompletedTimeSpan(
  job: CompletedJobView,
  dict: Dictionary,
): string {
  const startIso = job.started_at ?? job.submitted_at;
  if (job.ended_at) {
    return formatUsageTimeRange(
      startIso,
      job.ended_at,
      job.state,
      dict.adminUsageJobStateRunning,
    );
  }
  return formatFullDateTime(startIso);
}

export interface CompletedHistoryCardProps {
  job: CompletedJobView;
  badge: { tone: PillTone; label: string };
  commandPreview: string;
  expanded: boolean;
  dict: Dictionary;
  onToggle: () => void;
}

export function CompletedHistoryCard({
  job,
  badge,
  commandPreview,
  expanded,
  dict,
  onToggle,
}: CompletedHistoryCardProps) {
  const showOverReq = isCompletedOverRequestFlagged(job);
  const resLabel =
    job.gpu_count > 0
      ? `${job.gpu_count} GPU${job.gpu_model ? ` · ${job.gpu_model}` : ""}`
      : dict.adminUsageCpuOnlySpec(job.cpus);

  const avgGpuUtil = job.avg_gpu_util_pct ?? null;
  const activeGpuRatio = job.active_gpu_ratio_pct ?? null;
  const avgVramUsed = job.avg_vram_used_gb ?? null;
  const vramTotal = job.vram_total_gb ?? null;
  const avgVramPct = job.avg_vram_pct ?? null;
  const avgCpuUtil = job.avg_cpu_util_pct ?? null;
  const effectiveCpuCores = job.effective_cpu_cores ?? null;
  const maxRssGb = job.max_rss_gb ?? null;
  const walltimeFill = job.walltime_fill_pct ?? null;

  return (
    <article
      className={cn(
        "shrink-0 overflow-hidden rounded-[13px] border transition-colors",
        showOverReq
          ? "border-tone-amber-solid/35 bg-tone-amber-soft/30"
          : "border-hairline bg-surface-subtle/75 hover:border-strong",
      )}
    >
      <button
        type="button"
        aria-expanded={expanded}
        onClick={onToggle}
        className="flex w-full cursor-pointer flex-col gap-2 border-0 bg-transparent px-3.5 py-2.5 text-left"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="font-mono text-[13px] font-semibold text-foreground">
              #{job.job_id}
            </span>
            <Pill tone={badge.tone} size="sm">
              {badge.label}
            </Pill>
            <Pill tone="gray" size="sm" className="font-mono">
              {job.node_id}
            </Pill>
            <Pill tone={job.gpu_count > 0 ? "blue" : "gray"} size="sm">
              {resLabel}
            </Pill>
            {job.is_interactive && (
              <Pill tone="teal" size="sm">
                {dict.meHistoryInteractiveBadge}
              </Pill>
            )}
            {showOverReq && (
              <SimpleTooltip
                content={dict.meHistoryOverReqTooltip(
                  formatUsageMinutes(job.walltime_limit_minutes),
                  formatUsageMinutes(job.elapsed_minutes),
                  formatUsagePct(walltimeFill),
                )}
              >
                <span
                  className="inline-flex cursor-help"
                  onClick={(e) => e.stopPropagation()}
                >
                  <Pill tone="amber" size="sm">
                    {dict.adminUsageJobOverReqBadge}
                  </Pill>
                </span>
              </SimpleTooltip>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-2 text-[11.5px] text-text-tertiary tabular-nums">
            <span>{formatCompletedTimeSpan(job, dict)}</span>
            <ChevronDown
              size={14}
              className={cn(
                "shrink-0 text-text-tertiary transition-transform duration-150",
                expanded && "rotate-180 text-tone-blue",
              )}
              aria-hidden="true"
            />
          </div>
        </div>

        <SimpleTooltip
          side="top"
          align="start"
          contentClassName="max-w-[420px]"
          content={
            <div className="flex flex-col gap-1 font-mono text-[11.5px]">
              <span className="break-all">{commandPreview}</span>
              {job.work_dir && (
                <span className="text-text-tertiary">{job.work_dir}</span>
              )}
            </div>
          }
        >
          <code className="block w-full truncate rounded-[7px] bg-surface/80 px-2.5 py-1 font-mono text-[12px] text-foreground/90">
            {commandPreview}
          </code>
        </SimpleTooltip>
      </button>

      {expanded && (
        <div className="border-t border-hairline/60 bg-surface/50 px-3.5 py-2.5">
          <div className="grid grid-cols-2 gap-x-3 gap-y-1.5 text-[11px] tabular-nums sm:grid-cols-5">
            <div>
              <span className="text-text-tertiary">
                {dict.adminUsageMetricGpuUtil}
              </span>
              <div
                className={cn(
                  "mt-0.5 text-[12.5px]",
                  completedGpuUtilTone(avgGpuUtil, job.is_interactive),
                )}
              >
                {avgGpuUtil === null ? (
                  <SimpleTooltip content={dict.adminUsageNullGpuTip}>
                    <span className="cursor-help border-b border-dashed border-text-tertiary/40">
                      —
                    </span>
                  </SimpleTooltip>
                ) : (
                  formatUsagePct(avgGpuUtil)
                )}
              </div>
            </div>

            <div>
              <span className="text-text-tertiary">
                {dict.adminUsageMetricGpuActive}
              </span>
              <div className="mt-0.5 text-[12.5px] text-foreground">
                {activeGpuRatio === null ? (
                  <SimpleTooltip content={dict.adminUsageNullGpuTip}>
                    <span className="cursor-help border-b border-dashed border-text-tertiary/40 text-text-tertiary">
                      —
                    </span>
                  </SimpleTooltip>
                ) : (
                  formatUsagePct(activeGpuRatio)
                )}
              </div>
            </div>

            <div>
              <span className="text-text-tertiary">
                {dict.adminUsageMetricVram}
              </span>
              <div className="mt-0.5 text-[12.5px] text-foreground">
                {avgVramUsed !== null && vramTotal !== null ? (
                  <SimpleTooltip
                    content={dict.meHistoryVramTooltip(
                      avgVramUsed,
                      vramTotal,
                      avgVramPct,
                    )}
                  >
                    <span className="cursor-help">
                      {avgVramUsed.toFixed(1)}/{Math.round(vramTotal)}G
                    </span>
                  </SimpleTooltip>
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
                {dict.adminUsageMetricCpuUtil}
              </span>
              <div className="mt-0.5 text-[12.5px] text-foreground">
                {avgCpuUtil !== null ? (
                  <SimpleTooltip
                    content={dict.meHistoryCpuTooltip(
                      effectiveCpuCores,
                      job.cpus,
                      maxRssGb,
                    )}
                  >
                    <span className="cursor-help border-b border-dashed border-text-tertiary/30">
                      {formatUsagePct(avgCpuUtil)}
                    </span>
                  </SimpleTooltip>
                ) : (
                  <SimpleTooltip content={dict.adminUsageNullCpuTip}>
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
                <span
                  className={
                    showOverReq ? "font-semibold text-tone-amber" : undefined
                  }
                >
                  {formatUsagePct(walltimeFill)}
                </span>{" "}
                <span className="text-[11px] text-text-tertiary">
                  ({formatUsageMinutes(job.elapsed_minutes)}/
                  {formatUsageMinutes(job.walltime_limit_minutes)})
                </span>
              </div>
            </div>
          </div>
        </div>
      )}
    </article>
  );
}

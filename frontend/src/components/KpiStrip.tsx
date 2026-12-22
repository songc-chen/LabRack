import { Gauge, Server, Zap } from "lucide-react";
import { Pill } from "@/components/ui/pill";
import type { Dictionary } from "@/i18n/dictionary";
import type { FleetSummary } from "@/types/api";

interface KpiStripProps {
  summary: FleetSummary;
  dict: Dictionary;
}

export function KpiStrip({ summary, dict }: KpiStripProps) {
  const totalNodes =
    summary.total_nodes ||
    summary.online_nodes + summary.stale_or_offline_nodes;

  return (
    <section
      className="grid grid-cols-3 gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface px-6 py-[18px] shadow-[var(--shadow-card)] max-[960px]:grid-cols-2"
      aria-label="Fleet summary"
    >
      <div className="flex min-w-0 items-center gap-3.5">
        <span
          className="grid size-10 shrink-0 place-items-center rounded-[12px] bg-tone-green-soft text-tone-green"
          aria-hidden="true"
        >
          <Server size={19} />
        </span>
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2 text-[22px] leading-[1.15] font-bold tracking-[-0.025em] text-foreground tabular-nums">
            <span>
              <span>{summary.online_nodes}</span>
              <span className="text-[16px] font-medium text-text-tertiary">
                {" "}
                / {totalNodes}
              </span>
            </span>
            {summary.stale_or_offline_nodes > 0 && (
              <Pill tone="amber" size="sm" className="tabular-nums">
                {dict.kpiOfflineBadge(summary.stale_or_offline_nodes)}
              </Pill>
            )}
          </div>
          <div className="mt-0.5 text-[12.5px] text-text-secondary">
            {dict.kpiOnlineNodes}
          </div>
        </div>
      </div>

      <div className="flex min-w-0 items-center gap-3.5">
        <span
          className="grid size-10 shrink-0 place-items-center rounded-[12px] bg-tone-green-soft text-tone-green"
          aria-hidden="true"
        >
          <Zap size={19} />
        </span>
        <div className="min-w-0">
          <div className="text-[22px] leading-[1.15] font-bold tracking-[-0.025em] text-foreground tabular-nums">
            <span className="text-tone-green">{summary.free_gpus}</span>
            <span className="text-[16px] font-medium text-text-tertiary">
              {" "}
              / {summary.total_gpus}
            </span>
          </div>
          <div className="mt-0.5 text-[12.5px] text-text-secondary">
            {dict.kpiFreeTotalGpus}
          </div>
        </div>
      </div>

      <div className="flex min-w-0 items-center gap-3.5">
        <span
          className="grid size-10 shrink-0 place-items-center rounded-[12px] bg-tone-blue-soft text-tone-blue"
          aria-hidden="true"
        >
          <Gauge size={19} />
        </span>
        <div className="min-w-0">
          <div className="text-[22px] leading-[1.15] font-bold tracking-[-0.025em] text-foreground tabular-nums">
            {summary.running_jobs}
          </div>
          <div className="mt-0.5 text-[12.5px] text-text-secondary">
            {dict.kpiRunning}
          </div>
        </div>
      </div>
    </section>
  );
}

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  Bot,
  Briefcase,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  ExternalLink,
  FolderOpen,
  History,
  Inbox,
  KeyRound,
  MessageCircle,
  PauseCircle,
  QrCode,
  RefreshCw,
  RotateCcw,
  Search,
  Smartphone,
  ThumbsDown,
  ThumbsUp,
  Trash2,
  X,
} from "lucide-react";
import {
  createBearerToken,
  fetchFleet,
  fetchSessions,
  revokeSession,
} from "@/api/client";
import {
  dismissInboxMessage,
  executeInboxAction,
  fetchInbox,
  fetchWeChatStatus,
  InboxApiError,
  markInboxRead,
  snoozeInboxMessage,
  startWeChatPair,
  unbindWeChat,
  type InboxMessageView,
  type WeChatStatusView,
} from "@/api/inboxClient";
import {
  cancelJob,
  fetchMyHistory,
  fetchMyJobs,
  JobsApiError,
  formatJobError,
  type CompletedJobView,
  type JobTemplateView,
} from "@/api/jobsClient";
import {
  activeLease,
  fetchLeases,
  safeLoopbackUrl,
  writeLease,
  type LeaseView,
} from "@/api/leaseClient";
import {
  fetchSwaps,
  respondToSwap,
  type SwapDecision,
  type SwapRequestView,
  type SwapStatus,
} from "@/api/swapsClient";
import { CompletedHistoryCard } from "@/components/CompletedHistoryCard";
import { LeaseExtensionForm } from "@/components/ExtensionForm";
import { LaunchJobModal } from "@/components/LaunchJobModal";
import { LeasePanel } from "@/components/LeasePanel";
import { PairingCard } from "@/components/PairingCard";
import { SwapHandoverModal } from "@/components/SwapHandoverModal";
import { Button } from "@/components/ui/button";
import { CommandChip } from "@/components/ui/command-chip";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Pill, type PillTone } from "@/components/ui/pill";
import { ProgressBar } from "@/components/ui/progress-bar";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { InfoTooltip, SimpleTooltip } from "@/components/ui/tooltip";
import type { Dictionary, Locale } from "@/i18n/dictionary";
import { formatLeaseEventDetail, leaseCopy, leaseEventTitle } from "@/i18n/leases";
import { cn } from "@/lib/utils";
import type {
  FleetStatusResponse,
  GpuSlotView,
  JobOwnerRef,
  NodeStatusView,
  PrivateJobView,
  TokenInfoView,
} from "@/types/api";
import {
  clampPct,
  copyToClipboard,
  formatEtaWindow,
  formatMinutes,
  formatShortDateTime,
} from "@/utils/format";
import { formatGbCompact, isCpuOnlyJob } from "@/utils/resourceColors";

export interface MePageProps {
  dict: Dictionary;
  locale: Locale;
  isAuthenticated: boolean;
  user: JobOwnerRef | null;
  fleet: FleetStatusResponse | null;
  refreshVersion: number;
  onJobsChanged: () => void;
  onAuthChanged: () => void;
  onNavigate: (path: string) => void;
  onSelectJob: (nodeId: string, jobId: string) => void;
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
    default:
      return { tone: "gray", label: dict.stateUnknown };
  }
}

function shortPath(cwd: string | null | undefined): string {
  if (!cwd) return "";
  const cleaned = cwd.replace(/^\/home\/[^/]+/, "~");
  const parts = cleaned.split("/").filter(Boolean);
  if (parts.length <= 2) return cleaned;
  return `${parts[0]}/…/${parts[parts.length - 1]}`;
}

function resolveJobCommand(
  job: PrivateJobView,
  template?: JobTemplateView,
): string | null {
  const cmd = job.command?.trim() || template?.command?.trim() || null;
  const script = job.script_path?.trim() || template?.script_path?.trim() || null;
  if (script && cmd) {
    return cmd.includes(script) ? cmd : `${script} ${cmd}`;
  }
  return cmd || script || null;
}

function resolveJobWorkDir(
  job: PrivateJobView,
  template?: JobTemplateView,
): string | null {
  return job.work_dir?.trim() || template?.work_dir?.trim() || null;
}

function swapTone(status: SwapStatus): PillTone {
  switch (status) {
    case "applied":
      return "green";
    case "declined":
      return "gray";
    case "aborted":
      return "red";
    case "expired":
      return "amber";
    default:
      return "blue";
  }
}

function JobCommandLine({
  command,
  cwd,
  dict,
  compact = false,
}: {
  command: string;
  cwd?: string | null;
  dict: Dictionary;
  compact?: boolean;
}) {
  const [copied, setCopied] = useState(false);

  const handleCopy = (e: React.MouseEvent) => {
    e.stopPropagation();
    void copyToClipboard(command).then((ok) => {
      if (!ok) return;
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    });
  };

  return (
    <SimpleTooltip
      side="top"
      align="start"
      delayDuration={180}
      contentClassName="max-w-[400px] py-2.5"
      content={
        <div className="flex flex-col gap-1.5">
          <div className="font-mono text-[11.5px] leading-[1.45] break-all text-foreground">
            {command}
          </div>
          {cwd && (
            <div className="flex items-center gap-1.5 border-t border-hairline pt-1.5 font-mono text-[11px] text-text-tertiary">
              <FolderOpen size={11.5} className="shrink-0" aria-hidden="true" />
              <span className="truncate">{cwd}</span>
            </div>
          )}
        </div>
      }
    >
      <div
        className={cn(
          "group flex min-w-0 items-center justify-between gap-1.5 rounded-[8px] border border-hairline bg-surface/85 px-2.5",
          compact ? "py-1" : "py-1.5",
        )}
      >
        <code className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-foreground/90">
          {command}
        </code>
        <button
          type="button"
          onClick={handleCopy}
          aria-label={dict.meCopyCommandLabel}
          className="inline-flex shrink-0 items-center rounded border-0 bg-transparent p-0.5 text-text-tertiary opacity-55 transition-opacity group-hover:opacity-100 hover:text-tone-blue"
        >
          {copied ? (
            <Check size={12} className="text-tone-green" aria-hidden="true" />
          ) : (
            <Copy size={12} aria-hidden="true" />
          )}
        </button>
      </div>
    </SimpleTooltip>
  );
}

function LeaseBannerStrip({
  lease,
  node,
  hasSiblingRunningOnNode = false,
  dict,
  locale,
  onChanged,
}: {
  lease: LeaseView;
  node?: NodeStatusView | null;
  hasSiblingRunningOnNode?: boolean;
  dict: Dictionary;
  locale: Locale;
  onChanged: () => void;
}) {
  const copy = leaseCopy(dict);
  const [action, setAction] = useState<"release" | "extension" | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [copiedSsh, setCopiedSsh] = useState(false);

  const isRunning = lease.state === "running" && !lease.stale;
  const isVerificationPending = lease.state === "submitting" && lease.stale;
  const leaseClass = lease.lease_class ?? (lease.qos === "priority" ? "priority" : "dev");
  const jupyter =
    lease.jupyter_status === "ready" && !lease.stale
      ? safeLoopbackUrl(lease.jupyter_url)
      : null;

  const statusText = isVerificationPending
    ? copy.verificationPending
    : lease.state === "running"
      ? copy.running
      : lease.state === "queued"
        ? copy.queued
        : lease.state === "awaiting_approval"
          ? copy.awaiting
          : lease.state === "submitting"
            ? copy.submitting
            : lease.state === "releasing"
              ? copy.releasing
              : lease.state;

  const connectCommand =
    hasSiblingRunningOnNode
      ? `lab dev --lease ${lease.lease_id}`
      : lease.ssh ?? null;

  const endsLabel = lease.ends_at
    ? new Date(lease.ends_at).toLocaleTimeString(locale === "zh" ? "zh-CN" : "en-US", {
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      })
    : null;

  const remainingMin = lease.ends_at
    ? Math.max(0, Math.round((new Date(lease.ends_at).getTime() - Date.now()) / 60000))
    : null;

  async function mutate(kind: string, payload: object) {
    if (busy) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await writeLease(payload, lease, kind);
      setAction(null);
      onChanged();
    } catch (err) {
      setError(formatJobError(err, copy.failure));
      if (err instanceof JobsApiError && err.status === 409) onChanged();
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className={cn(
        "flex flex-col gap-2.5 rounded-[14px] border px-4 py-3",
        isRunning
          ? "border-tone-teal-solid/30 bg-tone-teal-fill/55"
          : "border-tone-amber-solid/30 bg-tone-amber-soft/55",
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span
            className={cn(
              "size-2 rounded-full",
              isRunning ? "bg-tone-teal-solid" : "bg-tone-amber-solid",
            )}
            aria-hidden="true"
          />
          {lease.job_id && (
            <strong className="font-mono text-[13.5px] text-foreground">
              #{lease.job_id}
            </strong>
          )}
          <code className="text-[11px] text-text-tertiary">
            {lease.lease_id.slice(0, 8)}
          </code>
          <Pill tone={leaseClass === "priority" ? "purple" : "teal"} size="sm">
            {leaseClass === "priority" ? copy.classPriority : copy.classDev}
          </Pill>
          <Pill tone={isRunning ? "teal" : "amber"} size="sm">
            {statusText}
          </Pill>
          <span className="font-mono text-[12px] text-text-secondary">
            {lease.node_id} ·{" "}
            {lease.gpu_count > 0 ? `${lease.gpu_count} GPU` : copy.cpu} ·{" "}
            {formatMinutes(lease.duration_minutes)}
          </span>
        </div>
        {endsLabel && remainingMin !== null && (
          <span className="text-[12px] text-text-secondary tabular-nums">
            {locale === "zh"
              ? `剩余 ${formatMinutes(remainingMin)}（${endsLabel} 结束）`
              : `${formatMinutes(remainingMin)} left (ends ${endsLabel})`}
          </span>
        )}
      </div>

      {isVerificationPending && (
        <p className="m-0 text-[12px] text-tone-amber">
          {copy.verificationPendingBody}
        </p>
      )}

      {lease.wait_reason && !isRunning && (
        <span className="text-[12px] text-text-secondary">
          {lease.wait_reason === "future_start"
            ? `${copy.start}: ${formatShortDateTime(lease.earliest_start, locale)}`
            : lease.wait_reason}
        </span>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2.5">
          {lease.state === "running" && connectCommand && !lease.stale && (
            <button
              type="button"
              onClick={() => {
                void copyToClipboard(connectCommand).then((ok) => {
                  if (!ok) return;
                  setCopiedSsh(true);
                  window.setTimeout(() => setCopiedSsh(false), 1500);
                });
              }}
              className="inline-flex items-center gap-1.5 rounded-[7px] border border-hairline bg-surface px-2 py-0.5 font-mono text-[12px] text-foreground transition-colors hover:border-strong"
            >
              <span>{connectCommand}</span>
              {copiedSsh ? (
                <Check size={11.5} className="text-tone-green" aria-hidden="true" />
              ) : (
                <Copy size={11.5} className="text-text-tertiary" aria-hidden="true" />
              )}
            </button>
          )}
          {jupyter && (
            <a
              href={jupyter}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 text-[12.5px] font-semibold text-tone-teal hover:underline"
            >
              <ExternalLink size={12.5} aria-hidden="true" />
              <span>{copy.openJupyter}</span>
            </a>
          )}
        </div>

        {!lease.stale && (
          <div className="flex flex-wrap items-center gap-1.5">
            {lease.actions.includes("extensions") && action !== "extension" && (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                className="h-7 text-[12px]"
                disabled={busy}
                onClick={() => {
                  setError(null);
                  setNotice(null);
                  setAction("extension");
                }}
              >
                {copy.extend}
              </Button>
            )}
            {action === "release" ? (
              <>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  className="h-7 px-2 text-[11.5px]"
                  disabled={busy}
                  onClick={() => setAction(null)}
                >
                  {dict.myJobsKeepJobBtn}
                </Button>
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  className="h-7 px-2 text-[11.5px]"
                  disabled={busy}
                  onClick={() => void mutate("release", {})}
                >
                  {copy.confirm}
                </Button>
              </>
            ) : (
              lease.actions.includes("release") && (
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  className="h-7 text-[12px]"
                  disabled={busy}
                  onClick={() => setAction("release")}
                >
                  {copy.release}
                </Button>
              )
            )}
          </div>
        )}
      </div>

      {notice && (
        <div
          className="flex items-center gap-2 rounded-[10px] bg-tone-green-soft px-3 py-2 text-[12.5px] font-[550] text-tone-green"
          role="status"
        >
          <Check size={15} aria-hidden="true" className="shrink-0" />
          <span>{notice}</span>
        </div>
      )}

      {action === "extension" && !lease.stale && (
        <div className="border-t border-hairline pt-2.5">
          <LeaseExtensionForm
            lease={lease}
            node={node}
            dict={dict}
            onCancel={() => setAction(null)}
            onSubmitted={(message) => {
              setAction(null);
              setNotice(message);
              onChanged();
            }}
            onRefresh={onChanged}
          />
        </div>
      )}

      {error && (
        <pre
          role="alert"
          className="m-0 rounded-[8px] bg-tone-red-soft p-2 font-mono text-[11.5px] break-words whitespace-pre-wrap text-tone-red"
        >
          {error}
        </pre>
      )}
    </div>
  );
}

function ActiveJobCard({
  job,
  node,
  liveSlots,
  command,
  cwd,
  dict,
  cancelling,
  onCancel,
  onSelect,
}: {
  job: PrivateJobView;
  node: NodeStatusView | undefined;
  liveSlots: GpuSlotView[];
  command: string | null;
  cwd: string | null;
  dict: Dictionary;
  cancelling: boolean;
  onCancel: () => void;
  onSelect: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const isCpuOnly = isCpuOnlyJob(job);
  const memCapGb = job.enforceable_limit?.mem_gb ?? job.requested_mem_gb;

  // Aggregate live GPU telemetry across allocated GPU slots
  const gpuTelemetry = useMemo(() => {
    if (isCpuOnly || liveSlots.length === 0) return null;
    const valid = liveSlots
      .map((s) => s.observed_usage)
      .filter((u): u is NonNullable<typeof u> => Boolean(u));
    if (valid.length === 0) return null;
    const vramUsed = valid.reduce((sum, u) => sum + u.vram_used_gb, 0);
    const vramTotal = valid.reduce((sum, u) => sum + u.vram_total_gb, 0);
    const avgUtil =
      valid.reduce((sum, u) => sum + u.compute_utilization_pct, 0) / valid.length;
    return { vramUsed, vramTotal, avgUtil };
  }, [isCpuOnly, liveSlots]);

  // CPU-only live memory bar: own task + node shared host RAM pool (or cap fallback)
  const ownMemGb = job.mem_observed_used_gb ?? null;
  const isSharedPool = Boolean(
    node &&
      (node.gpu_shared_ram_mode || node.host_resources.gpu_shared_ram_mode) &&
      typeof node.host_resources.shared_pool_mem_max_gb === "number" &&
      node.host_resources.shared_pool_mem_max_gb > 0 &&
      typeof node.host_resources.shared_pool_mem_live_gb === "number",
  );
  const poolMaxGb = isSharedPool
    ? (node?.host_resources.shared_pool_mem_max_gb ?? null)
    : node
      ? node.allocatable_mem_gb || node.host_resources.allocatable_mem_gb || null
      : null;
  const poolUsedGb = isSharedPool
    ? (node?.host_resources.shared_pool_mem_live_gb ?? null)
    : node?.mem_observed_used_gb ?? null;

  const ownPoolPct =
    ownMemGb !== null && poolMaxGb && poolMaxGb > 0
      ? clampPct((ownMemGb / poolMaxGb) * 100)
      : ownMemGb !== null && memCapGb > 0
        ? clampPct((ownMemGb / memCapGb) * 100)
        : 0;
  const otherPoolPct =
    ownMemGb !== null && poolUsedGb !== null && poolMaxGb && poolMaxGb > 0
      ? Math.min(
          100 - ownPoolPct,
          clampPct((Math.max(0, poolUsedGb - ownMemGb) / poolMaxGb) * 100),
        )
      : 0;

  return (
    <article
      onClick={onSelect}
      className="flex cursor-pointer flex-col gap-2.5 rounded-[15px] border border-hairline bg-surface-subtle p-4 transition-colors hover:border-strong"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <strong className="font-mono text-[14px] text-foreground">
            #{job.job_id}
          </strong>
          <Pill tone="gray" size="sm">
            {job.node_id}
          </Pill>
        </div>
        <Pill tone={job.qos === "dev" ? "teal" : "blue"} size="sm">
          {dict.stateRunning}
        </Pill>
      </div>

      {/* Live Resource Bar on top — identical calm typography on both sides */}
      {!isCpuOnly && gpuTelemetry && gpuTelemetry.vramTotal > 0 && (
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between text-[12px] font-normal text-text-secondary tabular-nums">
            <span>
              {dict.vramLabel} {gpuTelemetry.vramUsed.toFixed(1)}/
              {Math.round(gpuTelemetry.vramTotal)} GB
            </span>
            <span>
              {dict.computeLabel} {Math.round(gpuTelemetry.avgUtil)}%
            </span>
          </div>
          <ProgressBar
            value={(gpuTelemetry.vramUsed / gpuTelemetry.vramTotal) * 100}
            tone={job.qos === "dev" ? "teal" : "blue"}
            className="bg-hairline"
          />
        </div>
      )}

      {/* CPU-only job: matching 6px rounded 2-segment live bar (own task + shared pool) */}
      {isCpuOnly && (
        <SimpleTooltip
          content={
            ownMemGb !== null
              ? dict.meCpuMemTooltip(ownMemGb, memCapGb, poolUsedGb, poolMaxGb)
              : dict.drawerObservedMemUnavailable
          }
        >
          <div className="flex cursor-default flex-col gap-1.5">
            <div className="flex items-center justify-between text-[12px] font-normal text-text-secondary tabular-nums">
              <span>
                {dict.meTaskMemLabel}{" "}
                {ownMemGb !== null ? `${ownMemGb.toFixed(1)} GB` : "—"}
              </span>
              <span>
                {poolUsedGb !== null && poolMaxGb !== null
                  ? `${dict.meSharedPoolLabel} ${poolUsedGb.toFixed(1)}/${Math.round(poolMaxGb)} GB`
                  : `${dict.meMemCapLabel} ${formatGbCompact(memCapGb)} GB`}
              </span>
            </div>
            <div className="flex h-1.5 w-full overflow-hidden rounded-full bg-hairline">
              <div
                className="h-full shrink-0 bg-tone-blue-solid transition-[width] duration-350 ease-out"
                style={{
                  width: `${ownMemGb !== null && ownMemGb > 0 ? Math.max(3, ownPoolPct) : 0}%`,
                }}
              />
              {otherPoolPct > 0 && (
                <div
                  className="h-full shrink-0 bg-text-tertiary/35 transition-[width] duration-350 ease-out"
                  style={{ width: `${otherPoolPct}%` }}
                />
              )}
            </div>
          </div>
        </SimpleTooltip>
      )}

      {/* Owner-private submitted command */}
      {command && <JobCommandLine command={command} cwd={cwd} dict={dict} />}

      <div className="flex items-center justify-between text-[12px] text-text-secondary tabular-nums">
        <span>
          {isCpuOnly
            ? `${dict.myJobsCpuOnlyLabel} · ${job.requested_cpus}c · ${formatGbCompact(memCapGb)} GB`
            : `${job.gpu_count} GPU · ${job.requested_cpus}c`}
        </span>
        <span>
          {formatMinutes(job.elapsed_minutes)} /{" "}
          {formatMinutes(job.walltime_limit_minutes)}
        </span>
      </div>

      {/* Footer: working dir tail on left + inline confirm cancel on right */}
      <div
        className="mt-auto flex items-center justify-between gap-2 pt-0.5"
        onClick={(e) => e.stopPropagation()}
      >
        {cwd ? (
          <SimpleTooltip content={<span className="font-mono">{cwd}</span>}>
            <span className="min-w-0 truncate font-mono text-[11px] text-text-tertiary">
              {shortPath(cwd)}
            </span>
          </SimpleTooltip>
        ) : (
          <span />
        )}

        {confirming ? (
          <div className="flex shrink-0 items-center gap-1">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="h-7 px-2 text-[11.5px]"
              disabled={cancelling}
              onClick={() => setConfirming(false)}
            >
              {dict.myJobsKeepJobBtn}
            </Button>
            <Button
              type="button"
              variant="destructive"
              size="sm"
              className="h-7 px-2 text-[11.5px]"
              disabled={cancelling}
              onClick={() => {
                setConfirming(false);
                onCancel();
              }}
            >
              {cancelling ? dict.myJobsCancelling : dict.meConfirmShort}
            </Button>
          </div>
        ) : (
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className="h-7 shrink-0 text-[12px]"
            disabled={cancelling}
            onClick={() => setConfirming(true)}
          >
            <Trash2 size={12} aria-hidden="true" />
            <span>{dict.meCancelShort}</span>
          </Button>
        )}
      </div>
    </article>
  );
}

function CompactJobRow({
  job,
  command,
  cwd,
  eta,
  dict,
  cancelling,
  onCancel,
  onSelect,
}: {
  job: PrivateJobView;
  command: string | null;
  cwd: string | null;
  eta: string | null;
  dict: Dictionary;
  cancelling: boolean;
  onCancel: () => void;
  onSelect: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const resourceText =
    job.gpu_count > 0 ? `${job.gpu_count} GPU` : `${job.requested_cpus} CPU`;

  return (
    <div
      onClick={onSelect}
      className="grid cursor-pointer grid-cols-1 items-center gap-2 px-3.5 py-2.5 transition-colors hover:bg-surface-hover/50 sm:grid-cols-[172px_minmax(0,1fr)_140px] sm:gap-3"
    >
      {/* Left column: strictly aligned status dot, #JobID, node, full GPU/CPU label */}
      <div className="grid grid-cols-[10px_46px_50px_54px] items-center gap-1.5 tabular-nums">
        <span
          className="size-2 rounded-full bg-tone-amber-solid"
          aria-hidden="true"
        />
        <strong className="truncate font-mono text-[13px] leading-none text-foreground">
          #{job.job_id}
        </strong>
        <span className="truncate font-mono text-[12px] leading-none text-text-tertiary">
          {job.node_id}
        </span>
        <span className="text-[12px] leading-none font-medium whitespace-nowrap text-text-secondary">
          {resourceText}
        </span>
      </div>

      {/* Middle column: compact command well (or wait explanation fallback) */}
      <div className="min-w-0">
        {command ? (
          <JobCommandLine command={command} cwd={cwd} dict={dict} compact />
        ) : (
          <span className="block truncate text-[12px] text-text-secondary">
            {job.state_explanation.headline}
          </span>
        )}
      </div>

      {/* Right column: aligned #rank pill, right-aligned ETA, cancel action */}
      <div
        className="flex items-center justify-end gap-2 tabular-nums sm:grid sm:grid-cols-[36px_64px_28px] sm:items-center sm:gap-1.5"
        onClick={(e) => e.stopPropagation()}
      >
        {job.queue_position !== null ? (
          <Pill tone="amber" size="sm" className="justify-self-center">
            #{job.queue_position}
          </Pill>
        ) : (
          <span className="justify-self-center text-[11.5px] text-text-tertiary">—</span>
        )}
        <span className="text-right text-[12px] whitespace-nowrap text-text-tertiary">
          {eta ?? "—"}
        </span>

        {confirming ? (
          <button
            type="button"
            disabled={cancelling}
            onClick={() => {
              setConfirming(false);
              onCancel();
            }}
            onBlur={() => setConfirming(false)}
            className="justify-self-end rounded-md border-0 bg-tone-red-solid px-1.5 py-0.5 text-[11px] font-semibold text-white"
          >
            {dict.meConfirmShort}
          </button>
        ) : (
          <SimpleTooltip content={dict.actionCancel}>
            <button
              type="button"
              disabled={cancelling}
              onClick={() => setConfirming(true)}
              aria-label={dict.actionCancel}
              className="grid size-7 justify-self-end place-items-center rounded-[8px] border-0 bg-transparent text-text-tertiary transition-colors hover:bg-surface hover:text-tone-red"
            >
              <Trash2 size={13.5} aria-hidden="true" />
            </button>
          </SimpleTooltip>
        )}
      </div>
    </div>
  );
}

export function MePage({
  dict,
  locale,
  isAuthenticated,
  user,
  fleet: externalFleet,
  refreshVersion,
  onJobsChanged,
  onAuthChanged,
  onNavigate,
  onSelectJob,
}: MePageProps) {
  const isZh = locale === "zh";

  // Jobs & History state
  const [jobs, setJobs] = useState<PrivateJobView[]>([]);
  const [templates, setTemplates] = useState<JobTemplateView[]>([]);
  const [completedJobs, setCompletedJobs] = useState<CompletedJobView[]>([]);
  const [leases, setLeases] = useState<LeaseView[]>([]);
  const [fetchedFleet, setFetchedFleet] = useState<FleetStatusResponse | null>(null);
  const [loadingJobs, setLoadingJobs] = useState(false);
  const [jobsError, setJobsError] = useState<string | null>(null);
  const [jobsNotice, setJobsNotice] = useState<string | null>(null);
  const [cancellingKey, setCancellingKey] = useState<string | null>(null);
  const [rerunTarget, setRerunTarget] = useState<JobTemplateView | null>(null);
  const [jobFilter, setJobFilter] = useState<"all" | "running" | "pending">("all");
  const [showAllRunning, setShowAllRunning] = useState(false);
  const [showAllPending, setShowAllPending] = useState(false);
  const [historyMode, setHistoryMode] = useState<"templates" | "completed">("templates");
  const [historyQuery, setHistoryQuery] = useState("");
  const [showAllHistory, setShowAllHistory] = useState(false);
  const [expandedCompletedKeys, setExpandedCompletedKeys] = useState<
    Record<string, boolean>
  >({});
  const jobsLoadedOnceRef = useRef(false);

  // Inbox & Swaps state
  const [showDismissed, setShowDismissed] = useState(false);
  const [showAllInbox, setShowAllInbox] = useState(false);
  const [messages, setMessages] = useState<InboxMessageView[]>([]);
  const [unreadCount, setUnreadCount] = useState(0);
  const [swaps, setSwaps] = useState<SwapRequestView[]>([]);
  const [swapsOpen, setSwapsOpen] = useState(false);
  const [swapError, setSwapError] = useState<string | null>(null);
  const [inboxError, setInboxError] = useState<string | null>(null);
  const [busyMessageId, setBusyMessageId] = useState<string | null>(null);
  const [handoverSwapId, setHandoverSwapId] = useState<string | null>(null);
  const inboxAbortRef = useRef<AbortController | null>(null);

  // Personal WeChat ClawBot 1-to-1 QR pairing state
  const [wechatStatus, setWechatStatus] = useState<WeChatStatusView | null>(null);
  const [wechatQrMatrix, setWechatQrMatrix] = useState<number[][] | null>(null);
  const [wechatQrUrl, setWechatQrUrl] = useState<string | null>(null);
  const [wechatBusy, setWechatBusy] = useState(false);
  const [wechatError, setWechatError] = useState<string | null>(null);
  const [wechatExpiredNotice, setWechatExpiredNotice] = useState(false);

  // Tokens state (default expanded since MCP moved into Quick Access card above)
  const [tokensOpen, setTokensOpen] = useState(true);
  const [tokens, setTokens] = useState<TokenInfoView[]>([]);
  const [tokensError, setTokensError] = useState<string | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [newScope, setNewScope] = useState<"cli" | "agent">("agent");
  const [newLabel, setNewLabel] = useState("");
  const [creatingToken, setCreatingToken] = useState(false);
  const [createdToken, setCreatedToken] = useState<string | null>(null);
  const [showRevoked, setShowRevoked] = useState(false);

  const effectiveFleet = externalFleet ?? fetchedFleet;

  // --- Data loaders ---
  const loadJobsAndLeases = useCallback(
    async (silent = false) => {
      if (!isAuthenticated) return;
      if (!silent) setLoadingJobs(true);
      try {
        const [jobsRes, histRes, leaseRes, fleetRes] = await Promise.all([
          fetchMyJobs(),
          fetchMyHistory(),
          fetchLeases().catch(() => null),
          externalFleet ? Promise.resolve(null) : fetchFleet(null),
        ]);
        setJobs(jobsRes.jobs);
        setTemplates(histRes.templates);
        setCompletedJobs(histRes.completed_jobs);
        if (leaseRes) setLeases(leaseRes.leases);
        if (fleetRes) setFetchedFleet(fleetRes);
        setJobsError(null);
      } catch (err) {
        if (err instanceof JobsApiError && err.status === 404) {
          setJobsError(null);
        } else if (!silent) {
          setJobsError(err instanceof Error ? err.message : dict.myJobsLoadError);
        }
      } finally {
        if (!silent) setLoadingJobs(false);
      }
    },
    [isAuthenticated, externalFleet, dict.myJobsLoadError],
  );

  useEffect(() => {
    if (!isAuthenticated) {
      jobsLoadedOnceRef.current = false;
      setJobs([]);
      setTemplates([]);
      setCompletedJobs([]);
      setLeases([]);
      setRerunTarget(null);
      return;
    }
    const silent = jobsLoadedOnceRef.current;
    jobsLoadedOnceRef.current = true;
    void loadJobsAndLeases(silent);
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden") return;
      void loadJobsAndLeases(true);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [isAuthenticated, refreshVersion, loadJobsAndLeases]);

  const loadInboxAndSwaps = useCallback(async () => {
    if (!isAuthenticated) return;
    inboxAbortRef.current?.abort();
    const controller = new AbortController();
    inboxAbortRef.current = controller;
    const { signal } = controller;

    await Promise.all([
      fetchInbox(showDismissed, signal)
        .then((res) => {
          if (signal.aborted) return;
          setMessages(res.messages);
          setUnreadCount(res.unread_count);
          setInboxError(null);
        })
        .catch((err) => {
          if (signal.aborted) return;
          if (err instanceof InboxApiError && [401, 403].includes(err.status)) {
            setMessages([]);
            setUnreadCount(0);
          } else {
            setInboxError(err instanceof Error ? err.message : "Failed to load inbox");
          }
        }),
      fetchSwaps(signal)
        .then((res) => {
          if (signal.aborted) return;
          setSwaps(res.swaps);
          setSwapError(null);
        })
        .catch((err) => {
          if (signal.aborted) return;
          setSwaps([]);
          setSwapError(err instanceof Error ? err.message : null);
        }),
    ]);
    if (!signal.aborted) {
      inboxAbortRef.current = null;
    }
  }, [isAuthenticated, showDismissed]);

  useEffect(() => {
    if (!isAuthenticated) {
      setMessages([]);
      setUnreadCount(0);
      setSwaps([]);
      return;
    }
    void loadInboxAndSwaps();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden" || busyMessageId || handoverSwapId) return;
      void loadInboxAndSwaps();
    }, 10000);
    return () => {
      window.clearInterval(timer);
      inboxAbortRef.current?.abort();
    };
  }, [isAuthenticated, busyMessageId, handoverSwapId, refreshVersion, loadInboxAndSwaps]);

  const loadTokens = useCallback(() => {
    if (!isAuthenticated) return;
    fetchSessions()
      .then((res) => {
        setTokens(res.tokens);
        setTokensError(null);
      })
      .catch((err) => {
        setTokensError(err instanceof Error ? err.message : "Failed to load tokens");
      });
  }, [isAuthenticated]);

  useEffect(() => {
    if (!isAuthenticated) {
      setTokens([]);
      return;
    }
    loadTokens();
    const controller = new AbortController();
    fetchWeChatStatus(false, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return;
        setWechatStatus(next);
        setWechatQrMatrix(next.pending_qrcode_matrix ?? null);
        setWechatQrUrl(next.pending_qrcode_url ?? null);
      })
      .catch(() => {
        // Ignore if WeChat endpoint is unavailable on an older helper.
      });
    return () => controller.abort();
  }, [isAuthenticated, loadTokens]);

  // Auto-poll pending WeChat ClawBot QR confirmation serially while QR is open.
  useEffect(() => {
    if (
      !isAuthenticated ||
      !wechatStatus?.enabled ||
      wechatStatus.bound ||
      wechatStatus.pairing_status !== "pending"
    ) {
      return;
    }
    let cancelled = false;
    let timerId: number | null = null;
    const controller = new AbortController();

    const pollLoop = async () => {
      while (!cancelled && !controller.signal.aborted) {
        try {
          const next = await fetchWeChatStatus(true, controller.signal);
          if (cancelled || controller.signal.aborted) return;
          setWechatStatus(next);
          if (next.bound) {
            setWechatQrMatrix(null);
            setWechatQrUrl(null);
            setWechatExpiredNotice(false);
            setWechatError(null);
            return;
          }
          if (next.pairing_status !== "pending") {
            setWechatQrMatrix(null);
            setWechatQrUrl(null);
            setWechatExpiredNotice(true);
            return;
          }
        } catch (err) {
          if (cancelled || controller.signal.aborted) return;
          if (err instanceof DOMException && err.name === "AbortError") return;
          setWechatError(err instanceof Error ? err.message : String(err));
        }
        if (cancelled || controller.signal.aborted) return;
        await new Promise<void>((resolve) => {
          timerId = window.setTimeout(() => {
            timerId = null;
            resolve();
          }, 1500);
        });
      }
    };

    void pollLoop();

    return () => {
      cancelled = true;
      if (timerId !== null) {
        window.clearTimeout(timerId);
      }
      controller.abort();
    };
  }, [
    isAuthenticated,
    wechatStatus?.enabled,
    wechatStatus?.bound,
    wechatStatus?.pairing_status,
    wechatStatus?.pending_qrcode,
  ]);

  const handleStartWeChatPair = useCallback(async () => {
    setWechatBusy(true);
    setWechatError(null);
    setWechatExpiredNotice(false);
    try {
      const res = await startWeChatPair();
      if (res.bound) {
        const latest = await fetchWeChatStatus(false);
        setWechatStatus(latest);
        setWechatQrMatrix(null);
        setWechatQrUrl(null);
      } else {
        setWechatQrMatrix(res.qrcode_matrix ?? null);
        setWechatQrUrl(res.qrcode_url ?? null);
        setWechatStatus((prev) => ({
          enabled: true,
          owner_user_id: res.owner_user_id,
          bound: false,
          pairing_status: "pending",
          ilink_user_id_masked: prev?.ilink_user_id_masked ?? null,
          active_window: false,
          context_expires_at: null,
          created_at: res.created_at ?? null,
          pending_qrcode: res.qrcode ?? null,
          pending_qrcode_url: res.qrcode_url ?? null,
          pending_qrcode_matrix: res.qrcode_matrix ?? null,
        }));
      }
    } catch (err) {
      setWechatError(err instanceof Error ? err.message : String(err));
    } finally {
      setWechatBusy(false);
    }
  }, []);

  const handleUnbindWeChat = useCallback(async () => {
    setWechatBusy(true);
    setWechatError(null);
    setWechatExpiredNotice(false);
    try {
      await unbindWeChat();
      setWechatQrMatrix(null);
      setWechatQrUrl(null);
      setWechatStatus((prev) =>
        prev
          ? {
              ...prev,
              bound: false,
              pairing_status: "unbound",
              ilink_user_id_masked: null,
              active_window: false,
              context_expires_at: null,
              created_at: null,
              pending_qrcode: null,
              pending_qrcode_url: null,
              pending_qrcode_matrix: null,
            }
          : null,
      );
    } catch (err) {
      setWechatError(err instanceof Error ? err.message : String(err));
    } finally {
      setWechatBusy(false);
    }
  }, []);

  // --- Derived views ---
  const nodeById = useMemo(() => {
    const map = new Map<string, NodeStatusView>();
    for (const n of effectiveFleet?.nodes ?? []) map.set(n.node_id, n);
    return map;
  }, [effectiveFleet]);

  const gpuSlotIndex = useMemo(() => {
    const map = new Map<string, GpuSlotView>();
    for (const node of effectiveFleet?.nodes ?? []) {
      for (const gpu of node.gpus) {
        map.set(`${node.node_id}:${gpu.index}`, gpu);
      }
    }
    return map;
  }, [effectiveFleet]);

  const templateByJobKey = useMemo(() => {
    const map = new Map<string, JobTemplateView>();
    for (const tpl of templates) {
      if (tpl.last_job_id) map.set(`${tpl.node_id}:${tpl.last_job_id}`, tpl);
    }
    return map;
  }, [templates]);

  const activeUserLeases = useMemo(
    () =>
      leases.filter(
        (l) => activeLease(l) && Boolean(user && l.owner_id === user.user_id),
      ),
    [leases, user],
  );

  const displayedJobs = useMemo(
    () => jobs.filter((j) => !j.badges.includes("Interactive Lease")),
    [jobs],
  );

  const runningJobs = useMemo(
    () =>
      displayedJobs.filter(
        (j) =>
          j.state === "running" ||
          j.state === "starting" ||
          j.state === "completing",
      ),
    [displayedJobs],
  );
  const pendingJobs = useMemo(
    () => displayedJobs.filter((j) => j.state === "pending"),
    [displayedJobs],
  );

  const visibleRunning =
    jobFilter === "pending"
      ? []
      : showAllRunning
        ? runningJobs
        : runningJobs.slice(0, 4);
  const visiblePending =
    jobFilter === "running"
      ? []
      : showAllPending
        ? pendingJobs
        : pendingJobs.slice(0, 3);

  const activeJobKeys = useMemo(() => {
    const set = new Set<string>();
    for (const j of jobs) set.add(`${j.node_id}:${j.job_id}`);
    return set;
  }, [jobs]);

  const filteredTemplatesBase = useMemo(
    () =>
      templates.filter(
        (tpl) =>
          !(tpl.last_job_id && activeJobKeys.has(`${tpl.node_id}:${tpl.last_job_id}`)),
      ),
    [templates, activeJobKeys],
  );

  const filteredCompletedBase = useMemo(
    () =>
      completedJobs.filter(
        (cj) =>
          !activeJobKeys.has(`${cj.node_id}:${cj.job_id}`) &&
          !isNonTerminalState(cj.state),
      ),
    [completedJobs, activeJobKeys],
  );

  const completedStateByKey = useMemo(() => {
    const map = new Map<string, string>();
    for (const cj of filteredCompletedBase) {
      map.set(`${cj.node_id}:${cj.job_id}`, cj.state);
    }
    return map;
  }, [filteredCompletedBase]);

  const q = historyQuery.trim().toLowerCase();
  const filteredTemplates = useMemo(
    () =>
      filteredTemplatesBase.filter((t) => {
        if (!q) return true;
        const hay = `${t.script_path ?? ""} ${t.command ?? ""} ${t.node_id} ${t.work_dir}`.toLowerCase();
        return hay.includes(q);
      }),
    [filteredTemplatesBase, q],
  );
  const filteredCompleted = useMemo(
    () =>
      filteredCompletedBase.filter((c) => {
        if (!q) return true;
        const hay = `${c.job_id} ${c.script_path ?? ""} ${c.command ?? ""} ${c.node_id} ${c.work_dir ?? ""}`.toLowerCase();
        return hay.includes(q);
      }),
    [filteredCompletedBase, q],
  );

  const activeHistoryList =
    historyMode === "templates" ? filteredTemplates : filteredCompleted;
  const shownTemplates = showAllHistory
    ? filteredTemplates
    : filteredTemplates.slice(0, 4);
  const shownCompleted = showAllHistory
    ? filteredCompleted
    : filteredCompleted.slice(0, 4);

  const shownMessages = showAllInbox ? messages : messages.slice(0, 4);
  const activeTokens = useMemo(() => tokens.filter((t) => !t.revoked_at), [tokens]);
  const revokedTokens = useMemo(() => tokens.filter((t) => Boolean(t.revoked_at)), [tokens]);
  const totalActiveCount = activeUserLeases.length + displayedJobs.length;

  const rerunInitialNode = useMemo(() => {
    if (!rerunTarget || !effectiveFleet) return null;
    return (
      effectiveFleet.nodes.find((n) => n.node_id === rerunTarget.node_id) ??
      effectiveFleet.nodes[0] ??
      null
    );
  }, [rerunTarget, effectiveFleet]);

  // --- Handlers ---
  const handleCancelJob = async (job: PrivateJobView) => {
    const key = `${job.node_id}:${job.job_id}`;
    setCancellingKey(key);
    setJobsError(null);
    setJobsNotice(null);
    try {
      await cancelJob(job.node_id, job.job_id);
      setJobsNotice(dict.myJobsCancelSuccess(job.job_id, job.node_id));
      await loadJobsAndLeases(true);
      onJobsChanged();
    } catch (err) {
      setJobsError(err instanceof Error ? err.message : dict.myJobsCancelFailed);
    } finally {
      setCancellingKey(null);
    }
  };

  const applyUpdatedInboxCard = (updated: InboxMessageView) => {
    setMessages((prev) =>
      updated.status === "dismissed" && !showDismissed
        ? prev.filter((m) => m.message_id !== updated.message_id)
        : prev.map((m) => (m.message_id === updated.message_id ? updated : m)),
    );
    onJobsChanged();
  };

  const runInboxMutation = async (
    messageId: string,
    fn: () => Promise<InboxMessageView>,
  ) => {
    setBusyMessageId(messageId);
    setInboxError(null);
    try {
      const updated = await fn();
      applyUpdatedInboxCard(updated);
    } catch (err) {
      setInboxError(err instanceof Error ? err.message : "Action failed");
    } finally {
      setBusyMessageId(null);
    }
  };

  const handleSwapRespond = async (
    messageId: string,
    swapId: string,
    decision: SwapDecision,
  ) => {
    setBusyMessageId(messageId);
    setInboxError(null);
    try {
      await respondToSwap(swapId, decision);
      await loadInboxAndSwaps();
      onJobsChanged();
    } catch (err) {
      setInboxError(err instanceof Error ? err.message : "Failed to respond to swap");
      await loadInboxAndSwaps();
    } finally {
      setBusyMessageId(null);
    }
  };

  const handleMintToken = async () => {
    const clean = newLabel.trim();
    if (!clean || creatingToken) return;
    setCreatingToken(true);
    setTokensError(null);
    try {
      const created = await createBearerToken(newScope, clean);
      setCreatedToken(created.token);
      setNewLabel("");
      loadTokens();
    } catch (err) {
      setTokensError(err instanceof Error ? err.message : "Failed to create token");
    } finally {
      setCreatingToken(false);
    }
  };

  const handleRevokeToken = async (item: TokenInfoView) => {
    setRevokingId(item.token_id);
    setTokensError(null);
    try {
      await revokeSession(item.token_id);
      if (item.is_current) {
        onAuthChanged();
      } else {
        loadTokens();
      }
    } catch (err) {
      setTokensError(err instanceof Error ? err.message : "Revocation failed");
    } finally {
      setRevokingId(null);
    }
  };

  if (!isAuthenticated) {
    return <PairingCard dict={dict} />;
  }

  return (
    <>
      {jobsError && (
        <div
          role="alert"
          className="flex items-center gap-2.5 rounded-[var(--radius-lg)] border border-tone-red-solid bg-surface px-[18px] py-3 shadow-[var(--shadow-card)]"
        >
          <AlertCircle size={15} className="shrink-0 text-tone-red" aria-hidden="true" />
          <span className="text-[13px] text-tone-red">{jobsError}</span>
        </div>
      )}

      {jobsNotice && (
        <div
          role="status"
          className="flex items-center justify-between rounded-[var(--radius-lg)] border border-tone-blue-solid bg-surface px-[18px] py-[11px] shadow-[var(--shadow-card)]"
        >
          <span className="text-[13px] font-medium text-tone-blue">{jobsNotice}</span>
          <button
            type="button"
            onClick={() => setJobsNotice(null)}
            aria-label={dict.close}
            className="border-0 bg-transparent p-0.5 text-text-tertiary hover:text-foreground"
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Validated Variant A1: 60/40 Smart-Tiered Dual-Column Bento Split */}
      <div className="grid grid-cols-1 items-start gap-6 lg:grid-cols-[minmax(0,1.55fr)_minmax(310px,1fr)]">
        {/* LEFT COLUMN (~60%): Active Compute + Job History */}
        <div className="flex min-w-0 flex-col gap-5">
          {/* MY JOBS */}
          <section
            className="flex flex-col gap-4 rounded-[var(--radius-xl)] border border-hairline bg-surface p-5 shadow-[var(--shadow-card)]"
            aria-label={dict.myJobsSectionTitle}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Briefcase size={16} className="text-text-secondary" aria-hidden="true" />
                <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
                  {dict.myJobsSectionTitle}
                </h2>
                <Pill tone="gray" size="sm" className="tabular-nums">
                  {totalActiveCount}
                </Pill>
              </div>

              <div className="flex items-center gap-2">
                {displayedJobs.length >= 4 && (
                  <SegmentedControl
                    value={jobFilter}
                    onChange={setJobFilter}
                    ariaLabel="Filter active jobs"
                    options={[
                      { value: "all", label: dict.meFilterAll },
                      {
                        value: "running",
                        label: dict.meFilterRunning(runningJobs.length),
                      },
                      {
                        value: "pending",
                        label: dict.meFilterQueued(pendingJobs.length),
                      },
                    ]}
                  />
                )}
                <SimpleTooltip content={dict.myJobsRefreshLabel}>
                  <Button
                    type="button"
                    variant="outline"
                    size="icon"
                    onClick={() => void loadJobsAndLeases(false)}
                    aria-label={dict.myJobsRefreshLabel}
                  >
                    <RefreshCw size={14} />
                  </Button>
                </SimpleTooltip>
              </div>
            </div>

            {activeUserLeases
              .filter((lease) =>
                jobFilter === "all"
                  ? true
                  : jobFilter === "running"
                    ? lease.state === "running"
                    : lease.state !== "running",
              )
              .map((lease) => {
                const runningCountOnNode = activeUserLeases.filter(
                  (item) =>
                    item.node_id === lease.node_id &&
                    item.state === "running" &&
                    !item.stale,
                ).length;
                return (
                  <LeaseBannerStrip
                    key={lease.lease_id}
                    lease={lease}
                    node={nodeById.get(lease.node_id)}
                    hasSiblingRunningOnNode={runningCountOnNode > 1}
                    dict={dict}
                    locale={locale}
                    onChanged={() => {
                      void loadJobsAndLeases(true);
                      onJobsChanged();
                    }}
                  />
                );
              })}

            {loadingJobs && totalActiveCount === 0 ? (
              <EmptyState>{dict.drawerLoadingDiagnostics}</EmptyState>
            ) : totalActiveCount === 0 ? (
              <div className="rounded-[14px] bg-surface-subtle px-4 py-7 text-center text-[13px] text-text-tertiary">
                {dict.myJobsEmptyAuthed}
              </div>
            ) : (
              <>
                {/* Running jobs: rich 2-column cards */}
                {visibleRunning.length > 0 && (
                  <div className="flex flex-col gap-2.5">
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      {visibleRunning.map((job) => {
                        const key = `${job.node_id}:${job.job_id}`;
                        const tpl = templateByJobKey.get(key);
                        const liveSlots = job.allocated_gpu_indices
                          .map((idx) => gpuSlotIndex.get(`${job.node_id}:${idx}`))
                          .filter((s): s is GpuSlotView => Boolean(s));
                        return (
                          <ActiveJobCard
                            key={key}
                            job={job}
                            node={nodeById.get(job.node_id)}
                            liveSlots={liveSlots}
                            command={resolveJobCommand(job, tpl)}
                            cwd={resolveJobWorkDir(job, tpl)}
                            dict={dict}
                            cancelling={cancellingKey === key}
                            onCancel={() => void handleCancelJob(job)}
                            onSelect={() => onSelectJob(job.node_id, job.job_id)}
                          />
                        );
                      })}
                    </div>
                    {runningJobs.length > 4 && jobFilter !== "pending" && (
                      <button
                        type="button"
                        onClick={() => setShowAllRunning((v) => !v)}
                        className="self-start border-0 bg-transparent p-0 text-[12px] font-medium text-tone-blue hover:opacity-80"
                      >
                        {showAllRunning
                          ? dict.meShowFewerRunning
                          : dict.meShowMoreRunning(runningJobs.length - 4)}
                      </button>
                    )}
                  </div>
                )}

                {/* Queued jobs: precision-aligned compact single-line rows */}
                {visiblePending.length > 0 && (
                  <div className="flex flex-col gap-2">
                    <span className="text-[11.5px] font-semibold tracking-[0.03em] text-text-tertiary uppercase">
                      {dict.meQueuedHeading(pendingJobs.length)}
                    </span>
                    <div className="divide-y divide-hairline overflow-hidden rounded-[14px] border border-hairline bg-surface-subtle">
                      {visiblePending.map((job) => {
                        const key = `${job.node_id}:${job.job_id}`;
                        const tpl = templateByJobKey.get(key);
                        const eta =
                          effectiveFleet && job.estimated_start_at
                            ? formatEtaWindow(
                                job.estimated_start_at,
                                effectiveFleet.generated_at,
                              )
                            : null;
                        return (
                          <CompactJobRow
                            key={key}
                            job={job}
                            command={resolveJobCommand(job, tpl)}
                            cwd={resolveJobWorkDir(job, tpl)}
                            eta={eta}
                            dict={dict}
                            cancelling={cancellingKey === key}
                            onCancel={() => void handleCancelJob(job)}
                            onSelect={() => onSelectJob(job.node_id, job.job_id)}
                          />
                        );
                      })}
                    </div>
                    {pendingJobs.length > 3 && jobFilter !== "running" && (
                      <button
                        type="button"
                        onClick={() => setShowAllPending((v) => !v)}
                        className="self-start border-0 bg-transparent p-0 text-[12px] font-medium text-tone-blue hover:opacity-80"
                      >
                        {showAllPending
                          ? dict.meShowFewerQueued
                          : dict.meShowMoreQueued(pendingJobs.length - 3)}
                      </button>
                    )}
                  </div>
                )}
              </>
            )}
          </section>

          {/* JOB HISTORY */}
          <section
            className="flex flex-col gap-3.5 rounded-[var(--radius-xl)] border border-hairline bg-surface p-5 shadow-[var(--shadow-card)]"
            aria-label={dict.jobHistoryTitle}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <History size={16} className="text-text-secondary" aria-hidden="true" />
                <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
                  {dict.jobHistoryTitle}
                </h2>
                {historyMode === "completed" && (
                  <InfoTooltip content={dict.meHistorySelfMetricsTooltip} />
                )}
              </div>
              <SegmentedControl
                value={historyMode}
                onChange={(v) => {
                  setHistoryMode(v);
                  setShowAllHistory(false);
                }}
                ariaLabel="History mode"
                options={[
                  {
                    value: "templates",
                    label: dict.meHistoryTemplatesTab(filteredTemplatesBase.length),
                  },
                  {
                    value: "completed",
                    label: dict.meHistoryCompletedTab(filteredCompletedBase.length),
                  },
                ]}
              />
            </div>

            {filteredTemplatesBase.length + filteredCompletedBase.length >= 6 && (
              <div className="relative">
                <Search
                  size={13.5}
                  className="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-text-tertiary"
                  aria-hidden="true"
                />
                <Input
                  value={historyQuery}
                  onChange={(e) => setHistoryQuery(e.target.value)}
                  placeholder={dict.meHistorySearchPlaceholder}
                  className="h-8 pl-8 text-[12.5px]"
                />
                {historyQuery && (
                  <button
                    type="button"
                    aria-label={dict.close}
                    onClick={() => setHistoryQuery("")}
                    className="absolute top-1/2 right-2.5 -translate-y-1/2 border-0 bg-transparent p-0.5 text-text-tertiary hover:text-foreground"
                  >
                    <X size={13} aria-hidden="true" />
                  </button>
                )}
              </div>
            )}

            {activeHistoryList.length === 0 ? (
              <div className="rounded-[12px] bg-surface-subtle py-6 text-center text-[12.5px] text-text-tertiary">
                {dict.meHistoryNoMatches}
              </div>
            ) : historyMode === "templates" ? (
              <div className="divide-y divide-hairline overflow-hidden rounded-[14px] border border-hairline bg-surface-subtle">
                {shownTemplates.map((tpl) => {
                  const cmdPreview =
                    tpl.script_path && tpl.command
                      ? `${tpl.script_path} ${tpl.command}`
                      : tpl.script_path || tpl.command || "—";
                  const lastState = tpl.last_job_id
                    ? completedStateByKey.get(`${tpl.node_id}:${tpl.last_job_id}`)
                    : undefined;
                  const badge = lastState ? terminalStateMeta(lastState, dict) : null;
                  const specSummary =
                    tpl.gpu_count === 0
                      ? `${dict.myJobsCpuOnlyLabel} · ${tpl.cpus}c · ${formatGbCompact(tpl.mem_gb)} GB`
                      : `${tpl.gpu_count} GPU · ${tpl.cpus}c · ${formatMinutes(tpl.walltime_minutes)}`;

                  return (
                    <div
                      key={tpl.template_id}
                      className="flex items-center justify-between gap-3 px-3.5 py-2.5 transition-colors hover:bg-surface-hover/50"
                    >
                      <div className="min-w-0 flex-1">
                        <SimpleTooltip
                          side="top"
                          align="start"
                          content={
                            <div className="flex flex-col gap-1 font-mono text-[11.5px]">
                              <span className="break-all">{cmdPreview}</span>
                              <span className="text-text-tertiary">{tpl.work_dir}</span>
                            </div>
                          }
                        >
                          <code className="block truncate font-mono text-[12px] font-medium text-foreground">
                            {cmdPreview}
                          </code>
                        </SimpleTooltip>
                        <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11.5px] text-text-tertiary tabular-nums">
                          <span className="font-mono text-text-secondary">
                            {tpl.node_id}
                          </span>
                          <span>·</span>
                          <span>{specSummary}</span>
                          {badge && (
                            <Pill tone={badge.tone} size="sm">
                              {badge.label}
                            </Pill>
                          )}
                          <span>
                            · {formatShortDateTime(tpl.updated_at, locale)}
                          </span>
                        </div>
                      </div>
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        className="h-7 shrink-0 text-[12px]"
                        disabled={!effectiveFleet || effectiveFleet.nodes.length === 0}
                        onClick={() => setRerunTarget(tpl)}
                      >
                        <RotateCcw size={12} aria-hidden="true" />
                        <span>{dict.jobHistoryRerun}</span>
                      </Button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div
                className={cn(
                  "space-y-2.5",
                  showAllHistory &&
                    filteredCompleted.length > 6 &&
                    "max-h-[560px] overflow-y-auto pr-1",
                )}
              >
                {shownCompleted.map((cj) => {
                  const key = `${cj.node_id}-${cj.job_id}`;
                  const badge = terminalStateMeta(cj.state, dict);
                  const cjPreview =
                    cj.script_path && cj.command
                      ? `${cj.script_path} ${cj.command}`
                      : cj.script_path || cj.command || shortPath(cj.work_dir) || "—";

                  return (
                    <CompletedHistoryCard
                      key={key}
                      job={cj}
                      badge={badge}
                      commandPreview={cjPreview}
                      expanded={Boolean(expandedCompletedKeys[key])}
                      dict={dict}
                      onToggle={() =>
                        setExpandedCompletedKeys((prev) => ({
                          ...prev,
                          [key]: !prev[key],
                        }))
                      }
                    />
                  );
                })}
              </div>
            )}

            {activeHistoryList.length > 4 && (
              <div className="flex items-center justify-between gap-2">
                <button
                  type="button"
                  onClick={() => setShowAllHistory((v) => !v)}
                  className="cursor-pointer self-start border-0 bg-transparent p-0 text-[12.5px] font-medium text-tone-blue hover:opacity-80"
                >
                  {showAllHistory
                    ? dict.meHistoryShowFewer
                    : dict.meHistoryShowMore(activeHistoryList.length - 4)}
                </button>
                {historyMode === "completed" &&
                  showAllHistory &&
                  filteredCompleted.length > 6 && (
                    <span className="text-[11.5px] text-text-tertiary tabular-nums">
                      {dict.meHistoryScrollCountHint(filteredCompleted.length)}
                    </span>
                  )}
              </div>
            )}
          </section>
        </div>

        {/* STICKY RIGHT COLUMN (~40%): Inbox + Notifications + Tokens/MCP */}
        <aside className="flex min-w-0 flex-col gap-4 lg:sticky lg:top-[calc(var(--header-height)+20px)]">
          {/* 1. Natural-Flow Inbox (progressive disclosure, zero cramped inner scroll) */}
          <section
            className="flex flex-col gap-3 rounded-[var(--radius-xl)] border border-hairline bg-surface p-5 shadow-[var(--shadow-card)]"
            aria-label={dict.inboxSectionTitle}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Inbox size={16} className="text-text-secondary" aria-hidden="true" />
                <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
                  {dict.inboxSectionTitle}
                </h2>
                {unreadCount > 0 && (
                  <Pill tone="blue" size="sm" className="tabular-nums">
                    {unreadCount}
                  </Pill>
                )}
              </div>
              <SegmentedControl
                value={showDismissed ? "all" : "active"}
                onChange={(v) => {
                  setShowDismissed(v === "all");
                  setShowAllInbox(false);
                }}
                ariaLabel="Inbox filter"
                options={[
                  { value: "active", label: dict.meInboxActiveTab },
                  { value: "all", label: dict.meInboxAllTab },
                ]}
              />
            </div>

            {inboxError && (
              <div
                role="alert"
                className="rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12px] text-tone-red"
              >
                {inboxError}
              </div>
            )}

            {/* Collapsible swap tracker (chevron-animated button, no raw <details>) */}
            {(swaps.length > 0 || swapError) && (
              <div className="rounded-[12px] border border-hairline bg-surface-subtle">
                <button
                  type="button"
                  aria-expanded={swapsOpen}
                  onClick={() => setSwapsOpen((v) => !v)}
                  className="flex w-full items-center justify-between gap-2 border-0 bg-transparent px-3 py-2 text-left text-[12.5px] font-semibold text-foreground"
                >
                  <span>
                    {isZh ? `换位请求进度 (${swaps.length})` : `Swap requests (${swaps.length})`}
                  </span>
                  <ChevronDown
                    size={14}
                    className={cn(
                      "shrink-0 text-text-tertiary transition-transform duration-150",
                      swapsOpen && "rotate-180",
                    )}
                    aria-hidden="true"
                  />
                </button>
                {swapsOpen && (
                  <div className="flex flex-col gap-2 border-t border-hairline px-3 py-2.5 text-[12px] tabular-nums">
                    {swapError && <p className="m-0 text-tone-red">{swapError}</p>}
                    {swaps.map((swap) => {
                      const votes = Object.values(swap.phase1_consents ?? swap.consents);
                      const agreed = votes.filter((v) => v === "agree").length;
                      return (
                        <div
                          key={swap.swap_id}
                          className="flex flex-wrap items-center justify-between gap-1.5"
                        >
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Pill tone={swapTone(swap.status)} size="sm">
                              {swap.status}
                            </Pill>
                            <span className="font-mono text-foreground">
                              {swap.node_id} · #{swap.requester_job_id} → #{swap.target_job_id}
                            </span>
                          </div>
                          {votes.length > 0 && (
                            <span className="text-text-tertiary">
                              {agreed}/{votes.length}
                            </span>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {messages.length === 0 ? (
              <div className="rounded-[12px] bg-surface-subtle px-3.5 py-6 text-center text-[12.5px] text-text-tertiary">
                {dict.meInboxAllCaughtUp}
              </div>
            ) : (
              <div className="flex flex-col gap-2.5">
                {shownMessages.map((msg) => {
                  const isActed = msg.status === "acted" || msg.status === "dismissed";
                  const isUnread = msg.status === "unread";
                  const isBusy = busyMessageId === msg.message_id;
                  const payload = msg.action_payload ?? {};
                  const swapId =
                    typeof payload.swap_id === "string" ? payload.swap_id : null;
                  const isSwapRespond =
                    msg.action_type === "swap_respond" && Boolean(swapId);
                  const isSwapHandover =
                    msg.action_type === "swap_handover" && Boolean(swapId);
                  const leaseId =
                    typeof payload.lease_id === "string" ? payload.lease_id : null;
                  const leaseTitle = leaseId ? leaseEventTitle(dict, payload.type) : null;
                  const eventData = payload.data;
                  const leaseActions =
                    eventData &&
                    typeof eventData === "object" &&
                    "actions" in eventData
                      ? eventData.actions
                      : null;
                  const canReleaseLease =
                    leaseId &&
                    Array.isArray(leaseActions) &&
                    leaseActions.includes("release");
                  const availableActions = Array.isArray(payload.available_actions)
                    ? (payload.available_actions as string[])
                    : [];
                  const canCancelJob =
                    msg.action_type === "cancel_job" ||
                    availableActions.includes("cancel_job");
                  const canSnooze =
                    !leaseId &&
                    (msg.category === "idle_nudge" ||
                      availableActions.includes("snooze_idle"));
                  const swapReason =
                    typeof payload.reason_chip === "string"
                      ? payload.reason_chip
                      : null;

                  return (
                    <div
                      key={msg.message_id}
                      className={cn(
                        "flex flex-col gap-2 rounded-[13px] border border-hairline p-3.5 transition-colors",
                        isActed ? "bg-surface-subtle/75 opacity-70" : "bg-surface-subtle",
                      )}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-1.5">
                          {isUnread && !isActed && (
                            <span
                              className="size-2 shrink-0 rounded-full bg-tone-blue-solid"
                              aria-hidden="true"
                            />
                          )}
                          <span className="truncate text-[13px] font-semibold text-foreground">
                            {leaseTitle ?? msg.title}
                          </span>
                        </div>
                        <span className="shrink-0 text-[11px] text-text-tertiary tabular-nums">
                          {formatShortDateTime(msg.created_at, locale)}
                        </span>
                      </div>

                      <p className="m-0 text-[12px] leading-[1.45] text-text-secondary">
                        {(leaseId ? formatLeaseEventDetail(dict, payload) : null) ?? msg.body}
                      </p>

                      {swapReason && (
                        <div className="text-[11.5px] text-text-tertiary">
                          {dict.swapComparisonReason}: {swapReason}
                        </div>
                      )}

                      {!isActed && canReleaseLease && leaseId && (
                        <LeasePanel
                          dict={dict}
                          ownerId={user?.user_id}
                          nodes={effectiveFleet?.nodes}
                          leaseId={leaseId}
                          onChanged={() => {
                            void loadInboxAndSwaps();
                            onJobsChanged();
                          }}
                        />
                      )}

                      {!isActed && (
                        <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                          {isSwapRespond && swapId && (
                            <>
                              <Button
                                type="button"
                                size="sm"
                                className="h-7 text-[12px]"
                                disabled={isBusy}
                                onClick={() =>
                                  void handleSwapRespond(msg.message_id, swapId, "agree")
                                }
                              >
                                <ThumbsUp size={12} aria-hidden="true" />
                                <span>{dict.swapAgree}</span>
                              </Button>
                              <Button
                                type="button"
                                variant="secondary"
                                size="sm"
                                className="h-7 text-[12px]"
                                disabled={isBusy}
                                onClick={() =>
                                  void handleSwapRespond(msg.message_id, swapId, "not_now")
                                }
                              >
                                <ThumbsDown size={12} aria-hidden="true" />
                                <span>{dict.swapNotNow}</span>
                              </Button>
                            </>
                          )}

                          {isSwapHandover && swapId && (
                            <>
                              <Button
                                type="button"
                                size="sm"
                                className="h-7 text-[12px]"
                                disabled={isBusy}
                                onClick={() => setHandoverSwapId(swapId)}
                              >
                                <PauseCircle size={12} aria-hidden="true" />
                                <span>{dict.actionYieldRequeue}</span>
                              </Button>
                              <Button
                                type="button"
                                variant="secondary"
                                size="sm"
                                className="h-7 text-[12px]"
                                disabled={isBusy}
                                onClick={() =>
                                  void handleSwapRespond(msg.message_id, swapId, "not_now")
                                }
                              >
                                <ThumbsDown size={12} aria-hidden="true" />
                                <span>{dict.swapNotNow}</span>
                              </Button>
                            </>
                          )}

                          {canSnooze && (
                            <Button
                              type="button"
                              variant="secondary"
                              size="sm"
                              className="h-7 text-[12px]"
                              disabled={isBusy}
                              onClick={() =>
                                void runInboxMutation(msg.message_id, () =>
                                  snoozeInboxMessage(msg.message_id),
                                )
                              }
                            >
                              <Clock size={12} aria-hidden="true" />
                              <span>{isZh ? "稍后 2h" : "Snooze 2h"}</span>
                            </Button>
                          )}

                          {canCancelJob && (
                            <Button
                              type="button"
                              variant="secondary"
                              size="sm"
                              className="h-7 text-[12px] text-tone-red hover:text-tone-red"
                              disabled={isBusy}
                              onClick={() =>
                                void runInboxMutation(msg.message_id, () =>
                                  executeInboxAction(msg.message_id, "cancel_job"),
                                )
                              }
                            >
                              <Trash2 size={12} aria-hidden="true" />
                              <span>{dict.actionCancel}</span>
                            </Button>
                          )}

                          {msg.deep_link &&
                            msg.deep_link !== "/inbox" &&
                            msg.deep_link !== "/my-jobs" &&
                            msg.deep_link !== "/me" && (
                              <Button
                                type="button"
                                variant="secondary"
                                size="sm"
                                className="h-7 text-[12px]"
                                onClick={() => onNavigate(msg.deep_link!)}
                              >
                                <ExternalLink size={12} aria-hidden="true" />
                                <span>{isZh ? "查看" : "View"}</span>
                              </Button>
                            )}

                          {isUnread && !isSwapRespond && !isSwapHandover && (
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() =>
                                void runInboxMutation(msg.message_id, () =>
                                  markInboxRead(msg.message_id),
                                )
                              }
                              className="border-0 bg-transparent px-1.5 py-1 text-[11.5px] text-text-tertiary hover:text-foreground"
                            >
                              {isZh ? "已读" : "Read"}
                            </button>
                          )}

                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() =>
                              void runInboxMutation(msg.message_id, () =>
                                dismissInboxMessage(msg.message_id),
                              )
                            }
                            className="ml-auto border-0 bg-transparent px-1.5 py-1 text-[11.5px] text-text-tertiary hover:text-foreground"
                          >
                            {isZh ? "忽略" : "Dismiss"}
                          </button>
                        </div>
                      )}
                    </div>
                  );
                })}

                {messages.length > 4 && (
                  <button
                    type="button"
                    onClick={() => setShowAllInbox((v) => !v)}
                    className="self-start border-0 bg-transparent pt-0.5 text-[12.5px] font-medium text-tone-blue hover:opacity-80"
                  >
                    {showAllInbox
                      ? dict.meInboxShowFewer
                      : dict.meInboxShowMore(messages.length - 4)}
                  </button>
                )}
              </div>
            )}
          </section>

          {/* 2. Quick Access Card: Personal WeChat (top) + AI Agent MCP (bottom) */}
          <section
            className="flex flex-col gap-3 rounded-[var(--radius-xl)] border border-hairline bg-surface p-4 shadow-[var(--shadow-card)]"
            aria-label={dict.meQuickAccessTitle}
          >
            <div className="flex items-center gap-2.5">
              <span
                className="grid size-8 shrink-0 place-items-center rounded-[9px] bg-tone-blue-soft text-tone-blue"
                aria-hidden="true"
              >
                <Smartphone size={15} />
              </span>
              <div className="min-w-0">
                <h2 className="m-0 text-[14px] font-[650] text-foreground">
                  {dict.meQuickAccessTitle}
                </h2>
                <div className="text-[12px] text-text-tertiary">
                  {dict.meQuickAccessSubtitle}
                </div>
              </div>
            </div>

            {/* Top sub-block: Personal WeChat (ClawBot) */}
            <div className="flex flex-col gap-2.5 rounded-[12px] bg-surface-subtle px-3.5 py-3">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-[12.5px] font-semibold text-foreground">
                  <MessageCircle
                    size={14}
                    className="shrink-0 text-tone-green"
                    aria-hidden="true"
                  />
                  <span>{dict.meWechatTitle}</span>
                  {!wechatStatus?.enabled ? (
                    <Pill tone="gray" size="sm">
                      {dict.meWechatDisabled}
                    </Pill>
                  ) : wechatStatus.bound ? (
                    <Pill tone="green" size="sm">
                      {dict.meWechatBound}
                    </Pill>
                  ) : wechatStatus.pairing_status === "pending" ? (
                    <Pill tone="amber" size="sm">
                      {dict.meWechatPending}
                    </Pill>
                  ) : (
                    <Pill tone="gray" size="sm">
                      {dict.meWechatUnbound}
                    </Pill>
                  )}
                </div>

                {wechatStatus?.enabled && wechatStatus.bound ? (
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    className="h-7 text-[11.5px]"
                    disabled={wechatBusy}
                    onClick={() => void handleUnbindWeChat()}
                  >
                    {dict.meWechatUnbindBtn}
                  </Button>
                ) : wechatStatus?.enabled &&
                  !(wechatStatus.pairing_status === "pending" && wechatQrMatrix) ? (
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    className="h-7 text-[11.5px]"
                    disabled={wechatBusy}
                    onClick={() => void handleStartWeChatPair()}
                  >
                    <QrCode size={12.5} aria-hidden="true" />
                    <span>{dict.meWechatPairBtn}</span>
                  </Button>
                ) : null}
              </div>

              {!wechatStatus?.enabled ? (
                <p className="m-0 text-[12px] text-text-tertiary">
                  {dict.meWechatDisabledHint}
                </p>
              ) : wechatStatus.bound ? (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-[9px] border border-hairline bg-surface px-3 py-2 text-[12px]">
                  <span className="font-mono text-foreground">
                    {wechatStatus.ilink_user_id_masked ?? "***"}
                  </span>
                  <span className="text-[11.5px] text-tone-green">
                    {dict.meWechatBoundHint}
                  </span>
                </div>
              ) : (
                <>
                  <div className="flex items-start gap-2 rounded-[10px] bg-tone-amber-soft/80 px-2.5 py-2 text-[11.5px] leading-[1.5] text-tone-amber">
                    <AlertCircle
                      size={13.5}
                      className="mt-0.5 shrink-0"
                      aria-hidden="true"
                    />
                    <span>{dict.meWechatSingleSlotWarning}</span>
                  </div>

                  {wechatStatus.pairing_status === "pending" && wechatQrMatrix ? (
                    <div className="flex flex-col items-center gap-2.5 rounded-[12px] border border-hairline bg-surface p-3">
                      <div className="rounded-[10px] border border-hairline bg-white p-2.5">
                        <svg
                          viewBox={`0 0 ${wechatQrMatrix.length} ${wechatQrMatrix.length}`}
                          width={160}
                          height={160}
                          role="img"
                          aria-label={dict.meWechatTitle}
                          shapeRendering="crispEdges"
                        >
                          <rect
                            width={wechatQrMatrix.length}
                            height={wechatQrMatrix.length}
                            fill="#ffffff"
                          />
                          {wechatQrMatrix.map((row, r) =>
                            row.map((cell, c) =>
                              cell ? (
                                <rect
                                  key={`${r}-${c}`}
                                  x={c}
                                  y={r}
                                  width={1}
                                  height={1}
                                  fill="#111111"
                                />
                              ) : null,
                            ),
                          )}
                        </svg>
                      </div>
                      <p className="m-0 text-center text-[11.5px] text-text-secondary">
                        {dict.meWechatScanHint}
                      </p>
                      <div className="flex items-center gap-2">
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={wechatBusy}
                          onClick={() => void handleStartWeChatPair()}
                        >
                          <RefreshCw size={13} aria-hidden="true" />
                          <span>{dict.meWechatRefreshBtn}</span>
                        </Button>
                        {wechatQrUrl && (
                          <Button
                            type="button"
                            variant="secondary"
                            size="sm"
                            onClick={() => void copyToClipboard(wechatQrUrl)}
                          >
                            <Copy size={13} aria-hidden="true" />
                            <span>{dict.meWechatCopyLinkBtn}</span>
                          </Button>
                        )}
                      </div>
                    </div>
                  ) : wechatExpiredNotice ? (
                    <span className="text-[11.5px] text-tone-amber">
                      {dict.meWechatExpired}
                    </span>
                  ) : null}
                </>
              )}

              {wechatError && (
                <span role="alert" className="text-[11.5px] text-tone-red">
                  {wechatError}
                </span>
              )}
            </div>

            {/* Bottom sub-block: AI Agent (MCP) */}
            <div className="flex flex-col gap-2 rounded-[12px] bg-surface-subtle px-3.5 py-3">
              <div className="flex items-center gap-1.5 text-[12.5px] font-semibold text-foreground">
                <Bot size={14} className="shrink-0 text-tone-blue" aria-hidden="true" />
                <span>{dict.meMcpCardHeadline}</span>
              </div>
              <p className="m-0 text-[12px] leading-[1.45] text-text-secondary">
                {dict.meMcpCardBody}
              </p>
              <CommandChip
                command="lab mcp setup"
                copyLabel={dict.copy}
                copiedLabel={dict.copied}
              />
            </div>
          </section>

          {/* 3. Tokens Compact Bento Card (Manage section open by default) */}
          <section
            className="flex flex-col gap-3 rounded-[var(--radius-xl)] border border-hairline bg-surface p-4 shadow-[var(--shadow-card)]"
            aria-label={dict.meTokensTitle}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <span
                  className="grid size-8 shrink-0 place-items-center rounded-[9px] bg-tone-blue-soft text-tone-blue"
                  aria-hidden="true"
                >
                  <KeyRound size={15} />
                </span>
                <div>
                  <div className="flex items-center gap-1">
                    <span className="text-[14px] font-[650] text-foreground">
                      {dict.meTokensTitle}
                    </span>
                    <InfoTooltip content={dict.meTokensTooltip} />
                  </div>
                  <div className="text-[12px] text-text-tertiary tabular-nums">
                    {dict.meTokensActiveSummary(activeTokens.length)}
                  </div>
                </div>
              </div>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                className="h-7 text-[12px]"
                onClick={() => setTokensOpen((v) => !v)}
              >
                {tokensOpen ? dict.meTokensDone : dict.meTokensManage}
              </Button>
            </div>

            {tokensOpen && (
              <div className="flex flex-col gap-3 border-t border-hairline pt-3">
                <div className="flex flex-wrap items-center gap-1.5">
                  <SegmentedControl
                    value={newScope}
                    onChange={setNewScope}
                    ariaLabel="Token scope"
                    options={[
                      { value: "cli", label: dict.mintTokenCli },
                      { value: "agent", label: dict.mintTokenAgent },
                    ]}
                  />
                  <Input
                    value={newLabel}
                    onChange={(e) => setNewLabel(e.target.value)}
                    placeholder={dict.mintTokenLabelPlaceholder}
                    className="h-8 min-w-[110px] flex-1 text-[12px]"
                    maxLength={120}
                    onKeyDown={(e) => e.key === "Enter" && void handleMintToken()}
                  />
                  <Button
                    type="button"
                    size="sm"
                    disabled={creatingToken || !newLabel.trim()}
                    onClick={() => void handleMintToken()}
                  >
                    {dict.meTokensCreateShort}
                  </Button>
                </div>

                {createdToken && (
                  <div className="flex flex-col gap-1 rounded-[10px] bg-tone-blue-soft px-2.5 py-2 text-[11.5px] text-tone-blue">
                    <span className="font-semibold">{dict.mintTokenOnceNote}</span>
                    <CommandChip
                      command={createdToken}
                      copyLabel={dict.copy}
                      copiedLabel={dict.copied}
                    />
                  </div>
                )}

                {tokensError && (
                  <span role="alert" className="text-[12px] text-tone-red">
                    {tokensError}
                  </span>
                )}

                {activeTokens.length === 0 ? (
                  <div className="text-[12px] text-text-tertiary">
                    {dict.sessionsEmpty}
                  </div>
                ) : (
                  <div className="divide-y divide-hairline rounded-[11px] border border-hairline bg-surface-subtle">
                    {activeTokens.map((t) => (
                      <div
                        key={t.token_id}
                        className="flex items-center justify-between gap-2 px-3 py-2"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="truncate text-[12px] font-semibold text-foreground">
                              {t.label}
                            </span>
                            {t.is_current && (
                              <Pill tone="green" size="sm">
                                {dict.meTokensCurrentShort}
                              </Pill>
                            )}
                          </div>
                          <span className="font-mono text-[10.5px] text-text-tertiary">
                            {t.token_id} · {formatShortDateTime(t.last_used_at, locale)}
                          </span>
                        </div>
                        <button
                          type="button"
                          disabled={revokingId === t.token_id}
                          onClick={() => void handleRevokeToken(t)}
                          className="shrink-0 rounded-md border border-hairline bg-surface px-2 py-1 text-[11px] text-text-secondary transition-colors hover:border-tone-red-solid/50 hover:text-tone-red"
                        >
                          {revokingId === t.token_id
                            ? dict.sessionRevoking
                            : dict.sessionRevoke}
                        </button>
                      </div>
                    ))}
                  </div>
                )}

                {revokedTokens.length > 0 && (
                  <div>
                    <button
                      type="button"
                      aria-expanded={showRevoked}
                      onClick={() => setShowRevoked((v) => !v)}
                      className="inline-flex items-center gap-1 border-0 bg-transparent p-0 text-[11.5px] text-text-tertiary hover:text-foreground"
                    >
                      {showRevoked ? (
                        <ChevronDown size={13} aria-hidden="true" />
                      ) : (
                        <ChevronRight size={13} aria-hidden="true" />
                      )}
                      <span>{dict.meTokensRevokedGroup(revokedTokens.length)}</span>
                    </button>
                    {showRevoked && (
                      <div className="mt-1.5 flex flex-col gap-1">
                        {revokedTokens.map((t) => (
                          <div
                            key={t.token_id}
                            className="flex items-center justify-between rounded-[8px] bg-surface-subtle px-2.5 py-1.5 text-[11.5px] text-text-tertiary"
                          >
                            <span className="truncate">{t.label}</span>
                            <span className="font-mono">
                              {formatShortDateTime(t.last_used_at, locale)}
                            </span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
          </section>
        </aside>
      </div>

      {/* Re-run & Edit Modal for owner-private templates */}
      <LaunchJobModal
        node={rerunInitialNode}
        nodes={effectiveFleet?.nodes ?? []}
        rerunTemplate={rerunTarget}
        dict={dict}
        isAuthenticated={isAuthenticated}
        onJobSubmitted={() => {
          void loadJobsAndLeases(true);
          onJobsChanged();
        }}
        onViewSubmittedJob={(nodeId, jobId) => {
          setRerunTarget(null);
          onSelectJob(nodeId, jobId);
        }}
        onClose={() => setRerunTarget(null)}
      />

      {/* Running-Job Handover Modal for Phase-2 swap cards */}
      <SwapHandoverModal
        swapId={handoverSwapId}
        dict={dict}
        language={locale}
        onClose={() => setHandoverSwapId(null)}
        onCompleted={() => {
          setHandoverSwapId(null);
          void loadInboxAndSwaps();
          void loadJobsAndLeases(true);
          onJobsChanged();
        }}
      />
    </>
  );
}

import { useContext, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeftRight,
  ArrowUpCircle,
  Check,
  ChevronDown,
  Copy,
  KeyRound,
  Lock,
  PauseCircle,
  Play,
  RotateCcw,
  Trash2,
  X,
} from "lucide-react";
import { submitPriorityRequest } from "@/api/adminClient";
import { fetchJobDetail } from "@/api/client";
import { cancelJob } from "@/api/jobsClient";
import { LeasePanel } from "@/components/LeasePanel";
import { ExtensionForm } from "@/components/ExtensionForm";
import { leaseCopy } from "@/i18n/leases";
import { voluntaryYieldJob } from "@/api/swapsClient";
import { CurrentUserContext, gpuStatePillMeta } from "@/components/WorkstationCard";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Pill, type PillTone } from "@/components/ui/pill";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import { exactDuration } from "@/utils/extension";
import type {
  AuthMeResponse,
  DrawerSelection,
  FleetStatusResponse,
  GpuSlotView,
  JobDetailResponse,
  NodeStatusView,
  PublicJobView,
} from "@/types/api";
import {
  cleanNodeTitle,
  copyToClipboard,
  formatClockTime,
  formatEtaWindow,
} from "@/utils/format";
import {
  formatCoreRanges,
  formatGbCompact,
  isCpuOnlyJob,
} from "@/utils/resourceColors";

interface DetailDrawerProps {
  selection: DrawerSelection | null;
  fleet: FleetStatusResponse | null;
  dict: Dictionary;
  authMe?: AuthMeResponse | null;
  onClose: () => void;
  onOpenPairing?: () => void;
  onOpenSwap?: (
    nodeId: string,
    requesterJob: PublicJobView,
    initialTargetJobId?: string | null,
  ) => void;
  onOpenLaunch?: (node: NodeStatusView, initialMode?: "dev" | "batch") => void;
  onRefresh?: () => void;
}

export function DetailDrawer({
  selection,
  fleet,
  dict,
  authMe,
  onClose,
  onOpenPairing,
  onOpenSwap,
  onOpenLaunch,
  onRefresh,
}: DetailDrawerProps) {
  const contextUser = useContext(CurrentUserContext);
  const [jobDetail, setJobDetail] = useState<JobDetailResponse | null>(null);
  const [diagLoading, setDiagLoading] = useState<boolean>(false);
  const [presetMode, setPresetMode] = useState<"lab" | "slurm">("lab");
  const [copiedPreset, setCopiedPreset] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState<boolean>(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [confirmAction, setConfirmAction] = useState<"cancel" | null>(null);
  const [priorityFormOpen, setPriorityFormOpen] = useState<boolean>(false);
  const [requestKind, setRequestKind] = useState<"priority" | "walltime">(
    "priority",
  );
  const [requestedWalltime, setRequestedWalltime] = useState<string>("");
  const [priorityReason, setPriorityReason] = useState<string>("");
  const [rawDiagOpen, setRawDiagOpen] = useState<boolean>(false);

  const resolved = useMemo(() => {
    if (!selection || !fleet) return null;
    const node: NodeStatusView | undefined = fleet.nodes.find(
      (n) => n.node_id === selection.nodeId,
    );
    if (!node) return null;

    if (selection.kind === "gpu") {
      const gpu: GpuSlotView | undefined = node.gpus.find(
        (g) => g.index === selection.gpuIndex,
      );
      if (!gpu) return null;
      const job: PublicJobView | null = gpu.job_id
        ? (node.running_jobs.find((j) => j.job_id === gpu.job_id) ??
          node.queue.find((j) => j.job_id === gpu.job_id) ??
          null)
        : null;
      return { node, gpu, job };
    }

    const job: PublicJobView | undefined =
      node.running_jobs.find((j) => j.job_id === selection.jobId) ??
      node.queue.find((j) => j.job_id === selection.jobId);
    if (!job) return null;
    const gpu: GpuSlotView | null =
      job.allocated_gpu_indices.length > 0
        ? (node.gpus.find((g) => g.index === job.allocated_gpu_indices[0]) ??
          null)
        : null;
    return { node, gpu, job };
  }, [selection, fleet]);

  const activeNodeId = resolved?.node.node_id ?? null;
  const activeJobId = resolved?.job?.job_id ?? null;

  useEffect(() => {
    setActionError(null);
    setActionNotice(null);
    setConfirmAction(null);
    setPriorityFormOpen(false);
    setRequestedWalltime("");
    setPriorityReason("");
  }, [activeNodeId, activeJobId]);

  // Fetch expandable raw Slurm diagnostics from /api/v1/jobs/{node_id}/{job_id} on selection change.
  useEffect(() => {
    if (!activeNodeId || !activeJobId) {
      setJobDetail(null);
      setDiagLoading(false);
      return;
    }
    const controller = new AbortController();
    setDiagLoading(true);
    fetchJobDetail(activeNodeId, activeJobId, controller.signal)
      .then((res) => {
        setJobDetail(res);
      })
      .catch(() => {
        setJobDetail(null);
      })
      .finally(() => {
        if (!controller.signal.aborted) setDiagLoading(false);
      });
    return () => controller.abort();
  }, [activeNodeId, activeJobId]);

  const currentUser = authMe
    ? authMe.authenticated
      ? authMe.user
      : null
    : contextUser;
  const isAuthenticated = Boolean(
    authMe ? authMe.authenticated && authMe.user : contextUser,
  );
  const drawerNode = resolved?.node ?? null;
  const drawerJob = resolved?.job ?? null;

  // Eligible pending GPU batch job owned by viewer that can request a swap/handover against drawerJob.
  // Backend D-010 enforces GPU-pool isolation for Peer Queue Swaps & Running Handover.
  const myEligibleSwapRequester = useMemo(() => {
    if (!drawerJob || !drawerNode || !currentUser) return null;
    if (drawerJob.owner.user_id === currentUser.user_id) return null;
    if (
      drawerJob.qos === "dev" || drawerJob.badges.includes("Interactive Lease") ||
      Boolean(drawerJob.reservation_name) ||
      isCpuOnlyJob(drawerJob)
    ) {
      return null;
    }

    const myPendingTransferable = drawerNode.queue
      .filter(
        (cand) =>
          cand.owner.user_id === currentUser.user_id &&
          cand.state === "pending" &&
          cand.qos !== "dev" && !cand.badges.includes("Interactive Lease") &&
          !cand.reservation_name &&
          !isCpuOnlyJob(cand),
      )
      .sort((a, b) => (a.queue_position ?? 0) - (b.queue_position ?? 0));

    if (myPendingTransferable.length === 0) return null;

    if (drawerJob.state === "running") {
      // Position #0 running handover: requires remaining walltime > 0
      if (drawerJob.walltime_limit_minutes - drawerJob.elapsed_minutes <= 0) {
        return null;
      }
      return {
        kind: "running_handover" as const,
        requesterJob: myPendingTransferable[0],
      };
    }

    if (drawerJob.state === "pending") {
      const targetPos = drawerJob.queue_position ?? Number.MAX_SAFE_INTEGER;
      const behind = myPendingTransferable.find(
        (cand) => (cand.queue_position ?? 0) > targetPos,
      );
      if (!behind) return null;
      return {
        kind: "pending_swap" as const,
        requesterJob: behind,
      };
    }

    return null;
  }, [drawerJob, drawerNode, currentUser]);

  if (!selection || !resolved || !fleet) return null;

  const { node, gpu, job } = resolved;
  const isOnline = node.health === "online";
  const obs = isOnline && gpu ? gpu.observed_usage : null;
  const limit = job?.enforceable_limit ?? gpu?.enforceable_limit ?? null;
  const fairshareText =
    jobDetail?.fairshare_explanation ?? job?.fairshare_explanation ?? null;

  const isJobOwner = Boolean(
    job && currentUser && job.owner.user_id === currentUser.user_id,
  );
  const interactiveLease = job?.badges.includes("Interactive Lease");
  const isPendingJob = job?.state === "pending";
  const canRequestTime = isPendingJob || job?.state === "running";
  const walltimeOnly = !isPendingJob || requestKind === "walltime";
  const isRunningJob = job?.state === "running" || job?.state === "starting";
  const isActiveJob = Boolean(
    job &&
      (job.state === "pending" ||
        job.state === "running" ||
        job.state === "starting" ||
        job.state === "completing"),
  );
  const isCpuOnly = Boolean(job && isCpuOnlyJob(job));
  const isTransferableBatchPending = Boolean(
    job && isPendingJob && job.qos !== "dev" && !job.reservation_name,
  );
  const canRequestPeerSwap = Boolean(isTransferableBatchPending && !isCpuOnly);
  const isYielded = Boolean(job?.badges.includes("Stepped back"));

  let headerTitle = "";
  let headerPill: { label: string; tone: PillTone } = {
    label: "",
    tone: "gray",
  };
  if (selection.kind === "gpu" && gpu) {
    headerTitle = `GPU ${gpu.index} · ${gpu.model}`;
    const meta = gpuStatePillMeta(gpu.state, dict);
    headerPill = { label: meta.label, tone: meta.tone };
  } else if (selection.kind === "job" && job) {
    headerTitle = `Job #${job.job_id}`;
    const lease = leaseCopy(dict);
    headerPill = interactiveLease
      ? (isRunningJob ? { label: lease.running, tone: "teal" } : { label: lease.queued, tone: "amber" })
      : job.state === "running"
        ? job.qos === "dev"
          ? { label: dict.stateDev, tone: "teal" }
          : { label: dict.stateRunning, tone: "blue" }
        : { label: dict.statePending, tone: "amber" };
  }

  const handleCopyPreset = async (label: string, cmd: string) => {
    const ok = await copyToClipboard(cmd);
    if (!ok) return;
    setCopiedPreset(label);
    window.setTimeout(() => {
      setCopiedPreset((prev) => (prev === label ? null : prev));
    }, 1800);
  };

  const refreshJobDiagnostics = (targetNodeId: string, targetJobId: string) => {
    fetchJobDetail(targetNodeId, targetJobId)
      .then((res) => setJobDetail(res))
      .catch(() => {
        // Keep existing detail on transient failure.
      });
  };

  const handleToggleYield = async () => {
    if (!job || actionBusy) return;
    setActionBusy(true);
    setActionError(null);
    setActionNotice(null);
    try {
      const res = await voluntaryYieldJob(node.node_id, job.job_id, isYielded);
      setActionNotice(res.message);
      refreshJobDiagnostics(node.node_id, job.job_id);
      onRefresh?.();
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Failed to update yield state",
      );
    } finally {
      setActionBusy(false);
    }
  };

  const handleSubmitPriority = async (e: FormEvent) => {
    e.preventDefault();
    const form = e.currentTarget;
    if (!job || actionBusy) return;
    const cleanReason = priorityReason.trim();
    if (!cleanReason) {
      setActionError("Provide a non-empty reason.");
      return;
    }
    const parsedWall = requestedWalltime.trim()
      ? Number(requestedWalltime.trim())
      : null;
    if (parsedWall !== null && (!Number.isInteger(parsedWall) || parsedWall < 1)) {
      setActionError(dict.drawerWalltimeError);
      return;
    }

    setActionBusy(true);
    setActionError(null);
    setActionNotice(null);
    try {
      const created = await submitPriorityRequest({
        node_id: node.node_id,
        job_id: job.job_id,
        requested_qos: "priority",
        requested_walltime_minutes: parsedWall,
        reason: cleanReason,
      });
      if (!form.isConnected) return;
      setPriorityFormOpen(false);
      setPriorityReason("");
      setRequestedWalltime("");
      setActionNotice(`Request ${created.request_id} sent to admin inbox.`);
      onRefresh?.();
    } catch (err) {
      if (!form.isConnected) return;
      setActionError(
        err instanceof Error ? err.message : "Failed to submit request",
      );
    } finally {
      setActionBusy(false);
    }
  };

  const handleConfirmCancelJob = async () => {
    if (!job || actionBusy) return;
    setActionBusy(true);
    setActionError(null);
    setActionNotice(null);
    try {
      await cancelJob(node.node_id, job.job_id);
      setConfirmAction(null);
      setActionNotice(`Cancelled job #${job.job_id} on ${node.node_id}.`);
      onRefresh?.();
    } catch (err) {
      setActionError(
        err instanceof Error ? err.message : "Failed to cancel job",
      );
    } finally {
      setActionBusy(false);
    }
  };

  return (
    <Sheet open={Boolean(selection)} onOpenChange={(o) => !o && onClose()}>
      <SheetContent
        side="right"
        showCloseButton={false}
        className="gap-0 overflow-hidden p-0"
      >
        <SheetHeader className="flex-row items-start justify-between gap-3 border-b border-hairline px-[22px] pt-5 pb-4">
          <div className="min-w-0">
            <SheetTitle className="m-0 text-[17px] font-[650] tracking-[-0.02em] text-foreground">
              {headerTitle}
            </SheetTitle>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-[12.5px] text-text-secondary">
              <span>{cleanNodeTitle(node.display_name)}</span>
              <Pill tone={headerPill.tone}>{headerPill.label}</Pill>
              {isCpuOnly && (
                <Pill tone="gray" size="sm">
                  {dict.drawerCpuOnlyBadge}
                </Pill>
              )}
              {job && <span>{job.owner.display_name}</span>}
              {!job && gpu?.owner && <span>{gpu.owner.display_name}</span>}
            </div>
          </div>
          <Button
            type="button"
            variant="outline"
            size="icon"
            onClick={onClose}
            aria-label={dict.close}
            title={dict.close}
          >
            <X size={16} />
          </Button>
        </SheetHeader>

        <div className="flex flex-1 flex-col gap-[18px] overflow-y-auto px-[22px] pt-[18px] pb-7">
          {/* Attention notice for unmanaged external process or low compute (non-shaming, warn-only). */}
          {gpu?.attention_flag === "externally_occupied" && (
            <div className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12.5px] font-[550] text-tone-red">
              <AlertTriangle size={15} className="shrink-0" />
              <span>{dict.drawerAttentionExternal}</span>
            </div>
          )}
          {gpu?.attention_flag === "low_compute" && (
            <div className="flex items-center gap-2 rounded-[10px] bg-tone-amber-soft px-3 py-2 text-[12.5px] font-[550] text-tone-amber">
              <AlertTriangle size={15} className="shrink-0" />
              <span>
                {gpu.attention_label}: {dict.drawerAttentionLowCompute}
              </span>
            </div>
          )}

          {/* Plain-language Slurm state & wait-reason translation */}
          {job && (
            <section className="flex flex-col gap-2.5 rounded-[var(--radius-md)] bg-surface-subtle px-4 py-3.5">
              <div className="flex flex-wrap items-center gap-1.5">
                <strong className="text-[14px] text-foreground">
                  {job.state_explanation.headline}
                </strong>
                {job.queue_position !== null && (
                  <Pill tone="gray" className="tabular-nums">
                    {dict.drawerQueueRank(job.queue_position)}
                  </Pill>
                )}
                {job.badges.filter((badge) => badge !== "Interactive Lease").map((badge) => (
                  <Pill key={badge} tone="blue">
                    {badge === "Yielded & re-queued"
                      ? dict.badgeYieldedRequeued
                      : badge}
                  </Pill>
                ))}
              </div>
              <p className="m-0 text-[13px] text-text-secondary">
                {job.state_explanation.detail}
              </p>
              <div className="text-[12.5px] text-text-tertiary">
                <strong className="text-text-secondary">
                  {dict.drawerNextStep}:
                </strong>{" "}
                {job.state_explanation.next_step}
              </div>
              {fairshareText && (
                <div className="rounded-[10px] border border-hairline bg-surface px-3 py-2 text-[12.5px] leading-[1.45] text-text-secondary">
                  <strong className="text-foreground">
                    {dict.fairshareExplainLabel}:
                  </strong>{" "}
                  {fairshareText}
                </div>
              )}
            </section>
          )}

          {/* 1. Observed Usage (point-in-time telemetry, never free capacity) */}
          {gpu && (
            <section className="flex flex-col gap-2.5 rounded-[var(--radius-md)] bg-surface-subtle px-4 py-3.5">
              <h3 className="m-0 text-[11px] font-[650] tracking-[0.04em] text-text-tertiary uppercase">
                {dict.drawerObservedTitle}
              </h3>
              <p className="-mt-1 mb-0 text-[12px] text-text-tertiary">
                {dict.drawerObservedNote}
              </p>
              {obs ? (
                <div className="grid grid-cols-2 gap-x-3.5 gap-y-2.5 tabular-nums">
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.vramLabel}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {obs.vram_used_gb.toFixed(1)} /{" "}
                      {obs.vram_total_gb.toFixed(0)} GB
                    </span>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.computeLabel}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {Math.round(obs.compute_utilization_pct)}%
                    </span>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.drawerMemCtrl}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {Math.round(obs.memory_controller_pct)}%
                    </span>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.powerLabel}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {Math.round(obs.power_watts)} /{" "}
                      {Math.round(obs.power_limit_watts)} W
                    </span>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.tempLabel}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {obs.temperature_c !== null
                        ? `${obs.temperature_c}°C`
                        : "—"}
                    </span>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.drawerSampledAt}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {formatClockTime(obs.sampled_at)}
                    </span>
                  </div>
                </div>
              ) : (
                <span className="text-[13px] text-text-tertiary">
                  {dict.sampledUnavailable}
                </span>
              )}
            </section>
          )}

          {/* 2. Resource Reservations (committed scheduler job) */}
          <section className="flex flex-col gap-2.5 rounded-[var(--radius-md)] bg-surface-subtle px-4 py-3.5">
            <h3 className="m-0 text-[11px] font-[650] tracking-[0.04em] text-text-tertiary uppercase">
              {dict.drawerReservedTitle}
            </h3>
            {job && (
              <div className="grid grid-cols-2 gap-x-3.5 gap-y-2.5 tabular-nums">
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11.5px] text-text-tertiary">
                    {isCpuOnly ? dict.drawerPartitionLabel : "QOS / GPUs"}
                  </span>
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {isCpuOnly ? (
                      <>
                        <span className="font-mono">{job.partition}</span> ·{" "}
                        {dict.drawerCpuOnlyBadge} ({job.qos})
                      </>
                    ) : (
                      <>
                        {job.qos} · {job.gpu_count} GPU
                        {job.allocated_gpu_indices.length > 0
                          ? ` (${job.allocated_gpu_indices.map((i) => `GPU ${i}`).join(", ")})`
                          : ""}
                      </>
                    )}
                  </span>
                </div>
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11.5px] text-text-tertiary">
                    {dict.drawerElapsedWalltime}
                  </span>
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {exactDuration(job.elapsed_minutes, dict.locale)} /{" "}
                    {job.walltime_limit_is_finite === false ? "—" : exactDuration(job.walltime_limit_minutes, dict.locale)}
                  </span>
                </div>
                {isRunningJob && (
                  <div className="col-span-2 flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.drawerCpuCoresLabel}
                    </span>
                    <span className="font-mono text-[13px] font-semibold text-foreground">
                      {job.allocated_cpu_cores && job.allocated_cpu_cores.length > 0
                        ? formatCoreRanges(job.allocated_cpu_cores, 8)
                        : dict.drawerCpuCoresPending}
                    </span>
                  </div>
                )}
                {job.state === "pending" && (
                  <div className="col-span-2 flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.drawerEstimatedStart}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {job.estimated_start_at
                        ? `${formatEtaWindow(job.estimated_start_at, fleet.generated_at)} (${formatClockTime(job.estimated_start_at)})`
                        : dict.drawerNotEstimated}
                    </span>
                  </div>
                )}
              </div>
            )}
            {!job && (
              <span className="text-[13px] text-text-tertiary">
                {dict.drawerNoActiveReservation}
              </span>
            )}
          </section>

          {/* 3. Enforceable Limits (kernel task/cgroup boundaries) */}
          <section className="flex flex-col gap-2.5 rounded-[var(--radius-md)] bg-surface-subtle px-4 py-3.5">
            <h3 className="m-0 text-[11px] font-[650] tracking-[0.04em] text-text-tertiary uppercase">
              {dict.drawerEnforceableTitle}
            </h3>
            {limit ? (
              <div className="grid grid-cols-2 gap-x-3.5 gap-y-2.5 tabular-nums">
                {!isCpuOnly && (
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.drawerGpuIsolation}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {limit.gpu_count} GPU (
                      {limit.gpu_exclusive
                        ? dict.drawerGpuExclusive
                        : dict.drawerGpuShared}
                      )
                    </span>
                  </div>
                )}
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11.5px] text-text-tertiary">
                    {dict.drawerCpuLimit}
                  </span>
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {limit.cpus !== null ? `${limit.cpus} vCPU` : "—"}
                  </span>
                </div>
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11.5px] text-text-tertiary">
                    {dict.drawerMemLimit}
                  </span>
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {(job?.mem_limit_gb ?? limit.mem_gb) !== null &&
                    (job?.mem_limit_gb ?? limit.mem_gb) !== undefined
                      ? `${formatGbCompact((job?.mem_limit_gb ?? limit.mem_gb) as number)} GB`
                      : "—"}
                  </span>
                </div>
                {job && (
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.drawerObservedMemLabel}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {job.mem_observed_used_gb !== null &&
                      job.mem_observed_used_gb !== undefined
                        ? `${job.mem_observed_used_gb.toFixed(1)} GB`
                        : dict.drawerObservedMemUnavailable}
                    </span>
                  </div>
                )}
                {job &&
                  job.mem_swap_used_gb !== null &&
                  job.mem_swap_used_gb !== undefined &&
                  job.mem_swap_used_gb > 0 && (
                    <div className="flex flex-col gap-0.5">
                      <span className="text-[11.5px] text-text-tertiary">
                        {dict.drawerSwapUsedLabel}
                      </span>
                      <span className="text-[13.5px] font-semibold text-foreground">
                        {job.mem_swap_used_gb.toFixed(1)} GB
                      </span>
                    </div>
                  )}
                {!isCpuOnly && (
                  <div className="col-span-2 flex flex-col gap-0.5">
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.drawerVramPolicyLabel}
                    </span>
                    <span className="text-[13.5px] font-semibold text-foreground">
                      {dict.drawerVramPolicy}
                    </span>
                  </div>
                )}
              </div>
            ) : job ? (
              <div className="grid grid-cols-2 gap-x-3.5 gap-y-2.5 tabular-nums">
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11.5px] text-text-tertiary">
                    {dict.drawerCpuLimit}
                  </span>
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {job.requested_cpus} vCPU
                  </span>
                </div>
                <div className="flex flex-col gap-0.5">
                  <span className="text-[11.5px] text-text-tertiary">
                    {dict.drawerMemLimit}
                  </span>
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {formatGbCompact(job.requested_mem_gb)} GB
                  </span>
                </div>
                <div className="col-span-2 flex flex-col gap-0.5">
                  <span className="text-[11.5px] text-text-tertiary">
                    {dict.drawerObservedMemLabel}
                  </span>
                  <span className="text-[13.5px] font-semibold text-foreground">
                    {job.mem_observed_used_gb !== null &&
                    job.mem_observed_used_gb !== undefined
                      ? `${job.mem_observed_used_gb.toFixed(1)} GB`
                      : dict.drawerObservedMemUnavailable}
                  </span>
                </div>
                <div className="col-span-2 text-[12px] text-text-tertiary">
                  {dict.drawerNotEnforcedYet}
                </div>
              </div>
            ) : (
              <div className="flex flex-col gap-0.5">
                <span className="text-[11.5px] text-text-tertiary">
                  {dict.drawerVramPolicyLabel}
                </span>
                <span className="text-[13.5px] font-semibold text-foreground">
                  {dict.drawerVramPolicy}
                </span>
              </div>
            )}
          </section>

          {/* 4. 1-click copy 30m / 1h / 2h interactive dev command presets for free GPUs */}
          {gpu?.state === "free" &&
            isOnline &&
            node.debug_command_presets.length > 0 && (
              <section className="flex flex-col gap-2.5 rounded-[var(--radius-md)] bg-surface-subtle px-4 py-3.5">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="m-0 text-[11px] font-[650] tracking-[0.04em] text-text-tertiary uppercase">
                    {dict.drawerQuickDebugTitle}
                  </h3>
                  <SegmentedControl
                    value={presetMode}
                    onChange={setPresetMode}
                    ariaLabel={dict.drawerQuickDebugTitle}
                    options={[
                      { value: "lab", label: dict.drawerUseLabCmd },
                      { value: "slurm", label: dict.drawerUseSlurmCmd },
                    ]}
                  />
                </div>

                <div className="flex flex-col gap-2">
                  {node.debug_command_presets.map((preset) => {
                    const cmd =
                      presetMode === "lab"
                        ? preset.lab_command
                        : preset.slurm_command;
                    const isCopied = copiedPreset === preset.label;
                    return (
                      <div
                        key={preset.label}
                        className="flex items-center justify-between gap-2.5 rounded-[10px] border border-hairline bg-surface px-2.5 py-2"
                      >
                        <Pill tone="teal" className="tabular-nums">
                          {preset.label}
                        </Pill>
                        <code
                          className="flex-1 truncate font-mono text-[11.5px] text-text-secondary"
                          title={cmd}
                        >
                          {cmd}
                        </code>
                        <button
                          type="button"
                          className="inline-flex shrink-0 items-center gap-1 border-0 bg-transparent px-1 py-0.5 text-[11.5px] font-semibold text-tone-blue hover:opacity-80"
                          onClick={() =>
                            void handleCopyPreset(preset.label, cmd)
                          }
                        >
                          {isCopied ? <Check size={13} /> : <Copy size={13} />}
                          <span>{isCopied ? dict.copied : dict.copy}</span>
                        </button>
                      </div>
                    );
                  })}
                </div>

                {onOpenLaunch && (
                  <Button
                    type="button"
                    size="sm"
                    className="mt-1 w-full"
                    onClick={() => {
                      onClose();
                      onOpenLaunch(node, "batch");
                    }}
                  >
                    <Play size={13} />
                    <span>{dict.drawerSubmitOnNodeCta}</span>
                  </Button>
                )}
              </section>
            )}

          {/* 5. Strictly state-aware contextual coordination actions (D-009) */}
          {job && (
            <section className="flex flex-col gap-2.5 rounded-[var(--radius-md)] bg-surface-subtle px-4 py-3.5">
              <h3 className="m-0 text-[11px] font-[650] tracking-[0.04em] text-text-tertiary uppercase">
                {dict.drawerActionsTitle}
              </h3>

              {actionError && (
                <div
                  className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12.5px] font-[550] text-tone-red"
                  role="alert"
                >
                  <AlertCircle size={14} className="shrink-0" />
                  <span>{actionError}</span>
                </div>
              )}

              {actionNotice && (
                <div
                  className="flex items-center gap-2 rounded-[10px] bg-tone-green-soft px-3 py-2 text-[12.5px] font-[550] text-tone-green"
                  role="status"
                >
                  <Check size={14} className="shrink-0" />
                  <span>{actionNotice}</span>
                </div>
              )}

              {!isAuthenticated ? (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-hairline bg-surface px-3 py-2.5 text-[12.5px] text-text-secondary">
                  <div className="flex min-w-0 items-center gap-2">
                    <Lock size={14} className="shrink-0 text-text-tertiary" aria-hidden="true" />
                    <span>{dict.drawerActionsLockedNote}</span>
                  </div>
                  {onOpenPairing && (
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      className="h-7 shrink-0 text-[12px]"
                      onClick={onOpenPairing}
                    >
                      <KeyRound size={12.5} aria-hidden="true" />
                      <span>{dict.pairBrowserShort}</span>
                    </Button>
                  )}
                </div>
              ) : job ? (
                isJobOwner && interactiveLease ? (
                  <LeasePanel dict={dict} ownerId={currentUser?.user_id} job={job} nodes={[node]} onNotice={setActionNotice} onChanged={onRefresh} />
                ) : isJobOwner ? (
                  <>
                    <div className="grid grid-cols-2 gap-2">
                      {/* Own PENDING transferable batch job: Step Back + Request Swap */}
                      {isTransferableBatchPending && (
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={actionBusy}
                          onClick={() => void handleToggleYield()}
                        >
                          <RotateCcw size={13} />
                          <span>
                            {actionBusy
                              ? dict.drawerActionWorking
                              : isYielded
                                ? dict.actionUndoYield
                                : dict.actionYield}
                          </span>
                        </Button>
                      )}

                      {canRequestPeerSwap && onOpenSwap && (
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={actionBusy}
                          onClick={() => onOpenSwap(node.node_id, job, null)}
                        >
                          <ArrowLeftRight size={13} />
                          <span>{dict.actionSwap}</span>
                        </Button>
                      )}

                      {/* Own active job: Walltime Extension (running) or Priority / Walltime (pending) */}
                      {canRequestTime && (
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={actionBusy}
                          onClick={() => {
                            setRequestKind(isPendingJob ? "priority" : "walltime");
                            setActionNotice(null);
                            setPriorityFormOpen((prev) => !prev);
                            setConfirmAction(null);
                            setActionError(null);
                          }}
                        >
                          <ArrowUpCircle size={13} />
                          <span>
                            {isRunningJob
                              ? dict.actionWalltimeExtension
                              : dict.actionPriority}
                          </span>
                        </Button>
                      )}

                      {isActiveJob && (
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          className="text-tone-red hover:text-tone-red"
                          disabled={actionBusy}
                          onClick={() => {
                            setConfirmAction((prev) =>
                              prev === "cancel" ? null : "cancel",
                            );
                            setPriorityFormOpen(false);
                            setActionError(null);
                          }}
                        >
                          <Trash2 size={13} />
                          <span>{dict.actionCancel}</span>
                        </Button>
                      )}
                    </div>

                    {isPendingJob && !isTransferableBatchPending && (
                      <div className="text-[12px] text-text-tertiary">
                        {dict.drawerSwapNotTransferable}
                      </div>
                    )}

                    {confirmAction === "cancel" && (
                      <div className="flex flex-col gap-2.5 rounded-[10px] border border-hairline bg-surface p-3">
                        <span className="text-[12.5px] font-semibold text-foreground">
                          {dict.drawerConfirmCancelJob}
                        </span>
                        <div className="flex flex-wrap gap-2">
                          <Button
                            type="button"
                            size="sm"
                            className="bg-tone-red-solid hover:bg-tone-red-solid/90"
                            disabled={actionBusy}
                            onClick={() => void handleConfirmCancelJob()}
                          >
                            {actionBusy
                              ? dict.drawerActionWorking
                              : dict.drawerConfirmAction}
                          </Button>
                          <Button
                            type="button"
                            variant="secondary"
                            size="sm"
                            disabled={actionBusy}
                            onClick={() => setConfirmAction(null)}
                          >
                            {dict.drawerCancelAction}
                          </Button>
                        </div>
                      </div>
                    )}

                    {priorityFormOpen && canRequestTime && (
                      <div className="flex flex-col gap-2.5 rounded-[10px] border border-hairline bg-surface p-3">
                        {!walltimeOnly && (
                          <strong className="text-[12.5px] text-foreground">{dict.drawerPriorityFormTitle}</strong>
                        )}
                        {isPendingJob && (
                          <div className="flex flex-col gap-1">
                            <span className="text-[12px] font-semibold text-text-secondary">
                              {dict.drawerRequestedQosLabel}
                            </span>
                            <SegmentedControl
                              value={requestKind}
                              onChange={(kind) => { setRequestKind(kind); setActionError(null); }}
                              ariaLabel={dict.drawerRequestedQosLabel}
                              options={[
                                {
                                  value: "priority",
                                  label: dict.actionPriorityPendingOpt,
                                },
                                {
                                  value: "walltime",
                                  label: dict.actionWalltimeExtension,
                                },
                              ]}
                            />
                          </div>
                        )}

                        {walltimeOnly ? (
                          <ExtensionForm
                            key={node.node_id + ":" + job.job_id}
                            job={job} node={node} dict={dict} onRefresh={onRefresh}
                            onCancel={() => setPriorityFormOpen(false)}
                            onSubmitted={(message) => {
                              setPriorityFormOpen(false);
                              setPriorityReason("");
                              setRequestedWalltime("");
                              setActionNotice(message);
                              onRefresh?.();
                            }}
                          />
                        ) : (
                          <form key={node.node_id + ":" + job.job_id} className="flex flex-col gap-2.5" onSubmit={handleSubmitPriority}>
                            <label className="flex flex-col gap-1">
                              <span className="text-[12px] font-semibold text-text-secondary">
                                {dict.drawerRequestedWalltimeLabel}
                              </span>
                              <Input
                                type="number"
                                min={1}
                                className="tabular-nums"
                                value={requestedWalltime}
                                onChange={(e) =>
                                  setRequestedWalltime(e.target.value)
                                }
                              />
                            </label>

                            <label className="flex flex-col gap-1">
                              <span className="text-[12px] font-semibold text-text-secondary">
                                {dict.drawerReason}
                              </span>
                              <Input
                                type="text"
                                maxLength={500}
                                value={priorityReason}
                                placeholder={dict.drawerRequestReasonPlaceholder}
                                onChange={(e) => setPriorityReason(e.target.value)}
                              />
                            </label>

                            <div className="flex flex-wrap gap-2">
                              <Button
                                type="submit"
                                size="sm"
                                disabled={actionBusy || !priorityReason.trim()}
                              >
                                {actionBusy
                                  ? dict.drawerSubmitting
                                  : dict.drawerSubmitRequest}
                              </Button>
                              <Button
                                type="button"
                                variant="secondary"
                                size="sm"
                                disabled={actionBusy}
                                onClick={() => setPriorityFormOpen(false)}
                              >
                                {dict.drawerCancelAction}
                              </Button>
                            </div>
                          </form>
                        )}
                      </div>
                    )}
                  </>
                ) : myEligibleSwapRequester && onOpenSwap ? (
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    className="self-start"
                    disabled={actionBusy}
                    onClick={() =>
                      onOpenSwap(
                        node.node_id,
                        myEligibleSwapRequester.requesterJob,
                        job.job_id,
                      )
                    }
                  >
                    {myEligibleSwapRequester.kind === "running_handover" ? (
                      <PauseCircle size={13} />
                    ) : (
                      <ArrowLeftRight size={13} />
                    )}
                    <span>
                      {myEligibleSwapRequester.kind === "running_handover"
                        ? dict.actionRequestHandover
                        : dict.actionSwap}
                    </span>
                  </Button>
                ) : (
                  <div className="text-[12px] text-text-tertiary">
                    {dict.drawerOnlyOwnerNote}
                  </div>
                )
              ) : null}
            </section>
          )}

          {/* 6. Collapsible Raw Slurm Diagnostics (zero private paths/commands) */}
          {job && (
            <div className="overflow-hidden rounded-[var(--radius-md)] border border-hairline bg-surface">
              <button
                type="button"
                aria-expanded={rawDiagOpen}
                onClick={() => setRawDiagOpen((v) => !v)}
                className="flex w-full cursor-pointer items-center justify-between border-0 bg-transparent px-3.5 py-[11px] text-left text-[13px] font-semibold text-text-secondary transition-colors hover:text-foreground"
              >
                <span>{dict.drawerRawSlurmTitle}</span>
                <ChevronDown
                  size={15}
                  className={cn(
                    "shrink-0 transition-transform duration-150",
                    rawDiagOpen && "rotate-180",
                  )}
                  aria-hidden="true"
                />
              </button>
              {rawDiagOpen && (
                <div className="border-t border-hairline px-3.5 pt-3 pb-3.5">
                  {diagLoading && !jobDetail ? (
                    <span className="text-[12.5px] text-text-tertiary">
                      {dict.drawerLoadingDiagnostics}
                    </span>
                  ) : jobDetail ? (
                    <div className="grid grid-cols-2 gap-x-3.5 gap-y-2.5 font-mono text-[12px] tabular-nums">
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          STATE
                        </span>
                        <span className="font-semibold text-foreground">
                          {jobDetail.raw_slurm.raw_state}
                        </span>
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          REASON
                        </span>
                        <span className="font-semibold text-foreground">
                          {jobDetail.raw_slurm.raw_reason}
                        </span>
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          PARTITION
                        </span>
                        <span className="font-semibold text-foreground">
                          {jobDetail.raw_slurm.partition}
                        </span>
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          PRIORITY
                        </span>
                        <span className="font-semibold text-foreground">
                          {jobDetail.raw_slurm.priority}
                        </span>
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          NICE
                        </span>
                        <span className="font-semibold text-foreground">
                          {jobDetail.raw_slurm.nice}
                        </span>
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          RESERVATION
                        </span>
                        <span className="font-semibold text-foreground">
                          {jobDetail.raw_slurm.reservation_name ?? "—"}
                        </span>
                      </div>
                    </div>
                  ) : (
                    <div className="grid grid-cols-2 gap-x-3.5 gap-y-2.5 font-mono text-[12px] tabular-nums">
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          STATE
                        </span>
                        <span className="font-semibold text-foreground">
                          {job.state_explanation.raw_state}
                        </span>
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] text-text-tertiary">
                          REASON
                        </span>
                        <span className="font-semibold text-foreground">
                          {job.state_explanation.raw_reason}
                        </span>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </SheetContent>
    </Sheet>
  );
}

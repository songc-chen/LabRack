import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowLeftRight,
  Check,
  Clock,
  Info,
  PauseCircle,
  Send,
  Users,
} from "lucide-react";
import {
  createSwap,
  previewSwap,
  QUICK_PICK_SWAP_REASONS,
  type SwapPreviewResponse,
  type SwapRequestView,
} from "@/api/swapsClient";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Pill } from "@/components/ui/pill";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type { PublicJobView } from "@/types/api";
import { formatMinutes } from "@/utils/format";
import { isCpuOnlyJob } from "@/utils/resourceColors";

export interface SwapModalProps {
  nodeId: string;
  requesterJob: PublicJobView | null;
  runningJobs?: PublicJobView[];
  queueJobs?: PublicJobView[];
  initialTargetJobId?: string | null;
  dict?: Dictionary;
  language?: "en" | "zh";
  onClose: () => void;
  onSwapCreated?: (swap: SwapRequestView) => void;
  onOpenMyJobs?: () => void;
}

const REASON_LABELS_ZH: Record<string, string> = {
  "Deadline approaching": "临近截止时间",
  "Short quick test": "短时快速验证",
  "Demo / meeting soon": "即将演示 / 汇报",
  "Checkpoint ready": "检查点已就绪",
  Other: "其他原因",
};

function formatDelta(value: number, unit: string): string {
  if (value === 0) return `0 ${unit}`;
  return value > 0 ? `+${value} ${unit}` : `${value} ${unit}`;
}

export function SwapModal({
  nodeId,
  requesterJob,
  runningJobs = [],
  queueJobs = [],
  initialTargetJobId = null,
  dict,
  language,
  onClose,
  onSwapCreated,
  onOpenMyJobs,
}: SwapModalProps) {
  const isZh =
    language === "zh" ||
    (language === undefined && dict?.navMyJobs === "我的任务");

  const { runningCandidates, pendingCandidates, eligibleCandidates } =
    useMemo(() => {
      if (!requesterJob) {
        return {
          runningCandidates: [] as PublicJobView[],
          pendingCandidates: [] as PublicJobView[],
          eligibleCandidates: [] as PublicJobView[],
        };
      }
      const reqPos = requesterJob.queue_position ?? Number.MAX_SAFE_INTEGER;
      const running = runningJobs.filter(
        (j) =>
          j.node_id === nodeId &&
          j.job_id !== requesterJob.job_id &&
          j.state === "running" &&
          j.qos !== "dev" && !j.badges.includes("Interactive Lease") &&
          !j.reservation_name &&
          !isCpuOnlyJob(j) &&
          j.owner.user_id !== requesterJob.owner.user_id &&
          j.walltime_limit_minutes - j.elapsed_minutes > 0,
      );
      const pending = queueJobs
        .filter(
          (j) =>
            j.node_id === nodeId &&
            j.job_id !== requesterJob.job_id &&
            j.state === "pending" &&
            j.qos !== "dev" && !j.badges.includes("Interactive Lease") &&
            !j.reservation_name &&
            !isCpuOnlyJob(j) &&
            j.owner.user_id !== requesterJob.owner.user_id &&
            (j.queue_position ?? 0) < reqPos,
        )
        .sort((a, b) => (a.queue_position ?? 0) - (b.queue_position ?? 0));

      return {
        runningCandidates: running,
        pendingCandidates: pending,
        eligibleCandidates: [...running, ...pending],
      };
    }, [nodeId, runningJobs, queueJobs, requesterJob]);

  const [targetJobId, setTargetJobId] = useState<string>("");
  const [reasonChip, setReasonChip] = useState<string>(
    QUICK_PICK_SWAP_REASONS[0],
  );
  const [note, setNote] = useState<string>("");
  const [preview, setPreview] = useState<SwapPreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState<boolean>(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [createdSwap, setCreatedSwap] = useState<SwapRequestView | null>(null);

  const requesterJobId = requesterJob?.job_id ?? null;
  const sessionKey = requesterJobId
    ? `${nodeId}:${requesterJobId}:${initialTargetJobId ?? ""}`
    : null;
  const lastInitKeyRef = useRef<string | null>(null);

  // Unified initialization & live-candidate reconciliation (eliminates initialTargetJobId overwrite race).
  useEffect(() => {
    if (!sessionKey) {
      lastInitKeyRef.current = null;
      return;
    }

    const pickDefaultTarget = (): string => {
      if (initialTargetJobId) return initialTargetJobId;
      // Default to nearest preceding pending peer (adjacent swap), else running #0 candidate.
      if (pendingCandidates.length > 0) {
        return pendingCandidates[pendingCandidates.length - 1].job_id;
      }
      if (runningCandidates.length > 0) {
        return runningCandidates[0].job_id;
      }
      return "";
    };

    if (lastInitKeyRef.current !== sessionKey) {
      lastInitKeyRef.current = sessionKey;
      setTargetJobId(pickDefaultTarget());
      setSubmitError(null);
      setCreatedSwap(null);
      return;
    }

    // Reconcile only if the user's current selection disappeared on a background poll.
    if (
      eligibleCandidates.length > 0 &&
      targetJobId &&
      !eligibleCandidates.some((cand) => cand.job_id === targetJobId)
    ) {
      if (
        initialTargetJobId &&
        eligibleCandidates.some((cand) => cand.job_id === initialTargetJobId)
      ) {
        setTargetJobId(initialTargetJobId);
      } else {
        setTargetJobId(pickDefaultTarget());
      }
    }
  }, [
    sessionKey,
    initialTargetJobId,
    eligibleCandidates,
    pendingCandidates,
    runningCandidates,
    targetJobId,
  ]);

  useEffect(() => {
    if (!requesterJobId || !targetJobId.trim()) {
      setPreview(null);
      setPreviewError(null);
      setPreviewLoading(false);
      return;
    }

    const controller = new AbortController();
    setPreviewLoading(true);
    setPreviewError(null);

    previewSwap(
      {
        node_id: nodeId,
        requester_job_id: requesterJobId,
        target_job_id: targetJobId.trim(),
      },
      controller.signal,
    )
      .then((res) => {
        setPreview(res);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setPreview(null);
        setPreviewError(
          err instanceof Error
            ? err.message
            : isZh
              ? "无法加载换位预览"
              : "Unable to preview queue swap",
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setPreviewLoading(false);
        }
      });

    return () => controller.abort();
  }, [nodeId, requesterJobId, targetJobId, isZh]);

  const handleSubmit = async () => {
    if (!requesterJob || !preview || submitting) return;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const cleanedNote = note.replace(/[\r\n]+/g, " ").trim();
      const created = await createSwap({
        node_id: nodeId,
        requester_job_id: requesterJob.job_id,
        target_job_id: preview.target_job.job_id,
        reason_chip: reasonChip || null,
        note: cleanedNote || null,
      });
      setCreatedSwap(created);
      onSwapCreated?.(created);
    } catch (err) {
      setSubmitError(
        err instanceof Error
          ? err.message
          : isZh
            ? "发送换位请求失败"
            : "Failed to send swap request",
      );
    } finally {
      setSubmitting(false);
    }
  };

  if (!requesterJob) return null;

  const isRunningTarget = preview?.kind === "running_handover";
  const titleText = isZh
    ? isRunningTarget
      ? `请求运行中交接 · #${requesterJob.job_id}`
      : `请求队列换位 · #${requesterJob.job_id}`
    : isRunningTarget
      ? `Request Running Handover · #${requesterJob.job_id}`
      : `Request Peer Queue Swap · #${requesterJob.job_id}`;

  const renderSentSummary = (swap: SwapRequestView): string => {
    if (swap.kind === "running_handover") {
      if (swap.stage === "pending_peers") {
        const peerCount = swap.phase1_owners.length;
        const runnerName =
          swap.running_target_owner?.display_name ??
          preview?.running_target_owner?.display_name ??
          "";
        return isZh
          ? `已发出第 1 阶段换位确认卡给 ${peerCount} 位前方排队同学（编号 ${swap.swap_id}）。全员同意后将自动向运行中任务 #${swap.target_job_id}（${runnerName}）发起第 2 阶段交接。`
          : `Sent Phase 1 consent card(s) to ${peerCount} queued peer(s) (${swap.swap_id}). Once all agree, a Phase 2 handover card will be sent to ${runnerName} for running job #${swap.target_job_id}.`;
      }
      const runnerName =
        swap.running_target_owner?.display_name ??
        preview?.running_target_owner?.display_name ??
        "";
      return isZh
        ? `已直接向 ${runnerName} 发送一对一运行中交接卡（编号 ${swap.swap_id}），等待对方存盘让位或选择「暂不让位」。`
        : `Sent a 1-to-1 running handover card directly to ${runnerName} (${swap.swap_id}). Waiting for their calm response.`;
    }
    return isZh
      ? `已发出 ${swap.bypassed_owners.length} 份一对一换位确认卡（编号 ${swap.swap_id}），等待对方在收件箱中确认。`
      : `Sent ${swap.bypassed_owners.length} 1-to-1 consent card(s) (${swap.swap_id}). Waiting for calm peer response.`;
  };

  return (
    <Dialog open={Boolean(requesterJob)} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-[580px]">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-[17px]">
            {isRunningTarget ? (
              <PauseCircle size={17} aria-hidden="true" />
            ) : (
              <ArrowLeftRight size={17} aria-hidden="true" />
            )}
            <span>{titleText}</span>
          </DialogTitle>
        </DialogHeader>

        <div className="flex max-h-[70vh] flex-col gap-3.5 overflow-y-auto px-6 py-4">
          {/* Target job selection (0-indexed: running pos #0 + preceding pending pos #1..k-1) */}
          {eligibleCandidates.length > 0 ? (
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-text-secondary">
                {isZh
                  ? "选择目标任务（运行中 #0 或前排排队任务）"
                  : "Target Job (Running #0 or Preceding Queued Peer)"}
              </span>
              <select
                className="h-9 w-full rounded-[var(--radius-sm)] border border-strong bg-surface px-3 text-[13px] text-foreground tabular-nums outline-none transition-colors focus:border-tone-blue-solid"
                value={targetJobId}
                disabled={submitting || Boolean(createdSwap)}
                onChange={(e) => {
                  setTargetJobId(e.target.value);
                  setCreatedSwap(null);
                  setSubmitError(null);
                }}
              >
                {runningCandidates.length > 0 && (
                  <optgroup
                    label={
                      isZh
                        ? "运行中任务（位次 #0 · 需存盘让位交接）"
                        : "Running Jobs (pos #0 · Checkpoint Handover)"
                    }
                  >
                    {runningCandidates.map((cand) => {
                      const rem = Math.max(
                        0,
                        cand.walltime_limit_minutes - cand.elapsed_minutes,
                      );
                      return (
                        <option key={cand.job_id} value={cand.job_id}>
                          #{cand.job_id} · {cand.owner.display_name} ·{" "}
                          {cand.qos} · {cand.gpu_count} GPU ·{" "}
                          {isZh
                            ? `剩余 ${formatMinutes(rem)} (运行中 #0)`
                            : `${formatMinutes(rem)} left (Running #0)`}
                        </option>
                      );
                    })}
                  </optgroup>
                )}
                {pendingCandidates.length > 0 && (
                  <optgroup
                    label={
                      isZh
                        ? "前排排队任务（位次 #1+）"
                        : "Preceding Queued Jobs (pos #1+)"
                    }
                  >
                    {pendingCandidates.map((cand) => (
                      <option key={cand.job_id} value={cand.job_id}>
                        #{cand.job_id} · {cand.owner.display_name} · {cand.qos}{" "}
                        · {cand.gpu_count} GPU ·{" "}
                        {formatMinutes(cand.walltime_limit_minutes)} (pos #
                        {cand.queue_position ?? "?"})
                      </option>
                    ))}
                  </optgroup>
                )}
              </select>
            </label>
          ) : (
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-text-secondary">
                {isZh ? "目标任务 ID" : "Target Peer Job ID"}
              </span>
              <Input
                type="text"
                className="font-mono"
                value={targetJobId}
                disabled={submitting || Boolean(createdSwap)}
                placeholder={isZh ? "输入前排或运行中任务编号" : "e.g. 3002"}
                onChange={(e) => {
                  setTargetJobId(e.target.value);
                  setCreatedSwap(null);
                  setSubmitError(null);
                }}
              />
            </label>
          )}

          {previewLoading && (
            <div className="py-1.5 text-[13px] text-text-secondary">
              {isZh
                ? "正在计算客观对比与需知情确认的成员…"
                : "Computing objective comparison and consent scope…"}
            </div>
          )}

          {previewError && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2.5 text-[12.5px] text-tone-red"
            >
              <AlertCircle size={15} className="mt-0.5 shrink-0" />
              <span>{previewError}</span>
            </div>
          )}

          {preview && (
            <>
              {/* Scope / Phase preview banner */}
              {preview.kind === "running_handover" ? (
                preview.two_phase ? (
                  <div
                    role="region"
                    aria-label={
                      isZh
                        ? "两阶段运行中交接预览"
                        : "Two-phase running handover preview"
                    }
                    className="flex flex-col gap-2 rounded-[var(--radius-md)] border border-tone-amber-solid/30 bg-tone-amber-soft px-3.5 py-3 text-[12.5px] text-tone-amber"
                  >
                    <div className="flex items-center gap-2 font-[650]">
                      <Users size={14} className="shrink-0" />
                      <span>
                        {isZh
                          ? "两阶段运行中交接预览（Phase 1 → Phase 2）"
                          : "Two-Phase Running Handover Preview (Phase 1 → Phase 2)"}
                      </span>
                    </div>
                    <div className="flex flex-col gap-1.5 text-foreground">
                      <div>
                        <strong className="text-tone-amber">
                          {isZh ? "第 1 阶段（前排排队同学）：" : "Phase 1 (Queued peers ahead): "}
                        </strong>
                        {isZh
                          ? `需以下 ${preview.phase1_bypassed_owners.length} 位同学一致同意你的任务移至队首 #1：`
                          : `Requires unanimous consent from ${preview.phase1_bypassed_owners.length} peer(s) ahead to move your job to queue head #1:`}
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {preview.phase1_bypassed_jobs.map((job) => (
                          <Pill key={job.job_id} tone="amber" className="tabular-nums">
                            #{job.job_id} · {job.owner.display_name} (pos #
                            {job.queue_position})
                          </Pill>
                        ))}
                      </div>
                      <div className="pt-0.5">
                        <strong className="text-tone-purple">
                          {isZh ? "第 2 阶段（运行中 #0 交接）：" : "Phase 2 (Running #0 handover): "}
                        </strong>
                        {isZh
                          ? `第 1 阶段全员同意后，系统将向 ${preview.running_target_owner?.display_name ?? preview.target_job.owner.display_name} 发送一对一交接卡，由对方确认已存盘并让位顺延（绝不强制中断）。`
                          : `Only after Phase 1 completes, ${preview.running_target_owner?.display_name ?? preview.target_job.owner.display_name} receives a calm 1-to-1 card to save checkpoint and Yield & Re-queue (never preempted).`}
                      </div>
                    </div>
                  </div>
                ) : (
                  <div
                    role="region"
                    aria-label={
                      isZh
                        ? "运行中交接预览"
                        : "Direct running handover preview"
                    }
                    className="flex items-start gap-2.5 rounded-[var(--radius-md)] border border-tone-purple-solid/25 bg-tone-purple-soft px-3.5 py-3 text-[12.5px] text-tone-purple"
                  >
                    <PauseCircle size={15} className="mt-0.5 shrink-0" />
                    <span>
                      {isZh
                        ? `你的任务已在队首 #1，将直接向 ${preview.running_target_owner?.display_name ?? preview.target_job.owner.display_name} 发送运行中交接卡（#0，剩余 ${formatMinutes(preview.target_remaining_minutes ?? Math.max(0, preview.target_job.walltime_limit_minutes - preview.target_job.elapsed_minutes))}）。对方确认存盘后可顺延至队首，或平静选择「暂不让位」。`
                        : `Your job is already at queue head #1. A 1-to-1 handover card goes directly to ${preview.running_target_owner?.display_name ?? preview.target_job.owner.display_name} for running job #${preview.target_job.job_id} (${formatMinutes(preview.target_remaining_minutes ?? Math.max(0, preview.target_job.walltime_limit_minutes - preview.target_job.elapsed_minutes))} left). They can save checkpoint & Yield & Re-queue, or calmly choose "Not now".`}
                    </span>
                  </div>
                )
              ) : preview.kind === "multihop" ? (
                <div
                  role="region"
                  aria-label={
                    isZh ? "跨位换位知情预览" : "Multi-hop consent preview"
                  }
                  className="flex flex-col gap-1.5 rounded-[var(--radius-md)] bg-tone-amber-soft px-3.5 py-3 text-[12.5px] text-tone-amber"
                >
                  <div className="flex items-center gap-2 font-[650]">
                    <Users size={14} className="shrink-0" />
                    <span>
                      {isZh
                        ? `跨位换位预览：将跳过 ${preview.bypassed_jobs.length} 个任务，需以下 ${preview.consent_required_count} 位同学一致同意：`
                        : `Multi-Hop Preview: bypasses ${preview.bypassed_jobs.length} queued job(s) and requires unanimous consent from ${preview.consent_required_count} peer(s):`}
                    </span>
                  </div>
                  <div className="flex flex-wrap gap-1.5 pt-0.5">
                    {preview.bypassed_jobs.map((job) => (
                      <Pill key={job.job_id} tone="amber" className="tabular-nums">
                        #{job.job_id} · {job.owner.display_name} (pos #
                        {job.queue_position})
                      </Pill>
                    ))}
                  </div>
                </div>
              ) : (
                <div className="flex items-center gap-2 rounded-[10px] bg-tone-blue-soft px-3 py-2.5 text-[12.5px] text-tone-blue">
                  <Info size={14} className="shrink-0" />
                  <span>
                    {isZh
                      ? `相邻 1 对 1 换位：仅需 ${preview.target_job.owner.display_name} 一对一确认后即刻生效。`
                      : `Adjacent 1-to-1 swap: applies immediately once ${preview.target_job.owner.display_name} agrees.`}
                  </span>
                </div>
              )}

              {/* Objective GPU count & Walltime comparison table */}
              <div className="overflow-hidden rounded-[var(--radius-md)] border border-hairline bg-surface-subtle">
                <table className="w-full border-collapse text-[12.5px] tabular-nums">
                  <thead>
                    <tr className="border-b border-hairline text-left text-text-tertiary">
                      <th className="px-3 py-2 font-semibold">
                        {isZh ? "客观对比项" : "Objective Metric"}
                      </th>
                      <th className="px-3 py-2 font-semibold">
                        {isZh
                          ? `你的任务 #${preview.requester_job.job_id}`
                          : `Yours #${preview.requester_job.job_id}`}
                      </th>
                      <th className="px-3 py-2 font-semibold">
                        {isZh
                          ? `对方 #${preview.target_job.job_id}`
                          : `Target #${preview.target_job.job_id}`}
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr className="border-b border-hairline">
                      <td className="px-3 py-2 text-text-secondary">
                        {isZh ? "任务所有者" : "Owner"}
                      </td>
                      <td className="px-3 py-2 font-semibold text-foreground">
                        {preview.requester_job.owner.display_name}
                      </td>
                      <td className="px-3 py-2 font-semibold text-foreground">
                        {preview.target_job.owner.display_name}
                      </td>
                    </tr>
                    <tr className="border-b border-hairline">
                      <td className="px-3 py-2 text-text-secondary">
                        {isZh ? "当前位次" : "Position"}
                      </td>
                      <td className="px-3 py-2 text-foreground">
                        #{preview.requester_job.queue_position}
                      </td>
                      <td className="px-3 py-2 text-foreground">
                        {preview.target_job.state === "running" ||
                        preview.target_job.queue_position === 0
                          ? isZh
                            ? "#0（运行中）"
                            : "#0 (Running)"
                          : `#${preview.target_job.queue_position}`}
                      </td>
                    </tr>
                    <tr className="border-b border-hairline">
                      <td className="px-3 py-2 text-text-secondary">
                        {isZh ? "申请 GPU 数" : "GPU Count"}
                      </td>
                      <td className="px-3 py-2 font-semibold text-foreground">
                        {preview.requester_gpu_count} GPU{" "}
                        <span className="font-normal text-text-tertiary">
                          ({formatDelta(preview.gpu_count_delta, "GPU")})
                        </span>
                      </td>
                      <td className="px-3 py-2 font-semibold text-foreground">
                        {preview.target_gpu_count} GPU
                      </td>
                    </tr>
                    <tr>
                      <td className="px-3 py-2 text-text-secondary">
                        {preview.target_remaining_minutes !== null
                          ? isZh
                            ? "时长 / 剩余时长"
                            : "Walltime / Remaining"
                          : isZh
                            ? "申请时长 (Walltime)"
                            : "Walltime"}
                      </td>
                      <td className="px-3 py-2 font-semibold text-foreground">
                        {formatMinutes(preview.requester_walltime_minutes)}
                      </td>
                      <td className="px-3 py-2 font-semibold text-foreground">
                        {preview.target_remaining_minutes !== null
                          ? isZh
                            ? `剩余 ${formatMinutes(preview.target_remaining_minutes)} / ${formatMinutes(preview.target_walltime_minutes)}`
                            : `${formatMinutes(preview.target_remaining_minutes)} left / ${formatMinutes(preview.target_walltime_minutes)}`
                          : formatMinutes(preview.target_walltime_minutes)}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              {/* Quick-pick reason chips */}
              <div className="flex flex-col gap-1.5">
                <span className="text-[12px] font-semibold text-text-secondary">
                  {isZh ? "快捷理由标签" : "Quick-Pick Reason"}
                </span>
                <div className="flex flex-wrap gap-1.5">
                  {(preview.quick_pick_reasons.length > 0
                    ? preview.quick_pick_reasons
                    : [...QUICK_PICK_SWAP_REASONS]
                  ).map((chip) => {
                    const active = reasonChip === chip;
                    return (
                      <button
                        key={chip}
                        type="button"
                        aria-pressed={active}
                        disabled={submitting || Boolean(createdSwap)}
                        className={cn(
                          "inline-flex items-center rounded-full border px-3 py-1 text-[12px] font-medium transition-colors",
                          active
                            ? "border-transparent bg-tone-blue-soft text-tone-blue"
                            : "border-hairline bg-surface text-text-secondary hover:border-strong hover:text-foreground",
                        )}
                        onClick={() => setReasonChip(chip)}
                      >
                        {isZh ? (REASON_LABELS_ZH[chip] ?? chip) : chip}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Optional 1-line note */}
              <label className="flex flex-col gap-1.5">
                <span className="text-[12px] font-semibold text-text-secondary">
                  {isZh
                    ? "可选一句话附言（仅一对一展示给相关同学）"
                    : "Optional 1-Line Note (shared 1-to-1 with involved peers)"}
                </span>
                <Input
                  type="text"
                  value={note}
                  maxLength={240}
                  disabled={submitting || Boolean(createdSwap)}
                  placeholder={
                    isZh
                      ? "例如：跑完这组 2 小时消融就释放，感谢！"
                      : "e.g., Quick 2h ablation before afternoon meeting — thanks!"
                  }
                  onChange={(e) => setNote(e.target.value)}
                />
              </label>

              <div className="flex items-center gap-1.5 text-[12px] text-text-tertiary">
                <Clock size={13} className="shrink-0" />
                <span>
                  {isZh
                    ? "请求将在 30 分钟后自动过期；若任一关联任务状态变动将自动安全中止。"
                    : "Requests auto-expire after 30 minutes and abort safely if any involved job changes state."}
                </span>
              </div>
            </>
          )}

          {submitError && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12.5px] text-tone-red"
            >
              <AlertCircle size={14} className="mt-0.5 shrink-0" />
              <span>{submitError}</span>
            </div>
          )}

          {createdSwap && (
            <div
              role="status"
              className="flex items-start gap-2 rounded-[10px] bg-tone-green-soft px-3 py-2.5 text-[12.5px] font-medium text-tone-green"
            >
              <Check size={15} className="mt-0.5 shrink-0" />
              <span>{renderSentSummary(createdSwap)}</span>
            </div>
          )}
        </div>

        <DialogFooter>
          <Button type="button" variant="secondary" onClick={onClose}>
            {isZh ? "关闭" : "Close"}
          </Button>

          {createdSwap && onOpenMyJobs ? (
            <Button
              type="button"
              onClick={() => {
                onClose();
                onOpenMyJobs();
              }}
            >
              <span>{isZh ? "查看我的任务" : "View My Jobs"}</span>
            </Button>
          ) : (
            <Button
              type="button"
              disabled={!preview || submitting || Boolean(createdSwap)}
              onClick={() => void handleSubmit()}
            >
              <Send size={14} />
              <span>
                {submitting
                  ? isZh
                    ? "发送中…"
                    : "Sending…"
                  : createdSwap
                    ? isZh
                      ? "已发送请求"
                      : "Request Sent"
                    : isRunningTarget
                      ? isZh
                        ? "发送运行中交接请求"
                        : "Send Handover Request"
                      : isZh
                        ? "发送一对一换位请求"
                        : "Send 1-to-1 Swap Request"}
              </span>
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

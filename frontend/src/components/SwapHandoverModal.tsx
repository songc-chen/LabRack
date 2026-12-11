import { useEffect, useState } from "react";
import {
  AlertCircle,
  Check,
  CheckCircle2,
  Clock,
  FolderCheck,
  PauseCircle,
  Send,
} from "lucide-react";
import {
  fetchSwapHandoverPreview,
  respondToSwap,
  SwapsApiError,
  type SwapHandoverPreviewResponse,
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
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import { formatMinutes, formatShortDateTime } from "@/utils/format";

export interface SwapHandoverModalProps {
  swapId: string | null;
  dict?: Dictionary;
  language?: "en" | "zh";
  onClose: () => void;
  onCompleted?: (swap: SwapRequestView) => void;
}

export function SwapHandoverModal({
  swapId,
  dict,
  language,
  onClose,
  onCompleted,
}: SwapHandoverModalProps) {
  const isZh =
    language === "zh" ||
    (language === undefined && dict?.navMyJobs === "我的任务");

  const [preview, setPreview] = useState<SwapHandoverPreviewResponse | null>(
    null,
  );
  const [previewLoading, setPreviewLoading] = useState<boolean>(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [checkpointConfirmed, setCheckpointConfirmed] =
    useState<boolean>(false);
  const [workDir, setWorkDir] = useState<string>("");
  const [scriptPath, setScriptPath] = useState<string>("");
  const [command, setCommand] = useState<string>("");
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [result, setResult] = useState<SwapRequestView | null>(null);

  useEffect(() => {
    if (!swapId) {
      setPreview(null);
      setPreviewError(null);
      setPreviewLoading(false);
      setCheckpointConfirmed(false);
      setSubmitError(null);
      setResult(null);
      setWorkDir("");
      setScriptPath("");
      setCommand("");
      return;
    }

    const controller = new AbortController();
    setPreview(null);
    setPreviewLoading(true);
    setPreviewError(null);
    setCheckpointConfirmed(false);
    setSubmitError(null);
    setResult(null);

    fetchSwapHandoverPreview(swapId, controller.signal)
      .then((res) => {
        setPreview(res);
        setWorkDir(res.work_dir ?? "");
        setScriptPath(res.script_path ?? "");
        setCommand(res.command ?? "");
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setPreview(null);
        setPreviewError(
          err instanceof Error
            ? err.message
            : isZh
              ? "无法加载运行中交接预览"
              : "Unable to load handover preview",
        );
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setPreviewLoading(false);
        }
      });

    return () => controller.abort();
  }, [swapId, isZh]);

  if (!swapId) return null;

  const needsManualPaths = Boolean(
    preview && (!preview.recoverable || !preview.paths_valid),
  );
  const hasManualInputs = Boolean(
    workDir.trim() && (scriptPath.trim() || command.trim()),
  );
  const canConfirmHandover = Boolean(
    preview &&
      checkpointConfirmed &&
      !previewLoading &&
      !submitting &&
      !result &&
      (preview.eligible || (needsManualPaths && hasManualInputs)),
  );

  const handleSubmit = async () => {
    if (!canConfirmHandover || !swapId) return;
    setSubmitting(true);
    setSubmitError(null);
    try {
      const updated = await respondToSwap(swapId, "yield_requeue", {
        checkpoint_confirmed: true,
        ...(needsManualPaths
          ? {
              work_dir: workDir.trim() || null,
              script_path: scriptPath.trim() || null,
              command: command.trim() || null,
            }
          : {}),
      });
      setResult(updated);
      onCompleted?.(updated);
    } catch (err) {
      if (err instanceof SwapsApiError && (err.status === 403 || err.status === 409)) {
        setSubmitError(err.message);
      } else if (err instanceof SwapsApiError && err.status >= 500) {
        setSubmitError(
          isZh
            ? `${err.message}（若原任务已取消，启动模板已保存在「历史任务」中，可一键重新提交。）`
            : `${err.message} (If your original job was already cancelled, its launch template is preserved in Job History for 1-click Re-run.)`,
        );
      } else {
        setSubmitError(
          err instanceof Error
            ? err.message
            : isZh
              ? "执行存盘让位并顺延失败"
              : "Failed to execute Yield & Re-queue",
        );
      }
    } finally {
      setSubmitting(false);
    }
  };

  const titleText = isZh
    ? `${dict?.actionYieldRequeue ?? "存盘让位并顺延"}${preview ? ` · #${preview.original_job_id}` : ""}`
    : `${dict?.actionYieldRequeue ?? "Yield & Re-queue"}${preview ? ` · #${preview.original_job_id}` : ""}`;

  const handoverResult = result?.handover_result ?? null;

  return (
    <Dialog open={Boolean(swapId)} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-[560px]">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-[17px]">
            <PauseCircle size={17} aria-hidden="true" />
            <span>{titleText}</span>
          </DialogTitle>
        </DialogHeader>

        <div className="flex max-h-[70vh] flex-col gap-3.5 overflow-y-auto px-6 py-4">
          {previewLoading && (
            <div className="py-1.5 text-[13px] text-text-secondary">
              {isZh
                ? "正在校验工作目录、剩余时长与交接目标…"
                : "Verifying launch paths, locked remaining walltime, and incoming peer…"}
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
              {/* Locked handover summary (strictly locked to requester #k — zero target dropdown) */}
              <div className="flex flex-col gap-2.5 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle p-3.5">
                <div className="grid grid-cols-2 gap-3 text-[12.5px] tabular-nums max-[520px]:grid-cols-1">
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
                      {isZh
                        ? "锁定剩余时长 / 原上限"
                        : "Locked Remaining / Original"}
                    </span>
                    <span className="font-semibold text-foreground">
                      {formatMinutes(preview.remaining_walltime_minutes)} /{" "}
                      {formatMinutes(preview.original_walltime_minutes)}
                    </span>
                  </div>
                  <div className="flex flex-col gap-0.5">
                    <span className="text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
                      {isZh ? "原任务与 QOS（保持不变）" : "Your Job & QOS"}
                    </span>
                    <span className="font-semibold text-foreground">
                      #{preview.original_job_id} · {preview.qos}
                    </span>
                  </div>
                  <div className="col-span-2 flex flex-col gap-0.5 max-[520px]:col-span-1">
                    <span className="text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
                      {isZh
                        ? "锁定接棒同学（不可更改目标）"
                        : "Locked Incoming Peer (from Phase 1/2 Swap)"}
                    </span>
                    <span className="font-semibold text-foreground">
                      #{preview.requester_job.job_id} ·{" "}
                      {preview.requester_owner.display_name} ·{" "}
                      {preview.requester_job.qos} ·{" "}
                      {preview.requester_job.gpu_count} GPU ·{" "}
                      {formatMinutes(
                        preview.requester_job.walltime_limit_minutes,
                      )}
                    </span>
                  </div>
                </div>

                <div className="flex items-start gap-1.5 text-[12px] text-text-tertiary">
                  <Clock size={13} className="mt-0.5 shrink-0" />
                  <span>
                    {isZh
                      ? `新任务将绑定 after:${preview.requester_job.job_id} 并在对方启动后自动顺延至队列 #1，总时长严格锁定不延长。请求有效期至 ${formatShortDateTime(preview.expires_at)}。`
                      : `Re-queued job binds after:${preview.requester_job.job_id} and resumes at queue #1 once it starts. Walltime stays strictly locked. Expires ${formatShortDateTime(preview.expires_at)}.`}
                  </span>
                </div>
              </div>

              {/* Template / Path Verification */}
              <div
                className={cn(
                  "flex items-start gap-2 rounded-[10px] px-3 py-2.5 text-[12.5px]",
                  preview.paths_valid && preview.recoverable
                    ? "bg-tone-green-soft text-tone-green"
                    : "bg-tone-amber-soft text-tone-amber",
                )}
              >
                {preview.paths_valid && preview.recoverable ? (
                  <FolderCheck size={15} className="mt-0.5 shrink-0" />
                ) : (
                  <AlertCircle size={15} className="mt-0.5 shrink-0" />
                )}
                <span>
                  {preview.paths_valid && preview.recoverable
                    ? isZh
                      ? "工作目录与启动脚本路径校验通过，可安全取消并自动重入队。"
                      : "Work directory and launch script paths verified. Safe to re-queue."
                    : preview.path_error ||
                      (isZh
                        ? "未能自动恢复该原生任务的启动路径；可在下方补充工作目录与启动脚本/命令后继续，或选择「暂不让位」。"
                        : "Launch template could not be auto-recovered. Provide the work directory and script/command below to proceed, or choose Not now.")}
                </span>
              </div>

              {/* Optional recovery inputs if paths are missing/invalid */}
              {needsManualPaths && !result && (
                <div className="flex flex-col gap-2.5 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle p-3.5">
                  <label className="flex flex-col gap-1">
                    <span className="text-[12px] font-semibold text-text-secondary">
                      {isZh ? "工作目录 (WorkDir)" : "Working Directory"}
                    </span>
                    <Input
                      type="text"
                      className="font-mono text-[12.5px]"
                      value={workDir}
                      disabled={submitting}
                      placeholder="/home/you/project"
                      onChange={(e) => setWorkDir(e.target.value)}
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[12px] font-semibold text-text-secondary">
                      {isZh
                        ? "启动脚本路径（与命令二选一）"
                        : "Script Path (or Command below)"}
                    </span>
                    <Input
                      type="text"
                      className="font-mono text-[12.5px]"
                      value={scriptPath}
                      disabled={submitting}
                      placeholder="/home/you/project/train.sh"
                      onChange={(e) => setScriptPath(e.target.value)}
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[12px] font-semibold text-text-secondary">
                      {isZh ? "启动命令（可选）" : "Command (optional)"}
                    </span>
                    <Input
                      type="text"
                      className="font-mono text-[12.5px]"
                      value={command}
                      disabled={submitting}
                      placeholder="python train.py --resume"
                      onChange={(e) => setCommand(e.target.value)}
                    />
                  </label>
                </div>
              )}

              {/* Generic Blocker Callout */}
              {!preview.eligible &&
                preview.blocker_message &&
                (!needsManualPaths ||
                  preview.blocker_message !== preview.path_error) && (
                  <div
                    role="alert"
                    className="flex items-start gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2.5 text-[12.5px] text-tone-red"
                  >
                    <AlertCircle size={15} className="mt-0.5 shrink-0" />
                    <span>{preview.blocker_message}</span>
                  </div>
                )}

              {/* Mandatory Checkpoint-Saved Confirmation Checkbox */}
              {!result && (
                <label
                  className={cn(
                    "flex items-start gap-2.5 rounded-[var(--radius-md)] border border-strong bg-surface-subtle p-3.5 text-[12.5px]",
                    (preview.eligible || (needsManualPaths && hasManualInputs)) &&
                      !previewLoading &&
                      !submitting
                      ? "cursor-pointer"
                      : "cursor-not-allowed opacity-60",
                  )}
                >
                  <input
                    type="checkbox"
                    className="mt-0.5 size-4 shrink-0"
                    checked={checkpointConfirmed}
                    disabled={
                      (!preview.eligible &&
                        !(needsManualPaths && hasManualInputs)) ||
                      previewLoading ||
                      submitting
                    }
                    onChange={(e) => setCheckpointConfirmed(e.target.checked)}
                  />
                  <span className="leading-[1.45] text-foreground">
                    <strong className="font-semibold">
                      {isZh
                        ? "我确认运行中任务已保存最新 Checkpoint 到磁盘"
                        : "I confirm my running job has saved its latest checkpoint to disk"}
                    </strong>
                    <span className="mt-0.5 block text-text-tertiary">
                      {isZh
                        ? `系统将先取消 #${preview.original_job_id}，并按剩余时长 ${formatMinutes(preview.remaining_walltime_minutes)} 自动重新提交到队列 #1（等待 #${preview.requester_job.job_id} 启动）。`
                        : `This will cancel #${preview.original_job_id} and re-queue it at #1 with ${formatMinutes(preview.remaining_walltime_minutes)} remaining walltime (after #${preview.requester_job.job_id} starts).`}
                    </span>
                  </span>
                </label>
              )}
            </>
          )}

          {submitError && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2.5 text-[12.5px] text-tone-red"
            >
              <AlertCircle size={15} className="mt-0.5 shrink-0" />
              <span>{submitError}</span>
            </div>
          )}

          {result && (
            <div
              role="status"
              className="flex items-start gap-2.5 rounded-[var(--radius-md)] bg-tone-green-soft px-3.5 py-3 text-[12.5px] font-medium text-tone-green"
            >
              <CheckCircle2 size={16} className="mt-0.5 shrink-0" />
              <div className="flex flex-col gap-1">
                <span>
                  {isZh
                    ? `已完成存盘让位：原任务 #${handoverResult?.original_job_id ?? result.target_job_id} 已顺延为新任务 #${result.requeued_job_id ?? handoverResult?.new_job.job_id ?? "?"}（当前队列第 #${handoverResult?.new_queue_position ?? 1} 位）。`
                    : `Yield & Re-queue complete: #${handoverResult?.original_job_id ?? result.target_job_id} is now re-queued as #${result.requeued_job_id ?? handoverResult?.new_job.job_id ?? "?"} (queue #${handoverResult?.new_queue_position ?? 1}).`}
                </span>
                {handoverResult?.message && (
                  <span className="font-normal opacity-90">
                    {handoverResult.message}
                  </span>
                )}
              </div>
            </div>
          )}
        </div>

        <DialogFooter>
          <Button type="button" variant="secondary" onClick={onClose}>
            {dict?.close ?? (isZh ? "关闭" : "Close")}
          </Button>

          <Button
            type="button"
            disabled={!canConfirmHandover}
            onClick={() => void handleSubmit()}
          >
            {result ? <Check size={14} /> : <Send size={14} />}
            <span>
              {submitting
                ? isZh
                  ? "正在让位顺延…"
                  : "Re-queuing…"
                : result
                  ? isZh
                    ? `已顺延为 #${result.requeued_job_id ?? "?"}`
                    : `Re-queued as #${result.requeued_job_id ?? "?"}`
                  : isZh
                    ? "确认存盘并让位顺延"
                    : "Confirm & Yield & Re-queue"}
            </span>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

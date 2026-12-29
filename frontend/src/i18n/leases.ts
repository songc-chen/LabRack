import { formatLeaseExtensionDelta } from "@/utils/extension";
import type { Dictionary } from "./dictionary";

const en = {
  interactive: "Interactive", title: "Interactive leases", reviews: "Interactive lease reviews",
  duration: "Time limit (minutes)", start: "Earliest start", immediate: "Immediate",
  reason: "Reason", jupyter: "Start Jupyter", submit: "Start interactive lease",
  approval: "Submit for approval", success: "Interactive lease requested.", view: "View My Jobs",
  queued: "Interactive Queued", running: "Interactive Running", awaiting: "Awaiting approval",
  submitting: "Submitting", releasing: "Releasing", cpu: "CPU only", gpu: "GPUs",
  ends: "Ends", release: "Release", confirm: "Confirm release", cancel: "Cancel",
  extend: "Extend", total: "Total time (minutes)", extendRequest: "Request extension",
  approve: "Approve", deny: "Deny", approved: "Approved", denied: "Denied", denyReason: "A reason is required to deny.",
  invalid: "Check the requested resources, time and reason.",
  ready: "Jupyter ready", unavailable: "Jupyter unavailable", disabled: "Jupyter disabled",
  stale: "Status is stale", requested: "Requested", reviewReason: "Decision reason",
  failure: "Lease action failed.", until: "Until", pendingExtension: "Extension pending approval",
  openJupyter: "Open Jupyter", approvalReason: "Reason for an approval request",
  started: "Interactive lease started", expiring: "Interactive lease ending soon",
  idle: "Interactive lease is idle", decided: "Interactive lease review decided",
  adjusted: "Interactive lease time updated", released: "Interactive lease released",
  expired: "Interactive lease expired", completed: "Interactive lease completed",
  failed: "Interactive lease failed", recovered: "Interactive lease review reopened",
  classDev: "Dev", classPriority: "Priority",
  verificationPending: "Verification pending",
  verificationPendingBody: "Submission outcome could not be confirmed yet. Do not submit a duplicate request; an administrator can reconcile it.",
  stalledTitle: "Stalled lease submissions",
  stalledElapsed: "Stalled",
  lastObservation: "Last check",
  originalTerms: "Original terms",
  priorDecision: "Prior decision",
  recordedRefusal: "Recorded refusal",
  noRecordedRefusal: "No proven refusal recorded (rebind only)",
  recoverReason: "Recovery reason",
  recoverReasonRequired: "A reason is required to recover a stalled submission.",
  recoverAuto: "Reconcile & recover",
  recoverRebind: "Rebind allocation",
  recoverReopen: "Reopen review",
  conflictLabel: "Conflicting job",
  nextStepLabel: "Next step",
  multipleRunningHint: "Multiple running leases on this workstation — select by lease ID:",
};
const zh: typeof en = {
  interactive: "交互式申请", title: "交互式租约", reviews: "交互式租约审批",
  duration: "时限（分钟）", start: "最早开始时间", immediate: "立即",
  reason: "理由", jupyter: "启动 Jupyter", submit: "申请交互式租约",
  approval: "提交审批", success: "已提交交互式租约申请。", view: "查看我的作业",
  queued: "交互式排队中", running: "交互式运行中", awaiting: "等待审批",
  submitting: "正在提交", releasing: "正在释放", cpu: "纯 CPU", gpu: "GPU",
  ends: "结束", release: "提前释放", confirm: "确认释放", cancel: "取消",
  extend: "延期", total: "总时限（分钟）", extendRequest: "申请延期",
  approve: "批准", deny: "拒绝", approved: "已批准", denied: "已拒绝", denyReason: "拒绝时必须填写理由。",
  invalid: "请检查资源、时限和理由。",
  ready: "Jupyter 已就绪", unavailable: "Jupyter 尚不可用", disabled: "Jupyter 已关闭",
  stale: "状态已过期", requested: "申请参数", reviewReason: "审批理由",
  failure: "租约操作失败。", until: "至", pendingExtension: "延期等待审批",
  openJupyter: "打开 Jupyter", approvalReason: "填写申请审批的理由",
  started: "交互式租约已启动", expiring: "交互式租约即将结束",
  idle: "交互式租约处于空闲状态", decided: "交互式租约审批已完成",
  adjusted: "交互式租约时限已更新", released: "交互式租约已释放",
  expired: "交互式租约已到期", completed: "交互式租约已完成",
  failed: "交互式租约失败", recovered: "交互式租约审批已重新打开",
  classDev: "开发", classPriority: "高优",
  verificationPending: "核验中",
  verificationPendingBody: "提交结果尚未确认，请勿重复提交；管理员可进行对账恢复。",
  stalledTitle: "待恢复的异常提交",
  stalledElapsed: "已停滞",
  lastObservation: "最近核验",
  originalTerms: "原始申请",
  priorDecision: "历史审批",
  recordedRefusal: "已确认拒绝原因",
  noRecordedRefusal: "无确证拒绝记录（仅支持重新绑定）",
  recoverReason: "恢复原因",
  recoverReasonRequired: "执行恢复操作必须填写原因。",
  recoverAuto: "核验并恢复",
  recoverRebind: "重新绑定作业",
  recoverReopen: "重新打开审批",
  conflictLabel: "冲突作业",
  nextStepLabel: "建议操作",
  multipleRunningHint: "该工作站存在多个运行中租约，请按租约 ID 明确选择：",
};

export function leaseCopy(dict: Dictionary) {
  return dict.navAdmin === "管理员" ? zh : en;
}

export function leaseEventTitle(dict: Dictionary, type: unknown) {
  const copy = leaseCopy(dict);
  switch (type) {
    case "lease.review_requested": return copy.reviews;
    case "lease.started": return copy.started;
    case "lease.expiring": return copy.expiring;
    case "lease.idle": return copy.idle;
    case "lease.decided": return copy.decided;
    case "lease.adjusted": return copy.adjusted;
    case "lease.released": return copy.released;
    case "lease.expired": return copy.expired;
    case "lease.completed": return copy.completed;
    case "lease.failed": return copy.failed;
    case "lease.recovered": return copy.recovered;
    default: return null;
  }
}

export function formatLeaseEventDetail(
  dict: Dictionary,
  payload: Record<string, unknown>,
): string | null {
  const copy = leaseCopy(dict);
  const data = payload.data;
  if (!data || typeof data !== "object") return null;
  const record = data as Record<string, unknown>;
  if (payload.type === "lease.failed") {
    const parts: string[] = [];
    const conflictJob = typeof record.conflict_job_id === "string" ? record.conflict_job_id : null;
    const conflictQos = typeof record.conflict_qos === "string" ? record.conflict_qos : null;
    const refusalReason = typeof record.refusal_reason === "string" ? record.refusal_reason : null;
    const nextStep = typeof record.next_step === "string" ? record.next_step : null;
    if (conflictJob) {
      parts.push(
        `${copy.conflictLabel}: #${conflictJob}${conflictQos ? ` (${conflictQos})` : ""}`,
      );
    }
    if (refusalReason) parts.push(refusalReason);
    if (nextStep) parts.push(`${copy.nextStepLabel}: ${nextStep}`);
    return parts.length > 0 ? parts.join(" · ") : null;
  }
  if (payload.type === "lease.recovered") {
    const reason = typeof record.reason === "string" ? record.reason : null;
    return reason ? `${copy.recovered} · ${reason}` : copy.recovered;
  }
  if (payload.type === "lease.review_requested" && record.review_kind === "extension") {
    const requested = record.requested && typeof record.requested === "object"
      ? (record.requested as Record<string, unknown>)
      : null;
    const cur = typeof requested?.duration_minutes === "number" ? requested.duration_minutes : null;
    const tot = typeof requested?.total_minutes === "number" ? requested.total_minutes : null;
    const rawInc = typeof requested?.requested_additional_minutes === "number"
      ? requested.requested_additional_minutes
      : null;
    const parts: string[] = [];
    const summary = formatLeaseExtensionDelta(cur, tot, rawInc, dict.locale);
    if (summary) parts.push(summary);
    const reason = typeof record.reason === "string" ? record.reason.trim() : "";
    if (reason) parts.push(reason);
    return parts.length > 0 ? parts.join(" · ") : null;
  }
  return null;
}

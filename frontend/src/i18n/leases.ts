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
  approve: "Approve", deny: "Deny", denyReason: "A reason is required to deny.",
  invalid: "Check the requested resources, time and reason.",
  ready: "Jupyter ready", unavailable: "Jupyter unavailable", disabled: "Jupyter disabled",
  stale: "Status is stale", requested: "Requested", reviewReason: "Decision reason",
  failure: "Lease action failed.", until: "Until", pendingExtension: "Extension pending approval",
  openJupyter: "Open Jupyter", approvalReason: "Reason for an approval request",
  started: "Interactive lease started", expiring: "Interactive lease ending soon",
  idle: "Interactive lease is idle", decided: "Interactive lease review decided",
  adjusted: "Interactive lease time updated", released: "Interactive lease released",
  expired: "Interactive lease expired", completed: "Interactive lease completed",
  failed: "Interactive lease failed",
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
  approve: "批准", deny: "拒绝", denyReason: "拒绝时必须填写理由。",
  invalid: "请检查资源、时限和理由。",
  ready: "Jupyter 已就绪", unavailable: "Jupyter 尚不可用", disabled: "Jupyter 已关闭",
  stale: "状态已过期", requested: "申请参数", reviewReason: "审批理由",
  failure: "租约操作失败。", until: "至", pendingExtension: "延期等待审批",
  openJupyter: "打开 Jupyter", approvalReason: "填写申请审批的理由",
  started: "交互式租约已启动", expiring: "交互式租约即将结束",
  idle: "交互式租约处于空闲状态", decided: "交互式租约审批已完成",
  adjusted: "交互式租约时限已更新", released: "交互式租约已释放",
  expired: "交互式租约已到期", completed: "交互式租约已完成",
  failed: "交互式租约失败",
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
    default: return null;
  }
}

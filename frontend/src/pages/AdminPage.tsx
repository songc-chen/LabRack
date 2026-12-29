import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { exactDuration } from "@/utils/extension";
import {
  AlertTriangle,
  CalendarClock,
  Check,
  ChevronDown,
  Clock,
  History,
  Lock,
  PauseCircle,
  PlayCircle,
  RefreshCw,
  ScrollText,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import {
  approveAdminRequest,
  createNodeMaintenance,
  declineAdminRequest,
  deleteNodeMaintenance,
  drainNode,
  emergencyTerminateJob,
  fetchAdminInbox,
  fetchAdminUsers,
  fetchAuditLog,
  resumeNode,
  type AdminDrainPreview,
  type AdminInboxResponse,
  type AdminMaintenanceCreateRequest,
  type AdminMaintenanceWindowView,
  type AdminRequestView,
  type AdminUserView,
  type AuditLogEntryView,
  type LeaseReviewHistory,
} from "@/api/adminClient";
import { AdminUsersCard } from "@/components/AdminUsersCard";
import {
  CancelMaintenanceDialog,
  formatMaintenanceRange,
  ScheduleMaintenanceModal,
} from "@/components/AdminMaintenanceModals";
import {
  AdminUsageOverview,
  formatFullDateTime,
  formatUsageMinutes,
} from "@/components/AdminUsageOverview";
import { LeasePanel } from "@/components/LeasePanel";
import { PairingCard } from "@/components/PairingCard";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Pill, type PillTone } from "@/components/ui/pill";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { getDictionary, type Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type { PublicJobView } from "@/types/api";

export interface AdminPageProps {
  dict?: Dictionary;
  isAuthenticated?: boolean;
  isAdmin?: boolean;
  language?: "en" | "zh";
  onChanged?: () => void;
}

interface LocalCopy {
  restrictedMsg: string;
  loading: string;
  notePlaceholder: string;
  btnApprove: string;
  btnDecline: string;
  working: string;
  runningJobsCount: (n: number) => string;
  drainReady: string;
  drainEta: (mins: number) => string;
  drainReasonPlaceholder: string;
  btnDrain: string;
  btnResume: string;
  btnEmergencyStop: string;
  terminateTitle: string;
  terminateWarning: (nodeId: string, jobId: string, ownerName: string) => string;
  terminateReasonLabel: string;
  terminateReasonPlaceholder: string;
  terminateConfirmLabel: string;
  terminateSubmit: string;
  cancel: string;
  closedStatus: string;
  kindLabels: Record<AdminRequestView["kind"], string>;
  statusLabels: Record<AdminRequestView["status"], string>;
}

const COPY_EN: LocalCopy = {
  restrictedMsg:
    "Administrator allowlist privileges are required to access this workspace.",
  loading: "Loading admin workspace…",
  notePlaceholder: "Optional review note…",
  btnApprove: "Approve",
  btnDecline: "Decline",
  working: "Working…",
  runningJobsCount: (n) => (n === 1 ? "1 running" : `${n} running`),
  drainReady: "Clear now (0m drain)",
  drainEta: (mins) => `Est. drain window ~${mins}m`,
  drainReasonPlaceholder: "Maintenance or drain reason (required)…",
  btnDrain: "Gentle Drain",
  btnResume: "Resume Node",
  btnEmergencyStop: "Emergency Stop",
  terminateTitle: "Confirm Emergency Termination",
  terminateWarning: (nodeId, jobId, ownerName) =>
    `This immediately cancels job #${jobId} (${ownerName}) on ${nodeId}, writes an immutable audit entry, and sends a 1-to-1 private notification to the owner.`,
  terminateReasonLabel: "Mandatory termination reason",
  terminateReasonPlaceholder: "e.g. Hardware ECC fault or runaway host OOM",
  terminateConfirmLabel:
    "I confirm immediate termination and 1-to-1 owner notification.",
  terminateSubmit: "Terminate Job",
  cancel: "Cancel",
  closedStatus: "Closed",
  kindLabels: {
    priority: "Priority QOS",
    walltime: "Extended Walltime",
    reservation: "Historical Reservation",
  },
  statusLabels: {
    pending: "Pending",
    approved: "Approved",
    declined: "Declined",
    cancelled: "Cancelled",
  },
};

const COPY_ZH: LocalCopy = {
  restrictedMsg: "仅管理员白名单成员可访问此工作台。",
  loading: "正在加载管理员工作台…",
  notePlaceholder: "可选审批备注…",
  btnApprove: "批准",
  btnDecline: "拒绝",
  working: "处理中…",
  runningJobsCount: (n) => `${n} 运行中`,
  drainReady: "当前空闲（预计 0 分钟排空）",
  drainEta: (mins) => `预计排空窗口约 ${mins} 分钟`,
  drainReasonPlaceholder: "填写维护或排水原因（必填）…",
  btnDrain: "温和排水",
  btnResume: "恢复调度",
  btnEmergencyStop: "紧急终止",
  terminateTitle: "确认紧急终止任务",
  terminateWarning: (nodeId, jobId, ownerName) =>
    `此操作将立即终止 ${nodeId} 上的任务 #${jobId}（${ownerName}），写入不可变审计日志，并向任务归属人发送一对一私信通知。`,
  terminateReasonLabel: "必填终止原因",
  terminateReasonPlaceholder: "例如：硬件 ECC 报错或主机内存异常耗尽",
  terminateConfirmLabel: "我确认立即终止该任务并向归属人发送一对一通知。",
  terminateSubmit: "确认终止",
  cancel: "取消",
  closedStatus: "已关闭",
  kindLabels: {
    priority: "高优 QOS",
    walltime: "延长时长",
    reservation: "历史预留",
  },
  statusLabels: {
    pending: "待审批",
    approved: "已批准",
    declined: "已拒绝",
    cancelled: "已取消",
  },
};

function statusPillTone(status: AdminRequestView["status"]): PillTone {
  switch (status) {
    case "pending":
      return "amber";
    case "approved":
      return "green";
    case "declined":
      return "red";
    default:
      return "gray";
  }
}

interface UnifiedHistoryItem {
  key: string;
  sortTs: number;
  kindLabel: string;
  kindTone: PillTone;
  statusLabel: string;
  statusTone: PillTone;
  nodeId: string;
  jobId: string | null;
  reservationName: string | null;
  actor: string;
  spec: string;
  note: string | null;
  timeIso: string;
}

function buildRequestSpec(req: AdminRequestView, lang: "en" | "zh"): string {
  if (req.kind === "reservation") {
    const resPart = req.whole_node
      ? lang === "zh"
        ? `整机 (${req.gpu_count} GPU)`
        : `Whole node (${req.gpu_count} GPU)`
      : `${req.gpu_count ?? 1} GPU`;
    const parts = [resPart, `${req.duration_hours ?? 0}h`];
    if (req.collaborators.length > 0) parts.push(req.collaborators.join(", "));
    if (req.start_time) {
      parts.push(
        `${lang === "zh" ? "开始于" : "starts"} ${formatFullDateTime(req.start_time)}`,
      );
    }
    return parts.join(" · ");
  }
  const parts: string[] = [];
  if (req.kind === "priority") parts.push("QOS → priority");
  if (req.requested_walltime_minutes != null) {
    if (req.kind === "walltime" && req.original_walltime_minutes != null &&
        req.requested_walltime_minutes > req.original_walltime_minutes) {
      const base = req.original_walltime_minutes;
      const total = req.requested_walltime_minutes;
      return `+${exactDuration(total - base, lang)} · ${exactDuration(base, lang)} → ${exactDuration(total, lang)}`;
    }
    parts.push(
      `${lang === "zh" ? "总时限" : "TimeLimit"} → ${formatUsageMinutes(req.requested_walltime_minutes)}`,
    );
  }
  return parts.length > 0 ? parts.join(" · ") : "—";
}

function buildLeaseHistoryItem(
  row: LeaseReviewHistory,
  dict: Dictionary,
  copy: LocalCopy,
): UnifiedHistoryItem {
  const isExt = row.review_kind === "extension";
  const resText =
    row.gpu_count > 0
      ? `${row.gpu_count} GPU`
      : dict.adminWorkspaceCpuOnlyCores(row.cpus);
  const verb = isExt
    ? dict.adminWorkspaceLeaseExtendVerb
    : dict.adminWorkspaceLeaseRequestVerb;
  const dur = formatUsageMinutes(row.minutes);
  const outcomeTone: PillTone =
    row.outcome === "approve"
      ? "green"
      : row.outcome === "deny"
        ? "red"
        : "gray";
  const outcomeLabel =
    row.outcome === "approve"
      ? copy.statusLabels.approved
      : row.outcome === "deny"
        ? copy.statusLabels.declined
        : copy.closedStatus;

  return {
    key: `lease:${row.review_id}`,
    sortTs: Date.parse(row.requested_at) || 0,
    kindLabel: isExt
      ? dict.adminWorkspaceLeaseExtKind
      : dict.adminWorkspaceLeaseKind,
    kindTone: "teal",
    statusLabel: outcomeLabel,
    statusTone: outcomeTone,
    nodeId: row.node_id,
    jobId: null,
    reservationName: null,
    actor: row.owner_id,
    spec: `${resText} · ${verb} ${dur}`,
    note: null,
    timeIso: row.requested_at,
  };
}

export function AdminPage({
  dict,
  isAuthenticated = false,
  isAdmin = false,
  language,
  onChanged,
}: AdminPageProps) {
  const lang: "en" | "zh" =
    language ?? (dict?.navAdmin === "管理员" ? "zh" : "en");
  const resolvedDict = useMemo(
    () => dict ?? getDictionary(lang),
    [dict, lang],
  );
  const copy = useMemo(() => (lang === "zh" ? COPY_ZH : COPY_EN), [lang]);

  const [requests, setRequests] = useState<AdminRequestView[]>([]);
  const [inbox, setInbox] = useState<AdminInboxResponse | null>(null);
  const generation = useRef(0);
  const [drainPreviews, setDrainPreviews] = useState<AdminDrainPreview[]>([]);
  const [auditEntries, setAuditEntries] = useState<AuditLogEntryView[]>([]);
  const [adminUsers, setAdminUsers] = useState<AdminUserView[]>([]);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [usageRefreshVersion, setUsageRefreshVersion] = useState<number>(0);

  const [reviewNotes, setReviewNotes] = useState<Record<string, string>>({});
  const [drainReasons, setDrainReasons] = useState<Record<string, string>>({});
  const [drainOpenNodeId, setDrainOpenNodeId] = useState<string | null>(null);
  const [expandedNodeJobs, setExpandedNodeJobs] = useState<
    Record<string, boolean>
  >({});
  const [busyId, setBusyId] = useState<string | null>(null);

  const [scheduleTarget, setScheduleTarget] = useState<AdminDrainPreview | null>(
    null,
  );
  const [scheduleSubmitting, setScheduleSubmitting] = useState<boolean>(false);
  const [scheduleError, setScheduleError] = useState<string | null>(null);

  const [cancelMaintTarget, setCancelMaintTarget] =
    useState<AdminMaintenanceWindowView | null>(null);
  const [cancelMaintSubmitting, setCancelMaintSubmitting] =
    useState<boolean>(false);
  const [cancelMaintError, setCancelMaintError] = useState<string | null>(null);

  const [terminateTarget, setTerminateTarget] = useState<{
    nodeId: string;
    job: PublicJobView;
  } | null>(null);
  const [terminateReason, setTerminateReason] = useState<string>("");
  const [terminateConfirm, setTerminateConfirm] = useState<boolean>(false);
  const [terminating, setTerminating] = useState<boolean>(false);

  const [historyOpen, setHistoryOpen] = useState<boolean>(false);
  const [nodesOpen, setNodesOpen] = useState<boolean>(false);
  const [auditOpen, setAuditOpen] = useState<boolean>(false);

  const loadWorkspace = useCallback(
    async (signal?: AbortSignal) => {
      if (!isAuthenticated || !isAdmin) return;
      const version = ++generation.current;
      setLoading(true);
      setError(null);
      try {
        const [inboxRes, auditRes, usersRes] = await Promise.all([
          fetchAdminInbox(signal),
          fetchAuditLog(100, signal),
          fetchAdminUsers(signal),
        ]);
        if (signal?.aborted || version !== generation.current) return;
        setRequests(inboxRes.requests);
        setInbox(inboxRes);
        setDrainPreviews(inboxRes.drain_previews);
        setAuditEntries(auditRes.entries);
        setAdminUsers(usersRes.users);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(
          err instanceof Error ? err.message : "Failed to load admin workspace",
        );
      } finally {
        setLoading(false);
      }
    },
    [isAuthenticated, isAdmin],
  );

  useEffect(() => {
    if (!isAuthenticated || !isAdmin) {
      setRequests([]);
      setDrainPreviews([]);
      setAuditEntries([]);
      setAdminUsers([]);
      setInbox(null);
      return;
    }
    const controller = new AbortController();
    void loadWorkspace(controller.signal);
    return () => controller.abort();
  }, [isAuthenticated, isAdmin, loadWorkspace]);

  useEffect(() => {
    if (
      !isAuthenticated ||
      !isAdmin ||
      loading ||
      busyId ||
      terminating ||
      scheduleTarget ||
      cancelMaintTarget
    ) {
      return;
    }
    const controller = new AbortController();
    let polling = false;
    const timer = window.setInterval(async () => {
      if (document.hidden || polling) return;
      polling = true;
      const version = generation.current;
      try {
        const next = await fetchAdminInbox(controller.signal, false);
        if (!controller.signal.aborted && generation.current === version) {
          setInbox(next);
          setRequests(next.requests);
        }
      } catch {
        // Keep the last snapshot until the next refresh.
      } finally {
        polling = false;
      }
    }, 10000);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [
    isAuthenticated,
    isAdmin,
    loading,
    busyId,
    terminating,
    scheduleTarget,
    cancelMaintTarget,
  ]);

  const pendingRequests = useMemo(
    () => requests.filter((req) => req.status === "pending"),
    [requests],
  );

  const pendingLeaseCount = useMemo(
    () =>
      (inbox?.lease_reviews ?? []).filter((lease) => Boolean(lease.review_id))
        .length,
    [inbox],
  );

  const stalledLeaseCount = useMemo(
    () =>
      (inbox?.stalled_leases ?? []).filter(
        (lease) => lease.state === "submitting" && lease.stale,
      ).length,
    [inbox],
  );

  const totalPendingCount =
    pendingLeaseCount + stalledLeaseCount + pendingRequests.length;

  const unifiedHistory = useMemo<UnifiedHistoryItem[]>(() => {
    const items: UnifiedHistoryItem[] = [];
    for (const row of inbox?.lease_review_history ?? []) {
      items.push(buildLeaseHistoryItem(row, resolvedDict, copy));
    }
    for (const req of requests) {
      if (req.status === "pending") continue;
      const timeIso = req.reviewed_at ?? req.created_at;
      const noteText = req.review_note
        ? req.reviewed_by
          ? `${req.reviewed_by}: ${req.review_note}`
          : req.review_note
        : req.reason || null;
      items.push({
        key: `req:${req.request_id}`,
        sortTs: Date.parse(timeIso) || 0,
        kindLabel: copy.kindLabels[req.kind] ?? req.kind,
        kindTone: req.kind === "reservation" ? "purple" : "blue",
        statusLabel: copy.statusLabels[req.status] ?? req.status,
        statusTone: statusPillTone(req.status),
        nodeId: req.node_id,
        jobId: req.job_id,
        reservationName: req.created_reservation_name,
        actor: req.requester_display_name ?? req.requester_user_id,
        spec: buildRequestSpec(req, lang),
        note: noteText,
        timeIso,
      });
    }
    items.sort((a, b) => b.sortTs - a.sortTs);
    return items;
  }, [inbox, requests, resolvedDict, copy, lang]);

  const handleRefreshAll = () => {
    void loadWorkspace();
    setUsageRefreshVersion((v) => v + 1);
  };

  const handleDecision = async (
    req: AdminRequestView,
    action: "approve" | "decline",
  ) => {
    setBusyId(req.request_id);
    setError(null);
    setNotice(null);
    const note = (reviewNotes[req.request_id] ?? "").trim() || null;
    try {
      const updated =
        action === "approve"
          ? await approveAdminRequest(req.request_id, note ? { note } : undefined)
          : await declineAdminRequest(req.request_id, note ? { note } : undefined);
      setNotice(
        `${updated.request_id}: ${updated.status}` +
          (updated.created_reservation_name
            ? ` (${updated.created_reservation_name})`
            : ""),
      );
      await loadWorkspace();
      onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Decision failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleDrain = async (nodeId: string) => {
    const reason = (drainReasons[nodeId] ?? "").trim();
    if (!reason) {
      setError(
        lang === "zh"
          ? `请先填写 ${nodeId} 的排水原因。`
          : `Enter a reason before draining ${nodeId}.`,
      );
      return;
    }
    setBusyId(`node:${nodeId}`);
    setError(null);
    setNotice(null);
    try {
      const res = await drainNode(nodeId, reason);
      setNotice(`${res.node_id} → ${res.slurm_state}`);
      setDrainOpenNodeId(null);
      await loadWorkspace();
      onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Drain failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleResume = async (nodeId: string) => {
    setBusyId(`node:${nodeId}`);
    setError(null);
    setNotice(null);
    try {
      const res = await resumeNode(nodeId);
      setNotice(`${res.node_id} → ${res.slurm_state}`);
      await loadWorkspace();
      onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Resume failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleScheduleMaintenance = async (
    nodeId: string,
    payload: AdminMaintenanceCreateRequest,
  ) => {
    setScheduleSubmitting(true);
    setScheduleError(null);
    setError(null);
    setNotice(null);
    try {
      const res = await createNodeMaintenance(nodeId, payload);
      setNotice(
        resolvedDict.adminMaintCreatedNotice(
          res.node_id,
          res.maintenance_window.reservation_name,
        ),
      );
      setScheduleTarget(null);
      await loadWorkspace();
      onChanged?.();
    } catch (err) {
      setScheduleError(
        err instanceof Error
          ? err.message
          : "Failed to schedule maintenance window",
      );
    } finally {
      setScheduleSubmitting(false);
    }
  };

  const handleCancelMaintenance = async (win: AdminMaintenanceWindowView) => {
    setCancelMaintSubmitting(true);
    setCancelMaintError(null);
    setError(null);
    setNotice(null);
    try {
      const res = await deleteNodeMaintenance(
        win.node_id,
        win.reservation_name,
      );
      setNotice(
        resolvedDict.adminMaintDeletedNotice(res.node_id, res.reservation_name),
      );
      setCancelMaintTarget(null);
      await loadWorkspace();
      onChanged?.();
    } catch (err) {
      setCancelMaintError(
        err instanceof Error
          ? err.message
          : "Failed to cancel maintenance window",
      );
    } finally {
      setCancelMaintSubmitting(false);
    }
  };

  const handleEmergencyTerminate = async () => {
    if (!terminateTarget) return;
    if (!terminateConfirm || !terminateReason.trim()) return;
    setTerminating(true);
    setError(null);
    setNotice(null);
    try {
      const res = await emergencyTerminateJob(
        terminateTarget.nodeId,
        terminateTarget.job.job_id,
        {
          confirm: true,
          reason: terminateReason.trim(),
        },
      );
      setNotice(
        `Terminated #${res.job_id} on ${res.node_id} (audit ${res.audit_id})`,
      );
      setTerminateTarget(null);
      setTerminateReason("");
      setTerminateConfirm(false);
      await loadWorkspace();
      onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Emergency stop failed");
    } finally {
      setTerminating(false);
    }
  };

  if (!isAuthenticated) {
    return (
      <>
        {dict && <PairingCard dict={dict} />}
        <section
          className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
          aria-label={resolvedDict.adminWorkspaceTitle}
        >
          <div className="flex items-center gap-2">
            <ShieldCheck size={16} aria-hidden="true" />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {resolvedDict.adminWorkspaceTitle}
            </h2>
          </div>
          <EmptyState>
            <span className="max-w-[540px]">{copy.restrictedMsg}</span>
          </EmptyState>
        </section>
      </>
    );
  }

  if (!isAdmin) {
    return (
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
        aria-label={resolvedDict.adminWorkspaceTitle}
      >
        <div className="flex items-center gap-2">
          <ShieldCheck size={16} aria-hidden="true" />
          <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
            {resolvedDict.adminWorkspaceTitle}
          </h2>
        </div>
        <EmptyState>
          <span className="max-w-[540px]">{copy.restrictedMsg}</span>
        </EmptyState>
      </section>
    );
  }

  return (
    <div className="flex flex-col gap-6">
      {/* Level-1 Module 1: Usage Overview */}
      <AdminUsageOverview
        dict={resolvedDict}
        refreshVersion={usageRefreshVersion}
      />

      {/* Level-1 Module 2: Admin Workspace */}
      <section
        className="overflow-hidden rounded-[var(--radius-lg)] border border-hairline bg-surface shadow-[var(--shadow-card)]"
        aria-label={resolvedDict.adminWorkspaceTitle}
      >
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-hairline px-5 py-3.5">
          <div className="flex items-center gap-2">
            <ShieldCheck
              size={16}
              className="text-tone-blue"
              aria-hidden="true"
            />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {resolvedDict.adminWorkspaceTitle}
            </h2>
          </div>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={loading}
            onClick={handleRefreshAll}
          >
            <RefreshCw size={13} aria-hidden="true" />
            <span>{resolvedDict.adminWorkspaceRefresh}</span>
          </Button>
        </div>

        {(error || notice) && (
          <div className="flex flex-col gap-2 border-b border-hairline px-5 py-3">
            {error && (
              <div
                role="alert"
                className="flex items-center gap-2 text-[13px] text-tone-red"
              >
                <AlertTriangle size={14} aria-hidden="true" />
                <span>{error}</span>
              </div>
            )}
            {notice && (
              <div
                role="status"
                className="flex items-center gap-2 text-[13px] font-semibold text-tone-green"
              >
                <Check size={14} aria-hidden="true" />
                <span>{notice}</span>
              </div>
            )}
          </div>
        )}

        {/* Top: Pending Approvals + Collapsible Approval History (Full-width vertical) */}
        <div className="flex flex-col divide-y divide-hairline">
          {/* Pending Approvals */}
          <div className="flex flex-col gap-3 p-5">
            <div className="flex items-center gap-2">
              <Clock
                size={14.5}
                className={
                  totalPendingCount > 0
                    ? "text-tone-amber"
                    : "text-text-secondary"
                }
                aria-hidden="true"
              />
              <h3 className="m-0 text-[14.5px] font-[650] text-foreground">
                {resolvedDict.adminWorkspacePendingTitle}
              </h3>
              <Pill
                tone={totalPendingCount > 0 ? "amber" : "gray"}
                className="tabular-nums"
              >
                {totalPendingCount}
              </Pill>
            </div>

            {loading && totalPendingCount === 0 && !inbox ? (
              <EmptyState>{copy.loading}</EmptyState>
            ) : totalPendingCount === 0 ? (
              <p className="m-0 text-[13px] text-text-secondary">
                {resolvedDict.adminWorkspacePendingEmpty}
              </p>
            ) : (
              <div className="flex max-h-[420px] flex-col gap-3 overflow-y-auto pr-0.5">
                {stalledLeaseCount > 0 && (
                  <LeasePanel
                    dict={resolvedDict}
                    stalled
                    reviews={inbox?.stalled_leases}
                    onChanged={() => {
                      void loadWorkspace();
                      onChanged?.();
                    }}
                  />
                )}

                {pendingLeaseCount > 0 && (
                  <LeasePanel
                    dict={resolvedDict}
                    review
                    reviews={inbox?.lease_reviews}
                    onChanged={() => {
                      void loadWorkspace();
                      onChanged?.();
                    }}
                  />
                )}

                {pendingRequests.map((req) => {
                  const isBusy = busyId === req.request_id;
                  return (
                    <article
                      key={req.request_id}
                      className="flex flex-col gap-2.5 rounded-[14px] border border-hairline bg-surface px-4 py-3.5"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Pill
                            tone={req.kind === "reservation" ? "purple" : "blue"}
                          >
                            {copy.kindLabels[req.kind] ?? req.kind}
                          </Pill>
                          <Pill tone="amber">{copy.statusLabels.pending}</Pill>
                          <Pill tone="gray" className="font-mono">
                            {req.node_id}
                          </Pill>
                          {req.job_id && (
                            <span className="font-mono text-[13px] font-[650] text-foreground">
                              #{req.job_id}
                            </span>
                          )}
                        </div>
                        <span className="text-[12px] text-text-tertiary tabular-nums">
                          {formatFullDateTime(req.created_at)}
                        </span>
                      </div>

                      <div className="text-[13.5px] text-foreground">
                        <strong>
                          {req.requester_display_name ?? req.requester_user_id}
                        </strong>{" "}
                        · {buildRequestSpec(req, lang)}
                      </div>

                      {req.reason && (
                        <div className="text-[13px] text-text-secondary">
                          {req.reason}
                        </div>
                      )}

                      <div className="mt-0.5 flex flex-wrap items-center gap-2">
                        <Input
                          type="text"
                          className="h-8 min-w-[180px] flex-1 text-[12.5px]"
                          placeholder={copy.notePlaceholder}
                          value={reviewNotes[req.request_id] ?? ""}
                          onChange={(e) =>
                            setReviewNotes((prev) => ({
                              ...prev,
                              [req.request_id]: e.target.value,
                            }))
                          }
                          maxLength={500}
                        />
                        <Button
                          type="button"
                          size="sm"
                          className="h-8"
                          disabled={isBusy}
                          onClick={() => void handleDecision(req, "approve")}
                        >
                          <Check size={13.5} aria-hidden="true" />
                          <span>{isBusy ? copy.working : copy.btnApprove}</span>
                        </Button>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          className="h-8"
                          disabled={isBusy}
                          onClick={() => void handleDecision(req, "decline")}
                        >
                          <XCircle size={13.5} aria-hidden="true" />
                          <span>{copy.btnDecline}</span>
                        </Button>
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </div>

          {/* Approval History (Unified Interactive Leases + Resolved Priority/Walltime, collapsible) */}
          <div className="flex flex-col gap-3 px-5 py-3.5">
            <button
              type="button"
              aria-expanded={historyOpen}
              onClick={() => setHistoryOpen((v) => !v)}
              className="flex w-full cursor-pointer items-center justify-between gap-2 border-0 bg-transparent p-0 text-left"
            >
              <span className="flex items-center gap-2 text-[14.5px] font-[650] text-foreground">
                <History
                  size={14.5}
                  className="text-text-secondary"
                  aria-hidden="true"
                />
                <span>{resolvedDict.adminWorkspaceHistoryTitle}</span>
                <Pill tone="gray" className="tabular-nums">
                  {unifiedHistory.length}
                </Pill>
              </span>
              <ChevronDown
                size={15}
                className={cn(
                  "shrink-0 text-text-tertiary transition-transform duration-150",
                  historyOpen && "rotate-180",
                )}
                aria-hidden="true"
              />
            </button>

            {historyOpen && (
              unifiedHistory.length === 0 ? (
                <p className="m-0 text-[13px] text-text-secondary">
                  {resolvedDict.adminWorkspaceHistoryEmpty}
                </p>
              ) : (
                <div className="flex max-h-[340px] flex-col gap-2.5 overflow-y-auto pr-0.5">
                  {unifiedHistory.map((item) => (
                    <article
                      key={item.key}
                      className="flex flex-col gap-1.5 rounded-[14px] border border-hairline bg-surface-subtle/50 px-4 py-3 opacity-85"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Pill tone={item.kindTone}>{item.kindLabel}</Pill>
                          <Pill tone={item.statusTone}>{item.statusLabel}</Pill>
                          <Pill tone="gray" className="font-mono">
                            {item.nodeId}
                          </Pill>
                          {item.jobId && (
                            <span className="font-mono text-[12.5px] font-[650] text-foreground">
                              #{item.jobId}
                            </span>
                          )}
                          {item.reservationName && (
                            <Pill tone="purple" className="font-mono">
                              {item.reservationName}
                            </Pill>
                          )}
                        </div>
                        <span className="text-[12px] text-text-tertiary tabular-nums">
                          {formatFullDateTime(item.timeIso)}
                        </span>
                      </div>

                      <div className="text-[13px] text-foreground">
                        <strong>{item.actor}</strong> · {item.spec}
                      </div>

                      {item.note && (
                        <div className="text-[12.5px] text-text-secondary">
                          {item.note}
                        </div>
                      )}
                    </article>
                  ))}
                </div>
              )
            )}
          </div>
        </div>

        {/* Bottom 6:6 Split: Collapsible Node Controls | Collapsible Immutable Audit Log */}
        <div className="grid grid-cols-1 divide-y divide-hairline border-t border-hairline lg:grid-cols-12 lg:divide-x lg:divide-y-0">
          {/* Node Controls (default collapsed, matched 440px scroll height when expanded) */}
          <div className="flex flex-col gap-3 px-5 py-3.5 lg:col-span-6">
            <button
              type="button"
              aria-expanded={nodesOpen}
              onClick={() => setNodesOpen((v) => !v)}
              className="flex w-full cursor-pointer items-center justify-between gap-2 border-0 bg-transparent p-0 text-left"
            >
              <span className="flex items-center gap-2 text-[14.5px] font-[650] text-foreground">
                <PauseCircle
                  size={14.5}
                  className="text-text-secondary"
                  aria-hidden="true"
                />
                <span>{resolvedDict.adminWorkspaceNodesTitle}</span>
                <Pill tone="gray" className="tabular-nums">
                  {resolvedDict.adminWorkspaceNodesCount(drainPreviews.length)}
                </Pill>
              </span>
              <ChevronDown
                size={15}
                className={cn(
                  "shrink-0 text-text-tertiary transition-transform duration-150",
                  nodesOpen && "rotate-180",
                )}
                aria-hidden="true"
              />
            </button>

            {nodesOpen && (
              <div className="max-h-[520px] space-y-2.5 overflow-y-auto pr-1 lg:h-[520px]">
                {drainPreviews.map((node) => {
                  const isDraining = node.slurm_state
                    .toLowerCase()
                    .startsWith("drain");
                  const isNodeBusy = busyId === `node:${node.node_id}`;
                  const maintWindows = node.maintenance_windows ?? [];
                  const hasManagedMaint = maintWindows.some(
                    (w) => w.is_labrack_managed,
                  );
                  const drainInputOpen = drainOpenNodeId === node.node_id;
                  const foldJobs = !expandedNodeJobs[node.node_id];
                  const visibleJobs = foldJobs
                    ? node.running_jobs.slice(0, 2)
                    : node.running_jobs;
                  const hiddenJobsCount =
                    node.running_jobs.length - visibleJobs.length;

                  return (
                    <div
                      key={node.node_id}
                      className="flex shrink-0 flex-col gap-2.5 rounded-[12px] border border-hairline bg-surface-subtle/40 px-4 py-3.5"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <strong className="text-[13.5px] text-foreground">
                            {node.display_name}
                          </strong>
                          <Pill tone="gray" size="sm" className="font-mono">
                            {node.node_id}
                          </Pill>
                          <Pill tone={isDraining ? "amber" : "green"} size="sm">
                            {node.slurm_state}
                          </Pill>
                          <Pill tone="blue" size="sm" className="tabular-nums">
                            {copy.runningJobsCount(node.running_jobs.length)}
                          </Pill>
                        </div>
                        <span className="text-[11.5px] text-text-secondary tabular-nums">
                          {node.running_jobs.length > 0
                            ? resolvedDict.adminNodeDrainEtaShort(
                                formatUsageMinutes(node.estimated_drain_minutes),
                              )
                            : resolvedDict.adminNodeIdleShort}
                        </span>
                      </div>

                      {node.drain_reason && (
                        <div className="text-[12px] text-tone-amber">
                          {node.drain_reason}
                        </div>
                      )}

                      {/* Active / upcoming Slurm MAINT windows (left-accent compact rows) */}
                      {maintWindows.length > 0 && (
                        <div className="flex flex-col gap-1.5">
                          {maintWindows.map((win) => {
                            const active = win.state === "ACTIVE";
                            return (
                              <div
                                key={win.reservation_name}
                                className={cn(
                                  "flex items-center justify-between gap-3 rounded-[9px] border border-hairline border-l-[3px] bg-surface px-3 py-2 text-[12px]",
                                  active
                                    ? "border-l-tone-amber-solid"
                                    : win.is_labrack_managed
                                      ? "border-l-tone-purple-solid"
                                      : "border-l-tone-gray",
                                )}
                              >
                                <div className="min-w-0 flex-1">
                                  <div className="flex flex-wrap items-center gap-1.5 tabular-nums">
                                    <span
                                      className={cn(
                                        "font-semibold",
                                        active
                                          ? "text-tone-amber"
                                          : win.is_labrack_managed
                                            ? "text-tone-purple"
                                            : "text-foreground",
                                      )}
                                    >
                                      {active
                                        ? resolvedDict.adminMaintActiveLabel
                                        : resolvedDict.adminMaintUpcomingLabel}
                                    </span>
                                    <span className="font-mono text-text-secondary">
                                      {formatMaintenanceRange(
                                        win.start_time,
                                        win.end_time,
                                      )}
                                    </span>
                                    <span className="text-[11px] text-text-tertiary">
                                      ({formatUsageMinutes(win.duration_minutes)})
                                    </span>
                                  </div>
                                  <div className="mt-0.5 truncate text-[11.5px] text-text-secondary">
                                    {win.reason ?? win.reservation_name}
                                  </div>
                                </div>

                                {win.is_labrack_managed ? (
                                  <Button
                                    type="button"
                                    variant="ghost"
                                    size="sm"
                                    className="h-7 shrink-0 px-2 text-[11.5px] text-tone-red hover:bg-tone-red-soft hover:text-tone-red"
                                    disabled={isNodeBusy}
                                    onClick={() => {
                                      setCancelMaintError(null);
                                      setCancelMaintTarget(win);
                                    }}
                                  >
                                    <Trash2 size={12} aria-hidden="true" />
                                    <span>{resolvedDict.adminMaintCancelBtn}</span>
                                  </Button>
                                ) : (
                                  <SimpleTooltip
                                    content={resolvedDict.adminMaintExternalTip(
                                      win.reservation_name,
                                    )}
                                  >
                                    <span className="inline-flex shrink-0 cursor-help">
                                      <Pill tone="gray" size="sm">
                                        <Lock size={11} aria-hidden="true" />
                                        <span>
                                          {resolvedDict.adminMaintExternalBadge}
                                        </span>
                                      </Pill>
                                    </span>
                                  </SimpleTooltip>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      )}

                      {/* Running jobs (folds >2 jobs under high load so peer nodes stay scannable) */}
                      {node.running_jobs.length > 0 && (
                        <div className="flex flex-col gap-1.5">
                          {visibleJobs.map((job) => (
                            <div
                              key={job.job_id}
                              className="flex flex-wrap items-center justify-between gap-2 rounded-[9px] border border-hairline bg-surface px-3 py-1.5 text-[12px]"
                            >
                              <div className="min-w-0">
                                <span className="font-mono font-semibold text-foreground">
                                  #{job.job_id} · {job.owner.display_name}
                                </span>
                                <span className="ml-1.5 text-text-secondary">
                                  ({job.qos} ·{" "}
                                  {job.gpu_count > 0
                                    ? `${job.gpu_count} GPU`
                                    : resolvedDict.adminUsageCpuOnlySpec(
                                        job.requested_cpus,
                                      )}
                                  )
                                </span>
                                <span className="ml-2 text-text-tertiary tabular-nums">
                                  {formatUsageMinutes(job.elapsed_minutes)} /{" "}
                                  {formatUsageMinutes(job.walltime_limit_minutes)}
                                </span>
                              </div>
                              <Button
                                type="button"
                                variant="secondary"
                                size="sm"
                                className="h-7 px-2.5 text-[11.5px] text-tone-red hover:text-tone-red"
                                onClick={() => {
                                  setTerminateTarget({
                                    nodeId: node.node_id,
                                    job,
                                  });
                                  setTerminateReason("");
                                  setTerminateConfirm(false);
                                }}
                              >
                                <ShieldAlert size={12.5} aria-hidden="true" />
                                <span>{copy.btnEmergencyStop}</span>
                              </Button>
                            </div>
                          ))}

                          {node.running_jobs.length > 2 && (
                            <button
                              type="button"
                              onClick={() =>
                                setExpandedNodeJobs((prev) => ({
                                  ...prev,
                                  [node.node_id]: !prev[node.node_id],
                                }))
                              }
                              className="cursor-pointer self-start border-0 bg-transparent px-1 py-0.5 text-[11.5px] font-medium text-tone-blue hover:opacity-80"
                            >
                              {hiddenJobsCount > 0
                                ? resolvedDict.adminNodeRunningShowMore(
                                    hiddenJobsCount,
                                  )
                                : resolvedDict.adminNodeRunningShowFewer}
                            </button>
                          )}
                        </div>
                      )}

                      {/* Clean 3-button action bar; drain reason input unfolds on demand */}
                      <div className="flex flex-wrap items-center gap-2 pt-0.5">
                        <Button
                          type="button"
                          variant={drainInputOpen ? "default" : "secondary"}
                          size="sm"
                          className="h-8"
                          disabled={isNodeBusy}
                          onClick={() =>
                            setDrainOpenNodeId(
                              drainInputOpen ? null : node.node_id,
                            )
                          }
                        >
                          <PauseCircle size={13.5} aria-hidden="true" />
                          <span>{copy.btnDrain}</span>
                        </Button>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          className="h-8"
                          disabled={isNodeBusy}
                          onClick={() => void handleResume(node.node_id)}
                        >
                          <PlayCircle size={13.5} aria-hidden="true" />
                          <span>{copy.btnResume}</span>
                        </Button>
                        <SimpleTooltip
                          content={
                            hasManagedMaint
                              ? resolvedDict.adminMaintDisabledOnePerNodeTip
                              : resolvedDict.adminMaintScheduleTip
                          }
                        >
                          <span className="inline-flex">
                            <Button
                              type="button"
                              variant="secondary"
                              size="sm"
                              className="h-8"
                              disabled={isNodeBusy || hasManagedMaint}
                              onClick={() => {
                                setScheduleError(null);
                                setScheduleTarget(node);
                              }}
                            >
                              <CalendarClock size={13.5} aria-hidden="true" />
                              <span>{resolvedDict.adminMaintBtn}</span>
                            </Button>
                          </span>
                        </SimpleTooltip>
                      </div>

                      {drainInputOpen && (
                        <div className="flex flex-wrap items-center gap-2 rounded-[10px] border border-hairline bg-surface p-2">
                          <Input
                            type="text"
                            autoFocus
                            className="h-8 min-w-[160px] flex-1 text-[12.5px]"
                            placeholder={copy.drainReasonPlaceholder}
                            value={drainReasons[node.node_id] ?? ""}
                            onChange={(e) =>
                              setDrainReasons((prev) => ({
                                ...prev,
                                [node.node_id]: e.target.value,
                              }))
                            }
                            maxLength={500}
                          />
                          <Button
                            type="button"
                            size="sm"
                            className="h-8"
                            disabled={
                              isNodeBusy ||
                              !(drainReasons[node.node_id] ?? "").trim()
                            }
                            onClick={() => void handleDrain(node.node_id)}
                          >
                            {isNodeBusy
                              ? copy.working
                              : resolvedDict.adminNodeDrainConfirmBtn}
                          </Button>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Immutable Audit Log (default collapsed, matched 440px scroll height when expanded) */}
          <div className="flex flex-col gap-3 px-5 py-3.5 lg:col-span-6">
            <button
              type="button"
              aria-expanded={auditOpen}
              onClick={() => setAuditOpen((v) => !v)}
              className="flex w-full cursor-pointer items-center justify-between gap-2 border-0 bg-transparent p-0 text-left"
            >
              <span className="flex items-center gap-2 text-[14.5px] font-[650] text-foreground">
                <ScrollText
                  size={14.5}
                  className="text-text-secondary"
                  aria-hidden="true"
                />
                <span>{resolvedDict.adminWorkspaceAuditTitle}</span>
                <Pill tone="gray" className="tabular-nums">
                  {auditEntries.length}
                </Pill>
              </span>
              <ChevronDown
                size={15}
                className={cn(
                  "shrink-0 text-text-tertiary transition-transform duration-150",
                  auditOpen && "rotate-180",
                )}
                aria-hidden="true"
              />
            </button>

            {auditOpen && (
              auditEntries.length === 0 ? (
                <div className="flex items-center justify-center py-8 lg:h-[520px]">
                  <EmptyState>{resolvedDict.adminWorkspaceAuditEmpty}</EmptyState>
                </div>
              ) : (
                <div className="max-h-[520px] space-y-2 overflow-y-auto pr-1 lg:h-[520px]">
                  {auditEntries.map((entry) => (
                    <div
                      key={entry.audit_id}
                      className="flex shrink-0 flex-col gap-1 rounded-[12px] border border-hairline bg-surface-subtle/40 px-3.5 py-2.5 text-[12px]"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5">
                          <Pill
                            tone={
                              entry.action === "emergency_termination"
                                ? "red"
                                : entry.action.startsWith("node_maintenance")
                                  ? "purple"
                                  : "gray"
                            }
                            size="sm"
                            className="font-mono"
                          >
                            {entry.action}
                          </Pill>
                          <span className="font-mono text-foreground">
                            {entry.actor_user_id}
                          </span>
                        </div>
                        <span className="text-text-tertiary tabular-nums">
                          {formatFullDateTime(entry.created_at)}
                        </span>
                      </div>
                      <div className="font-mono text-[12px] text-foreground">
                        {entry.node_id
                          ? `${entry.node_id} · ${entry.target_id}`
                          : entry.target_id}
                      </div>
                      <div className="text-text-secondary">
                        {entry.reason ?? "—"}
                      </div>
                    </div>
                  ))}
                </div>
              )
            )}
          </div>
        </div>

        {/* Users & Online Onboarding */}
        <AdminUsersCard
          users={adminUsers}
          nodes={drainPreviews}
          language={lang}
          onUsersChanged={() => {
            void loadWorkspace();
            onChanged?.();
          }}
        />
      </section>

      {/* Schedule Maintenance (MAINT) Modal */}
      <ScheduleMaintenanceModal
        node={scheduleTarget}
        dict={resolvedDict}
        submitting={scheduleSubmitting}
        serverError={scheduleError}
        workingLabel={copy.working}
        cancelLabel={copy.cancel}
        onClose={() => {
          setScheduleTarget(null);
          setScheduleError(null);
        }}
        onSubmit={(nodeId, payload) =>
          void handleScheduleMaintenance(nodeId, payload)
        }
      />

      {/* Cancel Maintenance Confirmation Modal */}
      <CancelMaintenanceDialog
        windowItem={cancelMaintTarget}
        dict={resolvedDict}
        submitting={cancelMaintSubmitting}
        serverError={cancelMaintError}
        workingLabel={copy.working}
        onClose={() => {
          setCancelMaintTarget(null);
          setCancelMaintError(null);
        }}
        onConfirm={(win) => void handleCancelMaintenance(win)}
      />

      {/* Emergency Termination Confirmation Modal */}
      <Dialog
        open={Boolean(terminateTarget)}
        onOpenChange={(open) => !open && setTerminateTarget(null)}
      >
        <DialogContent
          showCloseButton={false}
          className="gap-0 overflow-hidden p-0"
        >
          {terminateTarget && (
            <>
              <DialogHeader className="flex flex-row items-center justify-between gap-3 border-b border-hairline px-6 py-5 text-left">
                <div className="flex items-center gap-[9px]">
                  <ShieldAlert
                    size={17}
                    className="text-tone-red"
                    aria-hidden="true"
                  />
                  <DialogTitle className="text-[18px] font-[650] tracking-[-0.02em]">
                    {copy.terminateTitle}
                  </DialogTitle>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="icon"
                  onClick={() => setTerminateTarget(null)}
                  aria-label={copy.cancel}
                  title={copy.cancel}
                >
                  <X size={16} />
                </Button>
              </DialogHeader>

              <div className="flex flex-col gap-4 px-6 py-5">
                <div className="rounded-[10px] bg-tone-red-soft px-3.5 py-3 text-[13px] leading-relaxed text-tone-red">
                  {copy.terminateWarning(
                    terminateTarget.nodeId,
                    terminateTarget.job.job_id,
                    terminateTarget.job.owner.display_name,
                  )}
                </div>

                <label className="flex flex-col gap-1.5">
                  <span className="text-[12.5px] font-semibold text-text-secondary">
                    {copy.terminateReasonLabel}
                  </span>
                  <Input
                    type="text"
                    maxLength={500}
                    value={terminateReason}
                    onChange={(e) => setTerminateReason(e.target.value)}
                    placeholder={copy.terminateReasonPlaceholder}
                  />
                </label>

                <label className="flex cursor-pointer items-center gap-[9px] text-[13px] text-foreground">
                  <input
                    type="checkbox"
                    checked={terminateConfirm}
                    onChange={(e) => setTerminateConfirm(e.target.checked)}
                  />
                  <span>{copy.terminateConfirmLabel}</span>
                </label>
              </div>

              <DialogFooter className="flex flex-row items-center justify-end gap-2 border-t border-hairline px-6 py-4">
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() => setTerminateTarget(null)}
                >
                  {copy.cancel}
                </Button>
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  disabled={
                    terminating || !terminateConfirm || !terminateReason.trim()
                  }
                  onClick={() => void handleEmergencyTerminate()}
                >
                  <ShieldAlert size={14} aria-hidden="true" />
                  <span>
                    {terminating ? copy.working : copy.terminateSubmit}
                  </span>
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}

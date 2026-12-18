import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  Clock,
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
  declineAdminRequest,
  drainNode,
  emergencyTerminateJob,
  fetchAdminInbox,
  fetchAuditLog,
  releaseReservation,
  resumeNode,
  type AdminDrainPreview,
  type AdminInboxResponse,
  type AdminRequestView,
  type AuditLogEntryView,
} from "@/api/adminClient";
import { PairingCard } from "@/components/PairingCard";
import { LeasePanel } from "@/components/LeasePanel";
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
import type { Dictionary } from "@/i18n/dictionary";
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
  title: string;
  subtitle: string;
  restrictedMsg: string;
  refresh: string;
  loading: string;
  inboxTitle: string;
  pendingCount: (n: number) => string;
  emptyInbox: string;
  notePlaceholder: string;
  btnApprove: string;
  btnDecline: string;
  working: string;
  drainSectionTitle: string;
  runningJobsCount: (n: number) => string;
  drainReady: string;
  drainEta: (mins: number) => string;
  drainReasonPlaceholder: string;
  btnDrain: string;
  btnResume: string;
  activeResLabel: string;
  upcomingResLabel: string;
  btnReleaseEarly: string;
  btnConfirmRelease: string;
  btnKeep: string;
  releaseConfirmPrompt: (
    resName: string,
    nodeId: string,
    isActive: boolean,
  ) => string;
  btnEmergencyStop: string;
  terminateTitle: string;
  terminateWarning: (nodeId: string, jobId: string, ownerName: string) => string;
  terminateReasonLabel: string;
  terminateReasonPlaceholder: string;
  terminateConfirmLabel: string;
  terminateSubmit: string;
  cancel: string;
  auditTitle: string;
  auditEmpty: string;
  colTime: string;
  colActor: string;
  colAction: string;
  colTarget: string;
  colReason: string;
  kindLabels: Record<AdminRequestView["kind"], string>;
  statusLabels: Record<AdminRequestView["status"], string>;
}

const COPY_EN: LocalCopy = {
  title: "Admin Workspace",
  subtitle:
    "Review priority & Exclusive Reservation requests with live Drain Previews, gently drain nodes without killing jobs, and audit emergency actions.",
  restrictedMsg:
    "Administrator allowlist privileges are required to access this workspace.",
  refresh: "Refresh",
  loading: "Loading admin workspace…",
  inboxTitle: "Other approval requests",
  pendingCount: (n) => `${n} pending`,
  emptyInbox: "No priority, walltime, or Exclusive Reservation requests yet.",
  notePlaceholder: "Optional review note…",
  btnApprove: "Approve",
  btnDecline: "Decline",
  working: "Working…",
  drainSectionTitle: "Live Drain Preview & Node Controls",
  runningJobsCount: (n) => (n === 1 ? "1 running job" : `${n} running jobs`),
  drainReady: "Clear now (0m drain)",
  drainEta: (mins) => `Est. drain window ~${mins}m`,
  drainReasonPlaceholder: "Maintenance or drain reason (required)…",
  btnDrain: "Gentle Drain",
  btnResume: "Resume Node",
  activeResLabel: "Active Reservations",
  upcomingResLabel: "Upcoming Scheduled Reservations",
  btnReleaseEarly: "Release Early",
  btnConfirmRelease: "Confirm Release",
  btnKeep: "Keep",
  releaseConfirmPrompt: (resName, nodeId, isActive) =>
    isActive
      ? `Release active reservation ${resName} on ${nodeId} early? Unused GPUs return to the shared pool immediately.`
      : `Release scheduled reservation ${resName} on ${nodeId} early?`,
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
  auditTitle: "Immutable Audit Log",
  auditEmpty: "No audit events recorded yet.",
  colTime: "Time",
  colActor: "Actor",
  colAction: "Action",
  colTarget: "Node / Target",
  colReason: "Reason",
  kindLabels: {
    priority: "Priority QOS",
    walltime: "Extended Walltime",
    reservation: "Exclusive Reservation",
  },
  statusLabels: {
    pending: "Pending",
    approved: "Approved",
    declined: "Declined",
    cancelled: "Cancelled",
  },
};

const COPY_ZH: LocalCopy = {
  title: "管理员工作台",
  subtitle:
    "结合实时节点排空预览审批高优与独占预留申请，温和排水不强杀运行任务，并全程留存不可变审计日志。",
  restrictedMsg: "仅管理员白名单成员可访问此工作台。",
  refresh: "刷新",
  loading: "正在加载管理员工作台…",
  inboxTitle: "其他审批申请",
  pendingCount: (n) => `${n} 条待审批`,
  emptyInbox: "暂无高优、延长时长或独占预留申请。",
  notePlaceholder: "可选审批备注…",
  btnApprove: "批准",
  btnDecline: "拒绝",
  working: "处理中…",
  drainSectionTitle: "实时节点排水预览与控制",
  runningJobsCount: (n) => `${n} 个运行中任务`,
  drainReady: "当前空闲（预计 0 分钟排空）",
  drainEta: (mins) => `预计排空窗口约 ${mins} 分钟`,
  drainReasonPlaceholder: "填写维护或排水原因（必填）…",
  btnDrain: "温和排水",
  btnResume: "恢复调度",
  activeResLabel: "当前生效的独占预留",
  upcomingResLabel: "已排程的未来独占预留",
  btnReleaseEarly: "提前释放",
  btnConfirmRelease: "确认释放",
  btnKeep: "保留",
  releaseConfirmPrompt: (resName, nodeId, isActive) =>
    isActive
      ? `确认提前释放 ${nodeId} 上生效中的预留 ${resName}？未占用的 GPU 将立即回归共享池。`
      : `确认提前释放 ${nodeId} 上已排程的预留 ${resName}？`,
  btnEmergencyStop: "紧急终止",
  terminateTitle: "确认紧急终止任务",
  terminateWarning: (nodeId, jobId, ownerName) =>
    `此操作将立即终止 ${nodeId} 上的任务 #${jobId}（${ownerName}），写入不可变审计日志，并向任务归属人发送一对一私信通知。`,
  terminateReasonLabel: "必填终止原因",
  terminateReasonPlaceholder: "例如：硬件 ECC 报错或主机内存异常耗尽",
  terminateConfirmLabel: "我确认立即终止该任务并向归属人发送一对一通知。",
  terminateSubmit: "确认终止",
  cancel: "取消",
  auditTitle: "不可变审计日志",
  auditEmpty: "暂无审计记录。",
  colTime: "时间",
  colActor: "操作人",
  colAction: "动作",
  colTarget: "节点 / 目标",
  colReason: "原因",
  kindLabels: {
    priority: "高优 QOS",
    walltime: "延长时长",
    reservation: "独占预留",
  },
  statusLabels: {
    pending: "待审批",
    approved: "已批准",
    declined: "已拒绝",
    cancelled: "已取消",
  },
};

function formatDateTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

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

export function AdminPage({
  dict,
  isAuthenticated = false,
  isAdmin = false,
  language,
  onChanged,
}: AdminPageProps) {
  const lang: "en" | "zh" =
    language ?? (dict?.navAdmin === "管理员" ? "zh" : "en");
  const copy = useMemo(() => (lang === "zh" ? COPY_ZH : COPY_EN), [lang]);

  const [requests, setRequests] = useState<AdminRequestView[]>([]);
  const [inbox, setInbox] = useState<AdminInboxResponse | null>(null);
  const pendingCount = inbox?.pending_count ?? 0;
  const generation = useRef(0);
  const [drainPreviews, setDrainPreviews] = useState<AdminDrainPreview[]>([]);
  const [auditEntries, setAuditEntries] = useState<AuditLogEntryView[]>([]);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [reviewNotes, setReviewNotes] = useState<Record<string, string>>({});
  const [drainReasons, setDrainReasons] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [confirmReleaseKey, setConfirmReleaseKey] = useState<string | null>(null);

  const [terminateTarget, setTerminateTarget] = useState<{
    nodeId: string;
    job: PublicJobView;
  } | null>(null);
  const [terminateReason, setTerminateReason] = useState<string>("");
  const [terminateConfirm, setTerminateConfirm] = useState<boolean>(false);
  const [terminating, setTerminating] = useState<boolean>(false);

  const loadWorkspace = useCallback(
    async (signal?: AbortSignal) => {
      if (!isAuthenticated || !isAdmin) return;
      const version = ++generation.current;
      setLoading(true);
      setError(null);
      try {
        const [inboxRes, auditRes] = await Promise.all([
          fetchAdminInbox(signal),
          fetchAuditLog(100, signal),
        ]);
        if (signal?.aborted || version !== generation.current) return;
        setRequests(inboxRes.requests);
        setInbox(inboxRes);
        setDrainPreviews(inboxRes.drain_previews);
        setAuditEntries(auditRes.entries);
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
      setInbox(null);
      return;
    }
    const controller = new AbortController();
    void loadWorkspace(controller.signal);
    return () => controller.abort();
  }, [isAuthenticated, isAdmin, loadWorkspace]);

  useEffect(() => {
    if (!isAuthenticated || !isAdmin || loading || busyId || terminating) return;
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
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [isAuthenticated, isAdmin, loading, busyId, terminating]);

  const previewByNode = useMemo(() => {
    const map = new Map<string, AdminDrainPreview>();
    for (const p of drainPreviews) {
      map.set(p.node_id, p);
    }
    return map;
  }, [drainPreviews]);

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

  const handleReleaseRes = async (nodeId: string, reservationName: string) => {
    const key = `res:${nodeId}:${reservationName}`;
    setBusyId(key);
    setError(null);
    setNotice(null);
    try {
      await releaseReservation(nodeId, reservationName);
      setNotice(`Released ${reservationName} on ${nodeId}`);
      await loadWorkspace();
      onChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Release failed");
    } finally {
      setBusyId(null);
      setConfirmReleaseKey((prev) => (prev === key ? null : prev));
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
          aria-label={copy.title}
        >
          <div className="flex items-center gap-2">
            <ShieldCheck size={16} aria-hidden="true" />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {copy.title}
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
        aria-label={copy.title}
      >
        <div className="flex items-center gap-2">
          <ShieldCheck size={16} aria-hidden="true" />
          <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
            {copy.title}
          </h2>
        </div>
        <EmptyState>
          <span className="max-w-[540px]">{copy.restrictedMsg}</span>
        </EmptyState>
      </section>
    );
  }

  return (
    <>
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
        aria-label={copy.title}
      >
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div>
            <div className="flex items-center gap-2">
              <ShieldCheck size={17} className="text-tone-blue" aria-hidden="true" />
              <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
                {copy.title}
              </h2>
              <Pill
                tone={pendingCount > 0 ? "amber" : "gray"}
                className="tabular-nums"
              >
                {copy.pendingCount(pendingCount)}
              </Pill>
            </div>
            <p className="mt-1 mb-0 text-[12.5px] text-text-secondary">
              {copy.subtitle}
            </p>
          </div>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={loading}
            onClick={() => void loadWorkspace()}
          >
            <RefreshCw size={13} />
            <span>{copy.refresh}</span>
          </Button>
        </div>

        {error && (
          <div role="alert" className="flex items-center gap-2 text-[13px] text-tone-red">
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
      </section>

      {dict && <LeasePanel dict={dict} review reviews={inbox?.lease_reviews} onChanged={() => {
        void loadWorkspace();
        onChanged?.();
      }} />}
      <details open className="min-w-0 rounded-[var(--radius-lg)] border border-hairline bg-surface p-4">
        <summary className="cursor-pointer text-[15px] font-semibold">
          {lang === "zh" ? "近期交互式租约审批记录" : "Recent interactive lease reviews"}
        </summary>
        {inbox && !inbox.lease_review_history?.length && (
          <p className="text-[13px] text-text-secondary">{lang === "zh" ? "暂无已处理的租约申请" : "No resolved lease requests yet"}</p>
        )}
        {inbox?.lease_review_history?.map((row) => (
          <div key={row.review_id} className="mt-3 flex flex-wrap items-center gap-2 text-[13px] tabular-nums">
            <Pill tone={row.outcome === "approve" ? "green" : "gray"}>
              {row.outcome === "approve" ? copy.statusLabels.approved : row.outcome === "deny"
                ? copy.statusLabels.declined : lang === "zh" ? "已关闭" : "Closed"}
            </Pill>
            <strong className="break-all">{row.owner_id} · {row.node_id}</strong>
            <span>{row.review_kind === "extension" && (lang === "zh" ? "续期 · " : "Extension · ")}
              {row.gpu_count ? `${row.gpu_count} GPU` : `${row.cpus ?? ""} CPU`} · {row.minutes} min
            </span>
            <span className="text-text-secondary">{formatDateTime(row.requested_at)}</span>
          </div>
        ))}
      </details>

      {/* Approval Inbox */}
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
        aria-label={copy.inboxTitle}
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Clock size={16} aria-hidden="true" />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {copy.inboxTitle}
            </h2>
          </div>
          <Pill tone="gray" className="tabular-nums">
            {requests.length}
          </Pill>
        </div>

        {loading && requests.length === 0 ? (
          <EmptyState>{copy.loading}</EmptyState>
        ) : requests.length === 0 ? (
          <EmptyState>{copy.emptyInbox}</EmptyState>
        ) : (
          <div className="flex flex-col gap-3">
            {requests.map((req) => {
              const isPending = req.status === "pending";
              const isBusy = busyId === req.request_id;
              const nodePreview = previewByNode.get(req.node_id);

              return (
                <article
                  key={req.request_id}
                  className={cn(
                    "flex flex-col gap-2.5 rounded-[var(--radius-lg)] border border-hairline px-[18px] py-4",
                    isPending ? "bg-surface" : "bg-surface-subtle opacity-75",
                  )}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <Pill tone={req.kind === "reservation" ? "purple" : "blue"}>
                        {copy.kindLabels[req.kind] ?? req.kind}
                      </Pill>
                      <Pill tone={statusPillTone(req.status)}>
                        {copy.statusLabels[req.status] ?? req.status}
                      </Pill>
                      <Pill tone="gray" className="font-mono">
                        {req.node_id}
                      </Pill>
                      {req.job_id && (
                        <span className="font-mono font-[650] text-foreground">
                          #{req.job_id}
                        </span>
                      )}
                      {req.created_reservation_name && (
                        <Pill tone="purple" className="font-mono">
                          {req.created_reservation_name}
                        </Pill>
                      )}
                    </div>
                    <span className="text-[12px] text-text-tertiary tabular-nums">
                      {formatDateTime(req.created_at)}
                    </span>
                  </div>

                  <div className="text-[13.5px] text-foreground">
                    <strong>
                      {req.requester_display_name ?? req.requester_user_id}
                    </strong>{" "}
                    ·{" "}
                    {req.kind === "reservation" ? (
                      <span>
                        {req.whole_node
                          ? `Whole node (${req.gpu_count} GPU)`
                          : `${req.gpu_count ?? 1} GPU`}{" "}
                        · {req.duration_hours ?? 0}h ·{" "}
                        {req.collaborators.join(", ")}
                        {req.start_time
                          ? ` · starts ${formatDateTime(req.start_time)}`
                          : ""}
                      </span>
                    ) : (
                      <span>
                        {req.kind === "priority" && "QOS → priority"}
                        {req.requested_walltime_minutes != null && (
                          <>
                            {req.kind === "priority" && " · "}
                            {lang === "zh" ? "总时限" : "TimeLimit"} → {req.requested_walltime_minutes}m
                          </>
                        )}
                        {req.kind === "walltime" && req.requested_walltime_minutes == null && "—"}
                      </span>
                    )}
                  </div>

                  <div className="text-[13px] text-text-secondary">
                    {req.reason}
                  </div>

                  {nodePreview && isPending && (
                    <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-[10px] bg-surface-subtle px-3 py-[9px] text-[12px] text-text-secondary">
                      <span>
                        Drain preview ({nodePreview.node_id}):{" "}
                        <strong className="text-foreground">
                          {copy.runningJobsCount(
                            nodePreview.running_jobs.length,
                          )}
                        </strong>{" "}
                        ·{" "}
                        {nodePreview.running_jobs.length > 0
                          ? copy.drainEta(nodePreview.estimated_drain_minutes)
                          : copy.drainReady}
                      </span>
                      <span className="font-mono">
                        state: {nodePreview.slurm_state}
                      </span>
                    </div>
                  )}

                  {isPending ? (
                    <div className="flex flex-wrap items-center gap-2">
                      <Input
                        type="text"
                        className="min-w-[180px] flex-1"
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
                        disabled={isBusy}
                        onClick={() => void handleDecision(req, "approve")}
                      >
                        <Check size={14} />
                        <span>
                          {isBusy ? copy.working : copy.btnApprove}
                        </span>
                      </Button>
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled={isBusy}
                        onClick={() => void handleDecision(req, "decline")}
                      >
                        <XCircle size={14} />
                        <span>{copy.btnDecline}</span>
                      </Button>
                    </div>
                  ) : (
                    req.review_note && (
                      <div className="text-[12px] text-text-tertiary">
                        {req.reviewed_by}: {req.review_note}
                      </div>
                    )
                  )}
                </article>
              );
            })}
          </div>
        )}
      </section>

      {/* Node Drain Preview & Controls */}
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
        aria-label={copy.drainSectionTitle}
      >
        <div className="flex items-center gap-2">
          <PauseCircle size={16} aria-hidden="true" />
          <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
            {copy.drainSectionTitle}
          </h2>
        </div>

        <div className="flex flex-col gap-3.5">
          {drainPreviews.map((node) => {
            const isDraining = node.slurm_state
              .toLowerCase()
              .startsWith("drain");
            const isNodeBusy = busyId === `node:${node.node_id}`;

            return (
              <div
                key={node.node_id}
                className="flex flex-col gap-3 rounded-[var(--radius-lg)] border border-hairline bg-surface-subtle px-[18px] py-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="text-[14.5px] text-foreground">
                      {node.display_name}
                    </strong>
                    <Pill tone="gray" className="font-mono">
                      {node.node_id}
                    </Pill>
                    <Pill tone={isDraining ? "amber" : "green"}>
                      {node.slurm_state}
                    </Pill>
                    <Pill tone="blue" className="tabular-nums">
                      {copy.runningJobsCount(node.running_jobs.length)}
                    </Pill>
                  </div>
                  <span className="text-[12.5px] text-text-secondary tabular-nums">
                    {node.running_jobs.length > 0
                      ? `${copy.drainEta(node.estimated_drain_minutes)} (${formatDateTime(node.estimated_drain_finish_at)})`
                      : copy.drainReady}
                  </span>
                </div>

                {node.drain_reason && (
                  <div className="text-[12.5px] text-tone-amber">
                    {node.drain_reason}
                  </div>
                )}

                {node.running_jobs.length > 0 && (
                  <div className="flex flex-col gap-2">
                    {node.running_jobs.map((job) => (
                      <div
                        key={job.job_id}
                        className="flex items-center justify-between gap-3 rounded-[var(--radius-md)] border border-hairline bg-surface px-3.5 py-2.5"
                      >
                        <div className="min-w-0">
                          <div className="font-mono font-semibold text-foreground">
                            #{job.job_id} · {job.owner.display_name} ({job.qos}{" "}
                            · {job.gpu_count} GPU)
                          </div>
                          <div className="text-[12px] text-text-tertiary tabular-nums">
                            {job.elapsed_minutes}m /{" "}
                            {job.walltime_limit_minutes}m
                            {job.remaining_minutes !== null
                              ? ` · ${job.remaining_minutes}m left`
                              : ""}
                          </div>
                        </div>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          className="text-tone-red hover:text-tone-red"
                          onClick={() => {
                            setTerminateTarget({ nodeId: node.node_id, job });
                            setTerminateReason("");
                            setTerminateConfirm(false);
                          }}
                        >
                          <ShieldAlert size={13} />
                          <span>{copy.btnEmergencyStop}</span>
                        </Button>
                      </div>
                    ))}
                  </div>
                )}

                {(node.active_reservations.length > 0 ||
                  node.upcoming_reservations.length > 0) && (
                  <div className="flex flex-col gap-2">
                    {[
                      ...node.active_reservations.map((r) => ({
                        res: r,
                        label: copy.activeResLabel,
                        isActive: true,
                      })),
                      ...node.upcoming_reservations.map((r) => ({
                        res: r,
                        label: copy.upcomingResLabel,
                        isActive: false,
                      })),
                    ].map(({ res, label, isActive }) => {
                      const resKey = `res:${node.node_id}:${res.reservation_name}`;
                      const resBusy = busyId === resKey;
                      const isConfirming = confirmReleaseKey === resKey;
                      return (
                        <div
                          key={res.reservation_name}
                          className="flex flex-col gap-2 rounded-[var(--radius-md)] border border-hairline bg-surface px-3.5 py-2.5"
                        >
                          <div className="flex items-center justify-between gap-3">
                            <div className="min-w-0">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <Pill tone="purple" className="font-mono">
                                  {res.reservation_name}
                                </Pill>
                                <span className="text-[12px] text-text-secondary">
                                  {label} ·{" "}
                                  {res.whole_node
                                    ? `Whole node (${res.gpu_count} GPU)`
                                    : `GPUs [${res.gpu_indices.join(", ")}]`}
                                </span>
                              </div>
                              <div className="text-[11.5px] text-text-tertiary tabular-nums">
                                {res.owners.map((o) => o.display_name).join(", ")}{" "}
                                · {formatDateTime(res.start_time)} →{" "}
                                {formatDateTime(res.end_time)}
                              </div>
                            </div>
                            {!isConfirming && (
                              <Button
                                type="button"
                                variant="secondary"
                                size="sm"
                                disabled={resBusy}
                                onClick={() => setConfirmReleaseKey(resKey)}
                              >
                                <Trash2 size={13} />
                                <span>{copy.btnReleaseEarly}</span>
                              </Button>
                            )}
                          </div>
                          {isConfirming && (
                            <div
                              className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-tone-red-solid/30 bg-tone-red-soft px-3 py-2 text-[12.5px]"
                              role="alert"
                            >
                              <span className="min-w-0 flex-1 text-tone-red">
                                {copy.releaseConfirmPrompt(
                                  res.reservation_name,
                                  node.node_id,
                                  isActive,
                                )}
                              </span>
                              <div className="flex items-center gap-1.5">
                                <Button
                                  type="button"
                                  variant="secondary"
                                  size="sm"
                                  disabled={resBusy}
                                  onClick={() => setConfirmReleaseKey(null)}
                                >
                                  {copy.btnKeep}
                                </Button>
                                <Button
                                  type="button"
                                  variant="secondary"
                                  size="sm"
                                  className="border-tone-red-solid/40 text-tone-red hover:border-tone-red-solid/70 hover:text-tone-red"
                                  disabled={resBusy}
                                  onClick={() =>
                                    void handleReleaseRes(
                                      node.node_id,
                                      res.reservation_name,
                                    )
                                  }
                                >
                                  <Trash2 size={13} />
                                  <span>
                                    {resBusy
                                      ? copy.working
                                      : copy.btnConfirmRelease}
                                  </span>
                                </Button>
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-2">
                  <Input
                    type="text"
                    className="min-w-[200px] flex-1"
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
                    variant="secondary"
                    size="sm"
                    disabled={isNodeBusy}
                    onClick={() => void handleDrain(node.node_id)}
                  >
                    <PauseCircle size={14} />
                    <span>{copy.btnDrain}</span>
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    disabled={isNodeBusy}
                    onClick={() => void handleResume(node.node_id)}
                  >
                    <PlayCircle size={14} />
                    <span>{copy.btnResume}</span>
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      </section>

      {/* Immutable Audit Log */}
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
        aria-label={copy.auditTitle}
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <ScrollText size={16} aria-hidden="true" />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {copy.auditTitle}
            </h2>
          </div>
          <Pill tone="gray" className="tabular-nums">
            {auditEntries.length}
          </Pill>
        </div>

        {auditEntries.length === 0 ? (
          <EmptyState>{copy.auditEmpty}</EmptyState>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-[12.5px]">
              <thead>
                <tr className="border-b border-hairline text-left text-text-tertiary">
                  <th className="px-2.5 py-2 font-semibold">{copy.colTime}</th>
                  <th className="px-2.5 py-2 font-semibold">{copy.colActor}</th>
                  <th className="px-2.5 py-2 font-semibold">{copy.colAction}</th>
                  <th className="px-2.5 py-2 font-semibold">{copy.colTarget}</th>
                  <th className="px-2.5 py-2 font-semibold">{copy.colReason}</th>
                </tr>
              </thead>
              <tbody>
                {auditEntries.map((entry) => (
                  <tr key={entry.audit_id} className="border-b border-hairline">
                    <td className="px-2.5 py-[9px] whitespace-nowrap text-text-secondary tabular-nums">
                      {formatDateTime(entry.created_at)}
                    </td>
                    <td className="px-2.5 py-[9px] font-mono text-foreground">
                      {entry.actor_user_id}
                    </td>
                    <td className="px-2.5 py-[9px]">
                      <Pill
                        tone={
                          entry.action === "emergency_termination"
                            ? "red"
                            : "gray"
                        }
                        className="font-mono"
                      >
                        {entry.action}
                      </Pill>
                    </td>
                    <td className="px-2.5 py-[9px] font-mono text-foreground">
                      {entry.node_id
                        ? `${entry.node_id} · ${entry.target_id}`
                        : entry.target_id}
                    </td>
                    <td className="px-2.5 py-[9px] text-text-secondary">
                      {entry.reason ?? "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Emergency Termination Confirmation Modal */}
      <Dialog
        open={Boolean(terminateTarget)}
        onOpenChange={(open) => !open && setTerminateTarget(null)}
      >
        <DialogContent showCloseButton={false} className="gap-0 overflow-hidden p-0">
          {terminateTarget && (
            <>
              <DialogHeader className="flex flex-row items-center justify-between gap-3 border-b border-hairline px-6 py-5 text-left">
                <div className="flex items-center gap-[9px]">
                  <ShieldAlert size={17} className="text-tone-red" aria-hidden="true" />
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
                  <ShieldAlert size={14} />
                  <span>
                    {terminating ? copy.working : copy.terminateSubmit}
                  </span>
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}

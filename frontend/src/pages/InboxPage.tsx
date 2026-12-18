import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {
  Bell,
  Check,
  CheckCheck,
  Clock,
  ExternalLink,
  Inbox,
  PauseCircle,
  RefreshCw,
  ShieldCheck,
  ThumbsDown,
  ThumbsUp,
  Trash2,
  XCircle,
} from "lucide-react";
import {
  dismissInboxMessage,
  executeInboxAction,
  fetchInbox,
  fetchNotificationPrefs,
  InboxApiError,
  markInboxRead,
  snoozeInboxMessage,
  updateNotificationPrefs,
  type InboxMessageView,
  type NotificationCategory,
  type NotificationChannel,
  type NotificationPrefsView,
} from "@/api/inboxClient";
import {
  fetchSwaps,
  type SwapRequestView,
  type SwapStatus,
  respondToSwap,
  type AffectedOwnJob,
  type SwapDecision,
} from "@/api/swapsClient";
import { PairingCard } from "@/components/PairingCard";
import { SwapHandoverModal } from "@/components/SwapHandoverModal";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Pill, type PillTone } from "@/components/ui/pill";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import { formatMinutes } from "@/utils/format";

import { LeasePanel } from "@/components/LeasePanel";
import { leaseCopy, leaseEventTitle } from "@/i18n/leases";

export interface InboxPageProps {
  dict: Dictionary;
  isAuthenticated?: boolean;
  authenticated?: boolean;
  user?: {
    user_id: string;
    display_name: string;
    is_mapped?: boolean;
  } | null;
  pairingCode?: string;
  pairingStatus?: string;
  pairingError?: string | null;
  onPairWithCode?: (code: string) => void;
  onNavigate?: (path: string) => void;
  onChanged?: () => void;
  language?: "en" | "zh";
}

interface LocalCopy {
  history: string;
  dismissed: string;
  swaps: string;
  sent: string;
  received: string;
  progress: string;
  waiting: string;
  agreed: string;
  swapStates: Record<SwapStatus, string>;
  unreadBadge: (n: number) => string;
  allCaughtUp: string;
  refresh: string;
  loadingInbox: string;
  emptyInbox: string;
  actedBadge: string;
  actedAtPrefix: string;
  unreadLabel: string;
  phase1Badge: string;
  phase2Badge: string;
  abortedBadge: string;
  handoverCompleteBadge: string;
  affectedOwnJobsLabel: string;
  phase1AgreedLabel: string;
  expiresLabel: string;
  runningPos0Label: string;
  remainingLabel: (mins: number) => string;
  btnCancelJob: string;
  btnSnooze: string;
  btnReleaseEarly: string;
  btnMarkRead: string;
  btnDismiss: string;
  btnOpenLink: string;
  working: string;
  prefsTitle: string;
  prefsSubtitle: string;
  prefsChannelsLabel: string;
  channelInbox: string;
  channelWecom: string;
  channelWxpusher: string;
  channelEmail: string;
  labelWecomId: string;
  placeholderWecomId: string;
  labelWxpusherUid: string;
  placeholderWxpusherUid: string;
  labelEmail: string;
  placeholderEmail: string;
  prefsSave: string;
  prefsSaving: string;
  prefsSaved: string;
  categories: Record<NotificationCategory, string>;
}

const COPY_EN: LocalCopy = {
  history: "Include dismissed",
  dismissed: "Dismissed",
  swaps: "My swap requests",
  sent: "Sent",
  received: "Received",
  progress: "Consent progress",
  waiting: "Waiting for running owner",
  agreed: "agreed",
  swapStates: { pending: "Pending", applied: "Applied", declined: "Declined", expired: "Expired", aborted: "Aborted" },
  unreadBadge: (n) => `${n} unread`,
  allCaughtUp: "All caught up",
  refresh: "Refresh",
  loadingInbox: "Loading private notifications…",
  emptyInbox:
    "No active 1-to-1 notifications right now. Idle check-ins, walltime reminders, swap requests, and reservation nudges will appear here.",
  actedBadge: "Done",
  actedAtPrefix: "Completed",
  unreadLabel: "Unread",
  phase1Badge: "Phase 1 of 2",
  phase2Badge: "Phase 2 · Running Handover",
  abortedBadge: "Aborted",
  handoverCompleteBadge: "Handover Complete",
  affectedOwnJobsLabel: "Your affected job(s)",
  phase1AgreedLabel: "Queued peers ahead agreed",
  expiresLabel: "Expires",
  runningPos0Label: "Running #0",
  remainingLabel: (mins) => `${formatMinutes(mins)} left`,
  btnCancelJob: "Cancel Job",
  btnSnooze: "Snooze 2h",
  btnReleaseEarly: "Release Early",
  btnMarkRead: "Mark Read",
  btnDismiss: "Dismiss",
  btnOpenLink: "View",
  working: "Working…",
  prefsTitle: "1-to-1 Notification Channels",
  prefsSubtitle:
    "Choose where private alerts are delivered. Group-chat @ mentions and broadcast targets are strictly disallowed.",
  prefsChannelsLabel: "Enabled channels",
  channelInbox: "Web & CLI Inbox",
  channelWecom: "WeCom (Personal)",
  channelWxpusher: "WxPusher (UID)",
  channelEmail: "Personal Email",
  labelWecomId: "WeCom Personal UserID",
  placeholderWecomId: "e.g. alice_lab (never @all)",
  labelWxpusherUid: "WxPusher Personal UID",
  placeholderWxpusherUid: "UID_...",
  labelEmail: "Personal Email",
  placeholderEmail: "researcher@example.edu",
  prefsSave: "Save Preferences",
  prefsSaving: "Saving…",
  prefsSaved: "Preferences saved",
  categories: {
    walltime_warning: "Walltime",
    idle_nudge: "Check-in",
    unused_reservation: "Reservation",
    externally_occupied: "Unmanaged GPU",
    swap_request: "Swap Request",
    swap_update: "Swap Update",
    admin_request: "Admin Request",
    admin_decision: "Admin Decision",
    emergency_termination: "Emergency Stop",
  },
};

const COPY_ZH: LocalCopy = {
  history: "显示已忽略的通知",
  dismissed: "已忽略",
  swaps: "我的换位请求",
  sent: "已发出",
  received: "已收到",
  progress: "同意进度",
  waiting: "等待运行方确认",
  agreed: "已同意",
  swapStates: { pending: "等待中", applied: "已生效", declined: "已拒绝", expired: "已过期", aborted: "已中止" },
  unreadBadge: (n) => `${n} 条未读`,
  allCaughtUp: "已全部处理",
  refresh: "刷新",
  loadingInbox: "正在加载一对一私信…",
  emptyInbox:
    "暂无待处理的一对一通知。温柔低算力提示、到期提醒、换位协商与独占预留通知会显示在这里。",
  actedBadge: "已处理",
  actedAtPrefix: "完成于",
  unreadLabel: "未读",
  phase1Badge: "第 1 / 2 阶段",
  phase2Badge: "第 2 阶段 · 运行中交接",
  abortedBadge: "已安全中止",
  handoverCompleteBadge: "交接完成",
  affectedOwnJobsLabel: "受影响的本人任务",
  phase1AgreedLabel: "前方排队同学已全员同意",
  expiresLabel: "截止",
  runningPos0Label: "运行中 #0",
  remainingLabel: (mins) => `剩余 ${formatMinutes(mins)}`,
  btnCancelJob: "取消任务",
  btnSnooze: "稍后提醒 2h",
  btnReleaseEarly: "提前释放",
  btnMarkRead: "标为已读",
  btnDismiss: "忽略",
  btnOpenLink: "查看",
  working: "处理中…",
  prefsTitle: "一对一通知渠道设置",
  prefsSubtitle:
    "选择个人私信接收方式。系统严格禁止公开群 @ 提醒或群发广播。",
  prefsChannelsLabel: "已启用渠道",
  channelInbox: "网页与 CLI 信箱",
  channelWecom: "企业微信（个人）",
  channelWxpusher: "WxPusher（个人 UID）",
  channelEmail: "个人邮箱",
  labelWecomId: "企业微信个人 UserID",
  placeholderWecomId: "例如 alice_lab（禁止 @all）",
  labelWxpusherUid: "WxPusher 个人 UID",
  placeholderWxpusherUid: "UID_...",
  labelEmail: "个人邮箱地址",
  placeholderEmail: "researcher@example.edu",
  prefsSave: "保存设置",
  prefsSaving: "保存中…",
  prefsSaved: "已保存通知偏好",
  categories: {
    walltime_warning: "时长提醒",
    idle_nudge: "温柔提醒",
    unused_reservation: "预留闲置",
    externally_occupied: "外部占用",
    swap_request: "换位请求",
    swap_update: "换位进度",
    admin_request: "审批申请",
    admin_decision: "审批结果",
    emergency_termination: "紧急终止",
  },
};

function categoryPillTone(
  category: NotificationCategory,
  acted: boolean,
): PillTone {
  if (acted) return "gray";
  switch (category) {
    case "idle_nudge":
    case "walltime_warning":
      return "amber";
    case "unused_reservation":
      return "purple";
    case "externally_occupied":
    case "emergency_termination":
      return "red";
    case "swap_request":
    case "swap_update":
    case "admin_request":
    case "admin_decision":
      return "blue";
    default:
      return "gray";
  }
}

function formatTimestamp(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function parseAffectedOwnJobs(raw: unknown): AffectedOwnJob[] {
  if (!Array.isArray(raw)) return [];
  const items: AffectedOwnJob[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== "object") continue;
    const rec = entry as Record<string, unknown>;
    if (
      typeof rec.job_id === "string" &&
      typeof rec.current_position === "number" &&
      typeof rec.projected_position === "number"
    ) {
      items.push({
        job_id: rec.job_id,
        current_position: rec.current_position,
        projected_position: rec.projected_position,
      });
    }
  }
  return items;
}

function parsePhase1OwnerNames(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const names: string[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== "object") continue;
    const rec = entry as Record<string, unknown>;
    if (typeof rec.display_name === "string" && rec.display_name.trim()) {
      names.push(rec.display_name.trim());
    }
  }
  return names;
}

function swapTone(status: SwapStatus) {
  switch (status) {
    case "applied": return "green";
    case "declined": return "gray";
    case "aborted": return "red";
    case "expired": return "amber";
    default: return "blue";
  }
}

export function InboxPage(props: InboxPageProps) {
  return <PrivateInbox key={props.user?.user_id ?? "guest"} {...props} />;
}

function PrivateInbox({
  dict,
  isAuthenticated,
  authenticated,
  user,
  onNavigate,
  onChanged,
  language,
}: InboxPageProps) {
  const authed = Boolean(isAuthenticated ?? authenticated ?? false);
  const lang: "en" | "zh" =
    language ?? (dict.navInbox === "信箱" ? "zh" : "en");
  const copy = useMemo(() => (lang === "zh" ? COPY_ZH : COPY_EN), [lang]);

  const [history, setHistory] = useState(false);
  const [swaps, setSwaps] = useState<SwapRequestView[]>([]);
  const [swapError, setSwapError] = useState<string | null>(null);
  const request = useRef<AbortController | null>(null);
  const [messages, setMessages] = useState<InboxMessageView[]>([]);
  const [unreadCount, setUnreadCount] = useState<number>(0);
  const [loadingInbox, setLoadingInbox] = useState<boolean>(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const [inboxError, setInboxError] = useState<string | null>(null);
  const [busyMessageId, setBusyMessageId] = useState<string | null>(null);
  const [handoverSwapId, setHandoverSwapId] = useState<string | null>(null);

  const [prefs, setPrefs] = useState<NotificationPrefsView | null>(null);
  const [enabledChannels, setEnabledChannels] = useState<NotificationChannel[]>(
    ["inbox"],
  );
  const [wecomUserId, setWecomUserId] = useState<string>("");
  const [wxpusherUid, setWxpusherUid] = useState<string>("");
  const [email, setEmail] = useState<string>("");
  const [savingPrefs, setSavingPrefs] = useState<boolean>(false);
  const [prefsError, setPrefsError] = useState<string | null>(null);
  const [prefsSavedNotice, setPrefsSavedNotice] = useState<boolean>(false);

  useEffect(() => {
    if (!authed) return;
    const controller = new AbortController();
    fetchNotificationPrefs(controller.signal).then((next) => {
      if (controller.signal.aborted) return;
      setPrefs(next);
      setEnabledChannels(next.enabled_channels);
      setWecomUserId(next.wecom_user_id ?? "");
      setWxpusherUid(next.wxpusher_uid ?? "");
      setEmail(next.email ?? "");
    }).catch((err) => {
      if (!controller.signal.aborted) setPrefsError(err.message);
    });
    return () => controller.abort();
  }, [authed]);

  const refreshInboxQuietly = useCallback(async (manual = false) => {
    if (!authed) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    if (manual) {
      setLoadingInbox(true);
      setInboxError(null);
    }
    await Promise.all([
      fetchInbox(history, signal).then((next) => {
        if (signal.aborted) return;
        setRefreshError(null);
        setMessages(next.messages);
        setUnreadCount(next.unread_count);
      }).catch((err) => {
        if (signal.aborted) return;
        if (err instanceof InboxApiError && [401, 403].includes(err.status)) {
          setMessages([]);
          setUnreadCount(0);
          setSwaps([]);
        }
        setRefreshError(err.message);
      }),
      fetchSwaps(signal).then((next) => {
        if (signal.aborted) return;
        setSwaps(next.swaps);
        setSwapError(null);
      }).catch((err) => {
        if (signal.aborted) return;
        setSwaps([]);
        setSwapError(err.message);
      }),
    ]);
    if (!signal.aborted) {
      request.current = null;
      setLoadingInbox(false);
    }
  }, [authed, history]);

  useEffect(() => {
    void refreshInboxQuietly(true);
    return () => request.current?.abort();
  }, [refreshInboxQuietly]);

  useEffect(() => {
    if (!authed || busyMessageId || handoverSwapId) return;
    const poll = () => {
      if (!document.hidden && !request.current) void refreshInboxQuietly();
    };
    const timer = window.setInterval(poll, 10000);
    document.addEventListener("visibilitychange", poll);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  }, [authed, busyMessageId, handoverSwapId, refreshInboxQuietly]);

  const startMutation = (id: string) => {
    request.current?.abort();
    request.current = null;
    setLoadingInbox(false);
    setBusyMessageId(id);
    setInboxError(null);
  };

  const applyUpdatedCard = (updated: InboxMessageView) => {
    const previous = messages.find((row) => row.message_id === updated.message_id);
    if (previous?.status === "unread" && updated.status !== "unread") {
      setUnreadCount((count) => Math.max(0, count - 1));
    }
    onChanged?.();
    setMessages((prev) => {
      const next =
        updated.status === "dismissed" && !history
          ? prev.filter((m) => m.message_id !== updated.message_id)
          : prev.map((m) =>
              m.message_id === updated.message_id ? updated : m,
            );
      return next;
    });
  };

  const handleMarkRead = async (messageId: string) => {
    startMutation(messageId);
    try {
      const updated = await markInboxRead(messageId);
      applyUpdatedCard(updated);
    } catch (err) {
      setInboxError(err instanceof Error ? err.message : "Failed to mark read");
    } finally {
      setBusyMessageId(null);
    }
  };

  const handleSnooze = async (messageId: string) => {
    startMutation(messageId);
    try {
      const updated = await snoozeInboxMessage(messageId);
      applyUpdatedCard(updated);
    } catch (err) {
      setInboxError(err instanceof Error ? err.message : "Failed to snooze");
    } finally {
      setBusyMessageId(null);
    }
  };

  const handleDismiss = async (messageId: string) => {
    startMutation(messageId);
    try {
      const updated = await dismissInboxMessage(messageId);
      applyUpdatedCard(updated);
    } catch (err) {
      setInboxError(err instanceof Error ? err.message : "Failed to dismiss");
    } finally {
      setBusyMessageId(null);
    }
  };

  const handleAction = async (messageId: string, action: string) => {
    startMutation(messageId);
    try {
      const updated = await executeInboxAction(messageId, action);
      applyUpdatedCard(updated);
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
    startMutation(messageId);
    try {
      await respondToSwap(swapId, decision);
      await refreshInboxQuietly();
      onChanged?.();
    } catch (err) {
      setInboxError(
        err instanceof Error ? err.message : "Failed to respond to swap",
      );
      await refreshInboxQuietly();
    } finally {
      setBusyMessageId(null);
    }
  };

  const toggleChannel = (channel: NotificationChannel) => {
    setPrefsSavedNotice(false);
    setEnabledChannels((prev) =>
      prev.includes(channel)
        ? prev.filter((ch) => ch !== channel)
        : [...prev, channel],
    );
  };

  const handleSavePrefs = async (e: FormEvent) => {
    e.preventDefault();
    setSavingPrefs(true);
    setPrefsError(null);
    setPrefsSavedNotice(false);
    try {
      const updated = await updateNotificationPrefs({
        inbox_enabled: enabledChannels.includes("inbox"),
        enabled_channels: enabledChannels,
        wecom_user_id: wecomUserId.trim() || null,
        wxpusher_uid: wxpusherUid.trim() || null,
        email: email.trim() || null,
      });
      setPrefs(updated);
      setEnabledChannels(updated.enabled_channels);
      setWecomUserId(updated.wecom_user_id ?? "");
      setWxpusherUid(updated.wxpusher_uid ?? "");
      setEmail(updated.email ?? "");
      setPrefsSavedNotice(true);
    } catch (err) {
      setPrefsError(
        err instanceof Error ? err.message : "Failed to update preferences",
      );
    } finally {
      setSavingPrefs(false);
    }
  };

  if (!authed) {
    return (
      <>
        <PairingCard dict={dict} note={dict.inboxPrivacyNote} />

        <section
          className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
          aria-label={dict.inboxSectionTitle}
        >
          <div className="flex items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Inbox size={16} aria-hidden="true" />
              <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
                {dict.inboxSectionTitle}
              </h2>
            </div>
            <Pill tone="green">
              <ShieldCheck size={12} aria-hidden="true" />
              <span>1-to-1</span>
            </Pill>
          </div>

          <EmptyState>
            <span className="max-w-[540px]">{dict.inboxEmptyLocked}</span>
          </EmptyState>
        </section>
      </>
    );
  }

  return (
    <>
      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)] max-[640px]:p-4"
        aria-label={dict.inboxSectionTitle}
      >
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <Inbox size={16} aria-hidden="true" />
            <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
              {dict.inboxSectionTitle}
            </h2>
            <Pill
              tone={unreadCount > 0 ? "blue" : "gray"}
              className="tabular-nums"
            >
              {unreadCount > 0 ? copy.unreadBadge(unreadCount) : copy.allCaughtUp}
            </Pill>
            <Pill tone="green">
              <ShieldCheck size={12} aria-hidden="true" />
              <span>1-to-1</span>
            </Pill>
          </div>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={loadingInbox || Boolean(busyMessageId)}
            onClick={() => void refreshInboxQuietly(true)}
          >
            <RefreshCw size={13} />
            <span>{copy.refresh}</span>
          </Button>
        </div>

        <label className="flex items-center gap-2 text-[13px] text-text-secondary">
          <input type="checkbox" checked={history} disabled={Boolean(busyMessageId)}
            onChange={(event) => setHistory(event.target.checked)} />
          {copy.history}
        </label>
        {(swaps.length > 0 || swapError) && (
          <details open className="min-w-0 rounded-[var(--radius-md)] border border-hairline p-3">
            <summary className="cursor-pointer text-[14px] font-semibold">{copy.swaps} · {swaps.length}</summary>
            {swapError && <p role="alert" className="text-tone-red">{swapError}</p>}
            <div className="max-h-72 overflow-y-auto">
              {swaps.map((swap) => {
                const votes = Object.values(swap.phase1_consents ?? swap.consents);
                const agreed = votes.filter((vote) => vote === "agree").length;
                return (
                  <div key={swap.swap_id} className="mt-3 flex flex-wrap items-center gap-2 text-[13px] tabular-nums">
                    <Pill tone={swapTone(swap.status)}>{copy.swapStates[swap.status]}</Pill>
                    <strong>{swap.requester_user_id === user?.user_id ? copy.sent : copy.received}</strong>
                    <span>{swap.node_id} · #{swap.requester_job_id} → #{swap.target_job_id}</span>
                    {votes.length > 0 && <span>{agreed}/{votes.length} {copy.agreed}</span>}
                    {swap.kind === "running_handover" && swap.status === "pending" && (
                      <span>{swap.stage === "running_owner" ? `${copy.phase2Badge} · ${copy.waiting}` : copy.phase1Badge}</span>
                    )}
                    <span className="text-text-secondary">{formatTimestamp(swap.resolved_at ?? swap.phase2_started_at ?? swap.created_at)}</span>
                  </div>
                );
              })}
            </div>
          </details>
        )}

        {(inboxError || refreshError) && (
          <div
            role="alert"
            className="rounded-[10px] bg-tone-red-soft px-3 py-2 text-[13px] text-tone-red"
          >
            {inboxError ?? refreshError}
          </div>
        )}

        {loadingInbox && messages.length === 0 ? (
          <EmptyState>{copy.loadingInbox}</EmptyState>
        ) : messages.length === 0 ? (
          <EmptyState>
            <span className="max-w-[540px]">{copy.emptyInbox}</span>
          </EmptyState>
        ) : (
          <div className="flex flex-col gap-3">
            {messages.map((msg) => {
              const dismissed = msg.status === "dismissed";
              const isActed = msg.status === "acted" || dismissed;
              const outcome = msg.action_type === "swap_applied" ? "applied"
                : msg.action_type === "swap_declined" ? "declined"
                : msg.action_type === "swap_expired" ? "expired" : null;
              const isUnread = msg.status === "unread";
              const isBusy = Boolean(busyMessageId);
              const payload = msg.action_payload ?? {};
              const leaseId = typeof payload.lease_id === "string" ? payload.lease_id : null;
              const eventData = payload.data;
              const leaseActions = eventData && typeof eventData === "object" && "actions" in eventData ? eventData.actions : null;
              const canReleaseLease = leaseId && Array.isArray(leaseActions) && leaseActions.includes("release");
              const reviewLease = leaseId && payload.type === "lease.review_requested";
              const review = reviewLease ? eventData as {
                owner_id?: string; reason?: string; review_kind?: string;
                requested?: { gpu_count: number; cpus?: number; total_minutes?: number; duration_minutes: number };
              } : null;
              const terms = review?.requested;
              const leaseTitle = leaseId ? leaseEventTitle(dict, payload.type) : null;
              const remaining = eventData && typeof eventData === "object" && "remaining_minutes" in eventData
                && typeof eventData.remaining_minutes === "number" ? eventData.remaining_minutes : null;
              const availableActions = Array.isArray(payload.available_actions)
                ? (payload.available_actions as string[])
                : [];
              const canCancelJob =
                msg.action_type === "cancel_job" ||
                availableActions.includes("cancel_job");
              const canSnooze = !leaseId && (
                msg.category === "idle_nudge" || availableActions.includes("snooze_idle")
              );
              const canReleaseRes =
                msg.action_type === "release_reservation" ||
                availableActions.includes("release_reservation");

              const swapId =
                typeof payload.swap_id === "string" ? payload.swap_id : null;
              const isSwapRespond =
                msg.action_type === "swap_respond" && Boolean(swapId);
              const isSwapHandover =
                msg.action_type === "swap_handover" && Boolean(swapId);
              const isSwapAborted = msg.action_type === "swap_aborted";
              const isHandoverComplete =
                msg.action_type === "yield_requeue_handover";
              const swapKind =
                typeof payload.kind === "string" ? payload.kind : null;
              const targetIsRunning =
                Boolean(payload.target_is_running) || isSwapHandover;

              const reqGpus =
                typeof payload.requester_gpu_count === "number"
                  ? payload.requester_gpu_count
                  : null;
              const tgtGpus =
                typeof payload.target_gpu_count === "number"
                  ? payload.target_gpu_count
                  : null;
              const reqWall =
                typeof payload.requester_walltime_minutes === "number"
                  ? payload.requester_walltime_minutes
                  : null;
              const tgtWall =
                typeof payload.target_walltime_minutes === "number"
                  ? payload.target_walltime_minutes
                  : null;
              const tgtRemaining =
                typeof payload.target_remaining_minutes === "number"
                  ? payload.target_remaining_minutes
                  : null;
              const reqJobId =
                typeof payload.requester_job_id === "string"
                  ? payload.requester_job_id
                  : null;
              const tgtJobId =
                typeof payload.target_job_id === "string"
                  ? payload.target_job_id
                  : null;
              const reqDisplayName =
                typeof payload.requester_display_name === "string"
                  ? payload.requester_display_name
                  : null;
              const swapReasonChip =
                typeof payload.reason_chip === "string"
                  ? payload.reason_chip
                  : null;
              const swapNote =
                typeof payload.note === "string" ? payload.note : null;
              const expiresAt =
                typeof payload.expires_at === "string"
                  ? payload.expires_at
                  : null;
              const affectedOwnJobs = parseAffectedOwnJobs(
                payload.affected_own_jobs,
              );
              const phase1OwnerNames = parsePhase1OwnerNames(
                payload.phase1_owners,
              );

              const showSwapCompare =
                (isSwapRespond || isSwapHandover) &&
                (reqGpus !== null || tgtGpus !== null);

              return (
                <article
                  key={msg.message_id}
                  className={cn(
                    "flex flex-col gap-2.5 rounded-[var(--radius-lg)] border border-hairline px-[18px] py-4 transition-all duration-150",
                    isActed
                      ? "bg-surface-subtle"
                      : "bg-surface",
                  )}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {isUnread && (
                        <span
                          aria-label={copy.unreadLabel}
                          className="size-2 shrink-0 rounded-full bg-tone-blue-solid"
                        />
                      )}
                      <Pill tone={categoryPillTone(msg.category, isActed)}>
                        {copy.categories[msg.category] ?? msg.category}
                      </Pill>
                      {isSwapRespond &&
                        swapKind === "running_handover" &&
                        !isActed && (
                          <Pill tone="amber">{copy.phase1Badge}</Pill>
                        )}
                      {isSwapHandover && !isActed && (
                        <Pill tone="purple">{copy.phase2Badge}</Pill>
                      )}
                      {outcome && <Pill tone={swapTone(outcome)}>{copy.swapStates[outcome]}</Pill>}
                      {msg.action_type === "swap_progress" && <Pill tone="blue">{copy.progress}</Pill>}
                      {msg.action_type === "swap_phase2_started" && <Pill tone="blue">{copy.phase2Badge}</Pill>}
                      {isSwapAborted && (
                        <Pill tone="red">{copy.abortedBadge}</Pill>
                      )}
                      {isHandoverComplete && (
                        <Pill tone="green">{copy.handoverCompleteBadge}</Pill>
                      )}
                      {isActed && (
                        <Pill tone="gray">
                          <CheckCheck size={12} aria-hidden="true" />
                          <span>{dismissed ? copy.dismissed : copy.actedBadge}</span>
                        </Pill>
                      )}
                    </div>
                    <span className="text-[12px] text-text-tertiary tabular-nums">
                      {isActed && msg.acted_at
                        ? `${copy.actedAtPrefix} ${formatTimestamp(msg.acted_at)}`
                        : formatTimestamp(msg.created_at)}
                    </span>
                  </div>

                  <div>
                    <h3 className="m-0 text-[14.5px] font-[650] text-foreground">
                      {leaseTitle ?? msg.title}
                    </h3>
                    <p className="mt-1 mb-0 text-[13px] leading-[1.5] text-text-secondary">
                      {leaseTitle && typeof payload.node_id === "string"
                        ? `${payload.node_id}${remaining === null ? "" : ` · ${remaining} min`}`
                        : msg.action_type === "swap_progress"
                          ? `${payload.agreed}/${payload.total} ${copy.agreed}`
                          : msg.action_type === "swap_phase2_started" ? copy.waiting : msg.body}
                    </p>
                  </div>

                  {terms && (
                    <div className="break-words text-[13px] text-text-secondary">
                      {review?.owner_id && `${review.owner_id} · `}{review?.review_kind === "extension" && (lang === "zh" ? "续期 · " : "Extension · ")}
                      {terms.gpu_count ? `${terms.gpu_count} GPU` : `${terms.cpus ?? ""} CPU`}
                      {terms.gpu_count > 0 && terms.cpus && ` · ${terms.cpus} CPU`} · {terms.total_minutes ?? terms.duration_minutes} min
                      {review?.reason && <p className="mt-1 mb-0">{review.reason}</p>}
                    </div>
                  )}
                  {showSwapCompare && (
                    <div className="grid grid-cols-2 gap-3 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle p-3 text-[12.5px] tabular-nums max-[640px]:grid-cols-1">
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
                          {dict.swapComparisonRequester}
                        </span>
                        <div className="font-semibold text-foreground">
                          {reqJobId ? `#${reqJobId}` : ""}
                          {reqDisplayName ? ` · ${reqDisplayName}` : ""}
                          {reqGpus !== null ? ` · ${reqGpus} GPU` : ""}
                          {reqWall !== null ? ` · ${formatMinutes(reqWall)}` : ""}
                        </div>
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
                          {dict.swapComparisonYours}
                        </span>
                        <div className="font-semibold text-foreground">
                          {tgtJobId ? `#${tgtJobId}` : ""}
                          {targetIsRunning ? ` · ${copy.runningPos0Label}` : ""}
                          {tgtGpus !== null ? ` · ${tgtGpus} GPU` : ""}
                          {tgtRemaining !== null
                            ? ` · ${copy.remainingLabel(tgtRemaining)}`
                            : tgtWall !== null
                              ? ` · ${formatMinutes(tgtWall)}`
                              : ""}
                        </div>
                      </div>

                      {affectedOwnJobs.length > 0 && (
                        <div className="col-span-2 flex flex-wrap items-center gap-1.5 border-t border-hairline pt-2 max-[640px]:col-span-1">
                          <span className="text-[11.5px] font-semibold text-text-secondary">
                            {copy.affectedOwnJobsLabel}:
                          </span>
                          {affectedOwnJobs.map((item) => (
                            <Pill
                              key={item.job_id}
                              tone="amber"
                              className="font-mono tabular-nums"
                            >
                              #{item.job_id} (#{item.current_position} → #
                              {item.projected_position})
                            </Pill>
                          ))}
                        </div>
                      )}

                      {isSwapHandover && phase1OwnerNames.length > 0 && (
                        <div className="col-span-2 flex flex-wrap items-center gap-1.5 border-t border-hairline pt-2 text-[12px] text-text-secondary max-[640px]:col-span-1">
                          <Check size={13} className="text-tone-green" />
                          <span>
                            {copy.phase1AgreedLabel}:{" "}
                            <strong className="font-semibold text-foreground">
                              {phase1OwnerNames.join(", ")}
                            </strong>
                          </span>
                        </div>
                      )}

                      {(swapReasonChip || swapNote || expiresAt) && (
                        <div className="col-span-2 flex flex-wrap items-center justify-between gap-2 border-t border-hairline pt-2 max-[640px]:col-span-1">
                          <div className="flex flex-wrap items-center gap-2">
                            {swapReasonChip && (
                              <Pill tone="blue">{swapReasonChip}</Pill>
                            )}
                            {swapNote && (
                              <span className="text-[12px] text-text-secondary">
                                {dict.swapComparisonNote}: {swapNote}
                              </span>
                            )}
                          </div>
                          {expiresAt && !isActed && (
                            <span className="inline-flex items-center gap-1 text-[11.5px] text-text-tertiary">
                              <Clock size={12} aria-hidden="true" />
                              <span>
                                {copy.expiresLabel} {formatTimestamp(expiresAt)}
                              </span>
                            </span>
                          )}
                        </div>
                      )}
                    </div>
                  )}

                  {!isActed && canReleaseLease && <LeasePanel dict={dict} ownerId={user?.user_id} leaseId={leaseId} onChanged={onChanged} />}
                  {reviewLease && !isActed && Array.isArray(leaseActions) && leaseActions.includes("decisions") && onNavigate && <Button type="button" size="sm" variant="secondary" onClick={() => onNavigate("/admin")}>{leaseCopy(dict).reviews}</Button>}

                  {/* Primary 1-to-1 decision actions (2 equal columns on <= 640px mobile) */}
                  {!dismissed && <div className="flex flex-wrap items-center gap-2 pt-0.5">
                    {isSwapRespond && swapId && (
                      <div className="flex flex-wrap items-center gap-2 max-[640px]:grid max-[640px]:w-full max-[640px]:grid-cols-2">
                        <Button
                          type="button"
                          size="sm"
                          disabled={isActed || isBusy}
                          onClick={() =>
                            void handleSwapRespond(
                              msg.message_id,
                              swapId,
                              "agree",
                            )
                          }
                        >
                          <ThumbsUp size={13} />
                          <span>{isBusy ? copy.working : dict.swapAgree}</span>
                        </Button>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={isActed || isBusy}
                          onClick={() =>
                            void handleSwapRespond(
                              msg.message_id,
                              swapId,
                              "not_now",
                            )
                          }
                        >
                          <ThumbsDown size={13} />
                          <span>{dict.swapNotNow}</span>
                        </Button>
                      </div>
                    )}

                    {isSwapHandover && swapId && (
                      <div className="flex flex-wrap items-center gap-2 max-[640px]:grid max-[640px]:w-full max-[640px]:grid-cols-2">
                        <Button
                          type="button"
                          size="sm"
                          disabled={isActed || isBusy}
                          onClick={() => setHandoverSwapId(swapId)}
                        >
                          <PauseCircle size={13} />
                          <span>{dict.actionYieldRequeue}</span>
                        </Button>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          disabled={isActed || isBusy}
                          onClick={() =>
                            void handleSwapRespond(
                              msg.message_id,
                              swapId,
                              "not_now",
                            )
                          }
                        >
                          <ThumbsDown size={13} />
                          <span>{dict.swapNotNow}</span>
                        </Button>
                      </div>
                    )}

                    {canCancelJob && (
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled={isActed || isBusy}
                        onClick={() =>
                          void handleAction(msg.message_id, "cancel_job")
                        }
                      >
                        <XCircle size={13} />
                        <span>{isBusy ? copy.working : copy.btnCancelJob}</span>
                      </Button>
                    )}

                    {canSnooze && (
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled={isActed || isBusy}
                        onClick={() => void handleSnooze(msg.message_id)}
                      >
                        <Clock size={13} />
                        <span>{copy.btnSnooze}</span>
                      </Button>
                    )}

                    {canReleaseRes && (
                      <Button
                        type="button"
                        size="sm"
                        disabled={isActed || isBusy}
                        onClick={() =>
                          void handleAction(
                            msg.message_id,
                            "release_reservation",
                          )
                        }
                      >
                        <Check size={13} />
                        <span>
                          {isBusy ? copy.working : copy.btnReleaseEarly}
                        </span>
                      </Button>
                    )}

                    {isUnread && (
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled={isBusy}
                        onClick={() => void handleMarkRead(msg.message_id)}
                      >
                        <Check size={13} />
                        <span>{copy.btnMarkRead}</span>
                      </Button>
                    )}

                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={isBusy}
                      onClick={() => void handleDismiss(msg.message_id)}
                    >
                      <Trash2 size={13} />
                      <span>{copy.btnDismiss}</span>
                    </Button>

                    {msg.deep_link && !(isActed && msg.category === "admin_request") && (
                      <Button
                        asChild
                        variant="secondary"
                        size="sm"
                        className="ml-auto max-[640px]:ml-0"
                      >
                        <a
                          href={msg.deep_link}
                          onClick={(e) => {
                            if (onNavigate && msg.deep_link?.startsWith("/")) {
                              e.preventDefault();
                              onNavigate(msg.deep_link);
                            }
                          }}
                        >
                          <ExternalLink size={13} />
                          <span>{copy.btnOpenLink}</span>
                        </a>
                      </Button>
                    )}
                  </div>}
                </article>
              );
            })}
          </div>
        )}
      </section>

      <section
        className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)] max-[640px]:p-4"
        aria-label={copy.prefsTitle}
      >
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <div className="flex items-center gap-2">
              <Bell size={16} aria-hidden="true" />
              <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em] text-foreground">
                {copy.prefsTitle}
              </h2>
            </div>
            <p className="mt-1 mb-0 text-[12.5px] text-text-secondary">
              {copy.prefsSubtitle}
            </p>
          </div>
          {prefs && (
            <Pill tone="gray" className="font-mono text-[11.5px]">
              {prefs.user_id}
            </Pill>
          )}
        </div>

        <form
          onSubmit={(e) => void handleSavePrefs(e)}
          className="flex flex-col gap-3.5"
        >
          <div className="flex flex-col gap-1.5">
            <span className="text-[12px] font-semibold text-text-secondary">
              {copy.prefsChannelsLabel}
            </span>
            <div className="flex flex-wrap gap-2">
              {(
                [
                  ["inbox", copy.channelInbox],
                  ["wecom", copy.channelWecom],
                  ["wxpusher", copy.channelWxpusher],
                  ["email", copy.channelEmail],
                ] as const
              ).map(([channelKey, label]) => {
                const active = enabledChannels.includes(channelKey);
                return (
                  <button
                    key={channelKey}
                    type="button"
                    aria-pressed={active}
                    className={cn(
                      "inline-flex items-center gap-2 rounded-full border px-3.5 py-[7px] text-[13px] font-medium transition-all duration-150",
                      active
                        ? "border-transparent bg-tone-green-soft text-tone-green"
                        : "border-hairline bg-surface text-text-secondary hover:border-strong hover:text-foreground",
                    )}
                    onClick={() => toggleChannel(channelKey)}
                  >
                    <span
                      className={cn(
                        "size-2 rounded-full",
                        active ? "bg-tone-green-solid" : "bg-text-tertiary",
                      )}
                      aria-hidden="true"
                    />
                    <span>{label}</span>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="grid grid-cols-[repeat(auto-fit,minmax(220px,1fr))] gap-3">
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-text-secondary">
                {copy.labelWecomId}
              </span>
              <Input
                type="text"
                placeholder={copy.placeholderWecomId}
                value={wecomUserId}
                onChange={(e) => {
                  setWecomUserId(e.target.value);
                  setPrefsSavedNotice(false);
                }}
                maxLength={128}
              />
            </label>

            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-text-secondary">
                {copy.labelWxpusherUid}
              </span>
              <Input
                type="text"
                placeholder={copy.placeholderWxpusherUid}
                value={wxpusherUid}
                onChange={(e) => {
                  setWxpusherUid(e.target.value);
                  setPrefsSavedNotice(false);
                }}
                maxLength={128}
              />
            </label>

            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] font-semibold text-text-secondary">
                {copy.labelEmail}
              </span>
              <Input
                type="email"
                placeholder={copy.placeholderEmail}
                value={email}
                onChange={(e) => {
                  setEmail(e.target.value);
                  setPrefsSavedNotice(false);
                }}
                maxLength={254}
              />
            </label>
          </div>

          {prefsError && (
            <div
              role="alert"
              className="rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12.5px] text-tone-red"
            >
              {prefsError}
            </div>
          )}

          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" disabled={savingPrefs}>
              <Check size={14} />
              <span>{savingPrefs ? copy.prefsSaving : copy.prefsSave}</span>
            </Button>

            {prefsSavedNotice && (
              <Pill tone="green">
                <Check size={12} aria-hidden="true" />
                <span>{copy.prefsSaved}</span>
              </Pill>
            )}
          </div>
        </form>
      </section>

      {/* Dropdown-free Phase 2 Running-Job Handover Modal */}
      <SwapHandoverModal
        swapId={handoverSwapId}
        dict={dict}
        language={lang}
        onClose={() => setHandoverSwapId(null)}
        onCompleted={() => {
          void refreshInboxQuietly();
          onChanged?.();
        }}
      />
    </>
  );
}

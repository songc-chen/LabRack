/**
 * Self-contained API client and TypeScript contracts for 1-to-1 Inbox & Notification Prefs (#06).
 * Kept decoupled from types/api.ts until Wave 2 integration wiring (M4b).
 */

export type NotificationChannel = "inbox" | "wecom" | "wxpusher" | "email";
export type NotificationStatus = "unread" | "read" | "acted" | "dismissed";
export type NotificationCategory =
  | "walltime_warning"
  | "idle_nudge"
  | "unused_reservation"
  | "externally_occupied"
  | "swap_request"
  | "swap_update"
  | "admin_request"
  | "admin_decision"
  | "emergency_termination";

export interface InboxMessageView {
  message_id: string;
  recipient_user_id: string;
  channel: NotificationChannel;
  category: NotificationCategory;
  title: string;
  body: string;
  deep_link: string | null;
  action_type: string | null;
  action_payload: Record<string, unknown>;
  status: NotificationStatus;
  created_at: string;
  acted_at: string | null;
}

export interface InboxListResponse {
  messages: InboxMessageView[];
  unread_count: number;
}

export interface InboxMutationResponse extends InboxMessageView {
  ok: boolean;
  snoozed_until: string | null;
  action_executed: string | null;
}

export interface NotificationPrefsView {
  user_id: string;
  inbox_enabled: boolean;
  wecom_user_id: string | null;
  wxpusher_uid: string | null;
  email: string | null;
  enabled_channels: NotificationChannel[];
  updated_at: string;
}

export interface NotificationPrefsUpdateRequest {
  inbox_enabled?: boolean;
  wecom_user_id?: string | null;
  wxpusher_uid?: string | null;
  email?: string | null;
  enabled_channels?: NotificationChannel[];
}

export class InboxApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

const API_BASE = "/api/v1";

async function requestInboxJson<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(path, {
    ...init,
    credentials: "include",
    headers,
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const body = (await response.json()) as { detail?: string };
      if (body.detail) detail = body.detail;
    } catch {
      // Ignore non-JSON error bodies.
    }
    throw new InboxApiError(response.status, detail);
  }
  return (await response.json()) as T;
}

export function fetchInbox(
  includeDismissed = false,
  signal?: AbortSignal,
): Promise<InboxListResponse> {
  const query = includeDismissed ? "?include_dismissed=true" : "";
  return requestInboxJson<InboxListResponse>(`${API_BASE}/inbox${query}`, {
    signal,
  });
}

export function markInboxRead(
  messageId: string,
): Promise<InboxMutationResponse> {
  return requestInboxJson<InboxMutationResponse>(
    `${API_BASE}/inbox/${encodeURIComponent(messageId)}/read`,
    { method: "POST" },
  );
}

export function snoozeInboxMessage(
  messageId: string,
  minutes?: number,
): Promise<InboxMutationResponse> {
  return requestInboxJson<InboxMutationResponse>(
    `${API_BASE}/inbox/${encodeURIComponent(messageId)}/snooze`,
    {
      method: "POST",
      body: JSON.stringify(minutes !== undefined ? { minutes } : {}),
    },
  );
}

export function dismissInboxMessage(
  messageId: string,
): Promise<InboxMutationResponse> {
  return requestInboxJson<InboxMutationResponse>(
    `${API_BASE}/inbox/${encodeURIComponent(messageId)}/dismiss`,
    { method: "POST" },
  );
}

export function executeInboxAction(
  messageId: string,
  action?: string,
  reason?: string,
): Promise<InboxMutationResponse> {
  return requestInboxJson<InboxMutationResponse>(
    `${API_BASE}/inbox/${encodeURIComponent(messageId)}/action`,
    {
      method: "POST",
      body: JSON.stringify({
        ...(action ? { action } : {}),
        ...(reason ? { reason } : {}),
        confirm: true,
      }),
    },
  );
}

export function fetchNotificationPrefs(
  signal?: AbortSignal,
): Promise<NotificationPrefsView> {
  return requestInboxJson<NotificationPrefsView>(
    `${API_BASE}/me/notifications`,
    { signal },
  );
}

export function updateNotificationPrefs(
  payload: NotificationPrefsUpdateRequest,
): Promise<NotificationPrefsView> {
  return requestInboxJson<NotificationPrefsView>(
    `${API_BASE}/me/notifications`,
    {
      method: "PUT",
      body: JSON.stringify(payload),
    },
  );
}

export interface WeChatStatusView {
  enabled: boolean;
  owner_user_id: string;
  bound: boolean;
  pairing_status: "unbound" | "pending" | "bound" | "expired";
  ilink_user_id_masked: string | null;
  active_window: boolean;
  context_expires_at: string | null;
  created_at: string | null;
  pending_qrcode: string | null;
  pending_qrcode_url: string | null;
  pending_qrcode_matrix?: number[][] | null;
}

export interface WeChatPairResponse {
  owner_user_id: string;
  bound: boolean;
  pairing_status: "pending" | "bound" | "expired";
  qrcode?: string | null;
  qrcode_url?: string | null;
  qrcode_matrix?: number[][] | null;
  ilink_user_id_masked?: string | null;
  created_at?: string | null;
}

export interface WeChatUnbindResponse {
  ok: boolean;
  owner_user_id: string;
  bound: boolean;
  revoked_at: string;
}

export function fetchWeChatStatus(
  poll = true,
  signal?: AbortSignal,
): Promise<WeChatStatusView> {
  const qs = poll ? "" : "?poll=false";
  return requestInboxJson<WeChatStatusView>(
    `${API_BASE}/wechat/status${qs}`,
    { signal },
  );
}

export function startWeChatPair(): Promise<WeChatPairResponse> {
  return requestInboxJson<WeChatPairResponse>(`${API_BASE}/wechat/pair`, {
    method: "POST",
    body: JSON.stringify({ wait: false }),
  });
}

export function unbindWeChat(): Promise<WeChatUnbindResponse> {
  return requestInboxJson<WeChatUnbindResponse>(`${API_BASE}/wechat/binding`, {
    method: "DELETE",
  });
}

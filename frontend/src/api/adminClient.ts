/**
 * Self-contained API client and TypeScript contracts for Admin Workspace (#09).
 */

import type {
  AdminMaintenanceCreateRequest,
  AdminMaintenanceDeleteResponse,
  AdminMaintenanceResponse,
  AdminMaintenanceWindowState,
  AdminMaintenanceWindowView,
  AdminUsageGrade,
  AdminUsageJobDetail,
  AdminUsageSummaryResponse,
  AdminUsageThresholds,
  AdminUsageUserDetailResponse,
  AdminUsageUserSummary,
  AdminUsageWindowDays,
  AdminUsageWorkload,
  PublicJobView,
} from "../types/api";

export type {
  AdminMaintenanceCreateRequest,
  AdminMaintenanceDeleteResponse,
  AdminMaintenanceResponse,
  AdminMaintenanceWindowState,
  AdminMaintenanceWindowView,
  AdminUsageGrade,
  AdminUsageJobDetail,
  AdminUsageSummaryResponse,
  AdminUsageThresholds,
  AdminUsageUserDetailResponse,
  AdminUsageUserSummary,
  AdminUsageWindowDays,
  AdminUsageWorkload,
};

const API_BASE = "/api/v1";

export class AdminApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export type AdminRequestKind = "priority" | "walltime" | "reservation";
export type AdminRequestStatus =
  | "pending"
  | "approved"
  | "declined"
  | "cancelled";

export interface PriorityRequestPayload {
  node_id: string;
  job_id: string;
  requested_qos?: "priority" | "long" | null;
  requested_walltime_minutes?: number | null;
  reason: string;
}

export interface AdminRequestView {
  request_id: string;
  kind: AdminRequestKind;
  requester_user_id: string;
  requester_display_name: string | null;
  node_id: string;
  job_id: string | null;
  requested_qos: string | null;
  requested_walltime_minutes: number | null;
  collaborators: string[];
  gpu_count: number | null;
  whole_node: boolean;
  start_time: string | null;
  end_time: string | null;
  duration_hours: number | null;
  reason: string;
  status: AdminRequestStatus;
  reviewed_by: string | null;
  review_note: string | null;
  created_reservation_name: string | null;
  created_at: string;
  reviewed_at: string | null;
}

export interface AdminDrainPreview {
  node_id: string;
  display_name: string;
  slurm_state: string;
  drain_reason: string | null;
  gpu_count: number;
  running_jobs: PublicJobView[];
  estimated_drain_finish_at: string | null;
  estimated_drain_minutes: number;
  maintenance_windows?: AdminMaintenanceWindowView[];
}

export interface LeaseReviewHistory {
  review_id: string;
  review_kind: "create" | "extension";
  node_id: string;
  owner_id: string;
  requested_at: string;
  minutes: number;
  gpu_count: number;
  cpus: number | null;
  outcome: "approve" | "deny" | "closed";
}

export interface AdminInboxResponse {
  lease_reviews: import("./leaseClient").LeaseView[];
  lease_review_history: LeaseReviewHistory[];
  generated_at: string;
  requests: AdminRequestView[];
  pending_count: number;
  drain_previews: AdminDrainPreview[];
}

export interface AdminDecisionPayload {
  note?: string | null;
  start_time?: string | null;
}

export interface NodeControlResponse {
  ok: boolean;
  node_id: string;
  slurm_state: string;
  reason: string | null;
  audit_id: string;
}

export interface EmergencyTerminatePayload {
  confirm: boolean;
  reason: string;
}

export interface EmergencyTerminateResponse {
  terminated: boolean;
  node_id: string;
  job_id: string;
  audit_id: string;
  notified_user_id: string | null;
}

export interface AuditLogEntryView {
  historical?: boolean;
  actions?: string[];
  kind?: string | null;
  audit_id: string;
  actor_user_id: string;
  action: string;
  node_id: string | null;
  target_id: string;
  reason: string | null;
  details: Record<string, unknown>;
  created_at: string;
}

export interface AuditLogResponse {
  entries: AuditLogEntryView[];
  total: number;
}

export interface AdminUserView {
  user_id: string;
  display_name: string;
  aliases: Record<string, string>;
  is_admin: boolean;
  source: "config" | "managed";
  enabled: boolean;
}

export interface AdminUserListResponse {
  users: AdminUserView[];
  total: number;
}

export interface AdminUserProvisionPayload {
  user_id: string;
  node_id: string;
  local_username?: string | null;
  display_name?: string | null;
}

export interface AdminUserProvisionResponse {
  user: AdminUserView;
  node_id: string;
  local_username: string;
  audit_id: string;
  onboarding_commands: string[];
}

export interface AdminUserDisableResponse {
  user: AdminUserView;
  revoked_tokens: number;
  audit_id: string;
}

async function requestAdminJson<T>(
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
    throw new AdminApiError(response.status, detail);
  }
  return (await response.json()) as T;
}

export function submitPriorityRequest(
  payload: PriorityRequestPayload,
): Promise<AdminRequestView> {
  return requestAdminJson<AdminRequestView>(`${API_BASE}/requests/priority`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchAdminInbox(
  signal?: AbortSignal,
  includePreviews = true,
): Promise<AdminInboxResponse> {
  const query = includePreviews ? "" : "?include_previews=false";
  return requestAdminJson<AdminInboxResponse>(`${API_BASE}/admin/inbox${query}`, {
    signal,
  });
}

export function approveAdminRequest(
  requestId: string,
  payload?: AdminDecisionPayload,
): Promise<AdminRequestView> {
  return requestAdminJson<AdminRequestView>(
    `${API_BASE}/admin/requests/${encodeURIComponent(requestId)}/approve`,
    {
      method: "POST",
      body: payload ? JSON.stringify(payload) : undefined,
    },
  );
}

export function declineAdminRequest(
  requestId: string,
  payload?: AdminDecisionPayload,
): Promise<AdminRequestView> {
  return requestAdminJson<AdminRequestView>(
    `${API_BASE}/admin/requests/${encodeURIComponent(requestId)}/decline`,
    {
      method: "POST",
      body: payload ? JSON.stringify(payload) : undefined,
    },
  );
}

export function drainNode(
  nodeId: string,
  reason: string,
): Promise<NodeControlResponse> {
  return requestAdminJson<NodeControlResponse>(
    `${API_BASE}/admin/nodes/${encodeURIComponent(nodeId)}/drain`,
    {
      method: "POST",
      body: JSON.stringify({ reason }),
    },
  );
}

export function resumeNode(nodeId: string): Promise<NodeControlResponse> {
  return requestAdminJson<NodeControlResponse>(
    `${API_BASE}/admin/nodes/${encodeURIComponent(nodeId)}/resume`,
    { method: "POST" },
  );
}

export function createNodeMaintenance(
  nodeId: string,
  payload: AdminMaintenanceCreateRequest,
): Promise<AdminMaintenanceResponse> {
  return requestAdminJson<AdminMaintenanceResponse>(
    `${API_BASE}/admin/nodes/${encodeURIComponent(nodeId)}/maintenance`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
}

export function deleteNodeMaintenance(
  nodeId: string,
  reservationName: string,
): Promise<AdminMaintenanceDeleteResponse> {
  return requestAdminJson<AdminMaintenanceDeleteResponse>(
    `${API_BASE}/admin/nodes/${encodeURIComponent(nodeId)}/maintenance/${encodeURIComponent(reservationName)}`,
    { method: "DELETE" },
  );
}

export function emergencyTerminateJob(
  nodeId: string,
  jobId: string,
  payload: EmergencyTerminatePayload,
): Promise<EmergencyTerminateResponse> {
  return requestAdminJson<EmergencyTerminateResponse>(
    `${API_BASE}/admin/jobs/${encodeURIComponent(nodeId)}/${encodeURIComponent(jobId)}/terminate`,
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
  );
}

export function fetchAuditLog(
  limit = 100,
  signal?: AbortSignal,
): Promise<AuditLogResponse> {
  return requestAdminJson<AuditLogResponse>(
    `${API_BASE}/admin/audit?limit=${encodeURIComponent(String(limit))}`,
    { signal },
  );
}

export function fetchAdminUsageSummary(
  days: AdminUsageWindowDays = 14,
  workload: AdminUsageWorkload = "all",
  signal?: AbortSignal,
): Promise<AdminUsageSummaryResponse> {
  const params = new URLSearchParams({
    days: String(days),
    workload,
  });
  return requestAdminJson<AdminUsageSummaryResponse>(
    `${API_BASE}/admin/usage?${params.toString()}`,
    { signal },
  );
}

export function fetchAdminUsageUserDetail(
  userId: string,
  days: AdminUsageWindowDays = 14,
  workload: AdminUsageWorkload = "all",
  signal?: AbortSignal,
): Promise<AdminUsageUserDetailResponse> {
  const params = new URLSearchParams({
    days: String(days),
    workload,
  });
  return requestAdminJson<AdminUsageUserDetailResponse>(
    `${API_BASE}/admin/usage/${encodeURIComponent(userId)}?${params.toString()}`,
    { signal },
  );
}

export function fetchAdminUsers(
  signal?: AbortSignal,
): Promise<AdminUserListResponse> {
  return requestAdminJson<AdminUserListResponse>(`${API_BASE}/admin/users`, {
    signal,
  });
}

export function provisionAdminUser(
  payload: AdminUserProvisionPayload,
): Promise<AdminUserProvisionResponse> {
  return requestAdminJson<AdminUserProvisionResponse>(`${API_BASE}/admin/users`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function disableAdminUser(
  userId: string,
): Promise<AdminUserDisableResponse> {
  return requestAdminJson<AdminUserDisableResponse>(
    `${API_BASE}/admin/users/${encodeURIComponent(userId)}/disable`,
    { method: "POST" },
  );
}

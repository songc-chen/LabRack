import { requestJobsJson } from "./jobsClient";

const root = "/api/v1/leases";

export interface LeaseRequest {
  node_id: string;
  gpu_count: number;
  cpu_only: boolean;
  duration_minutes: number;
  cpus?: number;
  mem_gb?: number;
  jupyter: boolean;
  reason?: string;
  earliest_start?: string;
}

export interface LeaseDecisionRecord {
  review_id: string;
  review_kind: "create" | "extension";
  decision: "approve" | "deny";
  actor_id: string;
  decided_at: string;
  reason?: string | null;
  requested?: Record<string, unknown>;
  granted?: Record<string, unknown>;
}

export interface LeaseRefusalEvidence {
  kind: string;
  reason: string;
  conflict_job_id?: string | null;
  conflict_qos?: string | null;
  conflict_class?: string | null;
  next_step?: string | null;
}

export interface LeaseRecoveryRecord {
  resolution: string;
  actor_id: string;
  recovered_at: string;
  reason: string;
  job_id?: string | null;
  review_id?: string | null;
}

export interface LeaseView {
  lease_id: string;
  lease_class?: "dev" | "priority";
  qos?: "dev" | "priority";
  node_id: string;
  owner_id: string;
  job_id: string | null;
  state: string;
  version: number;
  stale: boolean;
  verification_pending?: boolean;
  gpu_count: number;
  duration_minutes: number;
  total_minutes?: number;
  requested_additional_minutes?: number | null;
  wait_reason?: string | null;
  reason?: string | null;
  earliest_start: string;
  started_at?: string | null;
  ends_at: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  stalled_since?: string | null;
  elapsed_stalled_seconds?: number | null;
  last_observation_at?: string | null;
  last_error_code?: string | null;
  refusal_reason?: string | null;
  conflict_job_id?: string | null;
  conflict_qos?: string | null;
  next_step?: string | null;
  refusal_evidence?: LeaseRefusalEvidence | null;
  last_decision?: LeaseDecisionRecord | null;
  prior_decisions?: LeaseDecisionRecord[];
  requested_terms?: Record<string, unknown> | null;
  last_recovery?: LeaseRecoveryRecord | null;
  review_id: string | null;
  review_reason?: string | null;
  review_kind: "create" | "extension" | null;
  actions: string[];
  ssh?: string | null;
  jupyter_status?: "ready" | "disabled" | "unavailable";
  jupyter_url?: string | null;
}

export const activeLease = (lease: LeaseView) =>
  ["awaiting_approval", "submitting", "queued", "running", "releasing"].includes(lease.state);

export function fetchLeases(signal?: AbortSignal) {
  return requestJobsJson<{ leases: LeaseView[] }>(root, { signal });
}

export function generateIdempotencyKey() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), (part) =>
    part.toString(16).padStart(8, "0")).join("");
}

export function writeLease(payload: LeaseRequest, idempotencyKey?: string): Promise<LeaseView>;
export function writeLease(
  payload: object,
  lease: LeaseView,
  action: string,
  idempotencyKey?: string,
): Promise<LeaseView>;
export function writeLease(
  payload: object,
  leaseOrKey?: LeaseView | string,
  action?: string,
  idempotencyKey?: string,
) {
  const lease = typeof leaseOrKey === "object" && leaseOrKey !== null ? leaseOrKey : undefined;
  const key = (typeof leaseOrKey === "string" ? leaseOrKey : idempotencyKey) ?? generateIdempotencyKey();
  const path = lease ? `${root}/${encodeURIComponent(lease.lease_id)}/${action}` : root;
  return requestJobsJson<LeaseView>(path, {
    method: "POST",
    headers: {
      "Idempotency-Key": key,
    },
    body: JSON.stringify(lease ? { ...payload, expected_version: lease.version } : payload),
  });
}

export function extendLease(
  lease: LeaseView,
  payload: { additional_minutes: number; reason?: string; idempotencyKey?: string },
) {
  const cleanReason = payload.reason?.trim();
  return writeLease(
    {
      additional_minutes: payload.additional_minutes,
      ...(cleanReason ? { reason: cleanReason } : {}),
    },
    lease,
    "extensions",
    payload.idempotencyKey,
  );
}

export function recoverLease(
  lease: LeaseView,
  payload: { reason: string; resolution?: "auto" | "rebind" | "reopen" },
) {
  return writeLease(payload, lease, "recover");
}

export function safeLoopbackUrl(value?: string | null) {
  return value && /^http:\/\/localhost:2\d{4}\/?$/.test(value) ? value : null;
}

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

export interface LeaseView {
  lease_id: string;
  node_id: string;
  owner_id: string;
  job_id: string | null;
  state: string;
  version: number;
  stale: boolean;
  gpu_count: number;
  duration_minutes: number;
  total_minutes?: number;
  wait_reason?: string | null;
  reason?: string | null;
  earliest_start: string;
  ends_at: string | null;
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

export function writeLease(payload: LeaseRequest): Promise<LeaseView>;
export function writeLease(payload: object, lease: LeaseView, action: string): Promise<LeaseView>;
export function writeLease(payload: object, lease?: LeaseView, action?: string) {
  const path = lease ? `${root}/${encodeURIComponent(lease.lease_id)}/${action}` : root;
  return requestJobsJson<LeaseView>(path, {
    method: "POST",
    headers: {
      "Idempotency-Key": Array.from(crypto.getRandomValues(new Uint32Array(4)), (part) =>
        part.toString(16).padStart(8, "0")).join(""),
    },
    body: JSON.stringify(lease ? { ...payload, expected_version: lease.version } : payload),
  });
}

export function safeLoopbackUrl(value?: string | null) {
  return value && /^http:\/\/localhost:2\d{4}\/?$/.test(value) ? value : null;
}

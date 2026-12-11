/**
 * API client and TypeScript contracts for Voluntary Yield (exact 1-step Step Back),
 * unified 0-indexed Peer Queue Swaps, and Two-Phase Running-Job Handovers (D-009).
 */
import type { PublicJobView } from "../types/api";

export type SwapStatus =
  | "pending"
  | "applied"
  | "declined"
  | "expired"
  | "aborted";

export type SwapKind = "adjacent" | "multihop" | "running_handover";
export type SwapStage = "pending_peers" | "running_owner";
export type SwapDecision = "agree" | "not_now" | "yield_requeue";
export type RunningOwnerDecision = "pending" | "yielded_requeued" | "not_now";

export const QUICK_PICK_SWAP_REASONS = [
  "Deadline approaching",
  "Short quick test",
  "Demo / meeting soon",
  "Checkpoint ready",
  "Other",
] as const;

export interface SwapOwnerRef {
  user_id: string;
  display_name: string;
  is_mapped: boolean;
}

export interface SwapJobSummary {
  job_id: string;
  node_id: string;
  owner: SwapOwnerRef;
  qos: "dev" | "normal" | "long" | "priority";
  state: string;
  gpu_count: number;
  walltime_limit_minutes: number;
  elapsed_minutes: number;
  queue_position: number;
  priority: number;
  nice: number;
  submitted_at: string;
  reservation_name: string | null;
}

export interface AffectedOwnJob {
  job_id: string;
  current_position: number;
  projected_position: number;
}

export interface VoluntaryYieldResponse {
  ok: boolean;
  node_id: string;
  job_id: string;
  undo: boolean;
  voluntary_yield_active: boolean;
  yield_offset: number;
  applied_nice: number;
  new_queue_position: number | null;
  audit_id: string;
  message: string;
}

export interface SwapPreviewRequest {
  node_id: string;
  requester_job_id: string;
  target_job_id: string;
}

export interface SwapPreviewResponse {
  eligible: boolean;
  node_id: string;
  kind: SwapKind;
  requester_job: SwapJobSummary;
  target_job: SwapJobSummary;
  bypassed_jobs: SwapJobSummary[];
  bypassed_owners: SwapOwnerRef[];
  consent_required_count: number;
  requester_gpu_count: number;
  target_gpu_count: number;
  gpu_count_delta: number;
  requester_walltime_minutes: number;
  target_walltime_minutes: number;
  walltime_delta_minutes: number;
  comparison_summary: string;
  quick_pick_reasons: string[];
  initial_stage: SwapStage;
  two_phase: boolean;
  phase1_bypassed_jobs: SwapJobSummary[];
  phase1_bypassed_owners: SwapOwnerRef[];
  running_target_owner: SwapOwnerRef | null;
  target_remaining_minutes: number | null;
}

export interface SwapCreateRequest {
  node_id: string;
  requester_job_id: string;
  target_job_id: string;
  reason_chip?: string | null;
  note?: string | null;
}

export interface SwapRespondRequest {
  decision: SwapDecision;
  checkpoint_confirmed?: boolean;
  work_dir?: string | null;
  script_path?: string | null;
  command?: string | null;
}

export interface YieldRequeueResponse {
  ok: boolean;
  node_id: string;
  original_job_id: string;
  new_job: PublicJobView;
  target_job_id: string;
  target_owner: SwapOwnerRef;
  qos: "dev" | "normal" | "long" | "priority";
  original_walltime_minutes: number;
  remaining_walltime_minutes: number;
  dependency: string | null;
  yield_resume_offset: number;
  applied_nice: number;
  new_queue_position: number | null;
  audit_id: string;
  message: string;
}

export interface SwapHandoverPreviewResponse {
  eligible: boolean;
  swap_id: string;
  node_id: string;
  original_job_id: string;
  requester_job: SwapJobSummary;
  requester_owner: SwapOwnerRef;
  qos: "dev" | "normal" | "long" | "priority";
  original_walltime_minutes: number;
  elapsed_minutes: number;
  remaining_walltime_minutes: number;
  recoverable: boolean;
  work_dir: string | null;
  script_path: string | null;
  command: string | null;
  work_dir_exists: boolean;
  script_path_exists: boolean;
  paths_valid: boolean;
  path_error: string | null;
  expires_at: string;
  blocker_message: string | null;
}

export interface SwapRequestView {
  swap_id: string;
  node_id: string;
  kind: SwapKind;
  status: SwapStatus;
  stage: SwapStage;
  requester_user_id: string;
  requester_display_name: string;
  requester_job_id: string;
  target_job_id: string;
  reason_chip: string | null;
  note: string | null;
  requester_job: SwapJobSummary | null;
  target_job: SwapJobSummary | null;
  bypassed_jobs: Array<Record<string, unknown>>;
  bypassed_owners: SwapOwnerRef[];
  consents: Record<string, string>;
  phase1_owners: SwapOwnerRef[];
  phase1_consents: Record<string, string>;
  running_target_owner: SwapOwnerRef | null;
  running_owner_decision: RunningOwnerDecision | null;
  phase2_started_at: string | null;
  requeued_job_id: string | null;
  handover_result: YieldRequeueResponse | null;
  consent_tag: string | null;
  created_at: string;
  expires_at: string;
  resolved_at: string | null;
  audit_id: string | null;
}

export interface SwapListResponse {
  swaps: SwapRequestView[];
  generated_at: string;
}

export class SwapsApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

const API_BASE = "/api/v1";

async function requestSwapsJson<T>(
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
    throw new SwapsApiError(response.status, detail);
  }
  return (await response.json()) as T;
}

export function voluntaryYieldJob(
  nodeId: string,
  jobId: string,
  undo = false,
): Promise<VoluntaryYieldResponse> {
  return requestSwapsJson<VoluntaryYieldResponse>(
    `${API_BASE}/jobs/${encodeURIComponent(nodeId)}/${encodeURIComponent(jobId)}/yield`,
    {
      method: "POST",
      body: JSON.stringify({ undo }),
    },
  );
}

export function previewSwap(
  payload: SwapPreviewRequest,
  signal?: AbortSignal,
): Promise<SwapPreviewResponse> {
  return requestSwapsJson<SwapPreviewResponse>(`${API_BASE}/swaps/preview`, {
    method: "POST",
    body: JSON.stringify(payload),
    signal,
  });
}

export function createSwap(
  payload: SwapCreateRequest,
): Promise<SwapRequestView> {
  return requestSwapsJson<SwapRequestView>(`${API_BASE}/swaps`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function fetchSwaps(signal?: AbortSignal): Promise<SwapListResponse> {
  return requestSwapsJson<SwapListResponse>(`${API_BASE}/swaps`, { signal });
}

export function fetchSwapHandoverPreview(
  swapId: string,
  signal?: AbortSignal,
): Promise<SwapHandoverPreviewResponse> {
  return requestSwapsJson<SwapHandoverPreviewResponse>(
    `${API_BASE}/swaps/${encodeURIComponent(swapId)}/handover-preview`,
    { signal },
  );
}

export function respondToSwap(
  swapId: string,
  decision: SwapDecision,
  options?: Omit<SwapRespondRequest, "decision">,
): Promise<SwapRequestView> {
  const body: SwapRespondRequest = {
    decision,
    ...(options ?? {}),
  };
  return requestSwapsJson<SwapRequestView>(
    `${API_BASE}/swaps/${encodeURIComponent(swapId)}/respond`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

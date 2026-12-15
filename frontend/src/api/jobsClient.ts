import type { JobOwnerRef, JobQos, PublicJobView } from "../types/api";

const API_BASE = "/api/v1";

export class JobsApiError extends Error {
  status: number;
  constructor(
    status: number,
    message: string,
    readonly code?: string,
    readonly command?: string,
    readonly exitCode?: number,
    readonly rawStderr?: string,
  ) {
    super(message);
    this.status = status;
  }
}

export function formatJobError(error: unknown, fallback: string): string {
  if (error instanceof JobsApiError && error.code) {
    const summary = [String(error.status), error.code, error.command].filter(Boolean).join(" ");
    const result = error.exitCode === undefined ? summary : `${summary} (exit ${error.exitCode})`;
    return error.rawStderr === undefined ? `${result}\n${error.message}` : `${result}\n${error.rawStderr}`;
  }
  return error instanceof Error ? error.message : fallback;
}

export interface JobSubmitPayload {
  node_id: string;
  qos: JobQos;
  gpu_count: number;
  cpus?: number | null;
  mem_gb?: number | null;
  min_vram_gb?: number | null;
  walltime_minutes: number;
  work_dir: string;
  script_path?: string | null;
  command?: string | null;
  args?: string | null;
  reservation_name?: string | null;
  partition?: string | null;
}

export interface JobSubmitResponse {
  job: PublicJobView;
  template_id: string;
  local_username: string;
  cpus: number;
  mem_gb: number;
  proportional_defaults_applied: boolean;
  warning?: string | null;
  reservation_name: string | null;
}

export interface JobCancelResponse {
  cancelled: boolean;
  node_id: string;
  job_id: string;
  audit_id: string;
}

export interface JobTemplateView {
  template_id: string;
  owner_user_id: string;
  node_id: string;
  local_username: string;
  last_job_id: string | null;
  qos: JobQos;
  gpu_count: number;
  cpus: number;
  mem_gb: number;
  walltime_minutes: number;
  work_dir: string;
  script_path: string | null;
  command: string | null;
  reservation_name: string | null;
  created_at: string;
  updated_at: string;
}

export interface CompletedJobView {
  job_id: string;
  node_id: string;
  local_username: string;
  state: string;
  qos: JobQos;
  gpu_count: number;
  cpus: number;
  mem_gb: number;
  walltime_limit_minutes: number;
  elapsed_minutes: number;
  submitted_at: string;
  started_at: string | null;
  reservation_name: string | null;
  work_dir: string | null;
  script_path: string | null;
  command: string | null;
  template_id: string | null;
}

export interface MyJobsResponse {
  generated_at: string;
  owner: JobOwnerRef;
  jobs: PublicJobView[];
  running_jobs: PublicJobView[];
  pending_jobs: PublicJobView[];
  templates: JobTemplateView[];
  unavailable_node_ids: string[];
}

export interface MyHistoryResponse {
  generated_at: string;
  owner: JobOwnerRef;
  templates: JobTemplateView[];
  completed_jobs: CompletedJobView[];
  unavailable_node_ids: string[];
}

export interface JobRerunPayload {
  node_id?: string;
  qos?: JobQos;
  gpu_count?: number;
  cpus?: number;
  mem_gb?: number;
  min_vram_gb?: number;
  walltime_minutes?: number;
  work_dir?: string;
  script_path?: string | null;
  command?: string | null;
  reservation_name?: string;
  partition?: string | null;
}

export async function requestJobsJson<T>(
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
    const body = await response.json().catch(() => null);
    const detail = body?.detail && typeof body.detail === "object" ? body.detail : body;
    const privateDiagnostics = response.status !== 401 && response.status !== 403;
    throw new JobsApiError(
      response.status,
      typeof body?.detail === "string" ? body.detail :
        typeof detail?.message === "string" ? detail.message : response.statusText,
      typeof detail?.error_code === "string" ? detail.error_code : undefined,
      privateDiagnostics && typeof detail?.command === "string" ? detail.command : undefined,
      privateDiagnostics && typeof detail?.exit_code === "number" ? detail.exit_code : undefined,
      privateDiagnostics && typeof detail?.raw_stderr === "string" ? detail.raw_stderr : undefined,
    );
  }
  return (await response.json()) as T;
}

export function submitJob(
  payload: JobSubmitPayload,
): Promise<JobSubmitResponse> {
  return requestJobsJson<JobSubmitResponse>(`${API_BASE}/jobs`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function cancelJob(
  nodeId: string,
  jobId: string,
): Promise<JobCancelResponse> {
  return requestJobsJson<JobCancelResponse>(
    `${API_BASE}/jobs/${encodeURIComponent(nodeId)}/${encodeURIComponent(jobId)}`,
    { method: "DELETE" },
  );
}

export function fetchMyJobs(signal?: AbortSignal): Promise<MyJobsResponse> {
  return requestJobsJson<MyJobsResponse>(`${API_BASE}/my/jobs`, { signal });
}

export function fetchMyHistory(
  signal?: AbortSignal,
): Promise<MyHistoryResponse> {
  return requestJobsJson<MyHistoryResponse>(`${API_BASE}/my/history`, {
    signal,
  });
}

export function rerunJobTemplate(
  templateId: string,
  overrides?: JobRerunPayload,
): Promise<JobSubmitResponse> {
  return requestJobsJson<JobSubmitResponse>(
    `${API_BASE}/my/history/${encodeURIComponent(templateId)}/rerun`,
    {
      method: "POST",
      body: overrides ? JSON.stringify(overrides) : undefined,
    },
  );
}

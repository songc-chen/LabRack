/**
 * Public API response models matching src/lab_helper/models.py.
 * Read-only endpoints expose strictly public fields only.
 */

export type NodeHealth = "online" | "stale" | "offline" | "unknown";

export type GpuSlotState =
  | "free"
  | "busy_batch"
  | "busy_dev"
  | "reserved"
  | "externally_occupied"
  | "offline"
  | "unknown";

export type JobQos = "dev" | "normal" | "long" | "priority";

export type JobState =
  | "pending"
  | "starting"
  | "suspended"
  | "running"
  | "completing"
  | "completed"
  | "cancelled"
  | "timeout"
  | "failed"
  | "unknown";

export type AttentionFlag = "none" | "low_compute" | "externally_occupied";

export interface JobOwnerRef {
  user_id: string;
  display_name: string;
  is_mapped: boolean;
}

export interface PlainLanguageExplanation {
  headline: string;
  detail: string;
  next_step: string;
  raw_state: string;
  raw_reason: string;
}

export interface ObservedGpuUsage {
  compute_utilization_pct: number;
  memory_controller_pct: number;
  vram_used_gb: number;
  vram_total_gb: number;
  power_watts: number;
  power_limit_watts: number;
  temperature_c: number | null;
  sampled_at: string;
}

export interface GpuReservationRef {
  job_id: string | null;
  qos: JobQos | null;
  reservation_name: string | null;
  reserved_until: string | null;
  owners: JobOwnerRef[];
  reason: string | null;
}

export interface EnforceableResourceLimit {
  gpu_count: number;
  gpu_exclusive: boolean;
  cpus: number | null;
  mem_gb: number | null;
  vram_policy: string;
}

export interface HostResourceBreakdown {
  sampled_at: string | null;
  observed_cpu_pct: number | null;
  observed_mem_used_gb: number | null;
  reserved_cpus: number | null;
  reserved_mem_gb: number | null;
  allocatable_cpus: number;
  allocatable_mem_gb: number;
  total_cpus: number;
  total_mem_gb: number;
}

export interface GpuSlotView {
  index: number;
  model: string;
  vram_total_gb: number;
  state: GpuSlotState;
  owner: JobOwnerRef | null;
  job_id: string | null;
  qos: JobQos | null;
  reservation_name: string | null;
  observed_usage: ObservedGpuUsage | null;
  reservation: GpuReservationRef | null;
  enforceable_limit: EnforceableResourceLimit | null;
  attention_flag: AttentionFlag;
  attention_label: string | null;
  sampled_at: string | null;
}

export interface ReservationView {
  reservation_name: string;
  node_id: string;
  owners: JobOwnerRef[];
  gpu_count: number;
  gpu_indices: number[];
  whole_node: boolean;
  start_time: string;
  end_time: string;
  remaining_minutes: number;
  non_preemptive: boolean;
  reason: string | null;
}

export interface PublicJobView {
  job_id: string;
  node_id: string;
  owner: JobOwnerRef;
  state: JobState;
  qos: JobQos;
  partition: string;
  is_cpu_only: boolean;
  gpu_count: number;
  allocated_gpu_indices: number[];
  allocated_cpu_cores: number[];
  mem_observed_used_gb: number | null;
  requested_cpus: number;
  requested_mem_gb: number;
  enforceable_limit: EnforceableResourceLimit | null;
  walltime_limit_minutes: number;
  elapsed_minutes: number;
  remaining_minutes: number | null;
  submitted_at: string;
  started_at: string | null;
  estimated_start_at: string | null;
  queue_position: number | null;
  reservation_name: string | null;
  state_explanation: PlainLanguageExplanation;
  fairshare_explanation?: string | null;
  badges: string[];
}

export interface RawSlurmDiagnostics {
  raw_state: string;
  raw_reason: string;
  partition: string;
  nice: number;
  priority: number;
  reservation_name: string | null;
}

export interface JobDetailResponse {
  job: PublicJobView;
  raw_slurm: RawSlurmDiagnostics;
  fairshare_explanation?: string | null;
  generated_at: string;
}

export interface DebugCommandPreset {
  label: string;
  duration_minutes: number;
  lab_command: string;
  slurm_command: string;
}

export interface NodeStatusView {
  node_id: string;
  display_name: string;
  gpu_model: string;
  gpu_count: number;
  gpu_vram_gb: number;
  slurm_version: string;
  reservation_scope: "partial_or_whole_node" | "whole_node_only";
  health: NodeHealth;
  health_note: string | null;
  telemetry_sampled_at: string | null;
  telemetry_age_seconds: number | null;
  is_stale: boolean;
  staleness_threshold_seconds: number;
  free_gpu_count: number;
  busy_gpu_count: number;
  reserved_gpu_count: number;
  externally_occupied_gpu_count: number;
  unavailable_gpu_count: number;
  cpus_total: number;
  allocatable_cpus: number;
  os_reserved_cpus: number;
  os_reserved_cpu_cores: number[];
  mem_total_gb: number;
  allocatable_mem_gb: number;
  os_reserved_mem_gb: number;
  mem_observed_used_gb: number | null;
  default_cpus_per_gpu: number;
  default_mem_gb_per_gpu: number;
  default_mem_gb_per_cpu: number;
  cpu_partition: string;
  cpu_partition_max_cpus: number | null;
  cpu_partition_max_mem_gb: number | null;
  cpu_partition_max_walltime_minutes: number;
  host_resources: HostResourceBreakdown;
  gpus: GpuSlotView[];
  active_reservations: ReservationView[];
  upcoming_reservations: ReservationView[];
  running_jobs: PublicJobView[];
  queue: PublicJobView[];
  debug_command_presets: DebugCommandPreset[];
}

export interface FleetSummary {
  total_nodes: number;
  online_nodes: number;
  stale_or_offline_nodes: number;
  total_gpus: number;
  free_gpus: number;
  busy_gpus: number;
  reserved_gpus: number;
  externally_occupied_gpus: number;
  unavailable_gpus: number;
  running_jobs: number;
  queued_jobs: number;
}

export interface FleetStatusResponse {
  generated_at: string;
  refresh_interval_seconds: number;
  staleness_threshold_seconds: number;
  summary: FleetSummary;
  nodes: NodeStatusView[];
}

export interface QueueResponse {
  generated_at: string;
  total_jobs: number;
  unavailable_node_ids: string[];
  jobs: PublicJobView[];
}

export interface OnboardingStep {
  step: number;
  title: string;
  summary: string;
  command_example: string;
}

export interface OnboardingGuideResponse {
  estimated_seconds: number;
  steps: OnboardingStep[];
}

export interface HealthResponse {
  status: "ok";
  topology: "route1" | "route2";
  configured_nodes: number;
  generated_at: string;
}

/** Browser-RAM-only sliding-window sample for nvitop sparklines. */
export interface GpuSparkSample {
  timestampMs: number;
  computePct: number;
  vramPct: number;
}

/** Stable identifier for keeping the slide-over drawer open across 5s refreshes. */
export type DrawerSelection =
  | { kind: "gpu"; nodeId: string; gpuIndex: number }
  | { kind: "job"; nodeId: string; jobId: string }
  | { kind: "reservation"; nodeId: string; reservationName: string };

export type AuthKind = "session" | "bearer";
export type AuthScope = "web" | "cli" | "agent";

export interface AuthMeResponse {
  authenticated: boolean;
  user: JobOwnerRef | null;
  is_admin: boolean;
  auth_kind: AuthKind | null;
  scope: AuthScope | null;
}

export interface PairExchangeResponse {
  authenticated: boolean;
  user: JobOwnerRef;
  is_admin: boolean;
  expires_at: string;
  token_id: string;
}

export interface TokenInfoView {
  token_id: string;
  kind: AuthKind;
  scope: AuthScope;
  label: string;
  created_at: string;
  last_used_at: string;
  expires_at: string | null;
  revoked_at: string | null;
  is_current: boolean;
}

export interface TokenListResponse {
  tokens: TokenInfoView[];
}

export interface TokenCreateResponse {
  token_id: string;
  token: string;
  scope: "cli" | "agent";
  label: string;
  created_at: string;
  expires_at: string | null;
  user: JobOwnerRef;
}

export interface RevokeTokenResponse {
  revoked: boolean;
  token_id: string;
}

export interface LogoutResponse {
  ok: boolean;
}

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

export interface JobSubmitPayload {
  node_id: string;
  qos: JobQos;
  gpu_count: number;
  cpus?: number | null;
  mem_gb?: number | null;
  min_vram_gb?: number | null;
  walltime_minutes?: number | null;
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

export interface FairshareUserSummary {
  user_id: string;
  display_name: string | null;
  decayed_gpu_hours: number;
  decayed_gpu_minutes: number;
  fairshare_nice: number;
  half_life_hours: number;
  max_nice_offset: number;
  reference_gpu_hours: number;
  plain_language_summary: string;
  last_updated_at: string | null;
}

export interface FairshareMeResponse extends FairshareUserSummary {
  user: JobOwnerRef | null;
  generated_at: string;
}

export type SwapStatus =
  | "pending"
  | "applied"
  | "declined"
  | "expired"
  | "aborted";

export type SwapKind = "adjacent" | "multihop";
export type SwapDecision = "agree" | "not_now";

export interface SwapJobSummary {
  job_id: string;
  node_id: string;
  owner: JobOwnerRef;
  qos: JobQos;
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
  bypassed_owners: JobOwnerRef[];
  consent_required_count: number;
  requester_gpu_count: number;
  target_gpu_count: number;
  gpu_count_delta: number;
  requester_walltime_minutes: number;
  target_walltime_minutes: number;
  walltime_delta_minutes: number;
  comparison_summary: string;
  quick_pick_reasons: string[];
}

export interface SwapCreateRequest {
  node_id: string;
  requester_job_id: string;
  target_job_id: string;
  reason_chip?: string | null;
  note?: string | null;
}

export interface SwapRequestView {
  swap_id: string;
  node_id: string;
  kind: SwapKind;
  status: SwapStatus;
  requester_user_id: string;
  requester_display_name: string;
  requester_job_id: string;
  target_job_id: string;
  reason_chip: string | null;
  note: string | null;
  requester_job: SwapJobSummary | null;
  target_job: SwapJobSummary | null;
  bypassed_jobs: Array<Record<string, unknown>>;
  bypassed_owners: JobOwnerRef[];
  consents: Record<string, string>;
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

export interface YieldRequeuePreviewRequest {
  target_job_id?: string | null;
}

export interface YieldRequeuePreviewResponse {
  eligible: boolean;
  node_id: string;
  original_job_id: string;
  qos: JobQos;
  original_walltime_minutes: number;
  elapsed_minutes: number;
  remaining_walltime_minutes: number;
  work_dir_exists: boolean;
  script_path_exists: boolean;
  paths_valid: boolean;
  path_error: string | null;
  target_job: SwapJobSummary | null;
  multihop_blocked: boolean;
  bypassed_jobs: SwapJobSummary[];
  bypassed_owners: JobOwnerRef[];
  blocker_message: string | null;
}

export interface YieldRequeueRequest {
  checkpoint_confirmed: boolean;
  target_job_id?: string | null;
}

export interface YieldRequeueResponse {
  ok: boolean;
  node_id: string;
  original_job_id: string;
  new_job: PublicJobView;
  target_job_id: string;
  target_owner: JobOwnerRef;
  qos: JobQos;
  original_walltime_minutes: number;
  remaining_walltime_minutes: number;
  dependency: string | null;
  yield_resume_offset: number;
  applied_nice: number;
  new_queue_position: number | null;
  audit_id: string;
  message: string;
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

export interface ReservationRequestPayload {
  node_id: string;
  gpu_count: number;
  whole_node: boolean;
  collaborators: string[];
  start_time?: string | null;
  duration_hours: number;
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
  active_reservations: ReservationView[];
  upcoming_reservations: ReservationView[];
}

export interface AdminInboxResponse {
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

export interface ReservationReleaseResponse {
  released: boolean;
  node_id: string;
  reservation_name: string;
  audit_id: string;
  acted_notification_ids: string[];
}

export interface AuditLogEntryView {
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

export interface AgentStatusResponse {
  generated_at: string;
  owner: JobOwnerRef;
  auth_scope: AuthScope;
  fleet: FleetStatusResponse;
  my_jobs: PublicJobView[];
  my_running_jobs: PublicJobView[];
  my_pending_jobs: PublicJobView[];
  fairshare: FairshareUserSummary | null;
  unavailable_node_ids: string[];
}

export interface AgentJobExplanationResponse {
  generated_at: string;
  job: PublicJobView;
  raw_slurm: RawSlurmDiagnostics;
  state_explanation: PlainLanguageExplanation;
  fairshare_explanation: string | null;
  fairshare_summary: FairshareUserSummary | null;
  queue_position: number | null;
  estimated_start_at: string | null;
  estimated_window: string | null;
  plain_language_summary: string;
}

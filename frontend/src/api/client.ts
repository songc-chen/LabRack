import type {
  AuthMeResponse,
  FleetStatusResponse,
  HealthResponse,
  JobDetailResponse,
  LogoutResponse,
  NodeStatusView,
  OnboardingGuideResponse,
  PairExchangeResponse,
  QueueResponse,
  RevokeTokenResponse,
  TokenCreateResponse,
  TokenListResponse,
} from "../types/api";

const API_BASE = "/api/v1";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function requestJson<T>(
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
    throw new ApiError(response.status, detail);
  }
  return (await response.json()) as T;
}

function fetchJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  return requestJson<T>(path, { signal });
}

export function fetchHealth(signal?: AbortSignal): Promise<HealthResponse> {
  return fetchJson<HealthResponse>(`${API_BASE}/health`, signal);
}

export function fetchFleet(
  staleNode: string | null,
  signal?: AbortSignal,
): Promise<FleetStatusResponse> {
  const query = staleNode
    ? `?stale_node=${encodeURIComponent(staleNode)}`
    : "";
  return fetchJson<FleetStatusResponse>(`${API_BASE}/fleet${query}`, signal);
}

export function fetchNode(
  nodeId: string,
  staleNode: string | null,
  signal?: AbortSignal,
): Promise<NodeStatusView> {
  const query = staleNode
    ? `?stale_node=${encodeURIComponent(staleNode)}`
    : "";
  return fetchJson<NodeStatusView>(
    `${API_BASE}/nodes/${encodeURIComponent(nodeId)}${query}`,
    signal,
  );
}

export function fetchQueue(signal?: AbortSignal): Promise<QueueResponse> {
  return fetchJson<QueueResponse>(`${API_BASE}/queue`, signal);
}

export function fetchJobDetail(
  nodeId: string,
  jobId: string,
  signal?: AbortSignal,
): Promise<JobDetailResponse> {
  return fetchJson<JobDetailResponse>(
    `${API_BASE}/jobs/${encodeURIComponent(nodeId)}/${encodeURIComponent(jobId)}`,
    signal,
  );
}

export function fetchOnboarding(
  signal?: AbortSignal,
): Promise<OnboardingGuideResponse> {
  return fetchJson<OnboardingGuideResponse>(`${API_BASE}/onboarding`, signal);
}

export function fetchAuthMe(signal?: AbortSignal): Promise<AuthMeResponse> {
  return fetchJson<AuthMeResponse>(`${API_BASE}/auth/me`, signal);
}

export function exchangePairingCode(
  code: string,
  label = "Browser session",
): Promise<PairExchangeResponse> {
  return requestJson<PairExchangeResponse>(`${API_BASE}/auth/pair/exchange`, {
    method: "POST",
    body: JSON.stringify({ code, label }),
  });
}

export function logoutSession(): Promise<LogoutResponse> {
  return requestJson<LogoutResponse>(`${API_BASE}/auth/logout`, {
    method: "POST",
  });
}

export function fetchSessions(
  signal?: AbortSignal,
): Promise<TokenListResponse> {
  return fetchJson<TokenListResponse>(`${API_BASE}/auth/sessions`, signal);
}

export function revokeSession(
  tokenId: string,
): Promise<RevokeTokenResponse> {
  return requestJson<RevokeTokenResponse>(
    `${API_BASE}/auth/sessions/${encodeURIComponent(tokenId)}`,
    { method: "DELETE" },
  );
}

export function createBearerToken(
  scope: "cli" | "agent",
  label: string,
): Promise<TokenCreateResponse> {
  return requestJson<TokenCreateResponse>(`${API_BASE}/auth/tokens`, {
    method: "POST",
    body: JSON.stringify({ scope, label }),
  });
}

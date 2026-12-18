import { useEffect, useState, type FormEvent } from "react";
import { activeLease, fetchLeases, safeLoopbackUrl, writeLease, type LeaseView } from "@/api/leaseClient";
import { formatJobError, JobsApiError } from "@/api/jobsClient";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Pill } from "@/components/ui/pill";
import type { Dictionary } from "@/i18n/dictionary";
import { leaseCopy } from "@/i18n/leases";

type Copy = ReturnType<typeof leaseCopy>;

interface Props {
  dict: Dictionary;
  ownerId?: string | null;
  review?: boolean;
  reviews?: LeaseView[];
  job?: { node_id: string; job_id: string };
  leaseId?: string;
  refreshVersion?: number;
  onChanged?: () => void;
}

function statusLabel(lease: LeaseView, copy: Copy) {
  switch (lease.state) {
    case "running": return copy.running;
    case "queued": return copy.queued;
    case "awaiting_approval": return copy.awaiting;
    case "submitting": return copy.submitting;
    case "releasing": return copy.releasing;
    default: return lease.state;
  }
}

function localDateTime(iso?: string) {
  if (!iso) return "";
  const date = new Date(iso);
  date.setMinutes(date.getMinutes() - date.getTimezoneOffset());
  return date.toISOString().slice(0, 16);
}

function LeaseCard({ lease, copy, review, onChanged }: {
  lease: LeaseView; copy: Copy; review: boolean; onChanged: () => void;
}) {
  const [action, setAction] = useState<"release" | "extension" | null>(null);
  const [count, setCount] = useState(String(lease.gpu_count));
  const requestedMinutes = lease.total_minutes ?? lease.duration_minutes;
  const [minutes, setMinutes] = useState(String(review ? requestedMinutes : lease.duration_minutes));
  const [start, setStart] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const createReview = lease.review_kind === "create";
  const dateLanguage = copy.cpu === "CPU only" ? "en" : "zh";
  const formatDate = (iso: string) => new Date(iso).toLocaleString(dateLanguage);
  const jupyter = lease.jupyter_status === "ready" && !lease.stale ? safeLoopbackUrl(lease.jupyter_url) : null;

  async function mutate(kind: string, payload: object) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await writeLease(payload, lease, kind);
      setAction(null);
      setReason("");
      onChanged();
    } catch (err) {
      setError(formatJobError(err, copy.failure));
      if (err instanceof JobsApiError && err.status === 409) onChanged();
    } finally {
      setBusy(false);
    }
  }

  function decide(decision: "approve" | "deny") {
    const cleanReason = reason.trim();
    if (decision === "deny" && !cleanReason) {
      setError(copy.denyReason);
      return;
    }
    const total = Number(minutes);
    const gpuCount = Number(count);
    if (decision === "approve" && (!minutes || !Number.isInteger(total) || total <= 0 || total > 10080 ||
        (createReview && (!count || !Number.isInteger(gpuCount) || gpuCount < 0)) ||
        (!createReview && total <= lease.duration_minutes))) {
      setError(copy.invalid);
      return;
    }
    const grant = createReview ? {
      ...(gpuCount !== lease.gpu_count && { gpu_count: gpuCount }),
      ...(total !== requestedMinutes && { duration_minutes: total }),
      ...(start && start !== localDateTime(lease.earliest_start) && { earliest_start: new Date(start).toISOString() }),
    } : total !== requestedMinutes ? { total_minutes: total } : {};
    void mutate("decisions", {
      decision, review_id: lease.review_id,
      ...(decision === "approve" && Object.keys(grant).length > 0 && { grant }),
      ...(cleanReason && { reason: cleanReason }),
    });
  }

  function extend(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const total = Number(minutes);
    if (!Number.isInteger(total) || total <= lease.duration_minutes || total > 10080) {
      setError(copy.invalid);
      return;
    }
    void mutate("extensions", { total_minutes: total, ...(reason.trim() && { reason: reason.trim() }) });
  }

  return (
    <article className="grid min-w-0 gap-3 rounded-[12px] border border-hairline bg-surface-subtle p-3 text-[13px]">
      <div className="flex flex-wrap items-center gap-2">
        <strong>{lease.node_id}{lease.job_id && ` · #${lease.job_id}`}</strong>
        {review && <span className="text-text-secondary">{lease.owner_id}</span>}
        <Pill tone={lease.state === "running" && !lease.stale ? "teal" : "amber"}>{statusLabel(lease, copy)}</Pill>
        {lease.stale && <Pill tone="amber">{copy.stale}</Pill>}
      </div>
      <div className="flex flex-wrap gap-2 text-text-secondary tabular-nums">
        <span>{lease.gpu_count ? `${lease.gpu_count} ${copy.gpu}` : copy.cpu} · {lease.duration_minutes} min</span>
        {lease.ends_at && <span>{copy.ends} {formatDate(lease.ends_at)}</span>}
        {lease.review_kind === "extension" && <span>{copy.pendingExtension} · {lease.total_minutes} min</span>}
        {lease.wait_reason && <span className="break-words">{lease.wait_reason === "future_start" ? `${copy.start} ${formatDate(lease.earliest_start)}` : lease.wait_reason}</span>}
      </div>
      {review ? (
        <>
          {(createReview ? lease.reason : lease.review_reason) &&
            <p className="m-0 break-words text-text-secondary">{createReview ? lease.reason : lease.review_reason}</p>}
          {lease.actions.includes("decisions") && !lease.stale && (
            <>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {createReview && <label className="grid gap-1">{copy.gpu}<Input type="number" min={0} value={count} onChange={(event) => setCount(event.target.value)} /></label>}
                <label className="grid gap-1">{createReview ? copy.duration : copy.total}<Input type="number" min={1} max={10080} value={minutes} onChange={(event) => setMinutes(event.target.value)} /></label>
                {createReview && <label className="grid min-w-0 gap-1">{copy.start}<Input type="datetime-local" value={start || localDateTime(lease.earliest_start)} onChange={(event) => setStart(event.target.value)} /></label>}
                <label className="grid gap-1">{copy.reviewReason}<Input value={reason} onChange={(event) => setReason(event.target.value)} /></label>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button type="button" size="sm" disabled={busy} onClick={() => decide("approve")}>{copy.approve}</Button>
                <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => decide("deny")}>{copy.deny}</Button>
              </div>
            </>
          )}
        </>
      ) : (
        <>
          {lease.state === "running" && (
            <div className="flex flex-wrap items-center gap-2 text-text-secondary">
              {lease.ssh && !lease.stale && <code>{lease.ssh}</code>}
              {jupyter ? <a href={jupyter} className="font-medium text-tone-teal underline">{copy.ready} · {copy.openJupyter}</a> :
                <span>{lease.jupyter_status === "disabled" ? copy.disabled : copy.unavailable}</span>}
            </div>
          )}
          {!lease.stale && (
            <div className="flex flex-wrap gap-2">
              {lease.actions.includes("extensions") && action !== "extension" &&
                <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => { setMinutes(""); setReason(""); setAction("extension"); }}>{copy.extend}</Button>}
              {lease.actions.includes("release") && <Button type="button" size="sm" variant="secondary" disabled={busy}
                onClick={() => action === "release" ? void mutate("release", {}) : setAction("release")}>
                {action === "release" ? copy.confirm : copy.release}
              </Button>}
              {action && <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setAction(null)}>{copy.cancel}</Button>}
            </div>
          )}
          {action === "extension" && !lease.stale && lease.actions.includes("extensions") && (
            <form onSubmit={extend} className="grid gap-2 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
              <label className="grid gap-1">{copy.total}<Input type="number" min={lease.duration_minutes + 1} max={10080} value={minutes} required onChange={(event) => setMinutes(event.target.value)} /></label>
              <label className="grid gap-1">{copy.approvalReason}<Input value={reason} onChange={(event) => setReason(event.target.value)} required={Number(minutes) > 120 || lease.gpu_count > 1} /></label>
              <Button type="submit" size="sm" disabled={busy}>{copy.extendRequest}</Button>
            </form>
          )}
        </>
      )}
      {error && <pre role="alert" className="m-0 whitespace-pre-wrap break-words rounded-[8px] bg-tone-red-soft p-2 text-tone-red">{error}</pre>}
    </article>
  );
}

export function LeasePanel({ dict, ownerId, review = false, reviews, job, leaseId, refreshVersion, onChanged }: Props) {
  const copy = leaseCopy(dict);
  const [rows, setRows] = useState<LeaseView[]>([]);
  const [reload, setReload] = useState(0);
  const jobId = job?.job_id;
  const nodeId = job?.node_id;
  useEffect(() => {
    if (review || !ownerId) return;
    const controller = new AbortController();
    async function update() {
      try {
        const response = await fetchLeases(controller.signal);
        if (!controller.signal.aborted) setRows(response.leases);
      } catch (err) {
        if (controller.signal.aborted) return;
        if (err instanceof JobsApiError && [401, 403, 404].includes(err.status)) {
          setRows([]);
        } else {
          setRows((previous) => previous.map((row) => ({ ...row, stale: true })));
        }
      }
    }
    void update();
    const timer = window.setInterval(() => void update(), 6000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [ownerId, review, reload, refreshVersion]);

  const visible = (review ? reviews ?? [] : rows).filter((lease) => activeLease(lease) &&
    (review ? Boolean(lease.review_id) : Boolean(ownerId && lease.owner_id === ownerId)) &&
    (!jobId || (lease.job_id === jobId && lease.node_id === nodeId)) &&
    (!leaseId || lease.lease_id === leaseId));
  if (!visible.length) return null;
  return (
    <section aria-label={review ? copy.reviews : copy.title} className="grid min-w-0 gap-3 rounded-[var(--radius-lg)] border border-hairline bg-surface p-4">
      {!job && !leaseId && <h2 className="m-0 text-[15px] font-semibold">{review ? copy.reviews : copy.title}</h2>}
      {visible.map((lease) => <LeaseCard key={`${lease.lease_id}:${lease.review_id ?? ""}`} lease={lease} copy={copy} review={review} onChanged={() => {
        setReload((current) => current + 1);
        onChanged?.();
      }} />)}
    </section>
  );
}

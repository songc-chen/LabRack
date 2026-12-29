import { useEffect, useState } from "react";
import { Check } from "lucide-react";
import { activeLease, fetchLeases, recoverLease, safeLoopbackUrl, writeLease, type LeaseView } from "@/api/leaseClient";
import { formatJobError, JobsApiError } from "@/api/jobsClient";
import { LeaseExtensionForm } from "@/components/ExtensionForm";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Pill } from "@/components/ui/pill";
import type { Dictionary } from "@/i18n/dictionary";
import { leaseCopy } from "@/i18n/leases";
import type { NodeStatusView } from "@/types/api";
import { exactDuration, formatLeaseExtensionDelta } from "@/utils/extension";

type Copy = ReturnType<typeof leaseCopy>;

interface Props {
  dict: Dictionary;
  ownerId?: string | null;
  review?: boolean;
  stalled?: boolean;
  reviews?: LeaseView[];
  job?: { node_id: string; job_id: string };
  nodes?: NodeStatusView[];
  leaseId?: string;
  refreshVersion?: number;
  onNotice?: (message: string) => void;
  onChanged?: () => void;
}

function statusLabel(lease: LeaseView, copy: Copy) {
  if (lease.state === "submitting" && lease.stale) return copy.verificationPending;
  switch (lease.state) {
    case "running": return copy.running;
    case "queued": return copy.queued;
    case "awaiting_approval": return copy.awaiting;
    case "submitting": return copy.submitting;
    case "releasing": return copy.releasing;
    default: return lease.state;
  }
}

function formatStalledDuration(seconds: number | null | undefined): string | null {
  if (seconds == null || seconds < 0) return null;
  if (seconds < 60) return `${seconds}s`;
  const mins = Math.floor(seconds / 60);
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem ? `${hrs}h ${rem}m` : `${hrs}h`;
}

function localDateTime(iso?: string) {
  if (!iso) return "";
  const date = new Date(iso);
  date.setMinutes(date.getMinutes() - date.getTimezoneOffset());
  return date.toISOString().slice(0, 16);
}

function LeaseCard({ lease, dict, copy, node, review, stalled, hasSiblingRunningOnNode = false, onNotice, onChanged }: {
  lease: LeaseView; dict: Dictionary; copy: Copy; node?: NodeStatusView | null; review: boolean; stalled: boolean; hasSiblingRunningOnNode?: boolean; onNotice?: (message: string) => void; onChanged: () => void;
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
  const leaseClass = lease.lease_class ?? (lease.qos === "priority" ? "priority" : "dev");
  const isVerificationPending = lease.state === "submitting" && lease.stale;
  const elapsedLabel = formatStalledDuration(lease.elapsed_stalled_seconds);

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

  async function handleRecover(resolution: "auto" | "rebind" | "reopen") {
    if (busy) return;
    const cleanReason = reason.trim();
    if (!cleanReason) {
      setError(copy.recoverReasonRequired);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await recoverLease(lease, { reason: cleanReason, resolution });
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
    if (decision === "approve" && (!minutes || !Number.isInteger(total) || total <= 0 ||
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

  return (
    <article className="grid min-w-0 gap-3 rounded-[12px] border border-hairline bg-surface-subtle p-3 text-[13px]">
      <div className="flex flex-wrap items-center gap-2">
        <strong>{lease.node_id}{lease.job_id && ` · #${lease.job_id}`}</strong>
        <code className="text-[11.5px] text-text-tertiary">{lease.lease_id.slice(0, 8)}</code>
        <Pill tone={leaseClass === "priority" ? "purple" : "teal"} size="sm">
          {leaseClass === "priority" ? copy.classPriority : copy.classDev}
        </Pill>
        {(review || stalled) && <span className="text-text-secondary">{lease.owner_id}</span>}
        <Pill tone={lease.state === "running" && !lease.stale ? "teal" : "amber"}>{statusLabel(lease, copy)}</Pill>
        {lease.stale && !isVerificationPending && <Pill tone="amber">{copy.stale}</Pill>}
      </div>
      <div className="flex flex-wrap gap-2 text-text-secondary tabular-nums">
        <span>{lease.gpu_count ? `${lease.gpu_count} ${copy.gpu}` : copy.cpu} · {exactDuration(lease.duration_minutes, dict.locale)}</span>
        {lease.ends_at && <span>{copy.ends} {formatDate(lease.ends_at)}</span>}
        {lease.review_kind === "extension" && (() => {
          const delta = formatLeaseExtensionDelta(
            lease.duration_minutes,
            lease.total_minutes,
            lease.requested_additional_minutes,
            dict.locale,
          );
          return <span>{copy.pendingExtension}{delta ? ` · ${delta}` : ""}</span>;
        })()}
        {lease.wait_reason && <span className="break-words">{lease.wait_reason === "future_start" ? `${copy.start} ${formatDate(lease.earliest_start)}` : lease.wait_reason}</span>}
      </div>
      {stalled ? (
        <>
          <div className="grid gap-1.5 rounded-[8px] border border-hairline bg-surface p-2.5 text-[12px] text-text-secondary">
            {(() => {
              const orig = lease.requested_terms;
              const origGpus = typeof orig?.gpu_count === "number" ? orig.gpu_count : lease.gpu_count;
              const origMins = typeof orig?.duration_minutes === "number" ? orig.duration_minutes : lease.duration_minutes;
              const origReason = typeof orig?.reason === "string" ? orig.reason : lease.reason;
              return (
                <div className="break-words">
                  <strong className="text-foreground">{copy.originalTerms}:</strong>{" "}
                  {origGpus ? `${origGpus} ${copy.gpu}` : copy.cpu} · {origMins} min
                  {origReason ? ` · ${origReason}` : ""}
                </div>
              );
            })()}
            {elapsedLabel && (
              <div><strong className="text-foreground">{copy.stalledElapsed}:</strong> {elapsedLabel}</div>
            )}
            {lease.last_observation_at && (
              <div><strong className="text-foreground">{copy.lastObservation}:</strong> {formatDate(lease.last_observation_at)}</div>
            )}
            {lease.last_decision && (
              <div>
                <strong className="text-foreground">{copy.priorDecision}:</strong>{" "}
                {lease.last_decision.decision === "approve" ? copy.approved : copy.denied} ({lease.last_decision.actor_id} · {formatDate(lease.last_decision.decided_at)})
              </div>
            )}
            {lease.refusal_evidence ? (
              <div className="break-words text-tone-amber">
                <strong className="text-foreground">{copy.recordedRefusal}:</strong>{" "}
                {lease.refusal_evidence.conflict_job_id
                  ? `${copy.conflictLabel} #${lease.refusal_evidence.conflict_job_id} (${lease.refusal_evidence.conflict_qos ?? ""}) · `
                  : ""}
                {lease.refusal_evidence.reason}
              </div>
            ) : (
              <div><strong className="text-foreground">{copy.recordedRefusal}:</strong> {copy.noRecordedRefusal}</div>
            )}
          </div>
          {lease.actions.includes("recover") && (
            <>
              <label className="grid gap-1">
                {copy.recoverReason}
                <Input value={reason} onChange={(event) => setReason(event.target.value)} />
              </label>
              <div className="flex flex-wrap gap-2">
                <Button type="button" size="sm" disabled={busy} onClick={() => void handleRecover("auto")}>
                  {copy.recoverAuto}
                </Button>
                <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void handleRecover("rebind")}>
                  {copy.recoverRebind}
                </Button>
                {lease.refusal_evidence && (
                  <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void handleRecover("reopen")}>
                    {copy.recoverReopen}
                  </Button>
                )}
              </div>
            </>
          )}
        </>
      ) : review ? (
        <>
          {(createReview ? lease.reason : lease.review_reason) &&
            <p className="m-0 break-words text-text-secondary">{createReview ? lease.reason : lease.review_reason}</p>}
          {lease.actions.includes("decisions") && !lease.stale && (
            <>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {createReview && <label className="grid gap-1">{copy.gpu}<Input type="number" min={0} value={count} onChange={(event) => setCount(event.target.value)} /></label>}
                <label className="grid gap-1">{createReview ? copy.duration : copy.total}<Input type="number" min={1} value={minutes} onChange={(event) => setMinutes(event.target.value)} /></label>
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
          {isVerificationPending && (
            <p className="m-0 rounded-[8px] bg-tone-amber-soft px-2.5 py-2 text-[12px] text-tone-amber">
              {copy.verificationPendingBody}
            </p>
          )}
          {lease.state === "running" && (
            <div className="flex flex-wrap items-center gap-2 text-text-secondary">
              {hasSiblingRunningOnNode && (
                <span className="text-[11.5px] text-text-tertiary">{copy.multipleRunningHint}</span>
              )}
              {!lease.stale && (hasSiblingRunningOnNode || lease.ssh) && (
                <code>{hasSiblingRunningOnNode ? `lab dev --lease ${lease.lease_id}` : lease.ssh}</code>
              )}
              {jupyter ? <a href={jupyter} className="font-medium text-tone-teal underline">{copy.ready} · {copy.openJupyter}</a> :
                <span>{lease.jupyter_status === "disabled" ? copy.disabled : copy.unavailable}</span>}
            </div>
          )}
          {!lease.stale && (
            <div className="flex flex-wrap gap-2">
              {lease.actions.includes("extensions") && action !== "extension" &&
                <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => { setError(null); setAction("extension"); }}>{copy.extend}</Button>}
              {lease.actions.includes("release") && <Button type="button" size="sm" variant="secondary" disabled={busy}
                onClick={() => action === "release" ? void mutate("release", {}) : setAction("release")}>
                {action === "release" ? copy.confirm : copy.release}
              </Button>}
              {action === "release" && <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setAction(null)}>{copy.cancel}</Button>}
            </div>
          )}
          {action === "extension" && !lease.stale && lease.actions.includes("extensions") && (
            <div className="border-t border-hairline pt-2.5">
              <LeaseExtensionForm
                lease={lease}
                node={node}
                dict={dict}
                onCancel={() => setAction(null)}
                onSubmitted={(message) => {
                  setAction(null);
                  onNotice?.(message);
                  onChanged();
                }}
                onRefresh={onChanged}
              />
            </div>
          )}
        </>
      )}
      {error && <pre role="alert" className="m-0 whitespace-pre-wrap break-words rounded-[8px] bg-tone-red-soft p-2 text-tone-red">{error}</pre>}
    </article>
  );
}

export function LeasePanel({ dict, ownerId, review = false, stalled = false, reviews, job, nodes, leaseId, refreshVersion, onNotice, onChanged }: Props) {
  const copy = leaseCopy(dict);
  const [rows, setRows] = useState<LeaseView[]>([]);
  const [reload, setReload] = useState(0);
  const [localNotice, setLocalNotice] = useState<string | null>(null);
  const jobId = job?.job_id;
  const nodeId = job?.node_id;
  useEffect(() => {
    setLocalNotice(null);
  }, [jobId, nodeId, leaseId]);
  useEffect(() => {
    if (review || stalled || !ownerId) return;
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
  }, [ownerId, review, stalled, reload, refreshVersion]);

  const visible = (review || stalled ? reviews ?? [] : rows).filter((lease) => activeLease(lease) &&
    (stalled ? (lease.state === "submitting" && lease.stale) : review ? Boolean(lease.review_id) : Boolean(ownerId && lease.owner_id === ownerId)) &&
    (!jobId || (lease.job_id === jobId && lease.node_id === nodeId)) &&
    (!leaseId || lease.lease_id === leaseId));
  if (!visible.length) return null;
  const heading = stalled ? copy.stalledTitle : review ? copy.reviews : copy.title;
  const handleNotice = (message: string) => {
    if (onNotice) {
      onNotice(message);
    } else {
      setLocalNotice(message);
    }
  };
  return (
    <section aria-label={heading} className="grid min-w-0 gap-3 rounded-[var(--radius-lg)] border border-hairline bg-surface p-4">
      {!job && !leaseId && <h2 className="m-0 text-[15px] font-semibold">{heading}</h2>}
      {localNotice && (
        <div
          className="flex items-center gap-2 rounded-[10px] bg-tone-green-soft px-3 py-2 text-[12.5px] font-[550] text-tone-green"
          role="status"
        >
          <Check size={15} aria-hidden="true" className="shrink-0" />
          <span>{localNotice}</span>
        </div>
      )}
      {visible.map((lease) => {
        const siblingRunning = !review && !stalled && rows.filter(
          (item) => item.node_id === lease.node_id && item.owner_id === lease.owner_id && item.state === "running" && !item.stale,
        ).length > 1;
        const resolvedNode = nodes?.find((item) => item.node_id === lease.node_id) ?? null;
        return <LeaseCard key={`${lease.lease_id}:${lease.review_id ?? ""}`} lease={lease} dict={dict} copy={copy} node={resolvedNode} review={review} stalled={stalled} hasSiblingRunningOnNode={siblingRunning} onNotice={handleNotice} onChanged={() => {
          setReload((current) => current + 1);
          onChanged?.();
        }} />;
      })}
    </section>
  );
}

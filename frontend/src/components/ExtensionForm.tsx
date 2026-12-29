import { useId, useRef, useState, type FormEvent } from "react";
import { ChevronDown } from "lucide-react";
import { AdminApiError, submitPriorityRequest } from "@/api/adminClient";
import { formatJobError, JobsApiError } from "@/api/jobsClient";
import { extendLease, generateIdempotencyKey, type LeaseView } from "@/api/leaseClient";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { Dictionary } from "@/i18n/dictionary";
import type { NodeStatusView, PublicJobView } from "@/types/api";
import {
  durationInUnit, exactDuration, extensionPreview, extraTimeAvailable,
  leaseExtensionPreview, leaseExtraTimeAvailable, MAX_SLURM_MINUTES,
  parseExtraTime, type DurationUnit,
} from "@/utils/extension";
import { formatShortDateTime } from "@/utils/format";

interface SharedProps {
  baseMinutes: number;
  availableMinutes: number;
  baselineKey: string | number;
  noLimit?: boolean;
  previewFor: (extra: number) => { timed: boolean; before: string; after: string };
  dict: Dictionary;
  onSubmit: (extraMinutes: number, note: string) => Promise<string>;
  onCancel: () => void;
  onSubmitted: (message: string) => void;
  onRefresh?: () => void;
  isConflictError: (err: unknown) => boolean;
  formatError: (err: unknown) => string;
}

function IncrementalExtensionForm({
  baseMinutes,
  availableMinutes,
  baselineKey,
  noLimit = false,
  previewFor,
  dict,
  onSubmit,
  onCancel,
  onSubmitted,
  onRefresh,
  isConflictError,
  formatError,
}: SharedProps) {
  const id = useId();
  const [unit, setUnit] = useState<DurationUnit>(availableMinutes > 0 && availableMinutes < 60 ? "m" : "h");
  const [value, setValue] = useState(availableMinutes > 0 && availableMinutes < 60 ? String(availableMinutes) : "1");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [initialBaseline] = useState(baselineKey);
  const explicit = /[a-z天小时分钟半]/i.test(value.normalize("NFKC"));
  const extra = parseExtraTime(value, unit);
  const format = (m: number) => exactDuration(m, dict.locale);
  const invalid = noLimit ? dict.extensionNoLimit
    : availableMinutes === 0 ? dict.extensionUnavailable
    : !extra || extra + baseMinutes > MAX_SLURM_MINUTES ? dict.extensionInvalid
    : extra > availableMinutes ? dict.extensionMax(format(availableMinutes)) : "";
  const preview = extra && !invalid ? previewFor(extra) : null;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!extra || invalid || busy) return;
    const form = event.currentTarget;
    setBusy(true);
    setError("");
    try {
      const message = await onSubmit(extra, note.trim());
      if (form.isConnected) {
        onSubmitted(message);
      } else {
        onRefresh?.();
      }
    } catch (err) {
      if (!form.isConnected) return;
      if (isConflictError(err)) {
        setError(dict.extensionChanged);
        onRefresh?.();
      } else {
        setError(formatError(err));
      }
    } finally {
      if (form.isConnected) {
        setBusy(false);
      }
    }
  }

  return (
    <form className="flex flex-col gap-2.5" onSubmit={submit}>
      <div className="flex flex-col gap-1">
        <label htmlFor={id} className="text-[12.5px] font-semibold text-foreground">
          {dict.extensionTitle}
        </label>
        <div className="relative">
          <Input id={id} className="pr-24 tabular-nums" autoComplete="off" disabled={busy || !availableMinutes}
            value={value} onFocus={(e) => e.target.select()} aria-invalid={!!invalid}
            aria-describedby={id + "-preview"} onChange={(e) => { setValue(e.target.value); setError(""); }} />
          <div className="absolute inset-y-0 right-0 flex items-center">
            <select className="h-full cursor-pointer appearance-none rounded-r-[8px] bg-transparent pr-8 pl-3 text-[13px] font-medium text-text-secondary focus-visible:ring-2 focus-visible:ring-ring"
              aria-label={dict.extensionUnit} value={explicit ? "custom" : unit} disabled={busy || !availableMinutes}
              onChange={(e) => {
                const next = e.target.value as DurationUnit;
                if (explicit) setValue(extra ? durationInUnit(extra, next) : "");
                setUnit(next);
                setError("");
              }}>
              {explicit && <option value="custom" disabled>{dict.extensionCustom}</option>}
              {Object.entries(dict.extensionUnits(Number(value))).map(([key, label]) =>
                <option key={key} value={key}>{label}</option>)}
            </select>
            <ChevronDown size={16} aria-hidden className="pointer-events-none absolute right-3 text-text-secondary" />
          </div>
        </div>
        <div id={id + "-preview"} aria-live="polite" className="text-[12px] text-text-secondary tabular-nums">
          {preview ? <>
            {preview.timed ? dict.extensionDeadline : dict.extensionTotal} {preview.before} →{" "}
            <strong className="font-semibold text-foreground">{preview.after}</strong>
          </> : <span className="text-tone-red">{invalid}</span>}
        </div>
      </div>
      <label className="flex flex-col gap-1">
        <span className="text-[12px] font-semibold text-text-secondary">{dict.extensionNote}</span>
        <Input value={note} disabled={busy} maxLength={500} placeholder={dict.extensionOptional}
          onChange={(e) => setNote(e.target.value)} />
      </label>
      {(error || baselineKey !== initialBaseline) && (
        <div role="alert" className="text-[12px] text-tone-red">{error || dict.extensionChanged}</div>
      )}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" disabled={busy || !!invalid}>
          {busy ? dict.drawerSubmitting : dict.drawerSubmitRequest}
        </Button>
        <Button type="button" variant="secondary" size="sm" disabled={busy} onClick={onCancel}>
          {dict.extensionCancel}
        </Button>
      </div>
    </form>
  );
}

interface Props {
  job: PublicJobView;
  node: NodeStatusView;
  dict: Dictionary;
  onCancel: () => void;
  onSubmitted: (message: string) => void;
  onRefresh?: () => void;
}

export function ExtensionForm({ job, node, dict, onCancel, onSubmitted, onRefresh }: Props) {
  const available = extraTimeAvailable(job, node);
  const format = (m: number) => exactDuration(m, dict.locale);

  return (
    <IncrementalExtensionForm
      baseMinutes={job.walltime_limit_minutes}
      availableMinutes={available}
      baselineKey={job.walltime_limit_minutes}
      noLimit={job.walltime_limit_is_finite === false}
      previewFor={(extra) => extensionPreview(job, extra, dict.locale)}
      dict={dict}
      onCancel={onCancel}
      onSubmitted={onSubmitted}
      onRefresh={onRefresh}
      isConflictError={(err) => err instanceof AdminApiError && err.status === 409}
      formatError={(err) => (err instanceof Error ? err.message : dict.extensionInvalid)}
      onSubmit={async (extra, note) => {
        const result = await submitPriorityRequest({
          node_id: node.node_id,
          job_id: job.job_id,
          requested_qos: null,
          expected_walltime_minutes: job.walltime_limit_minutes,
          additional_minutes: extra,
          reason: note,
        });
        return dict.extensionPending(
          format(extra),
          format(result.requested_walltime_minutes ?? job.walltime_limit_minutes + extra),
        );
      }}
    />
  );
}

interface LeaseExtensionProps {
  lease: LeaseView;
  node?: NodeStatusView | null;
  dict: Dictionary;
  onCancel: () => void;
  onSubmitted: (message: string) => void;
  onRefresh?: () => void;
}

export function LeaseExtensionForm({
  lease,
  node,
  dict,
  onCancel,
  onSubmitted,
  onRefresh,
}: LeaseExtensionProps) {
  const available = leaseExtraTimeAvailable(lease, node);
  const format = (m: number) => exactDuration(m, dict.locale);
  const attemptRef = useRef<{ signature: string; key: string } | null>(null);

  return (
    <IncrementalExtensionForm
      baseMinutes={lease.duration_minutes}
      availableMinutes={available}
      baselineKey={`${lease.duration_minutes}:${lease.version}`}
      previewFor={(extra) => leaseExtensionPreview(lease, extra, dict.locale)}
      dict={dict}
      onCancel={onCancel}
      onSubmitted={onSubmitted}
      onRefresh={onRefresh}
      isConflictError={(err) => err instanceof JobsApiError && err.status === 409}
      formatError={(err) => formatJobError(err, dict.extensionInvalid)}
      onSubmit={async (extra, note) => {
        const signature = `${lease.lease_id}:${lease.version}:${extra}:${note}`;
        if (!attemptRef.current || attemptRef.current.signature !== signature) {
          attemptRef.current = { signature, key: generateIdempotencyKey() };
        }
        const updated = await extendLease(lease, {
          additional_minutes: extra,
          reason: note,
          idempotencyKey: attemptRef.current.key,
        });
        attemptRef.current = null;
        if (updated.review_kind === "extension") {
          return dict.extensionPending(
            format(extra),
            format(updated.total_minutes ?? lease.duration_minutes + extra),
          );
        }
        const target = updated.ends_at
          ? formatShortDateTime(updated.ends_at, dict.locale)
          : format(updated.duration_minutes);
        return dict.extensionApplied(format(extra), target);
      }}
    />
  );
}

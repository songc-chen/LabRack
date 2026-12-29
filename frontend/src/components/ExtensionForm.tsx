import { useId, useState, type FormEvent } from "react";
import { ChevronDown } from "lucide-react";
import { AdminApiError, submitPriorityRequest } from "@/api/adminClient";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { Dictionary } from "@/i18n/dictionary";
import type { NodeStatusView, PublicJobView } from "@/types/api";
import {
  durationInUnit, exactDuration, extensionPreview, extraTimeAvailable, MAX_SLURM_MINUTES,
  parseExtraTime, type DurationUnit,
} from "@/utils/extension";

interface Props {
  job: PublicJobView;
  node: NodeStatusView;
  dict: Dictionary;
  onCancel: () => void;
  onSubmitted: (message: string) => void;
  onRefresh?: () => void;
}

export function ExtensionForm({ job, node, dict, onCancel, onSubmitted, onRefresh }: Props) {
  const id = useId();
  const available = extraTimeAvailable(job, node);
  const [unit, setUnit] = useState<DurationUnit>(available < 60 ? "m" : "h");
  const [value, setValue] = useState(available < 60 ? String(available) : "1");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const base = job.walltime_limit_minutes;
  const [initialBase] = useState(base);
  const explicit = /[a-z天小时分钟半]/i.test(value.normalize("NFKC"));
  const extra = parseExtraTime(value, unit);
  const format = (m: number) => exactDuration(m, dict.locale);
  const invalid = job.walltime_limit_is_finite === false ? dict.extensionNoLimit
    : available === 0 ? dict.extensionUnavailable
    : !extra || extra + base > MAX_SLURM_MINUTES ? dict.extensionInvalid
    : extra > available ? dict.extensionMax(format(available)) : "";
  const preview = extra && !invalid ? extensionPreview(job, extra, dict.locale) : null;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!extra || invalid || busy) return;
    const form = event.currentTarget;
    setBusy(true);
    setError("");
    try {
      const result = await submitPriorityRequest({
        node_id: node.node_id, job_id: job.job_id, requested_qos: null,
        expected_walltime_minutes: base, additional_minutes: extra, reason: note.trim(),
      });
      if (form.isConnected) {
        onSubmitted(dict.extensionPending(format(extra), format(result.requested_walltime_minutes ?? base + extra)));
      } else {
        onRefresh?.();
      }
    } catch (err) {
      if (err instanceof AdminApiError && err.status === 409) {
        setError(dict.extensionChanged);
        onRefresh?.();
      } else {
        setError(err instanceof Error ? err.message : dict.extensionInvalid);
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="flex flex-col gap-2.5" onSubmit={submit}>
      <div className="flex flex-col gap-1">
        <label htmlFor={id} className="text-[12.5px] font-semibold text-foreground">
          {dict.extensionTitle}
        </label>
        <div className="relative">
          <Input id={id} className="pr-24 tabular-nums" autoComplete="off" disabled={busy || !available}
            value={value} onFocus={(e) => e.target.select()} aria-invalid={!!invalid}
            aria-describedby={id + "-preview"} onChange={(e) => { setValue(e.target.value); setError(""); }} />
          <div className="absolute inset-y-0 right-0 flex items-center">
            <select className="h-full cursor-pointer appearance-none rounded-r-[8px] bg-transparent pr-8 pl-3 text-[13px] font-medium text-text-secondary focus-visible:ring-2 focus-visible:ring-ring"
              aria-label={dict.extensionUnit} value={explicit ? "custom" : unit} disabled={busy || !available}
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
      {(error || base !== initialBase) && (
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

import { useEffect, useMemo, useState } from "react";
import { AlertTriangle, CalendarClock, Sparkles, X } from "lucide-react";
import type {
  AdminDrainPreview,
  AdminMaintenanceCreateRequest,
  AdminMaintenanceWindowView,
} from "@/api/adminClient";
import {
  formatFullDateTime,
  formatUsageMinutes,
} from "@/components/AdminUsageOverview";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";

const DURATION_PRESETS = [
  { minutes: 30, label: "30m" },
  { minutes: 60, label: "1h" },
  { minutes: 120, label: "2h" },
  { minutes: 240, label: "4h" },
  { minutes: 480, label: "8h" },
  { minutes: 1440, label: "1d" },
];

export const MIN_MAINT_DURATION_MINUTES = 15;
export const MAX_MAINT_DURATION_MINUTES = 10080;

export function formatMaintenanceRange(
  startIso: string,
  endIso: string,
): string {
  const s = new Date(startIso);
  const e = new Date(endIso);
  if (Number.isNaN(s.getTime()) || Number.isNaN(e.getTime())) {
    return `${startIso} → ${endIso}`;
  }
  const pad = (n: number) => String(n).padStart(2, "0");
  const sDate = `${s.getFullYear()}-${pad(s.getMonth() + 1)}-${pad(s.getDate())}`;
  const sTime = `${pad(s.getHours())}:${pad(s.getMinutes())}`;
  const eDate = `${e.getFullYear()}-${pad(e.getMonth() + 1)}-${pad(e.getDate())}`;
  const eTime = `${pad(e.getHours())}:${pad(e.getMinutes())}`;
  return sDate === eDate
    ? `${sDate} ${sTime} → ${eTime}`
    : `${sDate} ${sTime} → ${eDate} ${eTime}`;
}

function toDatetimeLocalValue(date: Date): string {
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function roundUpTo5Min(date: Date): Date {
  const ms = 5 * 60 * 1000;
  return new Date(Math.ceil(date.getTime() / ms) * ms);
}

export function defaultMaintenanceStartLocal(
  node: AdminDrainPreview,
  nowMs = Date.now(),
): string {
  if (node.estimated_drain_finish_at && node.running_jobs.length > 0) {
    const drainDate = new Date(node.estimated_drain_finish_at);
    if (!Number.isNaN(drainDate.getTime()) && drainDate.getTime() > nowMs + 5 * 60 * 1000) {
      return toDatetimeLocalValue(roundUpTo5Min(drainDate));
    }
  }
  return toDatetimeLocalValue(roundUpTo5Min(new Date(nowMs + 15 * 60 * 1000)));
}

export function validateMaintenanceInput(
  startLocal: string,
  durationMinutes: number,
  reason: string,
  dict: Dictionary,
  nowMs = Date.now(),
):
  | { ok: true; payload: AdminMaintenanceCreateRequest }
  | { ok: false; error: string } {
  const startDate = new Date(startLocal);
  if (!startLocal || Number.isNaN(startDate.getTime())) {
    return { ok: false, error: dict.adminMaintErrStartInvalid };
  }
  if (startDate.getTime() <= nowMs) {
    return { ok: false, error: dict.adminMaintErrStartPast };
  }
  if (
    !Number.isInteger(durationMinutes) ||
    durationMinutes < MIN_MAINT_DURATION_MINUTES ||
    durationMinutes > MAX_MAINT_DURATION_MINUTES
  ) {
    return { ok: false, error: dict.adminMaintErrDurationRange };
  }
  const cleanReason = reason.replace(/[\r\n\t\x00-\x1f]+/g, " ").trim();
  if (!cleanReason || cleanReason.length > 200) {
    return { ok: false, error: dict.adminMaintErrReasonRequired };
  }
  return {
    ok: true,
    payload: {
      start_time: startDate.toISOString(),
      duration_minutes: durationMinutes,
      reason: cleanReason,
    },
  };
}

export interface ScheduleMaintenanceModalProps {
  node: AdminDrainPreview | null;
  dict: Dictionary;
  submitting: boolean;
  serverError: string | null;
  workingLabel: string;
  cancelLabel: string;
  onClose: () => void;
  onSubmit: (nodeId: string, payload: AdminMaintenanceCreateRequest) => void;
}

export function ScheduleMaintenanceModal({
  node,
  dict,
  submitting,
  serverError,
  workingLabel,
  cancelLabel,
  onClose,
  onSubmit,
}: ScheduleMaintenanceModalProps) {
  const [startLocal, setStartLocal] = useState("");
  const [durationMinutes, setDurationMinutes] = useState<number>(120);
  const [reason, setReason] = useState("");
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    if (!node) return;
    setStartLocal(defaultMaintenanceStartLocal(node));
    setDurationMinutes(120);
    setReason("");
    setLocalError(null);
  }, [node]);

  const previewEndIso = useMemo(() => {
    if (!startLocal) return null;
    const startDate = new Date(startLocal);
    if (Number.isNaN(startDate.getTime())) return null;
    if (
      !Number.isFinite(durationMinutes) ||
      durationMinutes < MIN_MAINT_DURATION_MINUTES ||
      durationMinutes > MAX_MAINT_DURATION_MINUTES
    ) {
      return null;
    }
    return new Date(startDate.getTime() + durationMinutes * 60000).toISOString();
  }, [startLocal, durationMinutes]);

  const applySuggestedStart = () => {
    if (!node) return;
    setStartLocal(defaultMaintenanceStartLocal(node));
    setLocalError(null);
  };

  const applyPresetClock = (fixedHour: number) => {
    const base = new Date();
    base.setHours(fixedHour, 0, 0, 0);
    if (base.getTime() <= Date.now() + 5 * 60000) {
      base.setDate(base.getDate() + 1);
    }
    setStartLocal(toDatetimeLocalValue(base));
    setLocalError(null);
  };

  const handleConfirm = () => {
    if (!node || submitting) return;
    const check = validateMaintenanceInput(
      startLocal,
      durationMinutes,
      reason,
      dict,
    );
    if (!check.ok) {
      setLocalError(check.error);
      return;
    }
    setLocalError(null);
    onSubmit(node.node_id, check.payload);
  };

  const displayError = localError ?? serverError;

  return (
    <Dialog open={Boolean(node)} onOpenChange={(open) => !open && !submitting && onClose()}>
      <DialogContent showCloseButton={false} className="gap-0 overflow-hidden p-0">
        {node && (
          <>
            <DialogHeader className="flex flex-row items-center justify-between gap-3 border-b border-hairline px-6 py-4 text-left">
              <div className="flex items-center gap-2.5">
                <span className="grid size-8 shrink-0 place-items-center rounded-[10px] bg-tone-purple-soft text-tone-purple">
                  <CalendarClock size={16} aria-hidden="true" />
                </span>
                <div>
                  <DialogTitle className="text-[16.5px] font-[650] tracking-[-0.015em]">
                    {dict.adminMaintModalTitle}
                  </DialogTitle>
                  <div className="mt-0.5 flex items-center gap-1.5 text-[12px] text-text-secondary">
                    <span>{node.display_name}</span>
                    <span className="font-mono text-text-tertiary">
                      ({node.node_id})
                    </span>
                  </div>
                </div>
              </div>
              <Button
                type="button"
                variant="outline"
                size="icon"
                disabled={submitting}
                onClick={onClose}
                aria-label={cancelLabel}
                title={cancelLabel}
              >
                <X size={15} />
              </Button>
            </DialogHeader>

            <div className="flex flex-col gap-4 px-6 py-5">
              <p className="m-0 text-[12.5px] leading-relaxed text-text-secondary">
                {dict.adminMaintModalDesc}
              </p>

              {/* Suggested post-drain reference hint */}
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-[11px] border border-hairline bg-surface-subtle px-3.5 py-2.5 text-[12px]">
                <div className="flex items-center gap-2 text-text-secondary tabular-nums">
                  <Sparkles
                    size={13.5}
                    className="shrink-0 text-tone-purple"
                    aria-hidden="true"
                  />
                  {node.estimated_drain_finish_at && node.running_jobs.length > 0 ? (
                    <span>
                      {dict.adminMaintSuggestedDrainPrefix}
                      <strong className="font-semibold text-foreground">
                        {formatFullDateTime(node.estimated_drain_finish_at)}
                      </strong>
                      <span className="text-text-tertiary">
                        {" "}
                        ({formatUsageMinutes(node.estimated_drain_minutes)})
                      </span>
                    </span>
                  ) : (
                    <span>{dict.adminMaintSuggestedIdleHint}</span>
                  )}
                </div>
                {node.estimated_drain_finish_at && node.running_jobs.length > 0 && (
                  <button
                    type="button"
                    onClick={applySuggestedStart}
                    className="cursor-pointer rounded-full border-0 bg-tone-purple-soft px-2.5 py-1 text-[11.5px] font-semibold text-tone-purple transition-opacity hover:opacity-85"
                  >
                    {dict.adminMaintUsePostDrainBtn}
                  </button>
                )}
              </div>

              {/* Start time + quick clock presets */}
              <div className="flex flex-col gap-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label
                    htmlFor="admin-maint-start"
                    className="text-[12px] font-semibold text-text-secondary"
                  >
                    {dict.adminMaintStartLabel}
                  </label>
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      onClick={() => applyPresetClock(22)}
                      className="cursor-pointer rounded-full border border-hairline bg-surface-subtle px-2 py-0.5 text-[11px] text-text-secondary hover:border-strong hover:text-foreground"
                    >
                      {dict.adminMaintPresetTonight}
                    </button>
                    <button
                      type="button"
                      onClick={() => applyPresetClock(1)}
                      className="cursor-pointer rounded-full border border-hairline bg-surface-subtle px-2 py-0.5 text-[11px] text-text-secondary hover:border-strong hover:text-foreground"
                    >
                      {dict.adminMaintPresetEarlyMorning}
                    </button>
                  </div>
                </div>
                <Input
                  id="admin-maint-start"
                  type="datetime-local"
                  value={startLocal}
                  onChange={(e) => {
                    setStartLocal(e.target.value);
                    setLocalError(null);
                  }}
                  className="h-9 text-[12.5px] tabular-nums"
                />
              </div>

              {/* Duration presets + custom minutes */}
              <div className="flex flex-col gap-2">
                <div className="flex items-center justify-between">
                  <span className="text-[12px] font-semibold text-text-secondary">
                    {dict.adminMaintDurationLabel}
                  </span>
                  <span className="text-[11.5px] text-text-tertiary tabular-nums">
                    {formatUsageMinutes(durationMinutes)} ({durationMinutes}m)
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {DURATION_PRESETS.map((preset) => {
                    const active = durationMinutes === preset.minutes;
                    return (
                      <button
                        key={preset.minutes}
                        type="button"
                        aria-pressed={active}
                        onClick={() => {
                          setDurationMinutes(preset.minutes);
                          setLocalError(null);
                        }}
                        className={cn(
                          "cursor-pointer rounded-full border px-2.5 py-1 text-[12px] font-medium tabular-nums transition-colors",
                          active
                            ? "border-tone-blue-solid bg-tone-blue-soft text-tone-blue"
                            : "border-hairline bg-surface-subtle text-text-secondary hover:border-strong hover:text-foreground",
                        )}
                      >
                        {preset.label}
                      </button>
                    );
                  })}
                  <div className="ml-auto flex items-center gap-1.5">
                    <Input
                      type="number"
                      min={MIN_MAINT_DURATION_MINUTES}
                      max={MAX_MAINT_DURATION_MINUTES}
                      value={Number.isFinite(durationMinutes) ? durationMinutes : ""}
                      onChange={(e) => {
                        setDurationMinutes(Number(e.target.value));
                        setLocalError(null);
                      }}
                      aria-label={dict.adminMaintCustomMinutesAria}
                      className="h-8 w-[88px] text-[12px] tabular-nums"
                    />
                    <span className="text-[11.5px] text-text-tertiary">
                      {dict.adminMaintDurationUnitMin}
                    </span>
                  </div>
                </div>
              </div>

              {/* Single-line reason */}
              <label className="flex flex-col gap-1.5">
                <span className="text-[12px] font-semibold text-text-secondary">
                  {dict.adminMaintReasonLabel}
                </span>
                <Input
                  type="text"
                  maxLength={200}
                  value={reason}
                  onChange={(e) => {
                    setReason(e.target.value);
                    setLocalError(null);
                  }}
                  placeholder={dict.adminMaintReasonPlaceholder}
                  className="h-9 text-[12.5px]"
                />
              </label>

              {/* Live window preview */}
              {previewEndIso &&
                startLocal &&
                !Number.isNaN(new Date(startLocal).getTime()) && (
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] bg-tone-purple-soft/55 px-3.5 py-2 text-[12px] text-tone-purple tabular-nums">
                    <span className="font-semibold">
                      {dict.adminMaintPreviewLabel}
                    </span>
                    <span className="font-mono">
                      {formatMaintenanceRange(
                        new Date(startLocal).toISOString(),
                        previewEndIso,
                      )}
                    </span>
                  </div>
                )}

              {displayError && (
                <div
                  role="alert"
                  className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12px] text-tone-red"
                >
                  <AlertTriangle
                    size={14}
                    className="shrink-0"
                    aria-hidden="true"
                  />
                  <span>{displayError}</span>
                </div>
              )}
            </div>

            <DialogFooter className="flex flex-row items-center justify-end gap-2 border-t border-hairline px-6 py-3.5">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={submitting}
                onClick={onClose}
              >
                {cancelLabel}
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={submitting}
                onClick={handleConfirm}
              >
                <CalendarClock size={14} aria-hidden="true" />
                <span>{submitting ? workingLabel : dict.adminMaintSubmitBtn}</span>
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

export interface CancelMaintenanceDialogProps {
  windowItem: AdminMaintenanceWindowView | null;
  dict: Dictionary;
  submitting: boolean;
  serverError: string | null;
  workingLabel: string;
  onClose: () => void;
  onConfirm: (windowItem: AdminMaintenanceWindowView) => void;
}

export function CancelMaintenanceDialog({
  windowItem,
  dict,
  submitting,
  serverError,
  workingLabel,
  onClose,
  onConfirm,
}: CancelMaintenanceDialogProps) {
  return (
    <Dialog
      open={Boolean(windowItem)}
      onOpenChange={(open) => !open && !submitting && onClose()}
    >
      <DialogContent showCloseButton={false} className="gap-0 overflow-hidden p-0">
        {windowItem && (
          <>
            <DialogHeader className="flex flex-row items-center justify-between gap-3 border-b border-hairline px-6 py-4 text-left">
              <DialogTitle className="text-[16.5px] font-[650]">
                {dict.adminMaintCancelTitle}
              </DialogTitle>
              <Button
                type="button"
                variant="outline"
                size="icon"
                disabled={submitting}
                onClick={onClose}
                aria-label={dict.adminMaintCancelKeepBtn}
                title={dict.adminMaintCancelKeepBtn}
              >
                <X size={15} />
              </Button>
            </DialogHeader>

            <div className="flex flex-col gap-3 px-6 py-5 text-[13px] text-text-secondary">
              <p className="m-0 leading-relaxed">
                {dict.adminMaintCancelWarning(windowItem.node_id)}
              </p>
              <div className="rounded-[10px] border border-hairline bg-surface-subtle px-3.5 py-2.5 text-[12px] tabular-nums">
                <div className="font-mono font-semibold text-foreground">
                  {windowItem.reservation_name}
                </div>
                <div className="mt-1 text-text-secondary">
                  {formatMaintenanceRange(
                    windowItem.start_time,
                    windowItem.end_time,
                  )}{" "}
                  · {formatUsageMinutes(windowItem.duration_minutes)}
                </div>
                {windowItem.reason && (
                  <div className="mt-0.5 text-text-tertiary">
                    {windowItem.reason}
                  </div>
                )}
              </div>

              {serverError && (
                <div
                  role="alert"
                  className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12px] text-tone-red"
                >
                  <AlertTriangle
                    size={14}
                    className="shrink-0"
                    aria-hidden="true"
                  />
                  <span>{serverError}</span>
                </div>
              )}
            </div>

            <DialogFooter className="flex flex-row items-center justify-end gap-2 border-t border-hairline px-6 py-3.5">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={submitting}
                onClick={onClose}
              >
                {dict.adminMaintCancelKeepBtn}
              </Button>
              <Button
                type="button"
                variant="destructive"
                size="sm"
                disabled={submitting}
                onClick={() => onConfirm(windowItem)}
              >
                {submitting ? workingLabel : dict.adminMaintCancelConfirmBtn}
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

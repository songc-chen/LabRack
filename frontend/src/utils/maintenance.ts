import type { PublicMaintenanceWindowView } from "@/types/api";

/**
 * Pick the highest-priority active or upcoming maintenance window for a node.
 * Prefers an ACTIVE window, otherwise the earliest upcoming INACTIVE window
 * whose end_time is still in the future.
 */
export function selectPrimaryMaintenanceWindow(
  windows: PublicMaintenanceWindowView[] | undefined,
  referenceTimeIso: string,
): PublicMaintenanceWindowView | null {
  if (!windows || windows.length === 0) return null;
  const nowMs = new Date(referenceTimeIso).getTime();
  const effectiveNow = Number.isNaN(nowMs) ? Date.now() : nowMs;

  const relevant = windows.filter((w) => {
    const endMs = new Date(w.end_time).getTime();
    return Number.isNaN(endMs) || endMs > effectiveNow;
  });
  if (relevant.length === 0) return null;

  const active = relevant.find((w) => w.state === "ACTIVE");
  if (active) return active;

  return [...relevant].sort((a, b) => {
    const aStart = new Date(a.start_time).getTime();
    const bStart = new Date(b.start_time).getTime();
    return aStart - bStart;
  })[0];
}

export function formatMaintDateTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const min = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${min}`;
}

export function formatMaintClock(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const hh = String(d.getHours()).padStart(2, "0");
  const min = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${min}`;
}

export function formatMaintRange(startIso: string, endIso: string): string {
  const start = new Date(startIso);
  const end = new Date(endIso);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) {
    return `${startIso} → ${endIso}`;
  }
  const sameDay =
    start.getFullYear() === end.getFullYear() &&
    start.getMonth() === end.getMonth() &&
    start.getDate() === end.getDate();
  return `${formatMaintDateTime(startIso)} → ${
    sameDay ? formatMaintClock(endIso) : formatMaintDateTime(endIso)
  }`;
}

export function minutesUntilIso(iso: string, referenceTimeIso: string): number {
  const targetMs = new Date(iso).getTime();
  const refMs = new Date(referenceTimeIso).getTime();
  const nowMs = Number.isNaN(refMs) ? Date.now() : refMs;
  if (Number.isNaN(targetMs)) return 0;
  return Math.max(0, Math.round((targetMs - nowMs) / 60000));
}

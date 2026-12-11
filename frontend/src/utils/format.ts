/** Formatting, resource math, and clipboard utilities. */

export function formatMinutes(totalMinutes: number): string {
  const mins = Math.max(0, Math.round(totalMinutes));
  if (mins < 60) return `${mins}m`;
  const days = Math.floor(mins / 1440);
  const hours = Math.floor((mins % 1440) / 60);
  const rem = mins % 60;
  if (days > 0) {
    return hours > 0 ? `${days}d ${hours}h` : `${days}d`;
  }
  return rem > 0 ? `${hours}h ${rem}m` : `${hours}h`;
}

export function formatClockTime(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function formatShortDateTime(
  iso: string | null,
  locale?: "en" | "zh",
): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  const lang =
    locale === "zh"
      ? "zh-CN"
      : locale === "en"
        ? "en-US"
        : typeof document !== "undefined" && document.documentElement.lang
          ? document.documentElement.lang
          : "en-US";
  return date.toLocaleString(lang, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function formatEtaWindow(
  estimatedIso: string | null,
  referenceIso: string,
): string | null {
  if (!estimatedIso) return null;
  const estMs = new Date(estimatedIso).getTime();
  const refMs = new Date(referenceIso).getTime();
  if (Number.isNaN(estMs) || Number.isNaN(refMs)) return null;
  const deltaMin = Math.max(0, Math.round((estMs - refMs) / 60000));
  if (deltaMin < 1) return "<1m";
  return `~${formatMinutes(deltaMin)}`;
}

/**
 * Strip redundant hardware parentheticals from display names when rendering
 * alongside a clean hardware subtitle, keeping card headers crisp.
 */
export function cleanNodeTitle(displayName: string): string {
  return displayName.replace(/\s*\([^)]*\)\s*$/, "").trim() || displayName;
}

export function clampPct(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(100, value));
}

export async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall back to execCommand below.
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

import type { NodeStatusView, PublicJobView } from "@/types/api";
import { getDictionary } from "../i18n/dictionary";
import { formatShortDateTime } from "./format";

export type DurationUnit = "h" | "d" | "m";
const factors = { h: 60, d: 1440, m: 1 };
export const MAX_SLURM_MINUTES = 0xfffffffe;

export function durationInUnit(minutes: number, unit: DurationUnit) {
  return String(minutes / factors[unit]);
}

export function parseExtraTime(input: string, unit: DurationUnit): number | null {
  const text = input.normalize("NFKC").trim().toLowerCase()
    .replace(/^半小时$/, "30m").replace(/天|days?/g, "d")
    .replace(/小时|hours?/g, "h").replace(/分钟|minutes?/g, "m")
    .replace(/\s+(?=[dhm])/g, "").replace(/([dhm])\s+/g, "$1");
  const parts = text.match(/^(?:(\d+(?:\.\d+)?)d)?(?:(\d+(?:\.\d+)?)h)?(?:(\d+)m)?$/);
  let minutes: number;
  if (/^(?:\d+\.?\d*|\.\d+)$/.test(text)) {
    minutes = Number(text) * factors[unit];
  } else if (parts) {
    minutes = Number(parts[1] ?? 0) * 1440 + Number(parts[2] ?? 0) * 60 + Number(parts[3] ?? 0);
  } else {
    return null;
  }
  const whole = Math.round(minutes);
  return whole > 0 && Number.isSafeInteger(whole) && Math.abs(minutes - whole) < 1e-8
    ? whole : null;
}

export function extraTimeAvailable(job: PublicJobView, node: NodeStatusView): number {
  if (job.walltime_limit_is_finite === false) return 0;
  const policy = job.qos === "priority"
    ? node.priority_qos_max_walltime_minutes : node.long_qos_max_walltime_minutes;
  const ceiling = Math.min(policy ?? Infinity,
    job.gpu_count === 0 ? node.cpu_partition_max_walltime_minutes : Infinity);
  return Math.max(0, ceiling - job.walltime_limit_minutes);
}

export function exactDuration(minutes: number, locale: "en" | "zh") {
  const units = getDictionary(locale).durationSuffixes;
  if (minutes === 0) return "0" + units[2];
  return [Math.floor(minutes / 1440), Math.floor(minutes % 1440 / 60), minutes % 60]
    .map((value, i) => value ? value + units[i] : "").filter(Boolean).join(" ");
}

export function extensionPreview(job: PublicJobView, extra: number, locale: "en" | "zh") {
  const current = job.walltime_limit_minutes;
  const start = job.state === "running" && job.started_at ? Date.parse(job.started_at) : NaN;
  const deadline = (m: number) => new Date(start + m * 60000);
  const timed = Number.isFinite(deadline(current + extra).valueOf());
  const render = (m: number) => timed
    ? formatShortDateTime(deadline(m).toISOString(), locale) : exactDuration(m, locale);
  return { timed, before: render(current), after: render(current + extra) };
}

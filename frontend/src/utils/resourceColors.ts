import type { PublicJobView } from "@/types/api";

export interface JobColorSlot {
  kind: "gpu" | "cpu";
  tokenVar: string;
  slotIndex: number;
}

const GPU_TOKEN_VARS = [
  "var(--alloc-gpu-0)",
  "var(--alloc-gpu-1)",
  "var(--alloc-gpu-2)",
  "var(--alloc-gpu-3)",
] as const;

const CPU_TOKEN_VARS = [
  "var(--alloc-cpu-0)",
  "var(--alloc-cpu-1)",
  "var(--alloc-cpu-2)",
  "var(--alloc-cpu-3)",
] as const;

export function isCpuOnlyJob(job: Pick<PublicJobView, "is_cpu_only" | "gpu_count">): boolean {
  return Boolean(job.is_cpu_only) || job.gpu_count === 0;
}

export function resolveJobCpuLimit(job: PublicJobView): number {
  return Math.max(1, Math.round(job.enforceable_limit?.cpus ?? job.requested_cpus));
}

export function resolveJobMemLimitGb(job: PublicJobView): number {
  return Math.max(0, job.enforceable_limit?.mem_gb ?? job.requested_mem_gb);
}

function hashJobId(jobId: string): number {
  let h = 0;
  for (let i = 0; i < jobId.length; i += 1) {
    h = (h * 31 + jobId.charCodeAt(i)) >>> 0;
  }
  return h;
}

/**
 * Deterministic partition-split color assignment per DESIGN.md:
 * - GPU-backed jobs map by primary GPU index (`dev` prefers Teal slot 1 when free).
 * - CPU-only jobs map deterministically by job_id hash with active collision avoidance.
 * - Colors remain stable across 5s silent polling refreshes.
 */
export function assignJobColors(
  runningJobs: PublicJobView[],
): Map<string, JobColorSlot> {
  const map = new Map<string, JobColorSlot>();

  const gpuJobs = runningJobs
    .filter((j) => !isCpuOnlyJob(j))
    .sort((a, b) => {
      const aGpu = a.allocated_gpu_indices[0] ?? Number.MAX_SAFE_INTEGER;
      const bGpu = b.allocated_gpu_indices[0] ?? Number.MAX_SAFE_INTEGER;
      if (aGpu !== bGpu) return aGpu - bGpu;
      return Number(a.job_id) - Number(b.job_id) || a.job_id.localeCompare(b.job_id);
    });

  const usedGpuSlots = new Set<number>();
  for (const job of gpuJobs) {
    let slot =
      job.allocated_gpu_indices.length > 0
        ? job.allocated_gpu_indices[0] % GPU_TOKEN_VARS.length
        : hashJobId(job.job_id) % GPU_TOKEN_VARS.length;
    if (job.qos === "dev" && !usedGpuSlots.has(1)) {
      slot = 1;
    } else if (usedGpuSlots.has(slot) && usedGpuSlots.size < GPU_TOKEN_VARS.length) {
      for (let offset = 1; offset < GPU_TOKEN_VARS.length; offset += 1) {
        const candidate = (slot + offset) % GPU_TOKEN_VARS.length;
        if (!usedGpuSlots.has(candidate)) {
          slot = candidate;
          break;
        }
      }
    }
    usedGpuSlots.add(slot);
    map.set(job.job_id, {
      kind: "gpu",
      tokenVar: GPU_TOKEN_VARS[slot],
      slotIndex: slot,
    });
  }

  const cpuJobs = runningJobs
    .filter((j) => isCpuOnlyJob(j))
    .sort((a, b) => {
      const aTime = a.started_at ?? a.submitted_at;
      const bTime = b.started_at ?? b.submitted_at;
      if (aTime !== bTime) return aTime.localeCompare(bTime);
      return Number(a.job_id) - Number(b.job_id) || a.job_id.localeCompare(b.job_id);
    });

  const usedCpuSlots = new Set<number>();
  for (const job of cpuJobs) {
    let slot = hashJobId(job.job_id) % CPU_TOKEN_VARS.length;
    if (usedCpuSlots.has(slot) && usedCpuSlots.size < CPU_TOKEN_VARS.length) {
      for (let offset = 1; offset < CPU_TOKEN_VARS.length; offset += 1) {
        const candidate = (slot + offset) % CPU_TOKEN_VARS.length;
        if (!usedCpuSlots.has(candidate)) {
          slot = candidate;
          break;
        }
      }
    }
    usedCpuSlots.add(slot);
    map.set(job.job_id, {
      kind: "cpu",
      tokenVar: CPU_TOKEN_VARS[slot],
      slotIndex: slot,
    });
  }

  return map;
}

/**
 * Collapse an arbitrary array of physical core IDs into compact ranges,
 * e.g. [0,1,2,3,8,9] -> "0–3, 8–9". Truncates gracefully after maxRanges.
 */
export function formatCoreRanges(cores: number[], maxRanges = 4): string {
  if (cores.length === 0) return "";
  const sorted = Array.from(new Set(cores)).sort((a, b) => a - b);
  const ranges: string[] = [];
  let start = sorted[0];
  let end = sorted[0];
  for (let i = 1; i < sorted.length; i += 1) {
    if (sorted[i] === end + 1) {
      end = sorted[i];
    } else {
      ranges.push(start === end ? `${start}` : `${start}–${end}`);
      start = sorted[i];
      end = sorted[i];
    }
  }
  ranges.push(start === end ? `${start}` : `${start}–${end}`);
  if (ranges.length <= maxRanges) return ranges.join(", ");
  return `${ranges.slice(0, maxRanges).join(", ")} +${ranges.length - maxRanges}`;
}

export function formatGbCompact(gb: number): string {
  if (!Number.isFinite(gb)) return "0";
  const rounded = Math.round(gb * 10) / 10;
  return Number.isInteger(rounded) ? `${rounded}` : rounded.toFixed(1);
}

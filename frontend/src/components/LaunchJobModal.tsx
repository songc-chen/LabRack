import { useEffect, useMemo, useState, type FormEvent } from "react";
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  KeyRound,
  Lock,
  Play,
  RotateCcw,
  Terminal,
  X,
} from "lucide-react";
import { ApiError, exchangePairingCode, fetchAuthMe } from "@/api/client";
import { writeLease } from "@/api/leaseClient";
import { leaseCopy } from "@/i18n/leases";
import {
  rerunJobTemplate,
  submitJob,
  formatJobError,
  type JobRerunPayload,
  type JobTemplateView,
} from "@/api/jobsClient";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SegmentedControl } from "@/components/ui/segmented-control";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type { NodeStatusView } from "@/types/api";
import { cleanNodeTitle, copyToClipboard, formatMinutes } from "@/utils/format";
import { formatGbCompact } from "@/utils/resourceColors";

export interface LaunchJobModalProps {
  node: NodeStatusView | null;
  nodes?: NodeStatusView[];
  rerunTemplate?: JobTemplateView | null;
  dict: Dictionary;
  initialMode?: "dev" | "batch";
  onClose: () => void;
  isAuthenticated?: boolean;
  onJobSubmitted?: () => void;
  onViewLease?: () => void;
  onViewSubmittedJob?: (nodeId: string, jobId: string) => void;
}

const BATCH_DURATION_MINUTES = [240, 720, 1440, 4320] as const;
const CPU_DURATION_MINUTES = [60, 240, 720, 1440] as const;
const INTERACTIVE_DURATION_CHIPS: Array<{ minutes: number; label: string; approval?: boolean }> = [
  { minutes: 30, label: "30m" },
  { minutes: 60, label: "1h" },
  { minutes: 120, label: "2h" },
  { minutes: 360, label: "6h", approval: true },
  { minutes: 1440, label: "1d", approval: true },
  { minutes: 4320, label: "3d", approval: true },
];

function formatDurationToken(totalMinutes: number): string {
  const mins = Math.max(1, Math.round(totalMinutes));
  if (mins < 60) return `${mins}m`;
  if (mins % 60 === 0) return `${mins / 60}h`;
  const hours = Math.floor(mins / 60);
  const rem = mins % 60;
  return `${hours}h${rem}m`;
}

function toSlurmTimeFromMinutes(totalMinutes: number): string {
  const safe = Math.max(1, Math.round(totalMinutes));
  const hours = Math.floor(safe / 60);
  const mins = safe % 60;
  return `${String(hours).padStart(2, "0")}:${String(mins).padStart(2, "0")}:00`;
}

function shellQuoteIfNeeded(val: string): string {
  return /\s/.test(val) ? `"${val.replace(/"/g, '\\"')}"` : val;
}

export function LaunchJobModal({
  node,
  nodes,
  rerunTemplate = null,
  dict,
  initialMode = "batch",
  onClose,
  isAuthenticated: authProp,
  onJobSubmitted,
  onViewSubmittedJob,
  onViewLease,
}: LaunchJobModalProps) {
  const isRerunMode = Boolean(rerunTemplate);
  const availableNodes = useMemo(
    () => (nodes && nodes.length > 0 ? nodes : node ? [node] : []),
    [nodes, node],
  );

  const [selectedNodeId, setSelectedNodeId] = useState<string>(
    rerunTemplate?.node_id ?? node?.node_id ?? "",
  );
  const [mode, setMode] = useState<"dev" | "batch">(
    rerunTemplate ? "batch" : initialMode,
  );
  const [gpuCount, setGpuCount] = useState<number>(
    rerunTemplate ? rerunTemplate.gpu_count : -1,
  );
  const [walltimeMinutes, setWalltimeMinutes] = useState<number>(
    rerunTemplate
      ? rerunTemplate.walltime_minutes
      : 0,
  );
  const [workDir, setWorkDir] = useState<string>(
    rerunTemplate?.work_dir ?? "",
  );
  const [execMode, setExecMode] = useState<"script" | "command">(
    rerunTemplate && !rerunTemplate.script_path?.trim() ? "command" : "script",
  );
  const [scriptPath, setScriptPath] = useState<string>(
    rerunTemplate?.script_path ?? "",
  );
  const [commandText, setCommandText] = useState<string>(
    rerunTemplate && !rerunTemplate.script_path?.trim()
      ? (rerunTemplate.command ?? "")
      : "",
  );
  const [argsText, setArgsText] = useState<string>("");
  const [showQuotaOverrides, setShowQuotaOverrides] = useState<boolean>(
    Boolean(rerunTemplate),
  );
  const [cpusOverride, setCpusOverride] = useState<string>(
    rerunTemplate ? String(rerunTemplate.cpus) : "",
  );
  const [memOverride, setMemOverride] = useState<string>(
    rerunTemplate ? String(rerunTemplate.mem_gb) : "",
  );
  const [copiedTarget, setCopiedTarget] = useState<"lab" | "slurm" | null>(null);
  const [detectedAuth, setDetectedAuth] = useState<boolean>(false);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [leaseSubmitted, setLeaseSubmitted] = useState(false);
  const [leaseReason, setLeaseReason] = useState("");
  const [leaseStart, setLeaseStart] = useState("");
  const [jupyter, setJupyter] = useState(false);
  const [warning, setWarning] = useState<string | null>(null);
  const lease = leaseCopy(dict);
  const [submittedJob, setSubmittedJob] = useState<{
    jobId: string;
    nodeId: string;
    message: string;
  } | null>(null);

  // Inline browser pairing (preserves draft inputs)
  const [inlinePairOpen, setInlinePairOpen] = useState<boolean>(false);
  const [pairCode, setPairCode] = useState<string>("");
  const [pairBusy, setPairBusy] = useState<boolean>(false);
  const [pairError, setPairError] = useState<string | null>(null);

  const isAuthenticated = authProp ?? detectedAuth;

  const activeNode: NodeStatusView | null = useMemo(() => {
    if (isRerunMode) {
      return (
        availableNodes.find((n) => n.node_id === selectedNodeId) ??
        node ??
        availableNodes[0] ??
        null
      );
    }
    return node;
  }, [isRerunMode, availableNodes, selectedNodeId, node]);

  const activeNodeId = activeNode?.node_id ?? null;
  const propNodeId = node?.node_id ?? null;
  const rerunTemplateKey = rerunTemplate
    ? `${rerunTemplate.template_id}:${rerunTemplate.updated_at}`
    : null;

  useEffect(() => {
    if (rerunTemplate) {
      const target =
        availableNodes.find((n) => n.node_id === rerunTemplate.node_id) ??
        node ??
        availableNodes[0] ??
        null;
      const hasScript = Boolean(rerunTemplate.script_path?.trim());

      setSelectedNodeId(target?.node_id ?? rerunTemplate.node_id);
      setMode("batch");
      setGpuCount(rerunTemplate.gpu_count);
      setWalltimeMinutes(rerunTemplate.walltime_minutes);
      setWorkDir(rerunTemplate.work_dir);
      setExecMode(hasScript ? "script" : "command");
      setScriptPath(hasScript ? (rerunTemplate.script_path ?? "") : "");
      setCommandText(hasScript ? "" : (rerunTemplate.command ?? ""));
      setArgsText("");
      setShowQuotaOverrides(true);
      setCpusOverride(String(rerunTemplate.cpus));
      setMemOverride(String(rerunTemplate.mem_gb));
      setSubmitError(null);
      setSubmittedJob(null);
      setInlinePairOpen(false);
      setPairError(null);
      return;
    }
    if (!propNodeId) return;
    setSelectedNodeId(propNodeId);
    setMode(initialMode);
    setGpuCount(-1);
    setWalltimeMinutes(0);
    setLeaseSubmitted(false);
    setLeaseReason("");
    setLeaseStart("");
    setJupyter(true);
    setWarning(null);
    setExecMode("script");
    setSubmitError(null);
    setSubmittedJob(null);
    setInlinePairOpen(false);
    setPairError(null);
    // Re-seed whenever the target node, mode, or rerun template changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [propNodeId, initialMode, rerunTemplateKey]);


  useEffect(() => {
    if (!activeNodeId || authProp !== undefined) return;
    fetchAuthMe()
      .then((me) => setDetectedAuth(Boolean(me.authenticated)))
      .catch(() => setDetectedAuth(false));
  }, [activeNodeId, authProp]);

  const cpuPartition = activeNode?.cpu_partition || "cpu";
  const maxCpuWalltimeMin = activeNode?.cpu_partition_max_walltime_minutes || 1440;

  const isCpuOnly = gpuCount === 0;
  const effectiveGpus = Math.max(0, gpuCount);
  const approvalRequired = mode === "dev" && (gpuCount > 1 || walltimeMinutes > 120);

  const availableDurationMinutes = useMemo(() => {
    let base: number[];
    if (isCpuOnly) {
      const filtered = CPU_DURATION_MINUTES.filter((m) => m <= maxCpuWalltimeMin);
      base = filtered.length > 0 ? [...filtered] : [60];
    } else {
      base = [...BATCH_DURATION_MINUTES];
    }
    if (
      rerunTemplate &&
      rerunTemplate.walltime_minutes > 0 &&
      !base.includes(rerunTemplate.walltime_minutes) &&
      (!isCpuOnly || rerunTemplate.walltime_minutes <= maxCpuWalltimeMin)
    ) {
      base = [...base, rerunTemplate.walltime_minutes].sort((a, b) => a - b);
    }
    return base;
  }, [isCpuOnly, maxCpuWalltimeMin, rerunTemplate]);

  if (!activeNode) return null;

  const allocatableCpus =
    activeNode.allocatable_cpus || activeNode.host_resources.allocatable_cpus || 1;
  const allocatableMemGb =
    activeNode.allocatable_mem_gb ||
    activeNode.host_resources.allocatable_mem_gb ||
    1;

  // Mirror slurm.conf defaults from D-010 contract
  const cpusPerGpu =
    activeNode.default_cpus_per_gpu > 0
      ? activeNode.default_cpus_per_gpu
      : Math.max(
          1,
          Math.floor(allocatableCpus / Math.max(1, activeNode.gpu_count)),
        );
  const memGbPerGpu =
    activeNode.default_mem_gb_per_gpu > 0
      ? activeNode.default_mem_gb_per_gpu
      : Math.max(
          1,
          Math.floor(allocatableMemGb / Math.max(1, activeNode.gpu_count)),
        );
  const memGbPerCpu =
    activeNode.default_mem_gb_per_cpu > 0
      ? activeNode.default_mem_gb_per_cpu
      : 2;

  const defaultCpuOnlyCpus = Math.max(
    1,
    Math.min(4, activeNode.cpu_partition_max_cpus ?? allocatableCpus),
  );

  const parsedCpus = cpusOverride.trim() ? Number(cpusOverride) : null;
  const parsedMem = memOverride.trim() ? Number(memOverride) : null;

  const defaultCpus = isCpuOnly
    ? defaultCpuOnlyCpus
    : cpusPerGpu * effectiveGpus;
  const effectiveCpus =
    parsedCpus !== null && Number.isFinite(parsedCpus) && parsedCpus > 0
      ? Math.round(parsedCpus)
      : defaultCpus;

  const defaultMemGb = isCpuOnly
    ? Math.round(effectiveCpus * memGbPerCpu * 10) / 10
    : Math.round(memGbPerGpu * effectiveGpus * 10) / 10;
  const effectiveMemGb =
    parsedMem !== null && Number.isFinite(parsedMem) && parsedMem > 0
      ? parsedMem
      : defaultMemGb;

  const effectiveWalltimeMinutes = walltimeMinutes;
  const resourcesSelected =
    gpuCount >= 0 && gpuCount <= activeNode.gpu_count &&
    (mode === "dev"
      ? Number.isInteger(walltimeMinutes) && walltimeMinutes > 0 && walltimeMinutes <= 10080
      : availableDurationMinutes.includes(walltimeMinutes)) &&
    (!isCpuOnly || walltimeMinutes <= maxCpuWalltimeMin);
  const canSubmitLease = resourcesSelected && !leaseSubmitted &&
    (!approvalRequired || Boolean(leaseReason.trim()));
  const effectiveWalltimeLabel = formatDurationToken(effectiveWalltimeMinutes);
  const effectiveSlurmTime = toSlurmTimeFromMinutes(effectiveWalltimeMinutes);

  const trimmedWorkDir = workDir.trim();
  const trimmedScript = scriptPath.trim();
  const trimmedCommand = commandText.trim();
  const trimmedArgs = argsText.trim();

  const previewCommand = isRerunMode
    ? execMode === "script"
      ? trimmedScript || "train.sh"
      : trimmedCommand || "python train.py"
    : trimmedScript && trimmedArgs
      ? `${trimmedScript} ${trimmedArgs}`
      : trimmedScript || trimmedArgs || "python train.py";

  const isGpuSharedRam =
    !isCpuOnly &&
    Boolean(
      activeNode.gpu_shared_ram_mode ||
        activeNode.host_resources?.gpu_shared_ram_mode,
    );
  const cpuFlag =
    cpusOverride.trim() ? ` --cpus ${effectiveCpus}` : "";
  const memFlag = !isGpuSharedRam && memOverride.trim() ? ` --mem ${effectiveMemGb}` : "";
  const cwdLabFlag = trimmedWorkDir
    ? ` --cwd ${shellQuoteIfNeeded(trimmedWorkDir)}`
    : "";
  const chdirSlurmFlag = trimmedWorkDir
    ? ` --chdir=${shellQuoteIfNeeded(trimmedWorkDir)}`
    : "";

  const labCmd =
    mode === "dev"
      ? `lab dev --node ${activeNode.node_id} --gpus ${effectiveGpus} --time ${effectiveWalltimeLabel}${cpuFlag}${memFlag}${jupyter ? " --jupyter" : ""}${approvalRequired && leaseReason.trim() ? ` --reason ${shellQuoteIfNeeded(leaseReason.trim())}` : ""}${approvalRequired && leaseStart ? ` --earliest-start ${new Date(leaseStart).toISOString()}` : ""}`
      : isRerunMode
        ? execMode === "script" && trimmedScript
          ? `lab run --node ${activeNode.node_id} --gpus ${effectiveGpus} --time ${effectiveWalltimeLabel}${cpuFlag}${memFlag}${cwdLabFlag} --script ${shellQuoteIfNeeded(trimmedScript)}`
          : `lab run --node ${activeNode.node_id} --gpus ${effectiveGpus} --time ${effectiveWalltimeLabel}${cpuFlag}${memFlag}${cwdLabFlag} -- ${previewCommand}`
        : trimmedScript
          ? `lab run --node ${activeNode.node_id} --gpus ${effectiveGpus} --time ${effectiveWalltimeLabel}${cpuFlag}${memFlag}${cwdLabFlag} --script ${shellQuoteIfNeeded(trimmedScript)}${trimmedArgs ? ` -- ${trimmedArgs}` : ""}`
          : `lab run --node ${activeNode.node_id} --gpus ${effectiveGpus} --time ${effectiveWalltimeLabel}${cpuFlag}${memFlag}${cwdLabFlag} -- ${previewCommand}`;

  const slurmCmd =
    mode === "dev"
      ? `srun --qos=dev --gres=gpu:1 --cpus-per-task=${effectiveCpus}${isGpuSharedRam ? "" : ` --mem=${formatGbCompact(effectiveMemGb)}G`} --time=${effectiveSlurmTime} --pty bash`
      : isCpuOnly
        ? `sbatch --partition=${cpuPartition} --qos=normal --cpus-per-task=${effectiveCpus}${memOverride.trim() ? ` --mem=${formatGbCompact(effectiveMemGb)}G` : ""} --time=${effectiveSlurmTime}${chdirSlurmFlag} --wrap="${previewCommand}"`
        : `sbatch --qos=normal --gres=gpu:${effectiveGpus} --cpus-per-task=${effectiveCpus}${isGpuSharedRam ? "" : ` --mem=${formatGbCompact(effectiveMemGb)}G`} --time=${effectiveSlurmTime}${chdirSlurmFlag} --wrap="${previewCommand}"`;

  const showQueueNotice =
    gpuCount >= 0 &&
    effectiveGpus > 0 &&
    activeNode.health === "online" &&
    effectiveGpus > activeNode.free_gpu_count;

  const cpuPoolExceeded =
    isCpuOnly &&
    ((activeNode.cpu_partition_max_cpus !== null &&
      effectiveCpus > activeNode.cpu_partition_max_cpus) ||
      (activeNode.cpu_partition_max_mem_gb !== null &&
        effectiveMemGb > activeNode.cpu_partition_max_mem_gb));

  const gpuOptions = [
    { value: "0", label: dict.launchGpuZeroCpuOnly },
    ...Array.from({ length: activeNode.gpu_count }, (_, i) => ({
      value: String(i + 1),
      label: String(i + 1),
    })),
  ];

  const handleCopy = async (kind: "lab" | "slurm", text: string) => {
    if (!resourcesSelected || (mode === "dev" && !canSubmitLease)) return;
    const ok = await copyToClipboard(text);
    if (!ok) return;
    setCopiedTarget(kind);
    window.setTimeout(() => {
      setCopiedTarget((prev) => (prev === kind ? null : prev));
    }, 1800);
  };

  const handleInlinePair = async (e: FormEvent) => {
    e.preventDefault();
    const cleaned = pairCode.trim();
    if (!cleaned || pairBusy) return;
    setPairBusy(true);
    setPairError(null);
    try {
      await exchangePairingCode(cleaned);
      setPairCode("");
      setInlinePairOpen(false);
      setDetectedAuth(true);
      window.dispatchEvent(new CustomEvent("labgpu:auth-changed"));
    } catch (err) {
      setPairError(
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : dict.pairingErrorPrefix,
      );
    } finally {
      setPairBusy(false);
    }
  };

  const handleGpuChange = (nextVal: string) => {
    const next = Number.parseInt(nextVal, 10);
    if (isRerunMode && rerunTemplate) {
      const prevCpuOnly = gpuCount === 0;
      const nextCpuOnly = next === 0;
      const unchangedFromTemplate =
        cpusOverride === String(rerunTemplate.cpus) &&
        memOverride === String(rerunTemplate.mem_gb);
      if (prevCpuOnly !== nextCpuOnly || (next !== gpuCount && unchangedFromTemplate)) {
        setCpusOverride("");
        setMemOverride("");
      }
    }
    setGpuCount(next);
    setSubmitError(null);
  };

  const handleWebSubmit = async () => {
    setSubmitError(null);
    setSubmittedJob(null);
    setWarning(null);

    if (mode === "dev") {
      if (!canSubmitLease) return;
      if ((parsedCpus !== null && (!Number.isInteger(parsedCpus) || parsedCpus < 1)) ||
          (parsedMem !== null && (!Number.isFinite(parsedMem) || parsedMem <= 0))) {
        setSubmitError(lease.invalid);
        return;
      }
      setSubmitting(true);
      try {
        await writeLease({
          node_id: activeNode.node_id,
          gpu_count: gpuCount,
          cpu_only: isCpuOnly,
          duration_minutes: walltimeMinutes,
          jupyter,
          ...(parsedCpus !== null && { cpus: parsedCpus }),
          ...(!isGpuSharedRam && parsedMem !== null && { mem_gb: parsedMem }),
          ...(approvalRequired && {
            reason: leaseReason.trim(),
            ...(leaseStart && { earliest_start: new Date(leaseStart).toISOString() }),
          }),
        });
        setLeaseSubmitted(true);
        onJobSubmitted?.();
      } catch (err) {
        setSubmitError(formatJobError(err, lease.failure));
      } finally {
        setSubmitting(false);
      }
      return;
    }

    if (!resourcesSelected) {
      setSubmitError(dict.launchChooseResources);
      return;
    }

    if (!trimmedWorkDir) {
      setSubmitError(dict.launchWorkDirRequired);
      return;
    }

    if (isRerunMode && rerunTemplate) {
      if (execMode === "script" && !trimmedScript) {
        setSubmitError(dict.launchScriptRequired);
        return;
      }
      if (execMode === "command" && !trimmedCommand) {
        setSubmitError(dict.launchRerunCommandRequired);
        return;
      }

      const overrides: JobRerunPayload = {};
      const nodeChanged = activeNode.node_id !== rerunTemplate.node_id;
      const poolChanged =
        (effectiveGpus === 0) !== (rerunTemplate.gpu_count === 0);

      if (nodeChanged) {
        overrides.node_id = activeNode.node_id;
      }
      if (effectiveGpus !== rerunTemplate.gpu_count) {
        overrides.gpu_count = effectiveGpus;
      }
      if (rerunTemplate.qos === "dev" && effectiveGpus > 1) {
        overrides.qos = "normal";
      }
      if (poolChanged || (nodeChanged && isCpuOnly)) {
        overrides.partition = isCpuOnly ? cpuPartition : null;
      }
      if (parsedCpus !== null && Number.isFinite(parsedCpus) && parsedCpus > 0) {
        const rounded = Math.round(parsedCpus);
        if (rounded !== rerunTemplate.cpus || poolChanged || nodeChanged) {
          overrides.cpus = rounded;
        }
      }
      if (parsedMem !== null && Number.isFinite(parsedMem) && parsedMem > 0) {
        if (
          Math.abs(parsedMem - rerunTemplate.mem_gb) > 1e-6 ||
          poolChanged ||
          nodeChanged
        ) {
          overrides.mem_gb = parsedMem;
        }
      }
      if (effectiveWalltimeMinutes !== rerunTemplate.walltime_minutes) {
        overrides.walltime_minutes = effectiveWalltimeMinutes;
      }
      if (trimmedWorkDir !== rerunTemplate.work_dir) {
        overrides.work_dir = trimmedWorkDir;
      }

      // Mutually exclusive script_path / command: send ONLY the active mode field when modified.
      const origMode: "script" | "command" = rerunTemplate.script_path?.trim()
        ? "script"
        : "command";
      if (execMode === "script") {
        if (
          origMode !== "script" ||
          trimmedScript !== (rerunTemplate.script_path ?? "").trim()
        ) {
          overrides.script_path = trimmedScript;
        }
      } else {
        if (
          origMode !== "command" ||
          trimmedCommand !== (rerunTemplate.command ?? "").trim()
        ) {
          overrides.command = trimmedCommand;
        }
      }

      const hasOverrides = Object.keys(overrides).length > 0;
      setSubmitting(true);
      try {
        const res = await rerunJobTemplate(
          rerunTemplate.template_id,
          hasOverrides ? overrides : undefined,
        );
        setWarning(res.warning ?? null);
        setSubmittedJob({
          jobId: res.job.job_id,
          nodeId: res.job.node_id,
          message: dict.launchRerunSubmitSuccess(
            res.job.job_id,
            res.job.node_id,
            res.cpus,
            res.mem_gb,
            isCpuOnly,
          ),
        });
        onJobSubmitted?.();
      } catch (err) {
        setSubmitError(
          formatJobError(err, dict.launchRerunSubmitFailed),
        );
      } finally {
        setSubmitting(false);
      }
      return;
    }

    if (!trimmedScript) {
      setSubmitError(dict.launchScriptRequired);
      return;
    }

    setSubmitting(true);
    try {
      const res = await submitJob({
        node_id: activeNode.node_id,
        qos: "normal",
        gpu_count: effectiveGpus,
        cpus: parsedCpus,
        // Omit mem_gb for GPU jobs on CR_Core shared-RAM workstations and for CPU-only default requests.
        mem_gb: isGpuSharedRam ? null : parsedMem,
        walltime_minutes: effectiveWalltimeMinutes,
        work_dir: trimmedWorkDir,
        script_path: trimmedScript,
        args: trimmedArgs || null,
        partition: isCpuOnly ? cpuPartition : null,
      });
      setWarning(res.warning ?? null);
      setSubmittedJob({
        jobId: res.job.job_id,
        nodeId: res.job.node_id,
        message: dict.launchSubmitSuccess(
          res.job.job_id,
          res.local_username,
          res.cpus,
          res.mem_gb,
          isCpuOnly,
        ),
      });
      onJobSubmitted?.();
    } catch (err) {
      setSubmitError(
        formatJobError(err, dict.launchSubmitFailed),
      );
    } finally {
      setSubmitting(false);
    }
  };

  const modalTitle =
    isRerunMode && rerunTemplate
      ? dict.launchRerunModalTitle(
          rerunTemplate.last_job_id
            ? `#${rerunTemplate.last_job_id}`
            : rerunTemplate.template_id,
        )
      : dict.launchModalTitle(cleanNodeTitle(activeNode.display_name));

  return (
    <Dialog open={Boolean(activeNode)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        showCloseButton={false}
        className="gap-0 overflow-hidden p-0 sm:max-w-[560px]"
      >
        <DialogHeader className="flex flex-row items-center justify-between gap-3 border-b border-hairline px-6 pt-5 pb-3.5 text-left">
          <div className="flex items-center gap-2.5">
            {isRerunMode ? (
              <RotateCcw
                size={17}
                className="text-text-secondary"
                aria-hidden="true"
              />
            ) : (
              <Terminal
                size={17}
                className="text-text-secondary"
                aria-hidden="true"
              />
            )}
            <DialogTitle className="text-[17px] font-[650] tracking-[-0.02em] text-foreground">
              {modalTitle}
            </DialogTitle>
          </div>
          <Button
            type="button"
            variant="outline"
            size="icon"
            onClick={onClose}
            aria-label={dict.close}
            title={dict.close}
          >
            <X size={16} />
          </Button>
        </DialogHeader>

        <div className="flex max-h-[72vh] flex-col gap-4 overflow-y-auto px-6 py-5">
          {!isRerunMode && (
            <div className="self-start">
              <SegmentedControl
                value={mode}
                onChange={(next) => {
                  setMode(next);
                  setWalltimeMinutes(0);
                  setSubmitError(null);
                }}
                ariaLabel="Launch mode"
                options={[
                  { value: "batch", label: dict.launchModeBatch },
                  { value: "dev", label: lease.interactive },
                ]}
              />
            </div>
          )}

          {isRerunMode && availableNodes.length > 0 && (
            <label className="flex flex-col gap-1.5">
              <span className="text-[12.5px] font-semibold text-text-secondary">
                {dict.launchRerunWorkstationLabel}
              </span>
              <select
                className="h-9 w-full rounded-[10px] border border-strong bg-surface-subtle px-3 text-[13px] text-foreground outline-none focus-visible:border-tone-blue-solid"
                value={activeNode.node_id}
                onChange={(e) => {
                  const nextId = e.target.value;
                  if (
                    isRerunMode &&
                    rerunTemplate &&
                    nextId !== selectedNodeId &&
                    cpusOverride === String(rerunTemplate.cpus) &&
                    memOverride === String(rerunTemplate.mem_gb)
                  ) {
                    setCpusOverride("");
                    setMemOverride("");
                  }
                  setSelectedNodeId(nextId);
                  setSubmitError(null);
                }}
              >
                {availableNodes.map((item) => (
                  <option key={item.node_id} value={item.node_id}>
                    {cleanNodeTitle(item.display_name)} ({item.node_id} ·{" "}
                    {item.gpu_count} GPU)
                  </option>
                ))}
              </select>
            </label>
          )}

          <div
            className={cn(
              "grid gap-3.5",
              mode === "batch" ? "grid-cols-1 sm:grid-cols-2" : "grid-cols-1",
            )}
          >
            <div className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[12.5px] font-semibold text-text-secondary">
                  {dict.launchGpuCount}
                </span>
                {gpuCount < 0 && (
                  <span className="text-[11px] font-medium text-tone-blue">
                    {dict.launchRequiredCue}
                  </span>
                )}
              </div>
              <SegmentedControl
                value={String(gpuCount)}
                onChange={handleGpuChange}
                ariaLabel={dict.launchGpuCount}
                className={cn(
                  "w-full",
                  gpuCount < 0 && "ring-1 ring-tone-blue-solid/40",
                )}
                options={gpuOptions}
              />
            </div>

            {mode === "dev" ? (
              <div className="flex flex-col gap-2">
                <div className="flex items-center justify-between gap-2">
                  <label
                    htmlFor="launch-dev-duration"
                    className="text-[12.5px] font-semibold text-text-secondary"
                  >
                    {lease.duration}
                  </label>
                  {walltimeMinutes <= 0 && (
                    <span className="text-[11px] font-medium text-tone-blue">
                      {dict.launchRequiredCue}
                    </span>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <Input
                    id="launch-dev-duration"
                    type="number"
                    min={1}
                    max={isCpuOnly ? maxCpuWalltimeMin : 10080}
                    className={cn(
                      "w-[116px] tabular-nums",
                      walltimeMinutes <= 0 && "ring-1 ring-tone-blue-solid/40",
                    )}
                    value={walltimeMinutes || ""}
                    onChange={(event) => setWalltimeMinutes(Number(event.target.value))}
                  />
                  {INTERACTIVE_DURATION_CHIPS.filter(
                    (chip) => !isCpuOnly || chip.minutes <= maxCpuWalltimeMin,
                  ).map((chip) => {
                    const active = walltimeMinutes === chip.minutes;
                    return (
                      <button
                        key={chip.minutes}
                        type="button"
                        aria-pressed={active}
                        onClick={() => {
                          setWalltimeMinutes(chip.minutes);
                          setSubmitError(null);
                        }}
                        className={cn(
                          "inline-flex h-8 items-center gap-1 rounded-[8px] border px-2.5 text-[12px] font-medium tabular-nums transition-colors",
                          active
                            ? chip.approval
                              ? "border-tone-amber-solid/50 bg-tone-amber-soft text-tone-amber"
                              : "border-tone-blue-solid/50 bg-tone-blue-soft text-tone-blue"
                            : "border-hairline bg-surface-subtle text-text-secondary hover:border-strong hover:text-foreground",
                        )}
                      >
                        <span>{chip.label}</span>
                        {chip.approval && (
                          <span className="text-[10.5px] opacity-80">
                            · {dict.launchApprovalTag}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>
            ) : (
              <div className="flex flex-col gap-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[12.5px] font-semibold text-text-secondary">
                    {dict.launchWalltime}
                  </span>
                  {walltimeMinutes <= 0 && (
                    <span className="text-[11px] font-medium text-tone-blue">
                      {dict.launchRequiredCue}
                    </span>
                  )}
                </div>
                <SegmentedControl
                  value={String(effectiveWalltimeMinutes)}
                  onChange={(v) => setWalltimeMinutes(Number.parseInt(v, 10))}
                  ariaLabel={dict.launchWalltime}
                  className={cn(
                    "w-full",
                    walltimeMinutes <= 0 && "ring-1 ring-tone-blue-solid/40",
                  )}
                  options={availableDurationMinutes.map((mins) => ({
                    value: String(mins),
                    label: formatDurationToken(mins),
                  }))}
                />
              </div>
            )}
          </div>

          {mode === "dev" && (
            <div className="grid gap-3 text-[13px]">
              <label className="flex items-center gap-2">
                <input type="checkbox" checked={jupyter} onChange={(event) => setJupyter(event.target.checked)} />
                {lease.jupyter}
              </label>
              {approvalRequired && (
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className="grid gap-1">{lease.reason}<Input required value={leaseReason} onChange={(event) => setLeaseReason(event.target.value)} /></label>
                  <label className="grid min-w-0 gap-1">{lease.start}<Input type="datetime-local" value={leaseStart} onChange={(event) => setLeaseStart(event.target.value)} /><span className="text-text-tertiary">{!leaseStart && lease.immediate}</span></label>
                </div>
              )}
            </div>
          )}

          {/* Snapshot queue notice when requested GPUs exceed currently free GPUs */}
          {showQueueNotice && (
            <div
              role="status"
              className="flex items-center gap-2 rounded-[10px] bg-tone-amber-soft px-3 py-2 text-[12.5px] text-tone-amber"
            >
              <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
              <span>
                {dict.launchQueueNotice(effectiveGpus, activeNode.free_gpu_count)}
              </span>
            </div>
          )}

          {/* CPU-only pool ceiling warning */}
          {cpuPoolExceeded && (
            <div
              role="status"
              className="flex items-center gap-2 rounded-[10px] bg-tone-amber-soft px-3 py-2 text-[12.5px] text-tone-amber"
            >
              <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
              <span>
                {dict.launchCpuCapExceededWarning(
                  activeNode.cpu_partition_max_cpus,
                  activeNode.cpu_partition_max_mem_gb,
                )}
              </span>
            </div>
          )}

          {/* Proportional / slurm.conf default quota callout + collapsible override */}
          <div className="flex flex-col gap-1 rounded-[12px] bg-tone-blue-soft px-3.5 py-3 text-[12.5px] text-tone-blue tabular-nums">
            <div className="flex items-center justify-between gap-2">
              <strong className="text-[12.5px]">
                {isCpuOnly ? dict.launchQuotaCpuOnlyHeading : dict.launchQuotaHeading}
              </strong>
              {mode === "batch" && !isCpuOnly && !isRerunMode && (
                <button
                  type="button"
                  className="inline-flex items-center gap-1 border-0 bg-transparent p-0 text-[12px] font-semibold text-tone-blue hover:opacity-80"
                  onClick={() => {
                    if (showQuotaOverrides) {
                      setCpusOverride("");
                      setMemOverride("");
                    }
                    setShowQuotaOverrides((v) => !v);
                  }}
                >
                  <span>
                    {showQuotaOverrides
                      ? dict.launchHideQuotas
                      : dict.launchCustomizeQuotas}
                  </span>
                  {showQuotaOverrides ? (
                    <ChevronUp size={13} />
                  ) : (
                    <ChevronDown size={13} />
                  )}
                </button>
              )}
            </div>
            <span>
              {isCpuOnly
                ? dict.launchQuotaPerCpu(memGbPerCpu, cpuPartition)
                : dict.launchQuotaPerGpu(cpusPerGpu, memGbPerGpu)}
            </span>
            {isCpuOnly && (
              <span className="text-[12px] opacity-90">
                {dict.launchQuotaCpuOnlyCap(
                  activeNode.cpu_partition_max_cpus,
                  activeNode.cpu_partition_max_mem_gb,
                  formatMinutes(maxCpuWalltimeMin),
                )}
              </span>
            )}
            {gpuCount >= 0 && <span className="font-medium">
              {isCpuOnly
                ? dict.launchQuotaSelectedCpuOnly(
                    effectiveCpus,
                    effectiveMemGb,
                    cpuPartition,
                  )
                : dict.launchQuotaSelected(
                    effectiveGpus,
                    effectiveCpus,
                    effectiveMemGb,
                  )}
            </span>}
          </div>

          {/* CPU / RAM inputs: always visible for CPU-only or rerun edit, collapsible for GPU launch */}
          {(mode === "dev" || isCpuOnly || isRerunMode || showQuotaOverrides) && (
            <div className="grid grid-cols-2 gap-3">
              <label className="flex flex-col gap-1.5">
                <span className="text-[12.5px] font-semibold text-text-secondary">
                  {dict.launchCpuCoresOptional}
                </span>
                <Input
                  type="number"
                  min={1}
                  max={
                    isCpuOnly && activeNode.cpu_partition_max_cpus !== null
                      ? activeNode.cpu_partition_max_cpus
                      : allocatableCpus
                  }
                  className="tabular-nums"
                  value={cpusOverride}
                  placeholder={gpuCount >= 0 ? String(defaultCpus) : undefined}
                  onChange={(e) => setCpusOverride(e.target.value)}
                />
              </label>
              {isGpuSharedRam ? (
                <div className="flex flex-col justify-center gap-1 rounded-[10px] border border-hairline bg-surface-subtle px-3 py-2 text-[12px] text-text-secondary">
                  {dict.launchSharedRamNotice}
                </div>
              ) : (
                <label className="flex flex-col gap-1.5">
                  <span className="text-[12.5px] font-semibold text-text-secondary">
                    {dict.launchHostRamOptional}
                  </span>
                  <Input
                    type="number"
                    min={1}
                    max={
                      isCpuOnly && activeNode.cpu_partition_max_mem_gb !== null
                        ? activeNode.cpu_partition_max_mem_gb
                        : allocatableMemGb
                    }
                    className="tabular-nums"
                    value={memOverride}
                    placeholder={gpuCount >= 0 ? formatGbCompact(defaultMemGb) : undefined}
                    onChange={(e) => setMemOverride(e.target.value)}
                  />
                </label>
              )}
            </div>
          )}

          {mode === "batch" && (
            <div className="flex flex-col gap-3.5">
              <label className="flex flex-col gap-1.5">
                <span className="text-[12.5px] font-semibold text-text-secondary">
                  {dict.launchWorkDirLabel}
                </span>
                <Input
                  type="text"
                  className="font-mono"
                  value={workDir}
                  placeholder="/home/alice/projects/exp1"
                  onChange={(e) => setWorkDir(e.target.value)}
                />
                <span className="text-[11.5px] text-text-tertiary">
                  {dict.launchWorkDirHint(activeNode.node_id)}
                </span>
              </label>

              {isRerunMode ? (
                <div className="flex flex-col gap-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12.5px] font-semibold text-text-secondary">
                      {dict.launchRerunExecModeLabel}
                    </span>
                    <SegmentedControl
                      value={execMode}
                      onChange={(next) => {
                        setExecMode(next);
                        setSubmitError(null);
                      }}
                      ariaLabel={dict.launchRerunExecModeLabel}
                      options={[
                        { value: "script", label: dict.launchRerunModeScript },
                        { value: "command", label: dict.launchRerunModeCommand },
                      ]}
                    />
                  </div>

                  {execMode === "script" ? (
                    <label className="flex flex-col gap-1.5">
                      <span className="text-[12.5px] font-semibold text-text-secondary">
                        {dict.launchScriptPathLabel}
                      </span>
                      <Input
                        type="text"
                        className="font-mono"
                        value={scriptPath}
                        placeholder="/home/alice/projects/exp1/train.sh"
                        onChange={(e) => setScriptPath(e.target.value)}
                      />
                    </label>
                  ) : (
                    <label className="flex flex-col gap-1.5">
                      <span className="text-[12.5px] font-semibold text-text-secondary">
                        {dict.launchRerunCommandLabel}
                      </span>
                      <Input
                        type="text"
                        className="font-mono"
                        value={commandText}
                        placeholder={dict.launchCommandPlaceholder}
                        onChange={(e) => setCommandText(e.target.value)}
                      />
                    </label>
                  )}
                </div>
              ) : (
                <>
                  <label className="flex flex-col gap-1.5">
                    <span className="text-[12.5px] font-semibold text-text-secondary">
                      {dict.launchScriptPathLabel}
                    </span>
                    <Input
                      type="text"
                      className="font-mono"
                      value={scriptPath}
                      placeholder="/home/alice/projects/exp1/train.sh"
                      onChange={(e) => setScriptPath(e.target.value)}
                    />
                  </label>

                  <label className="flex flex-col gap-1.5">
                    <span className="text-[12.5px] font-semibold text-text-secondary">
                      {dict.launchArgsLabel}
                    </span>
                    <Input
                      type="text"
                      className="font-mono"
                      value={argsText}
                      placeholder="--epochs 50 --lr 1e-4"
                      onChange={(e) => setArgsText(e.target.value)}
                    />
                  </label>
                </>
              )}
            </div>
          )}

          <div className="overflow-x-auto rounded-[10px] border border-hairline bg-surface-subtle px-3.5 py-3 font-mono text-[12px] break-all whitespace-pre-wrap text-foreground">
            {resourcesSelected ? labCmd : dict.launchChooseResources}
          </div>

          {submitError && (
            <div
              role="alert"
              className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12.5px] text-tone-red"
            >
              <AlertCircle size={14} className="shrink-0" aria-hidden="true" />
              <span className="min-w-0 whitespace-pre-wrap break-words font-mono">{submitError}</span>
            </div>
          )}

          {warning && <pre role="status" className="m-0 whitespace-pre-wrap break-words rounded-[8px] bg-tone-amber-soft p-2 text-tone-amber">{warning}</pre>}
          {leaseSubmitted && mode === "dev" && (
            <div role="status" className="flex flex-wrap items-center justify-between gap-2 text-tone-green">
              {lease.success}
              {onViewLease && <Button type="button" size="sm" onClick={onViewLease}>{lease.view}</Button>}
            </div>
          )}

          {submittedJob && (
            <div
              role="status"
              className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] bg-tone-green-soft px-3.5 py-2.5 text-[12.5px] font-semibold text-tone-green"
            >
              <div className="flex items-center gap-2">
                <Check size={14} className="shrink-0" aria-hidden="true" />
                <span>{submittedJob.message}</span>
              </div>
              {onViewSubmittedJob && (
                <Button
                  type="button"
                  size="sm"
                  onClick={() =>
                    onViewSubmittedJob(submittedJob.nodeId, submittedJob.jobId)
                  }
                >
                  <span>{dict.launchViewJobCta(submittedJob.jobId)}</span>
                  <ArrowRight size={13} />
                </Button>
              )}
            </div>
          )}

          {!isAuthenticated && (
            <div className="flex flex-col gap-2.5 rounded-[12px] border border-hairline bg-surface-subtle px-3.5 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2 text-[12.5px] text-text-secondary">
                <div className="flex items-center gap-2">
                  <Lock
                    size={14}
                    className="shrink-0 text-text-tertiary"
                    aria-hidden="true"
                  />
                  <span>{dict.launchPairingHint}</span>
                </div>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() => setInlinePairOpen((v) => !v)}
                >
                  <KeyRound size={13} />
                  <span>{dict.launchPairNowBtn}</span>
                </Button>
              </div>

              {inlinePairOpen && (
                <form
                  onSubmit={(e) => void handleInlinePair(e)}
                  className="flex flex-col gap-2 border-t border-hairline pt-2.5"
                >
                  <span className="text-[12px] text-text-secondary">
                    {dict.launchPairInlineCodeLabel}
                  </span>
                  <div className="flex flex-wrap items-center gap-2">
                    <Input
                      type="text"
                      className="max-w-[200px] font-mono tracking-[0.08em] uppercase"
                      placeholder={dict.pairingCodePlaceholder}
                      value={pairCode}
                      onChange={(e) => setPairCode(e.target.value.toUpperCase())}
                      maxLength={16}
                      autoComplete="one-time-code"
                    />
                    <Button
                      type="submit"
                      size="sm"
                      disabled={pairBusy || pairCode.trim().length < 4}
                    >
                      {pairBusy
                        ? dict.pairingCodeSubmitting
                        : dict.pairingCodeSubmit}
                    </Button>
                  </div>
                  {pairError && (
                    <span role="alert" className="text-[12px] text-tone-red">
                      {pairError}
                    </span>
                  )}
                </form>
              )}
            </div>
          )}
        </div>

        <DialogFooter className="flex flex-row flex-wrap items-center justify-between gap-2.5 border-t border-hairline px-6 py-4 sm:justify-between">
          <div className="flex flex-wrap gap-2">
            {mode === "batch" && <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={!resourcesSelected}
              onClick={() => void handleCopy("slurm", slurmCmd)}
            >
              {copiedTarget === "slurm" ? <Check size={14} /> : <Copy size={14} />}
              <span>
                {copiedTarget === "slurm" ? dict.copied : dict.launchCopySlurm}
              </span>
            </Button>}

            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={!resourcesSelected || (mode === "dev" && !canSubmitLease)}
              onClick={() => void handleCopy("lab", labCmd)}
            >
              {copiedTarget === "lab" ? <Check size={14} /> : <Copy size={14} />}
              <span>
                {copiedTarget === "lab" ? dict.copied : dict.launchCopyCli}
              </span>
            </Button>
          </div>

          {isAuthenticated && (
            <Button
              type="button"
              disabled={submitting || (mode === "dev" ? !canSubmitLease : !resourcesSelected)}
              onClick={() => void handleWebSubmit()}
            >
              <Play size={14} />
              <span>
                {submitting
                  ? dict.launchSubmitting
                  : mode === "dev"
                    ? approvalRequired ? lease.approval : lease.submit
                    : isRerunMode
                    ? dict.launchRerunSubmitBtn
                    : dict.launchSubmitBtn}
              </span>
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

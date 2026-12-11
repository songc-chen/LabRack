import { useEffect, useMemo, useState, type FormEvent } from "react";
import {
  AlertCircle,
  CalendarClock,
  Check,
  Info,
  Shield,
  Users,
  X,
} from "lucide-react";
import {
  submitReservationRequest,
  type AdminRequestView,
} from "@/api/adminClient";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Pill } from "@/components/ui/pill";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { getDictionary, type Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type { NodeStatusView } from "@/types/api";
import { cleanNodeTitle } from "@/utils/format";

export interface ReservationRequestModalProps {
  node: NodeStatusView | null;
  nodes?: NodeStatusView[];
  currentUserId?: string | null;
  dict?: Dictionary;
  language?: "en" | "zh";
  maxDays?: number;
  onClose: () => void;
  onSubmitted?: (request: AdminRequestView) => void;
}

const DURATION_PRESETS = [12, 24, 48, 72, 168] as const;

export function ReservationRequestModal({
  node,
  nodes,
  currentUserId,
  dict: dictProp,
  language,
  maxDays = 7,
  onClose,
  onSubmitted,
}: ReservationRequestModalProps) {
  const dict = useMemo(
    () => dictProp ?? getDictionary(language ?? "en"),
    [dictProp, language],
  );
  const maxHours = Math.max(1, maxDays) * 24;

  const availableNodes = useMemo(() => {
    if (nodes && nodes.length > 0) return nodes;
    return node ? [node] : [];
  }, [node, nodes]);

  const [selectedNodeId, setSelectedNodeId] = useState<string>(
    node?.node_id ?? availableNodes[0]?.node_id ?? "",
  );
  const [wholeNode, setWholeNode] = useState<boolean>(false);
  const [gpuCount, setGpuCount] = useState<number>(1);
  const [collaboratorsInput, setCollaboratorsInput] = useState<string>("");
  const [durationHours, setDurationHours] = useState<number>(24);
  const [startTimeLocal, setStartTimeLocal] = useState<string>("");
  const [reason, setReason] = useState<string>("");
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [submittedRequest, setSubmittedRequest] =
    useState<AdminRequestView | null>(null);

  const activeNode = useMemo(() => {
    return (
      availableNodes.find((n) => n.node_id === selectedNodeId) ??
      node ??
      availableNodes[0] ??
      null
    );
  }, [availableNodes, selectedNodeId, node]);

  const targetNodeId = node?.node_id ?? null;
  const activeNodeId = activeNode?.node_id ?? null;
  const activeReservationScope = activeNode?.reservation_scope ?? null;
  const activeGpuCount = activeNode?.gpu_count ?? 1;

  useEffect(() => {
    if (!targetNodeId || !node) return;
    setSelectedNodeId(targetNodeId);
    const lockedWhole = node.reservation_scope === "whole_node_only";
    setWholeNode(lockedWhole);
    setGpuCount(lockedWhole ? node.gpu_count : 1);
    setCollaboratorsInput(currentUserId ?? "");
    setDurationHours(24);
    setStartTimeLocal("");
    setReason("");
    setError(null);
    setSubmittedRequest(null);
  }, [targetNodeId, currentUserId, node]);

  useEffect(() => {
    if (!targetNodeId || !activeNodeId) return;
    if (activeReservationScope === "whole_node_only") {
      setWholeNode(true);
      setGpuCount(activeGpuCount);
    } else if (wholeNode) {
      setGpuCount(activeGpuCount);
    } else {
      setGpuCount((prev) => Math.min(Math.max(1, prev), activeGpuCount));
    }
  }, [targetNodeId, activeNodeId, activeReservationScope, activeGpuCount, wholeNode]);

  const parsedCollaborators = useMemo(() => {
    const items: string[] = [];
    const seen = new Set<string>();
    const addId = (raw: string) => {
      const trimmed = raw.trim();
      if (trimmed && !seen.has(trimmed)) {
        seen.add(trimmed);
        items.push(trimmed);
      }
    };
    if (currentUserId) addId(currentUserId);
    for (const part of collaboratorsInput.split(/[\s,;]+/)) {
      addId(part);
    }
    return items;
  }, [collaboratorsInput, currentUserId]);

  if (!node || !activeNode) return null;

  const isWholeNodeLocked = activeNode.reservation_scope === "whole_node_only";
  const effectiveWholeNode = isWholeNodeLocked ? true : wholeNode;
  const effectiveGpuCount = effectiveWholeNode ? activeNode.gpu_count : gpuCount;

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);

    if (parsedCollaborators.length < 1 || parsedCollaborators.length > 3) {
      setError(dict.resErrCollaborators);
      return;
    }

    if (
      !Number.isFinite(durationHours) ||
      durationHours <= 0 ||
      durationHours > maxHours
    ) {
      setError(dict.resErrDuration(maxHours, maxDays));
      return;
    }

    const trimmedReason = reason.trim();
    if (!trimmedReason) {
      setError(dict.resErrReason);
      return;
    }

    let isoStart: string | null = null;
    if (startTimeLocal.trim()) {
      const parsedDate = new Date(startTimeLocal);
      if (Number.isNaN(parsedDate.getTime())) {
        setError(dict.resErrStartTime);
        return;
      }
      isoStart = parsedDate.toISOString();
    }

    setSubmitting(true);
    try {
      const created = await submitReservationRequest({
        node_id: activeNode.node_id,
        gpu_count: effectiveGpuCount,
        whole_node: effectiveWholeNode,
        collaborators: parsedCollaborators,
        start_time: isoStart,
        duration_hours: Math.round(durationHours),
        reason: trimmedReason,
      });
      setSubmittedRequest(created);
      onSubmitted?.(created);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : dict.resErrSubmitFailed,
      );
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={Boolean(node)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        showCloseButton={false}
        className="gap-0 overflow-hidden p-0 sm:max-w-[560px]"
        aria-label={dict.resModalAria(cleanNodeTitle(activeNode.display_name))}
      >
        <DialogHeader className="flex flex-row items-center justify-between gap-3 border-b border-hairline px-6 pt-5 pb-3.5 text-left">
          <div className="flex items-center gap-2.5">
            <Shield size={17} className="text-tone-purple" aria-hidden="true" />
            <DialogTitle className="text-[17px] font-[650] tracking-[-0.02em] text-foreground">
              {dict.resModalTitle}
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

        <form onSubmit={(e) => void handleSubmit(e)}>
          <div className="flex max-h-[72vh] flex-col gap-4 overflow-y-auto px-6 py-5">
            {availableNodes.length > 1 && (
              <label className="flex flex-col gap-1.5">
                <span className="text-[12.5px] font-semibold text-text-secondary">
                  {dict.resWorkstationLabel}
                </span>
                <select
                  className="h-9 w-full rounded-[10px] border border-strong bg-surface-subtle px-3 text-[13px] text-foreground outline-none focus-visible:border-tone-blue-solid"
                  value={activeNode.node_id}
                  onChange={(e) => setSelectedNodeId(e.target.value)}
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

            {isWholeNodeLocked ? (
              <div className="flex flex-col gap-1 rounded-[12px] bg-tone-purple-soft px-3.5 py-3 text-[12.5px] text-tone-purple">
                <div className="flex items-center gap-1.5 font-[650]">
                  <Info size={14} className="shrink-0" aria-hidden="true" />
                  <span>
                    {dict.resWholeNodeLockedTitle(
                      activeNode.node_id,
                      activeNode.slurm_version,
                    )}
                  </span>
                </div>
                <span>{dict.resWholeNodeLockedBody}</span>
              </div>
            ) : (
              <div className="flex flex-col gap-1.5">
                <span className="text-[12.5px] font-semibold text-text-secondary">
                  {dict.resScopeLabel}
                </span>
                <div className="self-start">
                  <SegmentedControl
                    value={effectiveWholeNode ? "whole" : "partial"}
                    onChange={(v) => {
                      const nextWhole = v === "whole";
                      setWholeNode(nextWhole);
                      if (nextWhole) setGpuCount(activeNode.gpu_count);
                    }}
                    ariaLabel={dict.resScopeLabel}
                    options={[
                      { value: "partial", label: dict.resScopePartial },
                      {
                        value: "whole",
                        label: dict.resScopeWhole(activeNode.gpu_count),
                      },
                    ]}
                  />
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="flex flex-col gap-1.5">
                <span className="text-[12.5px] font-semibold text-text-secondary">
                  {dict.resGpuCountLabel}
                </span>
                {effectiveWholeNode ? (
                  <div className="flex h-9 items-center rounded-[10px] border border-strong bg-surface-subtle px-3 text-[13px] text-text-secondary tabular-nums">
                    {dict.resWholeNodeCount(activeNode.gpu_count)}
                  </div>
                ) : (
                  <SegmentedControl
                    value={String(gpuCount)}
                    onChange={(v) => setGpuCount(Number.parseInt(v, 10))}
                    ariaLabel={dict.resGpuCountLabel}
                    className="w-full"
                    options={Array.from(
                      { length: activeNode.gpu_count },
                      (_, i) => ({
                        value: String(i + 1),
                        label: String(i + 1),
                      }),
                    )}
                  />
                )}
              </div>

              <label className="flex flex-col gap-1.5">
                <span className="text-[12.5px] font-semibold text-text-secondary">
                  {dict.resDurationLabel(maxHours, maxDays)}
                </span>
                <Input
                  type="number"
                  min={1}
                  max={maxHours}
                  className="tabular-nums"
                  value={durationHours}
                  onChange={(e) =>
                    setDurationHours(
                      Math.max(0, Number.parseInt(e.target.value || "0", 10)),
                    )
                  }
                />
              </label>
            </div>

            <div className="flex flex-wrap gap-1.5">
              {DURATION_PRESETS.filter((h) => h <= maxHours).map((hours) => (
                <button
                  key={hours}
                  type="button"
                  aria-pressed={durationHours === hours}
                  className={cn(
                    "inline-flex items-center rounded-full border px-3 py-1 text-[12px] font-medium tabular-nums transition-colors",
                    durationHours === hours
                      ? "border-tone-blue-solid bg-tone-blue-soft text-tone-blue"
                      : "border-hairline bg-surface-subtle text-text-secondary hover:border-strong hover:text-foreground",
                  )}
                  onClick={() => setDurationHours(hours)}
                >
                  {hours >= 24 && hours % 24 === 0
                    ? `${hours / 24}d (${hours}h)`
                    : `${hours}h`}
                </button>
              ))}
            </div>

            <label className="flex flex-col gap-1.5">
              <span className="flex items-center gap-1.5 text-[12.5px] font-semibold text-text-secondary">
                <Users size={13} aria-hidden="true" />
                <span>{dict.resCollaboratorsLabel}</span>
              </span>
              <Input
                type="text"
                className="font-mono"
                value={collaboratorsInput}
                onChange={(e) => setCollaboratorsInput(e.target.value)}
                placeholder={currentUserId ? `${currentUserId}, bob` : "alice, bob"}
              />
              <div className="flex flex-wrap items-center gap-1.5">
                {parsedCollaborators.map((cid) => (
                  <Pill key={cid} tone="purple" size="sm" className="font-mono">
                    {cid}
                  </Pill>
                ))}
                <span className="text-[11.5px] text-text-tertiary tabular-nums">
                  {parsedCollaborators.length}/3
                </span>
              </div>
            </label>

            <label className="flex flex-col gap-1.5">
              <span className="flex items-center gap-1.5 text-[12.5px] font-semibold text-text-secondary">
                <CalendarClock size={13} aria-hidden="true" />
                <span>{dict.resStartTimeLabel}</span>
              </span>
              <Input
                type="datetime-local"
                className="tabular-nums"
                value={startTimeLocal}
                onChange={(e) => setStartTimeLocal(e.target.value)}
              />
            </label>

            <label className="flex flex-col gap-1.5">
              <span className="text-[12.5px] font-semibold text-text-secondary">
                {dict.resReasonLabel}
              </span>
              <Input
                type="text"
                maxLength={500}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder={dict.resReasonPlaceholder}
              />
            </label>

            <div className="text-[12px] leading-[1.45] text-text-tertiary">
              {dict.resNonPreemptiveNote}
            </div>

            {error && (
              <div
                role="alert"
                className="flex items-center gap-2 rounded-[10px] bg-tone-red-soft px-3 py-2 text-[12.5px] text-tone-red"
              >
                <AlertCircle size={14} className="shrink-0" aria-hidden="true" />
                <span>{error}</span>
              </div>
            )}

            {submittedRequest && (
              <div
                role="status"
                className="flex items-center gap-2 rounded-[10px] bg-tone-green-soft px-3 py-2 text-[12.5px] font-semibold text-tone-green"
              >
                <Check size={14} className="shrink-0" aria-hidden="true" />
                <span>{dict.resSubmittedMsg(submittedRequest.request_id)}</span>
              </div>
            )}
          </div>

          <DialogFooter className="flex flex-row items-center justify-between border-t border-hairline px-6 py-4 sm:justify-between">
            <Button type="button" variant="secondary" size="sm" onClick={onClose}>
              {dict.resCancelBtn}
            </Button>
            <Button type="submit" disabled={submitting}>
              <Shield size={14} />
              <span>
                {submitting ? dict.resSubmittingBtn : dict.resSubmitBtn}
              </span>
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

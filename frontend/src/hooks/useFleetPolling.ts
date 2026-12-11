import { useCallback, useEffect, useRef, useState } from "react";
import { fetchFleet } from "../api/client";
import type { FleetStatusResponse, GpuSparkSample } from "../types/api";
import { clampPct } from "../utils/format";

const MAX_SPARKLINE_SAMPLES = 30;
const DEFAULT_POLL_MS = 5000;

export type SparklineHistoryMap = Record<string, GpuSparkSample[]>;

export function sparkKey(nodeId: string, gpuIndex: number): string {
  return `${nodeId}:${gpuIndex}`;
}

export function useFleetPolling(staleNode: string | null) {
  const [fleet, setFleet] = useState<FleetStatusResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);
  const [secondsSinceSync, setSecondsSinceSync] = useState<number>(0);
  const [sparklines, setSparklines] = useState<SparklineHistoryMap>({});

  const inFlightRef = useRef<boolean>(false);
  const staleNodeRef = useRef<string | null>(staleNode);
  staleNodeRef.current = staleNode;

  const appendSparklineSamples = useCallback((data: FleetStatusResponse) => {
    const nowMs = Date.now();
    setSparklines((prev) => {
      const next: SparklineHistoryMap = { ...prev };
      for (const node of data.nodes) {
        if (node.health !== "online") continue;
        for (const gpu of node.gpus) {
          if (!gpu.observed_usage) continue;
          const key = sparkKey(node.node_id, gpu.index);
          const vramPct =
            gpu.observed_usage.vram_total_gb > 0
              ? clampPct(
                  (gpu.observed_usage.vram_used_gb /
                    gpu.observed_usage.vram_total_gb) *
                    100,
                )
              : 0;
          const sample: GpuSparkSample = {
            timestampMs: nowMs,
            computePct: clampPct(gpu.observed_usage.compute_utilization_pct),
            vramPct,
          };
          const existing = next[key] ?? [];
          const updated = [...existing, sample];
          next[key] =
            updated.length > MAX_SPARKLINE_SAMPLES
              ? updated.slice(updated.length - MAX_SPARKLINE_SAMPLES)
              : updated;
        }
      }
      return next;
    });
  }, []);

  const loadFleet = useCallback(
    async (silent: boolean) => {
      if (inFlightRef.current) return;
      inFlightRef.current = true;
      if (silent) {
        setIsRefreshing(true);
      } else {
        setLoading(true);
      }
      try {
        const data = await fetchFleet(staleNodeRef.current);
        setFleet(data);
        setError(null);
        setLastSyncedAt(Date.now());
        setSecondsSinceSync(0);
        appendSparklineSamples(data);
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Failed to load fleet status";
        setError(message);
      } finally {
        inFlightRef.current = false;
        setLoading(false);
        setIsRefreshing(false);
      }
    },
    [appendSparklineSamples],
  );

  // Initial load and reload when ?stale_node= changes.
  useEffect(() => {
    void loadFleet(false);
  }, [staleNode, loadFleet]);

  // Silent background polling at the server-advertised interval (default 5s).
  useEffect(() => {
    const intervalMs = Math.max(
      2000,
      (fleet?.refresh_interval_seconds ?? 5) * 1000 || DEFAULT_POLL_MS,
    );
    const id = window.setInterval(() => {
      if (document.visibilityState === "hidden") return;
      void loadFleet(true);
    }, intervalMs);
    return () => window.clearInterval(id);
  }, [fleet?.refresh_interval_seconds, loadFleet]);

  // Live relative seconds ticker for the subtle top-bar sync indicator.
  useEffect(() => {
    const id = window.setInterval(() => {
      if (lastSyncedAt === null) return;
      setSecondsSinceSync(Math.max(0, Math.floor((Date.now() - lastSyncedAt) / 1000)));
    }, 1000);
    return () => window.clearInterval(id);
  }, [lastSyncedAt]);

  return {
    fleet,
    loading,
    isRefreshing,
    error,
    secondsSinceSync,
    sparklines,
    refresh: () => void loadFleet(false),
  };
}

import { cn } from "@/lib/utils";
import type { NodeHealth } from "@/types/api";

const HEALTH_DOT_CLASSES: Record<NodeHealth, string> = {
  online: "bg-tone-green-solid",
  stale: "bg-tone-amber-solid",
  offline: "bg-tone-red-solid",
  unknown: "bg-tone-gray",
};

interface StatusDotProps {
  health: NodeHealth;
  className?: string;
}

export function StatusDot({ health, className }: StatusDotProps) {
  return (
    <span
      className={cn(
        "inline-block size-2 shrink-0 rounded-full",
        HEALTH_DOT_CLASSES[health] ?? HEALTH_DOT_CLASSES.unknown,
        className,
      )}
      aria-hidden="true"
    />
  );
}

import { cn } from "@/lib/utils";
import type { PillTone } from "./pill";

const FILL_CLASSES: Record<PillTone, string> = {
  green: "bg-tone-green-solid",
  blue: "bg-tone-blue-solid",
  teal: "bg-tone-teal-solid",
  purple: "bg-tone-purple-solid",
  amber: "bg-tone-amber-solid",
  red: "bg-tone-red-solid",
  gray: "bg-tone-gray",
};

interface ProgressBarProps {
  value: number;
  tone?: PillTone;
  className?: string;
}

export function ProgressBar({
  value,
  tone = "blue",
  className,
}: ProgressBarProps) {
  const clamped = Math.max(0, Math.min(100, value));
  return (
    <div
      className={cn(
        "h-1.5 w-full shrink-0 overflow-hidden rounded-full bg-surface-subtle",
        className,
      )}
    >
      <div
        className={cn(
          "h-full rounded-full transition-[width] duration-350 ease-out",
          FILL_CLASSES[tone],
        )}
        style={{ width: `${clamped}%` }}
      />
    </div>
  );
}

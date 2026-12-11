import * as React from "react";
import { cn } from "@/lib/utils";

export function EmptyState({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn(
        "flex flex-col items-center gap-2.5 rounded-[var(--radius-lg)] border border-dashed border-strong bg-surface-subtle px-5 py-9 text-center text-[13.5px] text-text-secondary",
        className,
      )}
      {...props}
    />
  );
}

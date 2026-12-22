import { useState } from "react";
import { Check, Copy } from "lucide-react";
import { cn } from "@/lib/utils";
import { copyToClipboard } from "@/utils/format";

interface CommandChipProps {
  command: string;
  copyLabel: string;
  copiedLabel: string;
  className?: string;
  wrap?: boolean;
}

export function CommandChip({
  command,
  copyLabel,
  copiedLabel,
  className,
  wrap = false,
}: CommandChipProps) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    const ok = await copyToClipboard(command);
    if (!ok) return;
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1800);
  };

  return (
    <div
      className={cn(
        "flex items-center justify-between gap-2 rounded-[8px] border border-hairline bg-surface px-2.5 py-1.5 text-[11.5px] text-foreground",
        wrap && "items-start",
        className,
      )}
    >
      <code
        className={cn(
          "min-w-0 font-mono",
          wrap ? "break-words whitespace-pre-wrap" : "truncate",
        )}
      >
        {command}
      </code>
      <button
        type="button"
        className="inline-flex shrink-0 items-center gap-1 rounded px-1 py-0.5 text-[11.5px] font-semibold text-tone-blue transition-opacity hover:opacity-80"
        onClick={() => void handleCopy()}
      >
        {copied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
        <span>{copied ? copiedLabel : copyLabel}</span>
      </button>
    </div>
  );
}

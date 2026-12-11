import { useState } from "react";
import { Check, Copy } from "lucide-react";
import { cn } from "@/lib/utils";
import { copyToClipboard } from "@/utils/format";

interface CommandChipProps {
  command: string;
  copyLabel: string;
  copiedLabel: string;
  className?: string;
}

export function CommandChip({
  command,
  copyLabel,
  copiedLabel,
  className,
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
        className,
      )}
    >
      <code className="min-w-0 truncate font-mono">{command}</code>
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

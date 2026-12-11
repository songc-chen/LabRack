import { useState, type FormEvent } from "react";
import { Check, Copy, KeyRound } from "lucide-react";
import { ApiError, exchangePairingCode } from "@/api/client";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { Dictionary } from "@/i18n/dictionary";
import { copyToClipboard } from "@/utils/format";

interface PairingCardProps {
  dict: Dictionary;
  note?: string;
  onPaired?: () => void;
}

const PAIR_COMMAND = "lab auth web";

export function PairingCard({ dict, note, onPaired }: PairingCardProps) {
  const [copied, setCopied] = useState(false);
  const [code, setCode] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleCopy = async () => {
    const ok = await copyToClipboard(PAIR_COMMAND);
    if (!ok) return;
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1800);
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const cleaned = code.trim();
    if (!cleaned) return;
    setSubmitting(true);
    setError(null);
    try {
      await exchangePairingCode(cleaned);
      setCode("");
      window.dispatchEvent(new CustomEvent("labgpu:auth-changed"));
      onPaired?.();
    } catch (err) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError(err instanceof Error ? err.message : "Pairing failed");
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="flex flex-col gap-[18px] rounded-[var(--radius-xl)] border border-hairline bg-surface px-7 py-6 shadow-[var(--shadow-card)]">
      <div className="flex items-start gap-3.5">
        <span
          className="grid size-10 shrink-0 place-items-center rounded-[12px] bg-tone-blue-soft text-tone-blue"
          aria-hidden="true"
        >
          <KeyRound size={20} />
        </span>
        <div>
          <h2 className="m-0 text-[18px] font-[650] tracking-[-0.015em] text-foreground">
            {dict.pairingTitle}
          </h2>
          <p className="mt-1.5 mb-0 max-w-[640px] text-text-secondary">
            {dict.pairingSubtitle}
          </p>
          {note && (
            <p className="mt-1.5 mb-0 text-[12.5px] text-text-tertiary">
              {note}
            </p>
          )}
        </div>
      </div>

      <div className="grid grid-cols-3 gap-3.5 max-[960px]:grid-cols-1">
        {dict.pairingSteps.map((step, idx) => (
          <div
            key={step.title}
            className="flex flex-col gap-2 rounded-[var(--radius-md)] bg-surface-subtle px-[15px] py-3.5"
          >
            <div className="flex items-center gap-2">
              <span className="grid size-[22px] shrink-0 place-items-center rounded-full bg-tone-blue-soft text-[12px] font-bold text-tone-blue tabular-nums">
                {idx + 1}
              </span>
              <span className="text-[13.5px] font-semibold text-foreground">
                {step.title}
              </span>
            </div>
            <p className="m-0 flex-1 text-[12.5px] leading-[1.45] text-text-secondary">
              {step.detail}
            </p>
          </div>
        ))}
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3 rounded-[12px] border border-hairline bg-surface-subtle px-4 py-3">
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-[12.5px] text-text-tertiary">
            {dict.pairingCommandLabel}
          </span>
          <code className="font-mono text-[13.5px] font-semibold text-foreground">
            {PAIR_COMMAND}
          </code>
        </div>
        <Button type="button" onClick={() => void handleCopy()}>
          {copied ? <Check size={15} /> : <Copy size={15} />}
          <span>{copied ? dict.copied : dict.copy}</span>
        </Button>
      </div>

      <form
        onSubmit={(e) => void handleSubmit(e)}
        className="flex flex-col gap-2"
      >
        <label
          htmlFor="pairing-code-input"
          className="text-[12.5px] font-semibold text-text-secondary"
        >
          {dict.pairingCodeLabel}
        </label>
        <div className="flex flex-wrap items-center gap-2.5">
          <Input
            id="pairing-code-input"
            type="text"
            className="max-w-[220px] font-mono tracking-[0.08em] uppercase"
            placeholder={dict.pairingCodePlaceholder}
            value={code}
            onChange={(e) => setCode(e.target.value.toUpperCase())}
            maxLength={16}
            autoComplete="one-time-code"
          />
          <Button
            type="submit"
            variant="secondary"
            size="sm"
            disabled={submitting || code.trim().length < 4}
          >
            {submitting ? dict.pairingCodeSubmitting : dict.pairingCodeSubmit}
          </Button>
        </div>
        {error && (
          <div role="alert" className="text-[12.5px] text-tone-red">
            {dict.pairingErrorPrefix}: {error}
          </div>
        )}
      </form>
    </section>
  );
}

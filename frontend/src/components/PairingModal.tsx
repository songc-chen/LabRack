import { useEffect, useState, type FormEvent } from "react";
import { KeyRound, X } from "lucide-react";
import { ApiError, exchangePairingCode } from "@/api/client";
import { Button } from "@/components/ui/button";
import { CommandChip } from "@/components/ui/command-chip";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import type { Dictionary } from "@/i18n/dictionary";

interface PairingModalProps {
  open: boolean;
  dict: Dictionary;
  onClose: () => void;
  onPaired?: () => void;
}

const PAIR_COMMAND = "lab auth web";

export function PairingModal({
  open,
  dict,
  onClose,
  onPaired,
}: PairingModalProps) {
  const [code, setCode] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setCode("");
      setError(null);
      setSubmitting(false);
    }
  }, [open]);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const cleaned = code.trim();
    if (cleaned.length < 4 || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      await exchangePairingCode(cleaned);
      setCode("");
      window.dispatchEvent(new CustomEvent("labgpu:auth-changed"));
      onPaired?.();
      onClose();
    } catch (err) {
      if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError(err instanceof Error ? err.message : dict.pairingErrorPrefix);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent
        showCloseButton={false}
        className="gap-0 overflow-hidden p-0 sm:max-w-[440px]"
      >
        <DialogHeader className="flex flex-row items-start justify-between gap-3 border-b border-hairline px-6 py-5 text-left">
          <div className="flex items-start gap-3">
            <span
              className="grid size-9 shrink-0 place-items-center rounded-[11px] bg-tone-blue-soft text-tone-blue"
              aria-hidden="true"
            >
              <KeyRound size={18} />
            </span>
            <div className="space-y-1">
              <DialogTitle className="text-[17px] font-[650] tracking-[-0.02em] text-foreground">
                {dict.pairingTitle}
              </DialogTitle>
              <DialogDescription className="text-[12.5px] leading-[1.45] text-text-secondary">
                {dict.pairingModalSubtitle}
              </DialogDescription>
            </div>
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

        <div className="flex flex-col gap-4 px-6 py-5">
          <div className="flex flex-col gap-1.5">
            <span className="text-[12px] font-semibold text-text-secondary">
              {dict.pairingCommandLabel}
            </span>
            <CommandChip
              command={PAIR_COMMAND}
              copyLabel={dict.copy}
              copiedLabel={dict.copied}
              wrap
            />
          </div>

          <form
            onSubmit={(e) => void handleSubmit(e)}
            className="flex flex-col gap-2"
          >
            <label
              htmlFor="pairing-modal-code"
              className="text-[12px] font-semibold text-text-secondary"
            >
              {dict.pairingCodeLabel}
            </label>
            <div className="flex items-center gap-2">
              <Input
                id="pairing-modal-code"
                type="text"
                autoFocus
                className="flex-1 font-mono tracking-[0.08em] uppercase"
                placeholder={dict.pairingCodePlaceholder}
                value={code}
                onChange={(e) => setCode(e.target.value.toUpperCase())}
                maxLength={16}
                autoComplete="one-time-code"
              />
              <Button
                type="submit"
                size="sm"
                disabled={submitting || code.trim().length < 4}
              >
                {submitting
                  ? dict.pairingCodeSubmitting
                  : dict.onboardingPairInlineSubmit}
              </Button>
            </div>
            {error && (
              <div role="alert" className="text-[12.5px] text-tone-red">
                {dict.pairingErrorPrefix}: {error}
              </div>
            )}
          </form>
        </div>
      </DialogContent>
    </Dialog>
  );
}

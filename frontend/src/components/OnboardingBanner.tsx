import { useState, type FormEvent } from "react";
import { Sparkles, X } from "lucide-react";
import { ApiError, exchangePairingCode } from "@/api/client";
import { Button } from "@/components/ui/button";
import { CommandChip } from "@/components/ui/command-chip";
import { Input } from "@/components/ui/input";
import { Pill } from "@/components/ui/pill";
import type { Dictionary, Locale } from "@/i18n/dictionary";
import type { OnboardingGuideResponse } from "@/types/api";

interface OnboardingBannerProps {
  guide: OnboardingGuideResponse | null;
  dict: Dictionary;
  locale: Locale;
  isAuthenticated?: boolean;
  onDismiss: () => void;
}

export function OnboardingBanner({
  guide,
  dict,
  locale,
  isAuthenticated = false,
  onDismiss,
}: OnboardingBannerProps) {
  const [pairCode, setPairCode] = useState("");
  const [pairBusy, setPairBusy] = useState(false);
  const [pairError, setPairError] = useState<string | null>(null);

  if (!guide || guide.steps.length === 0) return null;

  const handleInlinePair = async (e: FormEvent) => {
    e.preventDefault();
    const cleaned = pairCode.trim();
    if (cleaned.length < 4 || pairBusy) return;
    setPairBusy(true);
    setPairError(null);
    try {
      await exchangePairingCode(cleaned);
      setPairCode("");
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

  return (
    <section
      className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface px-[22px] py-5 shadow-[var(--shadow-card)]"
      aria-label={dict.onboardingTitle}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <Pill tone="blue">
            <Sparkles size={12} aria-hidden="true" />
            <span>{dict.onboardingBadge(guide.estimated_seconds)}</span>
          </Pill>
          <h2 className="m-0 text-[15px] font-[650] tracking-[-0.015em] text-foreground">
            {dict.onboardingTitle}
          </h2>
        </div>
        <Button
          type="button"
          variant="outline"
          size="icon"
          onClick={onDismiss}
          title={dict.onboardingDismiss}
          aria-label={dict.onboardingDismiss}
        >
          <X size={15} />
        </Button>
      </div>

      <div className="grid grid-cols-3 gap-3.5 max-[960px]:grid-cols-1">
        {guide.steps.map((step, index) => {
          const zhCopy =
            locale === "zh" ? dict.onboardingStepsZh[index] : undefined;
          const title = zhCopy?.title ?? step.title;
          const summary = zhCopy?.summary ?? step.summary;
          const isPairingStep = index === 0;

          return (
            <div
              key={step.step}
              className="flex flex-col gap-2 rounded-[var(--radius-md)] bg-surface-subtle px-[15px] py-3.5"
            >
              <div className="flex items-center gap-2">
                <span className="grid size-[22px] shrink-0 place-items-center rounded-full bg-tone-blue-soft text-[12px] font-bold text-tone-blue tabular-nums">
                  {step.step}
                </span>
                <span className="text-[13.5px] font-semibold text-foreground">
                  {title}
                </span>
              </div>
              <p className="m-0 flex-1 text-[12.5px] leading-[1.45] text-text-secondary">
                {summary}
              </p>
              <CommandChip
                command={step.command_example}
                copyLabel={dict.copy}
                copiedLabel={dict.copied}
                wrap
              />
              {isPairingStep && !isAuthenticated && (
                <form
                  onSubmit={(e) => void handleInlinePair(e)}
                  className="mt-0.5 flex flex-col gap-1.5"
                >
                  <div className="flex items-center gap-1.5">
                    <Input
                      type="text"
                      className="h-8 min-w-0 flex-1 bg-surface font-mono text-[12px] tracking-[0.06em] uppercase"
                      placeholder={dict.onboardingPairInlinePlaceholder}
                      value={pairCode}
                      onChange={(e) => setPairCode(e.target.value.toUpperCase())}
                      maxLength={16}
                      autoComplete="one-time-code"
                      aria-label={dict.pairingCodeLabel}
                    />
                    <Button
                      type="submit"
                      size="sm"
                      className="h-8 shrink-0 px-3 text-[12px]"
                      disabled={pairBusy || pairCode.trim().length < 4}
                    >
                      {pairBusy
                        ? dict.pairingCodeSubmitting
                        : dict.onboardingPairInlineSubmit}
                    </Button>
                  </div>
                  {pairError && (
                    <span role="alert" className="text-[11.5px] text-tone-red">
                      {pairError}
                    </span>
                  )}
                </form>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}

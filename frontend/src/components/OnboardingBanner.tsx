import { Sparkles, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { CommandChip } from "@/components/ui/command-chip";
import { Pill } from "@/components/ui/pill";
import type { Dictionary, Locale } from "@/i18n/dictionary";
import type { OnboardingGuideResponse } from "@/types/api";

interface OnboardingBannerProps {
  guide: OnboardingGuideResponse | null;
  dict: Dictionary;
  locale: Locale;
  onDismiss: () => void;
}

export function OnboardingBanner({
  guide,
  dict,
  locale,
  onDismiss,
}: OnboardingBannerProps) {
  if (!guide || guide.steps.length === 0) return null;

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
              />
            </div>
          );
        })}
      </div>
    </section>
  );
}

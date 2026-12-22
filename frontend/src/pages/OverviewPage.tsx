import { useState } from "react";
import { KpiStrip } from "@/components/KpiStrip";
import { OnboardingBanner } from "@/components/OnboardingBanner";
import { WorkstationCard } from "@/components/WorkstationCard";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import type { Dictionary, Locale } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type {
  DrawerSelection,
  FleetStatusResponse,
  OnboardingGuideResponse,
} from "@/types/api";

interface OverviewPageProps {
  fleet: FleetStatusResponse;
  onboarding: OnboardingGuideResponse | null;
  showOnboarding: boolean;
  isAuthenticated?: boolean;
  dict: Dictionary;
  locale: Locale;
  onDismissOnboarding: () => void;
  onOpenNode: (nodeId: string) => void;
  onSelect: (selection: DrawerSelection) => void;
}

export function OverviewPage({
  fleet,
  onboarding,
  showOnboarding,
  isAuthenticated = false,
  dict,
  locale,
  onDismissOnboarding,
  onOpenNode,
  onSelect,
}: OverviewPageProps) {
  const [freeOnly, setFreeOnly] = useState<boolean>(false);

  const hasAnyNodes = fleet.nodes.length > 0;
  const visibleNodes = freeOnly
    ? fleet.nodes.filter(
        (node) => node.health === "online" && node.free_gpu_count > 0,
      )
    : fleet.nodes;

  return (
    <>
      {showOnboarding && (
        <OnboardingBanner
          guide={onboarding}
          dict={dict}
          locale={locale}
          isAuthenticated={isAuthenticated}
          onDismiss={onDismissOnboarding}
        />
      )}

      <KpiStrip summary={fleet.summary} dict={dict} />

      <div className="flex items-center justify-between gap-3">
        <button
          type="button"
          className={cn(
            "inline-flex items-center gap-2 rounded-full border px-3.5 py-[7px] text-[13px] font-medium transition-all duration-150",
            freeOnly
              ? "border-transparent bg-tone-green-soft text-tone-green"
              : "border-hairline bg-surface text-text-secondary hover:border-strong hover:text-foreground",
          )}
          aria-pressed={freeOnly}
          onClick={() => setFreeOnly((prev) => !prev)}
        >
          <span
            className={cn(
              "size-2 rounded-full",
              freeOnly ? "bg-tone-green-solid" : "bg-text-tertiary",
            )}
            aria-hidden="true"
          />
          <span>{dict.freeGpusOnly}</span>
        </button>
      </div>

      {!hasAnyNodes ? (
        <EmptyState>
          <span>{dict.noWorkstationsConfigured}</span>
        </EmptyState>
      ) : visibleNodes.length === 0 ? (
        <EmptyState>
          <span>{dict.noNodesMatchFilter}</span>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={() => setFreeOnly(false)}
          >
            {dict.showAllWorkstations}
          </Button>
        </EmptyState>
      ) : (
        <div className="flex flex-col gap-5">
          {visibleNodes.map((node) => (
            <WorkstationCard
              key={node.node_id}
              node={node}
              dict={dict}
              onOpenNode={onOpenNode}
              onSelect={onSelect}
            />
          ))}
        </div>
      )}
    </>
  );
}

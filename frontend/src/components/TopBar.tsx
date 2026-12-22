import { Github, HelpCircle, Menu, Moon, Sun } from "lucide-react";
import { Button } from "@/components/ui/button";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { SimpleTooltip } from "@/components/ui/tooltip";
import type { ThemeMode } from "@/hooks/usePreferences";
import type { Dictionary, Locale } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";

interface TopBarProps {
  title: string;
  dict: Dictionary;
  locale: Locale;
  theme: ThemeMode;
  isRefreshing: boolean;
  secondsSinceSync: number;
  staleNode: string | null;
  onOpenMobileMenu: () => void;
  onShowOnboarding: () => void;
  onSetLocale: (locale: Locale) => void;
  onToggleTheme: () => void;
  onClearStaleNode: () => void;
}

const GITHUB_REPO_URL = "https://github.com/songc-chen/LabRack";

const LOCALE_OPTIONS: Array<{ value: Locale; label: string }> = [
  { value: "en", label: "EN" },
  { value: "zh", label: "中文" },
];

export function TopBar({
  title,
  dict,
  locale,
  theme,
  isRefreshing,
  secondsSinceSync,
  staleNode,
  onOpenMobileMenu,
  onShowOnboarding,
  onSetLocale,
  onToggleTheme,
  onClearStaleNode,
}: TopBarProps) {
  const syncText = isRefreshing
    ? dict.refreshing
    : secondsSinceSync <= 1
      ? dict.updatedJustNow
      : dict.updatedAgo(secondsSinceSync);

  return (
    <header className="sticky top-0 z-20 h-[var(--header-height)] border-b border-hairline bg-header-bg backdrop-blur-[20px] backdrop-saturate-[180%]">
      <div className="mx-auto flex h-full max-w-[var(--content-max-width)] items-center justify-between gap-4 px-8 max-[960px]:px-[18px]">
        <div className="flex min-w-0 items-center gap-3">
          <Button
            type="button"
            variant="outline"
            size="icon"
            className="hidden size-[34px] text-foreground max-[960px]:inline-flex"
            onClick={onOpenMobileMenu}
            aria-label="Open menu"
            title="Open menu"
          >
            <Menu size={18} />
          </Button>
          <h1 className="m-0 truncate text-[16px] font-[650] tracking-[-0.02em] text-foreground">
            {title}
          </h1>
          <span className="inline-flex items-center gap-1.5 text-[12px] text-text-tertiary tabular-nums max-[640px]:hidden">
            <span
              className={cn(
                "size-1.5 rounded-full",
                isRefreshing ? "bg-tone-blue-solid" : "bg-tone-green-solid",
              )}
              aria-hidden="true"
            />
            <span>{syncText}</span>
          </span>
          {staleNode && (
            <span className="inline-flex items-center gap-2 rounded-full bg-tone-amber-soft px-2.5 py-1 text-[12px] font-semibold text-tone-amber">
              <span>{dict.staleDemoActive(staleNode)}</span>
              <button
                type="button"
                className="border-0 bg-transparent p-0 text-[11.5px] font-semibold text-inherit underline"
                onClick={onClearStaleNode}
              >
                {dict.clearStaleDemo}
              </button>
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <SimpleTooltip content={dict.helpQuickStart} side="bottom">
            <Button
              type="button"
              variant="outline"
              size="icon"
              onClick={onShowOnboarding}
              aria-label={dict.helpQuickStart}
            >
              <HelpCircle size={16} />
            </Button>
          </SimpleTooltip>

          <SimpleTooltip content={dict.githubRepoLabel} side="bottom">
            <Button asChild variant="outline" size="icon">
              <a
                href={GITHUB_REPO_URL}
                target="_blank"
                rel="noopener noreferrer"
                aria-label={dict.githubRepoLabel}
              >
                <Github size={16} aria-hidden="true" />
              </a>
            </Button>
          </SimpleTooltip>

          <SegmentedControl
            options={LOCALE_OPTIONS}
            value={locale}
            onChange={onSetLocale}
            ariaLabel="Language"
          />

          <SimpleTooltip
            content={theme === "dark" ? dict.themeLight : dict.themeDark}
            side="bottom"
          >
            <Button
              type="button"
              variant="outline"
              size="icon"
              onClick={onToggleTheme}
              aria-label={theme === "dark" ? dict.themeLight : dict.themeDark}
            >
              {theme === "dark" ? <Sun size={16} /> : <Moon size={16} />}
            </Button>
          </SimpleTooltip>
        </div>
      </div>
    </header>
  );
}

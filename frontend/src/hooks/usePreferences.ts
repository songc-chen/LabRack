import { useCallback, useEffect, useState } from "react";
import type { Locale } from "../i18n/dictionary";

export type ThemeMode = "light" | "dark";

const KEY_LOCALE = "labgpu.locale";
const KEY_THEME = "labgpu.theme";
const KEY_ONBOARDING_DISMISSED = "labgpu.onboardingDismissed";

function detectInitialLocale(): Locale {
  try {
    const stored = window.localStorage.getItem(KEY_LOCALE);
    if (stored === "en" || stored === "zh") return stored;
  } catch {
    // Ignore storage access errors.
  }
  return "en";
}

function detectInitialTheme(): ThemeMode {
  try {
    const stored = window.localStorage.getItem(KEY_THEME);
    if (stored === "light" || stored === "dark") return stored;
  } catch {
    // Ignore storage access errors.
  }
  if (
    typeof window !== "undefined" &&
    window.matchMedia &&
    window.matchMedia("(prefers-color-scheme: dark)").matches
  ) {
    return "dark";
  }
  return "light";
}

function detectOnboardingDismissed(): boolean {
  try {
    return window.localStorage.getItem(KEY_ONBOARDING_DISMISSED) === "true";
  } catch {
    return false;
  }
}

export function usePreferences() {
  const [locale, setLocaleState] = useState<Locale>(() => detectInitialLocale());
  const [theme, setThemeState] = useState<ThemeMode>(() => detectInitialTheme());
  const [onboardingDismissed, setOnboardingDismissedState] = useState<boolean>(
    () => detectOnboardingDismissed(),
  );

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    try {
      window.localStorage.setItem(KEY_THEME, theme);
    } catch {
      // Ignore storage access errors.
    }
  }, [theme]);

  useEffect(() => {
    document.documentElement.lang = locale === "zh" ? "zh-CN" : "en";
    try {
      window.localStorage.setItem(KEY_LOCALE, locale);
    } catch {
      // Ignore storage access errors.
    }
  }, [locale]);

  const setLocale = useCallback((next: Locale) => {
    setLocaleState(next);
  }, []);

  const toggleTheme = useCallback(() => {
    setThemeState((prev) => (prev === "dark" ? "light" : "dark"));
  }, []);

  const setOnboardingDismissed = useCallback((dismissed: boolean) => {
    setOnboardingDismissedState(dismissed);
    try {
      window.localStorage.setItem(
        KEY_ONBOARDING_DISMISSED,
        dismissed ? "true" : "false",
      );
    } catch {
      // Ignore storage access errors.
    }
  }, []);

  return {
    locale,
    setLocale,
    theme,
    toggleTheme,
    onboardingDismissed,
    setOnboardingDismissed,
  };
}

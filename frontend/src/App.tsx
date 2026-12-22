import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { RefreshCw, ShieldCheck, X } from "lucide-react";
import {
  ApiError,
  exchangePairingCode,
  fetchAuthMe,
  fetchOnboarding,
  logoutSession,
} from "@/api/client";
import { fetchInbox } from "@/api/inboxClient";
import { DetailDrawer } from "@/components/DetailDrawer";
import { LaunchJobModal } from "@/components/LaunchJobModal";
import { PairingModal } from "@/components/PairingModal";
import { Sidebar } from "@/components/Sidebar";
import { SwapModal } from "@/components/SwapModal";
import { TopBar } from "@/components/TopBar";
import { CurrentUserContext } from "@/components/WorkstationCard";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useFleetPolling } from "@/hooks/useFleetPolling";
import { usePreferences } from "@/hooks/usePreferences";
import { consumeBindCodeFromHash, useRoute } from "@/hooks/useRoute";
import { getDictionary } from "@/i18n/dictionary";
import { AdminPage } from "@/pages/AdminPage";
import { MePage } from "@/pages/MePage";
import { NodeDetailPage } from "@/pages/NodeDetailPage";
import { OverviewPage } from "@/pages/OverviewPage";
import type {
  AuthMeResponse,
  DrawerSelection,
  NodeStatusView,
  OnboardingGuideResponse,
  PublicJobView,
} from "@/types/api";
import { cleanNodeTitle } from "@/utils/format";

export function App() {
  const { route, staleNode, navigate, setStaleNode } = useRoute();
  const {
    locale,
    setLocale,
    theme,
    toggleTheme,
    onboardingDismissed,
    setOnboardingDismissed,
  } = usePreferences();
  const dict = useMemo(() => getDictionary(locale), [locale]);

  const {
    fleet,
    loading,
    isRefreshing,
    error,
    secondsSinceSync,
    sparklines,
    refresh,
  } = useFleetPolling(staleNode);

  const [onboarding, setOnboarding] = useState<OnboardingGuideResponse | null>(
    null,
  );
  const [onboardingForceOpen, setOnboardingForceOpen] = useState(false);
  const [authMe, setAuthMe] = useState<AuthMeResponse | null>(null);
  const [unreadInboxCount, setUnreadInboxCount] = useState<number>(0);
  const [pairingNotice, setPairingNotice] = useState<string | null>(null);
  const [pairingModalOpen, setPairingModalOpen] = useState<boolean>(false);
  const [drawerSelection, setDrawerSelection] =
    useState<DrawerSelection | null>(null);
  const [launchRequest, setLaunchRequest] = useState<{
    nodeId: string;
    initialMode: "dev" | "batch";
  } | null>(null);
  const [swapContext, setSwapContext] = useState<{
    nodeId: string;
    requesterJob: PublicJobView;
    initialTargetJobId?: string | null;
  } | null>(null);
  const [myJobsRefreshVersion, setMyJobsRefreshVersion] = useState<number>(0);
  const [mobileMenuOpen, setMobileMenuOpen] = useState<boolean>(false);
  const prevAuthedRef = useRef<boolean>(false);

  const refreshAuthMe = useCallback(() => {
    fetchAuthMe()
      .then((res) => setAuthMe(res))
      .catch(() => {
        setAuthMe({
          authenticated: false,
          user: null,
          is_admin: false,
          auth_kind: null,
          scope: null,
        });
      });
  }, []);

  useEffect(() => {
    const bindCode = consumeBindCodeFromHash();
    if (bindCode) {
      exchangePairingCode(bindCode)
        .then(() => {
          setPairingNotice(null);
          refreshAuthMe();
        })
        .catch((err) => {
          const msg =
            err instanceof ApiError
              ? err.message
              : "Pairing link invalid or expired";
          setPairingNotice(msg);
          refreshAuthMe();
        });
    } else {
      refreshAuthMe();
    }

    const onAuthChanged = () => refreshAuthMe();
    window.addEventListener("labgpu:auth-changed", onAuthChanged);
    return () => window.removeEventListener("labgpu:auth-changed", onAuthChanged);
  }, [refreshAuthMe]);

  useEffect(() => {
    const controller = new AbortController();
    fetchOnboarding(controller.signal)
      .then((res) => setOnboarding(res))
      .catch(() => {
        // Non-blocking: onboarding banner is optional.
      });
    return () => controller.abort();
  }, []);

  const isAuthenticated = Boolean(authMe?.authenticated);
  const currentUser = isAuthenticated ? (authMe?.user ?? null) : null;

  // Auto-hide Quick Start banner once authenticated (still reopenable on demand via TopBar `?`).
  useEffect(() => {
    if (isAuthenticated && !prevAuthedRef.current) {
      setOnboardingForceOpen(false);
    }
    prevAuthedRef.current = isAuthenticated;
  }, [isAuthenticated]);

  const handleLogout = useCallback(() => {
    logoutSession()
      .catch(() => {
        // Clear local state regardless.
      })
      .finally(() => {
        setAuthMe({
          authenticated: false,
          user: null,
          is_admin: false,
          auth_kind: null,
          scope: null,
        });
      });
  }, []);

  const launchNode: NodeStatusView | null = useMemo(() => {
    if (!launchRequest || !fleet) return null;
    return fleet.nodes.find((n) => n.node_id === launchRequest.nodeId) ?? null;
  }, [launchRequest, fleet]);

  const swapNode: NodeStatusView | null = useMemo(() => {
    if (!swapContext || !fleet) return null;
    return fleet.nodes.find((n) => n.node_id === swapContext.nodeId) ?? null;
  }, [swapContext, fleet]);

  const pageTitle = useMemo(() => {
    if (route.name === "overview") return dict.navOverview;
    if (route.name === "me") return dict.navMe;
    if (route.name === "admin") return dict.navAdmin;
    const node = fleet?.nodes.find((n) => n.node_id === route.nodeId);
    return node ? cleanNodeTitle(node.display_name) : route.nodeId;
  }, [route, fleet, dict]);

  useEffect(() => {
    document.title = `${pageTitle} — ${dict.appName}`;
  }, [pageTitle, dict.appName]);

  const handleShowOnboarding = () => {
    setOnboardingDismissed(false);
    setOnboardingForceOpen(true);
    if (route.name !== "overview") {
      navigate("/");
    }
  };

  const handleDismissOnboarding = () => {
    setOnboardingDismissed(true);
    setOnboardingForceOpen(false);
  };

  const showOnboardingBanner = isAuthenticated
    ? onboardingForceOpen
    : !onboardingDismissed;

  const refreshInboxUnread = useCallback(() => {
    if (!isAuthenticated) {
      setUnreadInboxCount(0);
      return;
    }
    fetchInbox(false)
      .then((res) => setUnreadInboxCount(res.unread_count))
      .catch(() => {
        // Non-blocking: sidebar badge degrades silently.
      });
  }, [isAuthenticated]);

  useEffect(() => {
    if (!isAuthenticated) {
      setUnreadInboxCount(0);
      return;
    }
    refreshInboxUnread();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden") return;
      refreshInboxUnread();
    }, 10000);
    return () => window.clearInterval(timer);
  }, [isAuthenticated, route.name, refreshInboxUnread]);

  const handleJobsChanged = useCallback(() => {
    refresh();
    refreshInboxUnread();
    setMyJobsRefreshVersion((v) => v + 1);
  }, [refresh, refreshInboxUnread]);

  return (
    <TooltipProvider delayDuration={140}>
      <CurrentUserContext.Provider value={currentUser}>
        <div className="flex min-h-screen">
          <Sidebar
            route={route}
            nodes={fleet?.nodes ?? []}
            dict={dict}
            mobileOpen={mobileMenuOpen}
            authMe={authMe}
            unreadInboxCount={unreadInboxCount}
            onCloseMobile={() => setMobileMenuOpen(false)}
            onNavigate={navigate}
            onOpenPairing={() => setPairingModalOpen(true)}
            onLogout={handleLogout}
          />

          <div className="ml-[var(--sidebar-width)] flex min-w-0 flex-1 flex-col max-[960px]:ml-0">
            <TopBar
              title={pageTitle}
              dict={dict}
              locale={locale}
              theme={theme}
              isRefreshing={isRefreshing}
              secondsSinceSync={secondsSinceSync}
              staleNode={staleNode}
              onOpenMobileMenu={() => setMobileMenuOpen(true)}
              onShowOnboarding={handleShowOnboarding}
              onSetLocale={setLocale}
              onToggleTheme={toggleTheme}
              onClearStaleNode={() => setStaleNode(null)}
            />

            <main className="mx-auto flex w-full max-w-[var(--content-max-width)] flex-col gap-6 px-8 pt-7 pb-16 max-[960px]:px-[18px]">
              {pairingNotice && (
                <div
                  role="alert"
                  className="flex flex-row items-center justify-between gap-3 rounded-[var(--radius-lg)] border border-tone-red-solid bg-surface px-[18px] py-3 shadow-[var(--shadow-card)]"
                >
                  <span className="text-[13px] text-tone-red">
                    {dict.pairingErrorPrefix}: {pairingNotice}
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    size="icon"
                    onClick={() => setPairingNotice(null)}
                    aria-label={dict.close}
                    title={dict.close}
                  >
                    <X size={14} />
                  </Button>
                </div>
              )}

              {error && !fleet ? (
                <EmptyState>
                  <strong className="text-foreground">
                    {dict.backendErrorTitle}
                  </strong>
                  <span className="font-mono text-[12.5px]">{error}</span>
                  <Button type="button" onClick={refresh}>
                    <RefreshCw size={14} />
                    <span>{dict.retry}</span>
                  </Button>
                </EmptyState>
              ) : loading && !fleet ? (
                <EmptyState>{dict.loadingFleet}</EmptyState>
              ) : route.name === "me" ? (
                <MePage
                  dict={dict}
                  locale={locale}
                  isAuthenticated={isAuthenticated}
                  user={currentUser}
                  fleet={fleet}
                  refreshVersion={myJobsRefreshVersion}
                  onJobsChanged={handleJobsChanged}
                  onAuthChanged={refreshAuthMe}
                  onNavigate={navigate}
                  onSelectJob={(nodeId, jobId) =>
                    setDrawerSelection({ kind: "job", nodeId, jobId })
                  }
                />
              ) : route.name === "admin" ? (
                isAuthenticated && authMe?.is_admin ? (
                  <AdminPage
                    dict={dict}
                    isAuthenticated={isAuthenticated}
                    isAdmin={Boolean(authMe?.is_admin)}
                    language={locale}
                    onChanged={handleJobsChanged}
                  />
                ) : (
                  <section
                    className="flex flex-col gap-4 rounded-[var(--radius-lg)] border border-hairline bg-surface p-6 shadow-[var(--shadow-card)]"
                    aria-label={dict.adminPlaceholderTitle}
                  >
                    <div className="flex items-center gap-2">
                      <ShieldCheck size={16} aria-hidden="true" />
                      <h2 className="m-0 text-[16px] font-[650] tracking-[-0.015em]">
                        {dict.adminPlaceholderTitle}
                      </h2>
                    </div>
                    <EmptyState>
                      <span className="max-w-[540px]">
                        {dict.adminRestrictedDesc}
                      </span>
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        onClick={() => navigate("/")}
                      >
                        {dict.backToOverview}
                      </Button>
                    </EmptyState>
                  </section>
                )
              ) : fleet && route.name === "node" ? (
                <NodeDetailPage
                  nodeId={route.nodeId}
                  fleet={fleet}
                  sparklines={sparklines}
                  dict={dict}
                  isAuthenticated={isAuthenticated}
                  onBack={() => navigate("/")}
                  onOpenLaunch={(node) =>
                    setLaunchRequest({
                      nodeId: node.node_id,
                      initialMode: "batch",
                    })
                  }
                  onSelect={setDrawerSelection}
                />
              ) : fleet ? (
                <OverviewPage
                  fleet={fleet}
                  onboarding={onboarding}
                  showOnboarding={showOnboardingBanner}
                  isAuthenticated={isAuthenticated}
                  dict={dict}
                  locale={locale}
                  onDismissOnboarding={handleDismissOnboarding}
                  onOpenNode={(id) =>
                    navigate(`/nodes/${encodeURIComponent(id)}`)
                  }
                  onSelect={setDrawerSelection}
                />
              ) : null}
            </main>
          </div>

          {/* Persistent slide-over detail drawer */}
          <DetailDrawer
            selection={drawerSelection}
            fleet={fleet}
            dict={dict}
            authMe={authMe}
            onClose={() => setDrawerSelection(null)}
            onOpenPairing={() => setPairingModalOpen(true)}
            onOpenSwap={(nodeId, requesterJob, initialTargetJobId) =>
              setSwapContext({ nodeId, requesterJob, initialTargetJobId })
            }
            onOpenLaunch={(node, initialMode = "batch") =>
              setLaunchRequest({ nodeId: node.node_id, initialMode })
            }
            onRefresh={handleJobsChanged}
          />

          <LaunchJobModal
            node={launchNode}
            initialMode={launchRequest?.initialMode ?? "batch"}
            dict={dict}
            isAuthenticated={isAuthenticated}
            onJobSubmitted={handleJobsChanged}
            onViewLease={() => {
              setLaunchRequest(null);
              navigate("/me");
            }}
            onViewSubmittedJob={(nodeId, jobId) => {
              setLaunchRequest(null);
              navigate("/me");
              setDrawerSelection({ kind: "job", nodeId, jobId });
            }}
            onClose={() => setLaunchRequest(null)}
          />

          <SwapModal
            nodeId={swapContext?.nodeId ?? ""}
            requesterJob={swapContext?.requesterJob ?? null}
            runningJobs={swapNode?.running_jobs ?? []}
            queueJobs={swapNode?.queue ?? []}
            initialTargetJobId={swapContext?.initialTargetJobId ?? null}
            dict={dict}
            language={locale}
            onSwapCreated={() => handleJobsChanged()}
            onOpenMyJobs={() => {
              setDrawerSelection(null);
              navigate("/me");
            }}
            onClose={() => setSwapContext(null)}
          />

          <PairingModal
            open={pairingModalOpen}
            dict={dict}
            onClose={() => setPairingModalOpen(false)}
            onPaired={refreshAuthMe}
          />
        </div>
      </CurrentUserContext.Provider>
    </TooltipProvider>
  );
}

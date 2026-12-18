import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Bot,
  ChevronDown,
  ChevronRight,
  KeyRound,
  LogOut,
  RefreshCw,
  ShieldCheck,
  Trash2,
  X,
} from "lucide-react";
import {
  ApiError,
  createBearerToken,
  exchangePairingCode,
  fetchAuthMe,
  fetchOnboarding,
  fetchSessions,
  logoutSession,
  revokeSession,
} from "@/api/client";
import { fetchInbox } from "@/api/inboxClient";
import { DetailDrawer } from "@/components/DetailDrawer";
import { LaunchJobModal } from "@/components/LaunchJobModal";
import { Sidebar } from "@/components/Sidebar";
import { SwapModal } from "@/components/SwapModal";
import { TopBar } from "@/components/TopBar";
import { CurrentUserContext } from "@/components/WorkstationCard";
import { Button } from "@/components/ui/button";
import { CommandChip } from "@/components/ui/command-chip";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Input } from "@/components/ui/input";
import { Pill } from "@/components/ui/pill";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { useFleetPolling } from "@/hooks/useFleetPolling";
import { usePreferences } from "@/hooks/usePreferences";
import { consumeBindCodeFromHash, useRoute } from "@/hooks/useRoute";
import { getDictionary, type Dictionary } from "@/i18n/dictionary";
import { AdminPage } from "@/pages/AdminPage";
import { InboxPage } from "@/pages/InboxPage";
import { MyJobsPage } from "@/pages/MyJobsPage";
import { NodeDetailPage } from "@/pages/NodeDetailPage";
import { OverviewPage } from "@/pages/OverviewPage";
import type {
  AuthMeResponse,
  DrawerSelection,
  NodeStatusView,
  OnboardingGuideResponse,
  PublicJobView,
  TokenInfoView,
} from "@/types/api";
import { cleanNodeTitle } from "@/utils/format";

interface SessionsModalProps {
  open: boolean;
  dict: Dictionary;
  onClose: () => void;
  onAuthChanged: () => void;
  onLogout: () => void;
}

function SessionsModal({
  open,
  dict,
  onClose,
  onAuthChanged,
  onLogout,
}: SessionsModalProps) {
  const [tokens, setTokens] = useState<TokenInfoView[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [newScope, setNewScope] = useState<"cli" | "agent">("cli");
  const [newLabel, setNewLabel] = useState("");
  const [creating, setCreating] = useState(false);
  const [createdToken, setCreatedToken] = useState<string | null>(null);
  const [mcpGuideOpen, setMcpGuideOpen] = useState(false);

  const loadTokens = useCallback(() => {
    setLoading(true);
    setError(null);
    fetchSessions()
      .then((res) => setTokens(res.tokens))
      .catch((err) => {
        setError(err instanceof Error ? err.message : "Failed to load sessions");
      })
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    if (!open) {
      setCreatedToken(null);
      setMcpGuideOpen(false);
      return;
    }
    loadTokens();
  }, [open, loadTokens]);

  const handleRevoke = async (item: TokenInfoView) => {
    setRevokingId(item.token_id);
    setError(null);
    try {
      await revokeSession(item.token_id);
      if (item.is_current) {
        onAuthChanged();
        onClose();
      } else {
        loadTokens();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Revocation failed");
    } finally {
      setRevokingId(null);
    }
  };

  const handleMintToken = async () => {
    const label = newLabel.trim();
    if (!label) return;
    setCreating(true);
    setError(null);
    try {
      const created = await createBearerToken(newScope, label);
      setCreatedToken(created.token);
      setNewLabel("");
      loadTokens();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create token");
    } finally {
      setCreating(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()}>
      <DialogContent showCloseButton={false} className="gap-0 p-0 overflow-hidden">
        <DialogHeader className="flex flex-row items-start justify-between gap-3 border-b border-hairline px-6 py-5 text-left">
          <div className="space-y-1">
            <DialogTitle className="text-[18px] font-[650] tracking-[-0.02em]">
              {dict.sessionsModalTitle}
            </DialogTitle>
            <DialogDescription className="text-[13px] text-text-secondary">
              {dict.sessionsModalSubtitle}
            </DialogDescription>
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

        <div className="flex max-h-[65vh] flex-col gap-4 overflow-y-auto px-6 py-5">
          <div className="flex flex-col gap-2.5 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle p-3.5">
            <h3 className="m-0 text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
              {dict.mintTokenTitle}
            </h3>
            <div className="flex flex-wrap items-center gap-2">
              <SegmentedControl
                options={[
                  { value: "cli", label: dict.mintTokenCli },
                  { value: "agent", label: dict.mintTokenAgent },
                ]}
                value={newScope}
                onChange={setNewScope}
                ariaLabel="Token scope"
              />
              <Input
                type="text"
                className="min-w-[160px] flex-1"
                placeholder={dict.mintTokenLabelPlaceholder}
                value={newLabel}
                onChange={(e) => setNewLabel(e.target.value)}
                maxLength={120}
              />
              <Button
                type="button"
                size="sm"
                disabled={creating || !newLabel.trim()}
                onClick={() => void handleMintToken()}
              >
                <KeyRound size={14} />
                <span>{dict.mintTokenCreate}</span>
              </Button>
            </div>

            {createdToken && (
              <div className="mt-1 flex flex-col gap-2 rounded-[var(--radius-md)] bg-tone-blue-soft px-3.5 py-2.5 text-[12.5px] text-tone-blue">
                <span className="font-semibold">{dict.mintTokenOnceNote}</span>
                <CommandChip
                  command={createdToken}
                  copyLabel={dict.copy}
                  copiedLabel={dict.copied}
                />
              </div>
            )}
          </div>

          <div className="rounded-[var(--radius-md)] border border-hairline bg-surface-subtle">
            <button
              type="button"
              aria-expanded={mcpGuideOpen}
              onClick={() => setMcpGuideOpen((prev) => !prev)}
              className="flex min-h-[40px] w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-[13px] font-semibold text-foreground transition-colors hover:text-tone-blue"
            >
              <span className="flex min-w-0 items-center gap-2">
                <Bot size={15} className="shrink-0 text-tone-blue" aria-hidden="true" />
                <span className="truncate">{dict.mcpGuideTitle}</span>
              </span>
              {mcpGuideOpen ? (
                <ChevronDown size={15} className="shrink-0 text-text-tertiary" aria-hidden="true" />
              ) : (
                <ChevronRight size={15} className="shrink-0 text-text-tertiary" aria-hidden="true" />
              )}
            </button>
            {mcpGuideOpen && (
              <div className="flex flex-col gap-2.5 border-t border-hairline px-3.5 py-3">
                <p className="m-0 text-[12.5px] leading-[1.45] text-text-secondary">
                  {dict.mcpGuideSummary}
                </p>
                <CommandChip
                  command="lab mcp setup"
                  copyLabel={dict.copy}
                  copiedLabel={dict.copied}
                />
                <p className="m-0 text-[12px] leading-[1.45] text-text-tertiary">
                  {dict.mcpGuideRevokeHint}
                </p>
              </div>
            )}
          </div>

          {error && (
            <div role="alert" className="text-[12.5px] text-tone-red">
              {error}
            </div>
          )}

          {loading ? (
            <EmptyState>{dict.drawerLoadingDiagnostics}</EmptyState>
          ) : tokens.length === 0 ? (
            <EmptyState>{dict.sessionsEmpty}</EmptyState>
          ) : (
            <div className="flex flex-col gap-2">
              {tokens.map((item) => {
                const isRevoked = Boolean(item.revoked_at);
                return (
                  <div
                    key={item.token_id}
                    className="flex items-center justify-between gap-3 rounded-[var(--radius-md)] border border-hairline bg-surface-subtle px-3.5 py-2.5"
                  >
                    <div className="flex min-w-0 flex-col gap-0.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <strong className="text-[13px] font-semibold text-foreground">
                          {item.label}
                        </strong>
                        <Pill tone="gray" size="sm">
                          {item.kind} · {item.scope}
                        </Pill>
                        {item.is_current && (
                          <Pill tone="green" size="sm">
                            {dict.sessionCurrentBadge}
                          </Pill>
                        )}
                        {isRevoked && (
                          <Pill tone="red" size="sm">
                            {dict.sessionRevokedBadge}
                          </Pill>
                        )}
                      </div>
                      <span className="font-mono text-[11.5px] text-text-tertiary">
                        {item.token_id} · {new Date(item.last_used_at).toLocaleString()}
                      </span>
                    </div>
                    {!isRevoked && (
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled={revokingId === item.token_id}
                        onClick={() => void handleRevoke(item)}
                      >
                        <Trash2 size={13} />
                        <span>
                          {revokingId === item.token_id
                            ? dict.sessionRevoking
                            : dict.sessionRevoke}
                        </span>
                      </Button>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>

        <DialogFooter className="flex flex-row items-center justify-between border-t border-hairline px-6 py-4 sm:justify-between">
          <Button type="button" variant="secondary" size="sm" onClick={onLogout}>
            <LogOut size={14} />
            <span>{dict.logout}</span>
          </Button>
          <Button type="button" size="sm" onClick={onClose}>
            {dict.close}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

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
  const [authMe, setAuthMe] = useState<AuthMeResponse | null>(null);
  const [unreadInboxCount, setUnreadInboxCount] = useState<number>(0);
  const [pairingNotice, setPairingNotice] = useState<string | null>(null);
  const [sessionsModalOpen, setSessionsModalOpen] = useState(false);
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

  const refreshAuthMe = useCallback(() => {
    fetchAuthMe()
      .then((res) => setAuthMe(res))
      .catch(() => {
        setAuthMe({ authenticated: false, user: null, is_admin: false, auth_kind: null, scope: null });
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
          const msg = err instanceof ApiError ? err.message : "Pairing link invalid or expired";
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

  const handleLogout = useCallback(() => {
    logoutSession()
      .catch(() => {
        // Clear local state regardless.
      })
      .finally(() => {
        setSessionsModalOpen(false);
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
    if (route.name === "my-jobs") return dict.navMyJobs;
    if (route.name === "inbox") return dict.navInbox;
    if (route.name === "admin") return dict.navAdmin;
    const node = fleet?.nodes.find((n) => n.node_id === route.nodeId);
    return node ? cleanNodeTitle(node.display_name) : route.nodeId;
  }, [route, fleet, dict]);

  useEffect(() => {
    document.title = `${pageTitle} — ${dict.appName}`;
  }, [pageTitle, dict.appName]);

  const handleShowOnboarding = () => {
    setOnboardingDismissed(false);
    if (route.name !== "overview") {
      navigate("/");
    }
  };

  const isAuthenticated = Boolean(authMe?.authenticated);
  const currentUser = isAuthenticated ? (authMe?.user ?? null) : null;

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
          onOpenSessions={() => setSessionsModalOpen(true)}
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
                <strong className="text-foreground">{dict.backendErrorTitle}</strong>
                <span className="font-mono text-[12.5px]">{error}</span>
                <Button type="button" onClick={refresh}>
                  <RefreshCw size={14} />
                  <span>{dict.retry}</span>
                </Button>
              </EmptyState>
            ) : loading && !fleet ? (
              <EmptyState>{dict.loadingFleet}</EmptyState>
            ) : route.name === "my-jobs" ? (
              <MyJobsPage
                dict={dict}
                isAuthenticated={isAuthenticated}
                fleet={fleet}
                refreshVersion={myJobsRefreshVersion}
                ownerId={currentUser?.user_id}
                onJobsChanged={handleJobsChanged}
                onSelectJob={(nodeId, jobId) =>
                  setDrawerSelection({ kind: "job", nodeId, jobId })
                }
              />
            ) : route.name === "inbox" ? (
              <InboxPage
                dict={dict}
                isAuthenticated={isAuthenticated}
                user={currentUser}
                onNavigate={navigate}
                onChanged={handleJobsChanged}
                language={locale}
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
                    <span className="max-w-[540px]">{dict.adminRestrictedDesc}</span>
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
                  setLaunchRequest({ nodeId: node.node_id, initialMode: "batch" })
                }
                onSelect={setDrawerSelection}
              />
            ) : fleet ? (
              <OverviewPage
                fleet={fleet}
                onboarding={onboarding}
                showOnboarding={!onboardingDismissed}
                dict={dict}
                locale={locale}
                onDismissOnboarding={() => setOnboardingDismissed(true)}
                onOpenNode={(id) => navigate(`/nodes/${encodeURIComponent(id)}`)}
                onSelect={setDrawerSelection}
              />
            ) : null}
          </main>
        </div>

        {/* Persistent slide-over detail drawer: keyed by stable ID so 5s refreshes never reset it. */}
        <DetailDrawer
          selection={drawerSelection}
          fleet={fleet}
          dict={dict}
          authMe={authMe}
          onClose={() => setDrawerSelection(null)}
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
            navigate("/my-jobs");
          }}
          onViewSubmittedJob={(nodeId, jobId) => {
            setLaunchRequest(null);
            navigate("/my-jobs");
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
            navigate("/my-jobs");
          }}
          onClose={() => setSwapContext(null)}
        />

        <SessionsModal
          open={sessionsModalOpen}
          dict={dict}
          onClose={() => setSessionsModalOpen(false)}
          onAuthChanged={refreshAuthMe}
          onLogout={handleLogout}
        />
      </div>
    </CurrentUserContext.Provider>
  );
}

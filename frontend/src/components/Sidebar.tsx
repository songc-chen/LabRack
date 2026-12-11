import { useEffect, useState } from "react";
import {
  Briefcase,
  Cpu,
  Inbox,
  LayoutGrid,
  Lock,
  LogOut,
  ShieldCheck,
  UserCheck,
} from "lucide-react";
import { fetchInbox } from "@/api/inboxClient";
import { Button } from "@/components/ui/button";
import { Pill } from "@/components/ui/pill";
import { StatusDot } from "@/components/ui/status-dot";
import type { AppRoute } from "@/hooks/useRoute";
import type { Dictionary } from "@/i18n/dictionary";
import { cn } from "@/lib/utils";
import type { AuthMeResponse, NodeStatusView } from "@/types/api";
import { cleanNodeTitle } from "@/utils/format";

interface SidebarProps {
  route: AppRoute;
  nodes: NodeStatusView[];
  dict: Dictionary;
  mobileOpen: boolean;
  authMe?: AuthMeResponse | null;
  unreadInboxCount?: number;
  onCloseMobile: () => void;
  onNavigate: (path: string) => void;
  onOpenSessions?: () => void;
  onLogout?: () => void;
}

const navBtnBase =
  "flex w-full items-center gap-2.5 rounded-[10px] border-0 px-3 py-[9px] text-left text-[13.5px] transition-[background-color,color] duration-150";

export function Sidebar({
  route,
  nodes,
  dict,
  mobileOpen,
  authMe,
  unreadInboxCount,
  onCloseMobile,
  onNavigate,
  onOpenSessions,
  onLogout,
}: SidebarProps) {
  const go = (path: string) => {
    onNavigate(path);
    onCloseMobile();
  };

  const isAuthenticated = Boolean(authMe?.authenticated && authMe.user);
  const isAdmin = Boolean(isAuthenticated && authMe?.is_admin);
  const [polledUnread, setPolledUnread] = useState<number>(0);

  useEffect(() => {
    if (unreadInboxCount !== undefined || !isAuthenticated) {
      setPolledUnread(0);
      return;
    }
    let cancelled = false;
    const loadUnread = () => {
      fetchInbox(false)
        .then((res) => {
          if (!cancelled) setPolledUnread(res.unread_count);
        })
        .catch(() => {
          // Non-blocking: sidebar badge degrades silently.
        });
    };
    loadUnread();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden") return;
      loadUnread();
    }, 10000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [isAuthenticated, unreadInboxCount]);

  const effectiveUnreadCount = isAuthenticated
    ? (unreadInboxCount ?? polledUnread)
    : 0;

  return (
    <>
      {mobileOpen && (
        <div
          className="fixed inset-0 z-25 hidden bg-overlay max-[960px]:block"
          onClick={onCloseMobile}
          aria-hidden="true"
        />
      )}
      <aside
        className={cn(
          "fixed inset-y-0 left-0 z-30 flex w-[var(--sidebar-width)] flex-col border-r border-hairline bg-sidebar-bg px-3.5 pt-[18px] pb-4 backdrop-blur-[20px] backdrop-saturate-[180%] transition-transform duration-240 ease-[cubic-bezier(0.22,1,0.36,1)]",
          "max-[960px]:-translate-x-full",
          mobileOpen && "max-[960px]:translate-x-0 max-[960px]:shadow-[var(--shadow-modal)]",
        )}
      >
        <button
          type="button"
          className="flex items-center gap-2.5 border-0 bg-transparent px-2.5 pt-1.5 pb-4 text-left"
          onClick={() => go("/")}
        >
          <span
            className="grid size-[30px] shrink-0 place-items-center rounded-[9px] bg-gradient-to-br from-tone-blue-solid to-tone-teal-solid text-white shadow-[0_3px_10px_rgba(0,122,255,0.28)]"
            aria-hidden="true"
          >
            <Cpu size={17} strokeWidth={2.2} />
          </span>
          <span className="text-[15px] font-[650] tracking-[-0.02em] text-foreground">
            {dict.appName}
          </span>
        </button>

        {/* Minimal 3-page researcher navigation; Admin stays hidden unless allowlisted admin. */}
        <nav className="flex flex-col gap-[3px]" aria-label="Main navigation">
          <button
            type="button"
            className={cn(
              navBtnBase,
              route.name === "overview"
                ? "bg-surface font-semibold text-foreground shadow-[0_1px_3px_rgba(0,0,0,0.06)]"
                : "bg-transparent font-medium text-text-secondary hover:bg-surface-hover hover:text-foreground",
            )}
            onClick={() => go("/")}
          >
            <LayoutGrid size={16} aria-hidden="true" />
            <span>{dict.navOverview}</span>
          </button>

          <button
            type="button"
            className={cn(
              navBtnBase,
              route.name === "my-jobs"
                ? "bg-surface font-semibold text-foreground shadow-[0_1px_3px_rgba(0,0,0,0.06)]"
                : "bg-transparent font-medium text-text-secondary hover:bg-surface-hover hover:text-foreground",
            )}
            onClick={() => go("/my-jobs")}
          >
            <Briefcase size={16} aria-hidden="true" />
            <span>{dict.navMyJobs}</span>
          </button>

          <button
            type="button"
            className={cn(
              navBtnBase,
              route.name === "inbox"
                ? "bg-surface font-semibold text-foreground shadow-[0_1px_3px_rgba(0,0,0,0.06)]"
                : "bg-transparent font-medium text-text-secondary hover:bg-surface-hover hover:text-foreground",
            )}
            onClick={() => go("/inbox")}
          >
            <Inbox size={16} aria-hidden="true" />
            <span className="flex-1">{dict.navInbox}</span>
            {effectiveUnreadCount > 0 && (
              <Pill
                tone="blue"
                size="sm"
                className="tabular-nums px-[7px] py-[1px]"
                aria-label={dict.inboxUnreadAria(effectiveUnreadCount)}
              >
                {effectiveUnreadCount > 99 ? "99+" : effectiveUnreadCount}
              </Pill>
            )}
          </button>

          {isAdmin && (
            <button
              type="button"
              className={cn(
                navBtnBase,
                route.name === "admin"
                  ? "bg-surface font-semibold text-foreground shadow-[0_1px_3px_rgba(0,0,0,0.06)]"
                  : "bg-transparent font-medium text-text-secondary hover:bg-surface-hover hover:text-foreground",
              )}
              onClick={() => go("/admin")}
            >
              <ShieldCheck size={16} aria-hidden="true" />
              <span>{dict.navAdmin}</span>
            </button>
          )}
        </nav>

        <div className="mx-3 mt-[22px] mb-2 text-[11px] font-semibold tracking-[0.04em] text-text-tertiary uppercase">
          {dict.navWorkstations}
        </div>
        <div className="flex flex-1 flex-col gap-[3px] overflow-y-auto" role="list">
          {nodes.map((node) => {
            const isActive =
              route.name === "node" && route.nodeId === node.node_id;
            const freeLabel =
              node.health === "online"
                ? `${node.free_gpu_count}/${node.gpu_count}`
                : "—";
            return (
              <button
                key={node.node_id}
                type="button"
                className={cn(
                  "flex w-full items-center justify-between gap-2 rounded-[10px] border-0 px-3 py-2 text-left transition-[background-color,color] duration-150",
                  isActive
                    ? "bg-surface text-foreground shadow-[0_1px_3px_rgba(0,0,0,0.06)]"
                    : "bg-transparent text-text-secondary hover:bg-surface-hover hover:text-foreground",
                )}
                onClick={() => go(`/nodes/${encodeURIComponent(node.node_id)}`)}
              >
                <span className="flex min-w-0 items-center gap-2">
                  <StatusDot health={node.health} />
                  <span className="truncate text-[13px] font-medium">
                    {cleanNodeTitle(node.display_name)}
                  </span>
                </span>
                <span className="shrink-0 text-[12px] text-text-tertiary tabular-nums">
                  {freeLabel}
                </span>
              </button>
            );
          })}
        </div>

        <div className="mt-3.5 border-t border-hairline pt-3">
          {isAuthenticated && authMe?.user ? (
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                className="flex min-w-0 flex-1 items-center justify-between gap-2 rounded-[11px] border border-hairline bg-surface px-3 py-[9px] text-[12.5px] text-text-secondary transition-[border-color,color] duration-150 hover:border-strong hover:text-foreground"
                onClick={() => {
                  onOpenSessions?.();
                  onCloseMobile();
                }}
                title={dict.manageSessions}
              >
                <span className="inline-flex min-w-0 items-center gap-1.5">
                  <UserCheck size={13} className="shrink-0 text-tone-green" aria-hidden="true" />
                  <span className="truncate font-semibold text-foreground">
                    {dict.pairedAs(authMe.user.display_name)}
                  </span>
                </span>
                {isAdmin && (
                  <Pill tone="purple" size="sm" className="px-1.5 py-0.5 text-[10.5px]">
                    {dict.adminBadge}
                  </Pill>
                )}
              </button>
              <Button
                type="button"
                variant="outline"
                size="icon"
                onClick={() => onLogout?.()}
                aria-label={dict.logout}
                title={dict.logout}
              >
                <LogOut size={14} />
              </Button>
            </div>
          ) : (
            <button
              type="button"
              className="flex w-full items-center justify-between gap-2 rounded-[11px] border border-hairline bg-surface px-3 py-[9px] text-[12.5px] text-text-secondary transition-[border-color,color] duration-150 hover:border-strong hover:text-foreground"
              onClick={() => go("/my-jobs")}
            >
              <span className="inline-flex items-center gap-1.5">
                <Lock size={13} aria-hidden="true" />
                <span>{dict.readOnlyMode}</span>
              </span>
              <span className="text-[12px] font-semibold text-tone-blue">
                {dict.pairBrowserShort}
              </span>
            </button>
          )}
        </div>
      </aside>
    </>
  );
}

import { useCallback, useEffect, useState } from "react";

export type AppRoute =
  | { name: "overview" }
  | { name: "me"; alias?: "my-jobs" | "inbox" }
  | { name: "admin" }
  | { name: "node"; nodeId: string };

export interface RouteState {
  route: AppRoute;
  staleNode: string | null;
  pathname: string;
}

export function consumeBindCodeFromHash(): string | null {
  const hash = window.location.hash || "";
  const match = hash.match(/^#bind=([^&]+)/i);
  if (!match) return null;
  const code = decodeURIComponent(match[1]).trim();
  window.history.replaceState(
    null,
    "",
    `${window.location.pathname}${window.location.search}`,
  );
  return code || null;
}

function parseLocation(): RouteState {
  const pathname = window.location.pathname || "/";
  const params = new URLSearchParams(window.location.search);
  const staleNode = params.get("stale_node");

  if (pathname === "/me" || pathname === "/me/") {
    return { route: { name: "me" }, staleNode, pathname };
  }
  if (pathname === "/my-jobs" || pathname === "/my-jobs/") {
    return { route: { name: "me", alias: "my-jobs" }, staleNode, pathname };
  }
  if (pathname === "/inbox" || pathname === "/inbox/") {
    return { route: { name: "me", alias: "inbox" }, staleNode, pathname };
  }
  if (pathname === "/admin" || pathname === "/admin/") {
    return { route: { name: "admin" }, staleNode, pathname };
  }
  const nodeMatch = pathname.match(/^\/nodes\/([^/]+)\/?$/);
  if (nodeMatch) {
    return {
      route: { name: "node", nodeId: decodeURIComponent(nodeMatch[1]) },
      staleNode,
      pathname,
    };
  }
  return { route: { name: "overview" }, staleNode, pathname };
}

export function useRoute() {
  const [state, setState] = useState<RouteState>(() => parseLocation());

  useEffect(() => {
    const onPopState = () => setState(parseLocation());
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const navigate = useCallback((path: string) => {
    const currentParams = new URLSearchParams(window.location.search);
    const stale = currentParams.get("stale_node");
    const targetUrl = new URL(path, window.location.origin);
    if (stale && !targetUrl.searchParams.has("stale_node")) {
      targetUrl.searchParams.set("stale_node", stale);
    }
    const nextHref = `${targetUrl.pathname}${targetUrl.search}`;
    if (nextHref !== `${window.location.pathname}${window.location.search}`) {
      window.history.pushState(null, "", nextHref);
    }
    setState(parseLocation());
  }, []);

  const setStaleNode = useCallback((staleNode: string | null) => {
    const targetUrl = new URL(window.location.href);
    if (staleNode) {
      targetUrl.searchParams.set("stale_node", staleNode);
    } else {
      targetUrl.searchParams.delete("stale_node");
    }
    window.history.replaceState(
      null,
      "",
      `${targetUrl.pathname}${targetUrl.search}`,
    );
    setState(parseLocation());
  }, []);

  return {
    ...state,
    navigate,
    setStaleNode,
  };
}

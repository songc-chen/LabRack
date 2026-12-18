"""Administrator discovery never registers a review or execute tool."""


def register(server, call):
    @server.tool()
    def admin_overview() -> dict:
        """Inspect pending reviews, recent audit actions and node health."""
        return call("GET", "overview")

    @server.tool()
    def admin_diagnostics(node_id: str, target: str) -> dict:
        """Read selected config fields or bounded service journal metadata."""
        return call("POST", "diagnostics", dict(node_id=node_id, target=target))

    def propose(node_id, action, target, reason, arguments):
        return call("POST", "proposals", dict(node_id=node_id, action=action, target=target,
                                             reason=reason, arguments=arguments))

    @server.tool()
    def propose_admin_action(node_id: str, action: str, target: str, reason: str,
                             arguments: dict | None = None) -> dict:
        """Request human review of approve, decline, drain, resume, decisions or adjustments."""
        return propose(node_id, action, target, reason, arguments or {})

    @server.tool()
    def propose_config_change(node_id: str, target_file: str, before: str,
                              after: str, reason: str) -> dict:
        """Propose a single exact, allowlisted line replacement for human review."""
        return propose(node_id, "config", target_file, reason, dict(before=before, after=after))

    @server.tool()
    def propose_ops_action(node_id: str, action: str, target: str, reason: str) -> dict:
        """Propose reload-slurm, restart-service, reapply-gpu-perms or rollback."""
        return propose(node_id, action, target, reason, {})

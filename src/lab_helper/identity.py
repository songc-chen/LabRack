"""Canonical human Job Owner identity resolution across Route-2 workstations."""

from __future__ import annotations

from urllib.parse import quote, unquote
from typing import Dict, Iterable, List, Optional, Tuple

from lab_helper.config import UserIdentityConfig
from lab_helper.models import JobOwnerRef


class IdentityResolver:
    """Maps per-node local Linux usernames to a single canonical human Job Owner.

    Under Route 2, researchers may have different Linux usernames or UIDs on
    different workstations (e.g., ``alice_w1`` on ``node-1``, ``alicex`` on
    ``node-2``, ``alice`` on ``node-3``). This resolver merges those aliases
    into one canonical ``JobOwnerRef``.
    """

    def __init__(self, users: Iterable[UserIdentityConfig]) -> None:
        self._by_node_local: Dict[Tuple[str, str], UserIdentityConfig] = {}
        self._by_user_id: Dict[str, UserIdentityConfig] = {}
        for user in users:
            self._by_user_id[user.user_id] = user
            for node_id, local_name in user.aliases.items():
                self._by_node_local[(node_id, local_name)] = user

    def resolve(self, node_id: str, local_username: str) -> JobOwnerRef:
        """Resolve a workstation-local Linux username into a canonical Job Owner."""
        matched = self.resolve_mapped(node_id, local_username)
        if matched is not None:
            return matched

        return JobOwnerRef(
            user_id=f"local:{quote(node_id, safe='')}:{quote(local_username, safe='')}",
            display_name=local_username,
            is_mapped=False,
        )

    def resolve_mapped(
        self, node_id: str, local_username: str
    ) -> Optional[JobOwnerRef]:
        """Resolve a local Linux username strictly against the configured allowlist."""
        matched = self._by_node_local.get((node_id, local_username))
        if matched is None:
            return None
        return JobOwnerRef(
            user_id=matched.user_id,
            display_name=matched.display_name,
            is_mapped=True,
        )

    def local_username_for(self, user_id: str, node_id: str) -> Optional[str]:
        """Resolve a canonical user_id (or local:<node>:<name>) to a node-local login."""
        user = self._by_user_id.get(user_id)
        if user is not None:
            return user.aliases.get(node_id)

        if user_id.startswith("local:"):
            parts = user_id.split(":", 2)
            if len(parts) == 3:
                _, raw_node, raw_name = parts
                if unquote(raw_node) == node_id:
                    decoded = unquote(raw_name)
                    return decoded or None
        return None

    def get_user(self, user_id: str) -> Optional[UserIdentityConfig]:
        """Return configured UserIdentityConfig for canonical user_id, or None."""
        return self._by_user_id.get(user_id)

    def resolve_user_ref(self, user_id: str) -> Optional[JobOwnerRef]:
        """Return JobOwnerRef for a configured canonical user_id, or None."""
        user = self._by_user_id.get(user_id)
        if user is None:
            return None
        return JobOwnerRef(
            user_id=user.user_id,
            display_name=user.display_name,
            is_mapped=True,
        )

    def list_admins(self) -> List[UserIdentityConfig]:
        """Return all configured users on the admin allowlist."""
        return [u for u in self._by_user_id.values() if u.is_admin]

    def is_admin(self, user_id: str) -> bool:
        """Return True if the canonical user_id is on the admin allowlist."""
        user = self._by_user_id.get(user_id)
        return bool(user and user.is_admin)

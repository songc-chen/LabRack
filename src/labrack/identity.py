"""Canonical human Job Owner identity resolution across Route-2 workstations."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, Iterable, List, Literal, Optional, Tuple
from urllib.parse import quote, unquote

from labrack.config import UserIdentityConfig
from labrack.models import JobOwnerRef

if TYPE_CHECKING:
    from labrack.store import ManagedUserRecord, OperationalStore


@dataclass(frozen=True)
class DirectoryUserEntry:
    """Merged allowlist directory entry combining static fleet.yaml and SQLite overlay."""

    user_id: str
    display_name: str
    aliases: Dict[str, str]
    is_admin: bool
    source: Literal["config", "managed"]
    enabled: bool


class IdentityResolver:
    """Maps per-node local Linux usernames to a single canonical human Job Owner.

    Under Route 2, researchers may have different Linux usernames or UIDs on
    different workstations (e.g., ``alice_w1`` on ``node-1``, ``alicex`` on
    ``node-2``, ``alice`` on ``node-3``). This resolver merges static
    ``fleet.yaml`` seeds with dynamically onboarded SQLite overlay users into
    one canonical ``JobOwnerRef``. ``is_admin`` is strictly sourced from static
    ``fleet.yaml`` and is never mutable via SQLite.
    """

    def __init__(
        self,
        users: Iterable[UserIdentityConfig],
        *,
        store: Optional["OperationalStore"] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._store = store
        self._config_users: Dict[str, UserIdentityConfig] = {
            u.user_id: u for u in users
        }
        self._by_node_local: Dict[Tuple[str, str], UserIdentityConfig] = {}
        self._by_user_id: Dict[str, UserIdentityConfig] = {}
        self._all_alias_owners: Dict[Tuple[str, str], str] = {}
        self._directory: Dict[str, DirectoryUserEntry] = {}
        self.reload_managed_users()

    def reload_managed_users(
        self,
        managed_records: Optional[
            Iterable[Tuple["ManagedUserRecord", Dict[str, str]]]
        ] = None,
    ) -> None:
        """Rebuild merged allowlist maps from static config and Hub SQLite overlay."""
        if managed_records is None:
            records = (
                self._store.list_managed_users() if self._store is not None else []
            )
        else:
            records = list(managed_records)

        managed_by_id: Dict[str, Tuple["ManagedUserRecord", Dict[str, str]]] = {
            rec.user_id: (rec, dict(aliases)) for rec, aliases in records
        }

        by_user_id: Dict[str, UserIdentityConfig] = {}
        by_node_local: Dict[Tuple[str, str], UserIdentityConfig] = {}
        all_alias_owners: Dict[Tuple[str, str], str] = {}
        directory: Dict[str, DirectoryUserEntry] = {}

        # 1. Static fleet.yaml seeds (sole root of trust for is_admin=True)
        for user_id, cfg_user in self._config_users.items():
            merged_aliases = dict(cfg_user.aliases)
            has_extra = False
            managed_pair = managed_by_id.get(user_id)
            if managed_pair is not None:
                _, extra_aliases = managed_pair
                for node_id, local_name in extra_aliases.items():
                    if node_id not in merged_aliases:
                        merged_aliases[node_id] = local_name
                        has_extra = True
            merged_user = (
                cfg_user.model_copy(update={"aliases": merged_aliases})
                if has_extra
                else cfg_user
            )
            by_user_id[user_id] = merged_user
            for node_id, local_name in merged_aliases.items():
                by_node_local[(node_id, local_name)] = merged_user
                all_alias_owners[(node_id, local_name)] = user_id
            directory[user_id] = DirectoryUserEntry(
                user_id=user_id,
                display_name=merged_user.display_name,
                aliases=dict(merged_aliases),
                is_admin=bool(cfg_user.is_admin),
                source="config",
                enabled=True,
            )

        # 2. Dynamically managed SQLite users (is_admin is ALWAYS False)
        for user_id, (rec, aliases) in managed_by_id.items():
            if user_id in self._config_users:
                continue
            for node_id, local_name in aliases.items():
                all_alias_owners.setdefault((node_id, local_name), user_id)
            directory[user_id] = DirectoryUserEntry(
                user_id=user_id,
                display_name=rec.display_name,
                aliases=dict(aliases),
                is_admin=False,
                source="managed",
                enabled=bool(rec.enabled),
            )
            if not rec.enabled:
                continue
            dynamic_user = UserIdentityConfig(
                user_id=user_id,
                display_name=rec.display_name,
                aliases=dict(aliases),
                is_admin=False,
            )
            by_user_id[user_id] = dynamic_user
            for node_id, local_name in aliases.items():
                by_node_local[(node_id, local_name)] = dynamic_user

        with self._lock:
            self._by_user_id = by_user_id
            self._by_node_local = by_node_local
            self._all_alias_owners = all_alias_owners
            self._directory = directory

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
        """Resolve a local Linux username strictly against the active allowlist."""
        with self._lock:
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
        with self._lock:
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
        """Return active UserIdentityConfig for canonical user_id, or None."""
        with self._lock:
            return self._by_user_id.get(user_id)

    def get_config_user(self, user_id: str) -> Optional[UserIdentityConfig]:
        """Return static fleet.yaml UserIdentityConfig for user_id, or None."""
        return self._config_users.get(user_id)

    def resolve_user_ref(self, user_id: str) -> Optional[JobOwnerRef]:
        """Return JobOwnerRef for an active canonical user_id, or None."""
        with self._lock:
            user = self._by_user_id.get(user_id)
        if user is None:
            return None
        return JobOwnerRef(
            user_id=user.user_id,
            display_name=user.display_name,
            is_mapped=True,
        )

    def list_users(self) -> List[UserIdentityConfig]:
        """Return all active allowlisted users (static config + enabled managed)."""
        with self._lock:
            return list(self._by_user_id.values())

    def list_directory(self) -> List[DirectoryUserEntry]:
        """Return all configured and managed users (including disabled managed users)."""
        with self._lock:
            return sorted(self._directory.values(), key=lambda entry: entry.user_id)

    def get_directory_entry(self, user_id: str) -> Optional[DirectoryUserEntry]:
        with self._lock:
            return self._directory.get(user_id)

    def find_alias_owner(self, node_id: str, local_username: str) -> Optional[str]:
        """Return the user_id owning (node_id, local_username) across config & managed users."""
        with self._lock:
            return self._all_alias_owners.get((node_id, local_username))

    def list_admins(self) -> List[UserIdentityConfig]:
        """Return all configured users on the admin allowlist."""
        with self._lock:
            return [
                self._by_user_id[uid]
                for uid, cfg_user in self._config_users.items()
                if cfg_user.is_admin and uid in self._by_user_id
            ]

    def is_admin(self, user_id: str) -> bool:
        """Return True if the canonical user_id is on the static admin allowlist."""
        cfg_user = self._config_users.get(user_id)
        return bool(cfg_user and cfg_user.is_admin)

"""External adapter protocols and Seam 1 deterministic in-memory fakes."""

from __future__ import annotations

from labrack.adapters.auth_peercred import Route2IdentityVerifier
from labrack.adapters.fake_identity import FakeIdentityVerifierAdapter
from labrack.adapters.fake_notifier import InMemoryPrivateNotifier
from labrack.adapters.fake_slurm import FakeSlurmAdapter
from labrack.adapters.fake_telemetry import FakeTelemetryAdapter
from labrack.adapters.notifier_channels import Route2PrivateNotifier
from labrack.adapters.ports import (
    AdapterError,
    IdentityVerificationError,
    IdentityVerifierAdapter,
    NodePrivilegeError,
    NodeUnreachableError,
    NotificationDeliveryError,
    PrivateNotifier,
    SlurmAdapter,
    TelemetryAdapter,
)
from labrack.adapters.slurm_route2 import Route2SlurmAdapter
from labrack.adapters.telemetry_pynvml import (
    PynvmlTelemetryAdapter,
    Route2TelemetryAdapter,
)

__all__ = [
    "AdapterError",
    "FakeIdentityVerifierAdapter",
    "FakeSlurmAdapter",
    "FakeTelemetryAdapter",
    "IdentityVerificationError",
    "IdentityVerifierAdapter",
    "InMemoryPrivateNotifier",
    "NodePrivilegeError",
    "NodeUnreachableError",
    "NotificationDeliveryError",
    "PrivateNotifier",
    "PynvmlTelemetryAdapter",
    "Route2IdentityVerifier",
    "Route2PrivateNotifier",
    "Route2SlurmAdapter",
    "Route2TelemetryAdapter",
    "SlurmAdapter",
    "TelemetryAdapter",
]

"""External adapter protocols and Seam 1 deterministic in-memory fakes."""

from __future__ import annotations

from lab_helper.adapters.auth_peercred import Route2IdentityVerifier
from lab_helper.adapters.fake_identity import FakeIdentityVerifierAdapter
from lab_helper.adapters.fake_notifier import InMemoryPrivateNotifier
from lab_helper.adapters.fake_slurm import FakeSlurmAdapter
from lab_helper.adapters.fake_telemetry import FakeTelemetryAdapter
from lab_helper.adapters.notifier_channels import Route2PrivateNotifier
from lab_helper.adapters.ports import (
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
from lab_helper.adapters.slurm_route2 import Route2SlurmAdapter
from lab_helper.adapters.telemetry_pynvml import (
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

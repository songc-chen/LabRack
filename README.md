# LabRack

A lightweight, open-source resource management and scheduling system for heterogeneous GPU/CPU Linux workstations on an intranet.

## Overview

`LabRack` coordinates GPU, CPU, host memory, and GPU-memory visibility and allocation across multiple heterogeneous Linux workstations without requiring heavyweight cluster infrastructure or external cloud services. It pairs **unmodified, version-pinned Standard Slurm** (independent per-node Slurm under Route 2) with a stateless **Thin Helper Layer**, a minimalist React 19 Web dashboard, an ergonomic `labrack` CLI (with `lab` alias), strictly 1-to-1 private notifications, and an optional AI Agent HTTP/MCP interface.

### Design Goals

- **Useful GPU utilization first**: Reduce unnecessary GPU idle time and match CPU and memory resources to GPU and CPU-only workloads while enforcing fairness (`normal` + `long` cross-node Fairshare with 0.5x uncontested / 1.0x contested decay) and explicit resource boundaries.
- **Lightweight operation**: Keep installation, pure-config workstation onboarding, and daily administration simple with zero Node.js runtime in production and zero scheduling ledger duplication.
- **Explainable scheduling**: Make queuing, borrowing, voluntary yields, peer queue swaps, admin-approved `long`/`priority` QOS, and time-bounded Exclusive Reservations transparent and auditable.
- **Failure-safe resource accounting**: Distinguish observed usage, reserved resources, and enforceable limits; never treat stale telemetry or offline nodes as available capacity; never auto-kill idle or unmanaged GPU processes.
- **Proactive hard enforcement**: Pair Slurm `task/cgroup` isolation with `udev` `0660 root:gpu-monitor` GPU permissions + `Prolog`/`Epilog` per-job `setfacl` ACLs and `systemd` `user-.slice` raw-SSH headroom caps.
- **Intranet-first architecture**: Run all core inventory, queuing, scheduling, and lifecycle management through ordinary software with zero AI model dependency.

## Quick Start & Testing

All Python environments, dependencies (`pyproject.toml` + `uv.lock`), runtime commands, and tests are managed exclusively with `uv`.

### 1. Automated Tests & Frontend Build

Run the automated Seam 1 & Route-2 adapter test suite (deterministic in-memory fakes):

```bash
uv run --extra dev pytest -v
```

Preview the workstation Slurm & proactive hard-enforcement generator safely without root or GPUs:

```bash
bash scripts/setup_pilot_node.sh --dry-run --gpu-count 4 --gpu-type rtx6000d
```

Build the React 19 + TypeScript + Vite dashboard into static `frontend/dist/` assets (dev/CI only; production workstations require zero Node.js):

```bash
cd frontend && npm ci && npm run build
```

### 2. Local Demo Mode

Start the local demo API server (seeded with a 3-workstation, 9-GPU fake fleet; serves `frontend/dist/` automatically when built, with interactive OpenAPI docs at `/docs`):

```bash
uv run python -m labrack --demo --port 8000
# or directly with uvicorn reload:
uv run uvicorn labrack.main:app --reload --port 8000
```

### 3. Production Mode (`--config`) & Optional Extras

Production Route-2 deployments use optional extras cleanly separated from core tests:

- **`route2`**: Installs `nvidia-ml-py` for live `pynvml` telemetry in `labrack-agent`:
  ```bash
  uv sync --extra route2
  ```
- **`mcp`**: Installs the Model Context Protocol SDK for the optional thin `labrack-mcp` stdio wrapper (`LABRACK_TOKEN` with `scope="agent"`):
  ```bash
  uv sync --extra mcp
  uv run --extra mcp labrack-mcp
  ```

Launch the central Thin Helper Layer in production `--config` mode (requires `helper_hmac_secret_env` and per-node `agent_token_env` secrets; fails closed if missing):

```bash
uv run --extra route2 python -m labrack --config /etc/labrack/fleet.yaml --host 0.0.0.0 --port 8000
```

### 4. Key API & CLI Surfaces

Read-only dashboard endpoints require no authentication (canonical `/api/v1/*` routes also accept `/api/*` aliases):

- `GET /api/v1/health` — Helper liveness and topology metadata
- `GET /api/v1/fleet` — Unified multi-workstation GPU slot, CPU/memory, reservation, and queue snapshot
- `GET /api/v1/nodes/{node_id}` — Single-workstation detail and quick-copy presets
- `GET /api/v1/queue` — Unified cross-node queue (filterable by `node_id`, `owner`, `qos`, `state`)
- `GET /api/v1/jobs/{node_id}/{job_id}` — Public job detail and expandable raw Slurm diagnostics (zero private commands/paths)
- `GET /api/v1/onboarding` — Structured 3-step newcomer quick-start guide

Authenticated user, coordination, admin, and agent workflows:

- **10-second zero-password pairing**: `labrack auth web` (kernel `SO_PEERCRED` / `MUNGE` verified, strict allowlist against `config.users`) and `labrack auth token --scope cli|agent`.
- **Ergonomic CLI**: `labrack status` / `labrack ls`, `labrack dev`, `labrack exit`, `labrack run`, `labrack cancel`, `labrack yield`, `labrack swap`, `labrack request`, and `labrack inbox`.

## Proactive Hard-Enforcement & Deployment Templates

Under `scripts/`, the repository includes ready-to-deploy templates integrated by `scripts/setup_pilot_node.sh`:

- `scripts/udev/99-labrack-permissions.rules` — Sets `/dev/nvidia[0-9]*` to `0660 root:gpu-monitor` so raw SSH sessions without a Slurm job ACL cannot open GPUs, while `labrack` (`gpu-monitor` group) collects `pynvml` telemetry.
- `scripts/slurm/prolog_gpu_acl.sh` & `scripts/slurm/epilog_gpu_acl.sh` — Slurm `Prolog`/`Epilog` hooks granting per-job `setfacl` `rw` ACLs strictly to allocated `/dev/nvidia<idx>` devices and revoking them safely on exit.
- `scripts/systemd/user-.slice.d/labrack-headroom.conf` — `systemd` `user-.slice` drop-in capping raw SSH sessions inside reserved OS headroom.
- `scripts/systemd/labrack-helper.service`, `scripts/systemd/labrack-agent.service`, & `scripts/systemd/labrack-gpu-perms.service` — Non-root `systemd` units for the Helper Layer, per-node Agent, and boot-time GPU permissions.
- `scripts/build_slurm_2311.sh`, `scripts/inspect_node.sh`, & `scripts/smoke_test_pilot.sh` — Slurm 23.11 native build, Phase 0 read-only audit, and live pilot-node smoke suite.

## Repository Layout

```text
.
├── config/        # Sanitized Slurm (4-tier QOS, Prolog/Epilog) and Thin Helper fleet YAML examples
├── frontend/      # React 19 + TypeScript + Vite + Tailwind/shadcn dashboard (builds static frontend/dist/)
├── scripts/       # Pilot setup, udev/Prolog/Epilog/systemd templates, Slurm build & smoke scripts
├── src/           # Unified labrack package (Thin Helper Layer backend, Node Agent, CLI & MCP)
├── tests/         # Seam 1 automated HTTP integration tests and Route-2 unit tests
├── README.md      # Project overview, extras, templates, and test commands
└── pyproject.toml # Python packaging, entrypoints, and optional extras ([dev], [route2], [mcp])
```

## Security & Privacy

Never commit real credentials, SSH keys, private IP addresses, internal host inventories, GPU UUIDs, or environment-specific `.env` files. Keep local configuration separate from sanitized examples under `config/`.
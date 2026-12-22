<p align="center">
  <strong>English</strong> &nbsp;|&nbsp; <a href="./README.zh-CN.md">简体中文</a> &nbsp;·&nbsp; <a href="./docs/index.md">User guide</a>
</p>

<p align="center">
  <img src="./assets/readme/hero-en.svg" width="100%" alt="LabRack — View, request, and manage heterogeneous workstations over Standard Slurm">
</p>

<p align="center">
  <img src="./assets/dashboard-preview.png" width="100%" alt="LabRack live dashboard showing multi-workstation GPU, CPU, RAM allocation and queues">
</p>

## Why LabRack?

Compute is a scarce research resource. Standard Slurm works reliably on a single server, but labs with multiple standalone heterogeneous workstations quickly run into fragmented visibility, siloed resource budgets, and awkward group-chat negotiations. Built around **fair**, **efficient**, and **convenient** resource sharing, **LabRack** adds a lightweight, stateless coordination layer directly on top of unmodified Standard Slurm.

### Key Features

- **Unified Cross-Workstation Fairshare** — Track compute usage across all workstations under one shared Fairshare budget, so heavy runs on one server naturally balance queue priority across the whole lab.
- **Zero-Preemption Queue Coordination** — Voluntarily step back (`lab yield`), request a consent-based queue swap (`lab swap`), or arrange a checkpoint-safe handover through strictly 1-to-1 private cards.
- **Heterogeneous Workstation Fleet** — Unify workstations with different GPU models, CPU core counts, and memory capacities under one calm dashboard — covering GPU, CPU-only, and interactive jobs while keeping native Slurm commands intact and synced across every client.

## Quick Start

Use whichever interface fits your workflow: the **Web Dashboard**, the **Terminal** (`lab` / `labrack` CLI or **native Slurm**), an **AI Agent (MCP)**, or optional **Personal WeChat (ClawBot)**. LabRack reads unmodified Standard Slurm directly — every native Slurm job appears on the dashboard automatically with zero lock-in.

### Web Dashboard

1. **Check live availability** — Open your lab's LabRack URL (no login needed) to view every workstation's free GPUs, CPU/RAM allocation, active queues, and auto-scaling GPU timeline in **Overview**.
2. **Pair your browser in 10 seconds** — Run `lab auth web` in SSH once and open the printed one-time link (or enter the 8-character code inline on Step 1 of the home page or via **Pair browser** in the bottom-left sidebar).
3. **Manage everything in Me** — Click any workstation and press **Launch Job** for GPU or CPU-only work; open **Me** (`/me`) in the sidebar to manage active interactive jobs, running jobs with live resource bars and private commands, searchable re-run history, 1-to-1 inbox, notification channels, and credentials.

### Terminal: `lab` CLI & Native Slurm

First-time setup on a workstation (reuses your existing Linux SSH account; `lab` is short for `labrack`):

```bash
lab auth set-url http://<helper-host>:8000
lab auth token --label my-workstation --save
```

| Task | `lab` CLI | Native Slurm |
| --- | --- | --- |
| Check available resources | `lab status` | `sinfo && squeue` |
| Interactive job | `lab dev --gpus 1 --time 30m` | `srun --gres=gpu:1 --time=00:30:00 --pty bash` |
| GPU batch job | `lab run --gpus 2 --time 12h -- python train.py` | `sbatch --gres=gpu:2 --time=12:00:00 train.sh` |
| CPU-only batch job | `lab run --cpu-only --cpus 4 --mem 16 --time 2h -- python prep.py` | `sbatch -p cpu -c 4 --mem=16G --time=02:00:00 prep.sh` |
| Cancel a job | `lab cancel <job_id>` | `scancel <job_id>` |

- **Common flags**: `--gpus` / `--gres=gpu:<N>` sets the GPU count; `--time` sets the walltime (`lab` accepts `30m`, `12h`, `2d`, while native Slurm uses `HH:MM:SS` or `D-HH:MM:SS`).
- **Coordinate queue order from the terminal**:
  ```bash
  lab yield <job_id>                   # voluntarily step back while staying queued
  lab swap <my_job_id> <target_job_id> # request a queue swap via 1-to-1 private consent
  ```

See the [User Guide](docs/index.md) for interactive job controls, shared host memory rules, and native Slurm examples.

### Optional Shortcuts: AI Agent (MCP) & Personal WeChat (ClawBot)

- **10-Second AI Agent Setup (MCP)** — Run `lab mcp setup` to mint an isolated credential and connect `labrack-mcp`, letting your coding assistant check GPUs, submit or re-run jobs, manage interactive jobs, and handle inbox or queue coordination within your own permissions.
- **Personal WeChat (ClawBot, optional)** — When enabled by your admin, scan the QR code in **Me → Notifications** (or run `lab wechat pair`) to check availability, inspect your jobs, release or extend runs, and receive 1-to-1 notifications from your phone.

## Try the Local Demo

Preview the full dashboard locally with a seeded 3-workstation simulated fleet (no GPUs or Slurm required):

```bash
uv run python -m labrack --demo --port 8000
```

Then open `http://127.0.0.1:8000` in your browser.

## Acknowledgments

<p align="left">
  <a href="https://github.com/oil-oil/beautify-github-readme"><img src="./assets/readme/made-with-beautify.svg" width="300" alt="README made with beautify-github-readme"></a>
</p>

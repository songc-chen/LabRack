<p align="center">
  <strong>English</strong> &nbsp;|&nbsp; <a href="./README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <img src="./assets/readme/hero-en.svg" width="100%" alt="LabRack — View, request, and manage heterogeneous workstations over Standard Slurm">
</p>

<p align="center">
  <img src="./assets/dashboard-preview.png" width="100%" alt="LabRack live dashboard showing multi-workstation GPU, CPU, RAM allocation and queues">
</p>

## Why LabRack?

Standard Slurm works reliably on a single server, but labs with multiple standalone heterogeneous workstations quickly run into fragmented visibility, siloed resource budgets, and awkward group-chat negotiations. **LabRack** adds a lightweight, stateless coordination layer directly on top of unmodified Standard Slurm:

- **Unified Cross-Workstation Fairshare** — Track compute usage across all workstations under one shared rolling 72-hour Fairshare budget, so heavy runs on one server naturally balance queue priority across the whole lab.
- **Zero-Preemption Queue Coordination** — LabRack never silently kills or preempts a running job. Voluntarily step back (`labrack yield`), request a consent-based queue swap (`labrack swap`), or arrange a checkpoint-safe handover through strictly 1-to-1 private cards.
- **Heterogeneous Workstation Fleet** — Unify workstations with different GPU models, CPU core counts, and memory capacities under one calm dashboard and one consistent workflow — covering GPU, CPU-only, and interactive workloads.

## Quick Start

Use whichever interface feels most natural: the **Terminal** (`labrack` CLI or **native Slurm**), or the **Web Dashboard**. LabRack reads unmodified Standard Slurm directly — every native Slurm job appears on the dashboard automatically with zero lock-in.

### Terminal: `labrack` CLI & Native Slurm

First-time setup on a workstation (reuses your existing Linux SSH account):

```bash
labrack auth set-url http://<helper-host>:8000
labrack auth token --save
```

These commands describe the terminal-bound release. Disconnecting can end a debug session. The planned persistent version requires explicit time and GPU count (0 for CPU only) on creation. Use `lab dev` to reconnect and `lab dev release` to free the allocation on that version. See the [version guide](docs/USER_GUIDE.md).

| Task | `labrack` CLI | Native Slurm |
| --- | --- | --- |
| Check available resources | `labrack status` | `sinfo && squeue` |
| Interactive debug session | `labrack dev --gpus 1 --time 30m` *(exit with `labrack exit`)* | `srun --gres=gpu:1 --time=00:30:00 --pty bash` |
| GPU batch job | `labrack run --gpus 2 --time 12h -- python train.py` | `sbatch --gres=gpu:2 --time=12:00:00 train.sh` |
| CPU-only batch job | `labrack run --gpus 0 --cpus 4 --mem 16 --time 2h -- python prep.py` | `sbatch -p cpu -c 4 --mem=16G --time=02:00:00 prep.sh` |
| Cancel a job | `labrack cancel <job_id>` | `scancel <job_id>` |

Coordinate queue order from the terminal:

```bash
labrack yield <job_id>                   # voluntarily step back while staying queued
labrack swap <my_job_id> <target_job_id> # request a queue swap via 1-to-1 private consent
```

### Web Dashboard

Prefer a visual workflow without memorizing commands? Everything works in the browser:

1. **Check live availability** — Open your lab's LabRack URL (no login needed) to view every workstation's free GPUs, CPU/RAM allocation, and active queues in one place.
2. **Pair your browser once** — Run `labrack auth web` in SSH and open the printed link (or click **Pair browser** in the bottom-left sidebar and enter the 8-character code).
3. **Launch and re-run jobs** — Click into any workstation and press **Launch Job**: choose GPU count (`0` for CPU-only), walltime, working directory, and script or command — CPU cores and RAM fill in proportionally. Open **My Jobs → Re-run** anytime to repeat or tweak a past experiment.
4. **Coordinate in Inbox** — Click any queued job to **Step Back** or **Request Swap**, and accept or decline 1-to-1 swap and handover requests directly in **Inbox**.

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

---
title: LabRack User Guide
layout: default
---

# LabRack User Guide

English · [简体中文](zh-CN.md)

**Did Slurm reject a request?** Jump to [section 5](#native-slurm) or [CPU and memory sizing](#sizing).

[Choose a workstation](#status) · [Sign in](#login) · [Interactive jobs](#debug) · [Batch jobs](#batch) · [Native Slurm](#native-slurm) · [Coordinate](#team) · [Shortcuts](#shortcuts)

<a id="status"></a>

## 1. Choose a workstation

Open the dashboard **Overview** (including the auto-scaling GPU timeline) or run `lab status` to check each workstation’s queue and available resources. Workstations do not currently share files. Before submitting, check that your code and data are in the working directory on the target node.

Without a running GPU job of your own, you cannot see or use GPUs over SSH. The examples below use `lab`, short for `labrack`.

<a id="login"></a>

## 2. Sign in

From an SSH session on your workstation, run `lab auth set-url` followed by the dashboard address supplied by your administrator if the address has not been configured.

- **Browser** — Run `lab auth web` and open the printed one-time link yourself, or enter the 8-character pairing code inline on Step 1 of the home page (or via **Pair browser** in the bottom-left sidebar). Keep the link and pairing code private. Once paired, open **Me** (`/me`) in the sidebar to manage active jobs, history, inbox, notification channels, and credentials in one place.
- **Terminal** — Run `lab auth token --label my-workstation --save` to save a personal credential. Use `lab auth list` to review saved tokens.

<a id="debug"></a>

## 3. Interactive jobs

**When should I use an interactive job?** Choose one when you want to reserve compute up front, inspect results as you go, or run ad-hoc steps where each step depends on the previous one.

Request one GPU for 30 minutes:

```bash
lab dev --gpus 1 --time 30m
```

To use two GPUs, add `--reason` to explain your request:

```bash
lab dev --gpus 2 --time 30m --reason "Debug two-GPU training"
```

For CPU-only work, replace `--gpus 1` in the first example with `--cpu-only`. Requests for more than one GPU or more than two hours require a reason and approval.

Interactive jobs start counting time when resources are allocated and last up to seven days. You can have at most one pending or running interactive job per workstation.

- **Reconnect or check status**: Run `lab dev` anytime to check queue status or re-enter your session.
- **On-demand Jupyter**: Jupyter is off by default. Pass `--jupyter` at creation to start it automatically, or run `lab dev jupyter` (start/show URL), `lab dev jupyter status`, and `lab dev jupyter stop` anytime while running.
- **Release promptly**: Closing your terminal does not end an interactive job. When finished, save your work and run `lab dev release` (or click **Release** in **Me**).

<a id="batch"></a>

## 4. Batch jobs

**When should I use a batch job?** Choose one when a script can run unattended from start to finish, such as model training, batch evaluation, or data preprocessing. You can disconnect from SSH after submitting and check logs and results later.

On the dashboard, open the target workstation and click **Launch Job** to set the GPU count (or CPU-only), time limit, working directory, and command. After submitting, open **Me** (`/me`) in the sidebar to view running jobs with live resource bars and private commands, or search and re-run past jobs.

Replace the example scripts below with files in your current project:

```bash
# Single-GPU training
lab run --gpus 1 --time 4h -- bash train.sh

# Two-GPU training with a script configured to use both GPUs
lab run --gpus 2 --time 4h -- bash train_2gpu.sh
```

For preprocessing without a GPU:

```bash
lab run --cpu-only --cpus 4 --mem 16 --time 2h -- bash preprocess.sh
```

> **Note**: GPU jobs share the workstation’s host memory pool, so do not pass `--mem` or other memory flags for GPU jobs; memory flags apply to CPU-only jobs only.

All requested GPUs must be available together on one workstation. Batch jobs default to a 3-day maximum; if you need priority or a longer walltime, submit normally first and then request approval from the dashboard or CLI. Check your jobs with `lab status --mine`.

<a id="native-slurm"></a>

## 5. Using Standard Slurm Directly

On a workstation using the LabRack submission filter, each **new allocation** needs a time limit and either a GPU request or the CPU partition.

- **Missing time** — Set `--time=HH:MM:SS` to a realistic upper bound. A job can be stopped at that limit.
- **Missing GPU request** — Choose `--gres=gpu:1` or `-p cpu`.
- **GPU request on the CPU partition** — Remove GPU options for a CPU job. For GPU work, remove `-p cpu` and use the GPU partition.
- **Memory flags on a GPU job** — On workstations with GPU shared host memory (`CR_Core`) enabled, GPU jobs on the `main` partition share the host memory pool. Do not pass `--mem`, `--mem-per-cpu`, or `--mem-per-gpu` (including `--mem=0`) for GPU jobs or in-job `srun` steps. Specify `--mem` only for CPU-only jobs on `-p cpu`.

Choose one example. Each line submits or starts real work:

```bash
sbatch --gres=gpu:1 --time=04:00:00 train.sh
sbatch -p cpu -c 4 --mem=16G --time=02:00:00 preprocess.sh
srun --gres=gpu:1 --time=00:30:00 --pty bash
```

For a second terminal in **your own running allocation**, find its ID with `squeue` and replace `JOB_ID` in `srun --jobid=JOB_ID --overlap --pty bash`. This step shares the job’s existing resources. Save your work before cancelling a job with `scancel JOB_ID`.

<a id="sizing"></a>

### Resource Sizing & Hyperthreading (SMT) Tips

Slurm applies the GPU partition default CPU allocation when you omit `-c`. For a lightweight evaluation job, specify fewer CPUs explicitly, for example `sbatch --gres=gpu:1 -c 4 --time=01:00:00 eval.sh` (omit `--mem*` on shared-memory nodes), so it can fit gaps in the queue. For CPU-only jobs on `-p cpu`, specify both `-c` and `--mem`.

On systems allocating whole physical cores with two threads per core, requesting three logical CPUs can reserve four. Choose an even count for predictable allocation on those systems. On the CPU partition, leave the partition QOS to Slurm — never pass `--qos=cpu_pool` manually.

<a id="team"></a>

## 6. Coordinate with teammates

Open the inbox in **Me** (`/me`, `/inbox` still redirects) or run `lab inbox` for private 1-to-1 notices. If a pending batch job can wait, use **Step Back** (`lab yield <job_id>`) where available.

When requesting a queue swap (`lab swap <my_job_id> <target_job_id>`), everyone whose job you would pass must agree. For example, to move from third to first, you need consent from both people ahead of you. Confirm the workstation and job ID before changing any job.

<a id="shortcuts"></a>

## 7. Shortcuts: AI Agent & Personal WeChat

### AI Agent (MCP)

Run once from a workstation terminal:

```bash
lab mcp setup
```

This creates an isolated `agent` credential (`~/.config/labrack/mcp.json`) and prints the client configuration for `labrack-mcp`. Use `lab mcp list` to inspect credentials and `lab mcp revoke` to revoke them. `labrack-mcp` exposes 13 caller-scoped tools covering GPU availability, queue explanations, job submit/cancel/re-run, interactive jobs, approval requests, inbox and notification preferences, yield/swap coordination, and personal Fairshare checks — strictly bounded to your own permissions with zero access to auth or admin endpoints.

### Personal WeChat (ClawBot, optional)

If your administrator has enabled personal WeChat notifications, scan the inline QR code in **Me → Notifications**, or run in your terminal:

```bash
lab wechat pair
```

Once paired, you can check free GPUs, inspect your jobs and inbox, release or extend runs, respond to approvals from your phone, and receive 1-to-1 pushes during active chat windows (the Web and CLI inbox remain the durable fallback when inactive). Use `lab wechat status` to check pairing status and `lab wechat unbind` to disconnect.

> **Note**: One personal WeChat account can bind only one ClawBot at a time. If you already use a personal OpenClaw/ClawBot in WeChat, use the AI Agent (MCP) integration above instead so pairing does not overwrite your existing bot.

## 8. Sharing resources

- **Set a realistic time limit.** Use a previous run as a guide and allow time to save results. Accurate limits help the scheduler fit short jobs into gaps in the queue.
- **Request only what you can use.** Test on a small sample before requesting multiple GPUs. Check that your script uses all of them. For CPU-only preprocessing, use `--cpu-only`.
- **Avoid duplicate submissions.** If a job hasn’t started, check `lab status --mine` before submitting again. Cancel jobs you no longer need.
- **Release resources promptly.** Closing the terminal leaves an interactive job running. Save your work and run `lab dev release` so the next person can start sooner.

## 9. Get help

Share the workstation label, job ID, time, and error message with your administrator. Remove tokens, pairing links, private paths, and command history first.

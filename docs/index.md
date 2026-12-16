---
title: LabRack User Guide
layout: default
---

# LabRack User Guide

English · [简体中文](zh-CN.md)

**Did Slurm reject a request?** Jump to [section 5](#native-slurm) or [CPU and memory sizing](#sizing).

[Check availability](#status) · [Sign in](#login) · [Interactive jobs](#debug) · [Batch jobs](#batch) · [Coordinate](#team)

<a id="status"></a>

## 1. Choose a workstation

Check each node’s queue and available resources on the dashboard or run `lab status`. Nodes do not currently share files. Before submitting, check that your code and data are in the working directory on the target node.

Without a running GPU job of your own, you cannot see or use GPUs over SSH. The examples use `lab`, short for `labrack`.

<a id="login"></a>

## 2. Sign in

From an SSH session on your workstation, run `lab auth set-url` followed by the dashboard address supplied by your administrator if the address has not been configured.

- **Browser** — Run `lab auth web` and open the one-time link yourself. Keep the link and pairing code private.
- **Terminal** — Run `lab auth token --label my-workstation --save` to save a personal credential. Use `lab auth list` to review it.

<a id="debug"></a>

## 3. Interactive jobs

**When should I use an interactive job?** Choose one when you need to see results before deciding what to do next, such as when debugging code, testing an environment or inspecting samples in Jupyter.

On workstations with persistent leases enabled, request one GPU for 30 minutes:

```bash
lab dev --gpus 1 --time 30m
```

To debug training on two GPUs, use this command instead. Give the reason for your request with `--reason`.

```bash
lab dev --gpus 2 --time 30m --reason "Debug two-GPU training"
```

For CPU-only work, replace `--gpus 1` in the first example with `--cpu-only`. Requests for more than one GPU or more than two hours require a reason and approval.

The lease starts when resources are allocated and lasts up to seven days. You can have one pending or running lease per workstation.

Run `lab dev` to reconnect or check the queue. To check notebook readiness, run `lab dev jupyter`. Exiting a persistent shell leaves the lease running. When finished, save your work and run `lab dev release`. On older terminal-bound setups a disconnect can end the session.

<a id="batch"></a>

## 4. Batch jobs

**When should I use a batch job?** Choose one when a script can run unattended, such as for model training, evaluation or data preprocessing. You can disconnect from SSH after submitting and check the logs and results later.

On the dashboard, choose **Launch Job**, the GPU count or CPU-only mode, a time limit, a working directory and a command. In a terminal, start with a preview. Replace example scripts with files in your current project.

```bash
# Single-GPU training
lab run --dry-run --gpus 1 --time 4h -- bash train.sh

# Two-GPU training with a script configured to use both GPUs
lab run --dry-run --gpus 2 --time 4h -- bash train_2gpu.sh
```

Remove `--dry-run` to submit. For preprocessing without a GPU:

```bash
lab run --cpu-only --cpus 4 --mem 16 --time 2h -- bash preprocess.sh
```

All requested GPUs must be available together on one workstation. Check your jobs with `lab status --mine`.

<a id="native-slurm"></a>

## 5. Using Standard Slurm Directly

On a workstation using the LabRack submission filter, each **new allocation** needs a time limit and either a GPU request or the CPU partition.

- **Missing time** — Set `--time=HH:MM:SS` to a realistic upper bound. A job can be stopped at that limit.
- **Missing GPU request** — Choose `--gres=gpu:1` or `-p cpu`.
- **GPU request on the CPU partition** — Remove GPU options for a CPU job. For GPU work, remove `-p cpu` and use the GPU partition.

Choose one example. Each line submits or starts real work.

```bash
sbatch --gres=gpu:1 --time=04:00:00 train.sh
sbatch -p cpu -c 4 --mem=16G --time=02:00:00 preprocess.sh
srun --gres=gpu:1 --time=00:30:00 --pty bash
```

For a second terminal in **your own running allocation**, find its ID with `squeue`. Replace `JOB_ID` in `srun --jobid=JOB_ID --overlap --pty bash`. This step shares the job's existing resources. Save your work before cancelling a job with `scancel JOB_ID`.

<a id="sizing"></a>

### Resource Sizing & Hyperthreading (SMT) Tips

Slurm applies the GPU partition defaults when you omit CPU and memory requests. For a smaller evaluation job, specify both, for example `sbatch --gres=gpu:1 -c 4 --mem=16G --time=01:00:00 eval.sh`. Smaller requests can fit gaps in the queue.

On systems allocating whole cores with two threads per core, requesting three logical CPUs can reserve four. Choose an even count for predictable allocation on those systems. On the CPU partition, leave the partition QOS to Slurm.

<a id="team"></a>

## 6. Coordinate with teammates

Check **Inbox** or run `lab inbox` for private notices. If a pending batch job can wait, use **Step Back** where available.

Everyone whose job you would pass must agree to the move. For example, to move from third to first, you need consent from both people ahead of you. Confirm the workstation and job ID before changing any job.

## 7. Sharing resources

- **Set a realistic time limit.** Use a previous run as a guide and allow time to save results. Accurate limits help the scheduler fit short jobs into gaps in the queue.
- **Request only what you can use.** Test on a small sample before requesting multiple GPUs. Check that your script uses all of them. For CPU-only preprocessing, use `--cpu-only`.
- **Avoid duplicate submissions.** If a job hasn’t started, check `lab status --mine` before submitting again. Cancel jobs you no longer need.
- **Release resources promptly.** Closing the terminal leaves a persistent lease running. Save your work and run `lab dev release` so the next person can start sooner.

## 8. Get help

Share the workstation label, job ID, time and error message with your administrator. Remove tokens, pairing links, private paths and command history first.

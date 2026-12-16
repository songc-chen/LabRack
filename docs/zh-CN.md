---
title: LabRack 用户指南
layout: default
---

# LabRack 用户指南

[English](index.md) · 简体中文

**Slurm 拒绝了提交？** 直接查看[第 5 章](#native-slurm)或 [CPU 和内存配置](#sizing)。

[查看资源](#status) · [登录](#login) · [交互式作业](#debug) · [批处理作业](#batch) · [队列协作](#team)

<a id="status"></a>

## 1. 选择工作站

打开实验室仪表盘或运行 `lab status`，查看各节点的队列和可用资源。不同节点之间文件暂不共享，提交作业前请确认目标节点的工作目录中有作业所需的代码和数据。

没有正在运行的 GPU 作业时，你无法通过 SSH 查看或使用 GPU。下文的 `lab` 是 `labrack` 的简写。

<a id="login"></a>

## 2. 登录

通过 SSH 进入工作站。若尚未配置仪表盘地址，运行 `lab auth set-url`，在命令后加上管理员提供的地址。

- **浏览器** — 运行 `lab auth web`，自己打开一次性链接。请勿分享链接或配对码。
- **终端** — 运行 `lab auth token --label my-workstation --save` 保存个人凭据。可用 `lab auth list` 查看凭据列表。

<a id="debug"></a>

## 3. 交互式作业

**什么时候用交互式作业？** 需要边运行边查看结果、调整下一步操作时，比如逐行调试代码、测试环境或在 Jupyter 中查看样本。

在已启用持久交互租约的工作站上，申请一张 GPU，使用 30 分钟。

```bash
lab dev --gpus 1 --time 30m
```

如果要调试双卡训练，改用下面的命令，并用 `--reason` 说明用途。

```bash
lab dev --gpus 2 --time 30m --reason "Debug two-GPU training"
```

仅用 CPU 时，把单卡示例中的 `--gpus 1` 换成 `--cpu-only`。申请超过一张 GPU 或超过两小时，需填写理由并等待审批。

租约从分配到资源时开始计时，最长七天。每人在每台工作站最多有一个正在排队或运行的租约。

运行 `lab dev` 可以查看排队情况或重新进入会话。运行 `lab dev jupyter` 查看笔记本服务是否就绪。退出持久会话后仍会占用资源，用完请保存工作并运行 `lab dev release`。如果工作站仍使用旧版终端绑定模式，断开连接可能结束会话。

<a id="batch"></a>

## 4. 批处理作业

**什么时候用批处理作业？** 如果脚本能从头到尾自动运行，比如训练模型、批量评估或预处理数据，就用批处理作业。提交后可以断开 SSH，稍后查看日志和结果。

在仪表盘选 **Launch Job**，设置 GPU 数量或仅用 CPU、时间上限、工作目录和命令。在终端可以先预览。请将示例脚本替换为当前项目中的实际文件。

```bash
# 单卡训练
lab run --dry-run --gpus 1 --time 4h -- bash train.sh

# 双卡训练，脚本需支持双卡并行
lab run --dry-run --gpus 2 --time 4h -- bash train_2gpu.sh
```

去掉 `--dry-run` 即可提交。预处理不需要 GPU 时可以这样运行。

```bash
lab run --cpu-only --cpus 4 --mem 16 --time 2h -- bash preprocess.sh
```

多卡作业会等到同一台工作站能同时提供所有申请的 GPU 后再启动。用 `lab status --mine` 查看自己的作业。

<a id="native-slurm"></a>

## 5. 直接使用 Slurm

对应报错中的 **Using Standard Slurm Directly**。工作站启用 LabRack 提交过滤器后，每次**新申请资源**都要指定时间上限，并选择申请 GPU 或进入 CPU 分区。

- **未设置时长** — 用 `--time=HH:MM:SS` 填写合理的时间上限。到达上限时作业可能被终止。
- **没有申请 GPU** — 补上 `--gres=gpu:1`，或选择 `-p cpu`。
- **在 CPU 分区申请了 GPU** — 仅用 CPU 时去掉 GPU 参数。需要 GPU 时去掉 `-p cpu`，使用 GPU 分区。

按需选择一条。每一行都会实际提交或启动作业。

```bash
sbatch --gres=gpu:1 --time=04:00:00 train.sh
sbatch -p cpu -c 4 --mem=16G --time=02:00:00 preprocess.sh
srun --gres=gpu:1 --time=00:30:00 --pty bash
```

要为**自己正在运行的作业**再开一个终端，先用 `squeue` 找到作业编号，替换 `srun --jobid=JOB_ID --overlap --pty bash` 中的 `JOB_ID`。新终端共享该作业的现有资源。用 `scancel JOB_ID` 取消作业前先保存工作。

<a id="sizing"></a>

### 资源用量与超线程配置

对应报错中的 **Resource Sizing & Hyperthreading (SMT) Tips**。GPU 作业省略 CPU 和内存参数时，Slurm 使用 GPU 分区默认值。轻量评估任务可以明确指定用量，例如 `sbatch --gres=gpu:1 -c 4 --mem=16G --time=01:00:00 eval.sh`，更容易利用排队间隙运行。

如果每个物理核心有两个线程，且系统按完整物理核心分配，申请三个逻辑 CPU 可能占用四个。此时申请偶数个逻辑 CPU 更容易预估用量。CPU 分区的 QOS 由 Slurm 自动应用。

<a id="team"></a>

## 6. 与队友协调

打开 **Inbox** 或运行 `lab inbox` 查看私人通知。若排队中的批处理作业可以稍后运行，可在有 **Step Back** 选项时主动让位。

申请向前换序时，必须获得你将超过的每位作业提交者的同意。例如，从第 3 位调到第 1 位，需要排在你前面的第 1 位和第 2 位提交者都同意。操作前核对工作站和作业编号。

## 7. 注意事项

- **合理填写运行时间。** 参考上次的耗时，留出保存结果的时间。准确的时间上限有助于调度器安排队列，让短作业利用空档运行。
- **按需申请资源。** 先用少量数据试跑，确认程序能用上多张 GPU 后再申请多卡。只做 CPU 预处理时选 `--cpu-only`。
- **避免重复提交。** 没看到作业启动时，先用 `lab status --mine` 查看是否已在排队。及时取消不再需要的作业。
- **用完及时释放。** 退出终端后，持久租约仍会占用资源。保存工作后运行 `lab dev release`，让下一位同学尽早开始。

## 8. 请求帮助

向管理员提供工作站标签、作业编号、发生时间和报错信息。发送前先移除令牌、配对链接、私人路径和命令历史。

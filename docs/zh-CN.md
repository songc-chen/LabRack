---
title: LabRack 用户指南
layout: default
---

# LabRack 用户指南

[English](index.md) · 简体中文

**Slurm 拒绝了提交？** 直接查看[第 5 章](#native-slurm)或[资源用量与超线程配置](#sizing)。

[选择工作站](#status) · [登录](#login) · [交互式作业](#debug) · [批处理作业](#batch) · [原生 Slurm](#native-slurm) · [队列协作](#team) · [快捷接口](#shortcuts)

<a id="status"></a>

## 1. 选择工作站

打开实验室仪表盘的 **总览（Overview）**（含自动缩放的 GPU 时间轴）或运行 `lab status`，查看各工作站的队列和可用资源。不同工作站之间文件暂不共享，提交作业前请确认目标节点的工作目录中有作业所需的代码和数据。

没有正在运行的 GPU 作业时，你无法通过 SSH 查看或使用 GPU。下文的 `lab` 是 `labrack` 的简写。

<a id="login"></a>

## 2. 登录

通过 SSH 进入工作站。若尚未配置仪表盘地址，运行 `lab auth set-url`，在命令后加上管理员提供的地址。

- **浏览器** — 运行 `lab auth web`，自己打开打印的一次性链接；也可以在首页第一步原位输入 8 位配对码，或点击左下角 **配对浏览器** 弹窗输入。请勿分享链接或配对码。配对后，可在左侧 **我的（Me, `/me`）** 统一管理活跃作业、历史记录、信箱、通知渠道与凭据。
- **终端** — 运行 `lab auth token --label my-workstation --save` 保存个人凭据。可用 `lab auth list` 查看凭据列表。

<a id="debug"></a>

## 3. 交互式作业

**什么时候用交互式作业？** 先租下计算资源，边运行边查看结果，或做一些零散、非连贯的操作（根据前一操作的结果调整下一操作）。

申请一张 GPU，使用 30 分钟：

```bash
lab dev --gpus 1 --time 30m
```

如果要使用双卡，改用下面的命令，并用 `--reason` 说明用途：

```bash
lab dev --gpus 2 --time 30m --reason "Debug two-GPU training"
```

仅用 CPU 时，把单卡示例中的 `--gpus 1` 换成 `--cpu-only`。申请超过一张 GPU 或超过两小时，需填写理由并等待审批。

交互式作业从分配到资源时开始计时，最长七天。每人在每台工作站最多有一个正在排队或运行的交互式作业。

- **重连与查看状态**：随时运行 `lab dev` 查看排队情况或重新进入会话。
- **按需使用 Jupyter**：Jupyter 默认关闭。创建时加 `--jupyter` 可一并启动；运行后也可随时执行 `lab dev jupyter` 启动或查看地址、`lab dev jupyter status` 查看状态、`lab dev jupyter stop` 停止。
- **及时释放资源**：退出终端不会自动结束交互式作业，用完请保存工作并运行 `lab dev release`（或在网页 **我的** 页面一键释放）。

<a id="batch"></a>

## 4. 批处理作业

**什么时候用批处理作业？** 如果脚本能从头到尾自动运行，比如训练模型、批量评估或预处理数据，就用批处理作业。提交后可以断开 SSH，稍后查看日志和结果。

在仪表盘点进目标工作站选择 **启动任务（Launch Job）**，设置 GPU 数量或仅用 CPU、时间上限、工作目录和命令；提交后可在左侧 **我的（Me）** 查看带实时资源条与私有命令的运行中任务，以及可搜索复跑的历史记录。

请将示例脚本替换为当前项目中的实际文件：

```bash
# 单卡训练
lab run --gpus 1 --time 4h -- bash train.sh

# 双卡训练，脚本需支持双卡并行
lab run --gpus 2 --time 4h -- bash train_2gpu.sh
```

预处理不需要 GPU 时可以这样运行：

```bash
lab run --cpu-only --cpus 4 --mem 16 --time 2h -- bash preprocess.sh
```

> **注意**：GPU 作业共享整个节点的内存，提交时不可添加 `--mem` 等内存参数；仅纯 CPU 作业可指定内存。

多卡作业会等到同一台工作站能同时提供所有申请的 GPU 后再启动。批处理作业默认最长 3 天，如需高优先级或延长时间，请先按常规提交，再在网页或 CLI 发起审批申请。用 `lab status --mine` 查看自己的作业。

<a id="native-slurm"></a>

## 5. 直接使用 Slurm

对应报错中的 **Using Standard Slurm Directly**。工作站启用 LabRack 提交过滤器后，每次**新申请资源**都要指定时间上限，并选择申请 GPU 或进入 CPU 分区。

- **未设置时长** — 用 `--time=HH:MM:SS` 填写合理的时间上限。到达上限时作业可能被终止。
- **没有申请 GPU** — 补上 `--gres=gpu:1`，或选择 `-p cpu`。
- **在 CPU 分区申请了 GPU** — 仅用 CPU 时去掉 GPU 参数。需要 GPU 时去掉 `-p cpu`，使用 GPU 分区。
- **GPU 作业传入了 `--mem*` 参数** — 在已启用 GPU 共享主机内存（`CR_Core`）的工作站上，`main` 分区 GPU 作业共享主机内存池，提交时（含作业内 `srun`）不要传 `--mem`、`--mem-per-cpu` 或 `--mem-per-gpu`（包括 `--mem=0`）；纯 CPU 作业仍在 `-p cpu` 中显式指定 `--mem`。

按需选择一条。每一行都会实际提交或启动作业：

```bash
sbatch --gres=gpu:1 --time=04:00:00 train.sh
sbatch -p cpu -c 4 --mem=16G --time=02:00:00 preprocess.sh
srun --gres=gpu:1 --time=00:30:00 --pty bash
```

要为**自己正在运行的作业**再开一个终端，先用 `squeue` 找到作业编号，替换 `srun --jobid=JOB_ID --overlap --pty bash` 中的 `JOB_ID`。新终端共享该作业的现有资源。用 `scancel JOB_ID` 取消作业前先保存工作。

<a id="sizing"></a>

### 资源用量与超线程配置

对应报错中的 **Resource Sizing & Hyperthreading (SMT) Tips**。GPU 作业省略 CPU 参数时，Slurm 使用 GPU 分区默认值；轻量评估任务可以明确指定核数，例如 `sbatch --gres=gpu:1 -c 4 --time=01:00:00 eval.sh`（共享内存节点不要传 `--mem*`），更容易利用排队间隙运行。纯 CPU 作业则需在 `-p cpu` 下显式指定 `-c` 和 `--mem`。

如果每个物理核心有两个线程，且系统按完整物理核心分配，申请三个逻辑 CPU 可能占用四个。此时申请偶数个逻辑 CPU 更容易预估用量。CPU 分区的 QOS 由 Slurm 自动应用，不要手动传 `--qos=cpu_pool`。

<a id="team"></a>

## 6. 与队友协调

打开左侧 **我的（Me）** 中的信箱（原 `/inbox` 仍兼容）或运行 `lab inbox` 查看一对一私人通知。若排队中的批处理作业可以稍后运行，可在有 **退后让位（Step Back）** 选项时主动让位（终端命令 `lab yield <job_id>`）。

申请向前换序（`lab swap <my_job_id> <target_job_id>`）时，必须获得你将超过的每位作业提交者的同意。例如，从第 3 位调到第 1 位，需要排在你前面的第 1 位和第 2 位提交者都同意。操作前请核对工作站和作业编号。

<a id="shortcuts"></a>

## 7. 快捷接口：AI Agent 与个人微信

### AI Agent（MCP）

在工作站终端运行一次即可完成配置：

```bash
lab mcp setup
```

该命令会生成独立隔离的 `agent` 凭据（保存在 `~/.config/labrack/mcp.json`）并输出客户端接入配置，后续可用 `lab mcp list` 查看、`lab mcp revoke` 吊销。`labrack-mcp` 提供 13 个本人权限工具，覆盖查卡、排队原因查询、提交/取消/复跑、交互式作业管理、审批申请、信箱与通知偏好、让位/换位及个人 Fairshare 自查，严格限制在本人权限内，不允许访问认证与管理接口。

### 个人微信（ClawBot，可选）

如果管理员在集群中启用了个人微信渠道，你可以在网页 **我的 → 通知渠道** 内联扫码，或在终端运行：

```bash
lab wechat pair
```

完成后可通过手机随时查空卡、查个人任务与信箱、快捷释放/续时或处理审批，并在活跃窗口内接收一对一私信推送（长期未发消息时仍以网页和 CLI 信箱为准）。可用 `lab wechat status` 查看绑定状态、`lab wechat unbind` 解绑。

> **注意**：一个个人微信号目前仅支持绑定 1 个 ClawBot。如果你已经在微信上使用个人 OpenClaw/ClawBot，请改用上方的 AI Agent（MCP），避免扫码覆盖原有机器人。

## 8. 注意事项

- **合理填写运行时间。** 参考上次的耗时，留出保存结果的时间。准确的时间上限有助于调度器安排队列，让短作业利用空档运行。
- **按需申请资源。** 先用少量数据试跑，确认程序能用上多张 GPU 后再申请多卡。只做 CPU 预处理时选 `--cpu-only`。
- **避免重复提交。** 没看到作业启动时，先用 `lab status --mine` 查看是否已在排队。及时取消不再需要的作业。
- **用完及时释放。** 退出终端后，交互式作业仍会占用资源。保存工作后运行 `lab dev release`，让下一位同学尽早开始。

## 9. 请求帮助

向管理员提供工作站标签、作业编号、发生时间和报错信息。发送前先移除令牌、配对链接、私人路径和命令历史。

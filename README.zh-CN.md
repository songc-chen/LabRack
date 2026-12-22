<p align="center">
  <a href="./README.md">English</a> &nbsp;|&nbsp; <strong>简体中文</strong> &nbsp;·&nbsp; <a href="./docs/zh-CN.md">用户指南</a>
</p>

<p align="center">
  <img src="./assets/readme/hero-zh.svg" width="100%" alt="LabRack — 基于标准 Slurm 的多异构工作站资源管理系统">
</p>

<p align="center">
  <img src="./assets/dashboard-preview.png" width="100%" alt="LabRack 仪表盘实景，展示多台异构工作站的 GPU、CPU、内存分配与排队状态">
</p>

## 为什么选择 LabRack？

计算资源是宝贵的科研资源。标准 Slurm 在单台服务器上非常可靠，但当实验室拥有多台独立的异构工作站时，很快会面临“到处 SSH 查资源、各机器额度割裂、插队只能在群里 @ 人”的痛点。**LabRack** 在不魔改标准 Slurm 的前提下，围绕 **公平、高效、便捷** 三个核心目标，补齐了轻量级多机协作层，让团队能够清晰、顺畅地共享算力。

### 核心特性

- **跨机统一 Fairshare 额度** —— 多台工作站共享同一个 Fairshare 额度，在一台服务器上使用较多资源时，全实验室的排队优先级会自动公平平衡。
- **零抢占队列协商** —— 支持主动让位（`lab yield`）、一对一协商换位（`lab swap`），以及保存 checkpoint 后的安全交接，全程一对一私信卡片。
- **多异构工作站统一管理** —— 将不同 GPU 型号、CPU 核数与内存规格的 Linux 工作站整合在一块清爽面板下，统一覆盖 GPU 任务、纯 CPU 任务与交互式作业，同时完整保留原生 Slurm 命令，多端状态实时互通。

## 快速上手

无论你习惯网页、命令行、AI Agent 还是手机微信，都可以按自己的节奏使用：**Web 网页端**、**终端**（`lab` / `labrack` CLI 或**原生 Slurm**）、**AI Agent（MCP）**与可选的**个人微信（ClawBot）**完全互通。LabRack 直接读取标准 Slurm，原生命令提交的任务会自动同步到面板，没有任何绑定限制。

### Web 网页端

1. **查看全局资源** —— 浏览器打开实验室的 LabRack 网址（无需登录），在 **总览（Overview）** 一眼看清每台工作站的空闲 GPU、CPU/内存占用、排队情况与自动缩放的 GPU 时间轴。
2. **10 秒零密码配对** —— 在 SSH 终端运行一次 `lab auth web`，打开打印的一次性链接（或在首页第一步原位输入 8 位配对码，也可点击左下角 **配对浏览器** 弹窗输入）。
3. **统一在「我的」管理一切** —— 点进目标工作站点击 **启动任务（Launch Job）** 提交 GPU 或纯 CPU 任务；打开左侧 **我的（Me, `/me`）** 即可一站式查看活跃交互式作业、带实时资源条与私有命令的运行中任务、可搜索复跑的历史记录、一对一信箱、通知渠道与凭据。

### 终端：`lab` CLI 与原生 Slurm

首次在工作站配置 CLI（直接复用现有 Linux SSH 账号，`lab` 为 `labrack` 简写）：

```bash
lab auth set-url http://<helper-host>:8000
lab auth token --label my-workstation --save
```

| 场景 | `lab` CLI | 原生 Slurm |
| --- | --- | --- |
| 查看空闲资源 | `lab status` | `sinfo && squeue` |
| 申请交互式作业 | `lab dev --gpus 1 --time 30m` | `srun --gres=gpu:1 --time=00:30:00 --pty bash` |
| 提交 GPU 批处理任务 | `lab run --gpus 2 --time 12h -- python train.py` | `sbatch --gres=gpu:2 --time=12:00:00 train.sh` |
| 提交纯 CPU 批处理任务 | `lab run --cpu-only --cpus 4 --mem 16 --time 2h -- python prep.py` | `sbatch -p cpu -c 4 --mem=16G --time=02:00:00 prep.sh` |
| 取消任务 | `lab cancel <job_id>` | `scancel <job_id>` |

- **常用参数说明**：`--gpus` / `--gres=gpu:<N>` 指定 GPU 数量；`--time` 指定最长运行时长（`lab` 支持 `30m`、`12h`、`2d`，原生 Slurm 用 `HH:MM:SS` 或 `D-HH:MM:SS`）。
- **终端发起队列协商**：
  ```bash
  lab yield <job_id>                   # 主动退后让位，保留任务继续排队
  lab swap <my_job_id> <target_job_id> # 发起队列换位申请（一对一同门确认后生效）
  ```

更多规则与原生 Slurm 示例见[用户指南](docs/zh-CN.md)。

### 快捷接口：AI Agent（MCP）与个人微信（ClawBot）

- **10 秒接入 AI Agent（MCP）** —— 运行 `lab mcp setup` 即可生成独立凭据并接入 `labrack-mcp`，让你的 AI 编程助手在本人权限范围内查卡、提交或复跑任务、管理交互式作业以及处理信箱与排队协商。
- **接入个人微信（ClawBot，可选）** —— 管理员启用后，在网页 **我的 → 通知渠道** 扫码（或终端运行 `lab wechat pair`）即可配对，支持手机随时查空卡、看任务状态、快捷释放/续时并接收一对一任务通知。

## 本地体验 Demo

无需 GPU 或 Slurm，在自己电脑上即可启动内置的 3 台模拟工作站体验完整面板：

```bash
uv run python -m labrack --demo --port 8000
```

启动后浏览器打开 `http://127.0.0.1:8000` 即可预览。

## 致谢

<p align="left">
  <a href="https://github.com/oil-oil/beautify-github-readme"><img src="./assets/readme/made-with-beautify.svg" width="300" alt="README made with beautify-github-readme"></a>
</p>

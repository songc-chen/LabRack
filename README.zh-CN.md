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

标准 Slurm 在单台服务器上非常可靠，但当实验室拥有多台独立的异构工作站时，很快会面临“到处 SSH 查资源、各机器额度割裂、插队只能在群里 @ 人”的痛点。**LabRack** 在不魔改标准 Slurm 的前提下，补齐了轻量级多机协作层：

- **跨机统一 Fairshare 额度** —— 多台工作站共享同一个滚动 72 小时 Fairshare 额度，在一台服务器上使用较多资源时，全实验室的排队优先级会自动公平平衡。
- **零抢占队列协商** —— 绝不静默杀进程、绝不强制抢占。支持主动让位（`labrack yield`）、一对一协商换位（`labrack swap`），以及保存 checkpoint 后的安全交接，全程一对一私信卡片，绝不在大群公开 @ 人。
- **多异构工作站统一管理** —— 将不同 GPU 型号、CPU 核数与内存规格的 Linux 工作站整合在一块清爽面板下，统一覆盖 GPU 任务、纯 CPU 任务与交互式调试。

## 快速上手

无论你习惯命令行还是网页操作，都可以按自己的节奏使用：**终端**（`labrack` CLI 或**原生 Slurm**）与 **Web 网页端**完全互通。LabRack 直接读取标准 Slurm，原生命令提交的任务会自动同步到面板，没有任何绑定限制。

### 终端：`labrack` CLI 与原生 Slurm

首次在工作站配置 CLI（直接复用现有 Linux SSH 账号）：

```bash
labrack auth set-url http://<helper-host>:8000
labrack auth token --label my-workstation --save
```

已启用持久租约时，用 `lab dev` 重连，用 `lab dev release` 释放资源。使用 `sbatch` 或 `srun` 时，请参阅[原生 Slurm 示例](docs/zh-CN.md#native-slurm)。

| 场景 | `labrack` CLI | 原生 Slurm |
| --- | --- | --- |
| 查看空闲资源 | `labrack status` | `sinfo && squeue` |
| 申请交互式作业 | `labrack dev --gpus 1 --time 30m` | `srun --gres=gpu:1 --time=00:30:00 --pty bash` |
| 提交 GPU 批处理任务 | `labrack run --gpus 2 --time 12h -- python train.py` | `sbatch --gres=gpu:2 --time=12:00:00 train.sh` |
| 提交纯 CPU 批处理任务 | `labrack run --gpus 0 --cpus 4 --mem 16 --time 2h -- python prep.py` | `sbatch -p cpu -c 4 --mem=16G --time=02:00:00 prep.sh` |
| 取消任务 | `labrack cancel <job_id>` | `scancel <job_id>` |

终端发起队列协商：

```bash
labrack yield <job_id>                   # 主动退后让位，保留任务继续排队
labrack swap <my_job_id> <target_job_id> # 发起队列换位申请（一对一同门确认后生效）
```

### Web 网页端

不想记任何命令行参数？从查看、提交到队列协商，全部可以在浏览器点选完成：

1. **查看全局资源** —— 浏览器打开实验室的 LabRack 网址（无需登录），一眼看清每台工作站的空闲 GPU、CPU/内存占用和排队情况。
2. **首次配对浏览器** —— 在 SSH 终端运行一次 `labrack auth web`，打开打印出的链接即可自动登录（或点击侧边栏左下角 **Pair browser** 输入 8 位配对码）。
3. **提交与复跑任务** —— 点进目标工作站并点击 **Launch Job**，选择 GPU 数量（纯 CPU 任务选 `0`）、时长、工作目录与脚本/命令，CPU 与内存会按比例自动配齐；历史任务可在 **My Jobs → Re-run** 中一键复用或微调参数重跑。
4. **收件箱队列协商** —— 点击任意排队任务即可选择 **让位** 或 **发起换位**，收到同门的一对一换位或交接请求时，直接在 **Inbox** 卡片中确认或婉拒。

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

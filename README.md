# LoopDev

把任意 Web / SaaS / 工具项目快速接入个人 **Stitch Loop**，跑通「线上真实数据 -> 云端免费生成改进 PR -> 白名单 CI 自动合入 -> 守卫式自动上线」的极简闭环。

零第三方 Python 依赖（仅 Python 3.10+ 标准库），一台 Mac / Linux 主机用 **1 份配置 + 1 个定时任务** 同时托管多个项目。

## 闭环架构

```mermaid
flowchart LR
    A["线上生产环境<br/>(脱敏漏斗 / 前端报错 / 日志)"] -->|"增量指纹去重<br/>有新变化才推"| B["loopdev.py sync"]
    B --> C["Stitch Loop 云端<br/>(自动发现洞察 + 生成方案)"]
    C -->|"你在网页点一次 Start<br/>(零本地 Token 写码)"| D["GitHub PR (stitch/*)"]
    D --> E["CI 单测 + 红线单测<br/>(templates/stitch-automerge.yml)"]
    E -->|"仅白名单目录 / <=5 文件 / <=300 行<br/>且红线测试只增不删"| F["自动 Squash 合入 main"]
    E -->|"触及后端/核心/红线"| G["自动留言拦截 · 等待人工确认"]
    F -->|"2 分钟巡检 + 本地二次复验"| H["loopdev.py deploy"]
    H --> I["同步重启 + 本机 healthz 校验"]
    I -->|"失败自动回滚并记 failed_sha 防死循环"| J["回滚上一健康版本"]
```

## 为什么是 L2（默认）而不是无人点 Start

LoopDev 刻意砍掉了浏览器模拟点击 `Start` 的脚本：
- 网页 DOM 脆弱、跨 Loop 无法可靠互斥、每次改版都会失效；
- 你在 Stitch Loop 页面扫一眼点一下 `Start` 只需 3 秒，却是性价比最高的产品把关点；
- 点完 `Start` 之后的所有环节——写码、提 PR、跑单测与红线、白名单自动合入、自动部署、健康校验与故障回滚——全部自动完成。

| 模式 | 人工动作 | 适用场景 |
| --- | --- | --- |
| **L1 观察模式** | 选方案点 `Start` + 人工合 PR + 手动发布 | 刚上线、架构还在大改的项目 |
| **L2 守卫闭环（推荐）** | 仅选方案点 `Start`；其余全自动 | 日常持续打磨前端交互与修小 bug |

## 5 分钟接入任意新项目

### 第 1 步：给目标项目加上白名单自动合入 CI

复制 [templates/stitch-automerge.yml](templates/stitch-automerge.yml) 到目标仓库的 `.github/workflows/ci.yml`，只需改 3 处：
1. `test` job 里的测试命令；
2. `ALLOWED_PREFIXES`：允许自动合入的安全前端目录（例如 `"web/"` 或 `"server/web/"`）；
3. `ADDITIVE_ONLY_FILES`：你的产品红线单测文件（例如 `"tests/test_ui_restraint.py"`）。

> **安全原则：白名单优于黑名单**。只要 PR 触及任何白名单外的路径（后端代码、数据库、`.github/`、配置、二进制文件），或删除/修改了红线测试里的任意既有行，自动合入都会拦截并留言等你人工看。

### 第 2 步：写一份产品红线单测

参考 [templates/test_restraint_example.py](templates/test_restraint_example.py)，把「绝不能被 AI 顺手改坏」的按钮、文案字数、核心区块写成快速单测。

### 第 3 步：在 Stitch Loop 连接你的 GitHub 仓库

在 Stitch Loop 工作区中关联目标仓库，将对应 Loop 的自主级别设为 `SUBMIT_ASSETS`，确保它有权限提交 `stitch/*` 分支 PR。

### 第 4 步：登记项目到 `~/.config/loopdev/projects.json`

复制 [templates/projects.example.json](templates/projects.example.json) 到 `~/.config/loopdev/projects.json`，按项目填入路径、仓库名、部署方式与脱敏遥测命令。

> 所有真实主机名、Workspace ID、路径都只放本机 `~/.config/loopdev/projects.json`，不要提交到任何公开仓库。

### 第 5 步：初始化水位并挂上全局定时任务

```bash
chmod +x loopdev.py

# 1) 记录当前线上版本与遥测指纹（不会重复重启或推重复上下文）
python3 loopdev.py seed

# 2) 查看托管状态
python3 loopdev.py status

# 3) 手动干跑一次验证
python3 loopdev.py tick

# 4) macOS 安装单个全局 launchd（每 2 分钟巡检部署，每 20 分钟节流同步遥测）
python3 loopdev.py install-launchd
```

Linux 主机直接用一行 cron 替代第 4 步：
```cron
*/2 * * * * /usr/bin/python3 /path/to/LoopDev/loopdev.py tick >> ~/.local/state/loopdev/cron.log 2>&1
```

## 常用命令

```bash
python3 loopdev.py status                       # 查看所有项目已部署 SHA、失败 SHA、遥测指纹
python3 loopdev.py tick                         # 执行一轮全项目巡检（部署 + 到点遥测）
python3 loopdev.py deploy --project my-app      # 立即检查并部署单个项目
python3 loopdev.py sync --project my-app --dry-run  # 干跑遥测同步
python3 loopdev.py seed --project my-app        # 重置水位并清除 failed_sha
```

## 踩平的实战坑

1. **`GITHUB_TOKEN` 合入的 PR 不触发 `on: push` CI**：GitHub 防循环机制导致自动合入后的 `main` 提交没有独立 `push` check-run。`loopdev.py` 会自动回溯 `commits/<sha>/pulls`，校验已合入 `stitch/*` PR 的 `test` + `auto-merge` 双绿灯后再部署。
2. **文件重命名绕过白名单**：白名单门禁强制使用 `git diff --no-renames --numstat`，杜绝将前端文件重命名到 `.github/` 或后端目录绕过检查。
3. **只读红线防掏空**：不靠正则数 `def test_` 名字（容易被改成 `pass` 绕过），而是要求红线测试文件 `deleted_lines == 0`（只增不删）。
4. **公网抖动不误回滚 + `failed_sha` 防死循环**：只有本机校验或服务器重启/`healthz` 失败才触发回滚，公网 URL 偶发超时仅打 `WARN`；失败版本写入 `failed_sha`，不会每 2 分钟无限重部署再回滚。
5. **单实例文件锁**：每个项目独立持有 `fcntl.flock` 非阻塞排他锁，慢发布时后续 tick 直接跳过，不并发踩踏。

## 自测

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

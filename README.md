# AgentFlow Desktop（一句话原桌面多 Agent 协作流）

**Windows 可选 Skill · [用 Codex 调度 Antigravity 和 Chrome 里的 Gemini](skills/codex-agy-gemini-windows/SKILL.md)**

AGY 原聊天写 PRD，Codex 把脱敏任务书交给 Gemini 网页，再取回成果、本地复测，按失败用例返工。含离线样例和双评审检查脚本。该扩展需要单独安装及授权的浏览器工具。以下三端核心协作独立运行。

让 **Codex、WorkBuddy 和 Antigravity** 在你原本正在使用的**原桌面聊天**里自动交接任务、独立审计、有界返工并闭环交付——**不用 Computer Use 抢鼠标，不新开失忆后台替身，不开危险调试端口，空闲零模型消耗。**

本仓库是一个**开箱可装的完整发布包**，同时包含：
1. **精简脱敏的核心桥接引擎**（`engine/`：统一 stdio MCP、原子本地文件信箱、三端原聊天适配器、一句话目标拆解与独立审计状态机、轻量本地推进器）
2. **三份实战打磨的协作 Skill**（`skills/`：`original-session-collaboration`、`agentflow-original-receiver`、`goal-driven-delivery`）
3. **一键安装与自检脚本**（`setup.py`：自动检测你电脑上的桌面端、自动备份原配置、自动写入 MCP 与 Skill）

---

## 3 步快速上手（朋友拿到直接用）

### 方式 A：直接丢一句话给你的 Codex / WorkBuddy / Antigravity 帮你装
把下面这句话复制给你的 AI 桌面聊天（把链接换成你的仓库地址）：

> 帮我克隆 `https://github.com/kunkkanero/agentflow-desktop` 到本地目录，先运行 `python setup.py doctor` 检查环境，再运行 `python setup.py install` 完成 MCP 和 Skill 安装，告诉我哪几端已就绪、下一步怎么绑定我的第一个项目。

### 方式 B：自己手动跑 3 条命令
```powershell
git clone https://github.com/kunkkanero/agentflow-desktop.git agentflow-desktop
cd agentflow-desktop

# 1. 检查本机环境（Python / Node / 已安装的桌面端）
python setup.py doctor

# 2. 一键安装（自动备份原配置，绝不覆盖已有项目映射；可先加 --dry-run 预览）
python setup.py install

# 3. 登记你的第一个真实项目（不搬文件、不复制工程）
python setup.py init-project --id my-project --root "D:\path\to\your-project"
```

安装完成后重启一次 Codex / Antigravity 会话，即可在对话里看到 `agentflow` MCP 工具。

---

## 目录结构

```text
agentflow-desktop/
├── README.md
├── LICENSE
├── setup.py                         # 一键安装、环境自检与项目登记
├── engine/                          # 脱敏精简核心引擎（无私人路径、无凭据）
│   ├── mcp_server.py                # 统一 UTF-8 stdio MCP 服务（无需常驻 HTTP）
│   ├── agentflow.py                 # 任务记录、项目路由、路径归一与进程核验
│   ├── file_mailbox.py              # 原子落盘 + Win32 目录变更通知
│   ├── info_sync.py                 # 本地同步收件箱与原子已读回执
│   ├── desktop_sessions.py          # 三端原聊天派工与同轮最终回复读回
│   ├── session_control.py           # 三端主控授权与按任务(root)角色/预算管理
│   ├── native_desktop.py            # Antigravity agentapi & WorkBuddy 只读元数据适配
│   ├── workbuddy_managed_inbox.py   # WorkBuddy 原生托管后台 Shell 收件器（协议 3）
│   ├── workbuddy_peer.py            # 项目成员策略与同伴流转
│   ├── sync_receiver.py             # Codex 接收聊天自有的本地信箱监听器
│   ├── desktop_iterations.py        # 有界顺序迭代状态机
│   ├── desktop_goals.py             # 一句话目标规划 + 独立语义审计闭环
│   ├── tick_runner.py               # 轻量本地状态机推进器（--once / --watch）
│   └── *_bridge.cjs                 # Codex 原生线程薄桥接（复用本会话连接）
├── skills/                          # 三份核心协作 Skill 和一份可选扩展
│   ├── codex-agy-gemini-windows/SKILL.md  # 可选，单独安装
│   ├── original-session-collaboration/SKILL.md
│   ├── agentflow-original-receiver/SKILL.md
│   └── goal-driven-delivery/SKILL.md
├── templates/                       # 干净配置样例
│   ├── projects.example.json
│   ├── goal-spec.example.json
│   ├── workbuddy_peers.example.json
│   ├── sync_routes.example.json
│   └── agents.example.json
└── tests/
    └── test_oss_smoke.py            # 离线冒烟测试 + 隐私零泄露审计
```

---

## 核心设计：三端是怎么接通原聊天的？

| 桌面客户端 | 原聊天接入方式 | 说明与边界 |
| :--- | :--- | :--- |
| **Codex** | 同端用原生 `send_message_to_thread`；跨端由接收聊天自己运行 `sync_receiver.py` 监听本地文件信箱 | 连接只留在接收进程内存，绝不外泄或复制其他聊天连接 |
| **WorkBuddy** | 原聊天内通过正常后台 Shell（`run_in_background=true`）运行 `workbuddy_managed_inbox.py listen`（协议 3 父进程看护） | 收到新任务后正常退出，借宿主原生完成通知带回同一原聊天；**不开调试端口、不碰聊天数据库** |
| **Antigravity** | 官方 Sidecar `agentapi send-message` + 只读元数据与同轮回复核验 | 可通过 `AF_AGY_PROXY=http://127.0.0.1:<端口>` 开启严格代理前置校验；默认直连时本地控制面始终 `NO_PROXY` |

### 一句话目标模式怎么跑？
1. 在 `templates/goal-spec.example.json` 基础上填写你的**一句话目标（goal）**、授权目录（`output_root`）、原负责人与独立审计聊天（**不传预设 steps**）。
2. 提交目标并运行轻量推进器：
```powershell
python -X utf8 -B engine/desktop_iterations.py goal --file my-goal.json --turn <当前真实turn>
python -X utf8 -B engine/tick_runner.py --watch --interval 5
```
3. 原负责人会自己读项目并生成步骤计划 → 每步先过固定结构初检 → 送独立原聊天实测审计 → 有缺陷自动归档初稿并打回原作者返工 → 全部通过后自动停下并同步回原主控。

---

## 五条工程底线

1. **五态严格分离**：`QUEUED`（入箱）≠ `CLAIMED`（领取）≠ `DELIVERED`（原聊天读回随机串）≠ `REPLIED`（同轮最终可见回复）≠ `ACCEPTED`（独立验收通过）。
2. **`UNKNOWN` 绝不盲目重放，`BUSY` 绝不打断**：宁可只读对账，不让 AI 把代码改两遍；负责人忙碌就等待，绝不拿闲着的其他聊天顶班。
3. **项目绑定绝不静默回退**：路径不明或有歧义直接停下报错，杜绝跨项目串台。
4. **坦诚安全边界**：路径校验与资源锁属于同一本机用户下的协作契约，**不是操作系统级沙箱隔离**；生产写入、部署、发版与费用操作仍由人工明确授权。
5. **目标驱动，克制内耗**：配套 `goal-driven-delivery` Skill，核心完整性严守，小改动与普通文档保持轻量。

---

## 已知限制（实话实说）

- **操作系统**：当前完整实测仅覆盖 **Windows 桌面版**（依赖 Win32 目录通知与本机桌面客户端路径）；Mac / Linux 适配欢迎贡献 PR。
- **桌面端在线依赖**：需要对应桌面应用保持打开且登录有效，不会在软件关闭或关机时凭空唤醒。
- **沉睡聊天冷启动**：对从未跑过一轮、尚未武装托管收件器的闲置 WorkBuddy 老聊天，外部协调入口不会越权强启，需先在该聊天里自然跑过一轮（由 `agentflow-original-receiver` Skill 自动武装）后再纳入自动转发。
- **客户端版本演进**：桌面端大版本更新可能影响原生元数据或转录结构，升级后建议先跑 `python setup.py doctor` 与一条只读随机串测试。

---

## 自检与离线测试

```powershell
python -X utf8 -B tests/test_oss_smoke.py
```

## License

MIT

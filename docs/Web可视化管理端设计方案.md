# rootfs-kit 局域网 Web 可视化管理端设计方案

> 版本：v1.0  
> 目标：在不引入任何第三方运行时依赖（零 `pip`、零 `npm`、纯内网离线可用）的前提下，将 `rootfs-kit` 的多 SDK 并发构建、分支管理、`.ko` 同步、差异提取与发布归档能力以现代 Web 界面安全开放到局域网，供团队多人协作使用。

---

## 1. 设计原则

1. **零外部依赖，离线可用**：
   - 后端仅使用系统自带 Python 3.8+ 标准库（`http.server`, `pty`, `fcntl`, `hashlib`, `hmac`, `subprocess`, `threading`, `json`）。
   - 前端采用零构建原生 HTML5 + CSS3 + ES6 模块化单页应用，不引用任何公网 CDN 字体或脚本，局域网离线环境秒开。
2. **单一引擎，CLI 与 Web 完全一致**：
   - Web 端不重写打包、锁、`.ko` 解析、Git 差异提取逻辑；所有核心构建全部经由 `scripts/release_build.sh` 与 `scripts/lib_ko.sh` 执行，并发锁直接共享 `/tmp/rootfs_kit_locks/*.lock` 内核 `flock`。
   - 命令行与网页端可以同时查看彼此持有的资源锁，绝不会互相踩踏。
3. **多用户隔离与身份可追溯**：
   - 局域网开放必须认证登录，账号表存放在本地 gitignored 的 `web/users.local.json`。
   - 每个团队成员绑定各自的 `git_name` / `git_email` 与角色（`admin` / `operator`）。通过网页发起提交时，自动带入该登录用户的提交人信息，并允许单次临时覆写（底层透传 `--git-author-name` / `--git-author-email`，绝不污染共享仓库的 `.git/config` 或构建机的 `~/.gitconfig`）。
   - 关键操作（登录、切分支、改配置、启动构建、交互决策、中止任务、用户管理）全部写入本地审计日志 `web/data.local/audit.jsonl`。
4. **敏感凭据不落盘、不进日志**：
   - 板端 SSH 密码与可选 Git 推送密码仅在内存中接收，通过私有 `0700` 临时目录下的 `0600` 密码文件或临时 `GIT_ASKPASS` 注入，任务退出 `finally` 立即粉碎删除；命令行展示与日志均自动脱敏。

---

## 2. 总体架构

```
局域网浏览器 (Chrome / Edge / Firefox)
   │  HTTP/1.1 + Cookie Auth + SSE 实时流 + HTTP Range 断点下载
   ▼
web/server.py (ThreadingHTTPServer, 默认 0.0.0.0:8088, 以 sudo -E 运行)
   ├── web/auth.py        多用户 PBKDF2-HMAC-SHA256 鉴权、会话管理、审计记录
   ├── web/inspector.py   Profile 解析、flock 实时探测、磁盘监控、Git 分支查询/切换、
   │                      lib_ko.sh 规则展开、归档扫描、配置安全读写(bash -n + .bak)
   ├── web/runner.py      多任务并发调度、PTY 伪终端桥接、结构化交互事件解析、
   │                      SSE 广播、进程组安全中止、任务历史持久化
   └── web/static/        单页控制台 (仪表盘 / 发布向导 / 实时终端 / 归档下载 / 配置与用户)
   │
   ▼ (复用现有核心脚本与锁目录)
scripts/release_build.sh (ROOTFS_KIT_WEB_EVENTS=1)
scripts/lib_lock.sh (/tmp/rootfs_kit_locks/*.lock)
scripts/lib_ko.sh
```

---

## 3. 核心机制设计

### 3.1 多用户鉴权与角色权限

- **配置文件**：`web/users.local.json`（权限 `0600`，已在 `.gitignore` 中忽略）。
- **密码存储**：`pbkdf2_hmac('sha256', password, salt, 200000)`，严禁明文存储。
- **必填 Git 身份与首次登录强制改密**：
  - 管理员创建新用户或为其重置初始密码时，必须同时配置该成员的 `git_name` 和 `git_email`；
  - 新建或重置密码的用户自动标记 `must_change_password = true`，首次登录时后端拦截全部业务接口（返回 `403 PASSWORD_CHANGE_REQUIRED`），网页强制引导用户修改初始密码后才可进入控制台。
- **会话机制**：登录后下发 `HttpOnly; SameSite=Lax` 随机 256-bit Session Cookie，并持久化到 `web/data.local/sessions.local.json`（`0600` 权限，默认 24 小时空闲超时），重启服务无需重新登录。
- **角色划分**：
  - `admin`：拥有全部操作权限 + 在线编辑 Profile / `ko_sync.conf` + 团队账号管理 + 查看全部审计日志。
  - `operator`：仪表盘查看、分支切换、发布构建与预检、实时交互决策、中止自己发起的任务、下载发布归档、只读查看 Profile 配置。
- **账户级个人偏好与 Git 提交人策略**：
  - 个人常用配置（默认开发板 SSH 地址、默认 Profile、个人常用编译与敏感残留勾选项、个人 Git 身份与默认推送用户名）均绑定在**个人账号**下（`/api/auth/preferences`），与团队共享的 Profile 解耦。
  - Web 端执行 Git 提交时**默认直接使用当前登录账号绑定的 `git_name` / `git_email`**（强制透传 `--git-author-name` / `--git-author-email`），不再从共享的根文件系统仓库 `.git/config` 或构建机 `~/.gitconfig` 读取。
- **Profile 公开/私有隔离与数据仓引用提示**：
  - 所有已登录成员均可通过可视化入口新建 Profile，并选择 `public`（团队共享）或 `private`（仅创建者可见，对其他任何账号隐藏，关联任务/归档/配置同步隔离）。
  - 若多个 Profile 或其他账号引用同一 `ROOTFS_REPO` 路径，新建和选用时会自动提示冲突风险；切换分支与构建执行均对 `ROOTFS_REPO` 持有内核 `flock` 互斥并发锁。

### 3.2 PTY 伪终端桥接与运行中网页弹窗协议

为了在网页端完美支持“敏感残留（NetworkManager / 用户垃圾桶）先不选 → 运行探测到具体文件后弹窗让用户选择 `[1 保留 / 2 清空 / 3 停止]`”，采用 **PTY + 可选结构化事件协议**：

1. Web 后端启动 `release_build.sh` 时，使用 `pty.openpty()` 分配伪终端，并注入环境变量 `ROOTFS_KIT_WEB_EVENTS=1`。
2. `release_build.sh` 仅在 `ROOTFS_KIT_WEB_EVENTS=1` 时输出单行机器可读标记（CLI 直接运行时不输出，零影响）：
   - 阶段变更：`@@RK_EVENT@@{"type":"stage","stage":"pack_rootfs"}`
   - 交互弹窗：`@@RK_EVENT@@{"type":"prompt","kind":"nm","title":"...","detail":"...","options":[{"value":"1","label":"保留配置，继续打包"},{"value":"2","label":"清空配置文件，继续打包"},{"value":"3","label":"停止打包，手动处理"}]}`
   - 归档完成：`@@RK_EVENT@@{"type":"archive","dir":"/path/to/archive"}`
3. 后端读取 PTY 输出流时：
   - 提取 `@@RK_EVENT@@...` JSON 载荷并过滤出显示流，避免终端出现杂乱协议文本；
   - 收到 `stage` 事件时更新任务阶段进度条并通过 SSE 推送；
   - 收到 `prompt` 事件时将任务状态切为 `waiting_input`，缓存当前 `pending_prompt` 并通过 SSE 推送给前端弹出决策模态框；
   - 操作者在网页点击选项后，前端调用 `POST /api/jobs/<id>/respond`，后端校验合法选项后向 PTY master fd 写入 `<value>\n`，并清除 `pending_prompt` 恢复 `running` 状态。

### 3.3 并发控制与安全中止

- **锁探测**：`web/inspector.py` 扫描 `/tmp/rootfs_kit_locks/{sdk,board,repo}_*.lock`，通过 `fcntl.flock(LOCK_EX | LOCK_NB)` 无副作用探测是否仍被活跃进程持有，并读取其中的 `PID/USER/PROFILE/BOARD_HOST/STAGE/STARTED_AT` 元数据，实时呈现在仪表盘。
- **多任务并发**：Web 后端允许同时运行多个任务（例如同时打包两个不同 SDK 副本连接两块不同开发板）；若存在 SDK、板子或数据仓冲突，由 `release_build.sh` 底层 `lib_lock.sh` 原子拦截并明确展示占用者。
- **安全中止**：每个构建任务以独立进程组（`os.setsid`）启动。网页点击“中止任务”时，向整个进程组发送 `SIGTERM`（触发 `release_build.sh` 的 `cleanup` 钩子卸载板端绑定挂载、清理临时工作区并释放锁），若 8 秒内未退出则升级 `SIGKILL`（此时 `lib_lock.sh` 的 `PR_SET_PDEATHSIG` 锁守护进程立即被内核回收，确保零死锁）。

### 3.4 大文件断点下载

- `GET /api/archives/download?profile=<name>&release=<stamp>&file=<filename>`
- 严格校验 `profile`、`release`、`file` 不含 `..` 或路径分隔符，且最终 `realpath` 必须位于对应 Profile 的 `RELEASE_OUT_DIR` 内。
- 完整支持 HTTP `Range: bytes=start-end`（`206 Partial Content` / `Accept-Ranges: bytes`），以 1MB 分块流式写出，5GB+ `update.img` 占用极低内存，浏览器和 `curl -C -` 均可高速断点续传。

### 3.5 在线配置编辑安全防线

- 仅允许编辑白名单文件：
  1. `profiles/*.local.conf`（允许新建 `.local.conf`，禁止覆盖模板 `sdk-profile.conf.example`）；
  2. 已配置 Profile 对应数据仓根目录的 `ko_sync.conf`。
- 保存流程：
  1. 强制将 `\r\n` 规范化为纯 Unix `LF`；
  2. 写入临时文件并执行 `bash -n` 语法检查（对 `profiles/*.local.conf` 和包含 `KO_SYNC_MAP=` 的 `ko_sync.conf`）；
  3. 自动将旧文件备份为 `<file>.bak.<timestamp>`（已由 `.gitignore` 忽略）；
  4. 原子替换并保持属主为 `SDK_USER`（避免产生 root 属主文件）；
  5. 写入审计日志。

---

## 4. REST API 与 SSE 接口清单

| 路径 | 方法 | 权限 | 说明 |
|------|------|------|------|
| `/api/auth/login` | POST | 公开 | 用户名密码登录，下发 Session Cookie |
| `/api/auth/logout` | POST | 已登录 | 销毁当前会话 |
| `/api/auth/me` | GET | 已登录 | 获取当前登录用户信息、角色、绑定 Git 身份与是否待改密 |
| `/api/auth/change-password` | POST | 已登录 | 首次登录强制改密或日常自助修改登录密码 |
| `/api/auth/preferences` | GET / PUT | 已登录 | 读取或保存绑定在个人账号下的默认板子、构建勾选与 Git 身份 |
| `/api/dashboard` | GET | 已登录 | 活跃资源锁、磁盘空间、运行中任务摘要、可见 Profile 列表概览 |
| `/api/profiles` | GET / POST | 已登录 | 列出可见 Profile / 可视化新建公开或私有 Profile |
| `/api/profiles/<id>` | DELETE | 创建者/admin | 备份后删除自有或公开 Profile |
| `/api/repo-references` | GET | 已登录 | 探测目标 `ROOTFS_REPO` 路径是否已被其他账号或 Profile 引用 |
| `/api/profiles/<id>/detail` | GET | 已登录 | Profile 完整解析结果、SDK/数据仓 Git 当前分支与 `--local` 作者信息 |
| `/api/profiles/<id>/branches` | GET | 已登录 | SDK Kernel 与 ROOTFS 仓库分支清单（含 `origin/*` 跟踪/存在标记与脏状态） |
| `/api/profiles/<id>/checkout` | POST | 已登录 | 安全切换 SDK Kernel 或 ROOTFS 分支（支持 `origin/*`、LFS 自动跳过 smudge） |
| `/api/profiles/<id>/git-fetch` | POST | 已登录 | 拉取远端 `origin` 最新分支与引用（支持免密或一次性 HTTPS 凭据） |
| `/api/profiles/<id>/git-create-branch` | POST | 已登录 | 基于指定起点创建并切换到新分支（持有 `sdk`/`repo` 锁） |
| `/api/profiles/<id>/git-log` | GET | 已登录 | 获取数据仓/内核仓库最近提交历史（用于 `--from-git` 历史版本回溯） |
| `/api/profiles/<id>/git-commit-diff` | GET | 已登录 | 查看指定提交的文件增删改清单与统计 |
| `/api/profiles/<id>/base-conf` | PUT | 创建者/admin | 可视化更换数据仓 `base.conf` 底座配置（自动备份旧文件） |
| `/api/profiles/<id>/ko-preview` | GET | 已登录 | 调用 `lib_ko.sh` 实时展开当前分支生效的 `.ko` 规则与文件存在状态 |
| `/api/profiles/<id>/test-board` | POST | 已登录 | 测试板子 SSH 连通性，返回 hostname、kernel 版本与磁盘余量 |
| `/api/jobs` | GET / POST | 已登录 | 获取任务列表 / 创建并启动新的构建或预检任务（支持 `--git-ref` 指定历史提交） |
| `/api/jobs/<id>` | GET | 已登录 | 获取单个任务状态、阶段进度、差异摘要、待确认弹窗与当前累计日志 |
| `/api/jobs/<id>/stream` | GET | 已登录 | SSE 实时流（推送增量 ANSI 日志、阶段变化、差异摘要、弹窗事件与结束状态） |
| `/api/jobs/<id>/respond` | POST | 已登录 | 提交运行中交互弹窗决策（如 NM/垃圾桶 `[1/2/3]`） |
| `/api/jobs/<id>/cancel` | POST | 已登录 | 安全中止运行中的任务（操作者本人或管理员） |
| `/api/jobs/<id>/log` | GET | 已登录 | 下载纯文本构建日志 |
| `/api/archives` | GET / DELETE | 读:已登录 / 删:创建者或admin | 扫描或安全删除历史发布归档与旧备份（自动修复 `latest` 软链） |
| `/api/fs/browse` | GET | 已登录 | 只读浏览构建机目录/文件（含 `SDK`/`ROOTFS 仓`/`Git` 智能识别标签） |
| `/api/archives/download` | GET | 已登录 | 支持 HTTP Range 断点续传的归档文件流式下载 |
| `/api/configs` | GET | 已登录 | 列出可查看/编辑的本地 Profile 与 `ko_sync.conf` 文件列表 |
| `/api/configs/file` | GET / PUT | 读:已登录 / 写:admin | 读取或保存配置文件（`bash -n` 校验 + `.bak` 自动备份） |
| `/api/users` | GET / POST / DELETE | admin | 团队账号列表、新增/更新用户、重置密码、删除用户 |
| `/api/audit` | GET | 已登录 | 操作审计日志（admin 查看全部，operator 查看本人） |

---

## 5. 目录结构与部署方式

```text
rootfs-kit/
├── scripts/
│   ├── release_build.sh          # 增加可选 ROOTFS_KIT_WEB_EVENTS=1 结构化事件标记
│   └── web_start.sh              # 一键启动 Web 服务与 CLI 账号管理入口
├── templates/
│   └── rootfs-kit-web.service.example  # systemd 开机自启服务模板（脱敏）
└── web/
    ├── __init__.py
    ├── auth.py                   # 鉴权、PBKDF2 密码哈希、会话与审计
    ├── inspector.py              # Profile/锁/磁盘/Git分支/KO预览/归档/配置读写
    ├── runner.py                 # 多任务 PTY 调度、结构化弹窗桥接、SSE 广播
    ├── server.py                 # 多线程 HTTP 服务与 REST/SSE/Range 路由
    ├── static/
    │   ├── index.html
    │   ├── styles.css
    │   └── app.js
    ├── users.local.json          # [gitignored] 团队账号表 (0600)
    └── data.local/               # [gitignored] 任务历史、日志与审计记录
```

### 快速启用步骤

1. 初始化首个管理员账号（无需 root）：
   ```bash
   ./scripts/web_start.sh --init-admin
   ```
2. 启动局域网 Web 服务（需要 `sudo -E` 以便底层执行挂载与打包）：
   ```bash
   sudo -E ./scripts/web_start.sh --port 8088
   ```
3. 局域网内浏览器访问 `http://<构建机IP>:8088`。
4. 如需开机自启，复制 `templates/rootfs-kit-web.service.example` 至 `/etc/systemd/system/rootfs-kit-web.service` 修改路径后 `systemctl enable --now rootfs-kit-web`。

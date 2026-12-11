# rootfs-kit

独立于任何单一芯片 SDK 与客户根文件系统数据仓的 **嵌入式 Linux 根文件系统差异化管理与发布打包工具集**，用独立 Git 仓库维护所有脚本、模板与架构文档。

---

## 核心设计：三层解耦架构

1. **工具仓（本仓库 `rootfs-kit`）**
   - 只存放通用脚本（`scripts/`）、通用忽略清单与配置模板（`templates/`、`profiles/*.conf.example`）以及架构设计文档（`docs/`）。
   - **不硬绑定任何 SDK 路径、不存放大体积镜像或客户业务文件**。
2. **SDK Profile（`profiles/*.local.conf`）**
   - 从 `profiles/sdk-profile.conf.example` 复制一份本地配置（文件名匹配 `*.local.conf`，已被 `.gitignore` 忽略）。
   - 仅在 Profile 中声明某个具体 SDK 的路径、`SDK_USER`、编译命令（`./build.sh ...`）与 `KO_SYNC_MAP`（驱动同步映射）；留空 `SDK_DIR=""` 即切换为**无 SDK 独立模式**。
3. **根文件系统数据仓（例如 `RK3588_rootfs` / `RK3568_rootfs`）**
   - 仅保存该客户/分支的 `base.conf`（底座指针）、`exclude.list`（可选覆盖）、`overlay/` 差异文件与 `meta/` 权限/符号链接/删除元数据。
   - 通过 `-r /path/to/rootfs_repo` 或环境变量 `ROOTFS_REPO` 传入工具仓脚本即可联动。

---

## 目录结构

```text
rootfs-kit/
├── .gitattributes
├── .gitignore
├── README.md
├── profiles/
│   └── sdk-profile.conf.example      # 多 SDK Profile 模板（复制为 *.local.conf 使用）
├── templates/
│   ├── base.conf.example             # 数据仓底座配置模板
│   ├── exclude.list                  # 默认差异排除清单
│   ├── rootfs-repo.gitattributes     # 数据仓推荐 Git LFS + LF 属性模板
│   └── rootfs-kit-web.service.example # 局域网 Web 管理端 systemd 服务模板
├── scripts/
│   ├── rootfs_tool.py                # 差异提取 (extract)、还原 (apply)、校验 (verify/compare) 核心引擎
│   ├── lib_ui.sh                     # 命令行图形化面板、进度条、状态徽章与耗时表渲染库
│   ├── lib_ko.sh                     # 按 Git 分支自动匹配与展开 .ko 内核模块规则库
│   ├── lib_lock.sh                   # SDK / 开发板 IP / 数据仓三把内核 flock 并发锁库
│   ├── lib_ssh.sh                    # 免密优先 + 密码自适应认证与 SSH ControlMaster 单连接复用库
│   ├── extract_diff.sh               # 提取板端/镜像与底座的差异到指定数据仓 (-r)
│   ├── pack_rootfs.sh                # 还原或从目录直写 ext4 镜像（默认 mke2fs -d，保留 --legacy-ext4）
│   ├── verify_rootfs.sh              # 根文件系统权限与敏感残留体检
│   ├── release_build.sh              # 统一编排：三锁防串 + 板端同步 + .ko 同步 + /etc/buildinfo + SDK 打包 + 发布归档
│   ├── release_wizard.sh             # 交互式发布向导（实时展示 SDK 锁状态、引导选板子/填版本说明/确认执行）
│   └── web_start.sh                  # 局域网 Web 管理端启动与账号管理入口
├── web/                              # 零依赖 Python 3 标准库 + 原生离线单页 Web 控制台
│   ├── auth.py                       # 多用户 PBKDF2 鉴权、会话与操作审计
│   ├── inspector.py                  # Profile/锁/磁盘/Git分支/KO预览/归档/配置读写
│   ├── runner.py                     # 多任务 PTY 调度、运行中交互弹窗桥接与 SSE 广播
│   ├── server.py                     # HTTP/1.1 + SSE + Range 大文件断点下载服务
│   └── static/                       # 离线单页前端 (index.html / styles.css / app.js)
└── docs/
    ├── 命令速查手册.md
    ├── 多SDK并发与交互式发布工作流设计方案.md
    ├── Web可视化管理端设计方案.md
    └── Git 增量管理嵌入式 Linux 根文件系统/
```

---

## 快速上手

> 完整常用命令与全部命令行参数说明请直接查阅 [docs/命令速查手册.md](docs/命令速查手册.md)。

### 1. 纯工具用法：从数据仓提取差异 / 打包镜像

```bash
# 提取镜像差异到指定数据仓（无需把脚本放进数据仓）
sudo ./scripts/extract_diff.sh -r /path/to/RK3588_rootfs -b /path/to/base.7z -f -v /path/to/board.img

# 按数据仓当前分支重构 rootfs.ext4
sudo ./scripts/pack_rootfs.sh -r /path/to/RK3588_rootfs -o /tmp/rootfs.ext4

# 对已展开目录直接高速打包 ext4（不依赖任何数据仓）
sudo ./scripts/pack_rootfs.sh --from-dir /path/to/rootfs_dir -o /tmp/rootfs.ext4
```

### 2. 无 SDK 独立模式（只从板端或镜像产出 `rootfs.ext4`）

```bash
# 只读预检
./scripts/release_build.sh --dry-run --board-img /path/to/rootfs.ext4 --no-extract -o /tmp/test_rootfs.ext4

# 直连开发板拉取并打包（不回写 Git，不调用 SDK；-m 为必选版本说明，将追加写入 /etc/buildinfo）
sudo -E ./scripts/release_build.sh --board root@192.168.x.x --no-extract -o /tmp/board_rootfs.ext4 -m "sync: standalone test"
```

> 说明：正式执行 `release_build.sh` 时必须显式提供版本说明（`-m/--msg`、`--msg-file` 或终端交互输入）以追加写入 `/etc/buildinfo`；若检测到 NetworkManager 配置或用户垃圾桶非空，默认会提示用户选择保留、清空或停止（非交互模式可通过 `--nm-policy keep|clean` 与 `--trash-policy keep|clean` 指定）。

### 3. 绑定指定 SDK Profile（全流程联动）

```bash
cp profiles/sdk-profile.conf.example profiles/rk3588-5.10.160.local.conf
# 编辑填入 SDK_DIR、ROOTFS_REPO、KO_SYNC_MAP 等

# 1) 只读预检（检查 SDK 内核版本、WiFi .ko 与现网 rootfs.ext4 是否一致、板端连通性）
./scripts/release_build.sh --dry-run -p profiles/rk3588-5.10.160.local.conf --from-git --build-kernel --sync-ko

# 2) 板端改完后直连拉取 + 编译 kernel + 同步变更 .ko + 打包 update.img + 发布归档 + Git 提交推送
sudo -E ./scripts/release_build.sh \
  -p profiles/rk3588-5.10.160.local.conf \
  --board root@192.168.x.x \
  --build-kernel --sync-ko \
  --auto-push -m "sync: board updates"
```

### 4. 交互式发布向导（终端入口）

```bash
# 只读演练（无需 root，实时查看各 SDK Profile 并发锁状态）
./scripts/release_wizard.sh --dry-run

# 正式交互式发布（引导选 SDK 副本 -> 输入板子 IP/密码 -> 选编译/同步/归档 -> 填版本说明 -> 总览确认）
sudo -E ./scripts/release_wizard.sh
```

### 5. 局域网 Web 可视化控制台（团队协作入口，零第三方依赖）

```bash
# 1) 首次初始化管理员账号（无需 root；账号保存在本地 gitignored 的 web/users.local.json）
./scripts/web_start.sh --init-admin

# 2) 启动局域网 Web 服务（默认监听 0.0.0.0:8088；正式构建请用 sudo -E 启动）
sudo -E ./scripts/web_start.sh --port 8088
```

> 局域网内浏览器访问 `http://<构建机IP>:8088` 即可登录使用：支持多用户权限与各自 Git 提交身份绑定、实时并发锁/磁盘监控、SDK Kernel 与数据仓分支查看切换、`.ko` 规则实时预览、SSE 彩色日志流、敏感残留（NM/垃圾桶）运行中网页弹窗决策、5GB+ `update.img` 断点续传下载以及在线配置编辑。开机自启可参考 [templates/rootfs-kit-web.service.example](templates/rootfs-kit-web.service.example) 与 [docs/Web可视化管理端设计方案.md](docs/Web可视化管理端设计方案.md)。

> 并发安全保障：同一 SDK 目录、同一块开发板 IP、同一数据仓工作目录均通过内核 `flock` 互斥拦截；不同 SDK 副本 + 不同开发板可安全并行构建，缓存按 `<sdk_hash>_<board_ip>` 隔离，全量包自动按 `<profile>/<时间戳>/` 独立归档并生成 `SHA256SUMS`。

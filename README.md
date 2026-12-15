# rootfs-kit

> 当前版本：**`v1.0.0-261215`** · 面向 RK3588 / RK3568 等嵌入式 Linux 平台的 **根文件系统 Git LFS 增量管理、离线封板打包与局域网 Web 可视化发布工具集**。

---

## 核心设计：三层解耦架构

1. **工具仓（本仓库 `rootfs-kit`）**
   - 存放通用编排脚本（`scripts/`）、零依赖局域网 Web 控制台（`web/`）、通用配置模板（`templates/`、`profiles/*.conf.example`）与文档（`docs/`）。
   - **不硬绑定任何 SDK 路径、不存放大体积镜像或内部凭据**。
2. **SDK Profile（`profiles/*.local.conf`）**
   - 从 [profiles/sdk-profile.conf.example](profiles/sdk-profile.conf.example) 复制或直接在 Web 端可视化新建（匹配 `*.local.conf`，已被 `.gitignore` 忽略）。
   - 声明具体 SDK 路径、`SDK_USER`、编译命令（`uboot` / `kernel` / `kernel_multidtb` / `firmware` / `updateimg`）、`.ko` 同步映射及归档策略；留空 `SDK_DIR=""` 即为**无 SDK 独立模式**。
3. **根文件系统数据仓（例如 `RK3588_rootfs` / `RK3568_rootfs`）**
   - 以「分支底座 `base/*.img.zst`（Git LFS）+ 增量 `overlay/` + 元数据 `meta/`（权限/属主/软链/删除清单/apt 包清单）+ `ko_sync.conf`」按分支管理。
   - **底座配置直接存于数据仓对应分支的 `base.conf` 中（不依赖外部数据库）**，团队成员拉取同一分支自动共用同一底座，天然支持任意两个 commit 间精确 `git diff` 对比与无板离线还原。

---

## 核心特性

### 1. 增量差异管理与无板离线还原
- **三种来源模式**：开发板 SSH 直拉（`--board`）、宿主机本地镜像导入（`--board-img`）、Git 离线无板还原（`--from-git`，免填版本说明）。
- **分支底座管理**：Web 端可视化查看全部分支底座状态，支持从历史提交（按需单文件拉取 Git LFS）或本地镜像一键解压、校验、zstd 压缩（`.img.zst`）并生成独立提交；内置远端 `origin/<branch>:base.conf` 复用防呆校验，防止多人重复建底座导致差异分叉。
- **向下兼容旧版整包**：对尚未建底座的历史 `.7z` / `.img` 整包分支或旧提交，`--from-git` 自动按需拉取单个 LFS 整包并完成离线还原。

### 2. 宿主机暂存区离线封板清理（不改动在线母机）
所有封板清理均在构建机独立 `STAGE_DIR` 内离线执行，严禁修改正在运行的开发板母机：
- **远程工具身份清理**：离线净化 `dpkg` 数据库与文件，清除向日葵（企业版 `awesunhost` 及个人版全变体）与 ToDesk 的本机识别码指纹、配置、日志与首启标记，保留 `/opt/firstboot/*.deb` 离线安装包与服务延迟启动补丁。
- **硬件/网络兼容保护**：清理母机 `dummy0` 固定 MAC 规则（保留首次开机随机固定脚本）及 CM256/NM372 动态 WiFi 固件软链（保留原固件与自适应脚本）。
- **敏感残留交互决策**：自动扫描 `/etc/NetworkManager/system-connections` 与用户垃圾桶，支持预设策略（保留 / 清空）或在 Web 端运行中实时弹窗列出具体文件由操作人决策。

### 3. SDK 智能探测与高速打包
- **单/多设备树互斥编译**：支持 `./build.sh kernel`（默认单设备树）与 `./build.sh kernel_multidtb`（多设备树 HWDTB）互斥切换，并自动探测当前 SDK/分支是否支持 `kernel_multidtb`。
- **WiFi `.ko` 三源自动识别**：结合 Kernel `defconfig`、`modules.order` 与板端 `rc.local` 自动识别生效无线驱动，支持一键写入分支 `ko_sync.conf` 并按 SHA-256 增量同步。
- **LOGO 分区与高速构建**：自动解析 SDK `parameter` 分区表联动勾选 `firmware`；采用 `mke2fs -d` 高速直写打包、同分区旧镜像硬链接（`ln -f`）秒级备份；归档产物统一生成 **`MD5SUMS`**（向下兼容读取历史 `SHA256SUMS`）。

### 4. 零依赖局域网 Web 控制台与公用服务器 (SMB) 发布
- **4 步构建发布向导**：`环境与分支 → 镜像来源 → 构建与说明（三栏分类） → 总览确认`；支持 VSCode 风格即时搜索分支（按最新提交时间倒序）、开发板网段前缀与账户预设。
- **多账号隔离与加密凭据**：基于纯 Python 3 标准库，支持 `admin`/`operator` 权限、首次登录强制改密、私有 Profile 与按操作人隔离归档；每个账号独立加密保存自己的 **Git HTTP (GitBlit)** 与 **公用服务器 (SMB)** 密码（本机 `0600` 密钥加密，绝不跨账号共享或回传前端），并支持首次使用可选快捷配置引导。
- **公用服务器 (SMB) 4 步发布向导**：从「发布归档」直接发布到团队共享服务器，支持粘贴 Windows UNC 路径或 GUI 浏览/新建目录、自动扫描上一级同级镜像命名替换日期作为参考、分栏编辑 `【Kernel 修改】` / `【Rootfs 修改】` 并自动附带 `【镜像校验】` MD5 生成 Windows 换行 `更新日志.txt`，后台带进度上传并校验远端文件大小。
- **体验与透明度**：5 重后台任务完成/失败/等待确认强提醒（提示音 + 标签页标题闪烁 + 动态变色图标 + 页面结果弹窗 + 系统桌面通知）、聚光灯新手引导、内置「打包流程与清理规则」实时查阅页及侧边栏版本号历史更新日志。

---

## 四个存储位置速查

| 概念 | 默认路径 | 作用与留存策略 |
| :--- | :--- | :--- |
| **覆盖前备份** (`pre_backup_*`) | `<归档根目录>/<操作人>/<Profile>/pre_backup_<时间戳>/` | 默认关闭；开启后在覆盖 SDK `rockdev/` 前将上次遗留的旧 `rootfs.ext4`/`update.img` 做回滚备份（同分区硬链接秒级完成）。 |
| **SDK 输出区** (`rockdev/`) | `<SDK目录>/rockdev/{rootfs.ext4, update.img}` | SDK 当前工作输出位，每次构建直接覆盖为最新一份。 |
| **发布归档** | `<Samba共享>/rootfs_releases/<操作人>/<Profile>/<时间戳>/` | 按操作人隔离的正式成品归档（含 `update.img`、`MD5SUMS`、`buildinfo_entry.txt`、`release_meta.env`、`build.log` 及 `latest` 软链）；若无 Samba 共享则回退至 `out/`。 |
| **Git 差异数据仓** (`ROOTFS_REPO`) | `<ROOTFS_REPO>`（按分支管理） | 以底座 + 增量 `overlay/` + `meta/` 持久化版本历史，支持精确 diff 与无板离线回溯。 |

---

## 目录结构

```text
rootfs-kit/
├── .gitattributes
├── .gitignore
├── AGENTS.md                           # 打包与封板清理逻辑工程协作规则
├── README.md
├── profiles/
│   └── sdk-profile.conf.example        # 多 SDK Profile 模板（复制为 *.local.conf 使用）
├── templates/
│   ├── base.conf.example               # 数据仓底座配置模板
│   ├── exclude.list                    # 默认差异排除清单
│   ├── rootfs-repo.gitattributes       # 数据仓推荐 Git LFS + LF 属性模板
│   └── rootfs-kit-web.service.example  # 局域网 Web 管理端 systemd 服务模板
├── scripts/
│   ├── rootfs_tool.py                  # 差异提取 (extract)、还原 (apply)、校验 (verify/compare) 核心引擎
│   ├── lib_ui.sh                       # 命令行图形化面板、进度条、状态徽章与耗时表渲染库
│   ├── lib_ko.sh                       # 按 Git 分支自动匹配与展开 .ko 内核模块规则库
│   ├── lib_lfs.sh                      # Git LFS 按需单文件拉取与指针校验库
│   ├── lib_lock.sh                     # SDK / 开发板 IP / 数据仓三把内核 flock 并发锁库
│   ├── lib_ssh.sh                      # 免密优先 + 密码自适应认证与 SSH ControlMaster 单连接复用库
│   ├── init_base.sh                    # 分支底座自动建立工具（拉取 LFS / 解压校验 / zstd 压缩 / 独立提交）
│   ├── extract_diff.sh                 # 提取板端/镜像与底座的差异到指定数据仓 (-r)
│   ├── pack_rootfs.sh                  # 还原或从目录直写 ext4 镜像（默认 mke2fs -d，保留 --legacy-ext4）
│   ├── verify_rootfs.sh                # 根文件系统权限与敏感残留体检
│   ├── release_build.sh                # 统一编排：并发锁 + 离线封板 + .ko 同步 + SDK 打包 + MD5 归档 + Git 推送
│   ├── release_wizard.sh               # 交互式终端发布向导
│   └── web_start.sh                    # 局域网 Web 管理端启动与账号管理入口
├── web/                                # 零依赖 Python 3 标准库 + 离线单页 Web 控制台
│   ├── auth.py                         # 多账号 PBKDF2 鉴权、会话持久化、审计日志与本机加密凭据存储
│   ├── changelog.json                  # 版本号与历代更新日志数据
│   ├── inspector.py                    # Profile / 并发锁 / 磁盘 / Git / 底座 / .ko / LOGO 分区 / 归档探测
│   ├── runner.py                       # 多任务 PTY 调度、交互弹窗桥接、SMB 后台发布与 SSE 广播
│   ├── server.py                       # HTTP/1.1 + SSE + Range 断点下载服务与流程文档接口
│   ├── smb_client.py                   # 基于 smbclient 的公用服务器浏览、历史命名参考与进度上传封装
│   └── static/                         # 离线单页前端（index.html / styles.css / app.js）
└── docs/
    ├── 命令速查手册.md
    ├── 多SDK并发与交互式发布工作流设计方案.md
    ├── Web可视化管理端设计方案.md
    └── Git 增量管理嵌入式 Linux 根文件系统/
```

---

## 环境依赖

构建机（推荐 Ubuntu 20.04+ x86_64）：
- 基础工具：`bash`、`python3`（3.8+，无需任何 pip 第三方包）、`git`、`git-lfs`、`rsync`、`e2fsprogs`（`mke2fs` / `e2fsck` / `resize2fs` / `tune2fs` / `debugfs`）、`util-linux`（`flock`）
- 压缩与远程工具：`p7zip-full`（`7z`）、`zstd`、`openssh-client`、`sshpass`（开发板密码直连按需）、`smbclient`（发布归档到公用 SMB 服务器按需）

---

## 快速上手

> 完整常用命令与全部命令行参数参考请查阅 [docs/命令速查手册.md](docs/命令速查手册.md)。

### 1. 局域网 Web 可视化控制台（推荐，团队协作入口）

```bash
# 1) 首次初始化管理员账号（账号与本地加密密钥均已被 .gitignore 忽略）
./scripts/web_start.sh --init-admin

# 2) 启动局域网 Web 服务（默认监听 0.0.0.0:8088；正式构建需 root 权限）
sudo -E ./scripts/web_start.sh --port 8088
```

局域网浏览器访问 `http://<构建机IP>:8088` 登录即可使用；配置 systemd 开机自启可参考 [templates/rootfs-kit-web.service.example](templates/rootfs-kit-web.service.example) 与 [docs/Web可视化管理端设计方案.md](docs/Web可视化管理端设计方案.md)。

### 2. 克隆根文件系统数据仓（跳过 LFS 大文件）

```bash
# 仅克隆轻量指针，避免首次拉取下载数 GB 历史镜像
GIT_LFS_SKIP_SMUDGE=1 git clone <ROOTFS_REPO_URL> <local_dir>
```

### 3. 交互式终端向导 / 命令行构建

```bash
# 复制并按需配置本地 Profile
cp profiles/sdk-profile.conf.example profiles/rk3588.local.conf

# 交互式发布向导（--dry-run 可免 root 只读预检）
sudo -E ./scripts/release_wizard.sh

# 开发板直拉 + 编 kernel + 同步 .ko + 打包 update.img + MD5 归档 + 自动推送
sudo -E ./scripts/release_build.sh \
  -p profiles/rk3588.local.conf \
  --board root@192.168.x.x \
  --build-kernel --sync-ko \
  --auto-push -m "feat: update board rootfs"

# 使用多设备树编译（与 --build-kernel 互斥）+ Git 离线还原（免填 -m）
sudo -E ./scripts/release_build.sh \
  -p profiles/rk3568.local.conf \
  --from-git --build-kernel-multidtb --sync-ko
```

### 4. 纯工具用法（不依赖 SDK）

```bash
# 提取镜像差异到指定数据仓
sudo ./scripts/extract_diff.sh -r /path/to/rootfs_repo -b /path/to/base.img.zst -f -v /path/to/board.img

# 按数据仓当前分支重构 rootfs.ext4
sudo ./scripts/pack_rootfs.sh -r /path/to/rootfs_repo -o /tmp/rootfs.ext4

# 对已展开目录直接高速打包 ext4
sudo ./scripts/pack_rootfs.sh --from-dir /path/to/rootfs_dir -o /tmp/rootfs.ext4
```

---

## 并发安全保障

- 同一 SDK 目录、同一块开发板 IP、同一数据仓工作目录均通过内核 `flock` 互斥保护，防止并发构建互相覆盖或损坏仓库；
- 不同 SDK 副本与不同开发板可安全并行构建，板端缓存按 `<sdk_hash>_<board_ip>` 隔离，发布归档按 `<操作人>/<Profile>/<时间戳>/` 独立隔离并生成 `MD5SUMS`。

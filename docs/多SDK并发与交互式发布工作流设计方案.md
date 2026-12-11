# 多 SDK 并发隔离与交互式发布工作流设计方案 (`rootfs-kit`)

> 本文档用于评审 `rootfs-kit` 下一阶段演进设计，覆盖：**多平台/多副本 SDK 配置化**、**并发锁与防串味隔离**、**免板端打包直连拉取（支持密码/免密）**、**交互式发布向导** 以及 **产物防覆盖与发布归档**。确认后再进入编码实现与 P0-2 / P0-3 实机联调。

---

## 1. 设计目标与核心诉求

1. **彻底省掉板端手动导出**：平时在开发板上调试完成后，不再需要在板子上运行 `hw_export_rootfs` 生成 5GB 镜像再手动拷贝；改由构建机直接 SSH 增量拉取板端 `/`，在构建机侧完成清理、敏感项确认、差异提取、`/etc/buildinfo` 写入与全量包构建。
2. **多 SDK / 多副本可配置**：同一套 `rootfs-kit` 适配 RK3568、RK3588 等不同芯片平台、不同内核版本，以及磁盘上同一 SDK 的多个副本；各 SDK 的编译命令、板级初始化、驱动同步列表与产出路径全部通过 `profiles/*.local.conf` 配置。
3. **严格的并发控制与防串味隔离**：
   - **禁止**两路同时操作同一份 SDK 目录；
   - **禁止**两路同时连接同一块开发板 IP；
   - **禁止**两路同时写入同一个 Git 数据仓工作目录；
   - **允许**在不同 SDK（或同一 SDK 的不同目录副本）+ 不同开发板之间同时并行构建，且缓存、挂载点、临时目录与产物互不干扰。
4. **引导式交互向导 + CLI 双模并存**：日常发布通过交互式向导逐步选择配置、确认板子、填写版本信息并预览执行清单；同时保留纯命令行参数模式，方便自动化脚本与复现。
5. **产物防覆盖与可追溯归档**：每次构建生成的 `update.img`（及可选 `rootfs.ext4`）自动带时间戳与 `SHA256SUMS` 归档，防止被后续构建覆盖。

---

## 2. 通俗解析：为什么“多 SDK 副本 + Git 数据仓”需要隔离？

先看一个真实并发场景——假设构建机上放了两份 RK3588 SDK 副本，分别给项目 A 和项目 B 同时打包：

```text
终端 1（项目 A，板子 192.168.x.51）         终端 2（项目 B，板子 192.168.x.52）
  ├─ SDK 副本 1: /path/to/RK3588_SDK_A       ├─ SDK 副本 2: /path/to/RK3588_SDK_B
  └─ 需要写入 Git 数据仓的 project-A 分支     └─ 需要写入 Git 数据仓的 project-B 分支
```

**如果不做隔离会发生什么？**
如果两份 Profile 的 `ROOTFS_REPO` 都指向磁盘上的**同一个目录** `/path/to/RK3588_rootfs`：
- 终端 1 把 `/path/to/RK3588_rootfs` 切到 `project-A` 分支，正在把板子 A 的差异写入 `overlay/`；
- 此时终端 2 同时操作同一个目录，把它切到 `project-B` 分支并清空重写 `overlay/`；
- 结果：**项目 A 和项目 B 的文件、Git 提交直接互相覆盖串味**！

**三种合法对应方式（工具全部支持）：**

| 方式 | 磁盘目录形态 | 能否并发提差异/提交 | 优缺点与适用场景 |
| :--- | :--- | :--- | :--- |
| **方式 A：独立克隆目录** | `RK3588_rootfs_A/` 与 `RK3588_rootfs_B/` | **可以并发** | 最直观，零心智负担；缺点是如果拉取 LFS 大文件会多占一份空间（底座可放统一目录 `/path/to/bases/` 共享） |
| **方式 B：`git worktree` 共享主仓（推荐）** | 主仓 `RK3588_rootfs/` 下派生独立工作树 `wt_clientA/`、`wt_clientB/` | **可以并发** | 底层只存一份 `.git` 历史与 LFS 缓存，但每个客户分支有独立目录，两个 SDK 副本可以**同时提差异、同时 commit、绝对不串分支** |
| **方式 C：共用同一个目录** | 两份 Profile 指向同一个 `RK3588_rootfs/` | **自动排队拦截** | 不适合并发；工具会通过数据仓 `flock` 拦截第二路，直接报错提示“数据仓正被另一路占用”，避免串味 |

> 结论：只要“**1 个并发 SDK 副本 ↔ 1 个独立的数据仓工作目录（独立克隆或 `git worktree`）**”，就能彻底并发不串；即便不小心配置成共用同一个目录，锁机制也会在执行前直接拦住，绝不会默默把数据写乱。

---

## 3. 并发锁与全链路防串味隔离设计

### 3.1 三把内核级 `flock` 互斥锁

统一封装为公共锁库 `scripts/lib_lock.sh`，锁目录默认 `/tmp/rootfs_kit_locks`（目录权限 `1777`，锁文件权限 `0644`，确保 `sudo` 进程持锁、普通用户向导进程也能只读查看占用详情）：

| 锁维度 | 锁文件命名规则 | 加锁时机与作用域 | 冲突处理 |
| :--- | :--- | :--- | :--- |
| **SDK 锁** | `sdk_<sha256(realpath(SDK_DIR))[0:16]>.lock` | 配置了 `SDK_DIR` 时全程持有（规范化 `realpath`，防止软链接绕过） | `flock -n` 立即失败，打印占用者 `PID / 用户 / Profile / 板子 / 开始时间` |
| **开发板锁** | `board_<board_ip_sanitized>.lock` | `--board` 模式下全程持有（**严格禁止两路同时连同一块板子**） | `flock -n` 立即失败，打印当前正在拉取该板子的任务信息 |
| **数据仓锁** | `repo_<sha256(realpath(REPO_DIR))[0:16]>.lock` | 需要读写 `REPO_DIR`（`--from-git`、差异提取、`--auto-commit`）时全程持有 | `flock -n` 立即失败，提示切换独立 worktree 或等待前序任务结束 |

**锁元信息内容示例**（持锁成功后写入锁文件）：

```ini
PID=28412
USER=builder
PROFILE=rk3588-5.10-prod
SDK_DIR=/path/to/rk3588-sdk
REPO_DIR=/path/to/RK3588_rootfs
BOARD_HOST=root@192.168.x.51
STARTED_AT=2026-12-11T14:30:00+08:00
STAGE=rsync_board
```

**为何选择内核 `flock` 而不是手动建 `.pid` 文件？**
`flock` 绑定在打开的文件描述符上——即便任务被 `Ctrl+C`、`kill -9` 或 SSH 断网异常终止，Linux 内核会立刻自动释放锁，**绝对不会残留“假死锁”需要人工删文件**。

### 3.2 四类运行期资源目录全隔离

| 资源 | 现存隐患 | 改造后隔离规则 |
| :--- | :--- | :--- |
| **单次运行暂存目录 (`WORK_RUN`)** | 已隔离，但命名不含 Profile | `${WORK_BASE}/run.<profile_safe>.<pid>.XXXXXX`，退出 `trap` 自动卸载并清理 |
| **板端增量缓存 (`BOARD_CACHE`)** | 原为 `board_cache_${PROFILE_NAME}`，换板子或同 Profile 名会串缓存 | `${WORK_BASE}/board_cache_<sdk_hash8>_<board_ip_safe>`（无 SDK 时用 `standalone`），既保留二次增量极速优势，又绝不跨板子/跨副本串味 |
| **板端 `mount --bind` 挂载点** | 原为固定 `/tmp/rootfs_kit_board_root` | `${BOARD_DEFAULT_ROOT}.<host_pid>`（如 `/tmp/rootfs_kit_board_root.28412`），配合开发板锁实现双重防护 |
| **SSH 长连接 Socket** | 尚未启用连接复用 | `${WORK_RUN}/ssh_ctl_%C`（单次运行私有，退出自动 `ssh -O exit` 关闭） |

---

## 4. 多 SDK Profile 扩展规范（适配 RK3568 / RK3588 / 多副本）

在完全向后兼容既有 `profiles/*.local.conf` 的基础上，扩展以下可选配置字段：

```bash
# === 身份与展示 ===
PROFILE_NAME="rk3588-5.10-prod"
PROFILE_DESC="RK3588 Linux 5.10 主线（Ubuntu 20.04）"
CHIP_FAMILY="rk3588"                      # rk3588 / rk3568 / custom

# === 路径与分支强校验（防选错副本/串分支）===
SDK_DIR="/path/to/rk3588-sdk"
SDK_USER="builder"
SDK_ROOTFS_OUT="${SDK_DIR}/rockdev/rootfs.ext4"
SDK_UPDATE_IMG_PATH="${SDK_DIR}/rockdev/update.img"
SDK_KERNEL_GIT_DIR="${SDK_DIR}/kernel"
SDK_EXPECTED_KERNEL_BRANCH=""             # 非空时校验 kernel 当前分支，不符则阻断

ROOTFS_REPO="/path/to/RK3588_rootfs"
ROOTFS_EXPECTED_BRANCH=""                 # 非空时校验数据仓当前分支，不符则阻断

# === 可配置构建流水线命令（任一项留空即跳过该阶段）===
SDK_PRE_BUILD_CMD=""                      # 可选：如切换 BoardConfig 或导出特定环境变量
SDK_BUILD_UBOOT_CMD="./build.sh uboot"
SDK_BUILD_KERNEL_CMD="./build.sh kernel"
SDK_BUILD_FIRMWARE_CMD="./build.sh firmware"
SDK_BUILD_UPDATEIMG_CMD="./build.sh updateimg"
SDK_POST_UPDATEIMG_CMD=""                 # 可选：全量包生成后的自定义后置命令

# === 内核模块同步映射（支持 0..N 项；单文件 / 目标目录 / 通配符 / {KVER} 占位符）===
# 支持三种写法：
#   1) 单文件精确映射: "kernel/.../brcmutil.ko:/root/brcmutil.ko"
#   2) 目录目标(以 / 结尾): "kernel/.../8852bs.ko:/vendor/lib/modules/"
#   3) 通配符批量映射: "kernel/drivers/net/wireless/aic8800/*.ko:/lib/modules/{KVER}/extra/"
KO_SYNC_MAP=(
    "kernel/drivers/net/wireless/broadcom/brcm80211/brcmutil/brcmutil.ko:/root/brcmutil.ko"
    "kernel/drivers/net/wireless/broadcom/brcm80211/brcmfmac/brcmfmac.ko:/root/brcmfmac.ko"
)
KO_SYNC_STRICT=0                          # 1=源 .ko 缺失时中断报错，0=告警跳过

# === 板端默认参数、发布归档与提示阈值 ===
DEFAULT_BOARD=""                          # 可选：如 "root@192.168.x.51"，向导回车即用
BOARD_SANITIZE_MODE="hw_export_rootfs"
RELEASE_OUT_DIR="/path/to/rootfs_releases"
ARCHIVE_UPDATE_IMG=1                      # 1=自动归档 update.img + SHA256SUMS + build.log，0=关闭
ARCHIVE_ROOTFS_IMG=0                      # 1=同时归档 rootfs.ext4，0=仅归档 update.img
ARCHIVE_WARN_COUNT=5                      # 仅提示不自动删：归档数量超过此值给出清理提醒
ARCHIVE_WARN_FREE_GB=50                   # 仅提示不自动删：归档盘剩余空间低于此值给出提醒
LFS_AUTO_THRESHOLD_MB=2                   # overlay 内 >= 此体积的未追踪文件自动纳入 Git LFS
```

**不同平台适配示例（RK3568 vs RK3588）**：
- **RK3588 Linux 5.10**：`SDK_ROOTFS_OUT="${SDK_DIR}/rockdev/rootfs.ext4"`，命令为 `./build.sh kernel` / `firmware` / `updateimg`，配置 Broadcom WiFi `.ko` 映射。
- **RK3568（例如 Linux 4.19 / 5.10）**：若某版 SDK 使用 `./mkfirmware.sh` 或先需执行 `./build.sh BoardConfig-rk3568-xxx.mk`，且 `rootfs` 放在 `ubuntu_rootfs/rootfs.img`，只需在 `profiles/rk3568-xxx.local.conf` 中修改对应变量即可，**无需改动任何公共脚本**。

---

## 5. 板端直连认证与免板端打包设计

封装公共连接模块 `scripts/lib_ssh.sh`，同时支持**公钥免密**与**交互输入密码**：

1. **连接探测顺序**：
   - 用户输入目标板 IP（默认账号 `root`，支持 `user@ip` 或 `user@ip:port`）；
   - 先用 `ssh -o BatchMode=yes -o ConnectTimeout=5` 静默测试免密登录；
   - 若免密失败，交互隐藏提示输入密码（`read -r -s`），写入 `${WORK_RUN}/ssh.pass`（`chmod 0600`），通过 `sshpass -f` 认证（**绝不在命令行使用 `sshpass -p`，防止 `ps` 泄露密码**）。
2. **SSH `ControlMaster` 单连接复用**：
   - 认证成功后建立一条持久控制连接（`ControlMaster=yes`, `ControlPersist=10m`, `ControlPath=${WORK_RUN}/ssh_ctl_%C`）；
   - 后续 `uname -a`、`/etc/os-release` 确认、`mount --bind`、`rsync -aHAXx --numeric-ids --delete`、`umount` 全部复用同一通道，只需输一次密码且显著减少握手耗时；
   - 退出 `trap` 自动执行 `ssh -O exit` 并粉碎删除 `ssh.pass`。
3. **防连错板子确认**：
   - 连通后立刻打印板端 `hostname`、内核 `uname -r`、系统版本 `PRETTY_NAME` 与磁盘占用，由用户肉眼确认无误再开始拉取。
4. **构建机侧清理与差异提取**：
   - 增量 `rsync` 到隔离的 `BOARD_CACHE` 后再同步到 `STAGE_DIR`，只在 `STAGE_DIR` 上执行清理（`/etc/firstboot_done`、`/etc/.rootfs_resized`、`/etc/todesk/reg.conf`、`/var/log/*.gz`、`journal`、`apt` 缓存、`snapd` 缓存等），**全程不改动运行中开发板的任何文件**。

---

## 6. 交互式发布向导流程 (`scripts/release_wizard.sh`)

向导本身不重复实现核心逻辑，而是负责**交互引导 + 实时锁状态展示 + 分支核对/切换 + 身份确认 + 参数组装 + 最终确认**，确认后调用 `scripts/release_build.sh` 执行（CLI 与向导共用同一套内核）。

```mermaid
flowchart TD
    A["启动向导: sudo -E ./scripts/release_wizard.sh"] --> B["Step 1: 扫描 profiles/*.local.conf<br/>实时显示各 SDK 锁状态，选定后列出 SDK Kernel 与数据仓分支供确认或切换"]
    B --> C{"所选 SDK 是否空闲?"}
    C -- "被占用" --> B
    C -- "空闲" --> D["Step 2: 选择来源模式<br/>1) 直连开发板 IP (推荐)<br/>2) 本地已有镜像<br/>3) Git 数据仓分支"]
    D --> E["检查板子 IP 锁 & 建立 SSH 复用连接<br/>(先免密，不通再隐藏输入密码)"]
    E --> F["回显板端主机名 / 内核 / 系统版本<br/>用户确认未连错板子"]
    F --> G["Step 3: 选择编译与同步项<br/>uboot(默认Y)/kernel(默认Y)/.ko(无规则提醒)/默认差异提取+Git身份确认/敏感项策略(支持先不选)/备份归档"]
    G --> H["Step 4: 必填本次版本说明<br/>(多行输入，单独一行 . 结束)"]
    H --> I["Step 5: 打印完整执行清单<br/>(SDK路径/分支/板子IP/Git身份/敏感项策略/输出路径/版本说明)"]
    I --> J{"用户最终确认 [y/N]?"}
    J -- "N" --> K["安全退出，未改动任何文件"]
    J -- "Y" --> L["调用 release_build.sh 正式上锁执行<br/>(拉取 -> 清理 -> 按预设或现场确认敏感项 -> /etc/buildinfo -> 提差异 -> 打包 -> 提交 -> 归档)"]
```

**向导体验细节（v1.2）**：
- **Step 1 实时看板与分支选择**：列出每个 Profile 的名称、描述、SDK 目录、关联数据仓分支及实时锁状态；选定 Profile 后，自动列出 **SDK Kernel 仓库**与**根文件系统数据仓**的当前分支及可用分支清单，允许用户保持当前分支或现场安全切换（切数据仓分支自动带 `GIT_LFS_SKIP_SMUDGE=1`，工作区脏时拒绝切换防丢改动）。
- **Step 3 默认项与多人共享防误用**：
  - U-Boot 与 Kernel 编译默认 `[Y/n]`（回车即重编）；
  - 按切换后的最新分支匹配 `.ko` 规则；**无规则时明确告警提示**，用户需显式确认“本平台/分支无外置 `.ko`”或退出去补配；
  - 默认启用【差异提取 + 自动 Git 提交】；提交前**显式展示将使用的 `user.name <user.email>` 及其配置来源**供确认，并支持**仅本次临时覆盖作者身份**（通过 `git -c` 传递，不改动共享构建机的全局或仓库配置，防多人共用机器串身份）；
  - **敏感残留前置选择**：在 Step 3 提前询问 NetworkManager 网络配置与用户垃圾桶策略（`1 保留 / 2 清空 / 3 先不选`）；选 `1/2` 则构建中全程免人工值守，选 `3 先不选` 则延后到拉取完成后若探测到实际文件再弹窗展示清单由用户选择。
- **防误操作底线**：Step 5 总览确认前，不会对镜像产物或 Git 提交做任何写入（除用户主动确认的分支切换外）。

---

## 7. 产物防覆盖与发布归档设计

### 7.1 归档目录结构

每次通过 `release_build.sh` 生成产物且 `ARCHIVE_UPDATE_IMG=1` 时，自动在 `${RELEASE_OUT_DIR}/${PROFILE_NAME}/${TIMESTAMP}/` 下建立不可变归档目录（可直接映射到局域网共享目录方便烧录取用）：

```text
/path/to/rootfs_releases/
└── rk3588-5.10-prod/
    ├── latest -> 20261211_143500/          # 指向最新一次成功归档的软链接
    └── 20261211_143500/
        ├── update.img                      # 独立副本 (cp --reflink=auto)，不随后续构建被覆盖
        ├── rootfs.ext4                     # 可选 (ARCHIVE_ROOTFS_IMG=1 时保留)
        ├── build.log                       # 本次构建全流程完整日志与分阶段耗时表
        ├── buildinfo_entry.txt             # 本次追加的版本说明原文
        ├── release_meta.env                # 构建时间/Profile/SDK分支&commit/数据仓分支&commit/板子IP
        └── SHA256SUMS                      # 本目录内镜像文件的 SHA-256 校验清单
```

> 归档空间提示（不做自动轮转删除）：归档完成及预检时统计历史归档份数、总占用空间与所在磁盘剩余空间；当份数超过 `ARCHIVE_WARN_COUNT`（默认 `5`）或剩余空间低于 `ARCHIVE_WARN_FREE_GB`（默认 `50 GB`）时发出高亮提醒，由人工决定是否清理，绝不自动删除历史发布包。

### 7.2 为什么用独立拷贝而非硬链接归档？

- 若 SDK 的 `./build.sh updateimg` 底层对已存在的 `rockdev/update.img` 执行的是原地覆盖写（`O_TRUNC`）而非先删后建，硬链接会导致历史归档被同步改写；
- 因此默认采用 `cp --reflink=auto`（ext4 下为独立拷贝、btrfs/xfs 下为瞬时 CoW 零额外空间），确保**每一份历史归档 100% 不可变**。
- 归档操作放在 `updateimg` 成功之后，并且自动切回 `SDK_USER` 属主，避免共享目录侧出现权限只读问题。

### 7.3 覆盖现网 `rockdev/` 前的首次保护（可选开关 `--backup-existing`）

- 当 `rockdev/update.img` 或 `rockdev/rootfs.ext4` 已存在且本次构建会覆盖它们时，向导可提示是否先将现网旧镜像备份到 `${RELEASE_OUT_DIR}/${PROFILE_NAME}/pre_backup_${TIMESTAMP}/`（仅需在首次接入新流程或发布大版本时开启）。

---

## 8. 实机联调后的增强设计（v1.1）

结合 RK3588 真机 P0-1 ~ P0-3 联调反馈，补充以下 5 项工程增强：

### 8.1 Git LFS 自动兜底（防大体积二进制污染普通 Git 历史）

- `templates/rootfs-repo.gitattributes` 预置 `overlay/` 常见二进制后缀（`.deb`/`.ko`/`.so`/`.so.*`/`.bin`/`.pak`/`.dat`/`.cache`/`.sqlite`/`.pma`/`.a`/`.whl`/`.ttf`/`.otf`、`overlay/boot/initrd.img-*`、`overlay/boot/vmlinuz-*`）与镜像文件规则。
- 在 `release_build.sh` 提取差异完成后、执行 `git add/commit` 前，自动调用 `ensure_overlay_lfs_rules()`：
  1. 若数据仓缺少 `.gitattributes`，自动从模板初始化；
  2. 扫描 `overlay/` 内所有 `≥ LFS_AUTO_THRESHOLD_MB`（默认 `2 MB`）的文件，通过 `git check-attr filter` 校验是否命中 `lfs`；
  3. 对未命中的无后缀大二进制（如 `chromium-bin`、`dockerd`、`containerd`），自动去重追加精确路径到 `.gitattributes`，并在 `--auto-commit` 时一并暂存提交。

### 8.2 Git 身份确认、临时覆盖与远端凭据前置预检

- 读取规则：**严格仅读取数据仓本地 `.git/config`（`git config --local`）中的 `user.name` / `user.email`，禁止回退读取 `SDK_USER` 的 `~/.gitconfig`**；读不到直接报错阻断，防止多人共用构建机误用全局身份。
- **多人共享构建机防误用**：向导展示当前将使用的 `user.name <user.email>` 及来源文件，要求用户明确确认；支持通过 `--git-author-name` / `--git-author-email` 仅在本次提交临时覆盖身份（底层使用 `git -c user.name=... -c user.email=... commit`，不污染机器共享配置）。
- 在 `--dry-run`、向导确认前，以及正式构建开启自动提交/推送时，提前检测身份与远端 `ls-remote` 连通性，有问题 **1 秒内提前阻断**。

### 8.3 全流程日志落盘 (`build.log`) 与分阶段耗时统计

- `release_build.sh` 正式运行时自动将完整标准输出/错误通过 `tee` 同步写入持久化日志文件：
  - 默认记录在 `${WORK_BASE}/logs/build_${PROFILE_SAFE}_${RUN_STAMP}.log`；
  - 若开启发布归档，额外复制到 `${RELEASE_OUT_DIR}/${PROFILE_SAFE}/${RUN_STAMP}/build.log`。
- 每个阶段自动记录起止时间戳（`backup` / `uboot` / `kernel` / `board_sync` / `ko_sync` / `extract_diff` / `pack_rootfs` / `git_commit` / `firmware` / `updateimg` / `archive`），构建结束时输出对齐的分阶段耗时统计表。

### 8.4 多平台、多 Git 分支可变 `.ko` 路径与数量适配 (`scripts/lib_ko.sh`)

- 同一份 SDK / 数据仓在不同 Git 分支上可能使用完全不同的无线芯片与 `.ko` 数量/路径。`lib_ko.sh` 采用**三层按分支解析优先级**：
  1. **最高优先级（跟随数据仓分支）**：数据仓当前分支根目录下的 `ko_sync.conf`（每行 `<源>:<目标>` 或 `NONE`，亦兼容 `KO_SYNC_MAP=(...)`），切换数据仓分支时自动切换 `.ko` 规则，无需修改 Profile；
  2. **次优先级（Profile 按分支匹配）**：`KO_SYNC_BRANCH_MAP`（格式 `"<分支模式> => <源>:<目标 | NONE>"`，支持 `kernel:<glob>`、`repo:<glob>` 或无前缀默认匹配 SDK Kernel 分支；命中 `NONE` 则显式跳过）；
  3. **兜底优先级**：Profile 默认 `KO_SYNC_MAP`（未命中任何分支规则时回退，完全兼容旧配置）。
- 单条规则同时支持：单文件映射、目录目标（`/` 结尾）、源目录/通配符（`*.ko`、`**/*.ko`）、`{KVER}` 内核版本占位符，以及 `KO_SYNC_STRICT=0|1` 控制缺失告警或阻断。

### 8.5 命令行图形化交互界面 (`scripts/lib_ui.sh`)

- 抽离通用终端 UI 库 `scripts/lib_ui.sh`，使用 Unicode 框线（`╭─╮│╰─╯`）、ANSI 色彩分级、步骤进度条（`[■ ■ □ □ □]`）、状态徽章（绿 `[● 空闲]` / 红 `[🔒 占用中]` / 黄 `[⚠ 警告]`）与对齐汇总卡片重构 `release_wizard.sh` 及 `release_build.sh` 关键摘要。
- 当输出重定向到非 TTY 或设置 `NO_COLOR=1` 时自动降级为纯文本无转义码，确保 `build.log` 与 CI 日志干净可读。

---

## 9. 模块划分与分阶段实施计划

新增/改造文件清单（全部保持纯 Unix LF，仍归属 `rootfs-kit` 工具仓）：

| 文件 | 职责 | 变更类型 |
| :--- | :--- | :--- |
| `scripts/lib_ui.sh` | 命令行图形化面板、进度条、状态徽章与分阶段耗时表渲染库 | 新增 |
| `scripts/lib_lock.sh` | 三把内核 `flock` 锁获取/释放/状态查询工具库 | 已落地 |
| `scripts/lib_ssh.sh` | 免密+密码自适应认证、SSH `ControlMaster` 复用与临时凭据销毁 | 已落地 |
| `scripts/release_wizard.sh` | 命令行图形化交互向导（选 Profile、板子、动作、版本信息、总览确认） | 升级 |
| `scripts/release_build.sh` | 接入自动 LFS 兜底、Git 预检、多模式 `.ko` 同步、日志落盘、耗时表与归档提示 | 升级 |
| `templates/rootfs-repo.gitattributes` | 补齐 `overlay/` 常见二进制与内核模块 Git LFS 规则模板 | 升级 |
| `profiles/sdk-profile.conf.example` | 补充 `.ko` 通配符、`KO_SYNC_STRICT`、归档提示阈值与 LFS 阈值说明 | 升级 |

**建议分阶段实施顺序**：

1. **阶段 1（并发防串底座）**：实现 `scripts/lib_lock.sh` 并接入 `release_build.sh`（SDK 锁 + 开发板 IP 锁 + 数据仓锁 + 缓存/挂载点隔离），通过双终端并发冒烟测试验证“同 SDK/同板子被拦、不同副本可并行”。
2. **阶段 2（板端认证与 Profile 增强）**：实现 `scripts/lib_ssh.sh`（免密 + `sshpass -f` + `ControlMaster`），补齐 `release_build.sh` 的新 Profile 字段、分支强校验与发布归档（`SHA256SUMS` + `release_meta.env`）。
3. **阶段 3（交互式向导）**：实现 `scripts/release_wizard.sh`，串通“选配置 → 选板子 → 选动作 → 填版本信息 → 确认执行”完整体验。
4. **阶段 4（真机闭环联调 P0-2 & P0-3）**：用你的真实开发板走一遍向导直连拉取 → 差异提取 → 备份现网 → 生成 `update.img` 并自动归档，上板烧录验证启动、WiFi 驱动及首次扩容。

---

## 10. 确认要点

1. **并发锁策略**：同一 SDK、同一块板子 IP、同一数据仓工作目录均采用“立即拦截报错并打印占用信息”（非阻塞等待），是否符合预期？
2. **归档内容**：默认每次全量构建后自动归档 `update.img` + `buildinfo_entry.txt` + `release_meta.env` + `SHA256SUMS` + `build.log` 到 `${RELEASE_OUT_DIR}/<profile>/<timestamp>/`，`rootfs.ext4` 默认不重复拷贝归档（可通过 Profile `ARCHIVE_ROOTFS_IMG=1` 开启），是否合适？
3. **密码处理**：交互输入板端密码仅用于当次运行（存内存/受保护临时文件，退出立即销毁），**不落盘保存明文密码到 Profile**，是否同意？
4. **SDK 分支强校验**：Profile 中 `SDK_EXPECTED_KERNEL_BRANCH` 和 `ROOTFS_EXPECTED_BRANCH` 默认留空不限制，填入后则强制校验防打错分支，是否满足多客户管理需求？

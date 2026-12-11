# Git 增量管理嵌入式 Linux 根文件系统

- 作者：吴思含（Witheart）
- 更新时间：20261209

概要：把大块头底座留在 Git LFS，日常只提交增量文件与元数据清单，既保住完整 Linux 权限和空目录，又保留原有的板上调试习惯。

---

直接把 Linux **rootfs**（根文件系统，包含完整系统目录、库与配置的文件树）解包进 Git 会丢失用户属主、特殊权限和空目录；而每次把整张 `.7z` 镜像扔进 **Git LFS**（Large File Storage，专门存储大体积二进制文件的 Git 扩展），改几行脚本也要上传 1 GB 以上，分支之间还看不出差异。

我们的做法是**底座留 LFS，定制进 Git**：用实测镜像验证后，110,101 个条目的根文件系统最终只提取出 `153 MB` 增量文件和 `448 KB` 清单，回环重建与原镜像逐项完全一致。

## 1 怎么把 rootfs 拆进 Git 又不丢权限？

你可以把底座想成**毛坯房**，把每次板端调试后的改动想成**装修材料与施工清单**。毛坯房几乎不动，留在 Git LFS；Git 仓库里只追踪装修出来的差异文件（`overlay/`）和专门补齐 Git 短板的元数据清单（`meta/`）：

| Git 的盲区 | 我们怎么补 | 对应清单文件 |
| --- | --- | --- |
| 丢失 `uid:gid` 与 **SUID**（临时提权位，如 `sudo` 的 `4755`） | 显式记录每个变更文件的八进制权限与属主 | `meta/permissions.tsv` |
| Windows 检出易损坏 Linux 软链接 | 不往仓库放软链接，只记目标路径与属主 | `meta/symlinks.tsv` |
| 无法跟踪空目录 | 列出新增空目录及权限，还原时自动创建 | `meta/empty_dirs.list` |
| 删文件与冒号 `:` 等 Windows 非法文件名 | 分别记录待删路径与打包隔离的特殊文件 | `meta/deleted.list` 与 `special_files.tar.gz` |

此外，`meta/apt_packages.txt` 会从 `/var/lib/dpkg/status` 自动导出已安装软件包列表，提交前一条 `git diff meta/apt_packages.txt` 就能看清装卸了哪些软件。

## 2 日常工作流怎么跑？

这套流程完全兼容我们原本“烧录 → 板端调试 → 导出提交”的习惯，整个往返链路如下：

![底座与增量层往返工作流](rootfs-diff-workflow.svg)

注意图里底部那条红线：日常操作仓库可以在 Windows，但只要涉及挂载或组装 **ext4**（Linux 常用日志文件系统）镜像，脚本都会自动放到 Linux `/tmp` 下完成，避免 NTFS 破坏权限与大小写。

1. **板端调试并导出**：在 RK3588 开发板上改完测通，照旧运行 `sudo hw_export_rootfs /path/to/store` 导出 `.img`。
2. **WSL2 / Linux 提取差异并提交**：`-v` 参数会在提取后立即用底座回环拼出系统，并逐文件比对确认无损：

```bash
sudo ./scripts/extract_diff.sh -v /path/to/Ubuntu_20.04.6_LTS_HW_ext4_xxxxxxxx.img
git diff meta/apt_packages.txt
git add -A && git commit -m "你的更新说明"
```

3. **需要烧录时一键还原**：合并底座、`overlay/` 与 `meta/`，自动体检后产出可烧录镜像：

```bash
sudo ./scripts/pack_rootfs.sh -o out/rootfs.img
```

实际用 `3.6 GB` 底座与 `3.7 GB`（`110,101` 个条目）目标镜像跑通全流程，`extract_diff.sh` 耗时约 `5 分 11 秒`，最终只产生 `153 MB` 的 `overlay/`（4,306 个文件）与 `448 KB` 的 `meta/` 清单，代替了原本每次 `1.17 GB` 的整包提交。

## 3 为什么不能直接拿 .img 算 MD5？

**不能直接对比两个 `.img` 文件的 MD5，而要对比“挂载后的全树内容 + 元数据清单”的 MD5。**因为 `mkfs.ext4` 每次格式化都会生成新的文件系统 UUID、超级块时间戳和块布局——即使用 `hw_export_rootfs` 连续导出两次，两个 `.img` 的原始 MD5 也一定不同。

我们在真实镜像实验中得到的实测校验结果如下：

```text
原始 .img 文件 MD5：
  4f0d19b230b4773a59fcf970b566a4fb  orig_target.img    (3,894,847,488 bytes)
  6d7ab9d5432f8e9a74528cf4d8e727f3  rebuilt_target.img (ext4 布局重建后必然不同)

挂载后全树 110,101 项（文件内容 MD5 + 权限/属主/软链/设备号/xattr）清单 MD5：
  b3340ae76892912329b945e2ad7bc2d4  manifest_orig.txt
  b3340ae76892912329b945e2ad7bc2d4  manifest_rebuilt.txt
```

两份全树清单的 MD5 一字不差，说明除 `exclude.list` 忽略的日志和缓存外，还原出的根文件系统与原镜像 **100% 等价**。

## 4 实战必须避开的 5 个坑

1. **Windows 非法字符与 CRLF 换行**：真实 rootfs 里出现了 `home/cinduel/.local/share/gvfs-metadata/trash:` 这类带冒号的文件，脚本会自动收进 `meta/special_files.tar.gz`；同时必须在 `.gitattributes` 强制 `.sh`/`.py`/`.tsv`/`.list`/`.conf` 使用 LF 换行，否则脚本在 Linux 会报错。
2. **先 `chown` 后 `chmod`**：Linux 内核规定修改文件属主会清掉 SUID/SGID 位；如果顺序反了，`/usr/bin/sudo` 会失去 `4755` 导致普通用户无法提权。
3. **`.gitignore` 别误伤 `overlay/`**：全局写 `*.log` 会让 Git 忽略掉 `overlay/root/hailort.log` 这类系统文件，必须限定根目录并加 `!overlay/**` 豁免。
4. **切分支防 LFS 误拉与删指针技巧**：在只需要提交本地新镜像而不下载旧包时，先设 `$env:GIT_LFS_SKIP_SMUDGE = "1"` 跳过 **smudge**（Git LFS 在检出时自动把指针还原成大文件的动作）；在 Windows 上删除跳过下载的旧指针遇到 `git rm: Invalid argument` 时，改用 `git rm --cached <旧文件>` 再手动删除本地文件。
5. **守住方案边界**：它擅长管理配置、驱动、库与几十个软件包；如果装了整套桌面或做大版本 `apt upgrade` 导致 `overlay/` 涨到几百 MB，应把新版直接固化为新 Base，再继续基于新 Base 做增量。

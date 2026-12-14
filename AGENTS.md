---
description: rootfs-kit 仓库开发与打包封板同步协作规则
---

# rootfs-kit 工程协作规则

## 1. 打包与封板清理逻辑双向同步（强制）

本仓库中的根文件系统离线清理与封板逻辑位于 `scripts/release_build.sh`（核心函数：`sanitize_board_stage()`、`seal_firstboot_remote_tools()`、`offline_purge_dpkg_pkg()`）。

**强制同步要求**：
- 只要对本仓库的打包清理、离线封板、首次开机标记清理、远程软件指纹清理（如向日葵 `awesunhost` / `sunloginclient` / `awesun`、ToDesk 等）、`dummy0` MAC 规则清理、动态 WiFi 固件软链清理、系统缓存/日志清理或敏感残留策略做了任何新增、修改或删除，**必须同步将等价变更落实到独立打包脚本仓库 `hw_export_rootfs`（`only4local` 分支的 `hw_export_rootfs` 脚本对应函数 `clead_target_rootfs()` / `seal_firstboot_remote_tools()` / `offline_purge_dpkg_pkg()`）**。
- 同步完成后，两个仓库均需完成语法检查（`bash -n`）、纯 Unix LF 换行校验及逻辑验证，并各自提交规范的 Git commit。
- 若同时改动了构建流水线或封板清理清单，还须同步更新 Web 端「打包与清理流程查阅」接口（`web/server.py` / `web/inspector.py`）展示的数据，保证研发人员在网页端看到的说明与实际脚本行为 100% 一致。

## 2. 离线封板安全原则

- 所有封板卸载与指纹清理动作**必须在构建机暂存目录（`STAGE_DIR`）内离线执行**，严禁反向修改在线开发板母机的运行状态。
- 离线修改 `dpkg` 数据库（`var/lib/dpkg/status` / `info/*.list`）后，必须保证 `dpkg-query` 可零报错解析且不会误删系统公共目录。

## 3. 脱敏与代码规范（面向公开 GitHub 仓库）

- 严禁向任何被 Git 跟踪的文件提交内网 IP、真实密码、内部服务器绝对路径、内网 Git 仓库地址、真实用户凭据或 `web/data.local/*`、`profiles/*.local.conf` 等本地文件。
- 所有脚本、Python 代码、前端静态文件与配置模板必须保持纯 Unix LF 换行。
- Git commit 信息采用 Conventional Commits 英文前缀 + 中文描述（如 `feat: ...`、`fix: ...`、`perf: ...`、`docs: ...`）。

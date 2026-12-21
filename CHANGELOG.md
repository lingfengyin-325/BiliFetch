# 更新日志

本项目的重要变更记录在此文件。项目发布版本遵循语义化版本；本地版与仓库发布使用根目录 `package.json` 的版本号，浏览器扩展则按各自 `manifest.json` 独立发版。`v1.0.0` 之前未建立版本标签，历史变更已在 Git 提交记录中。

## [1.0.0] - 2026-12-21

首个结构规范化的仓库发布。

### 新增

- 补充 `.gitignore` 与 `.gitattributes`：忽略运行期配置、Cookie、虚拟环境、下载产物与发布压缩包，并固定批处理文件的 GBK + CRLF 存储方式。
- 新增本文件，记录项目版本变更；README 增加版本、发布与下载入口。
- 根目录 `package.json` 补充 `version`、`license`、`repository`、`homepage`、`bugs` 及 Node 测试脚本。

### 变更

- 将原 `bili-tool-release/` 目录中的代码与资源整体提升到仓库根目录，消除“仓库内再套一个发布目录”的双层结构。
- 以原 `bili-tool-release/README.md` 为唯一 README，移除根 README 顶部的附件链接与临时生成说明，并修正目录树、启动命令、版本表和 Releases / CHANGELOG 链接。
- 将 `一键启动.bat` 重命名为 `start.bat`，删除仅用于转调的旧 `start.bat` 别名；同步更新 README、Web 控制台离线提示和配对 E2E 的启动提示。
- 本地服务版本标识由 `BiliFetch/1.0` 统一为 `BiliFetch/1.0.0`，与项目版本一致；浏览器扩展版本保持 `1.2.3`（轻量插件）和 `2.1.4`（独立插件）。

### 修复

- 修复 CLI 帮助语义单测在默认 GBK 控制台下按系统编码解码子进程 UTF-8 输出而失败的问题；测试现在显式按 UTF-8 解码。该修改只影响测试，不改变 CLI 行为。

### 移除

- 删除仓库根目录中随代码提交的旧 `bili-tool-release.zip`；发布包改由 GitHub Releases 的版本附件提供。
- 删除重复的嵌套 README，以及 `bili-tool-release/` 这层冗余目录。

[1.0.0]: https://github.com/lingfengyin-325/BiliFetch/releases/tag/v1.0.0

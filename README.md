# BiliFetch

**定位**：面向 Windows 桌面用户的 B 站视频下载工具——复用浏览器已登录的 B 站会话，按策略自动选流，支持多线程分片下载、断点续传与 ffmpeg 无损合并；同时提供**本地 Web 控制台 + CLI**、**轻量浏览器扩展**（配合本地服务）与**独立浏览器扩展**（零本地依赖）三种形态。

- 本地版核心：`bilidl.py`（Python 3.10+）＋ `browser_session.py`（Edge/Chrome 登录态抓取）＋ `web/index.html`（单文件控制台）
- 轻量插件 `extension/` **v1.2.3**：把当前浏览器登录态同步给已配对的本地服务，一键下载
- 独立插件 `extension-standalone/` **v2.1.4**：不依赖 Python/ffmpeg，取流、下载、合并全在浏览器内完成
- 项目发布：**v1.0.0**（2026-12-21）｜[Releases](https://github.com/lingfengyin-325/BiliFetch/releases)｜[CHANGELOG.md](CHANGELOG.md)

> 仅用于下载你有权获取的内容；请遵守 B 站用户协议与著作权规定，勿用于二次分发或商业用途。

---

## 一、核心功能

- **画质策略**：`auto`（最高画质优先）/ `1080p_high`（≤1080P 内高码率档优先）/ `1080p` / `720p` / `audio`（仅音频）；选档原因在任务卡片与日志中明确说明（未登录、未提供该档、大会员限制等）
- **登录态复用**：优先读取缓存 `cookies.txt`，其次配置的 `cookies_file`，最后尝试浏览器直读；失效时自动抓取（复用已登录浏览器或独立扫码窗口）；区分“明确未登录”与“网络/风控导致检测失败”，后者保留本地 Cookie 供解析使用
- **解析与选档**：B 站链接/分享文案/BV/av 号/`?p=N` 链接/b23.tv 短链；宽银幕与竖屏按档位名义高度判断；`1080p` 分辨率优先、`1080p_high` 先保分辨率与高码率档；音轨优先真正的 AAC（`mp4a`），再回退 EC-3/FLAC/杜比
- **多 P / 合集**：Web 可视化勾选或表达式（`3`、`p3`、`1-4`、`3-`、`1,3,5`）；带 `?p=N` 的链接默认只处理该页；显式 `全部/all` 才强制全选；每个 P 为独立任务，文件名保留 `_pNN`
- **下载与恢复**：音视频分流多连接 `Range` 分片并发（默认 8）；`.state` 记录分片断点；`.done` 复用已完成流；单流无 Range 时写 `.part` + `.part.meta`，可按已写长度用 Range 续传（服务器忽略 Range 时回滚重下）；`416` 仅在 `Content-Range` 证明完整时认可
- **合并与后处理**：`ffmpeg -c copy` 无损转封装；`keep_parts` 可保留 `.m4s` 与 `.done` 供排查或二次合并；实例级 `.parts/inst-<id>/` 隔离，避免多实例互删半成品
- **输出管理**：按模板命名（默认 `{uploader}/{date}_{bvid}_{title}[{quality}]`）；重名跳过（`skip_existing`）；输出目录可随时切换（有活动任务时禁止切换）；目录浏览器限白名单根目录
- **任务队列**：并发数、单文件连接数、失败重试（指数退避）、取消、重试、清除已结束、清理缓存、速度/进度/ETA
- **本地访问控制**：默认回环监听（Host/Origin/`Sec-Fetch-Site` 校验）；令牌模式（`?token=` / `X-BF-Token`）；扩展配对码 HMAC 挑战与已配对扩展 ID 登记；扩展后台请求 `X-BF-Pair` 签名与 nonce 防重放；`/api/ls` 目录白名单
- **两种浏览器扩展**：
  - 轻量插件：读取 B 站 Cookie（含 HttpOnly）仅同步给**经配对校验通过**的本地服务；支持当前视频页快捷入队、右键菜单、自定义服务地址（按 origin 申请可选权限）
  - 独立插件：BV/av/链接/b23 短链；WBI 签名（遇风控/过期自动刷新重试）；分片并发与备用 CDN；自研 fMP4 合并；anchor + `chrome.downloads` 下载记录绑定确认保存；队列/取消/重试/前缀/画质策略
- **CLI 与本地 API**：`serve / login / url / probe / add`；REST API 可供脚本集成

---

## 二、适用场景

- **个人学习/资料归档**：下载自己有权获取的视频（含大会员高码率/HDR/杜比档），按 UP 主/日期/BV 号自动归档，批量下载多 P 课程或合集
- **Windows 桌面用户**：希望复用浏览器登录态、无需手动导出 Cookie，需要 ffmpeg 无损合并与多连接加速
- **局域网/远程使用**：`host` 设为 `0.0.0.0` 或局域网 IP，启用令牌后可从其它设备访问 Web 控制台；扩展也可通过配对连接
- **不想安装 Python/ffmpeg**：使用独立插件即可在 Edge/Chrome 浏览器内完成下载与合并
- **自动化/脚本集成**：通过 CLI `probe/add` 或本地 HTTP API 接入自有批处理/脚本

### 三种形态对比

| 组件 | 版本 | 需要本地服务 | 说明 |
|---|---|---|---|
| `bilidl.py` + Web 控制台 / CLI | 1.0.0 | — | 完整功能：登录态抓取、画质策略、多连接分片、ffmpeg 合并、队列与目录管理 |
| `extension/`（轻量插件） | 1.2.3 | 是（首次使用需配对） | 读当前浏览器登录态同步给本地服务；当前页快捷下载与右键菜单 |
| `extension-standalone/`（独立插件） | 2.1.4 | 否 | 独立安装/上架；取流、下载、合并、保存在浏览器内完成 |

---

## 三、仓库结构

```text
.
├── bilidl.py                  # 主程序：CLI + 本地 Web 服务 + 下载引擎
├── browser_session.py         # 登录态抓取（复用已登录浏览器 / 独立登录窗口）
├── web/index.html             # Web 控制台（单文件，无构建步骤）
├── extension/                 # 轻量插件 v1.2.3（依赖本地服务，需配对）
├── extension-standalone/      # 独立插件 v2.1.4（不依赖本地服务，可上架）
│   └── lib/                   # mux/dl/wbi/md5/bili + select.js(选流/分P) + input.js(输入识别) + save.js(保存归属)
├── tests/
│   ├── test_core.py           # Python 单元测试（无网络）
│   ├── test_round2.py         # 鉴权/配对/页面注入、等待取消、单流 .part、目录白名单、队列、Session、输出路径等
│   ├── test_mux.mjs           # fMP4 合并器合成数据测试
│   ├── test_ext.mjs           # 独立插件选流/分P/输入/Dolby/保存归属/无 Range 下载
│   ├── e2e_extension_pairing.py    # 可选真实浏览器 E2E：轻量插件配对、令牌模式、控制台页面
│   └── e2e_standalone_download.py  # 可选真实浏览器 E2E：独立插件下载落盘
├── requirements.txt
├── package.json               # 项目版本、ESM 测试配置与 Node 测试脚本
├── setup.bat                  # 创建 .venv 并安装依赖
├── start.bat                  # 启动本地服务并打开控制台（nobrowser 只启服务）
├── README.md / CHANGELOG.md / LICENSE
├── .gitignore / .gitattributes
```

### 版本与发布

- 本地版项目版本为 `1.0.0`，与根目录 `package.json` 和本地服务响应中的 `BiliFetch/1.0.0` 保持一致。
- 两个浏览器扩展按各自 `manifest.json` 独立版本化：轻量插件 `1.2.3`、独立插件 `2.1.4`，不强制与本地版同号。
- 发布节点与下载包见 [GitHub Releases](https://github.com/lingfengyin-325/BiliFetch/releases)，变更记录见 [CHANGELOG.md](CHANGELOG.md)。发布 ZIP 只作为 Release 附件提供，不提交到仓库；运行期配置、Cookie、`.venv/`、`.profile/` 和下载产物也不入库。

---

## 四、环境要求

- **Windows 10/11**（批处理、Edge/Chrome 路径、CDP 抓取、`taskkill` 等按 Windows 实现）
- **Python 3.10+**
- **浏览器**：Edge（默认）或 Chrome（用于登录态抓取与轻量插件）；独立插件要求 Chromium 内核 ≥109
- **ffmpeg**：由 `imageio-ffmpeg` 随依赖自带，无需单独安装
- **Node.js**（仅运行 `tests/*.mjs` 测试时需要）

---

## 五、快速开始

### 1. 本地版：安装与启动

1. 双击 `setup.bat`：自动创建 `.venv` 并安装依赖（国内镜像）。首次运行或 `.venv` 搬迁/损坏时会自动校验 `import sys` 并重建
2. 双击 `start.bat`：启动本地服务并打开 `http://127.0.0.1:8765/`
   - 服务已在运行时只打开控制台；`start.bat nobrowser` 可只启服务不开浏览器
   - 关掉最小化服务窗口即停止服务
3. 启动时自动检测登录态；无有效登录态会自动抓取一次（见「登录态」）
4. 在控制台粘贴链接 → **解析** → 选画质/分P → **加入队列**

> 直接双击 `web/index.html` 没有后端无法工作；请访问启动时打印的控制台地址（默认 `http://127.0.0.1:8765/`）。连接失败时顶部会显示离线横幅并可点「重试连接」。

### 2. 轻量插件（`extension/`）

1. `edge://extensions`（或 `chrome://extensions`）→ 打开「开发人员模式」→「加载解压缩的扩展」→ 选择 `extension/` 文件夹
2. 打开 BiliFetch 控制台，在页脚复制「**轻量插件配对码**」
3. 点工具栏 BiliFetch 图标 → 在弹窗填入配对码（可选「服务地址」）→ 手动点击「**配对并连接**」
   - 当前标签页若是带 `?token=` 的控制台，只会**预填**地址与配对码，不会自动配对，仍需用户确认点击
4. 配对成功后即可在 B 站视频页点击图标选择画质/分P下载，或使用右键菜单「用 BiliFetch 下载（最高画质）」

### 3. 独立插件（`extension-standalone/`）

1. 浏览器扩展管理页 →「开发人员模式」→「加载解压缩的扩展」→ 选择 `extension-standalone/` 文件夹
2. 在 B 站登录该浏览器，点击工具栏图标即可按策略下载；无需 Python、ffmpeg 或本地服务

---

## 六、使用说明

### 1. 画质策略与音轨

`quality` 可选：`auto`（默认）/ `1080p_high` / `1080p` / `720p` / `audio`。

- `auto`：取当前账号可用的最高档（会员可到 4K/HDR/高码率）；提示中标明档位与码率
- `1080p_high`：在 ≤1080P 内**先保分辨率**（名义高度降序），高码率档（1080P+/1080P60）优先于同分辨率的普通 1080P，再按码率/帧率/AVC 排序；`720P60` 不会抢占 `1080P`
- `1080p`：≤1080P 内分辨率优先，同分辨率再偏好 AVC 兼容编码（HEVC/AV1 的 1080P 不会被 720P AVC 挤掉）
- `720p`：≤720P 内最高分辨率/码率
- `audio` / 纯音频稿件：优先真正的 AAC（`acodec` 含 `mp4a`），其次非 EC-3 普通音轨，最后回退 EC-3/FLAC 等；`probe` 默认项、备注与实际取轨一致
- 达不到目标时不做静默降级：任务备注会写明原因（未登录 / 未提供该档并列可选档位 / 大会员限制等）
- 解析后可查看全部可选流并手动改选（Web 控制台）；独立插件按策略自动选档

### 2. 分 P / 合集选择

| 输入 | 含义 |
|---|---|
| **留空（默认）** | 链接带 `?p=N` 时只选该页，否则全选 |
| `全部` / `all` / `*` | 强制全选（忽略链接里的 `?p=N`） |
| `3` / `p3` / `第3P` | 只选 P3 |
| `1-4` / `1至4` | P1 到 P4 |
| `3-` | P3 到最后一 P |
| `1,3,5` | 指定多个 |

- 非法 token 或越界会明确报错：`分P选择无效：9（该视频共 4 P，可填 3 / p3 / 1-5 / 1,3,5）`
- Python API `/api/tasks`、CLI `add`、轻量插件右键菜单/弹窗留空都遵循“带 `?p=N` 只下该页”；显式 `全部` 才全选
- 独立插件同样支持 BV / av / 链接 / b23.tv 短链；分P留空=默认（带 `?p` 仅该页），显式“全部”=全选
- 每个 P 是独立任务，可单独取消/重试；多 P 或 `?p>1` 的文件名追加 `_p03`（若 yt-dlp 标题已带 ` p03 ` 标记则不重复追加）

### 3. 输出与命名

默认输出到工具目录下 `downloads/`（首次启动创建；按模板可建 UP 主子目录）。可在页面「输出目录」处修改：

- 直接填路径点**保存**（不存在会自动创建；相对路径按工具目录解析）
- 点**浏览…**用内置目录浏览器选择；目录浏览器默认仅允许 用户目录 / 输出目录 / 工具目录 / 盘符根 及其子目录（其它目录可在输入框直接填写路径保存，或在 `config.json` 的 `browse_roots` 中添加根目录）
- 有任务排队/下载时禁止切换输出目录；切换仅影响之后的任务

命名模板 `filename_template`，默认 `{uploader}/{date}_{bvid}_{title}[{quality}]`：

| 占位符 | 含义 |
|---|---|
| `{uploader}` | UP 主 |
| `{date}` | 投稿日期（`YYYYMMDD`） |
| `{bvid}` | 规范 BV 号（自动去除 yt-dlp 的 `_pN` 后缀） |
| `{title}` | 标题（截断） |
| `{quality}` | 质量标签（如 `1080P`、`1080P高码率`、`2160P-HDR`、`2160P-杜比视界`、`8K`、`audio`） |
| `{height}` / `{tbr}` / `{page}` | 高度 / 码率 / 页号 |

非法字符自动替换；同名文件存在则跳过（`skip_existing`）。路径上限约 240 字符：输出目录段受保护不截断，模板相对目录段超过 40 字符会稳定截断（避免同一 UP 主目录随标题长度漂移），文件名主体可缩短但保留扩展名；输出目录本身过长会明确报错。

### 4. 登录态

浏览器对 Cookie 有应用绑定加密/独占锁，本工具不破解加密，而是让浏览器自己交出 Cookie：

| 方式 | 前提 | 说明 |
|---|---|---|
| 抓取登录态（复用已登录） | 完全退出 Edge/Chrome | 克隆最小配置到临时目录 → 无头浏览器经 CDP 交出 Cookie → 写 `cookies.txt` |
| 抓取登录态（独立登录窗口） | 无需退出浏览器 | 弹出工具专属 `.profile` 窗口扫码登录；用户提前关闭窗口会立即报错，不空等 |
| 手动 `cookies.txt` | — | `config.json` 的 `cookies_file` 指定 Netscape 格式文件 |
| 浏览器直读 | 可读浏览器 Cookie 时 | 作为最后候选来源；`browser=firefox` 不支持经 CDP 抓取（会明确报错），可用 `cookies_file` |

- 来源优先级：缓存 `cookies.txt` → `cookies_file` → 浏览器直读，逐级校验
- `refresh()` 区分**明确认证失败**（清空会话与 `last_good`）与**网络/风控传输错误**（优先沿用未变更文件的上次有效会话，否则保留本地 Cookie 供解析并标记 `retained`）；Web 控制台/`explain` 据此显示“未登录 / 检测失败但已保留本地 Cookie”
- 抓取/导入后若遇网络检测失败但 Cookie 已保留，接口返回 `ok=true, retained=true` 且提示说明
- `cookies.txt` 写后尝试 `chmod 600`（Windows 依赖用户目录 ACL）；抓取缓存与登录窗口配置 `.profile` 含敏感信息，请勿分享

### 5. 访问控制与安全模型

- **默认回环模式**（`host=127.0.0.1` 且未配置 `access_token`）：本机信任模型
  - 校验 `Host`（回环）、`Origin` 白名单、拒绝 `Sec-Fetch-Site: cross-site`；`/api/ping` 提供应用发现
  - **同用户本机进程**可读取 `config.json` 与无令牌控制台页面（含页脚配对码）并调用 API；配对的定位是阻止不知道配对码的伪造服务/远程误连，不构成对同用户本机进程的边界（也不防本地代理中继）
  - `/api/ls` 目录浏览受限白名单；Web 页脚配对码请勿在截图/录屏中泄露
- **令牌模式**（绑定 `0.0.0.0`/局域网 IP 自动生成 `access_token`，或本机主动配置）：
  - 控制台地址形如 `http://<主机>:<端口>/?token=...`；API 可用 `?token=` 或请求头 `X-BF-Token`
  - 页面 `Cache-Control: no-store`；服务端在 `<head>` 注入 `window.__BF_CONFIG__`（JSON 脚本），不依赖占位符字符串替换
  - 令牌模式 `/api/ping` 仅返回 `ok/app/auth_required`，不泄露目录信息
  - 轻量插件「打开完整控制台」链接在令牌模式会带 `?token=`（会进入浏览器历史，请注意）
- **扩展配对**：
  - 未设 `access_token` 时由服务端首次启动生成 `pair_secret`（页脚展示）；令牌模式下配对码即 `access_token`
  - 扩展用配对码与随机 nonce 校验 `HMAC-SHA256(配对码, nonce)`；服务端返回 HMAC 并校验扩展 proof 后登记该扩展 ID（绑定配对码指纹 `paired_secret_fp`）
  - 先配对成功才会同步 B 站 Cookie / 令牌；伪造服务（不持有配对码）无法通过校验，扩展绝不会向其发送凭据
  - 修改 `access_token`/`pair_secret` 会使旧扩展登记自动失效（需重新配对）；清空 `paired_extensions` 也可撤销
  - 已配对扩展的后台请求携带 `X-BF-Pair` 签名（`ts:nonce:HMAC(配对码, "bf-api\n方法\n路径\nts\nnonce")`）；服务端对 `Sec-Fetch-Site: none` 且非导航且无令牌的请求强制校验该签名；同一 nonce 120 秒内仅接受一次（进程内缓存，重启后窗口内旧签名理论上可重放/并发抢占可能令合法请求 403，本机信任模型下已知边界）
- **敏感信息**：`config.json`（含令牌/配对码）与 `cookies.txt` 已被 `.gitignore` 排除；发布/分享请仅打包受版本控制的文件（如 `git archive` 或干净的发布包），勿打包运行期 `.venv`/`.profile`/`config.json`/`cookies.txt`

---

## 七、主要命令与接口

### CLI

```bash
python bilidl.py                          # 等同 serve：启动本地服务（默认）
python bilidl.py serve                    # 启动本地服务与控制台
python bilidl.py login                    # 检测登录态并输出 JSON
python bilidl.py url                      # 打印运行中的控制台 URL（探测失败退出码 1）
python bilidl.py probe <输入> [--quality <策略>]   # 解析并查看清晰度/分P（--quality 影响默认项与说明）
python bilidl.py add <输入> [--quality <策略>] [--pages <分P>]
```

- `--quality`：`auto` / `1080p_high` / `1080p` / `720p` / `audio`
- `--pages`：留空=默认（带 `?p=N` 仅该页，否则全选）；显式 `全部/all`=强制全选；也支持 `3`、`1-3`、`1,3,5`
- 环境变量 `BILIFETCH_NO_OPEN=1` 可禁止启动时自动打开浏览器

### 本地 HTTP API（默认 `http://127.0.0.1:8765`）

| 方法与路径 | 说明 |
|---|---|
| `GET /api/ping` | 服务发现；令牌模式仅返回 `ok/app/auth_required` |
| `GET /api/pair?nonce=&ext=&proof=` | 扩展配对挑战（HMAC-SHA256），不泄露配对码 |
| `GET /api/state` | 登录态、队列、日志、配置摘要 |
| `POST /api/probe` | `{input, preset?}` 解析选项与默认档 |
| `POST /api/tasks` | `{input, preset?, format_id?, pages?}` 入队 |
| `POST /api/tasks/<id>/cancel` / `retry` / `open` | 取消 / 重试 / 打开文件位置 |
| `POST /api/capture` | `{mode:"reuse"|"window"}` 抓取登录态（其它 mode 返回 400） |
| `POST /api/login` | 重新检测登录态 |
| `POST /api/config` | `{output_dir}` 切换输出目录 |
| `GET /api/ls?path=` | 目录浏览（白名单根内） |
| `GET /api/file/<id>` | 下载任务成品文件 |
| `POST /api/session/import` | 扩展导入 Cookie 数组 |
| `POST /api/clear` / `POST /api/purge` | 清除已结束任务 / 清理本实例半成品缓存 |

已配对扩展后台请求需带 `X-BF-Pair` 签名；令牌模式需 `X-BF-Token` 或 `?token=`。

---

## 八、配置说明（`config.json`，改后重启生效）

首次运行自动生成；读取时做类型/范围校验，非法值回退默认并在日志提示；JSON 损坏会备份为 `config.json.broken` 后按默认运行；保存采用原子替换 + 唯一临时文件 + 写锁（并发写不丢更新）。

| 键 | 默认 | 说明 |
|---|---|---|
| `browser` / `profile` | `edge` / `Default` | 登录态抓取/直读所用浏览器；`browser` 可选 `edge`/`chrome`/`firefox`/`none`（`firefox` 不支持 CDP 抓取） |
| `cookies_file` | `""` | 手动指定 Netscape 格式 cookies 文件 |
| `output_dir` | `downloads` | 输出目录（相对工具目录或绝对路径） |
| `host` / `port` | `127.0.0.1` / `8765` | 监听地址与起始端口；端口占用自动顺延最多 12 个；支持 `0.0.0.0`、`::1`、`::`（`::` 控制台/`url` 以 `[::1]` 访问）；绑定非回环自动启用令牌 |
| `access_token` | `""` | 访问令牌，格式限 `[A-Za-z0-9_-]{16,128}`（非法回退留空）；非回环时首次启动自动生成 32 位 hex |
| `pair_secret` | `""` | 扩展配对码（`serve` 首次启动自动生成；有 `access_token` 时复用令牌） |
| `paired_extensions` | `[]` | 已配对扩展 ID（仅这些扩展 Origin 被信任，受指纹约束） |
| `paired_secret_fp` | `""` | 配对码指纹（内部字段，用于轮换失效） |
| `browse_roots` | `[]` | 目录浏览额外允许的根目录（默认已含 用户目录/输出目录/工具目录/盘符根） |
| `workers` | `2` | 并发任务数（1-16） |
| `connections` | `8` | 单文件分片并发连接数（1-64） |
| `retries` | `3` | 单任务失败重试次数（0-10，指数退避） |
| `quality` | `auto` | 默认画质策略 |
| `filename_template` | `{uploader}/{date}_{bvid}_{title}[{quality}]` | 输出命名模板 |
| `skip_existing` | `true` | 目标文件已存在且 >1KB 时跳过 |
| `keep_parts` | `false` | 完成后保留 `.m4s` 流文件与 `.done` 标记（默认清理） |
| `max_playlist_items` | `50` | 多 P / 合集最多展开条数 |
| `auto_open_browser` | `true` | 启动服务后自动打开控制台 |
| `auto_capture` | `true` | 启动时自动检测并按需抓取登录态 |
| `auto_capture_wait` | `150` | 抓取登录态等待上限（秒）；入队任务等待登录就绪上限为其 +30 秒 |
| `cancel_purge_parts` | `true` | 取消任务时立即删除该任务半成品（`keep_parts=true` 时不删） |

**远程/局域网访问示例**：

```json
{
  "host": "0.0.0.0",
  "port": 8765,
  "output_dir": "D:/素材",
  "quality": "1080p_high"
}
```

重启后控制台地址打印为 `http://<本机IP>:<端口>/?token=...`（令牌自动写入 `access_token`）；其它设备浏览器打开该地址即可；轻量插件在弹窗填「服务地址」与配对码（令牌模式下配对码即访问令牌），或打开带 `?token=` 的控制台标签页让扩展预填后手动点「配对并连接」。

---

## 九、示例

**输入格式**

```text
https://www.bilibili.com/video/BV1qTyMz1EKj
BV1qTyMz1EKj
【标题】 https://b23.tv/xxxxxxx
https://www.bilibili.com/video/BV1WWCEzQEVr?p=3
```

**CLI**

```bash
python bilidl.py probe BV1WWCEzQEVr --quality 720p
python bilidl.py add BV1WWCEzQEVr --quality 1080p_high
python bilidl.py add "https://www.bilibili.com/video/BV1WWCEzQEVr?p=3"        # 默认仅下 P3
python bilidl.py add BV1WWCEzQEVr --pages "1-3"                              # 覆盖为 P1-P3
python bilidl.py add BV1WWCEzQEVr --pages "全部"                              # 强制全选
```

**本地 API（默认模式）**

```bash
curl http://127.0.0.1:8765/api/ping
curl -X POST http://127.0.0.1:8765/api/tasks \
  -H "Content-Type: application/json" \
  -d '{"input":"BV1WWCEzQEVr","preset":"1080p_high"}'
```

令牌模式需追加 `-H "X-BF-Token: <access_token>"`；远程页面首次用 `?token=` 打开。

**命名结果示例**（默认模板）

```text
downloads/大圆镜科普/20261213_BV1qTyMz1EKj_被嫌弃的番茄的一生[1080P].mp4
```

多 P 或 `?p=3` 单页下载会在文件名末尾补 `_p03`（标题已带 yt-dlp 的 ` p03 ` 标记时不重复）。

---

## 十、测试与验证

```bash
python -m unittest discover -s tests -p "test_*.py"   # 核心函数/鉴权配对/会话/选档/分P/路径/缓存/队列等
node tests/test_mux.mjs                               # fMP4 合并器（track/seq/交错/错误校验）
node tests/test_ext.mjs                               # 独立插件选流/分P/Dolby/输入/保存归属/无 Range 下载
```

以上测试不联网、不启动外部服务（仅使用本地临时端口）。

可选真实浏览器 E2E（Windows + Edge；需联网；独立插件脚本还要求仓库根目录有有效 `cookies.txt`）：

```bash
python tests/e2e_extension_pairing.py    # 伪造服务拒绝不泄凭据 / 令牌模式控制台 / 配对 / 真实解析
python tests/e2e_standalone_download.py  # 真实下载、anchor+id 保存确认、ffprobe 校验
```

`e2e_extension_pairing.py` 的真实服务阶段需先启动本地服务（`start.bat`），未检测到服务时该项打印 SKIP。

---

## 十一、已知限制与注意事项

- **Windows 专用**：批处理按 GBK + CRLF 编写，请勿用 UTF-8 另存（`.gitattributes` 已指定不转换）；Linux/macOS 仅 `bilidl.py` 部分逻辑可运行
- **登录抓取**：`browser=firefox` 不支持经 CDP 抓取（会明确报错）；复用模式要求浏览器完全退出；独立登录窗口依赖本机浏览器与图形环境
- **B 站接口依赖**：取流依赖非公开 Web 接口/WBI 签名，站方变更可能导致失败；已做 WBI 刷新重试、备用 CDN 与风控重试，但不保证始终可用
- **独立插件**：4K/HDR 合并全程在内存进行（高内存占用，建议 1080P）；非 DASH 直链保存为 `.mp4`，选「仅音频」会明确报错；`mux` 仅支持标准 `traf` 单轨、`default-base-is-moof`，遇到 `base-data-offset-present` 等非标准打包会明确报错；保存仍由 anchor 触发 + 下载记录绑定确认（浏览器可能改写特殊字符文件名，已回填实际名）；取消恰在保存完成前发生时文件会按已完成保留并备注
- **无 Range 下载**：服务器不支持 Range 时无法字节级续传，会回滚进度从头重下；`.part.meta` 防止跨源残片复用
- **保留登录态边界**：`retained` 仅表示检测失败时沿用/保留本地 Cookie 供解析，若 Cookie 本身已过期仍会失败；网络恢复后刷新即可
- **输出路径**：总路径上限约 240 字符；模板相对目录段超过 40 字符会稳定截断（可能改变超长 UP 主目录名）；`output_dir` 本身过长时会明确报错
- **缓存目录**：半成品在 `.parts/inst-<实例ID>/<任务ID>/`，实例间互不清理；异常退出的旧 `inst-*` 目录不会自动删除，可在确认无服务运行时手动清理；旧版直接 `.parts/<任务ID>/` 无主目录会在启动时清理
- **本机信任模型**：默认回环模式同用户进程可读 `config.json`/控制台配对码并调用 API；需要更强隔离请启用令牌模式并把 `host` 设为非回环；令牌/配对码明文存 `config.json`；远程使用建议再加防火墙或 HTTPS 反向代理
- **防重放边界**：`X-BF-Pair` 使用 120 秒窗口一次性 nonce（进程内存），服务重启后窗口内旧签名理论上可重放，并发抢占同一 nonce 可能使合法请求 403
- **轻量插件权限**：基础 `host_permissions` 仅 Bilibili/b23/`127.0.0.1`/`localhost`；自定义/局域网/远程地址及 `https` 回环通过 `optional_host_permissions` 在点击配对时按 origin 申请；服务地址暂不支持 IPv6 字面量（请用 `127.0.0.1`/`localhost`/IPv4）；配对码只有从可信控制台手动复制并确认才会配对，扩展绝不自动配对
- **`setup.bat` 首次安装**需能访问 Python 包镜像；如本机 PATH 无 `python` 会按原提示退出
- **合法用途**：仅下载你有权获取的内容，遵守 B 站用户协议与著作权规定；`cookies.txt`/`session.json`/`.profile/`/`config.json` 含本机凭据，勿提交或分享

---

## License

[MIT](LICENSE)

<div align="center">

<img src="assets/icon.png" width="120" alt="Jellyfin Toolkit">

# Jellyfin Toolkit

**影视库整理工具** — 一个 Windows 桌面程序，把 **Jellyfin / Emby** 影视库里那些「该删哪个、怎么合、缺什么、哪儿坏了」的判断和操作，收进一个窗口。

[![tests](https://github.com/coldeve2022/JellyfinToolkit/actions/workflows/tests.yml/badge.svg)](https://github.com/coldeve2022/JellyfinToolkit/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/coldeve2022/JellyfinToolkit)](https://github.com/coldeve2022/JellyfinToolkit/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/downloads/)

</div>

---

## 这是什么

它不管播放，管的是播完之后的事：库里哪些东西该删、哪些该合、哪些缺东西、哪些坏了。这些活平时要么靠翻文件夹和数据库，要么靠手敲 ffmpeg 命令行 —— 这个程序把它们做成了有预览、有记录、能撤回的界面操作。

数据来源两条路都通：**直读服务器上的库文件**，或者**走服务器 API**（服务器装在 NAS、Docker、另一台机器上都行）。Jellyfin 与 Emby 的接口同源，两者共用同一套实现，不用装两个版本。

批量操作前建议先备份媒体库 —— 程序会把删掉的东西移进隔离区并留下记录，但文件操作终究有风险。

## 每个页面在解决什么

| 页面 | 你什么时候会用到它 | 它具体做什么 |
| --- | --- | --- |
| 🚀 新手引导 | 第一次打开，不知道从哪下手 | 6 步向导，每步可跳转到对应功能页 |
| 📊 库概览 | 想知道库里到底堆了多少东西 | 可筛选排序的分布表 + 占比条形图 + 指标卡；库条目 / 唯一视频路径 / 作品分组三个数分开算 |
| ❤️ 喜好画像 | 「该删哪些」心里没底 | 从收藏与观看行为算命中度，输出未看推荐；Top 演员 / 类型 / 标签条形图，可导 CSV，可接本地 AI 复核 |
| 🏷️ 快速打标 | 一张张点太慢 | 卡片流只推待复核的片子，喜欢 / 不喜欢 / 跳过 / 删除四键，反馈实时参与重排 |
| 🗑️ 删除暂存 | 怕点错删掉不该删的 | 先审阅目标和理由，再移进隔离区；任务中心可恢复 |
| 🔁 重复处理 | 同一个番号好几个版本 / 分辨率 | 按番号分组，留优删差；CD 分卷不会被当成重复项 |
| 🎬 视频像素化检查 | 需要判断本地文件是否含像素化结构 | 精确抽样与证据画廊辅助复核，人工确认绑定文件版本，可撤回；媒体库导入、任务恢复、内存预算与工作区偏好可配置。抽样低风险不证明全片没有像素化 |
| 🔎 替换版本检索 | 已确认需要替换，要找一个可用替代版本 | 按完整作品编号查询 JavDB / JavBus / Supjav，区分证据结论与失败/取消；表头点选取值 + 页内组合条件（AND/OR）共同决定可见行，喜欢 / 播放状态按作品聚合；支持自动入队、过期重查、失败续跑，只默认复制作品与版本匹配的下载链接。下载后的候选可转入可恢复替换计划 |
| 📝 字幕缺失检测 | 不知道哪些片子没字幕 | 按「同名 + 字幕扩展名」判定，不限语言标记写法，认 `Subs/` 子目录 |
| ✍️ 批量生成字幕 | 缺的太多，一个个补不现实 | 驱动 Faster-Whisper / TransWithAI，可选生成后去重、拆长句 |
| 🔄 视频版本管理 | 修复完的产物怎么换回原位 | 先配对校验时长与音轨，同名歧义不会自动选错，保留可恢复备份 |
| 🔓 画面修复（Lada） | 要批量跑 Lada | 并发 + 显存门控 + 产出时长校验，产物直接交给「视频版本管理」 |
| 🔧 视频修复转码 | 下载下来就是坏的 / Jellyfin 播不了 | 坏帧修复与兼容性转码放在同一页，可用显卡加速 |
| 📋 NFO 关联修复 | `.ts` 转 `.mp4` 之后信息全乱 | 修正 NFO 与关联资源对不上的问题 |
| 🗄️ 数据库工具 | 要查表结构、搬播放记录 | 跨库转移播放记录 + 检查表结构 |
| 🧩 分集合并 | 一集散成好几个文件，看一次切一次 | 树形列表：番号做父节点、CD 分集做子节点，勾选即合并，原片归档可回滚 |
| 🤖 自动化工作台 | 每期都要重复点同样的流程 | 先审阅计划，再按同一范围执行；支持步骤模板与中途取消 |
| ⚙️ 设置 | 连服务器、指路径、配外部工具 | 观看用户、服务器路径映射、评分口径、FFmpeg 与第三方工具 |
| 📌 任务中心 | 「刚才那一大批操作到底干了什么」 | 任务状态与历史、文件恢复、旧版反馈逐项迁移 |

**两处需要自备第三方程序**：「批量生成字幕」用 Faster-Whisper 打包版，「画面修复」用 Lada 的 `lada-cli.exe`。画面级检码额外需要 `ffmpeg`（程序目录或 PATH 里即可）。都不随仓库分发，在「设置 → 媒体工具 → 第三方工具」里指定位置即可，详见 [docs/第三方工具集成.md](docs/第三方工具集成.md)。

## 导航与进度

- 新资料库默认使用浅色。已有资料库继续使用保存的主题。在「设置 → 外观」可切换深浅色或选择「减少动态效果」，保存后下次启动生效。
- 按 **Ctrl+B** 收起或展开侧栏，点击分组标题可单独折叠该组。按 **Ctrl+K** 搜索功能，输入 `whisper` 可定位到「批量生成字幕」。上下键选择结果，回车打开，Esc 清空搜索。侧栏底部固定显示任务中心与设置。
- 设置页的搜索框按分类、选项名和标签查找，不搜索密码或路径内容。「撤销更改」恢复本次未保存的编辑，「恢复全部默认值」影响所有分类，确认后仍须点击保存。
- 点击页顶的库范围按钮即可在主窗口编辑范围。连接信息、远程路径映射和标签维护都在「设置 → 连接」。版本检索的设置入口共用同一个编辑器。按需展开网络限制、缓存和媒体参数。
- 按 **Ctrl+J** 查看任务。批量字幕会显示当前文件、序号、已完成数、总数、阶段、用时和预计剩余时间。没有可靠样本时显示「未知」。任务完成数包含成功、失败和跳过，取消时尚未完成的文件不计入。请同时查看各项结果。
- 取消勾选「跟随日志」可停下阅读，进度继续更新。任务中心保留本次会话每项任务最近 200 行日志，跨次启动保留统计。详情见[第三方工具集成](docs/第三方工具集成.md)。
- 页面在首次打开时加载。启动时发现工具缺失，可从状态栏直接进入媒体工具设置。已定位可执行文件只说明文件存在，具体能力需另行检测。

## 从手头的任务开始

- **新下载的视频**。打开「自动化工作台 → 新片入库」，或按 Ctrl+K 搜索 LTX。也可把文件夹拖到自动化工作台的侧栏入口。扫描只读，写入前会再次确认。需要处理本地数据库时，先选定本地 Jellyfin EF 库与范围，确认标签及类型已配置，再停止 Jellyfin。详见[新片入库和单独压缩](docs/新片入库.md)。
- **只想压小视频**。在新片入库勾选「只压缩这些文件」，选择 MP4 或 MKV。默认由本地 FFmpeg 处理，不要求安装映简。已有映简的用户可以在「设置 → 媒体工具」配置另一个压缩后端。
- **第一次连库**。在「设置 → 连接」填写服务器地址和密钥，点击「连接并读取用户」。只有一个可用账号且没有旧选择时，会预选该账号。多账号请自行选择。点击「保存并选择范围」，核对勾选项，再点「保存并扫描」。只想保存时仍可使用原来的保存按钮。
- **沿用分析结果**。从库概览继续生成画像或核对重复版本，从画像进入打标，再把建议删除列表中选中的作品或当前筛选结果送去暂存。媒体库、用户、范围、反馈或评分条件发生变化时会重新核对。需要最新库内容时，在概览重新扫描。
- **处理本地文件**。将视频或文件夹拖到引导页后选用途，或直接拖到侧栏的字幕检测、批量字幕、画面修复、视频转码、分集合并入口。拖放只导入或预检。Alt+左方向键返回上一步。
- **补字幕**。要直接补齐一个文件夹，在批量生成字幕中启用只处理缺失项，点击「选目录并补缺…」。选定目录后将处理其中和子目录中符合条件的文件，不覆盖已有字幕，也不启动原清单。需要先看清单时使用普通导入或字幕缺失检测。检测结果有选中项时只转交选中项。
- **审计后继续**。只读审计发现缺字幕、损坏或不兼容的视频后，可把相应清单送到对应页面。无法检测的项目不会按损坏视频移交。转交不会直接开始修复。
- **回到处理现场**。在任务中心选中本次会话中有来源页的记录，双击任务或点击返回按钮。打开备份页会读取记录，恢复仍需确认。

小批量本地文件可自动预览配对、连续分集、NFO 或数据库结构。遇到网络路径、特殊文件或超过自动检查范围时改用手动命令。自动预检不会代替最终的校验和写入确认。

## 下载与运行

**用打包好的 exe（Windows）**

1. 到 [Releases](https://github.com/coldeve2022/JellyfinToolkit/releases) 下载 `JellyfinToolkit-vX.Y.Z-win64.zip`
2. 解压到任意目录
3. 双击 `JellyfinToolkit.exe`

**从源码运行**

当前源码版本为 **3.37.0**。已发布的 Windows 安装包请以上方 Releases 为准。也可以直接从源码运行。

```bash
git clone https://github.com/coldeve2022/JellyfinToolkit.git
cd JellyfinToolkit
start.bat          # Windows：自动建 .venv 装依赖并启动
./start.sh         # macOS / Linux
```

也可以手动来：`python -m venv .venv` → 装 `requirements.txt` → `python main.py`。Windows 上双击 `start-silent.vbs` 或 `main.pyw` 可以不带控制台窗口启动。

Windows 运行已有源码环境时可使用 `start-silent.vbs`。诊断启动失败用 `启动.bat` 保留控制台。执行 `start.bat --check` 只验证现有环境中的 Python、Qt 和 NumPy，既不会安装依赖，也不会打开主窗。

常用命令行开关如下。

| 参数 | 作用 |
| --- | --- |
| `--doctor` | 打印环境自检结果后退出（数据目录、ffmpeg 路径、实测可用的编码器与硬解方式），不启动界面 |
| `--version` | 打印版本号 |
| `--portable` | 便携模式（默认使用程序文件夹内的配置和 data） |
| `--data-dir <路径>` | 指定已有资料库根目录，包含 config.json 和 data 子目录 |
| `--init-profile` | 明确初始化新资料库；不会重建已登记身份但缺失的数据库 |
| `--profile-info` | 只读显示实际资料库位置和状态 |

## 系统要求

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows 10/11 为主要目标平台（发布包只提供 win64）；macOS / Linux 可源码运行，未做发布验证 |
| Python | 3.9 以上（推荐 3.11 ~ 3.13），仅源码运行时需要 |
| 依赖 | `PySide6>=6.6,<6.12`、`numpy>=1.24` |
| 外部工具 | **FFmpeg / ffprobe** 用于入库校验、本地压缩、修复、转码、分集合并等视频操作。GitHub 标准包需另配 |
| 可选 | **Jellyfin 或 Emby** 服务器 + API Key（读库数据、清洗标签、触发全库刷新） |
| 可选 | 本地大模型（Ollama / LM Studio 等 OpenAI 兼容接口），用于 AI 复核 |

可在「设置 → 媒体工具 → FFmpeg 转码设置」指定 FFmpeg，或把 `ffmpeg.exe` 和 `ffprobe.exe` 放进程序目录的 `bin/`。点击「环境自检」核对路径和实际可用的编解码能力。

## 接上你的服务器

程序读库有两种方式，`library_source` 三选一：

| 值 | 行为 |
| --- | --- |
| `auto`（默认） | 能读到本机库文件就用库文件，读不到再走 API |
| `db` | 只读本地库文件，不依赖服务器在线 |
| `api` | 只走 REST API，库文件不在本机也能用（Emby 推荐） |

几个容易卡住的点：

- **服务端类型留 `auto`**：读 `/System/Info/Public` 的 `ProductName` 自动分辨 Jellyfin 还是 Emby，这个接口不需要 Key
- **API Key 去哪拿**：Jellyfin → 控制台 → 高级 → API 密钥；Emby → 设置 → 高级 → API 密钥。两边认证头相同（`X-Emby-Token`），填一处通用
- **必须指定观看用户**：只有一个账号时自动确认，多个账号要选一个用于画像。标签、画像、AI 缓存按「库 + 用户」隔离，不会串
- **库文件路径留空 = 自动检测**：会扫 Jellyfin 与 Emby 在各平台的默认安装位置，两种库架构（新版 EF Core 的 `jellyfin.db`、旧版与 Emby 的 `library.db`）都能识别
- **远程路径要映射**：API 能读到元数据，不代表本机能操作文件。设置里配好 remote / local 映射再处理本地文件

## 数据存在哪

| 内容 | 位置 |
| --- | --- |
| 配置 | `<数据目录>/config.json` |
| 资料库身份 | `<数据目录>/profile.json`（稳定 ID）；本机选择存在程序目录的 `data-profile.json` |
| 检测与检索事实 | `<数据目录>/data/censor.db`（检测记录、人工标记、检索报告与队列；检测按文件、检索按作品） |
| 喜欢 / 播放快照 | `<数据目录>/data/jellyfin_review.sqlite3` |
| 页面偏好与筛选条件 | `<数据目录>/data/workspace_preferences.json` |
| 复核截图与裁剪图 | `<数据目录>/data/censor_thumbs/` |
| 打标记录、画像缓存 | `<数据目录>/data/smart.db` |
| 删除与替换留痕 | `<数据目录>/data/trash_journal.db` |
| 分集合并归档日志 | `<数据目录>/data/merge_archive_journal.json` |
| 合并原片备份 | `<数据目录>/backups/_merged_originals/<番号>/` |
| 标签清洗备份 | `<数据目录>/data/jellyfin_clean_backup_*.json` |
| 运行错误日志 | `<数据目录>/data/app-error.log` |

检测记录以**文件路径**为单位，检索报告以**规范化作品编号**为单位，所以「检测页数的是文件、替换页数的是作品」，两个数字本来就不必相等。人工标记的权威来源是 `(路径, 文件身份)` 的组合，只改过路径不算同一条记录。

`<数据目录>` 默认是程序文件夹：配置位于 `config.json`，数据库位于 `data/`。整个文件夹移动后，证据图片仍可读取；升级保留配置、`profile.json`、`data/` 和备份。已有外部资料库可通过资料库管理器明确选择，指针仅保存到当前程序的 `data-profile.json`，不再隐式跟随用户 AppData 中的历史全局登记。旧登记与旧 `AppData/` 资料仅作为首次导入选择线索。

开发时使用 `dev-start.bat`，默认读取项目同级的 `JellyfinToolkit-Data/`；后续代码版本可复用同一个长期资料库。`dev-start.bat --profile-info` 可只读核对位置；实验副本可用 `dev-start.bat --data-dir <副本根目录>`。开发启动器和本地指针不进入发布包，环境变量覆盖只对当前进程生效。

同一资料库只允许一个图形程序实例写入。显式目录不存在会报错，只有明确的 `--init-profile` 才初始化新目录；资料库身份存在但数据库丢失时不会自动重建。结构升级或批量修复实验应先复制到独立目录验证。

配置项的完整含义见 [`config.example.json`](config.example.json)，复制成 `config.json` 放进数据目录可做默认值预设。常用的几项：`library_source`（数据来源）、`merge_backup_root`（合并备份放哪，留空就用数据目录）、`ffmpeg_gpu_codec` / `ffmpeg_hardware_accel`（留空 = 自动实测）、`exclude_path_keywords`（哪些目录不参与分析）、`min_video_size_mb`（小于该体积的文件跳过，默认 10）。

## 常见问题

<details>
<summary><b>提示找不到 ffmpeg</b></summary>

三选一：「设置 → 媒体工具 → FFmpeg 转码设置 → 浏览」直接指定；把 `ffmpeg.exe` / `ffprobe.exe` 放进程序目录 `bin/`；或装进系统 PATH。改完点「环境自检」确认。
</details>

<details>
<summary><b>选了硬件编码器，一执行就报错（MFX session / amfrt64.dll / nvenc not found）</b></summary>

这台机器没有对应的显卡或驱动。把编码器改成「自动」，程序会真跑一次编码来确认可用性（不是读 `ffmpeg -encoders` 的编译期列表，那份列表在多数机器上都会虚报 Intel / AMD 硬编可用）；手工选了不可用的，执行时也会回退 `libx264` 并给出提示。
</details>

<details>
<summary><b>用 Emby，播放记录读出来是空的</b></summary>

Emby 把收藏与播放次数放在独立的 `users.db` 里，只给程序库文件是读不到的 —— 这种情况日志会明确说明，而不是把数据当成 0。改用「服务器 API」数据来源即可读到完整行为数据。
</details>

<details>
<summary><b>删掉或合并掉的片子还能找回来吗</b></summary>

能。删除只是移进隔离区并写一条记录，在「任务中心 → 文件备份与删除恢复」里按记录还原；分集合并会先把原片挪到 `backups/_merged_originals/<番号>/`，再合并成单文件，归档日志可按单个文件回滚。目标路径已被新文件占用时会拒绝覆盖并说明冲突。
</details>

<details>
<summary><b>界面中文显示成方块</b></summary>

系统缺中文字体。Linux 上装一套即可：`sudo apt install fonts-noto-cjk`。程序会按平台探测可用字体，但系统一个中文字体都没有时无能为力。
</details>

<details>
<summary><b>AI 复核连不上</b></summary>

AI 功能是可选的，连不上不影响其他功能。默认地址 `http://localhost:11434/v1` 是 Ollama；没装 Ollama 或没拉模型时，把「启用」关掉即可。设置页有「启动本机 Ollama 并重试」按钮，只会启动本机服务，不会替你下载模型。
</details>

## 项目结构

```
jellyfin-toolkit/
├── main.py / main.pyw       # 入口（--doctor / --version / --portable / --data-dir / --init-profile / --profile-info）
├── config.py                # 配置与数据目录解析（跨平台 + 便携模式）
├── version.py               # 版本唯一来源
├── ui/                      # PySide6 界面：19 个页面与公共组件
│   ├── routes.py            #   页面、标签、搜索词和分析范围要求
│   ├── glass.py             #   可中断动效与指针反馈
│   ├── services.py          #   任务管理、共享事件和上下文同步
│   ├── release_filters.py   #   替换页的页内条件编辑器与表头取值菜单
│   └── data_profiles.py     #   资料库选择、初始化与诊断
├── censor/                  # 检测与检索：采样 / 融合 / 人工标记 / 网络检索 / 查询投影
│   ├── release_query.py     #   文件 → 作品投影 + ReleaseQuery（显示/计数/操作共用）
│   └── release_filter.py    #   字段、运算符、取值与规则校验
├── workers/                 # QThread 后台任务（扫描 / 分析 / 转码 / 合并 / 生成字幕…）
├── utils/                   # 与 Qt 解耦的纯逻辑层，可单测
│   ├── library*.py          #   库采集：库文件（两种架构）/ REST API / 统一数据源
│   ├── scoring*.py          #   命中度评分引擎
│   ├── merge*.py            #   分集合并与安全归档、回滚
│   ├── profile_*.py         #   资料库身份、单实例锁、迁移、图片相对引用
│   ├── media_review_query.py#   文件级喜欢/播放解释与作品聚合
│   ├── user_state_store.py  #   快照关系投影（旧 JSON 兼容）
│   ├── task_progress.py     #   任务计数、时间估算和历史记录
│   ├── subtitle_clean.py    #   「有没有字幕」的唯一判定实现
│   └── tools.py             #   外部工具定位 + 硬件能力实测
├── automation/              # 无界面编排流水线（采集 → 评分 → 执行）
├── docs/                    # 使用、架构与契约说明（只放仍然有效的内容）
├── tools/                   # make_icon / make_version_info；dev/ 下是手动脚本（pytest 不收集）
├── scripts/                 # build_release / version_manage / release_flow / verify_release / patch_whisper_encoding
└── tests/                   # pytest（离屏运行，不弹窗）
```

`docs/` 只保留**仍然有效**的说明：怎么用、子系统怎么设计、分层契约是什么。
历次交接日志、审计报告、专项检修记录属于过程产物，随版本归档、不留在仓库里
（避免"文档目录变成变更史"，新读者也能一眼看清哪些结论还有效）。
若需要查历史结论，请向维护者索取对应版本的归档。

## 开发

```bash
pip install -r requirements-dev.txt

pytest -q                              # 全部测试（离屏）
ruff check .                           # 静态检查
python tools/dev/seed_demo.py          # 生成虚构演示库，不需要真实媒体库
python tools/dev/make_screenshots.py   # 重新生成 README 截图
python scripts/build_release.py        # 打包：图标 + 版本资源 + 测试 + PyInstaller + zip + SHA256
python tools/dev/smoke_exe.py          # 验证打包产物真能启动
```

版本号规则与发版流程见 [docs/版本管理.md](docs/版本管理.md)；两条对账命令：`python scripts/version_manage.py status`（版本号一致性）、`python scripts/release_flow.py status`（发行包归档）。约定与红线见 [CONTRIBUTING.md](CONTRIBUTING.md)，改动记录见 [CHANGELOG.md](CHANGELOG.md)。

## 许可

[MIT](LICENSE)。本工具与 Jellyfin 官方无关联，为社区第三方工具。

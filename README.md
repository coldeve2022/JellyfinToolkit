<p align="center">
  <img src="docs/showcase/cover.svg" width="100%" alt="Jellyfin Toolkit · Jellyfin 与 Emby 媒体库整理工具">
</p>

<p align="center"><strong>查重、补字幕、压缩视频、原位换片</strong><br>
把常用步骤存成模板，下次拖入视频就能用。</p>

<p align="center">
  <a href="https://github.com/coldeve2022/JellyfinToolkit/releases/latest"><img src="docs/showcase/download.svg" alt="下载 Windows 版" width="148" align="middle"></a>
  &nbsp; <a href="#快速开始"><strong>快速开始</strong></a> · <a href="#操作演示">操作演示</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/showcase/insight-dark.png">
  <img src="docs/showcase/insight-light.png" width="100%" alt="库概览，展示 1386 条视频、216 项收藏、56 组重复版本，以及分类占比和发行年份分布">
</picture>

<p align="center"><sub>v3.39.0 演示库实拍 · <a href="docs/showcase/insight-light.png">浅色</a> / <a href="docs/showcase/insight-dark.png">深色</a> · <a href="CHANGELOG.md">更新日志</a></sub></p>

<p align="center"><strong>本版亮点</strong>　<a href="#把常用步骤存成自己的流程">流程模板</a> · <a href="#从中断的文件继续">中断续办</a> · <a href="#切换与动效">动效优化</a></p>

## 快速开始

1. 在 [Releases](https://github.com/coldeve2022/JellyfinToolkit/releases/latest) 下载文件名以 **`-win64.zip`** 结尾的压缩包。适用于 Windows 10 / 11 的 64 位系统。
2. 整包解压到可写目录，保留同级的 `_internal` 文件夹，双击 **`JellyfinToolkit.exe`**。
3. 从下面两个入口中选一个，先试一部影片或一个小目录。

| 手头有什么 | 第一步 | 接下来 |
| --- | --- | --- |
| Jellyfin 或 Emby 服务器 | 在 **设置 → 连接** 选择「服务器 API」，填入地址和 API 密钥，点「连接并读取用户」 | 选观看账号，点「保存并选择范围」→「保存并扫描」。在库概览查看重复组和收藏 |
| 本地视频或一个下载目录 | 按 <kbd>Ctrl</kbd> + <kbd>K</kbd> 搜索 **字幕缺失检测**，回车打开，拖入文件夹 | 点「开始扫描」，核对缺字幕的影片。要检查已有字幕的语言和时间轴，改选「字幕盘点」 |

**从旧版升级**　先退出旧版并备份原资料库。将新版解压到新目录，在资料库管理器中选回原目录，核对收藏、任务记录和备份位置。[查看数据位置](#数据存在哪)

## 从片库里找出值得保留的版本

一次扫描就能接着做两件事。点 **核对重复版本** 比较同一作品的文件，或点 **生成喜好画像**，从收藏和观看记录里找出可能喜欢的未看片。

| 喜好画像 | 快速打标 |
| --- | --- |
| <a href="docs/showcase/profile-dark.png"><img src="docs/showcase/profile-dark.png" alt="深色喜好画像，按常看演员展示收藏和观看次数"></a> | <a href="docs/showcase/review-light.png"><img src="docs/showcase/review-light.png" alt="浅色快速打标，按内容标签筛选，查看推荐依据和封面"></a> |
| 看常看的演员、类型和年份，打开「未看推荐」挑片。[浅色原图](docs/showcase/profile-light.png) | 按标签筛选，逐部选择喜欢、保留或暂存。[深色原图](docs/showcase/review-dark.png) |

## 操作演示

### 把常用步骤存成自己的流程

按 <kbd>Ctrl</kbd> + <kbd>K</kbd> 搜 **我的流程**，或打开 **自动化工作台 → 我的流程**。从配对、入库打标、压缩、校验、字幕盘点、生成待审字幕和清理预览中勾选需要的步骤，页面下方会显示执行顺序。

第一次可以试试 **压缩 + 字幕盘点**。工具会自动勾选必需的校验。输入名称，勾选「用作侧栏拖入默认流程」，点「保存模板」。

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/showcase/workflow-light.png">
  <img src="docs/showcase/workflow.gif" width="100%" alt="在我的流程勾选步骤、查看执行顺序并保存侧栏默认模板的实际操作">
</picture>

**拖到哪里，决定用哪套步骤。** 拖到侧栏「自动化工作台」使用已保存的默认模板。拖到「我的流程」页面使用当前勾选的步骤，适合临时调整一次。先看计划，涉及换片、压缩、安装字幕或移入隔离区时，再确认具体文件。

[浅色界面](docs/showcase/workflow-light.png) · [深色界面](docs/showcase/workflow-dark.png) · [步骤组合与中断恢复](docs/新片入库.md#保存流程和续办)

### 从中断的文件继续

按 <kbd>Ctrl</kbd> + <kbd>K</kbd> 搜 **续办**，或进入 **新片入库 → 继续批次 → 中断待续办**。也可以把相同文件按原模板再次拖入，打开已保存的批次。每个批次保留创建时的步骤，之后修改模板只影响新批次。

本地压缩按文件记录进度。续办时会核对成片、原件和备份，跳过已完成项。中断时正在编码的那一个视频从头编码。

<details>
<summary><strong>看一次实际续办</strong>　8 集视频查到第 3 集时停止，重新打开后找出 4 集缺字幕的影片</summary>

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/showcase/resume.png">
  <img src="docs/showcase/resume.gif" width="100%" alt="搜索续办，打开已处理 3 项的字幕检查批次，继续盘点共 8 集，其中 4 集缺字幕">
</picture>

[查看中断时的清单](docs/showcase/resume.png) · [查看续办演示](docs/showcase/resume.gif)

</details>

### 按这次的任务选择步骤

按 <kbd>Ctrl</kbd> + <kbd>K</kbd>，输入 **LTX**，回车打开 **自动化工作台 → 新片入库**。要压小一批文件，直接选「单独压缩」。已经处理过的批次，可以从校验、字幕复核或收尾接着做。

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/showcase/workbench.png">
  <img src="docs/showcase/workbench.gif" width="100%" alt="从新手引导搜索 LTX，打开新片入库，切换单独压缩、文件校验和字幕盘点">
</picture>

[查看静态界面](docs/showcase/workbench.png) · [查看完整演示](docs/showcase/workbench.gif) · [入库与恢复指南](docs/新片入库.md)

| 目标 | 在工作台中怎么做 |
| --- | --- |
| 只想知道哪些新片有旧版 | 选 **配对入库 → 只做配对，导出清单**。逐行看编号、体积、时长和处理依据 |
| 保留原画质换片 | 选 **入库 → 校验**。需要字幕时选 **入库 → 校验 → 字幕** |
| 只压缩本地视频 | 选 **单独压缩**，用 FFmpeg 预检 MP4 或 MKV，确认后执行。保留原件备份，实际节省低于 10% 时保留原片 |
| 复查一批文件 | 选 **文件校验**，用 ffprobe 读取视频流、编码、分辨率和时长，并在六个位置抽样检查文件数据 |
| 想知道哪些字幕值得复核 | 选 **字幕盘点**，检查 SRT、ASS、SSA、VTT 和内嵌轨道，筛出需要补齐的文件 |
| 接着处理之前的批次 | 选 **继续批次**，按步骤筛选。清理前逐项核对，将符合条件的副本移到可恢复隔离区 |

<details>
<summary><strong>展开入库清单，看同编号、多候选和新片分别如何处理</strong></summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/showcase/intake-dark.png">
  <img src="docs/showcase/intake-light.png" width="100%" alt="新片核对清单中的替换旧版、新片打标、疑似重复和同尺寸跳过，8 项中选中 5 项">
</picture>

同编号先列入候选。一个编号有多个旧版时，点「核对旧版」指定目标。已由 Jellyfin 登记的新片可以单独打标。下载中的文件会跳过。

原位入库使用**指定的本地 Jellyfin EF 数据库**。先选择旧片所在的库范围，按[入库指南](docs/新片入库.md)确认标签、停服并备份。换片沿用原路径，随后核对条目 ID、用户播放记录、NFO 和文件大小。

</details>

### 只给选中的几集补字幕

这组演示片共 12 集，扫描发现 7 集缺字幕。选中其中 3 集，点 **发送选中 3 项**。批量生成页会列出这 3 个文件，核对格式和输出目录后再点「开始生成」。

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/showcase/subtitles.png">
  <img src="docs/showcase/subtitles.gif" width="100%" alt="字幕缺失检测实录，扫描文件夹，选中三集，发送到批量生成字幕页并返回原清单">
</picture>

[查看静态清单](docs/showcase/subtitles.png) · [查看完整演示](docs/showcase/subtitles.gif) · [配置 Faster-Whisper](docs/第三方工具集成.md)

### 日志滚动时，进度留在眼前

按 <kbd>Ctrl</kbd> + <kbd>J</kbd> 打开 **任务中心**。下图的演示任务正在处理第 8 集，已完成 7 / 12 集。预计时间根据成功项的耗时计算，样本不足时显示「未知」。取消勾选「跟随日志」，就能停下来读某一条记录。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/showcase/tasks-dark.png">
  <img src="docs/showcase/tasks-light.png" width="100%" alt="任务中心实拍，使用模拟批次数据展示当前项、完成数、剩余时间估算和本次会话日志">
</picture>

## 更多整理工具

| 场景 | 可用功能 |
| --- | --- |
| 把分成几段的影片合起来 | **分集合并**按作品分组，预览顺序、合并，再选择是否归档原分集 |
| 视频播放卡顿或格式不兼容 | **视频修复转码**检查坏帧和兼容性，按需选择硬件编码 |
| 检查画面与更换版本 | **视频像素化检测**保留抽样截图，人工复核后可转入**替换版本检索**。修复产物可送至**视频版本管理**核对时长和音轨 |
| 校对元数据和播放历史 | **NFO 关联修复**处理改名或转码后的关联文件，**数据库工具**检查表结构和迁移播放记录 |
| 定期检查整个库 | **自动化工作台 → 全库审计**选择检查项目，保存模板，按报告把待处理文件送到对应工具 |

## 切换与动效

页面内容保持原位，选中高亮跟随标签的宽度和位置。连续点击展开与收起时，动画从当前位置接着走。按 <kbd>Ctrl</kbd> + <kbd>B</kbd> 收起侧栏，任务中心图标上的状态点会提示你还有任务在运行。

在 **设置 → 外观** 切换深浅色，或开启「减少动态效果」让正在播放的反馈立即停止。点保存后，下次启动沿用你的选择。

## 环境自检

打开 **设置 → 媒体工具 → 工具位置**，按需配置并点击「环境自检」。Windows 包自带应用运行环境，以下媒体工具和模型由使用者另配。

| 想使用的功能 | 准备这些工具 |
| --- | --- |
| 文件校验、字幕盘点、压缩、转码、合并 | 将 `ffmpeg.exe` 和 `ffprobe.exe` 放进程序目录的 `bin/`，或在工具位置指定路径 |
| 批量生成字幕 | Faster-Whisper / TransWithAI 的 `infer.exe` 与本地模型 |
| 画面修复 | Lada 的 `lada-cli.exe` 与配套权重 |
| 映简压缩 | 在媒体工具下配置映简 CLI 和 catalogue。本地压缩可直接用 FFmpeg |

[第三方工具配置](docs/第三方工具集成.md) · [源码启动与命令行自检](docs/使用指南.md#从源码运行)

## 常见问题

<details>
<summary><strong>怎样切换模板，或恢复原来的侧栏拖入方式？</strong></summary>

在「我的流程」的名称下拉框选择模板。取消「用作侧栏拖入默认流程」后保存，侧栏就会恢复为新片配对。全库审计仍使用原有的 JSON 模板。按 <kbd>Alt</kbd> + <kbd>←</kbd> 可返回上一页。

</details>

<details>
<summary><strong>NAS 里的文件怎样在本机处理？</strong></summary>

在「设置 → 连接」为服务器目录和本机挂载目录建立路径映射，先用一部影片验证。Emby 的观看记录建议通过服务器 API 读取，并选中对应观看账号。

</details>

<details>
<summary><strong>工具路径、硬件编码或中文显示遇到问题怎么办？</strong></summary>

先用环境自检核对 FFmpeg 和 ffprobe 的实际路径。硬件编码选「自动」，让工具实测本机能力。源码环境中中文显示为方块时，安装系统中文字体，例如 Noto Sans CJK。

</details>

<details>
<summary><strong>从哪里恢复暂存的影片和入库备份？</strong></summary>

打开「任务中心 → 文件备份与删除恢复」，按记录还原隔离文件。入库变更在原批次的「批次 → 撤回本批变更…」处理。若已隔离文件，先恢复隔离项，再按[恢复步骤](docs/新片入库.md#批次与恢复)核对和撤回。

</details>

## 数据与隐私

### 数据存在哪

默认放在程序目录，也可选择外部资料库。备份时一起保留 `config.json`、`profile.json`、`data/` 和备份目录。详细位置见[资料库目录](docs/使用指南.md#资料库目录)。

连接服务器、联网检索和 AI 复核会使用对应服务。提交问题时请隐去服务器地址、密钥和媒体路径。新片批次可从「批次」菜单导出脱敏报告。

---

[使用与开发参考](docs/使用指南.md) · [提交问题](https://github.com/coldeve2022/JellyfinToolkit/issues/new/choose) · [贡献指南](CONTRIBUTING.md) · [安全反馈](SECURITY.md) · [MIT 许可](LICENSE)

Jellyfin Toolkit 是由社区维护的独立项目。

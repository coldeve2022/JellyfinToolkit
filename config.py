"""Jellyfin Toolkit 配置管理 — 统一所有工具的配置入口。

数据目录策略（跨平台、可移植）：
- 冻结(exe)运行：默认写入用户数据目录（Windows ``%APPDATA%\\JellyfinToolkit``，
  macOS ``~/Library/Application Support/JellyfinToolkit``，Linux ``$XDG_CONFIG_HOME``
  或 ``~/.config/JellyfinToolkit``）；
- 便携模式：程序目录存在空文件 ``portable.txt`` 时，数据写到程序目录下的 ``AppData/``，
  整个文件夹可以拷到 U 盘直接跑；
- 源码运行：默认写项目目录，便于开发；
- 环境变量 ``JELLYFIN_TOOLKIT_DATA_DIR`` 优先级最高（CI / 测试用）。

配置里任何「本机专属」的值都不得作为默认值：默认值必须能在任意一台干净机器上
直接跑通，用户自己的路径一律由用户在设置页填写。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, List, Optional

from version import APP_ID
from utils.media_types import DEFAULT_VIDEO_EXTENSIONS, DEFAULT_SUBTITLE_EXTENSIONS

# ── 默认配置 ────────────────────────────────────────────────
# 注意：下列默认值**不得**出现盘符、用户目录、特定硬件型号。
DEFAULT_CONFIG: dict[str, Any] = {
    # 媒体库数据源（Jellyfin / Emby 通用）
    #   library_source: auto = 有可读的库文件就用库文件，否则走服务器 API
    #                   db   = 只读本地数据库（jellyfin.db / library.db）
    #                   api  = 只走 REST API（Emby 或服务器在别的机器时推荐）
    "library_source": "auto",
    #   server_type: auto / jellyfin / emby —— 留 auto 时由 /System/Info/Public 自动识别
    "server_type": "auto",
    # 数据库路径留空 = **自动检测**本机常见安装位置（Jellyfin / Emby 都扫）。
    # 不能写成某个固定盘符：别人机器上没那个盘，功能会直接失效。
    "jellyfin_db_path": "",
    "jellyfin_data_dir": "",
    "jellyfin_user_id": "",
    "library_path_mappings": [],
    "library_scope_ids": [],
    "library_scope_paths": [],
    "library_scope_confirmed": False,
    "library_scope_catalog": [],
    "library_scope_source": "",
    "uncensored_keywords": [
        "fc2", "1pondo", "carib", "10mu", "pacopaco", "heydouga",
        "tokyo hot", "tokyohot", "heyzo", "muramura", "luxu", "gachinco",
        "无码", "流出", "破解", "uncensored", "hack", "decensored"
    ],
    "subtitle_extensions": list(DEFAULT_SUBTITLE_EXTENSIONS),
    "video_extensions": list(DEFAULT_VIDEO_EXTENSIONS),
    "min_video_size_mb": 10,
    "theme": "light",
    "reduce_motion": False,
    # "" = 自动探测本机真正可用的编码器（推荐）；也可显式写 h264_nvenc / h264_amf / h264_qsv / libx264
    "ffmpeg_gpu_codec": "",
    # "" = 自动；可选 cuda / dxva2 / d3d11va / qsv / vaapi / videotoolbox / none
    "ffmpeg_hardware_accel": "",
    "transcode_crf": 23,
    # 单文件 ffmpeg 处理超时（秒）：超过则 kill 并保留原文件（防损坏文件无限挂起）
    "ffmpeg_timeout": 900,
    "restored_suffix_marker": "restored",
    # 版本替换成功后，把状态标签（有码/薄码/无码…）统一改成「无码破解」：
    # NFO 与 Jellyfin 两边都同步，只动状态标签，其它标签原样保留。
    "sync_uncensored_tags": True,
    # 清理范围：路径含以下关键词的目录默认不参与分析。留空表示不过滤
    "exclude_path_keywords": [],
    # 评分阈值（百分比）：命中度 >= 此 -> 可能喜欢；<= 此 -> 建议删除
    "score_th_keep": 55,
    "score_th_delete": 25,
    # 增强匹配（可对比前后）：相似锚点 + 题材共现 + AI 语义注入 + 反馈循环。默认开
    "enhance_match": True,
    # 评分引擎：v2 = 分桶画像+置信度加权+邻域传播（默认，更准）；
    #          v1 = 基础命中度（保留用于对比优化前后）
    "engine": "v2",
    # 新手引导是否已完成（首次运行自动进入）
    "onboarding_done": False,
    # 本地 LLM 二次校验（OpenAI 兼容，如 Ollama/LM Studio）。默认启用
    "ai_enabled": True,
    "ai_base_url": "http://localhost:11434/v1",
    "ai_model": "qwen3:8b",
    "ai_key": "",
    # 媒体服务器 REST API 同步（清洗脏标签 / 触发全库刷新 / API 采集）。
    # Jellyfin 与 Emby 用同一套接口与同一个认证头，填 API Key 后两者都能用
    "jellyfin_server": "http://localhost:8096",
    "jellyfin_api_key": "",
    # 分集合并
    "merge_ffmpeg_path": "",
    "yj_cli": "",
    "yj_catalogue": "",
    "merge_output_container": "mp4",
    "merge_original_subfolder": "_merged_originals",
    # 确认替换后的备份根目录（建议指向大容量盘）。
    # 留空 = 自动回退到数据目录下的 backups/（永远可写，不需要额外盘符）
    "merge_backup_root": "",
    # 替换原分集时，是否把合并文件从「番号 合并.mp4」改名为「番号.mp4」
    "merge_rename_to_number": True,
    "merge_dup_frame_count": 9,
    "merge_dup_hash_distance": 10,
    "merge_dup_sim_threshold": 0.8,
    "merge_max_parts": 20,
    "merge_min_part_seconds": 3.0,
    "merge_timeout_per_file": 3600,

    # ── 批量生成字幕（第三方 Faster-Whisper / TransWithAI 工具）──────────
    # 这些字段都**不指向任何具体路径**：留空表示"自动探测"或"沿用工具默认"。
    # 真正可用的取值由 utils.whisper_tool.probe() 读工具自己的 --help 得出，
    # 所以换一个版本/换一台机器都不需要改代码。
    "whisper_tool_path": "",              # infer.exe 或其所在目录；留空 = 自动探测
    "whisper_model": "",                  # 留空 = 用工具自带模型（models/ 目录）
    "whisper_device": "cuda",             # cuda / cpu / auto
    "whisper_compute_type": "",           # 留空 = 工具默认（如 float16 / int8）
    "whisper_language": "",               # 留空 = 不指定（工具不支持的版本会自动跳过）
    "whisper_sub_formats": "srt",         # srt,vtt,txt,lrc 任意组合
    "whisper_audio_suffixes": "",         # 留空 = 复用主程序视频扩展名 + 常见音频扩展名
    "whisper_output_dir": "",             # 留空 = 与视频同目录
    "whisper_overwrite": True,
    "whisper_batching": True,             # 显存不足时关掉
    "whisper_batch_size": 8,
    "whisper_max_batch_size": 0,          # 0 = 工具默认（8）
    "whisper_generation_config": "",      # 高级：generation_config.json5 的路径
    "whisper_vad_threshold": 0.0,         # 0 = 工具默认（0.5）
    "whisper_merge_segments": None,       # null = 不指定；true/false = 显式覆盖
    "whisper_cleanup": True,              # 生成后做去重 / 长句拆分
    "whisper_cleanup_max_duration": 20.0, # 单条字幕最长秒数
    "whisper_cleanup_similarity": 0.88,   # 相邻两条视为重复的相似度阈值

    # ── 画面修复（第三方 Lada）─────────────────────────────────────
    "lada_cli_path": "",                  # lada-cli.exe 或其所在目录；留空 = 自动探测
    "lada_device": "cuda:0",              # 取值以工具 --list-devices 为准
    "lada_encoding_preset": "",           # 留空 = 用 Lada 默认（hevc-nvidia-gpu-hq）
    "lada_detection_model": "",           # 留空 = 用 Lada 默认（v4-fast）
    "lada_restoration_model": "",         # 留空 = 用 Lada 默认（basicvsrpp-v1.2）
    "lada_max_clip_length": 0,            # 0 = 用 Lada 默认（180 帧）
    "lada_fp16": True,                    # 省显存、现代 GPU 上通常更快
    "lada_detect_face_mosaics": False,    # 检测并跳过面部马赛克（v3+ 模型支持）
    "lada_mp4_fast_start": False,
    "lada_output_dir": "",                # 留空 = 与视频同目录
    "lada_output_pattern": "{orig_file_name}.restored.mp4",
    "lada_temp_dir": "",                  # 留空 = 输出目录下的 _tmp
    "lada_parallel_workers": 1,           # 并发数；显存不够就保持 1
    # 绑核：auto = 自动探测 P 核（Intel 混合架构才有效，别的 CPU 自动退回全部核心）；
    # off = 交给系统调度；custom = 用下面的核心列表，如 "0-11"
    "lada_cpu_affinity": "auto",
    "lada_cpu_affinity_cores": "",
    "lada_validate_output": True,         # 产出后用 ffprobe 校验时长，防"静默产出坏文件"
    # 显存门控：占用超过高水位就暂缓启动新任务，低于低水位再继续。
    # 默认关 —— 开着会让任务"看起来停住了"，新用户容易困惑；
    # 默认阈值按 12GB 显卡推算，界面上有「按本机显卡推荐」按钮可一键换算。
    "lada_vram_gate": False,
    "lada_vram_high": 10.5,
    "lada_vram_low": 8.5,

    # ── 有码检测：证据融合（见 censor/ 包）──────────────────────────
    # 启用的检测器（按名字，来自 censor.registry）。顺序不重要，优先级写在注册表里
    "censor_detectors": [
        "series.rules", "filename.rules", "nfo.tags", "server.tags", "visual.mosaic_cv",
    ],
    # 关掉就不再抽帧，只用元数据（秒级出结果，但不能证明"文件里到底有没有码"）
    "censor_visual_enabled": True,
    # 每部片抽多少帧做画面检测。60 帧 / 3.6 小时片约 17 秒；调大更准也更慢
    "censor_frame_samples": 60,
    # 复核界面最多展示几帧候选
    "censor_candidates": 18,
    # 并行检测几部片。纯 I/O + numpy，4~6 一般能吃满机械盘带宽
    "censor_workers": 4,
    "censor_memory_mb": 512,
    "censor_verify_replacements": False,
    "censor_triage_enabled": True,
    "censor_triage_prefixes": ["FC2"],
    "censor_triage_samples": 30,
    "censor_sync_nfo": True,
    "censor_sync_jellyfin": True,
    "censor_sync_create_nfo": True,
    "censor_sync_tag_censored": "有码",
    "censor_sync_tag_uncensored": "无码",
    # 分析分辨率：960x540 是实测的性价比拐点（1280 的管道开销翻倍、精度提升有限）。
    # 再往下调会让马赛克块缩到 8px 以下，直接漏检
    "censor_sample_width": 960,
    "censor_sample_height": 540,
    # 网格检测参数：窗口边长 / 步长 / 块边长搜索范围
    "censor_window": 160,
    "censor_windows": [80, 160, 240],
    "censor_candidate_gap_seconds": 10.0,
    "censor_sampling_timeout": 900.0,
    "censor_min_step": 2.0,
    "censor_row_step": 2,
    "censor_min_chunks": 5,
    "censor_ratio_cap": 40.0,
    "censor_stride": 120,
    "censor_min_block": 6,
    "censor_max_block": 56,
    "censor_edge_threshold": 1.5,
    "censor_min_coverage": 0.6,
    "censor_min_phase_consistency": 0.7,
    "censor_min_ratio": 3.0,
    # 达到强阈值 → 自动判有码；达到复核阈值 → 进人工队列
    # 只有分数很高的才自动判"有码"，其余一律进人工复核 —— 宁可多看一眼，不要误判
    "censor_strong_score": 32.0,
    "censor_review_score": 6.0,

    # ── 无码版本网络检索（见 censor/releases/）────────────────────────
    # 总开关：关掉后【无码版本】列显示"未查"，扫描也不再自动去查
    "release_enabled": True,
    # 启用的检索源（注册名来自 censor/releases/__init__.py），按优先级排序
    "release_sources": ["javdb", "javbus", "supjav"],
    # Supjav 默认**站内优先**：用独立浏览器会话读站内搜索与详情页（只取文字元数据）。
    # 站内被 Cloudflare 拦时退到搜索引擎索引（site:supjav.com <番号>）；
    # index 模式是旧的"只查索引"兼容行为
    "release_supjav_engines": ["bing", "duckduckgo"],
    "release_supjav_mode": "auto",
    # 检索走哪个代理。留空 = 自动（环境变量 → Windows 系统代理 → 直连）
    "release_proxy": "",
    # Cloudflare 旁路服务（FlareSolverr 兼容，形如 http://127.0.0.1:8000）。
    # 留空 = 不走旁路；Supjav 这类站必须配了它才抓得到
    "release_cf_bypass_url": "",
    # 旁路单次等待上限（秒）。Cloudflare 挑战本身要十几秒，给短了必然失败
    "release_bypass_timeout": 45.0,
    "release_timeout": 20.0,          # 单次请求超时（秒）
    "release_retries": 2,             # 同一线路重试次数（4xx 不重试）
    "release_min_interval": 1.5,      # 同站两次请求最小间隔（秒），别把站点打挂
    "release_max_requests": 40,       # 单次检索请求上限
    "release_source_workers": 2,
    "release_detail_limit": 4,        # 每个站点最多抓几个条目的详情
    "release_cache_days": 7,          # 检索结果缓存天数
    # 你**确认「有码」**之后自动去查无码版（算法猜的"疑似有码"不会触发）；
    # 关掉则只能在「② 找替换」里手动点
    # 标记「有码」后**不自动联网检索**：只入队，等用户到「找无码版」手动开始。
    # 自动查询会突然弹出浏览器窗口、还可能一口气打出几百个请求，用户以为是卡死。
    "release_auto_lookup": False,
}

PORTABLE_MARKER = "portable.txt"
PORTABLE_ENV = "JELLYFIN_TOOLKIT_PORTABLE"
DATA_DIR_ENV = "JELLYFIN_TOOLKIT_DATA_DIR"


# ── 数据目录解析 ────────────────────────────────────────────
def program_dir() -> Path:
    """程序所在目录（冻结后为 exe 目录，源码模式为项目根）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def portable_mode() -> bool:
    """便携模式：程序目录有 ``portable.txt``，或设置了 ``JELLYFIN_TOOLKIT_PORTABLE``。"""
    if os.environ.get(PORTABLE_ENV):
        return True
    try:
        return (program_dir() / PORTABLE_MARKER).exists()
    except OSError:
        return False


def user_data_root() -> Path:
    """按平台规范给出用户数据根目录。"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        root = Path(xdg) if xdg else Path.home() / ".config"
    return root / APP_ID


def _resolve_base_dir() -> Path:
    """决定配置/数据根目录。优先级：环境变量 > 便携模式 > 平台规范/项目目录。"""
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()
    # Ordinary releases own their local data; only an explicit per-install
    # pointer may select an external profile. Global legacy selection is a UI
    # import hint and must never affect import-time config reads.
    from utils.profile_runtime import read_local_pointer
    from utils.data_profile import ProfileError
    try:
        selected = read_local_pointer(program_dir())
    except ProfileError:
        selected = None  # Startup displays the invalid-pointer error before writes.
    return selected or program_dir()

BASE_DIR = _resolve_base_dir()
CONFIG_FILE = BASE_DIR / "config.json"
DATA_DIR = BASE_DIR / "data"


def set_data_root(root: str | Path, *, rebind_modules: bool = True) -> Path:
    """运行时重定向数据根目录，并把已导入模块里绑定的旧值一起换掉。

    很多模块用 ``from config import DATA_DIR``，属于**导入期绑定**；
    只改 ``config.DATA_DIR`` 对它们无效。这里按对象身份（identity）遍历
    ``sys.modules``，把仍然指向旧对象的同名属性重绑到新路径。

    Returns:
        新的数据根目录
    """
    global BASE_DIR, CONFIG_FILE, DATA_DIR
    old = {"BASE_DIR": BASE_DIR, "CONFIG_FILE": CONFIG_FILE, "DATA_DIR": DATA_DIR}

    new_base = Path(root).expanduser().resolve()
    BASE_DIR = new_base
    CONFIG_FILE = new_base / "config.json"
    DATA_DIR = new_base / "data"
    new = {"BASE_DIR": BASE_DIR, "CONFIG_FILE": CONFIG_FILE, "DATA_DIR": DATA_DIR}

    if rebind_modules:
        for module in list(sys.modules.values()):
            namespace = getattr(module, "__dict__", None)
            if not isinstance(namespace, dict):
                continue
            for name, old_value in old.items():
                if namespace.get(name) is old_value:
                    namespace[name] = new[name]
    return DATA_DIR


def used_configured_data_dir() -> bool:
    """当前数据目录是否来自环境变量覆盖（用于界面提示）。"""
    return bool(os.environ.get(DATA_DIR_ENV))


# ── 配置收敛 / 自愈 ─────────────────────────────────────────
_DRIVE_RE = re.compile(r"^([A-Za-z]):([\\/]|$)")


def _drive_exists(path: str) -> bool:
    """Windows 盘符路径是否可达。

    **非 Windows 一律返回 True（即"不判断"）**：POSIX 上"带盘符的路径"只是一个
    叫 "C:" 之类的普通相对目录名，根本无从判断它是否"失效"。替用户做决定的风险是
    **把填好的配置静默清掉**，比留着不管糟得多；真读不到时
    ``utils.library_source.resolve()`` 会给出明确提示并回退到服务器 API。
    """
    match = _DRIVE_RE.match(path.strip())
    if not match:
        return True
    if sys.platform != "win32":
        return True
    return Path(f"{match.group(1).upper()}:\\").exists()


def _coerce_config(data: dict) -> dict:
    """把磁盘 JSON 里的值收敛到期望类型；非法值回退到默认。

    注意 ``out`` 必须是 ``DEFAULT_CONFIG`` 的**深拷贝**：`dict(DEFAULT_CONFIG)` 只
    复制了外层，里面的 list 仍与默认值共享同一个对象。随后 ``load()`` 把这些
    共享 list 直接装进 ``ToolkitConfig``，于是任何一次
    ``cfg.uncensored_keywords.append(...)`` 都会**永久污染进程级的默认值** ——
    连"恢复默认设置"按钮都会读到被污染的值。
    """
    out = copy.deepcopy(DEFAULT_CONFIG)
    for key, default in DEFAULT_CONFIG.items():
        value = data.get(key)
        if value is None:
            continue
        if key == "whisper_merge_segments":
            out[key] = value if isinstance(value, bool) else None
        elif key == "library_scope_catalog":
            out[key] = [entry for entry in value if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("name"), str) and isinstance(entry.get("paths"), list)] if isinstance(value, list) else []
        elif key == "library_path_mappings":
            out[key] = [
                {"remote": str(entry["remote"]).strip(), "local": str(entry["local"]).strip()}
                for entry in value if isinstance(entry, dict)
                and isinstance(entry.get("remote"), str) and entry["remote"].strip()
                and isinstance(entry.get("local"), str) and entry["local"].strip()
            ] if isinstance(value, list) else []
        elif key == 'censor_triage_prefixes':
            out[key] = list(dict.fromkeys(x.strip().upper() for x in value
                if isinstance(x, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}', x.strip())))[:20] if isinstance(value, list) else list(default)
        elif key == 'censor_windows':
            out[key] = sorted(set(x for x in value if isinstance(x, int)
                                  and not isinstance(x, bool) and 16 <= x <= 512)) if isinstance(value, list) else list(default)
        elif isinstance(default, bool):
            out[key] = value if isinstance(value, bool) else default
        elif isinstance(default, int):
            try:
                out[key] = int(value)
            except (TypeError, ValueError, OverflowError):
                out[key] = default
        elif isinstance(default, list):
            out[key] = [str(x) for x in value] if isinstance(value, list) else default
        elif isinstance(default, float):
            try:
                out[key] = float(value)
                if not math.isfinite(out[key]):
                    out[key] = default
            except (TypeError, ValueError, OverflowError):
                out[key] = default
        else:
            out[key] = value if isinstance(value, str) else default
    bounds = {
        "min_video_size_mb": (0, 1_000_000), "score_th_keep": (1, 100),
        "score_th_delete": (0, 99), "transcode_crf": (0, 51),
        "ffmpeg_timeout": (1, 86400), "merge_timeout_per_file": (1, 86400),
        "merge_max_parts": (2, 1000), "merge_min_part_seconds": (0.0, 86400.0),
        "merge_dup_frame_count": (1, 1000), "merge_dup_hash_distance": (0, 64),
        "merge_dup_sim_threshold": (0.0, 1.0), "whisper_batch_size": (1, 512),
        "whisper_max_batch_size": (0, 512), "whisper_vad_threshold": (0.0, 1.0),
        "whisper_cleanup_max_duration": (0.1, 86400.0),
        "whisper_cleanup_similarity": (0.0, 1.0), "lada_parallel_workers": (1, 64),
        "lada_max_clip_length": (0, 1_000_000), "lada_vram_high": (0.1, 1024.0),
        "lada_vram_low": (0.0, 1024.0),
        "censor_frame_samples": (6, 600), "censor_candidates": (1, 20),
        "censor_workers": (1, 16),
        "censor_triage_samples": (24, 120),
        "censor_memory_mb": (64, 8192),
        "censor_sample_width": (320, 3840), "censor_sample_height": (180, 2160),
        "censor_window": (48, 512), "censor_stride": (16, 512),
        "censor_min_block": (4, 64), "censor_max_block": (8, 128),
        "censor_min_phase_consistency": (0.0, 1.0),
        "release_timeout": (3.0, 300.0), "release_retries": (0, 5),
        "release_bypass_timeout": (5.0, 300.0),
        "release_min_interval": (0.0, 60.0), "release_max_requests": (1, 400),
        "release_source_workers": (1, 3),
        "release_detail_limit": (1, 20), "release_cache_days": (0, 3650),
        "censor_min_coverage": (0.0, 1.0), "censor_min_ratio": (1.0, 1000.0),
        "censor_strong_score": (1.0, 1000.0), "censor_review_score": (0.0, 1000.0),
        "censor_candidate_gap_seconds": (0.0, 86400.0),
        "censor_sampling_timeout": (0.1, 86400.0),
        "censor_min_step": (0.0, 255.0), "censor_row_step": (1, 32),
        "censor_min_chunks": (4, 32), "censor_ratio_cap": (1.0, 1000.0),
    }
    for key, (low, high) in bounds.items():
        out[key] = max(low, min(high, out[key]))
    for key in ('censor_sync_tag_censored', 'censor_sync_tag_uncensored'):
        value = out[key].strip()
        out[key] = value if value and len(value) <= 64 and not any(ord(c) < 32 for c in value) else DEFAULT_CONFIG[key]
    # Upgrade only the former default pair; mixed/custom mappings remain user-owned.
    if (out['censor_sync_tag_censored'], out['censor_sync_tag_uncensored']) == ('像素化:有', '像素化:未见'):
        for key in ('censor_sync_tag_censored', 'censor_sync_tag_uncensored'):
            out[key] = DEFAULT_CONFIG[key]
    if out['censor_sync_tag_censored'].casefold() == out['censor_sync_tag_uncensored'].casefold():
        for key in ('censor_sync_tag_censored', 'censor_sync_tag_uncensored'):
            out[key] = DEFAULT_CONFIG[key]
    out["score_th_delete"] = min(out["score_th_delete"], out["score_th_keep"] - 1)
    out["lada_vram_low"] = min(out["lada_vram_low"], max(0.0, out["lada_vram_high"] - 0.1))
    for key, choices in {"library_source": {"auto", "db", "api"},
                         "server_type": {"auto", "jellyfin", "emby"},
                         "engine": {"v1", "v2"}, "theme": {"dark", "light"},
                         "lada_cpu_affinity": {"auto", "off", "custom"},
                         # Supjav 三种检索方式：手改成别的值会让 supjav.search
                         # 走不可预期分支，所以在这里就收回到默认值
                         "release_supjav_mode": {"auto", "direct", "index"}}.items():
        if out[key] not in choices:
            out[key] = DEFAULT_CONFIG[key]
    return out


def heal_config(data: dict) -> tuple[dict, list[str]]:
    """把「换台机器就失效」的配置项就地自愈，返回 (配置, 说明列表)。

    目前处理：
    - 备份根目录指向的盘符在本机不存在 → 清空，回退到数据目录；
    - 数据库路径 / 数据目录指向的盘符在本机不存在 → 清空，交给「自动检测」重新定位。
    """
    notes: list[str] = []
    backup_root = str(data.get("merge_backup_root") or "").strip()
    if backup_root and not _drive_exists(backup_root):
        data["merge_backup_root"] = ""
        notes.append(
            f"配置里的备份根目录 {backup_root} 在本机不存在，已改为数据目录下的 backups/")
    for key, label in (("jellyfin_db_path", "数据库路径"),
                       ("jellyfin_data_dir", "数据目录")):
        value = str(data.get(key) or "").strip()
        if value and not _drive_exists(value):
            data[key] = ""
            notes.append(f"配置里的{label} {value} 所在盘符在本机不存在，已清空并改为自动检测")
    return data, notes


def _read_config_file() -> dict:
    """Only an absent file is a new profile. Never equate other errors with {}."""
    try:
        with CONFIG_FILE.open("r", encoding="utf-8-sig") as stream:
            data = json.load(stream)
        if not isinstance(data, dict):
            raise ValueError("配置顶层必须是 JSON 对象")
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError, RecursionError) as exc:
        raise OSError(
            f"无法读取配置文件（{type(exc).__name__}），已阻止覆盖。"
            f"请检查文件内容与权限，修复后重启。\n{CONFIG_FILE}"
        ) from exc


@dataclass
class ToolkitConfig:
    """全局配置数据类，支持 JSON 持久化。"""
    library_source: str = DEFAULT_CONFIG["library_source"]
    server_type: str = DEFAULT_CONFIG["server_type"]
    jellyfin_db_path: str = DEFAULT_CONFIG["jellyfin_db_path"]
    jellyfin_data_dir: str = DEFAULT_CONFIG["jellyfin_data_dir"]
    jellyfin_user_id: str = DEFAULT_CONFIG["jellyfin_user_id"]
    library_path_mappings: List[dict] = field(default_factory=list)
    library_scope_ids: List[str] = field(default_factory=list)
    library_scope_paths: List[str] = field(default_factory=list)
    library_scope_confirmed: bool = False
    library_scope_catalog: List[dict] = field(default_factory=list)
    library_scope_source: str = ""
    uncensored_keywords: List[str] = field(default_factory=lambda: list(DEFAULT_CONFIG["uncensored_keywords"]))
    subtitle_extensions: List[str] = field(default_factory=lambda: list(DEFAULT_CONFIG["subtitle_extensions"]))
    video_extensions: List[str] = field(default_factory=lambda: list(DEFAULT_CONFIG["video_extensions"]))
    min_video_size_mb: int = DEFAULT_CONFIG["min_video_size_mb"]
    theme: str = DEFAULT_CONFIG["theme"]
    reduce_motion: bool = DEFAULT_CONFIG["reduce_motion"]
    ffmpeg_gpu_codec: str = DEFAULT_CONFIG["ffmpeg_gpu_codec"]
    ffmpeg_hardware_accel: str = DEFAULT_CONFIG["ffmpeg_hardware_accel"]
    transcode_crf: int = DEFAULT_CONFIG["transcode_crf"]
    ffmpeg_timeout: int = DEFAULT_CONFIG["ffmpeg_timeout"]
    restored_suffix_marker: str = DEFAULT_CONFIG["restored_suffix_marker"]
    sync_uncensored_tags: bool = DEFAULT_CONFIG["sync_uncensored_tags"]
    exclude_path_keywords: List[str] = field(default_factory=lambda: list(DEFAULT_CONFIG["exclude_path_keywords"]))
    score_th_keep: int = DEFAULT_CONFIG["score_th_keep"]
    score_th_delete: int = DEFAULT_CONFIG["score_th_delete"]
    enhance_match: bool = DEFAULT_CONFIG["enhance_match"]
    engine: str = DEFAULT_CONFIG["engine"]
    onboarding_done: bool = DEFAULT_CONFIG["onboarding_done"]
    ai_enabled: bool = DEFAULT_CONFIG["ai_enabled"]
    ai_base_url: str = DEFAULT_CONFIG["ai_base_url"]
    ai_model: str = DEFAULT_CONFIG["ai_model"]
    ai_key: str = DEFAULT_CONFIG["ai_key"]
    jellyfin_server: str = DEFAULT_CONFIG["jellyfin_server"]
    jellyfin_api_key: str = DEFAULT_CONFIG["jellyfin_api_key"]
    merge_ffmpeg_path: str = DEFAULT_CONFIG["merge_ffmpeg_path"]
    yj_cli: str = DEFAULT_CONFIG["yj_cli"]
    yj_catalogue: str = DEFAULT_CONFIG["yj_catalogue"]
    merge_output_container: str = DEFAULT_CONFIG["merge_output_container"]
    merge_original_subfolder: str = DEFAULT_CONFIG["merge_original_subfolder"]
    merge_backup_root: str = DEFAULT_CONFIG["merge_backup_root"]
    merge_rename_to_number: bool = DEFAULT_CONFIG["merge_rename_to_number"]
    merge_dup_frame_count: int = DEFAULT_CONFIG["merge_dup_frame_count"]
    merge_dup_hash_distance: int = DEFAULT_CONFIG["merge_dup_hash_distance"]
    merge_dup_sim_threshold: float = DEFAULT_CONFIG["merge_dup_sim_threshold"]
    merge_max_parts: int = DEFAULT_CONFIG["merge_max_parts"]
    merge_min_part_seconds: float = DEFAULT_CONFIG["merge_min_part_seconds"]
    merge_timeout_per_file: int = DEFAULT_CONFIG["merge_timeout_per_file"]

    # ── 批量生成字幕（第三方工具）──
    whisper_tool_path: str = DEFAULT_CONFIG["whisper_tool_path"]
    whisper_model: str = DEFAULT_CONFIG["whisper_model"]
    whisper_device: str = DEFAULT_CONFIG["whisper_device"]
    whisper_compute_type: str = DEFAULT_CONFIG["whisper_compute_type"]
    whisper_language: str = DEFAULT_CONFIG["whisper_language"]
    whisper_sub_formats: str = DEFAULT_CONFIG["whisper_sub_formats"]
    whisper_audio_suffixes: str = DEFAULT_CONFIG["whisper_audio_suffixes"]
    whisper_output_dir: str = DEFAULT_CONFIG["whisper_output_dir"]
    whisper_overwrite: bool = DEFAULT_CONFIG["whisper_overwrite"]
    whisper_batching: bool = DEFAULT_CONFIG["whisper_batching"]
    whisper_batch_size: int = DEFAULT_CONFIG["whisper_batch_size"]
    whisper_max_batch_size: int = DEFAULT_CONFIG["whisper_max_batch_size"]
    whisper_generation_config: str = DEFAULT_CONFIG["whisper_generation_config"]
    whisper_vad_threshold: float = DEFAULT_CONFIG["whisper_vad_threshold"]
    whisper_merge_segments: Optional[bool] = DEFAULT_CONFIG["whisper_merge_segments"]
    whisper_cleanup: bool = DEFAULT_CONFIG["whisper_cleanup"]
    whisper_cleanup_max_duration: float = DEFAULT_CONFIG["whisper_cleanup_max_duration"]
    whisper_cleanup_similarity: float = DEFAULT_CONFIG["whisper_cleanup_similarity"]

    # ── 画面修复（第三方 Lada）──
    lada_cli_path: str = DEFAULT_CONFIG["lada_cli_path"]
    lada_device: str = DEFAULT_CONFIG["lada_device"]
    lada_encoding_preset: str = DEFAULT_CONFIG["lada_encoding_preset"]
    lada_detection_model: str = DEFAULT_CONFIG["lada_detection_model"]
    lada_restoration_model: str = DEFAULT_CONFIG["lada_restoration_model"]
    lada_max_clip_length: int = DEFAULT_CONFIG["lada_max_clip_length"]
    lada_fp16: bool = DEFAULT_CONFIG["lada_fp16"]
    lada_detect_face_mosaics: bool = DEFAULT_CONFIG["lada_detect_face_mosaics"]
    lada_mp4_fast_start: bool = DEFAULT_CONFIG["lada_mp4_fast_start"]
    lada_output_dir: str = DEFAULT_CONFIG["lada_output_dir"]
    lada_output_pattern: str = DEFAULT_CONFIG["lada_output_pattern"]
    lada_temp_dir: str = DEFAULT_CONFIG["lada_temp_dir"]
    lada_parallel_workers: int = DEFAULT_CONFIG["lada_parallel_workers"]
    lada_cpu_affinity: str = DEFAULT_CONFIG["lada_cpu_affinity"]
    lada_cpu_affinity_cores: str = DEFAULT_CONFIG["lada_cpu_affinity_cores"]
    lada_validate_output: bool = DEFAULT_CONFIG["lada_validate_output"]
    lada_vram_gate: bool = DEFAULT_CONFIG["lada_vram_gate"]
    lada_vram_high: float = DEFAULT_CONFIG["lada_vram_high"]
    lada_vram_low: float = DEFAULT_CONFIG["lada_vram_low"]
    # ── 有码检测 ──
    censor_detectors: List[str] = field(
        default_factory=lambda: list(DEFAULT_CONFIG["censor_detectors"]))
    censor_visual_enabled: bool = DEFAULT_CONFIG["censor_visual_enabled"]
    censor_frame_samples: int = DEFAULT_CONFIG["censor_frame_samples"]
    censor_candidates: int = DEFAULT_CONFIG["censor_candidates"]
    censor_workers: int = DEFAULT_CONFIG["censor_workers"]
    censor_memory_mb: int = DEFAULT_CONFIG["censor_memory_mb"]
    censor_verify_replacements: bool = DEFAULT_CONFIG["censor_verify_replacements"]
    censor_triage_enabled: bool = DEFAULT_CONFIG["censor_triage_enabled"]
    censor_triage_prefixes: List[str] = field(default_factory=lambda: list(DEFAULT_CONFIG['censor_triage_prefixes']))
    censor_triage_samples: int = DEFAULT_CONFIG["censor_triage_samples"]
    censor_sync_nfo: bool = DEFAULT_CONFIG["censor_sync_nfo"]
    censor_sync_jellyfin: bool = DEFAULT_CONFIG["censor_sync_jellyfin"]
    censor_sync_create_nfo: bool = DEFAULT_CONFIG["censor_sync_create_nfo"]
    censor_sync_tag_censored: str = DEFAULT_CONFIG["censor_sync_tag_censored"]
    censor_sync_tag_uncensored: str = DEFAULT_CONFIG["censor_sync_tag_uncensored"]
    censor_sample_width: int = DEFAULT_CONFIG["censor_sample_width"]
    censor_sample_height: int = DEFAULT_CONFIG["censor_sample_height"]
    censor_window: int = DEFAULT_CONFIG["censor_window"]
    censor_windows: List[int] = field(default_factory=lambda: list(DEFAULT_CONFIG['censor_windows']))
    censor_candidate_gap_seconds: float = DEFAULT_CONFIG['censor_candidate_gap_seconds']
    censor_sampling_timeout: float = DEFAULT_CONFIG['censor_sampling_timeout']
    censor_min_step: float = DEFAULT_CONFIG['censor_min_step']
    censor_row_step: int = DEFAULT_CONFIG['censor_row_step']
    censor_min_chunks: int = DEFAULT_CONFIG['censor_min_chunks']
    censor_ratio_cap: float = DEFAULT_CONFIG['censor_ratio_cap']
    censor_stride: int = DEFAULT_CONFIG["censor_stride"]
    censor_min_block: int = DEFAULT_CONFIG["censor_min_block"]
    censor_max_block: int = DEFAULT_CONFIG["censor_max_block"]
    censor_edge_threshold: float = DEFAULT_CONFIG["censor_edge_threshold"]
    censor_min_phase_consistency: float = DEFAULT_CONFIG["censor_min_phase_consistency"]
    # ── 无码版本网络检索 ──
    release_enabled: bool = DEFAULT_CONFIG["release_enabled"]
    release_sources: List[str] = field(
        default_factory=lambda: list(DEFAULT_CONFIG["release_sources"]))
    release_supjav_engines: List[str] = field(
        default_factory=lambda: list(DEFAULT_CONFIG["release_supjav_engines"]))
    release_supjav_mode: str = DEFAULT_CONFIG["release_supjav_mode"]
    release_proxy: str = DEFAULT_CONFIG["release_proxy"]
    release_cf_bypass_url: str = DEFAULT_CONFIG["release_cf_bypass_url"]
    release_bypass_timeout: float = DEFAULT_CONFIG["release_bypass_timeout"]
    release_timeout: float = DEFAULT_CONFIG["release_timeout"]
    release_retries: int = DEFAULT_CONFIG["release_retries"]
    release_min_interval: float = DEFAULT_CONFIG["release_min_interval"]
    release_max_requests: int = DEFAULT_CONFIG["release_max_requests"]
    release_source_workers: int = DEFAULT_CONFIG["release_source_workers"]
    release_detail_limit: int = DEFAULT_CONFIG["release_detail_limit"]
    release_cache_days: int = DEFAULT_CONFIG["release_cache_days"]
    release_auto_lookup: bool = DEFAULT_CONFIG["release_auto_lookup"]
    censor_min_coverage: float = DEFAULT_CONFIG["censor_min_coverage"]
    censor_min_ratio: float = DEFAULT_CONFIG["censor_min_ratio"]
    censor_strong_score: float = DEFAULT_CONFIG["censor_strong_score"]
    censor_review_score: float = DEFAULT_CONFIG["censor_review_score"]

    # 非持久化：加载时的自愈提示，供界面显示一次
    load_notes: List[str] = field(default_factory=list, compare=False, repr=False)

    @property
    def load_error(self) -> str:
        """Non-persistent. Leave normal configuration and snapshot identities intact."""
        return getattr(self, "_load_error", "")

    @classmethod
    def load(cls) -> "ToolkitConfig":
        """读取失败时禁止自动同步和配置写入，直到修复文件并重新加载。"""
        try:
            data = _read_config_file()
        except OSError as exc:
            # Never resume a queued metadata write with fallback credentials or
            # target selection if the previous configuration cannot be read.
            cfg = cls(censor_sync_nfo=False, censor_sync_jellyfin=False, release_enabled=False,
                      library_source="api")
            cfg._load_error = str(exc)
            cfg.load_notes.append(cfg.load_error)
            return cfg
        merged, notes = heal_config(_coerce_config(data))
        return cls(**{k: merged[k] for k in DEFAULT_CONFIG}, load_notes=notes)

    def save(self) -> None:
        """原子写入配置：先写临时文件再 os.replace，避免断电/被杀进程留下坏配置。"""
        if self.load_error:
            raise OSError(self.load_error)
        # Re-read before writing. Keep keys from a newer version or a plug-in
        # and refuse to overwrite a file that became unreadable since startup.
        payload = _read_config_file()
        payload.update({k: v for k, v in asdict(self).items() if k in DEFAULT_CONFIG})
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(CONFIG_FILE.parent), prefix=".config-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CONFIG_FILE)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def find_ffmpeg() -> str | None:
    """定位 ffmpeg（用户配置 > 程序目录 > PATH > 常见安装位置）。"""
    from utils.tools import find_binary

    return find_binary("ffmpeg")


def doctor(*, ffmpeg_path=None, should_stop=None) -> dict[str, Any]:
    """环境自检：返回结构化结果，供 CLI ``--doctor`` 与设置页「环境自检」共用。"""
    from utils.tools import configure_tools, probe_hardware, resolve_tool

    if ffmpeg_path is None:
        cfg = ToolkitConfig.load()
        configure_tools(cfg.merge_ffmpeg_path, force=True)
        ffmpeg = resolve_tool("ffmpeg")
        ffprobe = resolve_tool("ffprobe")
    else:
        # The settings page can run diagnostics against an unsaved draft.
        ffmpeg = resolve_tool("ffmpeg", configured_path=ffmpeg_path)
        ffprobe = resolve_tool("ffprobe", configured_path=ffmpeg_path)
    info: dict[str, Any] = {
        "data_dir": str(DATA_DIR),
        "config_file": str(CONFIG_FILE),
        "portable": portable_mode(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "python": sys.version.split()[0],
        "ffmpeg": ffmpeg or "",
        "ffprobe": ffprobe or "",
    }
    if ffmpeg_path is None and cfg.load_error:
        info["config_error"] = cfg.load_error
    if ffmpeg:
        info.update(probe_hardware(ffmpeg, should_stop=should_stop))
    return info

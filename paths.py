# -*- coding: utf-8 -*-
"""跨平台路径与用户配置（Windows / Linux / macOS 通用）。

字体目录查找顺序：
  1. 环境变量 WRITING_ROBOT_FONT_DIR
  2. 用户配置文件里的 font_dir（界面里“选择目录”会写进去）
  3. 程序同级 fonts/ 目录（绿色便携用法）
  4. 用户数据目录（XDG / Application Support / %LOCALAPPDATA%）
  5. 旧版 Windows 硬编码目录（存在才用，兼容老机器）

配置文件位置：
  Windows  %APPDATA%\\writing-robot\\config.json
  macOS    ~/Library/Application Support/writing-robot/config.json
  Linux    $XDG_CONFIG_HOME/writing-robot/config.json（默认 ~/.config/...）
"""
import json
import os
import sys
from typing import Any, Dict, Optional

APP_NAME = "writing-robot"
ENV_FONT_DIR = "WRITING_ROBOT_FONT_DIR"

# 旧版 Windows 写死的成品字体目录（仅在存在时作为最后兜底）
LEGACY_FONT_DIR = r"D:\Desktop\写字机器人相关文件\TTF转字体工具\成品字体备份"

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"


def app_dir() -> str:
    """程序所在目录（源码运行时即本文件所在目录）"""
    return os.path.dirname(os.path.abspath(__file__))


def _home() -> str:
    return os.path.expanduser("~")


def config_dir() -> str:
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or os.path.join(_home(), "AppData", "Roaming")
    elif IS_MACOS:
        base = os.path.join(_home(), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(_home(), ".config")
    return os.path.join(base, APP_NAME)


def data_dir() -> str:
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.path.join(
            _home(), "AppData", "Local")
    elif IS_MACOS:
        base = os.path.join(_home(), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(_home(), ".local", "share")
    return os.path.join(base, APP_NAME)


def config_file() -> str:
    return os.path.join(config_dir(), "config.json")


def load_config() -> Dict[str, Any]:
    """读取用户配置；文件不存在或损坏时返回空字典"""
    try:
        with open(config_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(cfg: Dict[str, Any]) -> Optional[str]:
    """写入用户配置，返回配置文件路径；失败返回 None（不致命）"""
    try:
        os.makedirs(config_dir(), exist_ok=True)
        with open(config_file(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return config_file()
    except OSError:
        return None


def font_dir_candidates() -> list:
    """按优先级返回候选字体目录（不保证存在）"""
    out = []
    env = os.environ.get(ENV_FONT_DIR)
    if env:
        out.append(env)
    cfg_dir = load_config().get("font_dir")
    if cfg_dir:
        out.append(str(cfg_dir))
    out.append(os.path.join(app_dir(), "fonts"))
    out.append(os.path.join(data_dir(), "fonts"))
    out.append(LEGACY_FONT_DIR)
    seen = set()
    uniq = []
    for p in out:
        key = os.path.normcase(os.path.abspath(p))
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def default_font_dir() -> str:
    """返回第一个真实存在的字体目录；都不存在时返回用户数据目录下的 fonts"""
    cands = font_dir_candidates()
    for p in cands:
        if os.path.isdir(p):
            return p
    return os.path.join(data_dir(), "fonts")


def monospace_font() -> tuple:
    """日志区等宽字体，各平台取系统自带"""
    if IS_WINDOWS:
        return ("Consolas", 9)
    if IS_MACOS:
        return ("Menlo", 10)
    return ("DejaVu Sans Mono", 9)


def platform_label() -> str:
    if IS_WINDOWS:
        return "Windows"
    if IS_MACOS:
        return "macOS"
    return "Linux/POSIX"

# -*- coding: utf-8 -*-
"""跨平台路径与用户配置（Windows / Linux / macOS 通用）。

字体目录：
  * 默认 = 用户主目录（Linux/macOS 取环境变量 $HOME，Windows 取 %USERPROFILE%）
  * 环境变量 WRITING_ROBOT_FONT_DIR 存在时优先使用
  * 界面「字体」页里可以临时改成任意目录（仅本次运行有效）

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
    return home_dir()


def home_dir() -> str:
    """用户主目录。

    POSIX（Linux/macOS）上必须从环境变量 $HOME 取；Windows 上依次取
    %USERPROFILE%、%HOMEDRIVE%%HOMEPATH%。都取不到时退回 expanduser("~")。
    """
    if IS_WINDOWS:
        env = os.environ.get("USERPROFILE")
        if not env:
            env = (os.environ.get("HOMEDRIVE", "") + os.environ.get("HOMEPATH", "")) or None
    else:
        env = os.environ.get("HOME")
    return env or os.path.expanduser("~")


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
    out.append(home_dir())                      # 默认：用户主目录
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
    """默认字体目录 = 用户主目录（Linux 上取 $HOME）。

    环境变量 WRITING_ROBOT_FONT_DIR 存在时优先用它。
    """
    env = os.environ.get(ENV_FONT_DIR)
    if env:
        return env
    return home_dir()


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

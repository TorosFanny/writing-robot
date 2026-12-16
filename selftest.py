# -*- coding: utf-8 -*-
"""无依赖自检脚本（只用标准库，不连接串口）。

    python selftest.py

Nix 的 `nix flake check` 会跑它，用来确认打包后的代码在各平台行为一致。
"""
import errno
import os
import sys

import gcode
import paths
import serial_ctl
from gcode import MotionConfig, Stroke, strokes_to_gcode
from gfont import Layout, text_to_strokes

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s %s" % (name, detail))
        FAILED.append(name)


class _FakeGlyph:
    def __init__(self, strokes):
        self.strokes = strokes


class _FakeFont:
    """最小字体替身：只实现排版用到的接口"""
    version = 5

    def __init__(self):
        self.glyphs = {ord("一"): 1}

    def glyph(self, ch):
        if ch == "一":
            return _FakeGlyph([[(0.0, 10.0), (20.0, 10.0)]])
        return None

    def missing(self, text):
        return [c for c in text if c not in ("\n", " ", "\t") and self.glyph(c) is None]

    @property
    def bbox(self):
        return (0.0, 100.0, -90.0, 70.0)

    height = 160.0
    width = 100.0


def test_gcode():
    print("[gcode]")
    cfg = MotionConfig()
    check("pen_up", gcode.pen_up(cfg) == "G1G90 Z6.0F10000", gcode.pen_up(cfg))
    check("pen_down", gcode.pen_down(cfg) == "G1G90 Z0.0F10000", gcode.pen_down(cfg))
    check("rapid_to", gcode.rapid_to(60.086, 132.557, cfg) == "G0 X60.086Y132.557F8000",
          gcode.rapid_to(60.086, 132.557, cfg))
    check("home", gcode.home() == "G90G0 X0Y0.", gcode.home())

    s = Stroke([(0.0, 0.0), (1.0, 0.0)])
    lines = strokes_to_gcode([s], cfg, step=0.0, go_home=True)
    check("flow", lines == ["G90", "G1G90 Z6.0F10000", "G0 X0Y0F8000",
                            "G1G90 Z0.0F10000", "G1 X1Y0F8000",
                            "G1G90 Z6.0F10000", "G90G0 X0Y0."], str(lines))
    rs = Stroke([(0.0, 0.0), (1.0, 0.0)]).resample(0.25)
    check("resample", len(rs.points) == 5, str(rs.points))


def test_layout():
    print("[layout]")
    strokes = text_to_strokes("一\n一", _FakeFont(), Layout(size=10.0))
    check("stroke count", len(strokes) == 2, str(len(strokes)))
    check("line break moves y", strokes[1].points[0][1] > strokes[0].points[0][1],
          str(strokes))


def test_error_classify():
    print("[serial 错误分类]")
    orig = serial_ctl.IS_WINDOWS
    try:
        serial_ctl.IS_WINDOWS = True
        e = OSError("拒绝访问")
        e.winerror = 5
        check("win 占用", serial_ctl.classify_open_error(e) == "busy")

        serial_ctl.IS_WINDOWS = False
        check("posix EAGAIN=占用",
              serial_ctl.classify_open_error(OSError(errno.EAGAIN, "busy")) == "busy")
        check("posix EBUSY=占用",
              serial_ctl.classify_open_error(OSError(errno.EBUSY, "busy")) == "busy")
        check("posix EACCES=权限",
              serial_ctl.classify_open_error(PermissionError(errno.EACCES, "denied"))
              == "permission")
        check("posix ENOENT=缺失",
              serial_ctl.classify_open_error(FileNotFoundError(errno.ENOENT, "no such"))
              == "missing")
        check("flock 文案=占用",
              serial_ctl.classify_open_error(
                  OSError("Could not exclusively lock port /dev/ttyUSB0: "
                          "[Errno 11] Resource temporarily unavailable")) == "busy")
        check("is_busy_error 兼容", serial_ctl.is_busy_error(
            OSError(errno.EBUSY, "busy")) is True)
    finally:
        serial_ctl.IS_WINDOWS = orig


def test_port_names():
    print("[串口名归一化]")
    orig = serial_ctl.IS_WINDOWS
    try:
        serial_ctl.IS_WINDOWS = True
        check("win COM3", serial_ctl._norm_port("com3") == "COM3")
        check(r"win \\.\COM12", serial_ctl._norm_port(r"\\.\COM12") == "COM12")
        serial_ctl.IS_WINDOWS = False
        check("posix /dev/ttyUSB0",
              serial_ctl._norm_port("/dev/ttyUSB0") == "ttyUSB0")
        check("posix ttyUSB0", serial_ctl._norm_port("ttyUSB0") == "ttyUSB0")
    finally:
        serial_ctl.IS_WINDOWS = orig


def test_paths():
    print("[paths]")
    check("app_dir 存在", os.path.isdir(paths.app_dir()))
    check("config 绝对路径", os.path.isabs(paths.config_file()))
    check("候选目录非空", len(paths.font_dir_candidates()) >= 1)
    check("字体目录绝对路径", os.path.isabs(paths.default_font_dir()))
    check("等宽字体", isinstance(paths.monospace_font(), tuple))


def main():
    test_gcode()
    test_layout()
    test_error_classify()
    test_port_names()
    test_paths()
    if FAILED:
        print("\n失败 %d 项: %s" % (len(FAILED), ", ".join(FAILED)))
        return 1
    print("\n全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

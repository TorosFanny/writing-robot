# -*- coding: utf-8 -*-
"""写字机器人控制软件入口（跨平台）。

    python app.py                      启动图形界面（tkinter）
    python app.py --info               打印平台、配置与字体目录
    python app.py --list-ports         列出串口
    python app.py --probe /dev/ttyUSB0 探测串口是否被占用（不连接、不发送）
    python app.py --render 字体.gfont --text "你好" --out out.nc
                                       无界面生成 G-code（不碰串口）

命令行模式只做只读操作（列端口 / 探测 / 生成文件），不会向机器发送任何指令。
"""
import argparse
import os
import sys

import paths
from gcode import MotionConfig, stroke_travel, strokes_to_gcode
from gfont import GFont, Layout, text_to_strokes

VERSION = "0.2.0"


def _cmd_info(_args) -> int:
    print("写字机器人控制台 v%s" % VERSION)
    print("平台        : %s" % paths.platform_label())
    print("Python      : %s" % sys.version.split()[0])
    print("程序目录    : %s" % paths.app_dir())
    print("配置文件    : %s" % paths.config_file())
    print("字体目录    : %s" % paths.start_font_dir())
    rem = paths.remembered_font_dir()
    print("记住的目录  : %s" % (rem if rem else "（无，用默认）"))
    print("默认目录    : %s" % paths.default_font_dir())
    print("字体目录候选: ")
    for p in paths.font_dir_candidates():
        print("  %s%s" % ("[存在] " if os.path.isdir(p) else "[无]   ", p))
    try:
        import serial
        print("pyserial    : %s" % serial.VERSION)
    except Exception:
        print("pyserial    : 未安装")
    try:
        import tkinter  # noqa: F401
        print("tkinter     : 可用")
    except Exception as e:
        print("tkinter     : 不可用（%s），图形界面无法启动" % e)
    return 0


def _cmd_list_ports(_args) -> int:
    from serial_ctl import scan_ports, HAS_SERIAL
    if not HAS_SERIAL:
        print("未安装 pyserial", file=sys.stderr)
        return 2
    ports = scan_ports()
    if not ports:
        print("未发现串口")
        return 1
    for p in ports:
        print(p)
    return 0


def _cmd_probe(args) -> int:
    from serial_ctl import probe_port_status, HAS_SERIAL
    if not HAS_SERIAL:
        print("未安装 pyserial", file=sys.stderr)
        return 2
    status, msg = probe_port_status(args.port, args.baud)
    print("%s: %s (%s)" % (args.port, msg, status))
    return {"free": 0, "busy": 3, "permission": 4, "missing": 5}.get(status, 6)


def _cmd_render(args) -> int:
    if not os.path.isfile(args.font):
        print("字体文件不存在: %s" % args.font, file=sys.stderr)
        return 2
    font = GFont.load(args.font)
    missing = font.missing(args.text)
    if missing:
        print("字体缺字: %s" % " ".join(missing), file=sys.stderr)
    layout = Layout(size=args.size, origin_x=args.origin_x, origin_y=args.origin_y,
                    tracking=args.tracking, line_height=args.line_height)
    strokes = text_to_strokes(args.text, font, layout,
                              optimize=not args.no_optimize_order)
    lines = strokes_to_gcode(strokes, MotionConfig(), step=args.step,
                             go_home=not args.no_home, smooth=args.smooth)
    out = "\n".join(lines) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(out)
        print("字体 %s v%d / %d 字形 | 笔画 %d 条 | G-code %d 行 -> %s" % (
            os.path.basename(args.font), font.version, len(font.glyphs),
            len(strokes), len(lines), args.out))
        if not args.no_optimize_order:
            plain = text_to_strokes(args.text, font, layout)
            t0, t1 = stroke_travel(plain), stroke_travel(strokes)
            if t0 > 0:
                print("笔顺优化：抬笔空行程 %.1f → %.1f mm（少走 %.1f%%）" % (
                    t0, t1, (1.0 - t1 / t0) * 100.0))
    else:
        sys.stdout.write(out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="writing-robot",
        description="写字机器人控制台（图形界面 + 无界面工具）")
    p.add_argument("--version", action="version", version="writing-robot %s" % VERSION)
    p.add_argument("--info", action="store_true", help="打印平台/配置/字体目录信息")
    p.add_argument("--list-ports", action="store_true", help="列出可用串口")
    p.add_argument("--probe", dest="port", metavar="PORT",
                   help="探测指定串口是否被占用（不发送指令）")
    p.add_argument("--baud", type=int, default=115200, help="波特率，默认 115200")
    p.add_argument("--render", dest="font", metavar="FONT",
                   help="用指定 gfont 字体生成 G-code（无界面）")
    p.add_argument("--text", default="你好", help="要写的文字，默认“你好”")
    p.add_argument("--out", help="输出文件，缺省写到标准输出")
    p.add_argument("--size", type=float, default=10.0, help="字高 mm，默认 10")
    p.add_argument("--origin-x", type=float, default=50.0, help="起点 X，默认 50")
    p.add_argument("--origin-y", type=float, default=128.0, help="起点 Y，默认 128")
    p.add_argument("--tracking", type=float, default=1.0, help="字间距 mm，默认 1")
    p.add_argument("--line-height", type=float, default=14.0, help="行间距 mm，默认 14")
    p.add_argument("--step", type=float, default=0.0,
                   help="离散步长 mm，0 = 不细分（抓包实测约 0.082）")
    p.add_argument("--smooth", type=float, default=0.0,
                   help="笔画平滑强度 0~1，0 = 不平滑（手写抖动可用 0.3）")
    p.add_argument("--no-home", action="store_true", help="结尾不回原点")
    p.add_argument("--no-optimize-order", action="store_true",
                   help="不重排笔画顺序（默认会在每个字内部优化笔顺以减少抬笔空行程）")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.info:
        return _cmd_info(args)
    if args.list_ports:
        return _cmd_list_ports(args)
    if args.port:
        return _cmd_probe(args)
    if args.font:
        return _cmd_render(args)

    try:
        import gui
    except Exception as e:            # 没装 tkinter 时给出可执行的建议
        print("无法启动图形界面：%s" % e, file=sys.stderr)
        print("NixOS 用户请确认开发环境包含 python3Packages.tkinter，"
              "或改用 --render / --list-ports 等无界面命令。", file=sys.stderr)
        return 2
    gui.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())

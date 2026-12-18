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
from gcode import (MotionConfig, Stroke, optimize_strokes, stroke_travel,
                    strokes_to_gcode)
from gfont import (Layout, clamp_start_page, missing_chars, paginate_text,
                    text_to_strokes, text_to_strokes_multi)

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
            # 字形墨迹占满字框宽度（与真实手写体一致）：bbox 宽 100 / 高 160
            return _FakeGlyph([[(0.0, 10.0), (100.0, 10.0)]])
        return None

    def has(self, ch):
        return self.glyph(ch) is not None

    def missing(self, text):
        return [c for c in text if c not in ("\n", " ", "\t") and self.glyph(c) is None]

    @property
    def bbox(self):
        return (0.0, 100.0, -90.0, 70.0)

    height = 160.0
    width = 100.0


class _FakeFont2(_FakeFont):
    """第二套替身字体：字形不同，另有一个独有的字"""

    def __init__(self):
        self.glyphs = {ord("一"): 1, ord("二"): 1}

    def glyph(self, ch):
        if ch == "一":
            return _FakeGlyph([[(0.0, 40.0), (60.0, 40.0)]])   # 与字体1明显不同
        if ch == "二":
            return _FakeGlyph([[(0.0, 20.0), (20.0, 20.0)]])
        return None


class _FakeFontT(_FakeFont):
    """上下不对称字形：用来验证 Y 方向不被翻转。

    字形是「⊥」的镜像 —— 一个横在**顶部**、竖朝下的「T」。
    字体内部坐标 y 向下为正：横的 y 小（靠上），竖的末端 y 大（靠下）。
    若排版把 Y 翻转了，输出会变成「⊥」（横跑到底部）。
    """

    def __init__(self):
        self.glyphs = {ord("丁"): 1}

    def glyph(self, ch):
        if ch == "丁":
            return _FakeGlyph([
                [(0.0, -90.0), (100.0, -90.0)],     # 顶部横（y 最小 = 最上）
                [(50.0, -90.0), (50.0, 70.0)],      # 竖，朝下延伸到 y 最大
            ])
        return None


def test_gcode():
    print("[gcode]")
    cfg = MotionConfig()
    # 抓包实测：空移(G0)全在 Z0.0，画线(G1)全在 Z6.0 → 抬笔 Z0.0 / 落笔 Z6.0
    check("pen_up", gcode.pen_up(cfg) == "G1G90 Z0.0F10000", gcode.pen_up(cfg))
    check("pen_down", gcode.pen_down(cfg) == "G1G90 Z6.0F10000", gcode.pen_down(cfg))
    check("rapid_to", gcode.rapid_to(60.086, 132.557, cfg) == "G0 X60.086Y132.557F8000",
          gcode.rapid_to(60.086, 132.557, cfg))
    check("home", gcode.home() == "G90G0 X0Y0.", gcode.home())

    s = Stroke([(0.0, 0.0), (1.0, 0.0)])
    lines = strokes_to_gcode([s], cfg, step=0.0, go_home=True)
    check("flow", lines == ["G90", "G1G90 Z0.0F10000", "G0 X0Y0F8000",
                            "G1G90 Z6.0F10000", "G1 X1Y0F8000",
                            "G1G90 Z0.0F10000", "G90G0 X0Y0."], str(lines))
    # 空移必须在抬笔状态、画线必须在落笔状态
    z = None
    ok = True
    for ln in lines:
        if " Z" in ln:
            z = ln.split("Z")[1].split("F")[0]
        elif ln.startswith("G0") and z != "0.0":
            ok = False
        elif ln.startswith("G1 ") and z != "6.0":
            ok = False
    check("抬笔空移/落笔画线", ok)
    rs = Stroke([(0.0, 0.0), (1.0, 0.0)]).resample(0.25)
    check("resample", len(rs.points) == 5, str(rs.points))

    # 每笔只应有 2 条 Z（落笔 + 抬笔），外加开头 1 条起始抬笔 —— 与抓包一致
    # （抓包 76 笔共 153 条 Z = 2×76 + 1；初版每笔 3 条，76 笔会发 228 条）
    two = strokes_to_gcode([Stroke([(0.0, 0.0), (1.0, 0.0)]),
                            Stroke([(2.0, 0.0), (3.0, 0.0)])], cfg, go_home=False)
    zs = [ln for ln in two if " Z" in ln]
    check("两笔共 5 条 Z（1 起始 + 每笔 2 条）", len(zs) == 5, "%d %s" % (len(zs), zs))
    check("首条是抬笔", zs[0] == gcode.pen_up(cfg), zs[0])
    check("笔画间不重复抬笔", zs[2] == gcode.pen_up(cfg) and zs[3] == gcode.pen_down(cfg),
          str(zs))

    # 折线简化：共线点应被合并，拐点必须保留
    collinear = Stroke([(0.0, 0.0), (0.5, 0.0), (1.0, 0.0), (1.5, 0.0)])
    check("共线点合并", len(collinear.simplify(0.01).points) == 2,
          str(collinear.simplify(0.01).points))
    corner = Stroke([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)])
    check("拐点保留", len(corner.simplify(0.01).points) == 3,
          str(corner.simplify(0.01).points))
    check("容差 0 不简化", len(corner.simplify(0.0).points) == 3)

    # 笔画平滑：抑制抖动，首尾端点不动
    zig = Stroke([(0.0, 0.0), (1.0, 0.1), (2.0, -0.1), (3.0, 0.1), (4.0, 0.0)])
    sm = zig.smooth(0.4)
    check("平滑保留首尾", sm.points[0] == (0.0, 0.0) and sm.points[-1] == (4.0, 0.0),
          str(sm.points))
    old_amp = max(abs(p[1]) for p in zig.points[1:-1])
    new_amp = max(abs(p[1]) for p in sm.points[1:-1])
    check("平滑降低抖动幅度", new_amp < old_amp, "%.3f -> %.3f" % (old_amp, new_amp))
    check("平滑强度 0 不变", zig.smooth(0.0).points == zig.points)
    # 简化后形状误差不超过容差
    arc = Stroke([(0.0, 0.0), (1.0, 0.02), (2.0, 0.0)])
    check("小偏差被合并", len(arc.simplify(0.05).points) == 2,
          str(arc.simplify(0.05).points))
    check("大偏差保留", len(arc.simplify(0.005).points) == 3,
          str(arc.simplify(0.005).points))


def test_layout():
    print("[layout]")
    strokes = text_to_strokes("一\n一", _FakeFont(), Layout(size=10.0))
    check("stroke count", len(strokes) == 2, str(len(strokes)))
    check("line break moves y", strokes[1].points[0][1] > strokes[0].points[0][1],
          str(strokes))

    # 字间距 0 时按真实墨迹宽度紧贴：两字的墨迹首尾相接，无多余空隙
    tight = text_to_strokes("一一", _FakeFont(),
                            Layout(size=10.0, tracking=0.0, origin_x=0.0))
    w1 = max(p[0] for p in tight[0].points)
    w2 = min(p[0] for p in tight[1].points)
    check("字间距0时墨迹紧贴", abs(w2 - w1) < 1e-6, "%.3f vs %.3f" % (w1, w2))
    # 字间距 2mm 时两字间隙正好 2mm
    gap = text_to_strokes("一一", _FakeFont(),
                          Layout(size=10.0, tracking=2.0, origin_x=0.0))
    g1 = max(p[0] for p in gap[0].points)
    g2 = min(p[0] for p in gap[1].points)
    check("字间距2mm间隙正确", abs((g2 - g1) - 2.0) < 1e-6, "%.3f" % (g2 - g1))


def test_orientation():
    """坐标系方向：字体内部 y 向下为正，机器 y 也向下为正 —— **不许翻转**。

    早期版本多做了一次 y 翻转，导致预览里文字上下颠倒（用户实测反馈）。
    抓包依据：第一行 Y≈130 / 第二行 ≈142 / 第三行 ≈151，书写顺序自上而下。
    """
    print("[坐标方向]")
    lay = Layout(size=10.0, origin_x=0.0, origin_y=0.0, tracking=1.0, line_height=14.0)
    st = text_to_strokes("丁", _FakeFontT(), lay)
    check("两笔", len(st) == 2, str(len(st)))
    top_bar, stem = st[0], st[1]
    # 顶部横的 y 必须小于竖的末端 y（横在上方）
    check("Y 不翻转：横在上、竖朝下",
          top_bar.points[0][1] < stem.points[-1][1],
          "横 y=%.3f 竖末 y=%.3f" % (top_bar.points[0][1], stem.points[-1][1]))
    # X 也不翻转：横从左到右，竖在横的中点
    check("X 不翻转：横左端在竖左侧",
          top_bar.points[0][0] < stem.points[0][0] < top_bar.points[-1][0],
          "横 %.3f~%.3f 竖 x=%.3f" % (top_bar.points[0][0], top_bar.points[-1][0],
                                     stem.points[0][0]))
    # 字框顶端对齐 origin_y
    check("字顶对齐 origin_y", abs(top_bar.points[0][1] - lay.origin_y) < 1e-6,
          str(top_bar.points[0][1]))


def test_fit_page():
    print("[页面自动排版]")
    lay = Layout.fit_page(page_w=35.0, page_h=27.0, lines=2, margin=0.0, fill=0.75,
                          tracking=1.0, origin_x=50.0, origin_y=128.0)
    check("行距 = 页高/行数", abs(lay.line_height - 13.5) < 1e-9, str(lay.line_height))
    check("字高 = 行距*比例", abs(lay.size - 10.125) < 1e-9, str(lay.size))
    check("可用行宽", abs(lay.page_width - 35.0) < 1e-9, str(lay.page_width))
    check("每行字数", lay.chars_per_line == 3, str(lay.chars_per_line))

    lay2 = Layout.fit_page(page_w=35.0, page_h=27.0, lines=2, margin=2.0, fill=0.75,
                           tracking=1.0, origin_x=50.0, origin_y=128.0)
    check("页边距生效", abs(lay2.origin_x - 52.0) < 1e-9 and
          abs(lay2.page_width - 31.0) < 1e-9, "%s %s" % (lay2.origin_x, lay2.page_width))

    # 自动换行：一行放不下时折到下一行，且不越过右边界
    wrap = Layout(size=10.0, origin_x=0.0, origin_y=0.0, line_height=14.0,
                  page_width=25.0)
    st = text_to_strokes("一一一一一", _FakeFont(), wrap)
    xs = [p[0] for s in st for p in s.points]
    rows = set(round(s.points[0][1], 3) for s in st if s.points)
    check("自动换行产生多行", len(rows) >= 2, str(rows))
    check("不越过页面右边界", max(xs) <= 25.0 + 1e-6, str(max(xs)))


def test_multi_font():
    print("[多字体混排]")
    f1, f2 = _FakeFont(), _FakeFont2()
    lay = Layout(size=10.0, origin_x=0.0, origin_y=0.0, line_height=14.0)

    st = text_to_strokes_multi("一一", [f1, f2], lay, mode="rotate")
    check("轮换：两字两笔", len(st) == 2, str(len(st)))
    # 字体1 的 y 来自 fy=10，字体2 来自 fy=40 → 归一化后 y 明显不同
    check("相邻字用了不同字体", abs(st[0].points[0][1] - st[1].points[0][1]) > 1e-6,
          "%s %s" % (st[0].points[0][1], st[1].points[0][1]))

    one = text_to_strokes_multi("一一", [f1, f2], lay, mode="first")
    check("仅第一个字体", len(one) == 2 and
          abs(one[0].points[0][1] - one[1].points[0][1]) < 1e-6, str(one))

    a = text_to_strokes_multi("一一一一", [f1, f2], lay, mode="random", seed=7)
    b = text_to_strokes_multi("一一一一", [f1, f2], lay, mode="random", seed=7)
    check("随机种子可复现", [s.points for s in a] == [s.points for s in b])

    # 缺字回退：字体1 没有“二”，应自动用字体2
    fb = text_to_strokes_multi("二", [f1, f2], lay, mode="rotate")
    check("缺字回退到其它字体", len(fb) == 1, str(len(fb)))
    check("合并缺字", missing_chars("一二三", [f1, f2]) == ["三"],
          str(missing_chars("一二三", [f1, f2])))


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


def test_font_dir_memory():
    """字体目录记忆：记住 -> 启动沿用 -> 清除后回到默认，且不破坏其它配置键。"""
    print("[字体目录记忆]")
    import tempfile
    old_dir, old_file = paths.config_dir, paths.config_file
    tmp = tempfile.mkdtemp(prefix="wr-cfg-")
    try:
        paths.config_dir = lambda: tmp
        paths.config_file = lambda: os.path.join(tmp, "config.json")

        # 预先写一个其它键，确认记忆功能不会把它抹掉
        paths.save_config({"baud": "115200"})
        check("初始没有记忆", paths.remembered_font_dir() is None)
        check("无记忆时启动用默认目录",
              paths.start_font_dir() == paths.default_font_dir(),
              paths.start_font_dir())

        check("写入记忆成功", paths.remember_font_dir(tmp) is not None)
        check("读回记忆", paths.remembered_font_dir() == tmp)
        check("启动沿用记忆", paths.start_font_dir() == tmp, paths.start_font_dir())
        check("其它配置键保留", paths.load_config().get("baud") == "115200")

        # 不存在的目录不算记忆，避免下次启动指向空路径
        paths.remember_font_dir(os.path.join(tmp, "no-such-dir"))
        check("失效目录不算记忆", paths.remembered_font_dir() is None)

        paths.remember_font_dir(tmp)
        check("清除记忆", paths.remember_font_dir("") is not None)
        check("清除后回到默认", paths.remembered_font_dir() is None)
        check("清除后启动用默认",
              paths.start_font_dir() == paths.default_font_dir())

        # 单键读写（开机自动连接、端口、波特率用）
        check("缺键用默认值",
              paths.get_setting(paths.CFG_KEY_AUTO_CONNECT, True) is True)
        paths.set_setting(paths.CFG_KEY_PORT, "COM3")
        paths.set_setting(paths.CFG_KEY_BAUD, "115200")
        paths.set_setting(paths.CFG_KEY_AUTO_CONNECT, False)
        check("写入端口", paths.get_setting(paths.CFG_KEY_PORT) == "COM3")
        check("写入波特率", paths.get_setting(paths.CFG_KEY_BAUD) == "115200")
        check("关闭自动连接", paths.get_setting(paths.CFG_KEY_AUTO_CONNECT, True) is False)
        check("单键写入不丢其它键", paths.load_config().get("baud") == "115200")
        paths.set_setting(paths.CFG_KEY_PORT, None)
        check("None 表示删除键", paths.get_setting(paths.CFG_KEY_PORT, "") == "")

        # ---- 界面配置（写字页/手动页全部参数 + 字体列表）----
        check("ui 初始为空", paths.load_ui() == {})
        check("ui 缺键用默认值", paths.get_ui("track", 0.0) == 0.0)
        paths.save_ui({"track": 1.5, "smooth": 0.4, "lines": 20,
                       "home": False, "text": "你好世界",
                       "loaded_fonts": ["/tmp/a.gfont", "/tmp/b.gfont"]})
        check("ui 读回数值", paths.get_ui("track") == 1.5)
        check("ui 读回整数", paths.get_ui("lines") == 20)
        check("ui 读回布尔", paths.get_ui("home") is False)
        check("ui 读回中文文本", paths.get_ui("text") == "你好世界")
        check("ui 读回字体列表", paths.get_ui("loaded_fonts") ==
              ["/tmp/a.gfont", "/tmp/b.gfont"])
        # 增量写：只改一个键，其它界面键和扁平键都要保留
        paths.save_ui({"track": 2.0})
        check("ui 增量写保留其它 ui 键", paths.get_ui("smooth") == 0.4)
        check("ui 增量写保留文本", paths.get_ui("text") == "你好世界")
        check("ui 写入不破坏扁平键", paths.get_setting(paths.CFG_KEY_BAUD) == "115200")
        check("ui 增量写保留字体列表", len(paths.get_ui("loaded_fonts", [])) == 2)
        # 损坏的 ui 节点不应让读取崩溃
        import json
        with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"ui": "不是字典", "baud": "9600"}, f)
        check("ui 损坏时返回空字典", paths.load_ui() == {})
        check("ui 损坏时读键用默认值", paths.get_ui("track", 1.25) == 1.25)
        check("ui 损坏时扁平键仍可读",
              paths.get_setting(paths.CFG_KEY_BAUD) == "9600")
    finally:
        paths.config_dir, paths.config_file = old_dir, old_file
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_self_port():
    print("[本程序占用判定]")
    # 自己连着的端口探测时必须报 self，而不是“被别的程序占用”。
    # 只测这条短路分支（不会真的去开串口）。
    # 端口名大小写归一化是平台相关的：Windows 的 COM 口不区分大小写，
    # POSIX 设备名区分大小写。按当前平台选一对等价写法，保证跨平台一致。
    orig = serial_ctl.IS_WINDOWS
    orig_has_serial = serial_ctl.HAS_SERIAL
    try:
        # 这条路径在 open 之前短路，不需要真的装 pyserial
        serial_ctl.HAS_SERIAL = True
        if serial_ctl.IS_WINDOWS:
            port, same_port = "COM3", "com3"
        else:
            port, same_port = "/dev/ttyUSB0", "ttyUSB0"
        st, msg = serial_ctl.probe_port_status(port, 115200, self_port=same_port)
        check("同端口 -> self", st == "self", "%s %s" % (st, msg))
        check("不误报占用", "占用" not in msg, msg)
    finally:
        serial_ctl.IS_WINDOWS = orig
        serial_ctl.HAS_SERIAL = orig_has_serial


def test_paginate():
    """分页：每页固定行数，且分页后再渲染不会二次换行。

    分页须传入 fonts，才能与渲染用同一套「逐字墨迹宽度」定位。
    """
    print("[分页]")
    f = _FakeFont()
    lay = Layout(size=10.0, origin_x=0.0, origin_y=0.0, tracking=1.0,
                 line_height=14.0, page_width=25.0)
    # 每行 3 个字（字宽约 6.25mm + 字间距 1mm），每页 2 行 = 6 字
    text = "一" * 12
    pages = paginate_text(text, lay, lines_per_page=2, fonts=[f])
    check("每页 2 行 x 3 字 = 6 字 -> 2 页", len(pages) == 2, str(pages))
    check("页内字符数正确", len(pages[0].replace("\n", "")) == 6, pages[0])

    # 关键：分页后的每一页单独渲染，行数不得超出 lines_per_page
    for i, chunk in enumerate(pages):
        st = text_to_strokes(chunk, f, lay)
        rows = set(int((s.points[0][1] - lay.origin_y) / lay.line_height + 1e-6)
                   for s in st if s.points)
        check("第 %d 页不超 2 行" % (i + 1), len(rows) <= 2, str(rows))

    # 显式换行也参与分行
    p2 = paginate_text("一\n一\n一\n一", lay, lines_per_page=2, fonts=[f])
    check("显式换行分页", len(p2) == 2, str(p2))

    # 全部内容不丢：分页后字符总数 = 原文
    joined = "".join(pages).replace("\n", "")
    check("分页不丢字", joined == text, joined)


def test_paginate_multifont_wrap():
    """回归：多字体混排 + 自动换行触发换页时，分页与渲染的字体序列必须一致。

    旧实现在换页前已为触发换页的字挑过字体，换页后又重置了随机种子，
    却没有为这个字重挑，导致它与渲染时用的字体错开一格、宽度不同，
    渲染出的某一页会比分页算出的多一行（用户反馈的“16 行写成 17 行”）。
    """
    print("[混排分页行数]")
    fonts = [_FakeFont(), _FakeFont2()]
    lay = Layout(size=10.0, origin_x=0.0, origin_y=0.0, tracking=1.0,
                 line_height=14.0, page_width=18.0)
    text = ('一\n二\n\n 一一二二 一一二二二二一一二二二一\n'
            '二一一一一一二一二二二一一一一二二一一一二二一  二一\n'
            '二一一一二一一')
    pages = paginate_text(text, lay, 2, fonts=fonts, mode="random", seed=5)
    ok = True
    worst = []
    for i, chunk in enumerate(pages):
        st = text_to_strokes_multi(chunk, fonts, lay, mode="random", seed=5)
        rows = set(int((s.points[0][1] - lay.origin_y) / lay.line_height + 1e-6)
                   for s in st if s.points)
        worst.append(sorted(rows))
        if rows and max(rows) >= 2:
            ok = False
    check("每页渲染不超 2 行", ok, str(worst))
    check("混排分页不丢字", "".join(pages) == text, str(pages))


def test_pause_resume():
    """暂停/继续：用假串口验证「暂停时安全抬笔、恢复时重新落笔、不丢指令」。

    假串口在第 gate_at 条指令处卡住，等测试线程置好暂停标志再放行，
    这样暂停点是完全确定的。
    """
    print("[暂停/继续]")
    import threading
    import time

    UP = "G1G90 Z0.0F10000"
    DOWN = "G1G90 Z6.0F10000"

    class _GatePort:
        def __init__(self, gate_at):
            self.sent = []
            self._oks = []
            self._gate_at = gate_at
            self.gate = threading.Event()

        def write(self, data):
            while len(self.sent) >= self._gate_at and not self.gate.is_set():
                time.sleep(0.005)
            self.sent.append(data.decode("ascii", "ignore").strip())
            self._oks.append(b"ok\r\n")

        def flush(self):
            pass

        def read(self, n=1):
            if not self._oks:
                return b""
            buf = self._oks[0]
            out, self._oks[0] = buf[:n], buf[n:]
            if not self._oks[0]:
                self._oks.pop(0)
            return out

        def close(self):
            pass

    events = []
    marks = {}
    port = _GatePort(gate_at=3)

    def cb(kind, payload):
        events.append((kind, payload))
        if kind in ("paused", "resumed"):
            marks[kind] = list(port.sent)

    ctl = serial_ctl.Controller(cb)
    ctl._port = port
    ctl._port_name = "FAKE"
    # 第 3 条是落笔：暂停点正好落在「笔在纸上」的状态
    lines = ["G90", UP, "G0 X0Y0F8000", DOWN, "G1 X1Y1F8000", "G1 X2Y2F8000"]
    ctl.run(lines, "测试", pen_up_line=UP, pen_down_line=DOWN, z_down=6.0)

    t0 = time.time()
    while len(port.sent) < 3 and time.time() - t0 < 3:
        time.sleep(0.005)
    ctl.pause()
    port.gate.set()

    t0 = time.time()
    while "paused" not in marks and time.time() - t0 < 3:
        time.sleep(0.01)
    check("进入暂停", "paused" in marks, str(events))
    if "paused" in marks:
        sent = marks["paused"]
        check("暂停时先抬笔", sent[-1] == UP, sent[-3:])
        n_at_pause = len(sent)
        time.sleep(0.15)
        check("暂停期间不再发送", len(port.sent) == n_at_pause,
              "%d -> %d" % (n_at_pause, len(port.sent)))
        ctl.resume()
        t0 = time.time()
        while "resumed" not in marks and time.time() - t0 < 3:
            time.sleep(0.01)
        if "resumed" in marks:
            check("恢复时重新落笔", marks["resumed"][-1] == DOWN, marks["resumed"][-3:])
        t0 = time.time()
        while not any(k == "finished" for k, _ in events) and time.time() - t0 < 5:
            time.sleep(0.01)
        check("恢复后发完全部指令", any(k == "finished" for k, _ in events), str(events))
        # 暂停额外插入 1 条抬笔 + 1 条落笔，其余指令一条不少
        check("指令不丢", len(port.sent) == len(lines) + 2,
              "%d vs %d" % (len(port.sent), len(lines) + 2))

    # 笔状态跟踪
    ctl._z_down = 6.0
    ctl._track_pen(DOWN)
    check("识别落笔", ctl._pen_down is True)
    ctl._track_pen(UP)
    check("识别抬笔", ctl._pen_down is False)
    ctl._track_pen("G1 X1Y1F8000")
    check("XY 指令不改变笔状态", ctl._pen_down is False)
    ctl.shutdown()


def test_task_queue():
    """任务队列防重放：重复点“开始书写”或急停后，旧任务的整页指令不能被重放。

    回归 bug：连续点开始/急停后再开始时，排队的旧 run 会在当前页写完后
    被重新执行，且旧任务的 finished 事件会误触发翻页逻辑。
    """
    print("[任务队列防重放]")
    import threading
    import time

    class _BlockPort:
        """第一条指令处卡住，便于在任务还没开始执行时排队多个 run。"""
        def __init__(self):
            self.sent = []
            self._oks = []
            self.gate = threading.Event()

        def write(self, data):
            if not self.sent and not self.gate.is_set():
                while not self.gate.is_set():
                    time.sleep(0.003)
            self.sent.append(data.decode("ascii", "ignore").strip())
            self._oks.append(b"ok\r\n")

        def flush(self): pass

        def read(self, n=1):
            if not self._oks:
                return b""
            buf = self._oks[0]
            out, self._oks[0] = buf[:n], buf[n:]
            if not self._oks[0]:
                self._oks.pop(0)
            return out

        def close(self): pass

    def make_ctl():
        events = []
        port = _BlockPort()
        ctl = serial_ctl.Controller(lambda k, p: events.append((k, p)))
        ctl._port = port
        ctl._port_name = "FAKE"
        return ctl, port, events

    def wait_finished(events, n=1, limit=3):
        t0 = time.time()
        while sum(1 for k, _ in events if k == "finished") < n and time.time() - t0 < limit:
            time.sleep(0.005)

    # 1) 连续排 3 个 run，只有最后一个会执行（前面的被丢弃/失效）
    ctl, port, events = make_ctl()
    t1 = ctl.run(["A1"], "任务1")
    t2 = ctl.run(["B1", "B2"], "任务2")
    t3 = ctl.run(["C1"], "任务3")
    check("任务代号递增", len({t1, t2, t3}) == 3, (t1, t2, t3))
    port.gate.set()
    wait_finished(events)
    fins = [p for k, p in events if k == "finished"]
    check("只执行最后一个任务", len(fins) == 1, str(fins))
    check("执行的是最新代号", fins and fins[0][0] == t3, str(fins))
    check("旧任务指令未发出", port.sent == ["C1"], str(port.sent))
    # 事件带代号，UI 才能丢弃旧任务残留事件
    check("进度/完成事件带代号",
          all(isinstance(p, tuple) and len(p) == 2
              for k, p in events if k in ("progress", "finished", "error",
                                          "paused", "resumed")), str(events))
    ctl.shutdown()

    # 2) 急停后，排队中的整页指令不再被重放
    ctl, port, events = make_ctl()
    ctl.run(["X1", "X2", "X3"], "整页")
    ctl.emergency_stop()
    port.gate.set()
    time.sleep(0.25)
    check("急停丢弃排队任务", "X1" not in port.sent, str(port.sent))
    check("急停不会留下完成事件",
          not any(k == "finished" for k, _ in events), str(events))
    time.sleep(0.2)
    check("急停后无重放", "X1" not in port.sent, str(port.sent))
    ctl.shutdown()

    # 3) 急停后再开始：只有新任务执行，且它的 finished 才有效
    ctl, port, events = make_ctl()
    old = ctl.run(["OLD"], "旧任务")
    ctl.emergency_stop()
    port.gate.set()
    new = ctl.run(["NEW"], "新任务")
    wait_finished(events)
    fins = [p for k, p in events if k == "finished"]
    check("新任务代号不同于旧任务", new != old)
    check("只发新任务", port.sent == ["NEW"] or "OLD" not in port.sent,
          str(port.sent))
    check("完成事件属于新任务",
          len(fins) == 1 and fins[0][0] == new, str(fins))
    ctl.shutdown()


def test_start_page():
    """从任意页开始书写：起点=当前预览页，且越界时夹到合法范围。"""
    print("[任意页起写]")
    check("从第1页起写", clamp_start_page(0, 5) == 0)
    check("从第3页起写(索引2)", clamp_start_page(2, 5) == 2)
    check("从最后一页起写", clamp_start_page(4, 5) == 4)
    check("越界负数夹到第1页", clamp_start_page(-3, 5) == 0)
    check("越界过大夹到最后一页", clamp_start_page(99, 5) == 4)
    check("单页只能从第1页写", clamp_start_page(7, 1) == 0)
    check("无页时起点为0", clamp_start_page(3, 0) == 0)
    check("字符串页码可转换", clamp_start_page("2", 5) == 2)


def test_stroke_order():
    """笔顺优化：只改顺序与方向，不改点坐标；空行程显著变短。"""
    print("[笔顺优化]")
    # 四条互相远离的短横，字体原始顺序故意排成「上下乱跳」
    raw = [
        Stroke([(0.0, 0.0), (10.0, 0.0)]),      # 顶部
        Stroke([(0.0, 90.0), (10.0, 90.0)]),    # 底部
        Stroke([(0.0, 20.0), (10.0, 20.0)]),    # 靠上
        Stroke([(0.0, 70.0), (10.0, 70.0)]),    # 靠下
    ]
    before = stroke_travel(raw)
    opt = optimize_strokes(raw)
    after = stroke_travel(opt)
    check("笔画数不变", len(opt) == len(raw), "%d vs %d" % (len(opt), len(raw)))
    check("空行程显著变短", after < before * 0.5,
          "%.1f -> %.1f" % (before, after))
    # 点集完全一致（只是顺序/方向变了）
    def norm(s):
        return sorted((round(x, 6), round(y, 6)) for x, y in s.points)
    check("点坐标未被改动",
          sorted(norm(s) for s in opt) == sorted(norm(s) for s in raw))
    # 原始输入不被就地修改
    check("不修改传入的笔画", raw[0].points[0] == (0.0, 0.0))

    # 单笔/空输入
    check("单笔原样返回", len(optimize_strokes([Stroke([(0.0, 0.0), (1.0, 1.0)])])) == 1)
    check("空输入返回空", optimize_strokes([]) == [])

    # 反向确实被使用：两条笔画首尾相接时，反向后空行程为 0
    pair = [Stroke([(0.0, 0.0), (10.0, 0.0)]),
            Stroke([(30.0, 0.0), (10.0, 0.0)])]
    check("会整笔反向以缩短空行程", stroke_travel(optimize_strokes(pair)) < 1e-6,
          "%.3f" % stroke_travel(optimize_strokes(pair)))

    # 起点衔接：给定上一字笔尖位置时，第一笔应靠近它
    far = [Stroke([(100.0, 100.0), (110.0, 100.0)]),
           Stroke([(0.0, 0.0), (10.0, 0.0)])]
    check("按起点选第一笔",
          optimize_strokes(far, start=(0.0, 0.0))[0].points[0] == (0.0, 0.0))

    # 排版层：optimize=True 时字形不变、笔画数不变、空行程变短
    font = _FakeFontT()
    lay = Layout(size=10.0, origin_x=0.0, origin_y=0.0, tracking=0.0,
                 line_height=14.0, page_width=100.0)
    plain = text_to_strokes("丁丁", font, lay)
    tuned = text_to_strokes("丁丁", font, lay, optimize=True)
    check("排版优化后笔画数不变", len(tuned) == len(plain),
          "%d vs %d" % (len(tuned), len(plain)))
    check("排版优化后空行程不增",
          stroke_travel(tuned) <= stroke_travel(plain) + 1e-6,
          "%.3f -> %.3f" % (stroke_travel(plain), stroke_travel(tuned)))
    check("排版优化不改变点集",
          sorted(norm(s) for s in tuned) == sorted(norm(s) for s in plain))
    # 默认关闭，保持既有行为
    check("默认不优化", stroke_travel(text_to_strokes("丁丁", font, lay))
          == stroke_travel(plain))


def main():
    test_gcode()
    test_layout()
    test_orientation()
    test_paginate()
    test_paginate_multifont_wrap()
    test_fit_page()
    test_multi_font()
    test_error_classify()
    test_port_names()
    test_self_port()
    test_pause_resume()
    test_task_queue()
    test_paths()
    test_font_dir_memory()  # 含界面配置(ui)读写自检
    test_start_page()
    test_stroke_order()
    if FAILED:
        print("\n失败 %d 项: %s" % (len(FAILED), ", ".join(FAILED)))
        return 1
    print("\n全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

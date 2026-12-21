# -*- coding: utf-8 -*-
"""tkinter 界面层（由 app.py 在无命令行参数时导入）。

安全约定：
  * 开机自动连接默认开启：启动后只做一次“打开串口”的尝试，不发送任何运动指令。
  * 串口被任何程序占用时连接会失败，本程序不会抢占，也不会重试去抢，
    只记日志并保持未连接，正在使用该串口的程序不受影响。
  * 本程序自己连着的端口，再点“检测占用”会显示“本程序已连接”，不会误报占用。
  * 急停只停止队列并抬笔，不发软复位。
"""
import os
import queue
import random
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import gcode
import paths
from gcode import MotionConfig, stroke_travel, strokes_to_gcode
from gfont import (GFont, Layout, clamp_start_page, missing_chars, paginate_text,
                    text_to_strokes, text_to_strokes_multi,
                    text_to_strokes_multi_grouped)
from serial_ctl import Controller, scan_ports, probe_port_status, HAS_SERIAL

APP_TITLE = "写字机器人控制台"

# 字体预览用的候选字符池：常用汉字 + 字母数字 + 标点。
# 随机刷新时从“字体实际拥有的字形”里抽取，保证预览一定能画出来。
PREVIEW_CHAR_POOL = (
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强决放声目许及方色春清念实材"
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    "，。！？、；：“”‘’（）《》"
)
PREVIEW_CHARS_PER_REFRESH = 8   # 每次随机抽几个字预览
PREVIEW_CHARS_PER_LINE = 4      # 预览分两行，每行几个字

# 字体混用固定为随机：逐字在已加载的多套字体间随机挑选，模仿人写字的字体变化
MIX_MODE = "random"

# 开机自动连接：只在“还没枚举到串口”时重试（USB 刚开机还没识别出来），
# 一旦端口存在就只试一次，失败不重试，避免打扰正在使用该串口的程序。
AUTO_CONNECT_DELAY_MS = 600
AUTO_CONNECT_RETRIES = 5
AUTO_CONNECT_RETRY_MS = 2000


def fmt_duration(seconds) -> str:
    """把秒数格式化成 mm:ss（超过 1 小时为 h:mm:ss）"""
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d:%02d:%02d" % (h, m, s)
    return "%02d:%02d" % (m, s)


class App(tk.Tk):
    # 这些控件的值会在退出时保存、启动时恢复。命名约定：变量名 = "<key>_var"；
    # 文字框(text) 与已加载字体列表(loaded_fonts) 另外单独处理。
    # 串口(port/baud) 和自动连接(auto_connect) 沿用 paths 里原有的扁平键。
    PERSIST_KEYS = (
        "jog", "feed", "zup", "zdown", "zspeed", "cmd",
        "ox", "oy", "pw", "ph", "margin", "lines", "fill",
        "track", "step", "simp", "smooth", "seed", "home", "optorder",
    )

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1180x860")
        self.minsize(1000, 700)

        self.cfg = MotionConfig()
        self._ui_cache = paths.load_ui()   # 上次保存的界面配置，启动时只读一次
        self._save_job = None              # 延迟保存的 after 句柄
        self.fonts = []                 # 已加载的字体（可多套，用于混排）
        self.font_dir = tk.StringVar(value=paths.start_font_dir())
        # 字体预览：当前预览的字体/字符，目录字体的加载缓存
        self.preview_font = None
        self.preview_text = ""
        self._preview_from_loaded = False
        self._font_cache = {}           # 路径 -> GFont，避免每次点选都重新读盘
        self.auto_conn_var = tk.BooleanVar(
            value=bool(paths.get_setting(paths.CFG_KEY_AUTO_CONNECT, True)))
        self._auto_conn_tried = False   # 本次启动是否已经自动试过连接
        self._auto_conn_pending = False  # 自动连接的结果还没回来
        self._pump_id = None             # 事件轮询的 after 句柄
        self._auto_id = None             # 自动连接/重试的 after 句柄
        self.strokes = []               # 当前页的笔画（预览/导出用）
        self.gcode_lines = []           # 当前页的 G-code
        self.pages = []                 # 分页结果：[{text, strokes, gcode}]
        self.page_idx = 0               # 当前预览的是第几页
        self._write_state = "idle"      # idle / writing / waiting / done
        self._write_page = 0            # 正在写/等待翻页的是第几页
        self._write_start = 0           # 本轮书写的起始页（从当前预览页开始）
        self._write_token = -1           # 当前书写任务代号，用于丢弃旧任务的残留事件
        self._page_start_char = {}      # 页号 -> 该页从哪个字开始写（默认 0）
        self._start_choices = []        # 当前页可选字符在 text 中的下标
        self._char_boxes = []           # 预览画布上每个字的点击热区（画布坐标）
        self._paused = False            # 书写中是否被用户暂停
        # 用时统计：当前页已用（暂停期间不计时）与上一页总用时
        self._last_page_elapsed = None  # 上一页写完的用时（秒），None=还没写完过
        self._cur_elapsed = 0.0         # 当前页已累计用时（秒）
        self._timer_t0 = None           # 当前计时段起点（monotonic），暂停/停止时为 None
        self._timer_job = None          # 定时刷新用时的 after 句柄
        self.layout = None              # 最近一次生成用的排版参数
        self.page_rect = None           # 页面外框 (x0, y0, x1, y1)，机器坐标
        self._ev = queue.Queue()

        self.ctl = Controller(self._on_ctl_event)

        self._build_ui()
        self._restore_fonts()
        self._refresh_ports()
        self._pump_id = self.after(80, self._pump_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.log("平台: %s | 配置: %s" % (paths.platform_label(), paths.config_file()))
        self.log("字体目录: %s%s" % (self.font_dir.get(),
                                   "（上次记住的）"
                                   if paths.remembered_font_dir() else "（默认）"))
        if self.auto_conn_var.get():
            self._auto_id = self.after(AUTO_CONNECT_DELAY_MS, self._auto_connect)
        else:
            self.log("开机自动连接已关闭，需要手动点“连接”。")

    # ================= UI =================
    def _build_ui(self):
        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="串口:").pack(side="left")
        self.port_var = tk.StringVar(value=str(paths.get_setting(paths.CFG_KEY_PORT, "")))
        self.port_cb = ttk.Combobox(top, textvariable=self.port_var, width=16,
                                    state="readonly")
        self.port_cb.pack(side="left", padx=4)
        ttk.Button(top, text="刷新", command=self._refresh_ports, width=6).pack(side="left")
        ttk.Label(top, text="  波特率:").pack(side="left")
        self.baud_var = tk.StringVar(
            value=str(paths.get_setting(paths.CFG_KEY_BAUD, "115200")))
        ttk.Combobox(top, textvariable=self.baud_var, width=8, state="readonly",
                     values=["9600", "57600", "115200", "250000"]).pack(side="left", padx=4)

        self.btn_conn = ttk.Button(top, text="连接", command=self._toggle_connect, width=8)
        self.btn_conn.pack(side="left", padx=6)
        ttk.Button(top, text="检测占用", command=self._check_busy, width=9).pack(side="left")
        ttk.Checkbutton(top, text="开机自动连接", variable=self.auto_conn_var,
                        command=self._on_auto_conn_toggle).pack(side="left", padx=(8, 0))
        self.lbl_status = ttk.Label(top, text="● 未连接", foreground="#b8860b")
        self.lbl_status.pack(side="left", padx=8)

        ttk.Button(top, text="急停", command=self._estop, width=8).pack(side="right")
        ttk.Label(top, text="（急停=停队列+抬笔）", foreground="#888").pack(side="right", padx=4)

        nb = ttk.Notebook(self)
        self.nb = nb
        nb.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self._build_tab_write(nb)
        self._build_tab_font(nb)
        self._build_tab_manual(nb)
        self._build_tab_log(nb)

        prog_row = ttk.Frame(self)
        prog_row.pack(fill="x", padx=10, pady=(0, 8))
        self.progress = ttk.Progressbar(prog_row, maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        self.lbl_time = ttk.Label(prog_row, text="", foreground="#555")
        self.lbl_time.pack(side="left", padx=(10, 0))
        self._update_time_label()

        # 任何可调参数变化都安排一次延迟保存；trace 可叠加，不影响布局刷新 trace
        for key in self.PERSIST_KEYS:
            getattr(self, key + "_var").trace_add("write", self._schedule_save)
        self.text_box.bind("<KeyRelease>", self._schedule_save)
        self.text_box.bind("<KeyRelease>", self._update_text_status, add="+")
        self.text_box.bind("<KeyRelease>", lambda e: self._text_search(jump=False),
                           add="+")
        # 串口/波特率仍用原有扁平键，波特率改了就记住（不必等到连接成功）
        self.baud_var.trace_add("write", lambda *_a: paths.set_setting(
            paths.CFG_KEY_BAUD, str(self.baud_var.get())))

    # ---------- 配置持久化 ----------
    def _saved(self, key, default):
        """读取上次保存的界面值；按 default 类型强制转换，缺失/损坏时兜底"""
        v = self._ui_cache.get(key, default)
        if v is None:
            return default
        try:
            if isinstance(default, bool):
                return v if isinstance(v, bool) else bool(int(v))
            if isinstance(default, int):
                return int(v)
            if isinstance(default, float):
                return float(v)
            return str(v)
        except (ValueError, TypeError):
            return default

    def _schedule_save(self, *_args):
        """参数变化后防抖写盘：连续修改只在最后一次 400ms 后落盘一次"""
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except (tk.TclError, ValueError):
                pass
        self._save_job = self.after(400, self._save_ui_state)

    def _save_ui_state(self):
        """把当前所有可调参数、文字、已加载字体列表写进用户配置"""
        self._save_job = None
        if not self.winfo_exists():
            return
        values = {k: getattr(self, k + "_var").get() for k in self.PERSIST_KEYS}
        values["text"] = self.text_box.get("1.0", "end-1c")
        values["loaded_fonts"] = [f.path for f in self.fonts]
        if paths.save_ui(values) is None:
            self.log("[警告] 界面配置未能保存（%s）" % paths.config_file())

    # ---------- 手动控制 ----------
    def _build_tab_manual(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="  手动控制  ")

        left = ttk.LabelFrame(f, text="点动 (mm)", padding=10)
        left.pack(side="left", fill="y")

        self.jog_var = tk.DoubleVar(value=self._saved("jog", 5.0))
        ttk.Label(left, text="步长:").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(left, from_=0.1, to=50, increment=0.5, textvariable=self.jog_var,
                    width=8).grid(row=0, column=1, padx=4)
        for c in range(3):
            left.columnconfigure(c, weight=1)

        ttk.Button(left, text="Y-", width=6,
                   command=lambda: self._jog(0, -1)).grid(row=1, column=1, pady=4)
        ttk.Button(left, text="X-", width=6,
                   command=lambda: self._jog(-1, 0)).grid(row=2, column=0, padx=4)
        ttk.Button(left, text="X+", width=6,
                   command=lambda: self._jog(1, 0)).grid(row=2, column=2, padx=4)
        ttk.Button(left, text="Y+", width=6,
                   command=lambda: self._jog(0, 1)).grid(row=3, column=1, pady=4)

        ttk.Separator(left, orient="horizontal").grid(row=4, column=0, columnspan=3,
                                                      sticky="ew", pady=10)
        ttk.Button(left, text="抬笔", command=self._pen_up).grid(row=5, column=0,
                                                                pady=3, sticky="ew")
        ttk.Button(left, text="落笔", command=self._pen_down).grid(row=5, column=2,
                                                                 pady=3, sticky="ew")
        ttk.Button(left, text="回原点", command=self._home).grid(row=6, column=0,
                                                                columnspan=3, pady=3, sticky="ew")
        ttk.Button(left, text="当前 XY 设为原点",
                   command=self._set_origin_xy).grid(row=7, column=0, columnspan=3,
                                                     pady=3, sticky="ew")

        right = ttk.LabelFrame(f, text="运动参数", padding=10)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))

        self.feed_var = tk.DoubleVar(value=self._saved("feed", self.cfg.feed))
        self.zup_var = tk.DoubleVar(value=self._saved("zup", self.cfg.z_up))
        self.zdown_var = tk.DoubleVar(value=self._saved("zdown", self.cfg.z_down))
        self.zspeed_var = tk.DoubleVar(value=self._saved("zspeed", self.cfg.z_speed))
        rows = [
            ("写字速度 F (mm/min)", self.feed_var),
            ("抬笔高度 Z (mm)", self.zup_var),
            ("落笔高度 Z (mm)", self.zdown_var),
            ("Z 轴速度 F", self.zspeed_var),
        ]
        for i, (label, var) in enumerate(rows):
            ttk.Label(right, text=label).grid(row=i, column=0, sticky="w", pady=4)
            ttk.Entry(right, textvariable=var, width=12).grid(row=i, column=1, padx=6)

        ttk.Separator(right, orient="horizontal").grid(row=len(rows), column=0,
                                                       columnspan=2, sticky="ew", pady=10)
        ttk.Label(right, text="发送单条 G-code:").grid(row=len(rows) + 1, column=0,
                                                     sticky="w")
        self.cmd_var = tk.StringVar(value=str(self._saved("cmd", "G90")))
        ent = ttk.Entry(right, textvariable=self.cmd_var, width=30)
        ent.grid(row=len(rows) + 2, column=0, columnspan=2, sticky="ew", pady=4)
        ent.bind("<Return>", lambda e: self._send_one())
        ttk.Button(right, text="发送", command=self._send_one).grid(row=len(rows) + 3,
                                                                  column=0, sticky="w")

        ttk.Label(right, foreground="#888", justify="left",
                  text="提示：坐标为绝对坐标(G90)，单位 mm。\n"
                       "抓包实测：抬笔 Z0.0 / 落笔 Z6.0，写字 F8000。\n"
                       "“当前 XY 设为原点”= G92 X0 Y0，只把当前 X/Y 设为工作原点，Z 不变。\n"
                       "不确定时先抬笔再点动，避免笔尖拖墨。").grid(
            row=len(rows) + 4, column=0, columnspan=2, sticky="w", pady=(14, 0))

    # ---------- 写字 ----------
    def _build_tab_write(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="  写字  ")

        # 文字区加大后，下方控件会整体下移；用滚动容器保证它们仍可访问
        holder = ttk.Frame(f)
        holder.pack(side="left", fill="y")
        self._write_canvas = tk.Canvas(holder, highlightthickness=0, width=1,
                                       yscrollincrement=24)
        lsb = ttk.Scrollbar(holder, orient="vertical",
                            command=self._write_canvas.yview)
        self._write_canvas.configure(yscrollcommand=lsb.set)
        lsb.pack(side="right", fill="y")
        self._write_canvas.pack(side="left", fill="y", expand=True)
        left = ttk.Frame(self._write_canvas)
        self._write_left = left
        self._write_canvas.create_window((0, 0), window=left, anchor="nw")
        left.bind("<Configure>", self._on_write_left_configure)

        hdr = ttk.Frame(left)
        hdr.pack(fill="x")
        ttk.Label(hdr, text="要写的文字:").pack(side="left")
        ttk.Label(hdr, text="Ctrl+A 全选 · Ctrl+F 查找 · 右键菜单 · Ctrl+Z 撤销",
                  foreground="#888").pack(side="left", padx=6)

        editor = ttk.Frame(left)
        editor.pack(fill="x", pady=4)
        tools = ttk.Frame(editor)
        tools.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(tools, text="查找:").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(tools, textvariable=self.search_var, width=12)
        self.search_entry.pack(side="left", padx=3)
        ttk.Button(tools, text="上一个", width=7,
                   command=lambda: self._text_search_jump(-1)).pack(side="left")
        ttk.Button(tools, text="下一个", width=7,
                   command=lambda: self._text_search_jump(1)).pack(side="left", padx=3)
        self.lbl_search_info = ttk.Label(tools, text="", foreground="#b8860b", width=8)
        self.lbl_search_info.pack(side="left", padx=3)
        ttk.Button(tools, text="全选", width=6,
                   command=self._text_select_all).pack(side="left", padx=(6, 0))
        ttk.Button(tools, text="清空", width=6,
                   command=self._text_clear).pack(side="left", padx=3)

        self.text_box = tk.Text(editor, width=52, height=16, wrap="none", undo=True,
                                exportselection=False)
        ysb = ttk.Scrollbar(editor, orient="vertical", command=self.text_box.yview)
        xsb = ttk.Scrollbar(editor, orient="horizontal", command=self.text_box.xview)
        self.text_box.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.text_box.grid(row=1, column=0, sticky="nsew")
        ysb.grid(row=1, column=1, sticky="ns")
        xsb.grid(row=2, column=0, sticky="ew")
        editor.columnconfigure(0, weight=1)
        self.lbl_text_status = ttk.Label(editor, text="", foreground="#888")
        self.lbl_text_status.grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self.text_box.insert("1.0", str(self._saved("text", "你好")))
        self._init_text_editor()

        page = ttk.LabelFrame(left, text="页面与排版（行距/字高自动计算）", padding=8)
        page.pack(fill="x", pady=6)

        # 默认值：页面原点 (0,0)、107×158 mm、边距 0、16 行、字间距 0
        self.ox_var = tk.DoubleVar(value=self._saved("ox", 0.0))
        self.oy_var = tk.DoubleVar(value=self._saved("oy", 0.0))
        self.pw_var = tk.DoubleVar(value=self._saved("pw", 107.0))
        self.ph_var = tk.DoubleVar(value=self._saved("ph", 158.0))
        self.margin_var = tk.DoubleVar(value=self._saved("margin", 0.0))
        self.lines_var = tk.IntVar(value=self._saved("lines", 16))
        self.fill_var = tk.DoubleVar(value=self._saved("fill", 0.75))
        self.track_var = tk.DoubleVar(value=self._saved("track", 0.0))
        self.step_var = tk.DoubleVar(value=self._saved("step", 0.0))
        self.simp_var = tk.DoubleVar(value=self._saved("simp", 0.05))
        self.smooth_var = tk.DoubleVar(value=self._saved("smooth", 0.3))

        rows = [
            ("页面原点 X", self.ox_var),
            ("页面原点 Y", self.oy_var),
            ("页面宽 mm", self.pw_var),
            ("页面高 mm", self.ph_var),
            ("页边距 mm", self.margin_var),
            ("总行数", self.lines_var),
            ("字高占行距比例", self.fill_var),
            ("字间距 mm", self.track_var),
            ("离散步长(0=不细分)", self.step_var),
            ("折线简化容差 mm(0=不简化)", self.simp_var),
            ("笔画平滑(0=不平滑)", self.smooth_var),
        ]
        for i, (label, var) in enumerate(rows):
            ttk.Label(page, text=label).grid(row=i, column=0, sticky="w", pady=1)
            ttk.Entry(page, textvariable=var, width=10).grid(row=i, column=1, padx=4)
            var.trace_add("write", lambda *_a: self._update_layout_info())

        ttk.Label(page, text="随机种子(0=每次不同)").grid(row=len(rows), column=0,
                                                     sticky="w", pady=1)
        self.seed_var = tk.IntVar(value=self._saved("seed", 0))
        ttk.Entry(page, textvariable=self.seed_var, width=10).grid(
            row=len(rows), column=1, padx=4)

        self.lbl_layout = ttk.Label(page, text="", foreground="#080", justify="left")
        self.lbl_layout.grid(row=len(rows) + 1, column=0, columnspan=2, sticky="w",
                             pady=(6, 0))

        self.home_var = tk.BooleanVar(value=self._saved("home", True))
        ttk.Checkbutton(left, text="每页写完回原点", variable=self.home_var).pack(anchor="w",
                                                                              pady=4)
        self.optorder_var = tk.BooleanVar(value=self._saved("optorder", True))
        ttk.Checkbutton(left, text="优化笔顺（减少抬笔空行程）",
                        variable=self.optorder_var).pack(anchor="w", pady=(0, 4))

        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=8)
        ttk.Button(btns, text="生成预览", command=self._generate).pack(side="left")
        self.btn_start = ttk.Button(btns, text="开始书写", command=self._start_write)
        self.btn_start.pack(side="left", padx=6)
        self.btn_pause = ttk.Button(btns, text="暂停", command=self._toggle_pause,
                                    state="disabled")
        self.btn_pause.pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="导出 G-code", command=self._export).pack(side="left")

        # 翻页导航 + 继续书写（每页写完后等用户手动换纸）
        nav = ttk.Frame(left)
        nav.pack(fill="x", pady=(0, 4))
        self.btn_prev = ttk.Button(nav, text="◀ 上一页", command=lambda: self._goto_page(-1),
                                   width=9)
        self.btn_prev.pack(side="left")
        self.lbl_page = ttk.Label(nav, text="第 0 / 0 页", width=12, anchor="center")
        self.lbl_page.pack(side="left", padx=4)
        self.btn_next = ttk.Button(nav, text="下一页 ▶", command=lambda: self._goto_page(1),
                                   width=9)
        self.btn_next.pack(side="left")

        # 从本页哪个字开始写：可点选预览上的字，也可在下拉框里选
        startrow = ttk.Frame(left)
        startrow.pack(fill="x", pady=(2, 2))
        ttk.Label(startrow, text="本页起始字:").pack(side="left")
        self.start_char_var = tk.StringVar()
        self.start_char_combo = ttk.Combobox(startrow, textvariable=self.start_char_var,
                                             state="readonly", width=10)
        self.start_char_combo.pack(side="left", padx=4)
        self.start_char_combo.bind("<<ComboboxSelected>>", self._on_start_char_combo)
        ttk.Button(startrow, text="从第 1 字", command=self._reset_start_char,
                   width=9).pack(side="left")
        self.lbl_start_hint = ttk.Label(left, text="点预览上的字可设为起点；灰色=已写过，蓝色=待写",
                                        foreground="#888", justify="left", wraplength=300)
        self.lbl_start_hint.pack(fill="x", pady=(0, 2))

        self.btn_cont = ttk.Button(left, text="继续书写下一页", command=self._continue_write,
                                   state="disabled")
        self.btn_cont.pack(fill="x", pady=(2, 4))

        # 换纸提示条：写完一页后醒目提示
        self.lbl_hint = ttk.Label(left, text="", foreground="#b8860b", justify="left",
                                  wraplength=300)
        self.lbl_hint.pack(fill="x", pady=(0, 4))

        right = ttk.Frame(f)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        ttk.Label(right, text="页面预览（俯视，Y 向下；虚线框=页面范围）").pack(anchor="w")
        self.canvas = tk.Canvas(right, bg="white", highlightthickness=1,
                                highlightbackground="#ccc")
        self.canvas.pack(fill="both", expand=True)
        # 画布尺寸变化（首次布局/窗口缩放）时重绘，否则生成时宽度为 1 会画到可视区外
        self.canvas.bind("<Configure>", lambda e: self._draw_preview())
        self.canvas.bind("<Button-1>", self._on_preview_click)
        self.lbl_preview = ttk.Label(right, text="尚未生成", foreground="#666")
        self.lbl_preview.pack(anchor="w", pady=4)

        self._update_layout_info()
        self._update_nav()
        self._bind_write_wheel()

    # ---------- 写字页文字编辑框 ----------
    def _on_write_left_configure(self, _e=None):
        """左栏内容变化（含首次布局）时同步滚动区域与可视宽度。"""
        cv = self._write_canvas
        cv.configure(scrollregion=cv.bbox("all"))
        w = self._write_left.winfo_reqwidth()
        if w > cv.winfo_width():
            cv.configure(width=w)

    def _bind_write_wheel(self):
        """鼠标滚轮滚整个左栏；文本框自己有滚动条，交给它自己处理。"""
        cv = self._write_canvas

        def on_wheel(e):
            if getattr(e, "num", 0) == 4:
                d = -1
            elif getattr(e, "num", 0) == 5:
                d = 1
            else:
                d = -1 if getattr(e, "delta", 0) > 0 else 1
            cv.yview_scroll(d, "units")
            return "break"

        def walk(w):
            if w is self.text_box:
                return                       # 文本框内滚轮只滚文本内容
            for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                w.bind(ev, on_wheel, add="+")
            for c in w.winfo_children():
                walk(c)

        walk(self._write_left)
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            cv.bind(ev, on_wheel)

    def _init_text_editor(self):
        """快捷键、右键菜单、搜索高亮与状态栏。"""
        box = self.text_box
        box.tag_configure("search_hit", background="#ffe08a")
        box.tag_configure("search_cur", background="#f5a623")
        box.tag_raise("sel")
        self._search_matches = []
        self._search_pos = -1
        self.search_var.trace_add("write", lambda *_a: self._text_search(jump=True))

        box.bind("<Control-a>", self._text_select_all)
        box.bind("<Control-f>", lambda e: self._text_focus_search())
        box.bind("<Control-z>", lambda e: self._text_undo())
        box.bind("<Control-y>", lambda e: self._text_redo())
        box.bind("<Button-3>", self._text_popup)
        self.bind("<Control-f>", self._on_ctrl_f)     # 焦点不在文本框时也能唤起查找
        self.search_entry.bind("<Return>", lambda e: self._text_search_jump(1))
        self.search_entry.bind("<Shift-Return>", lambda e: self._text_search_jump(-1))
        self.search_entry.bind("<Escape>", self._text_close_search)
        self.search_entry.bind("<Control-a>",
                               lambda e: (self.search_entry.select_range(0, "end"),
                                          "break")[1])

        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="撤销  Ctrl+Z", command=self._text_undo)
        menu.add_command(label="重做  Ctrl+Y", command=self._text_redo)
        menu.add_separator()
        menu.add_command(label="剪切  Ctrl+X", command=self._text_cut)
        menu.add_command(label="复制  Ctrl+C", command=self._text_copy)
        menu.add_command(label="粘贴  Ctrl+V", command=self._text_paste)
        menu.add_separator()
        menu.add_command(label="全选  Ctrl+A", command=self._text_select_all)
        menu.add_command(label="查找  Ctrl+F", command=self._text_focus_search)
        menu.add_separator()
        menu.add_command(label="清空", command=self._text_clear)
        self._text_menu = menu
        self._update_text_status()

    def _on_ctrl_f(self, _e=None):
        try:
            if self.nb.index(self.nb.select()) != 0:
                return
        except tk.TclError:
            return
        self._text_focus_search()
        return "break"

    def _text_focus_search(self, _e=None):
        self.search_entry.focus_set()
        self.search_entry.select_range(0, "end")
        return "break"

    def _text_close_search(self, _e=None):
        self.search_var.set("")
        self.text_box.focus_set()
        return "break"

    def _after_text_change(self):
        self._update_text_status()
        self._text_search(jump=False)
        self._schedule_save()

    def _update_text_status(self, *_a):
        txt = self.text_box.get("1.0", "end-1c")
        self.lbl_text_status.config(
            text="共 %d 字 · %d 行" % (len(txt.replace("\n", "")),
                                     txt.count("\n") + 1))

    def _text_select_all(self, _e=None):
        box = self.text_box
        box.focus_set()
        box.tag_remove("sel", "1.0", "end")
        box.tag_add("sel", "1.0", "end-1c")
        box.mark_set("insert", "1.0")
        box.see("1.0")
        return "break"

    def _text_undo(self, _e=None):
        try:
            self.text_box.edit_undo()
        except tk.TclError:
            pass
        self._after_text_change()
        return "break"

    def _text_redo(self, _e=None):
        try:
            self.text_box.edit_redo()
        except tk.TclError:
            pass
        self._after_text_change()
        return "break"

    def _text_cut(self):
        self.text_box.focus_set()
        self.text_box.event_generate("<<Cut>>")
        self._after_text_change()

    def _text_copy(self):
        self.text_box.focus_set()
        self.text_box.event_generate("<<Copy>>")

    def _text_paste(self):
        self.text_box.focus_set()
        self.text_box.event_generate("<<Paste>>")
        self._after_text_change()

    def _text_clear(self):
        self.text_box.delete("1.0", "end")
        self._after_text_change()

    def _text_popup(self, e):
        self.text_box.focus_set()
        try:
            self._text_menu.tk_popup(e.x_root, e.y_root)
        finally:
            self._text_menu.grab_release()
        return "break"

    def _text_search(self, jump=False, *_a):
        """高亮所有匹配；jump=True 时定位到第一个。"""
        box = self.text_box
        box.tag_remove("search_hit", "1.0", "end")
        box.tag_remove("search_cur", "1.0", "end")
        needle = self.search_var.get()
        self._search_matches = []
        self._search_pos = -1
        if not needle:
            self.lbl_search_info.config(text="")
            return
        idx = "1.0"
        while True:
            idx = box.search(needle, idx, stopindex="end", nocase=1)
            if not idx:
                break
            end = "%s+%dc" % (idx, len(needle))
            self._search_matches.append((idx, end))
            box.tag_add("search_hit", idx, end)
            idx = end
        n = len(self._search_matches)
        self.lbl_search_info.config(text="%d 处" % n if n else "无匹配")
        if n and jump:
            self._text_search_jump(1)

    def _text_search_jump(self, delta):
        n = len(self._search_matches)
        if not n:
            self.lbl_search_info.config(text="无匹配")
            return
        box = self.text_box
        box.tag_remove("search_cur", "1.0", "end")
        self._search_pos = (self._search_pos + delta) % n
        s, e = self._search_matches[self._search_pos]
        box.tag_add("search_cur", s, e)
        box.mark_set("insert", s)
        box.see(s)
        self.lbl_search_info.config(text="%d / %d" % (self._search_pos + 1, n))
        return "break"

    # ---------- 字体 ----------
    def _build_tab_font(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="  字体  ")

        drow = ttk.Frame(f)
        drow.pack(fill="x")
        ttk.Label(drow, text="字体目录:").pack(side="left")
        ttk.Entry(drow, textvariable=self.font_dir).pack(side="left", fill="x",
                                                         expand=True, padx=6)
        ttk.Button(drow, text="选择目录", command=self._pick_font_dir).pack(side="left")
        ttk.Button(drow, text="重新扫描", command=self._scan_font_dir).pack(side="left",
                                                                          padx=6)
        ttk.Button(drow, text="默认目录", command=self._reset_font_dir).pack(side="left")

        mid = ttk.Frame(f)
        mid.pack(fill="both", expand=True, pady=(8, 0))

        lcol = ttk.Frame(mid)
        lcol.pack(side="left", fill="both", expand=True)
        ttk.Label(lcol, text="目录里的字体（Ctrl/Shift 可多选；双击=加入混排）:").pack(anchor="w")
        self.font_list = tk.Listbox(lcol, height=10, selectmode=tk.EXTENDED,
                                    exportselection=False)
        self.font_list.pack(fill="both", expand=True, pady=4)
        self.font_list.bind("<Double-Button-1>", self._on_font_dblclick)
        self.font_list.bind("<<ListboxSelect>>", self._on_font_list_select)

        lbtn = ttk.Frame(lcol)
        lbtn.pack(fill="x")
        ttk.Button(lbtn, text="加载选中（追加到混排）",
                   command=self._load_selected).pack(side="left")
        ttk.Button(lbtn, text="浏览文件...", command=self._pick_font).pack(side="left", padx=6)

        rcol = ttk.Frame(mid)
        rcol.pack(side="left", fill="both", expand=True, padx=(12, 0))
        ttk.Label(rcol, text="已加载的混排字体（按顺序）:").pack(anchor="w")
        self.loaded_list = tk.Listbox(rcol, height=10, selectmode=tk.EXTENDED,
                                      exportselection=False)
        self.loaded_list.pack(fill="both", expand=True, pady=4)
        self.loaded_list.bind("<<ListboxSelect>>", self._on_loaded_list_select)

        rbtn = ttk.Frame(rcol)
        rbtn.pack(fill="x")
        ttk.Button(rbtn, text="移除选中", command=self._remove_loaded).pack(side="left")
        ttk.Button(rbtn, text="清空", command=self._clear_loaded).pack(side="left", padx=6)
        ttk.Button(rbtn, text="上移", command=lambda: self._move_loaded(-1)).pack(side="left")
        ttk.Button(rbtn, text="下移", command=lambda: self._move_loaded(1)).pack(side="left",
                                                                             padx=6)

        # ---- 字体预览：选中字体后按真实笔画渲染，可随机换字 ----
        pcol = ttk.LabelFrame(mid, text="字体预览", padding=8)
        pcol.pack(side="left", fill="y", padx=(12, 0))
        self.lbl_preview_font = ttk.Label(pcol, text="未选择字体", foreground="#666",
                                          wraplength=260)
        self.lbl_preview_font.pack(anchor="w")
        self.preview_canvas = tk.Canvas(pcol, bg="white", width=270, height=240,
                                        highlightthickness=1,
                                        highlightbackground="#ccc")
        self.preview_canvas.pack(fill="both", expand=True, pady=6)
        self.preview_canvas.bind("<Configure>", lambda e: self._draw_font_preview())

        prow = ttk.Frame(pcol)
        prow.pack(fill="x")
        ttk.Button(prow, text="随机换字", command=self._randomize_preview,
                   width=10).pack(side="left")
        ttk.Button(prow, text="用写字文字", command=self._preview_write_text,
                   width=11).pack(side="left", padx=6)

        ttk.Label(pcol, text="预览字符（回车应用）:", foreground="#666").pack(
            anchor="w", pady=(6, 0))
        self.preview_text_var = tk.StringVar()
        pentry = ttk.Entry(pcol, textvariable=self.preview_text_var, width=22)
        pentry.pack(fill="x", pady=2)
        pentry.bind("<Return>", lambda e: self._apply_preview_text())
        self.lbl_preview_info = ttk.Label(pcol, text="", foreground="#888",
                                          wraplength=260)
        self.lbl_preview_info.pack(anchor="w")

        self.lbl_font = ttk.Label(f, text="未加载字体", foreground="#666")
        self.lbl_font.pack(anchor="w", pady=(8, 0))

        ttk.Label(f, foreground="#888", justify="left",
                  text="说明：可同时加载多套 gfont，写字时逐字随机挑选字体，"
                       "模仿人写字的字体变化。\n"
                       "v5 gfont 的字形 ZIP 是明文，直接解析，无需解密元数据。\n"
                       "默认字体目录是用户主目录（Linux 取 $HOME），"
                       "用“选择目录”改过的目录会自动记住，下次启动沿用；"
                       "点“默认目录”可恢复默认。\n"
                       "环境变量 %s 只在没有记住的目录时生效。\n"
                       "字体预览：在左右任一列表点选一套字体即可查看笔画效果；"
                       "点“随机换字”用随机字符重新预览，也可在下方输入字符后回车。"
                       % paths.ENV_FONT_DIR).pack(anchor="w", pady=6)

        self._scan_font_dir(remember=False)

    # ---------- 日志 ----------
    def _build_tab_log(self, nb):
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text="  日志  ")
        self.log_box = tk.Text(f, wrap="none", font=paths.monospace_font())
        self.log_box.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(f, command=self.log_box.yview)
        sb.pack(side="right", fill="y")
        self.log_box.configure(yscrollcommand=sb.set)

    # ================= 逻辑 =================
    def log(self, msg):
        self.log_box.insert("end", str(msg) + "\n")
        self.log_box.see("end")

    def _refresh_ports(self):
        ports = scan_ports()
        self.port_cb["values"] = ports
        cur = self.port_var.get().strip()
        if ports and (not cur or cur not in ports):
            # 记住的端口还在就沿用，否则退回列表第一个（CH340 优先）
            saved = str(paths.get_setting(paths.CFG_KEY_PORT, "")).strip()
            self.port_var.set(saved if saved in ports else ports[0])
        if not ports:
            self.log("未发现串口" + ("" if HAS_SERIAL else "（pyserial 未安装）"))

    def _apply_cfg(self):
        try:
            self.cfg.feed = float(self.feed_var.get())
            self.cfg.z_up = float(self.zup_var.get())
            self.cfg.z_down = float(self.zdown_var.get())
            self.cfg.z_speed = float(self.zspeed_var.get())
        except (ValueError, tk.TclError):
            messagebox.showerror("参数错误", "运动参数必须是数字")
            return False
        return True

    def _require_conn(self):
        if not self.ctl.connected:
            messagebox.showwarning("未连接", "请先连接串口。\n"
                                             "（如果开机自动连接失败，多半是串口正被别的程序占用；"
                                             "本程序不会抢占它）")
            return False
        return True

    def _on_auto_conn_toggle(self):
        on = bool(self.auto_conn_var.get())
        paths.set_setting(paths.CFG_KEY_AUTO_CONNECT, on)
        self.log("开机自动连接：%s" % ("已开启" if on else "已关闭"))
        if on and not self.ctl.connected and not self._auto_conn_tried:
            self._auto_id = self.after(200, self._auto_connect)

    def _auto_connect(self, attempt=1):
        """开机自动尝试连接一次。

        只打开串口，不发送任何运动指令。端口被别的程序占用时 open 会失败，
        此时不重试、不抢占，保持未连接。
        """
        if not self.auto_conn_var.get() or self.ctl.connected:
            return
        self._auto_conn_tried = True
        if not HAS_SERIAL:
            self.log("开机自动连接跳过：未安装 pyserial")
            return

        ports = scan_ports()
        if not ports:
            if attempt <= AUTO_CONNECT_RETRIES:
                self.log("开机自动连接：还没发现串口，%d 秒后重试（%d/%d）"
                         % (AUTO_CONNECT_RETRY_MS // 1000, attempt,
                            AUTO_CONNECT_RETRIES))
                self._auto_conn_tried = False
                self._auto_id = self.after(AUTO_CONNECT_RETRY_MS,
                                           lambda: self._auto_connect(attempt + 1))
            else:
                self.log("开机自动连接：仍未发现串口，已放弃。"
                         "插好 USB 后点“刷新”再点“连接”。")
            return

        self.port_cb["values"] = ports
        port = self.port_var.get().strip()
        if port not in ports:
            saved = str(paths.get_setting(paths.CFG_KEY_PORT, "")).strip()
            port = saved if saved in ports else ports[0]
            self.port_var.set(port)
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            baud = 115200
        self.log("开机自动连接：尝试 %s @ %d（只打开串口，不发送任何指令）" % (port, baud))
        self._auto_conn_pending = True
        self.ctl.connect(port, baud)

    def _remember_port(self, port):
        """连接成功后记住端口和波特率，下次开机自动连它"""
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            baud = 115200
        paths.set_setting(paths.CFG_KEY_PORT, str(port))
        paths.set_setting(paths.CFG_KEY_BAUD, str(baud))

    def _toggle_connect(self):
        if self.ctl.connected:
            self.ctl.disconnect()
            return
        port = self.port_var.get().strip()
        if not port:
            messagebox.showwarning("未选择串口", "请先选择串口")
            return
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            baud = 115200
        # 直接尝试打开：被占用就会失败，不抢占、不依赖任何软件名
        self.ctl.connect(port, baud)

    def _check_busy(self):
        """探测当前串口是否被其他程序占用（与具体软件无关；本程序自己连着的不算）"""
        port = self.port_var.get().strip()
        if not port:
            messagebox.showwarning("未选择串口", "请先选择串口")
            return
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            baud = 115200
        status, msg = probe_port_status(port, baud, self_port=self.ctl.connected_port)
        self.log("检测 %s：%s" % (port, msg))
        if status == "self":
            self.lbl_status.config(text="● 本程序已连接 %s" % port, foreground="#080")
            messagebox.showinfo("检测结果",
                                "串口 %s 已由本程序连接，不是别的程序占用。\n"
                                "要把串口让给别的软件，请先点“断开”。" % port)
        elif status == "free":
            self.lbl_status.config(text="● %s 空闲" % port, foreground="#080")
            messagebox.showinfo("检测结果", "串口 %s 空闲可用。" % port)
        elif status == "busy":
            self.lbl_status.config(text="● %s 被占用" % port, foreground="#c00")
            messagebox.showwarning(
                "串口被占用",
                "串口 %s 已被其他程序占用。\n\n"
                "本程序不会抢占它 —— 请先关闭正在使用该串口的程序，"
                "或改选其它串口。" % port)
        elif status == "permission":
            self.lbl_status.config(text="● %s 无权限" % port, foreground="#c00")
            messagebox.showerror(
                "没有访问权限",
                "串口 %s 无法打开：当前用户没有访问权限。\n\n"
                "Linux/macOS 请把用户加入串口所属组（通常 dialout）；\n"
                "NixOS 可用本项目 flake 的 nixosModule 自动配置。" % port)
        else:
            self.lbl_status.config(text="● %s 不可用" % port, foreground="#c00")
            messagebox.showerror("检测结果", "串口 %s %s" % (port, msg))

    def _estop(self):
        self.ctl.emergency_stop()
        self._write_token = -1        # 急停后所有在途任务事件都不再被采纳
        self.log(">>> 用户触发急停")
        if self._write_state in ("writing", "waiting"):
            self._write_state = "idle"
            self._paused = False
            self.lbl_hint.config(text="已急停。确认无误后重新点“开始书写”。",
                                 foreground="#c00")
            self._update_nav()

    def _jog(self, dx, dy):
        if not self._require_conn() or not self._apply_cfg():
            return
        step = float(self.jog_var.get())
        # 相对点动：先抬笔，用 G91 相对模式移动，再恢复 G90
        lines = [gcode.pen_up(self.cfg),
                 "G91",
                 gcode.rapid_to(dx * step, dy * step, self.cfg),
                 "G90"]
        self.ctl.run(lines, "点动")

    def _pen_up(self):
        if self._require_conn() and self._apply_cfg():
            self.ctl.run([gcode.pen_up(self.cfg)], "抬笔")

    def _pen_down(self):
        if self._require_conn() and self._apply_cfg():
            self.ctl.run([gcode.pen_down(self.cfg)], "落笔")

    def _home(self):
        if self._require_conn():
            self.ctl.run([gcode.pen_up(self.cfg), gcode.home()], "回原点")

    def _set_origin_xy(self):
        """把当前位置设为 XY 工作原点（G92）；Z 轴坐标保持不变。"""
        if not self._require_conn():
            return
        # 只带 X0 Y0，不带 Z：G92 不带 Z 时 Z 的工作坐标不受影响，
        # 不会把当前笔高误设成 0。
        self.ctl.run(["G92 X0 Y0"], "XY 设为原点")
        self.log("已发送 G92 X0 Y0：当前 XY 设为工作原点 (0, 0)，Z 轴坐标不变；"
                 "之后“回原点”和绝对坐标都以该点为基准。")

    def _send_one(self):
        if not self._require_conn():
            return
        line = self.cmd_var.get().strip()
        if not line:
            return
        self.ctl.run([line], "单条指令")

    # ---------- 字体 ----------
    def _scan_font_dir(self, remember=True):
        self.font_list.delete(0, "end")
        d = self.font_dir.get().strip()
        if not d or not os.path.isdir(d):
            self.font_list.insert("end", "（目录不存在：%s）" % d)
            return
        for name in sorted(os.listdir(d)):
            if name.lower().endswith(".gfont"):
                self.font_list.insert("end", name)
        if remember and d != (paths.remembered_font_dir() or ""):
            # 手改输入框后点“重新扫描”也算一次选择，同样记住
            self._remember_font_dir(d)

    def _remember_font_dir(self, d):
        """把当前字体目录写进用户配置（失败只记日志，不影响使用）"""
        p = paths.remember_font_dir(d)
        if p:
            self.log("字体目录已记住：%s（%s）" % (d, p))
        else:
            self.log("字体目录未能写入配置（%s），本次仍然有效" % paths.config_file())

    def _pick_font_dir(self):
        d = self.font_dir.get().strip()
        chosen = filedialog.askdirectory(title="选择 gfont 字体目录",
                                         initialdir=d if os.path.isdir(d) else None)
        if not chosen:
            return
        self.font_dir.set(chosen)
        self._scan_font_dir(remember=False)
        self._remember_font_dir(chosen)
        self.log("字体目录已设为 %s，下次启动自动沿用（默认目录是用户主目录 %s）"
                 % (chosen, paths.home_dir()))

    def _reset_font_dir(self):
        """清除记住的目录，回到默认（环境变量 > 用户主目录）"""
        paths.remember_font_dir("")
        d = paths.default_font_dir()
        self.font_dir.set(d)
        self._scan_font_dir(remember=False)
        self.log("字体目录已恢复默认：%s" % d)

    def _on_font_dblclick(self, _evt=None):
        sel = self.font_list.curselection()
        if not sel:
            return
        name = self.font_list.get(sel[0])
        self._load_fonts([os.path.join(self.font_dir.get().strip(), name)])

    def _load_selected(self):
        sel = self.font_list.curselection()
        if not sel:
            messagebox.showwarning("字体", "请先在左侧列表里选中一个或多个字体")
            return
        d = self.font_dir.get().strip()
        self._load_fonts([os.path.join(d, self.font_list.get(i)) for i in sel])

    def _pick_font(self):
        d = self.font_dir.get().strip()
        picked = filedialog.askopenfilenames(
            title="选择 gfont 字体（可多选）",
            initialdir=d if os.path.isdir(d) else ".",
            filetypes=[("gfont 字体", "*.gfont"), ("所有文件", "*.*")])
        if picked:
            self._load_fonts(list(picked))

    def _load_fonts(self, file_paths):
        """加载一个或多个字体，追加到混排列表（已加载的跳过）"""
        loaded, failed, skipped = [], [], []
        have = {os.path.normcase(os.path.abspath(f.path)) for f in self.fonts}
        for p in file_paths:
            key = os.path.normcase(os.path.abspath(p))
            if key in have:
                skipped.append(os.path.basename(p))
                continue
            try:
                font = GFont.load(p)
            except Exception as e:
                failed.append((os.path.basename(p), str(e)))
                continue
            self.fonts.append(font)
            have.add(key)
            loaded.append((os.path.basename(p), len(font.glyphs)))

        self._refresh_loaded()
        for name, n in loaded:
            self.log("字体已加载: %s (%d 字形)" % (name, n))
        if skipped:
            self.log("已在混排列表中，跳过: %s" % ", ".join(skipped))
        if failed:
            self.log("[错误] 加载失败: " + "; ".join("%s(%s)" % x for x in failed))
            messagebox.showerror("字体加载失败",
                                 "\n".join("%s：%s" % x for x in failed))
        elif not loaded and skipped:
            messagebox.showinfo("字体", "选中的字体都已经在混排列表里了")

    def _restore_fonts(self):
        """启动时静默恢复上次加载的混排字体；失效文件跳过，不弹框打扰"""
        saved = paths.get_ui("loaded_fonts", [])
        if not isinstance(saved, list):
            return
        ok, missing = [], []
        have = {os.path.normcase(os.path.abspath(f.path)) for f in self.fonts}
        for p in saved:
            if not isinstance(p, str):
                continue
            key = os.path.normcase(os.path.abspath(p))
            if key in have:
                continue
            if not os.path.isfile(p):
                missing.append(os.path.basename(p))
                continue
            try:
                self.fonts.append(GFont.load(p))
                have.add(key)
                ok.append(os.path.basename(p))
            except Exception:
                missing.append(os.path.basename(p))
        if ok:
            self._refresh_loaded()
            self.log("已恢复上次加载的字体 %d 套：%s" % (len(ok), "、".join(ok)))
        if missing:
            self.log("上次的字体有 %d 个已失效，已跳过：%s"
                     % (len(missing), "、".join(missing)))

    def _refresh_loaded(self):
        self.loaded_list.delete(0, "end")
        for f in self.fonts:
            self.loaded_list.insert("end", "%s  (v%d, %d 字形)" % (
                os.path.basename(f.path), f.version, len(f.glyphs)))
        # 预览的字体若从混排列表里移除了，清掉预览避免显示已不存在的字体
        if (self._preview_from_loaded and self.preview_font is not None
                and self.preview_font not in self.fonts):
            self.preview_font = None
            self.preview_text = ""
            self.preview_text_var.set("")
            self.lbl_preview_font.config(text="未选择字体", foreground="#666")
            self.lbl_preview_info.config(text="")
            self._draw_font_preview()
        if not self.fonts:
            self.lbl_font.config(text="未加载字体", foreground="#666")
        else:
            self.lbl_font.config(
                text="混排字体 %d 套：%s" % (
                    len(self.fonts),
                    "、".join(os.path.basename(f.path) for f in self.fonts)),
                foreground="#080")
        # 字体增删/移动都会走到这里，顺带安排一次保存
        self._schedule_save()

    def _remove_loaded(self):
        for i in sorted(self.loaded_list.curselection(), reverse=True):
            del self.fonts[i]
        self._refresh_loaded()

    def _clear_loaded(self):
        self.fonts = []
        self._refresh_loaded()

    def _move_loaded(self, delta):
        for i in self.loaded_list.curselection():
            j = i + delta
            if 0 <= j < len(self.fonts):
                self.fonts[i], self.fonts[j] = self.fonts[j], self.fonts[i]
                self._refresh_loaded()
                self.loaded_list.selection_set(j)

    # ---------- 字体预览 ----------
    def _on_font_list_select(self, _evt=None):
        """点选目录里的字体：加载（带缓存）并预览。"""
        sel = self.font_list.curselection()
        if not sel:
            return
        name = self.font_list.get(sel[0])
        if not name or name.startswith("（"):
            return
        self._preview_from_loaded = False
        path = os.path.join(self.font_dir.get().strip(), name)
        font = self._font_cache.get(path)
        if font is None:
            try:
                font = GFont.load(path)
            except Exception as e:
                self.preview_font = None
                self.lbl_preview_font.config(text="加载失败：%s" % e, foreground="#c00")
                self._draw_font_preview()
                return
            self._font_cache[path] = font
        self._set_preview_font(font, name)

    def _on_loaded_list_select(self, _evt=None):
        """点选已加载的混排字体：预览该套字体。"""
        sel = self.loaded_list.curselection()
        if not sel:
            return
        i = sel[0]
        if 0 <= i < len(self.fonts):
            self._preview_from_loaded = True
            self._set_preview_font(self.fonts[i])

    def _set_preview_font(self, font, name=None):
        self.preview_font = font
        label = name or os.path.basename(font.path)
        self.lbl_preview_font.config(
            text="%s（v%d，%d 字形）" % (label, font.version, len(font.glyphs)),
            foreground="#080")
        self._randomize_preview()

    def _randomize_preview(self):
        """从字体实际拥有的字形里随机抽一组字符预览（每次不同）。"""
        font = self.preview_font
        if font is None:
            self.preview_text = ""
            self.preview_text_var.set("")
            self._draw_font_preview()
            return
        pool = [ch for ch in PREVIEW_CHAR_POOL if font.has(ch)]
        if len(pool) < PREVIEW_CHARS_PER_REFRESH:
            # 冷门字体：补足它自己拥有的可打印字形
            for cp in sorted(font.glyphs):
                try:
                    ch = chr(cp)
                except ValueError:
                    continue
                if ch.isprintable() and ch not in pool:
                    pool.append(ch)
        n = min(PREVIEW_CHARS_PER_REFRESH, len(pool))
        chars = random.sample(pool, n) if n else []
        self.preview_text = "".join(chars)
        self.preview_text_var.set(self.preview_text)
        self._draw_font_preview()

    def _apply_preview_text(self):
        """回车应用输入框里自定义的预览字符。"""
        self.preview_text = self.preview_text_var.get().strip()
        self._draw_font_preview()

    def _preview_write_text(self):
        """取写字页的文字（去掉空白）作为预览字符。"""
        text = self.text_box.get("1.0", "end-1c")
        chars = [ch for ch in text if not ch.isspace()][:PREVIEW_CHARS_PER_REFRESH]
        if not chars:
            return
        self.preview_text = "".join(chars)
        self.preview_text_var.set(self.preview_text)
        self._draw_font_preview()

    def _draw_font_preview(self):
        """用真实笔画在预览画布上渲染当前字符；画布尺寸变化时会重画。"""
        if not hasattr(self, "preview_canvas"):
            return
        c = self.preview_canvas
        c.delete("all")
        w, h = max(1, c.winfo_width()), max(1, c.winfo_height())
        if w <= 2 or h <= 2:
            return
        font = self.preview_font
        if font is None:
            c.create_text(w // 2, h // 2, text="请在左侧列表点选一套字体",
                          fill="#888")
            return
        text = self.preview_text
        if not text:
            c.create_text(w // 2, h // 2, text="（没有可预览的字符）", fill="#888")
            return

        # 分行渲染：每行独立排版，避免一次排太长被缩得看不清
        strokes = []
        lines = [text[i:i + PREVIEW_CHARS_PER_LINE]
                 for i in range(0, len(text), PREVIEW_CHARS_PER_LINE)]
        for i, line in enumerate(lines):
            lay = Layout(size=10.0, origin_x=0.0,
                         origin_y=i * 14.0, tracking=1.5, line_height=14.0)
            strokes.extend(text_to_strokes(line, font, lay))
        if not strokes:
            c.create_text(w // 2, h // 2, text="字体缺少这些字符", fill="#888")
            return

        xs = [p[0] for s in strokes for p in s.points]
        ys = [p[1] for s in strokes for p in s.points]
        xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
        pad = 16
        sc = min((w - 2 * pad) / max(1e-6, xmax - xmin),
                 (h - 2 * pad) / max(1e-6, ymax - ymin))
        ox = pad + (w - 2 * pad - (xmax - xmin) * sc) / 2
        oy = pad + (h - 2 * pad - (ymax - ymin) * sc) / 2

        def tx(x):
            return ox + (x - xmin) * sc

        def ty(y):
            return oy + (y - ymin) * sc

        for s in strokes:
            pts = []
            for (x, y) in s.points:
                pts.extend((tx(x), ty(y)))
            if len(pts) >= 4:
                c.create_line(*pts, fill="#1f6feb", width=1.8,
                              capstyle="round", joinstyle="round")
        self.lbl_preview_info.config(
            text="%d 字符 · %d 笔%s" % (
                len(text), len(strokes),
                "（部分缺字）" if any(not font.has(ch) for ch in text) else ""))

    # ---------- 排版 ----------
    def _make_layout(self):
        """按页面尺寸 + 行数生成排版参数；参数非法时返回 None"""
        try:
            return Layout.fit_page(
                page_w=float(self.pw_var.get()),
                page_h=float(self.ph_var.get()),
                lines=int(self.lines_var.get()),
                margin=float(self.margin_var.get()),
                fill=float(self.fill_var.get()),
                tracking=float(self.track_var.get()),
                origin_x=float(self.ox_var.get()),
                origin_y=float(self.oy_var.get()))
        except (ValueError, tk.TclError):
            return None

    def _update_layout_info(self):
        lay = self._make_layout()
        if lay is None:
            self.lbl_layout.config(text="排版参数必须是数字", foreground="#c00")
            return
        self.lbl_layout.config(
            text="自动计算：行距 %.2f mm · 字高 %.2f mm · 每行约 %d 字" % (
                lay.line_height, lay.size, lay.chars_per_line),
            foreground="#080")

    def _mix_mode(self):
        return MIX_MODE

    # ---------- 写字 ----------
    def _generate(self, silent=False):
        """把输入框里的整段文字按页面切分，逐页生成笔画与 G-code。

        生成后停在第 1 页预览；用「上一页/下一页」翻看各页。
        """
        if not self.fonts:
            if not silent:
                messagebox.showwarning("字体", "请先在“字体”页加载至少一套 gfont")
            return False
        text = self.text_box.get("1.0", "end").rstrip("\n")
        if not text.strip():
            if not silent:
                messagebox.showwarning("文字", "请输入要写的文字")
            return False
        missing = missing_chars(text, self.fonts)
        if missing and not silent:
            if not messagebox.askyesno("缺字", "所有字体都缺少以下字符：%s\n仍要继续吗？" %
                                       " ".join(missing)):
                return False

        layout = self._make_layout()
        if layout is None:
            messagebox.showerror("参数错误", "页面/排版参数必须是数字")
            return False
        try:
            step = float(self.step_var.get())
            want_lines = max(1, int(self.lines_var.get()))
            margin = float(self.margin_var.get())
            pw = float(self.pw_var.get())
            ph = float(self.ph_var.get())
            simp = max(0.0, float(self.simp_var.get()))
            smooth = min(1.0, max(0.0, float(self.smooth_var.get())))
        except (ValueError, tk.TclError):
            messagebox.showerror("参数错误", "页面/排版参数必须是数字")
            return False

        # 字体混用固定为随机；种子 0 = 每次不同
        try:
            s = int(self.seed_var.get())
        except (ValueError, tk.TclError):
            s = 0
        seed = s if s > 0 else random.randint(1, 999999)

        # 切页：每页 want_lines 行；分页与渲染共用同一套逐字定位（含字体选择与墨迹宽度）
        chunks = paginate_text(text, layout, want_lines, fonts=self.fonts,
                               mode=self._mix_mode(), seed=seed)
        opt = bool(self.optorder_var.get())
        pages = []
        raw_pts = 0
        travel_raw = 0.0
        travel_opt = 0.0
        for chunk in chunks:
            if opt:
                # 先按字体原始顺序渲染一遍，只用来统计优化前的空行程（不生成 G-code）
                plain = text_to_strokes_multi(chunk, self.fonts, layout,
                                              mode=self._mix_mode(), seed=seed)
                travel_raw += stroke_travel(plain)
            # 按字分组渲染：笔画列表与 chunk 的每个字符一一对应，
            # 这样可以从任意字起笔（只发后面的笔画）。
            char_strokes, strokes = text_to_strokes_multi_grouped(
                chunk, self.fonts, layout, mode=self._mix_mode(), seed=seed,
                optimize=opt)
            if not strokes:
                continue
            if opt:
                travel_opt += stroke_travel(strokes)
            raw_pts += sum(len(s.points) for s in strokes)
            gparams = dict(step=step, go_home=self.home_var.get(),
                           simplify=simp, smooth=smooth)
            lines = strokes_to_gcode(strokes, self.cfg, **gparams)
            pages.append({"text": chunk, "strokes": strokes, "gcode": lines,
                          "char_strokes": char_strokes, "gparams": gparams})

        if not pages:
            messagebox.showwarning("无内容", "没有可书写的笔画（文字全是空格或字体缺字）")
            return False

        self.layout = layout
        self.page_rect = (layout.origin_x - margin, layout.origin_y - margin,
                          layout.origin_x - margin + pw, layout.origin_y - margin + ph)
        self.pages = pages
        self._write_state = "idle"
        self._paused = False
        self._write_page = 0
        self._page_start_char = {}      # 重新生成后，各页起点恢复从头开始
        self._show_page(0)

        total_strokes = sum(len(p["strokes"]) for p in pages)
        total_lines = sum(len(p["gcode"]) for p in pages)
        self.lbl_preview.config(
            text="共 %d 页 | 笔画 %d 条 | G-code %d 行 | 字体 %d 套%s" % (
                len(pages), total_strokes, total_lines, len(self.fonts),
                (" | 缺字: " + "".join(missing)) if missing else ""))
        self.lbl_hint.config(text="")
        self.log("已生成 %d 页：共 %d 笔 / %d 行 G-code（字高 %.2f mm，行距 %.2f mm%s）" % (
            len(pages), total_strokes, total_lines, layout.size, layout.line_height,
            "，随机种子 %d" % seed if seed else ""))
        if simp > 0:
            self.log("折线简化容差 %.3f mm：原始点 %d → 精简后 %d 条 G1（少发 %d 条）" % (
                simp, raw_pts, total_lines, max(0, raw_pts - total_lines)))
        if opt and travel_raw > 0:
            self.log("笔顺优化：抬笔空行程 %.1f → %.1f mm（少走 %.1f%%）" % (
                travel_raw, travel_opt,
                (1.0 - travel_opt / travel_raw) * 100.0))
        return True

    def _show_page(self, idx):
        """把第 idx 页装载到预览区（不发送任何指令）"""
        if not self.pages:
            self.strokes = []
            self.gcode_lines = []
            self._update_nav()
            self._draw_preview()
            return
        idx = max(0, min(idx, len(self.pages) - 1))
        self.page_idx = idx
        p = self.pages[idx]
        self.strokes = p["strokes"]
        self.gcode_lines = p["gcode"]
        self._refresh_start_ui()
        self._update_nav()
        self._draw_preview()
        self.after(60, self._draw_preview)   # 首次布局完成后再画一次

    def _goto_page(self, delta):
        if not self.pages:
            return
        self._show_page(self.page_idx + delta)

    def _update_nav(self):
        """刷新翻页导航与按钮可用状态"""
        n = len(self.pages)
        if n:
            self.lbl_page.config(text="第 %d / %d 页" % (self.page_idx + 1, n))
        else:
            self.lbl_page.config(text="第 0 / 0 页")
        idle = self._write_state in ("idle", "done")
        self.btn_prev.config(state="normal" if (n and idle and self.page_idx > 0)
                             else "disabled")
        self.btn_next.config(state="normal" if (n and idle and self.page_idx < n - 1)
                             else "disabled")
        # 按钮上同时标出起点页和起始字，避免误从第一个字开始
        sc = self._get_start_char()
        where = ("第 %d 页" % (self.page_idx + 1)) + \
                ("·第 %d 字" % (sc + 1) if sc > 0 else "")
        start_label = ("开始书写（%s）" % where) if n else "开始书写"
        self.btn_start.config(state="normal" if (n and idle) else "disabled",
                              text=start_label)
        self.btn_cont.config(state="normal" if self._write_state == "waiting"
                             else "disabled")
        writing = self._write_state == "writing"
        self.btn_pause.config(state="normal" if writing else "disabled",
                              text="继续" if (writing and self._paused) else "暂停")

    def _count_lines(self, layout):
        """当前页实际用了几行（按笔画起点所在行号统计）"""
        ys = [s.points[0][1] for s in self.strokes if s.points]
        if not ys:
            return 0
        lh = max(1e-6, layout.line_height)
        rows = set(int((y - layout.origin_y) / lh + 1e-6) for y in ys)
        return len(rows)

    # ---------- 从任意字开始书写 ----------
    def _page_chars(self, idx=None):
        """取当前（或指定）页的字符分组；旧数据没有分组时用整页笔画兜底。"""
        if idx is None:
            idx = self.page_idx
        if not (0 <= idx < len(self.pages)):
            return [], []
        p = self.pages[idx]
        groups = p.get("char_strokes")
        text = p.get("text", "")
        if groups is None or len(groups) != len(text):
            groups = [p.get("strokes", [])] if p.get("strokes") else []
        return text, groups

    def _get_start_char(self, idx=None):
        if idx is None:
            idx = self.page_idx
        return self._page_start_char.get(idx, 0)

    def _refresh_start_ui(self):
        """重建下拉框选项，并同步起点提示。"""
        text, groups = self._page_chars()
        self._start_choices = [i for i, g in enumerate(groups) if g]
        values = ["%d %s" % (i + 1, text[i] if i < len(text) else "?")
                  for i in self._start_choices]
        self.start_char_combo["values"] = values
        start = self._get_start_char()
        if start in self._start_choices:
            self.start_char_combo.current(self._start_choices.index(start))
        else:
            self.start_char_combo.set("")
        if values:
            self.lbl_start_hint.config(
                text="起点：第 %d 字“%s”｜点预览上的字可改；灰=已写，蓝=待写"
                     % (start + 1, text[start] if start < len(text) else "?"),
                foreground="#b8860b")
        else:
            self.lbl_start_hint.config(
                text="点预览上的字可设为起点；灰色=已写过，蓝色=待写",
                foreground="#888")

    def _set_start_char(self, char_idx, page_idx=None):
        """把某字设为该页起点；空格/换行等无笔画的字顺延到下一个有笔画的字。"""
        if page_idx is None:
            page_idx = self.page_idx
        _text, groups = self._page_chars(page_idx)
        if not groups:
            return
        if char_idx < 0:
            char_idx = 0
        char_idx = min(char_idx, len(groups) - 1)
        if not groups[char_idx]:
            for j in range(char_idx, len(groups)):
                if groups[j]:
                    char_idx = j
                    break
            else:
                for j in range(char_idx - 1, -1, -1):
                    if groups[j]:
                        char_idx = j
                        break
        self._page_start_char[page_idx] = char_idx
        if page_idx == self.page_idx:
            self._refresh_start_ui()
            self._update_nav()
            self._draw_preview()

    def _reset_start_char(self):
        if not self.pages:
            return
        self._set_start_char(0)

    def _on_start_char_combo(self, _evt=None):
        i = self.start_char_combo.current()
        if 0 <= i < len(self._start_choices):
            self._set_start_char(self._start_choices[i])

    def _on_preview_click(self, evt):
        """点预览画布上的字，把它设为本页起点。"""
        if not hasattr(self, "_char_boxes") or not self._char_boxes:
            return
        x, y = evt.x, evt.y
        # 优先命中所点字的外框；否则取中心最近且距离不太远的字
        hit = None
        for char_idx, x0, y0, x1, y1 in self._char_boxes:
            if x0 <= x <= x1 and y0 <= y <= y1:
                hit = char_idx
                break
        if hit is None:
            best = None
            for char_idx, x0, y0, x1, y1 in self._char_boxes:
                d = ((x - (x0 + x1) / 2) ** 2 + (y - (y0 + y1) / 2) ** 2) ** 0.5
                if best is None or d < best[0]:
                    best = (d, char_idx)
            if best is not None and best[0] < 40:
                hit = best[1]
        if hit is not None:
            self._set_start_char(hit)

    def _draw_preview(self):
        c = self.canvas
        c.delete("all")
        if not self.strokes and self.page_rect is None:
            return
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        if w <= 2 or h <= 2:
            # 画布尚未完成布局，稍后由 <Configure> 重绘
            return

        # 取景范围：页面框 + 笔画
        xs = [p[0] for s in self.strokes for p in s.points]
        ys = [p[1] for s in self.strokes for p in s.points]
        if self.page_rect:
            xs += [self.page_rect[0], self.page_rect[2]]
            ys += [self.page_rect[1], self.page_rect[3]]
        if not xs:
            return
        xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)

        pad = 24
        sx = (w - 2 * pad) / max(1e-6, xmax - xmin)
        sy = (h - 2 * pad) / max(1e-6, ymax - ymin)
        sc = min(sx, sy)
        ox = pad + (w - 2 * pad - (xmax - xmin) * sc) / 2
        oy = pad + (h - 2 * pad - (ymax - ymin) * sc) / 2

        def tx(x):
            return ox + (x - xmin) * sc

        def ty(y):
            return oy + (y - ymin) * sc   # Y 向下，与机器一致

        if self.page_rect and self.layout:
            px0, py0, px1, py1 = self.page_rect
            c.create_rectangle(tx(px0), ty(py0), tx(px1), ty(py1),
                               outline="#bbb", dash=(4, 3))
            # 每行的行底参考线
            lay = self.layout
            for i in range(max(1, int(self.lines_var.get()))):
                y = lay.origin_y + i * lay.line_height + lay.size
                c.create_line(tx(lay.origin_x), ty(y),
                              tx(lay.origin_x + (lay.page_width or 0)), ty(y),
                              fill="#eee")
        # 起点之前画浅灰（已写过），起点及之后画蓝色（本次会写）
        text, groups = self._page_chars()
        start = self._get_start_char()
        self._char_boxes = []
        for i, group in enumerate(groups):
            color = "#1f6feb" if i >= start else "#d8d8d8"
            bx0 = by0 = float("inf")
            bx1 = by1 = float("-inf")
            for s in group:
                pts = []
                for (x, y) in s.points:
                    pts.append(tx(x))
                    pts.append(ty(y))
                    bx0, bx1 = min(bx0, pts[-2]), max(bx1, pts[-2])
                    by0, by1 = min(by0, pts[-1]), max(by1, pts[-1])
                if len(pts) >= 4:
                    c.create_line(*pts, fill=color, width=1.5)
            if bx0 <= bx1:
                # 热区向外扩几像素，点字更容易命中
                self._char_boxes.append(
                    (i, bx0 - 4, by0 - 4, bx1 + 4, by1 + 4))
        # 圈出起笔的那个字
        for item in self._char_boxes:
            if item[0] == start:
                _, x0, y0, x1, y1 = item
                c.create_rectangle(x0, y0, x1, y1, outline="#e67e22", width=2)
                c.create_text(x0, max(8, y0 - 12), anchor="sw", fill="#e67e22",
                              text="从此处起笔")
                break
        c.create_text(8, 8, anchor="nw", fill="#666",
                      text="X %.1f~%.1f  Y %.1f~%.1f mm%s" % (
                          xmin, xmax, ymin, ymax,
                          "  |  从第 %d 字起写" % (start + 1) if start > 0 else ""))

    # ---------- 进度条用时统计 ----------
    def _current_elapsed(self) -> float:
        """当前页已用秒数（正在计时则加上本段已过时间）"""
        e = self._cur_elapsed
        if self._timer_t0 is not None:
            e += time.monotonic() - self._timer_t0
        return e

    def _update_time_label(self):
        if not hasattr(self, "lbl_time"):
            return
        last = ("上一页总用时 %s" % fmt_duration(self._last_page_elapsed)
                if self._last_page_elapsed is not None else "上一页总用时 --:--")
        cur = "本页已用 %s" % fmt_duration(self._current_elapsed())
        self.lbl_time.config(text="%s ｜ %s" % (last, cur))

    def _start_page_timer(self):
        """新一页开始书写：当前页用时清零重新计时，上一页用时保留"""
        self._cur_elapsed = 0.0
        self._timer_t0 = time.monotonic()
        self._update_time_label()
        if self._timer_job is not None:
            try:
                self.after_cancel(self._timer_job)
            except (tk.TclError, ValueError):
                pass
        self._timer_job = self.after(200, self._tick_page_timer)

    def _tick_page_timer(self):
        self._timer_job = None
        self._update_time_label()
        if self._write_state == "writing":
            self._timer_job = self.after(200, self._tick_page_timer)

    def _pause_page_timer(self):
        """暂停计时：把本段用时并入累计，计时起点清空"""
        if self._timer_t0 is not None:
            self._cur_elapsed += time.monotonic() - self._timer_t0
            self._timer_t0 = None
        self._update_time_label()

    def _resume_page_timer(self):
        if self._timer_t0 is None:
            self._timer_t0 = time.monotonic()

    def _finish_page_timer(self):
        """一页写完：停止计时，并把本页总用时记为“上一页总用时”"""
        self._pause_page_timer()
        self._last_page_elapsed = self._cur_elapsed
        self._update_time_label()
        return self._cur_elapsed

    def _start_write(self):
        """从当前预览页的选中字开始书写（默认第 1 页第 1 字）。

        翻到任意一页、再点选该页任意字后点“开始书写”，即从那个字开始；
        之前已写过的字不会重发，方便意外中断后续写。之后点“继续书写下一页”
        顺次往后（下一页默认从第 1 字开始）。不弹确认框，直接开写。
        """
        if self._write_state == "writing":
            return                    # 防止重复点击把整页指令排进队列
        if not self._require_conn():
            return
        if not self._apply_cfg():
            return
        if not self.pages:
            if not self._generate(silent=False):
                return
        if not self.pages:
            messagebox.showwarning("无内容", "没有可发送的指令")
            return
        # 从当前预览页、当前选中的字起写；page_idx 可能因翻页停在中途，先夹到合法范围
        start = clamp_start_page(self.page_idx, len(self.pages))
        start_char = self._get_start_char(start)
        self._write_start = start
        # 新一轮书写：清掉上一轮留下的“上一页用时”
        self._last_page_elapsed = None
        self._cur_elapsed = 0.0
        self._timer_t0 = None
        self._send_page(start, start_char)

    def _continue_write(self):
        """用户手动换好纸后点这个，才写下一页。"""
        if self._write_state != "waiting":
            return
        if not self._require_conn():
            return
        if not self._apply_cfg():
            return
        nxt = self._write_page + 1
        if nxt >= len(self.pages):
            self._write_state = "done"
            self._update_nav()
            return
        self._send_page(nxt)

    def _send_page(self, idx, start_char=0):
        """发送第 idx 页。start_char>0 时只发送该字及之后的笔画。"""
        self._write_page = idx
        self._write_state = "writing"
        self._paused = False
        self._show_page(idx)          # 预览跟着跳到正在写的那页
        page = self.pages[idx]
        groups = page.get("char_strokes") or []
        if groups:
            start_char = clamp_start_page(start_char, len(groups))
            while start_char < len(groups) - 1 and not groups[start_char]:
                start_char += 1
        if start_char > 0 and groups:
            subset = [s for g in groups[start_char:] for s in g]
            lines = strokes_to_gcode(subset, self.cfg, **page["gparams"])
            where = "第 %d 页·从第 %d 字“%s”" % (
                idx + 1, start_char + 1,
                page["text"][start_char] if start_char < len(page["text"]) else "?")
        else:
            lines = page["gcode"]
            where = "第 %d 页" % (idx + 1)
        self.lbl_hint.config(text="正在书写%s…" % where, foreground="#080")
        self.progress["value"] = 0
        self._start_page_timer()
        self._write_token = self.ctl.run(
            lines, where,
            pen_up_line=gcode.pen_up(self.cfg),
            pen_down_line=gcode.pen_down(self.cfg),
            z_down=self.cfg.z_down)
        self._update_nav()
        self.log("开始书写%s（%d 条指令）" % (where, len(lines)))

    def _toggle_pause(self):
        """书写中暂停 / 从暂停处继续。暂停时若笔在纸上会先抬笔。"""
        if self._write_state != "writing":
            return
        if not self._paused:
            self.ctl.pause()
            self.log(">>> 用户请求暂停")
        else:
            self.ctl.resume()
            self.log(">>> 用户请求继续")

    def _on_page_finished(self):
        """一页写完：若还有下一页，等用户手动换纸后点“继续书写”。"""
        done = self._write_page
        elapsed = self._finish_page_timer()
        if done + 1 < len(self.pages):
            self._write_state = "waiting"
            self.lbl_hint.config(
                text="第 %d 页已写完（用时 %s）。\n请手动换纸/翻页，纸面就位后点“继续书写下一页”。"
                     % (done + 1, fmt_duration(elapsed)),
                foreground="#b8860b")
            self.log("第 %d 页完成，用时 %s，等待换纸后点击“继续书写下一页”"
                     % (done + 1, fmt_duration(elapsed)))
        else:
            self._write_state = "done"
            written = done - self._write_start + 1
            if self._write_start == 0:
                scope = "全部 %d 页" % len(self.pages)
            elif written == 1:
                scope = "第 %d 页" % (done + 1)
            else:
                scope = "第 %d~%d 页（共 %d 页）" % (
                    self._write_start + 1, done + 1, written)
            self.lbl_hint.config(text="%s书写完成（本页用时 %s）。"
                                      % (scope, fmt_duration(elapsed)),
                                 foreground="#080")
            self.log("%s书写完成（本页用时 %s）" % (scope, fmt_duration(elapsed)))
        self._update_nav()

    def _export(self):
        """导出全部页的 G-code 到一个文件（页与页之间用 ; 注释分隔）。"""
        if not self.pages:
            if not self._generate(silent=True):
                messagebox.showwarning("导出", "请先加载字体并输入文字")
                return
        path = filedialog.asksaveasfilename(defaultextension=".nc",
                                            filetypes=[("G-code", "*.nc *.gcode *.txt")])
        if not path:
            return
        out = []
        for i, p in enumerate(self.pages):
            out.append("; ===== 第 %d / %d 页 =====" % (i + 1, len(self.pages)))
            out.extend(p["gcode"])
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        self.log("已导出 %d 页 / %d 行到 %s" % (
            len(self.pages), sum(len(p["gcode"]) for p in self.pages), path))
        messagebox.showinfo("导出成功", "已导出 %d 页 G-code" % len(self.pages))

    # ---------- 事件 ----------
    def _on_ctl_event(self, kind, payload):
        self._ev.put((kind, payload))

    def _pump_events(self):
        try:
            while True:
                kind, payload = self._ev.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "error":
                    token, msg = payload if isinstance(payload, tuple) else (-1, payload)
                    self.log("[错误] " + str(msg))
                    self.lbl_status.config(text="● 出错", foreground="#c00")
                    if self._auto_conn_pending:
                        self._auto_conn_pending = False
                        self.log("开机自动连接未成功，保持未连接。"
                                 "不会重试，也不会去抢正在使用该串口的程序；"
                                 "要连就手动点“连接”。")
                    if (self._write_state == "writing"
                            and (token == self._write_token or token == -1)):
                        # 书写中断：整批停掉，避免自动接着写下一页
                        self._write_state = "idle"
                        self._paused = False
                        self._pause_page_timer()
                        self.lbl_hint.config(text="书写中断：%s\n请排查后重新点“开始书写”。"
                                                       % msg, foreground="#c00")
                        self._update_nav()
                elif kind == "paused":
                    token, data = payload
                    if token != self._write_token:
                        continue
                    self._paused = True
                    self._pause_page_timer()
                    self.lbl_hint.config(
                        text="已暂停（已发 %d / %d 条，笔已抬起）。\n"
                             "点“继续”从暂停处接着写。" % (data[0], data[1]),
                        foreground="#b8860b")
                    self._update_nav()
                elif kind == "resumed":
                    token, _data = payload
                    if token != self._write_token:
                        continue
                    self._paused = False
                    self._resume_page_timer()
                    self.lbl_hint.config(text="继续书写第 %d / %d 页…" % (
                        self._write_page + 1, len(self.pages)), foreground="#080")
                    self._update_nav()
                elif kind == "connected":
                    self._auto_conn_pending = False
                    self.btn_conn.config(text="断开")
                    self.lbl_status.config(text="● 已连接 %s" % payload, foreground="#080")
                    self._remember_port(payload)
                elif kind == "disconnected":
                    self.btn_conn.config(text="连接")
                    self.lbl_status.config(text="● 未连接", foreground="#b8860b")
                    self._write_token = -1
                    if self._write_state in ("writing", "waiting"):
                        self._write_state = "idle"
                        self._paused = False
                        self._pause_page_timer()
                        self.lbl_hint.config(text="串口已断开，书写中止。", foreground="#c00")
                        self._update_nav()
                elif kind == "progress":
                    token, data = payload
                    if token != self._write_token:
                        continue
                    done, total, _label = data
                    self.progress["value"] = done * 100.0 / max(1, total)
                elif kind == "finished":
                    token, _label = payload
                    if token != self._write_token:
                        continue      # 已完成/已急停的旧任务，不再触发翻页或续写
                    self.progress["value"] = 100
                    self._paused = False
                    if self._write_state == "writing":
                        self._on_page_finished()
        except queue.Empty:
            pass
        if self.winfo_exists():
            self._pump_id = self.after(80, self._pump_events)

    def _on_close(self):
        # 输入框里手改过目录但没点“重新扫描”时，关闭前补记一次
        d = self.font_dir.get().strip()
        if d and os.path.isdir(d) and d != (paths.remembered_font_dir() or ""):
            paths.remember_font_dir(d)
        # 取消防抖定时器（否则窗口销毁后 400ms 的回调会去碰已销毁的控件），
        # 然后把当前全部界面配置立即写盘，保证最后一次修改不丢
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except (tk.TclError, ValueError):
                pass
            self._save_job = None
        self._save_ui_state()
        # 取消还没跑的定时器，避免窗口销毁后还去碰控件
        for attr in ("_pump_id", "_auto_id", "_timer_job"):
            aid = getattr(self, attr, None)
            if aid is not None:
                try:
                    self.after_cancel(aid)
                except (tk.TclError, ValueError):
                    pass
                setattr(self, attr, None)
        self.ctl.shutdown()
        self.destroy()


def main():
    """启动图形界面"""
    App().mainloop()

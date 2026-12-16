# -*- coding: utf-8 -*-
"""tkinter 界面层（由 app.py 在无命令行参数时导入）。

安全约定：
  * 启动时不连接串口，只有点击“连接”才打开。
  * 串口被任何程序占用时连接会失败，本程序不会抢占。
  * 急停只停止队列并抬笔，不发软复位。
"""
import os
import queue
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import gcode
import paths
from gcode import MotionConfig, strokes_to_gcode
from gfont import GFont, Layout, text_to_strokes
from serial_ctl import (Controller, scan_ports, probe_port_status,
                        describe_open_error, HAS_SERIAL)

APP_TITLE = "写字机器人控制台"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1000x680")
        self.minsize(900, 600)

        self.cfg = MotionConfig()
        self.font: GFont = None
        self.font_path = tk.StringVar()
        self.font_dir = tk.StringVar(value=paths.default_font_dir())
        self.strokes = []
        self.gcode_lines = []
        self._ev = queue.Queue()

        self.ctl = Controller(self._on_ctl_event)

        self._build_ui()
        self._refresh_ports()
        self.after(80, self._pump_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.log("平台: %s | 配置: %s" % (paths.platform_label(), paths.config_file()))
        self.log("字体目录: %s" % self.font_dir.get())

    # ================= UI =================
    def _build_ui(self):
        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="串口:").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_cb = ttk.Combobox(top, textvariable=self.port_var, width=16,
                                    state="readonly")
        self.port_cb.pack(side="left", padx=4)
        ttk.Button(top, text="刷新", command=self._refresh_ports, width=6).pack(side="left")
        ttk.Label(top, text="  波特率:").pack(side="left")
        self.baud_var = tk.StringVar(value="115200")
        ttk.Combobox(top, textvariable=self.baud_var, width=8, state="readonly",
                     values=["9600", "57600", "115200", "250000"]).pack(side="left", padx=4)

        self.btn_conn = ttk.Button(top, text="连接", command=self._toggle_connect, width=8)
        self.btn_conn.pack(side="left", padx=6)
        ttk.Button(top, text="检测占用", command=self._check_busy, width=9).pack(side="left")
        self.lbl_status = ttk.Label(top, text="● 未连接", foreground="#b8860b")
        self.lbl_status.pack(side="left", padx=8)

        ttk.Button(top, text="急停", command=self._estop, width=8).pack(side="right")
        ttk.Label(top, text="（急停=停队列+抬笔）", foreground="#888").pack(side="right", padx=4)

        nb = ttk.Notebook(self)
        self.nb = nb
        nb.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self._build_tab_manual(nb)
        self._build_tab_write(nb)
        self._build_tab_font(nb)
        self._build_tab_log(nb)

        self.progress = ttk.Progressbar(self, maximum=100)
        self.progress.pack(fill="x", padx=10, pady=(0, 8))

    # ---------- 手动控制 ----------
    def _build_tab_manual(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="  手动控制  ")

        left = ttk.LabelFrame(f, text="点动 (mm)", padding=10)
        left.pack(side="left", fill="y")

        self.jog_var = tk.DoubleVar(value=5.0)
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

        right = ttk.LabelFrame(f, text="运动参数", padding=10)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))

        self.feed_var = tk.DoubleVar(value=self.cfg.feed)
        self.zup_var = tk.DoubleVar(value=self.cfg.z_up)
        self.zdown_var = tk.DoubleVar(value=self.cfg.z_down)
        self.zspeed_var = tk.DoubleVar(value=self.cfg.z_speed)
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
        self.cmd_var = tk.StringVar(value="G90")
        ent = ttk.Entry(right, textvariable=self.cmd_var, width=30)
        ent.grid(row=len(rows) + 2, column=0, columnspan=2, sticky="ew", pady=4)
        ent.bind("<Return>", lambda e: self._send_one())
        ttk.Button(right, text="发送", command=self._send_one).grid(row=len(rows) + 3,
                                                                  column=0, sticky="w")

        ttk.Label(right, foreground="#888", justify="left",
                  text="提示：坐标为绝对坐标(G90)，单位 mm。\n"
                       "抓包实测：落笔 Z0.0 / 抬笔 Z6.0，写字 F8000。\n"
                       "不确定时先抬笔再点动，避免笔尖拖墨。").grid(
            row=len(rows) + 4, column=0, columnspan=2, sticky="w", pady=(14, 0))

    # ---------- 写字 ----------
    def _build_tab_write(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="  写字  ")

        left = ttk.Frame(f)
        left.pack(side="left", fill="y")

        ttk.Label(left, text="要写的文字:").pack(anchor="w")
        self.text_box = tk.Text(left, width=30, height=8, wrap="char")
        self.text_box.pack(fill="y", pady=4)
        self.text_box.insert("1.0", "你好")

        grid = ttk.Frame(left)
        grid.pack(fill="x", pady=6)
        self.size_var = tk.DoubleVar(value=10.0)
        self.ox_var = tk.DoubleVar(value=50.0)
        self.oy_var = tk.DoubleVar(value=128.0)
        self.track_var = tk.DoubleVar(value=1.0)
        self.lh_var = tk.DoubleVar(value=14.0)
        self.step_var = tk.DoubleVar(value=0.0)
        for i, (label, var) in enumerate([
            ("字高 mm", self.size_var),
            ("起点 X", self.ox_var),
            ("起点 Y", self.oy_var),
            ("字间距", self.track_var),
            ("行间距", self.lh_var),
            ("离散步长(0=不细分)", self.step_var),
        ]):
            ttk.Label(grid, text=label).grid(row=i, column=0, sticky="w", pady=2)
            ttk.Entry(grid, textvariable=var, width=10).grid(row=i, column=1, padx=4)

        self.home_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(left, text="写完回原点", variable=self.home_var).pack(anchor="w",
                                                                            pady=4)

        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=8)
        ttk.Button(btns, text="生成预览", command=self._generate).pack(side="left")
        ttk.Button(btns, text="开始书写", command=self._start_write).pack(side="left", padx=6)
        ttk.Button(btns, text="导出 G-code", command=self._export).pack(side="left")

        right = ttk.Frame(f)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        ttk.Label(right, text="路径预览（俯视，Y 向下）").pack(anchor="w")
        self.canvas = tk.Canvas(right, bg="white", highlightthickness=1,
                                highlightbackground="#ccc")
        self.canvas.pack(fill="both", expand=True)
        # 画布尺寸变化（首次布局/窗口缩放）时重绘，否则生成时宽度为 1 会画到可视区外
        self.canvas.bind("<Configure>", lambda e: self._draw_preview())
        self.lbl_preview = ttk.Label(right, text="尚未生成", foreground="#666")
        self.lbl_preview.pack(anchor="w", pady=4)

    # ---------- 字体 ----------
    def _build_tab_font(self, nb):
        f = ttk.Frame(nb, padding=12)
        nb.add(f, text="  字体  ")

        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Label(row, text="gfont 文件:").pack(side="left")
        ttk.Entry(row, textvariable=self.font_path).pack(side="left", fill="x",
                                                        expand=True, padx=6)
        ttk.Button(row, text="浏览...", command=self._pick_font).pack(side="left")
        ttk.Button(row, text="加载", command=self._load_font).pack(side="left", padx=6)

        drow = ttk.Frame(f)
        drow.pack(fill="x", pady=(8, 0))
        ttk.Label(drow, text="字体目录:").pack(side="left")
        ttk.Entry(drow, textvariable=self.font_dir).pack(side="left", fill="x",
                                                         expand=True, padx=6)
        ttk.Button(drow, text="选择目录", command=self._pick_font_dir).pack(side="left")
        ttk.Button(drow, text="重新扫描", command=self._scan_font_dir).pack(side="left",
                                                                          padx=6)

        self.lbl_font = ttk.Label(f, text="未加载字体", foreground="#666")
        self.lbl_font.pack(anchor="w", pady=8)

        ttk.Label(f, text="该目录下的字体（双击加载）:").pack(anchor="w")
        self.font_list = tk.Listbox(f, height=8)
        self.font_list.pack(fill="both", expand=True, pady=4)
        self.font_list.bind("<Double-Button-1>", self._on_font_dblclick)
        self._scan_font_dir()

        ttk.Label(f, foreground="#888", justify="left",
                  text="说明：v5 gfont 的字形 ZIP 是明文，本程序直接解析，"
                       "无需解密元数据。\n"
                       "字体目录可用环境变量 %s 指定，或点“选择目录”记住到配置文件。"
                       % paths.ENV_FONT_DIR).pack(anchor="w", pady=6)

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
        if ports and not self.port_var.get():
            self.port_var.set(ports[0])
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
                                             "（本程序不会自动连接，避免影响正在使用该串口的程序）")
            return False
        return True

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
        """探测当前串口是否被其他程序占用（与具体软件无关）"""
        port = self.port_var.get().strip()
        if not port:
            messagebox.showwarning("未选择串口", "请先选择串口")
            return
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            baud = 115200
        status, msg = probe_port_status(port, baud)
        self.log("检测 %s：%s" % (port, msg))
        if status == "free":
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
        self.log(">>> 用户触发急停")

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

    def _send_one(self):
        if not self._require_conn():
            return
        line = self.cmd_var.get().strip()
        if not line:
            return
        self.ctl.run([line], "单条指令")

    # ---------- 字体 ----------
    def _scan_font_dir(self):
        self.font_list.delete(0, "end")
        d = self.font_dir.get().strip()
        if not d or not os.path.isdir(d):
            self.font_list.insert("end", "（目录不存在：%s）" % d)
            return
        for name in sorted(os.listdir(d)):
            if name.lower().endswith(".gfont"):
                self.font_list.insert("end", name)

    def _pick_font_dir(self):
        d = self.font_dir.get().strip()
        chosen = filedialog.askdirectory(title="选择 gfont 字体目录",
                                         initialdir=d if os.path.isdir(d) else None)
        if not chosen:
            return
        self.font_dir.set(chosen)
        cfg = paths.load_config()
        cfg["font_dir"] = chosen
        saved = paths.save_config(cfg)
        self._scan_font_dir()
        self.log("字体目录已设为 %s%s" % (chosen,
                                        "（已写入 %s）" % saved if saved else "（写入配置失败）"))

    def _on_font_dblclick(self, _evt=None):
        sel = self.font_list.curselection()
        if not sel:
            return
        name = self.font_list.get(sel[0])
        self.font_path.set(os.path.join(self.font_dir.get().strip(), name))
        self._load_font()

    def _pick_font(self):
        d = self.font_dir.get().strip()
        path = filedialog.askopenfilename(
            title="选择 gfont 字体",
            initialdir=d if os.path.isdir(d) else ".",
            filetypes=[("gfont 字体", "*.gfont"), ("所有文件", "*.*")])
        if path:
            self.font_path.set(path)
            self._load_font()

    def _load_font(self):
        path = self.font_path.get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showerror("字体", "文件不存在:\n%s" % path)
            return
        try:
            self.font = GFont.load(path)
        except Exception as e:
            self.font = None
            self.lbl_font.config(text="加载失败: %s" % e, foreground="#c00")
            messagebox.showerror("字体加载失败", str(e))
            return
        b = self.font.bbox
        self.lbl_font.config(
            text="已加载: %s\n版本 v%d | 字形 %d 个 | 字框 X[%.1f, %.1f] Y[%.1f, %.1f]" % (
                os.path.basename(path), self.font.version, len(self.font.glyphs),
                b[0], b[1], b[2], b[3]),
            foreground="#080")
        self.log("字体已加载: %s (%d 字形)" % (os.path.basename(path), len(self.font.glyphs)))

    # ---------- 写字 ----------
    def _generate(self, silent=False):
        if self.font is None:
            if not silent:
                messagebox.showwarning("字体", "请先在“字体”页加载 gfont")
            return False
        text = self.text_box.get("1.0", "end").rstrip("\n")
        if not text.strip():
            if not silent:
                messagebox.showwarning("文字", "请输入要写的文字")
            return False
        missing = self.font.missing(text)
        if missing and not silent:
            if not messagebox.askyesno("缺字", "字体缺少以下字符：%s\n仍要继续吗？" %
                                       " ".join(missing)):
                return False
        try:
            layout = Layout(size=float(self.size_var.get()),
                            origin_x=float(self.ox_var.get()),
                            origin_y=float(self.oy_var.get()),
                            tracking=float(self.track_var.get()),
                            line_height=float(self.lh_var.get()))
            step = float(self.step_var.get())
        except (ValueError, tk.TclError):
            messagebox.showerror("参数错误", "排版参数必须是数字")
            return False

        self.strokes = text_to_strokes(text, self.font, layout)
        self.gcode_lines = strokes_to_gcode(self.strokes, self.cfg, step=step,
                                            go_home=self.home_var.get())
        self._draw_preview()
        self.after(60, self._draw_preview)   # 首次布局完成后再画一次
        npts = sum(len(s.points) for s in self.strokes)
        self.lbl_preview.config(
            text="笔画 %d 条 | 点 %d 个 | G-code %d 行%s" % (
                len(self.strokes), npts, len(self.gcode_lines),
                (" | 缺字: " + "".join(missing)) if missing else ""))
        self.log("已生成: %d 笔 / %d 行 G-code" % (len(self.strokes), len(self.gcode_lines)))
        return True

    def _draw_preview(self):
        c = self.canvas
        c.delete("all")
        if not self.strokes:
            return
        xs = [p[0] for s in self.strokes for p in s.points]
        ys = [p[1] for s in self.strokes for p in s.points]
        xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
        w = max(1, c.winfo_width())
        h = max(1, c.winfo_height())
        if w <= 2 or h <= 2:
            # 画布尚未完成布局，稍后由 <Configure> 重绘
            return
        pad = 24
        sx = (w - 2 * pad) / max(1e-6, xmax - xmin)
        sy = (h - 2 * pad) / max(1e-6, ymax - ymin)
        sc = min(sx, sy)
        ox = pad + (w - 2 * pad - (xmax - xmin) * sc) / 2
        oy = pad + (h - 2 * pad - (ymax - ymin) * sc) / 2
        for s in self.strokes:
            pts = []
            for (x, y) in s.points:
                pts.append(ox + (x - xmin) * sc)
                pts.append(oy + (y - ymin) * sc)   # Y 向下，与机器一致
            if len(pts) >= 4:
                c.create_line(*pts, fill="#1f6feb", width=1.5)
        c.create_text(8, 8, anchor="nw", fill="#666",
                      text="X %.1f~%.1f  Y %.1f~%.1f mm" % (xmin, xmax, ymin, ymax))

    def _start_write(self):
        if not self._require_conn():
            return
        if not self._apply_cfg():
            return
        if not self._generate(silent=False):
            return
        if not self.gcode_lines:
            messagebox.showwarning("无内容", "没有可发送的指令")
            return
        if not messagebox.askyesno("确认书写",
                                   "即将发送 %d 条指令。\n"
                                   "请确认笔已抬起到安全高度、纸面就位。\n\n继续吗？"
                                   % len(self.gcode_lines)):
            return
        self.progress["value"] = 0
        self.ctl.run(self.gcode_lines, "书写")

    def _export(self):
        if not self._generate(silent=True):
            messagebox.showwarning("导出", "请先加载字体并输入文字")
            return
        path = filedialog.asksaveasfilename(defaultextension=".nc",
                                            filetypes=[("G-code", "*.nc *.gcode *.txt")])
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.gcode_lines) + "\n")
        self.log("已导出 %d 行到 %s" % (len(self.gcode_lines), path))
        messagebox.showinfo("导出成功", "已导出 %d 行 G-code" % len(self.gcode_lines))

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
                    self.log("[错误] " + str(payload))
                    self.lbl_status.config(text="● 出错", foreground="#c00")
                elif kind == "connected":
                    self.btn_conn.config(text="断开")
                    self.lbl_status.config(text="● 已连接 %s" % payload, foreground="#080")
                elif kind == "disconnected":
                    self.btn_conn.config(text="连接")
                    self.lbl_status.config(text="● 未连接", foreground="#b8860b")
                elif kind == "progress":
                    done, total, _label = payload
                    self.progress["value"] = done * 100.0 / max(1, total)
                elif kind == "finished":
                    self.progress["value"] = 100
        except queue.Empty:
            pass
        self.after(80, self._pump_events)

    def _on_close(self):
        self.ctl.shutdown()
        self.destroy()


def main():
    """启动图形界面"""
    App().mainloop()

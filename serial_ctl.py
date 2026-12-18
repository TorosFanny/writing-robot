# -*- coding: utf-8 -*-
"""串口控制层 —— 后台线程独占串口，主线程（UI）不阻塞。

跨平台（Windows / Linux / macOS）要点：
  * Windows 上 CreateFile 本身就是独占的，别的程序占着串口时 open 直接失败
    （ERROR_ACCESS_DENIED=5 / ERROR_SHARING_VIOLATION=32）。
  * POSIX 上默认允许多个进程同时 open tty，所以这里显式加 flock 独占锁
    （pyserial 的 exclusive=True），并且 open 失败时区分三种情况：
        busy       —— 真的被别的程序占着（EAGAIN/EWOULDBLOCK/EBUSY/TIOCEXCL）
        permission —— 当前用户没权限（EACCES/EPERM，Linux 常见于不在 dialout 组）
        missing    —— 设备不存在或已拔出
    Windows 的“拒绝访问”按占用处理（那里权限问题极少，且这是最常见成因）。

安全设计（对应“不要影响机器人正常写作”）：
1. 默认断开；只有用户主动点“连接”才 open 串口。
2. 串口被任何程序占用时 open 直接失败，不抢占、不干扰正在使用它的程序。
3. 急停只做“停止后续队列 + 抬笔”，不发送软复位等有副作用的指令。
"""
import errno
import os
import queue
import re
import threading
import time
from typing import List, Optional, Tuple

try:
    import serial
    from serial.tools import list_ports
    HAS_SERIAL = True
except Exception:          # pyserial 未安装时仍可打开界面查看
    serial = None
    list_ports = None
    HAS_SERIAL = False

IS_WINDOWS = os.name == "nt"

# 常见 USB 转串口芯片 VID：CH340/CH341/CH9102(1A86)、CP210x(10C4)、FTDI(0403)
_PREFERRED_VIDS = ("1A86", "10C4", "0403", "067B")


def scan_ports() -> List[str]:
    """列出可用串口，写字机常用的 USB 转串口（CH340 等）优先"""
    if not HAS_SERIAL:
        return []
    items = []
    for p in list_ports.comports():
        desc = ((p.description or "") + " " + (getattr(p, "hwid", "") or "")).upper()
        is_usb_serial = any(v in desc for v in _PREFERRED_VIDS) or "CH340" in desc
        items.append((0 if is_usb_serial else 1, p.device))
    return [dev for _, dev in sorted(items)]


# ---------- 打开串口 ----------
def _serial_kwargs(port: str, baud: int) -> dict:
    """统一的打开参数；POSIX 上强制独占锁以便可靠发现“被占用”"""
    return dict(
        port=port, baudrate=baud, timeout=0.3,
        bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        xonxoff=False, rtscts=False, dsrdtr=False,
        exclusive=True,        # Windows 本身就独占；POSIX 上用 flock/TIOCEXCL
    )


# ---------- 打开失败的原因分类 ----------
def _norm_port(port: str) -> str:
    r"""归一化端口名用于比较。

    Windows 上 COM10 及以上要写成 \\.\COM10，枚举结果里可能是另一种写法；
    POSIX 上用户可能只写 ttyUSB0 而不是 /dev/ttyUSB0。
    """
    key = port.strip()
    if IS_WINDOWS:
        return key.upper().split("\\")[-1]
    return os.path.basename(key)


def known_ports() -> List[str]:
    """系统当前枚举到的串口设备名（可能为空）"""
    if not HAS_SERIAL:
        return []
    return [p.device for p in list_ports.comports()]


def port_exists(port: str) -> bool:
    """端口是否真的存在于系统里。

    枚举结果为空时保守返回 True（宁可多试一次 open，也不误报“不存在”）。
    """
    devs = known_ports()
    if not devs:
        return True
    key = _norm_port(port)
    return any(_norm_port(d) == key for d in devs)


_BUSY_TEXT = (
    "resource temporarily unavailable", "could not exclusively lock",
    "device or resource busy", "busy", "in use", "occupied", "sharing violation",
    "拒绝访问", "占用", "正在使用",
)
_PERM_TEXT = ("permission denied", "operation not permitted", "权限", "拒绝")
_MISSING_TEXT = ("no such file", "could not find", "no such device", "不存在")


def classify_open_error(exc: BaseException) -> str:
    """把打开串口的异常归类：busy / permission / missing / other"""
    err = getattr(exc, "errno", None)
    winerr = getattr(exc, "winerror", None)

    # 1) Windows：拒绝访问/共享冲突基本都是“被别的程序占着”
    if winerr in (5, 32):
        return "busy"
    if IS_WINDOWS and isinstance(exc, PermissionError):
        return "busy"

    # 2) POSIX：先看 errno
    if err in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EBUSY):
        return "busy"
    if err in (errno.EACCES, errno.EPERM):
        return "permission"
    if err in (errno.ENOENT, errno.ENODEV, errno.ENXIO) or isinstance(
            exc, FileNotFoundError):
        return "missing"

    # 3) 文本兜底（不同平台/驱动的错误文案）
    text = str(exc).lower()
    if any(h in text for h in _BUSY_TEXT):
        return "busy"
    if isinstance(exc, PermissionError):
        return "permission" if not IS_WINDOWS else "busy"
    if any(h in text for h in _PERM_TEXT):
        return "permission"
    if any(h in text for h in _MISSING_TEXT):
        return "missing"
    return "other"


def is_busy_error(exc: BaseException) -> bool:
    """判断异常是否表示“串口被其他程序占用”（保留旧接口）"""
    return classify_open_error(exc) == "busy"


def probe_port_status(port: str, baud: int = 115200,
                      self_port: Optional[str] = None) -> Tuple[str, str]:
    """探测串口状态：尝试打开后立即关闭。

    返回 (status, 说明文字)，status ∈
    free / busy / permission / missing / self / error / nopyserial。

    self_port: 本程序自己已经打开的端口名。命中时直接返回 "self"，
    不会再去 open（否则会把自己判成"被别的程序占用"）。

    注意：会短暂打开串口；若设备空闲，这一下可能让部分主板复位（与正常连接同理，
    DTR 变化在 Linux/macOS 上同样会触发）。串口已被占用时 open 会直接失败，
    不影响正在使用它的程序。
    """
    if not HAS_SERIAL:
        return "nopyserial", "未安装 pyserial"
    if self_port and _norm_port(self_port) == _norm_port(port):
        return "self", "本程序已连接该串口"
    # 先看系统是否真的枚举到这个端口：Windows 上“不存在的 COM 口”同样报拒绝访问，
    # 只看异常分不出来；顺便避免去打开一个并不存在的设备。
    if not port_exists(port):
        return "missing", "系统中没有这个串口（设备未插入或端口名写错）"
    try:
        s = serial.Serial(**_serial_kwargs(port, baud))
        s.close()
        return "free", "空闲可用"
    except Exception as e:
        kind = classify_open_error(e)
        if kind == "busy":
            return "busy", "已被其他程序占用"
        if kind == "permission":
            return "permission", "当前用户没有访问权限"
        if kind == "missing":
            return "missing", "串口不存在或设备已拔出"
        return "error", "无法打开：%s" % e


def probe_port(port: str, baud: int = 115200,
               self_port: Optional[str] = None) -> Tuple[bool, str]:
    """探测串口是否可用（保留旧接口）：返回 (是否空闲可用, 说明文字)"""
    status, msg = probe_port_status(port, baud, self_port)
    return status == "free", msg


def describe_open_error(port: str, exc: BaseException) -> str:
    """把打开串口的异常翻译成对用户有用的提示"""
    if not port_exists(port):
        return "串口 %s 不存在或设备已拔出（系统当前没有枚举到这个端口）。" % port
    kind = classify_open_error(exc)
    if kind == "busy":
        return ("串口 %s 已被其他程序占用。\n"
                "本程序不会抢占已占用的串口 —— 请先关闭正在使用它的程序"
                "（任何串口助手、绘图/雕刻软件等），或改选其它串口。" % port)
    if kind == "permission":
        hint = ("请把当前用户加入串口所属组（Linux 通常是 dialout）：\n"
                "    sudo usermod -aG dialout \"$USER\"   # 重新登录后生效\n"
                "NixOS 用本项目 flake 的 nixosModule 可自动配置 udev 规则与用户组。"
                ) if not IS_WINDOWS else "请以管理员身份运行，或检查设备权限。"
        return "串口 %s 无法打开：当前用户没有访问权限。\n%s" % (port, hint)
    if kind == "missing":
        return "串口 %s 不存在或设备已拔出。" % port
    return "无法打开 %s：%s" % (port, exc)


class Controller:
    """串口控制器：命令队列 + 后台工作线程"""

    def __init__(self, on_event):
        self._on_event = on_event          # 回调: (kind, payload)
        self._q: "queue.Queue" = queue.Queue()
        self._stop = threading.Event()
        self._pause = threading.Event()    # 置位 = 暂停发送
        self._pen_down = False             # 当前笔是否处于落笔状态
        self._z_down: Optional[float] = None
        self._pen_up_line: Optional[str] = None
        self._pen_down_line: Optional[str] = None
        self._port: Optional[object] = None
        self._port_name: Optional[str] = None
        # 任务代号：每次 run/emergency_stop/shutdown 都递增，
        # 让「已排队但还没执行」或「已被中止」的旧任务发来的事件全部失效。
        self._run_token = 0
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def _drop_pending_runs(self):
        """丢掉队列里尚未执行的 run 任务（保留连接/急停等控制项）。

        没有这一步时，用户连续点几次“开始书写”，或急停后又点一次，
        旧的整页指令会排在队列里，前一页写完立刻被重放一遍。
        """
        keep = []
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item[0] != "run":
                keep.append(item)
        for item in keep:
            self._q.put(item)

    # ---------- 对外 API ----------
    def connect(self, port: str, baud: int = 115200):
        self._q.put(("connect", (port, baud)))

    def disconnect(self):
        self._stop.set()
        self._pause.clear()
        self._run_token += 1
        self._drop_pending_runs()
        self._q.put(("disconnect", None))

    def run(self, lines: List[str], label: str = "任务",
            pen_up_line: Optional[str] = None,
            pen_down_line: Optional[str] = None,
            z_down: Optional[float] = None) -> int:
        """发送一批指令，返回本次任务代号。

        pen_up_line / pen_down_line / z_down 用于「暂停」时安全抬笔、恢复时重新落笔；
        不传则暂停时只停止发送，不动笔。
        新任务会丢弃队列里还没开始执行的旧任务，保证不会重放已取消的整页。
        """
        self._drop_pending_runs()
        self._run_token += 1
        token = self._run_token
        self._q.put(("run", (token, lines, label,
                             pen_up_line, pen_down_line, z_down)))
        return token

    def pause(self):
        """暂停：当前这条指令发完后停下；若笔在纸上会先抬笔"""
        self._pause.set()

    def resume(self):
        """从暂停处继续"""
        self._pause.clear()

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def emergency_stop(self):
        self._stop.set()
        self._pause.clear()
        # 让在途任务和排队任务的事件全部失效，并清掉排队中的整页指令
        self._run_token += 1
        self._drop_pending_runs()
        self._q.put(("estop", None))

    @property
    def connected(self) -> bool:
        return self._port is not None

    @property
    def connected_port(self) -> Optional[str]:
        """本程序当前占用的端口名（未连接时为 None）"""
        return self._port_name if self._port is not None else None

    def shutdown(self):
        self._stop.set()
        self._pause.clear()
        self._run_token += 1
        self._drop_pending_runs()
        self._q.put(("shutdown", None))

    # ---------- 内部 ----------
    def _emit(self, kind: str, payload=None):
        try:
            self._on_event(kind, payload)
        except Exception:
            pass

    def _emit_task(self, token: int, kind: str, payload=None):
        """任务相关事件带上代号，UI 侧据此丢弃旧任务的残留事件。"""
        self._emit(kind, (token, payload))

    def _read_line(self, deadline: float) -> Optional[str]:
        """读一行（直到 \n），带总超时"""
        buf = bytearray()
        while time.monotonic() < deadline:
            try:
                b = self._port.read(1)
            except Exception as e:
                raise IOError("串口读取错误: %s" % e)
            if not b:
                time.sleep(0.002)
                continue
            if b == b"\n":
                return buf.decode("utf-8", "ignore").strip()
            if b != b"\r":
                buf.extend(b)
        return None

    def _send_cmd(self, line: str, ack_timeout: float = 1.5) -> None:
        """发送一条指令并等待 ok，失败抛异常"""
        wire = (line + "\n").encode("ascii", "ignore")
        self._port.write(wire)
        self._port.flush()
        deadline = time.monotonic() + ack_timeout + 0.2
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise IOError("等待 ok 超时，指令: %s" % line)
            reply = self._read_line(deadline)
            if reply is None:
                raise IOError("等待 ok 超时，指令: %s" % line)
            if not reply:
                continue
            low = reply.lower()
            if low == "ok":
                return
            if low.startswith("error") or low.startswith("alarm"):
                raise IOError("设备返回错误: %s（指令: %s）" % (reply, line))
            # 其它应答（开机 banner 等）忽略，继续等 ok

    def _track_pen(self, line: str):
        """根据刚发出的指令更新「笔是否落着」的状态（供暂停时安全抬笔用）"""
        if self._z_down is None:
            return
        m = re.search(r"Z(-?\d+(?:\.\d+)?)", line)
        if m:
            try:
                self._pen_down = abs(float(m.group(1)) - self._z_down) < 1e-6
            except ValueError:
                pass

    def _worker(self):
        while True:
            kind, arg = self._q.get()

            if kind == "connect":
                port, baud = arg
                self._stop.clear()
                self._pause.clear()
                if not HAS_SERIAL:
                    self._emit("error", "未安装 pyserial，请先安装: pip install pyserial")
                    continue
                # 已经连着同一个端口：不要再去 open（那会把自己判成“被别的程序占用”）
                if self._port is not None:
                    if _norm_port(self._port_name or "") == _norm_port(port):
                        self._emit("connected", self._port_name)
                        self._emit("log", "已连接 %s，无需重复连接" % self._port_name)
                    else:
                        self._emit("error", "已连接 %s，请先断开再连接 %s"
                                   % (self._port_name, port))
                    continue
                try:
                    self._port = serial.Serial(**_serial_kwargs(port, baud))
                    self._port_name = port
                    self._emit("connected", port)
                    self._emit("log", "已打开串口 %s @ %d 8N1" % (port, baud))
                except Exception as e:
                    self._port = None
                    self._port_name = None
                    self._emit("error", describe_open_error(port, e))

            elif kind == "disconnect":
                if self._port is not None:
                    try:
                        self._port.close()
                    except Exception:
                        pass
                    self._port = None
                self._port_name = None
                self._stop.set()
                self._emit("disconnected", None)
                self._emit("log", "串口已断开")

            elif kind == "run":
                token, lines, label, up_line, down_line, z_down = arg
                if token != self._run_token:
                    self._emit("log", "已跳过过期的书写任务 [%s]" % label)
                    continue
                self._stop.clear()
                self._pause.clear()
                self._pen_up_line = up_line
                self._pen_down_line = down_line
                self._z_down = z_down
                self._pen_down = False
                total = len(lines)
                done = 0
                failed = False
                for line in lines:
                    if self._stop.is_set() or token != self._run_token:
                        self._emit("log", "收到急停/任务已失效，停止后续指令")
                        break
                    if self._port is None:
                        self._emit_task(token, "error", "未连接串口，无法发送")
                        failed = True
                        break

                    # ---- 暂停：等 resume / 急停 / 断开 ----
                    if self._pause.is_set():
                        lifted = False
                        if (self._pen_down and self._pen_up_line
                                and self._port is not None):
                            try:
                                self._send_cmd(self._pen_up_line)
                                self._pen_down = False
                                lifted = True
                            except Exception as e:
                                self._emit_task(token, "error", str(e))
                                failed = True
                                break
                        self._emit_task(token, "paused", (done, total, label))
                        while (self._pause.is_set() and not self._stop.is_set()
                               and self._port is not None):
                            time.sleep(0.02)
                        if self._stop.is_set() or self._port is None:
                            self._emit("log", "暂停期间被中止，已发送 %d/%d 条" % (done, total))
                            failed = True
                            break
                        if lifted and self._pen_down_line:
                            try:
                                self._send_cmd(self._pen_down_line)
                                self._pen_down = True
                            except Exception as e:
                                self._emit_task(token, "error", str(e))
                                failed = True
                                break
                        self._emit_task(token, "resumed", (done, total, label))

                    try:
                        self._send_cmd(line)
                        self._track_pen(line)
                        done += 1
                        self._emit_task(token, "progress", (done, total, label))
                    except Exception as e:
                        self._emit_task(token, "error", str(e))
                        failed = True
                        break
                if not failed and done == total and token == self._run_token:
                    self._emit_task(token, "finished", label)
                    self._emit("log", "[%s] 完成，共 %d 条指令" % (label, done))
                else:
                    self._emit("log", "[%s] 中断，已发送 %d/%d 条" % (label, done, total))

            elif kind == "estop":
                self._stop.set()
                self._pause.clear()
                self._pen_down = False
                if self._port is not None:
                    try:
                        # 抬笔 = Z0.0（zOff）；抓包实测空移时 Z=0.0
                        self._port.write(b"G1G90 Z0.0F10000\n")
                        self._port.flush()
                        # 把这抬笔指令的 ok 读掉，否则它会残留成下一条指令的应答，
                        # 让严格一问一答的协议整体错位一格。
                        self._read_line(time.monotonic() + 0.3)
                    except Exception:
                        pass
                self._emit("log", "急停：已停止队列并尝试抬笔")

            elif kind == "shutdown":
                self._stop.set()
                self._pause.clear()
                if self._port is not None:
                    try:
                        self._port.close()
                    except Exception:
                        pass
                    self._port = None
                self._port_name = None
                break

# -*- coding: utf-8 -*-
"""G-code 协议层 —— 完全依照《USB抓包与控制协议逆向报告》还原。

链路: CH340 虚拟串口 COM3 / 115200 / 8N1
协议: Grbl 风格逐行 ASCII，行尾 \n，每条指令设备回 ok\r\n（严格一问一答）
坐标: 绝对坐标 G90，单位 mm
抬笔 Z=0.0 / 落笔 Z=6.0（抓包实测：76 条 G0 空移全在 Z0.0，3810 条 G1 画线全在 Z6.0），
Z 轴速度 F10000，写字速度 F8000
"""
from dataclasses import dataclass
from typing import List, Tuple

Point = Tuple[float, float]


@dataclass
class MotionConfig:
    """运动参数，与软件配置对应（Grbl.json / settings.json）"""
    feed: float = 8000.0       # 写字/移动速度 <- settings.json feedRate
    z_up: float = 0.0          # 抬笔高度   <- Grbl.json zOff（抓包：空移时 Z=0.0）
    z_down: float = 6.0        # 落笔高度   <- Grbl.json zOn （抓包：画线时 Z=6.0）
    z_speed: float = 10000.0   # Z 轴速度   <- Grbl.json zSpeed


def fmt(v: float) -> str:
    """抓包中坐标保留约 3 位小数，例如 X60.086；整数去尾零。"""
    s = "%.3f" % v
    s = s.rstrip("0").rstrip(".")
    return s if s else "0"


def zfmt(v: float) -> str:
    """Z 值在抓包中固定保留一位小数：Z6.0 / Z0.0"""
    return "%.1f" % v


def absolute() -> str:
    """绝对坐标模式"""
    return "G90"


def pen_up(cfg: MotionConfig) -> str:
    """抬笔：G1G90 Z0.0F10000（zOff）"""
    return "G1G90 Z%sF%s" % (zfmt(cfg.z_up), fmt(cfg.z_speed))


def pen_down(cfg: MotionConfig) -> str:
    """落笔：G1G90 Z6.0F10000（zOn）"""
    return "G1G90 Z%sF%s" % (zfmt(cfg.z_down), fmt(cfg.z_speed))


def rapid_to(x: float, y: float, cfg: MotionConfig) -> str:
    """抬笔快速定位（不画线）：G0 X..Y..F8000"""
    return "G0 X%sY%sF%s" % (fmt(x), fmt(y), fmt(cfg.feed))


def line_to(x: float, y: float, cfg: MotionConfig) -> str:
    """落笔直线插补（画线）：G1 X..Y..F8000"""
    return "G1 X%sY%sF%s" % (fmt(x), fmt(y), fmt(cfg.feed))


def home() -> str:
    """收尾回原点：G90G0 X0Y0."""
    return "G90G0 X0Y0."


class Stroke:
    """一条笔画 = 有序点串（mm 坐标）"""

    __slots__ = ("points",)

    def __init__(self, points: List[Point]):
        self.points = points

    def resample(self, step: float) -> "Stroke":
        """按 nearDst 思想把线段离散为间距约 step 的点串。

        抓包显示软件把笔画离散成约 0.082mm 的点，再逐点发 G1。
        """
        if not self.points or step <= 0:
            return Stroke(list(self.points))
        out = [self.points[0]]
        for i in range(len(self.points) - 1):
            x0, y0 = self.points[i]
            x1, y1 = self.points[i + 1]
            dx, dy = x1 - x0, y1 - y0
            dist = (dx * dx + dy * dy) ** 0.5
            n = int(-(-dist // step))  # ceil
            if n <= 0:
                continue
            for k in range(1, n + 1):
                t = k / n
                out.append((x0 + dx * t, y0 + dy * t))
        return Stroke(out)

    def smooth(self, strength: float, iterations: int = 2) -> "Stroke":
        """抑制手写字体笔画的高频抖动，让线条更平滑规整。

        对内部点做拉普拉斯平滑：每个点向左右邻点的中点靠拢一点，
        首尾端点保持不动，因此笔画长度与整体形状基本不变。
        strength: 0 = 不平滑；越大越平滑（建议 0.2~0.5，过大笔画会缩水）。
        iterations: 迭代次数，默认 2。
        """
        pts = self.points
        n = len(pts)
        if strength <= 0 or n < 3:
            return Stroke(list(pts))
        a = min(1.0, max(0.0, strength))
        cur = list(pts)
        for _ in range(max(1, int(iterations))):
            out = [cur[0]]  # 起点不动
            for i in range(1, n - 1):
                x, y = cur[i]
                lx, ly = cur[i - 1]
                rx, ry = cur[i + 1]
                mx, my = (lx + rx) / 2.0, (ly + ry) / 2.0
                out.append((x + (mx - x) * a, y + (my - y) * a))
            out.append(cur[-1])  # 终点不动
            cur = out
        return Stroke(cur)

    def simplify(self, tol: float) -> "Stroke":
        """Douglas–Peucker 折线简化：删掉偏离弦线不超过 tol(mm) 的中间点。

        字体把一条直线/缓弧离散成很多点，机器每个拐点都要按 $11 拐角偏差减速；
        合并共线点能显著减少指令数与减速次数，而形状误差 <= tol。
        """
        pts = self.points
        if tol <= 0 or len(pts) < 3:
            return Stroke(list(pts))
        keep = [False] * len(pts)
        keep[0] = keep[-1] = True
        stack = [(0, len(pts) - 1)]
        while stack:
            a, b = stack.pop()
            if b <= a + 1:
                continue
            ax, ay = pts[a]
            bx, by = pts[b]
            dx, dy = bx - ax, by - ay
            length = (dx * dx + dy * dy) ** 0.5
            dmax, idx = 0.0, -1
            for i in range(a + 1, b):
                px, py = pts[i]
                if length < 1e-9:
                    d = ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
                else:
                    d = abs(dy * px - dx * py + bx * ay - by * ax) / length
                if d > dmax:
                    dmax, idx = d, i
            if dmax > tol and idx > 0:
                keep[idx] = True
                stack.append((a, idx))
                stack.append((idx, b))
        return Stroke([p for p, k in zip(pts, keep) if k])


def strokes_to_gcode(strokes: List[Stroke], cfg: MotionConfig,
                     step: float = 0.0, go_home: bool = True,
                     simplify: float = 0.0, smooth: float = 0.0) -> List[str]:
    """把多条笔画转换为完整 G-code 指令序列。

    流程与抓包一致：
      G90 → 抬笔 → [ G0 定位到起点 → 落笔 → 逐点 G1 → 抬笔 ] × N 笔 → 回原点

    注意：抓包里每笔只有 2 条 Z 指令（落笔 + 抬笔），上一笔结尾的抬笔同时充当
    下一笔的起始抬笔。这里用 pen_is_up 状态去重，避免每笔多发一条无意义的抬笔
    （实测初版每笔 3 条 Z，白白多出 1/3 的 Z 指令与握手往返）。

    smooth   > 0 : 先抑制笔画抖动（拉普拉斯平滑，首尾不动）
    step     > 0 : 再按该间距细分（会增加指令数）
    simplify > 0 : 再折线简化（减少指令数，形状误差 <= simplify mm）
    """
    lines = [absolute()]
    pen_is_up = False
    for s in strokes:
        work = s.smooth(smooth) if smooth > 0 else s
        if step > 0:
            pts = work.resample(step).points
        elif simplify > 0:
            pts = work.simplify(simplify).points
        else:
            pts = work.points
        if len(pts) < 2:
            continue
        if not pen_is_up:
            lines.append(pen_up(cfg))
            pen_is_up = True
        x0, y0 = pts[0]
        lines.append(rapid_to(x0, y0, cfg))
        lines.append(pen_down(cfg))
        pen_is_up = False
        for (x, y) in pts[1:]:
            lines.append(line_to(x, y, cfg))
        lines.append(pen_up(cfg))
        pen_is_up = True
    if go_home:
        lines.append(home())
    return lines

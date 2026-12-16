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


def strokes_to_gcode(strokes: List[Stroke], cfg: MotionConfig,
                     step: float = 0.0, go_home: bool = True) -> List[str]:
    """把多条笔画转换为完整 G-code 指令序列。

    流程与抓包一致：
      G90 → [ 抬笔 → G0 定位到起点 → 落笔 → 逐点 G1 → 抬笔 ] × N 笔 → 回原点
    """
    lines = [absolute()]
    for s in strokes:
        pts = s.resample(step).points if step > 0 else s.points
        if len(pts) < 2:
            continue
        lines.append(pen_up(cfg))
        x0, y0 = pts[0]
        lines.append(rapid_to(x0, y0, cfg))
        lines.append(pen_down(cfg))
        for (x, y) in pts[1:]:
            lines.append(line_to(x, y, cfg))
        lines.append(pen_up(cfg))
    if go_home:
        lines.append(home())
    return lines

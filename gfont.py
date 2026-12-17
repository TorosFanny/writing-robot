# -*- coding: utf-8 -*-
"""gfont 字体加载与文字排版。

.gfont 容器格式（实测 + 既有工具链验证）：
  int32 BE  version            (4 = 明文 body, 5 = TEA 加密 body)
  [v5] int32 BE body_len + 加密元数据 body
  [v4] 明文元数据 body
  int32 BE  preview_count + 若干内联预览字形
  ZIP 归档（明文）—— entry 名 = 十进制 codepoint

字形二进制：
  uint16 BE  codepoint
  int32  BE  coord_count (= 点数 * 2)
  float32 BE[coord_count]  x,y,x,y...
  int32  BE  command_count
  byte[command_count]      0 = moveTo（起新笔）, 1 = lineTo（连线）

关键点：v5 只有元数据 body 加密，**字形 ZIP 是明文**，
所以加载字体不需要解密，直接读 ZIP 即可。
"""
import io
import random
import struct
import zipfile
from typing import Dict, List, Optional, Tuple

from gcode import Stroke

Point = Tuple[float, float]


class Glyph:
    """一个字形的单线笔画集合（字体内部坐标）"""

    __slots__ = ("codepoint", "strokes")

    def __init__(self, codepoint: int, strokes: List[List[Point]]):
        self.codepoint = codepoint
        self.strokes = strokes

    @property
    def char(self) -> str:
        try:
            return chr(self.codepoint)
        except ValueError:
            return "?"


def _glyph_size(buf: bytes, pos: int) -> int:
    """计算一个字形记录的字节长度"""
    cc = struct.unpack_from(">i", buf, pos + 2)[0]
    cmd_count = struct.unpack_from(">i", buf, pos + 2 + 4 + cc * 4)[0]
    return 2 + 4 + cc * 4 + 4 + cmd_count


def parse_glyph(raw: bytes) -> Optional[Glyph]:
    """解析单个字形记录 -> Glyph（按 moveTo 拆成多笔）"""
    if len(raw) < 10:
        return None
    codepoint = struct.unpack_from(">H", raw, 0)[0]
    cc = struct.unpack_from(">i", raw, 2)[0]
    if cc < 0 or len(raw) < 6 + cc * 4 + 4:
        return None
    coords = struct.unpack_from(">%df" % cc, raw, 6)
    cmd_pos = 6 + cc * 4
    cmd_count = struct.unpack_from(">i", raw, cmd_pos)[0]
    cmds = raw[cmd_pos + 4: cmd_pos + 4 + cmd_count]

    strokes: List[List[Point]] = []
    cur: List[Point] = []
    n = min(len(cmds), cc // 2)
    for i in range(n):
        x, y = coords[i * 2], coords[i * 2 + 1]
        if cmds[i] == 0:          # moveTo -> 结束上一笔，开始新笔
            if len(cur) >= 2:
                strokes.append(cur)
            cur = [(x, y)]
        else:                      # lineTo -> 继续当前笔
            if not cur:
                cur = [(x, y)]
            else:
                cur.append((x, y))
    if len(cur) >= 2:
        strokes.append(cur)
    if not strokes:
        return None
    return Glyph(codepoint, strokes)


class GFont:
    """加载好的 gfont 字体"""

    def __init__(self, path: str, version: int, glyphs: Dict[int, Glyph]):
        self.path = path
        self.version = version
        self.glyphs = glyphs
        self._bbox: Optional[Tuple[float, float, float, float]] = None

    # ---------- 加载 ----------
    @staticmethod
    def _structural_zip_offset(d: bytes, version: int) -> int:
        """按头部结构算出字形 ZIP 的起始偏移（快路径）"""
        if version >= 5:
            body_len = struct.unpack_from(">i", d, 4)[0]
            off = 8 + body_len
        else:
            # v1~v4: 明文元数据，逐字段跳过
            off = 4
            for _ in range(1):                       # creator(utf)
                n = struct.unpack_from(">H", d, off)[0]; off += 2 + n
            off += 4                                 # font_type(int)
            for _ in range(3):                       # name / id / description
                n = struct.unpack_from(">H", d, off)[0]; off += 2 + n
            off += 8                                 # font_size + glyph_count
            if version >= 2:
                n = struct.unpack_from(">H", d, off)[0]; off += 2 + n
            if version >= 4:
                n = struct.unpack_from(">H", d, off)[0]; off += 2 + n

        preview_count = struct.unpack_from(">i", d, off)[0]
        off += 4
        for _ in range(preview_count):
            off += _glyph_size(d, off)

        if d[off:off + 2] != b"PK":
            raise ValueError("未找到字形 ZIP（结构与预期不符）")
        return off

    @staticmethod
    def _read_zip(buf: bytes) -> Dict[int, Glyph]:
        """读字形 ZIP。

        码点以**字形数据里内嵌的 codepoint 字段**为准，不依赖条目名：
        多数字体条目名是十进制码点，但奎享自带的个别 v6 字体条目名直接是字符本身。
        """
        glyphs: Dict[int, Glyph] = {}
        with zipfile.ZipFile(io.BytesIO(buf)) as z:
            for name in z.namelist():
                try:
                    raw = z.read(name)
                except Exception:
                    continue
                g = parse_glyph(raw)
                if g is not None:
                    glyphs[g.codepoint] = g
        return glyphs

    @classmethod
    def load(cls, path: str) -> "GFont":
        with open(path, "rb") as f:
            d = f.read()
        if len(d) < 8:
            raise ValueError("文件过小，不是有效的 gfont")
        version = struct.unpack_from(">i", d, 0)[0]

        glyphs: Dict[int, Glyph] = {}
        # 1) 快路径：按头部结构定位 ZIP
        try:
            off = cls._structural_zip_offset(d, version)
            glyphs = cls._read_zip(d[off:])
        except Exception:
            glyphs = {}

        # 2) 回退：奎享自带的个别 v6 字体头部布局不同（偏移 4 处是明文 creator 字符串），
        #    结构化定位会失败；ZIP 本身是好的且在文件末尾，直接把整个文件当带前缀的 ZIP 读。
        if len(glyphs) < 50:
            try:
                alt = cls._read_zip(d)
                if len(alt) > len(glyphs):
                    glyphs = alt
            except Exception:
                pass

        if not glyphs:
            raise ValueError("字体中没有解析出任何字形（文件可能已损坏）")
        return cls(path, version, glyphs)

    # ---------- 查询 ----------
    def glyph(self, ch: str) -> Optional[Glyph]:
        return self.glyphs.get(ord(ch))

    def has(self, ch: str) -> bool:
        return ord(ch) in self.glyphs

    def missing(self, text: str) -> List[str]:
        """返回文本中字体缺失的字符"""
        out = []
        for ch in text:
            if ch in ("\n", " ", "\t"):
                continue
            if not self.has(ch) and ch not in out:
                out.append(ch)
        return out

    @property
    def bbox(self) -> Tuple[float, float, float, float]:
        """字体整体包围盒 (xmin, xmax, ymin, ymax)，抽样统计"""
        if self._bbox is None:
            xmin = ymin = float("inf")
            xmax = ymax = float("-inf")
            for i, g in enumerate(self.glyphs.values()):
                if i >= 400:          # 抽样足够代表整体字框
                    break
                for st in g.strokes:
                    for (x, y) in st:
                        xmin = min(xmin, x); xmax = max(xmax, x)
                        ymin = min(ymin, y); ymax = max(ymax, y)
            if xmin == float("inf"):
                xmin, xmax, ymin, ymax = -50.0, 50.0, -90.0, 70.0
            self._bbox = (xmin, xmax, ymin, ymax)
        return self._bbox

    @property
    def height(self) -> float:
        b = self.bbox
        return max(1e-6, b[3] - b[2])

    @property
    def width(self) -> float:
        b = self.bbox
        return max(1e-6, b[1] - b[0])


class Layout:
    """排版参数：把字体内部坐标映射到纸张 mm 坐标。

    直接构造时可以手工给字高/行距；用 `Layout.fit_page()` 则按页面尺寸和行数自动算。
    设置了 `page_width` 后，排版会自动换行（不超出页面右边距）。
    """

    def __init__(self, size: float = 10.0, origin_x: float = 50.0,
                 origin_y: float = 128.0, tracking: float = 1.0,
                 line_height: float = 14.0, char_width_ratio: float = 1.0,
                 page_width: Optional[float] = None):
        self.size = size                      # 单字高度(mm)
        self.origin_x = origin_x              # 起始 X(mm)
        self.origin_y = origin_y              # 起始 Y(mm)
        self.tracking = tracking              # 字间距(mm)
        self.line_height = line_height        # 行间距(mm)
        self.char_width_ratio = char_width_ratio  # 字宽 = size * 该比例
        self.page_width = page_width          # 可用行宽(mm)；None = 不自动换行

    @classmethod
    def fit_page(cls, page_w: float, page_h: float, lines: int = 1,
                 margin: float = 0.0, fill: float = 0.75, tracking: float = 1.0,
                 origin_x: float = 0.0, origin_y: float = 0.0,
                 char_width_ratio: float = 1.0) -> "Layout":
        """按页面尺寸 + 行数自动求行距与字高。

        page_w / page_h : 页面宽高(mm)
        lines           : 总行数（>=1）
        margin          : 四周边距(mm)
        fill            : 字高占行距的比例（0.75 左右观感最接近手写）
        origin_x/y      : 页面左上角在机器坐标系里的位置
        """
        lines = max(1, int(lines))
        usable_w = max(1e-6, page_w - 2.0 * margin)
        usable_h = max(1e-6, page_h - 2.0 * margin)
        line_height = usable_h / lines
        size = line_height * fill
        return cls(size=size,
                   origin_x=origin_x + margin,
                   origin_y=origin_y + margin,
                   tracking=tracking,
                   line_height=line_height,
                   char_width_ratio=char_width_ratio,
                   page_width=usable_w)

    @property
    def chars_per_line(self) -> int:
        """每行大约能放几个字（按字宽 = size * char_width_ratio 估算）"""
        if not self.page_width:
            return 0
        step = self.size * self.char_width_ratio + self.tracking
        return max(1, int((self.page_width + self.tracking) // max(1e-6, step)))


def _advance(layout: Layout) -> float:
    return layout.size * layout.char_width_ratio + layout.tracking


def _glyph_strokes(font: GFont, ch: str, cur_x: float, cur_y: float,
                   size: float) -> List[Stroke]:
    """把单个字形按给定字高放到 (cur_x, cur_y) 为左上角的位置"""
    g = font.glyph(ch)
    if g is None:
        return []
    xmin, xmax, ymin, ymax = font.bbox
    scale = size / font.height
    out = []
    for poly in g.strokes:
        pts = []
        for (fx, fy) in poly:
            # 字体内坐标 -> mm。**X、Y 都不翻转**：
            #   字体内部坐标 y 向下为正（用「上」「下」「F」三个强不对称字形验证过，
            #   不翻转时才是正确的字形），机器坐标系 y 同样向下为正
            #   （抓包实测：第一行 Y≈130、第二行 ≈142、第三行 ≈151，书写顺序自上而下）。
            #   两边方向一致，早期版本多做了一次 y 翻转，导致预览上下颠倒。
            x = cur_x + (fx - xmin) * scale
            y = cur_y + (fy - ymin) * scale
            pts.append((x, y))
        out.append(Stroke(pts))
    return out


def text_to_strokes(text: str, font: GFont, layout: Layout) -> List[Stroke]:
    """把文本渲染为笔画（mm 坐标），供 gcode.strokes_to_gcode 使用。

    字体内部坐标以字框归一化：y 向下为正（抓包坐标系 Y 增大向下）。
    layout.page_width 有值时自动换行。
    """
    strokes: List[Stroke] = []
    cur_x = layout.origin_x
    cur_y = layout.origin_y
    right = (layout.origin_x + layout.page_width) if layout.page_width else None

    for ch in text:
        if ch == "\n":
            cur_x = layout.origin_x
            cur_y += layout.line_height
            continue
        if right is not None and cur_x > layout.origin_x and \
                cur_x + layout.size * layout.char_width_ratio > right:
            cur_x = layout.origin_x
            cur_y += layout.line_height
        if ch in (" ", "\t"):
            cur_x += layout.size * 0.5 * layout.char_width_ratio + layout.tracking
            continue
        strokes.extend(_glyph_strokes(font, ch, cur_x, cur_y, layout.size))
        cur_x += _advance(layout)
    return strokes


def text_to_strokes_multi(text: str, fonts: List[GFont], layout: Layout,
                          mode: str = "rotate",
                          seed: Optional[int] = None) -> List[Stroke]:
    """多字体混排：逐字在多套字体间切换，模仿人写字的字体变化。

    mode:
      "first"  —— 只用第一套字体
      "rotate" —— 逐字轮换（相邻字必然不同，观感最像换手）
      "random" —— 随机挑（seed 可复现）
    某套字体缺字时自动回退到有该字的字体。
    """
    fonts = [f for f in fonts if f is not None]
    if not fonts:
        return []
    if len(fonts) == 1 or mode == "first":
        return text_to_strokes(text, fonts[0], layout)

    rnd = random.Random(seed)
    strokes: List[Stroke] = []
    cur_x = layout.origin_x
    cur_y = layout.origin_y
    right = (layout.origin_x + layout.page_width) if layout.page_width else None
    idx = 0

    for ch in text:
        if ch == "\n":
            cur_x = layout.origin_x
            cur_y += layout.line_height
            continue
        if right is not None and cur_x > layout.origin_x and \
                cur_x + layout.size * layout.char_width_ratio > right:
            cur_x = layout.origin_x
            cur_y += layout.line_height
        if ch in (" ", "\t"):
            cur_x += layout.size * 0.5 * layout.char_width_ratio + layout.tracking
            continue

        if mode == "random":
            font = fonts[rnd.randrange(len(fonts))]
        else:
            font = fonts[idx % len(fonts)]
            idx += 1
        if not font.has(ch):
            for alt in fonts:
                if alt.has(ch):
                    font = alt
                    break

        strokes.extend(_glyph_strokes(font, ch, cur_x, cur_y, layout.size))
        cur_x += _advance(layout)
    return strokes


def paginate_text(text: str, layout: Layout, lines_per_page: int) -> List[str]:
    """把长文本切成多页，返回每页的文本。

    换行规则与 `text_to_strokes` **完全一致**（显式 \\n 换行 + 超出可用行宽自动换行），
    因此把每一页单独拿去渲染时不会发生二次换行，每页正好占 lines_per_page 行。

    lines_per_page: 每页行数（>=1）
    """
    lines_per_page = max(1, int(lines_per_page))
    right = (layout.origin_x + layout.page_width) if layout.page_width else None
    cell = layout.size * layout.char_width_ratio

    pages: List[str] = []
    cur: List[str] = []
    line_idx = 0
    x = layout.origin_x

    def new_page():
        nonlocal cur, line_idx, x
        pages.append("".join(cur))
        cur = []
        line_idx = 0
        x = layout.origin_x

    for ch in text:
        if ch == "\n":
            cur.append(ch)
            line_idx += 1
            x = layout.origin_x
            if line_idx >= lines_per_page:
                new_page()
            continue
        # 与 text_to_strokes 相同的自动换行判定
        if right is not None and x > layout.origin_x and x + cell > right:
            line_idx += 1
            x = layout.origin_x
            if line_idx >= lines_per_page:
                new_page()
        cur.append(ch)
        if ch in (" ", "\t"):
            x += layout.size * 0.5 * layout.char_width_ratio + layout.tracking
        else:
            x += _advance(layout)

    if cur:
        pages.append("".join(cur))
    return pages


def missing_chars(text: str, fonts: List[GFont]) -> List[str]:
    """多套字体合起来仍然缺的字符"""
    fonts = [f for f in fonts if f is not None]
    out = []
    for ch in text:
        if ch in ("\n", " ", "\t"):
            continue
        if not any(f.has(ch) for f in fonts) and ch not in out:
            out.append(ch)
    return out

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

from gcode import Stroke, optimize_strokes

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
    字与字按**每个字形的真实墨迹宽度**推进（字间距=0 时墨迹边缘相接）。
    """

    def __init__(self, size: float = 10.0, origin_x: float = 50.0,
                 origin_y: float = 128.0, tracking: float = 1.0,
                 line_height: float = 14.0, char_width_ratio: float = 1.0,
                 page_width: Optional[float] = None):
        self.size = size                      # 单字高度(mm)
        self.origin_x = origin_x              # 起始 X(mm)
        self.origin_y = origin_y              # 起始 Y(mm)
        self.tracking = tracking              # 字间距(mm)：叠加在墨迹宽度之外的间隙
        self.line_height = line_height        # 行间距(mm)
        self.char_width_ratio = char_width_ratio  # 缺字/空格时按字高估算宽度的比例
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
        """每行大约能放几个字（按字宽 = size * char_width_ratio 估算，仅作提示）"""
        if not self.page_width:
            return 0
        step = self.size * self.char_width_ratio + self.tracking
        return max(1, int((self.page_width + self.tracking) // max(1e-6, step)))


def _advance(layout: Layout) -> float:
    """固定字格推进（无字体信息时的保守估算，兼容旧调用）。"""
    return layout.size * layout.char_width_ratio + layout.tracking


def _glyph_bbox(g) -> Tuple[float, float, float, float]:
    """单个字形自身墨迹的包围盒 (xmin, xmax, ymin, ymax)。"""
    xmin = ymin = float("inf")
    xmax = ymax = float("-inf")
    for poly in g.strokes:
        for (x, y) in poly:
            if x < xmin:
                xmin = x
            if x > xmax:
                xmax = x
            if y < ymin:
                ymin = y
            if y > ymax:
                ymax = y
    if xmin == float("inf"):
        return (0.0, 0.0, 0.0, 0.0)
    return (xmin, xmax, ymin, ymax)


def _char_width(ch: str, font: Optional[GFont], layout: Layout) -> float:
    """一个字渲染后实际占的水平宽度(mm) = 墨迹宽*scale + 字间距。

    空格用半字宽；无字体或缺字时回退到固定字格。
    这是「按字迹宽度紧贴」的核心：宽度取该字形自身的墨迹，而不是整份字体的字框。
    """
    if ch in (" ", "\t"):
        return layout.size * 0.5 * layout.char_width_ratio + layout.tracking
    if font is not None:
        g = font.glyph(ch)
        if g is not None:
            gb = _glyph_bbox(g)
            scale = layout.size / font.height
            return max(0.0, (gb[1] - gb[0]) * scale) + layout.tracking
    return _advance(layout)


def _glyph_strokes(font: GFont, ch: str, cur_x: float, cur_y: float,
                   size: float, optimize: bool = False,
                   start: Optional[Point] = None) -> List[Stroke]:
    """把单个字形按给定字高放到 (cur_x, cur_y) 处。

    X 用该字形自身墨迹左边缘对齐 cur_x —— 字迹紧贴、消除左侧空隙；
    Y 仍按整份字体包围盒定位 —— 保证所有字落在同一条基线上。
    坐标方向：字体内部 y 向下为正，机器坐标系 y 同样向下为正，**不翻转**。

    optimize=True 时在**字内部**重排笔画顺序（最近邻 + 2-opt）以减少抬笔空行程；
    字的先后顺序不变，start 为上一字写完时笔尖位置，用于跨字衔接。
    """
    g = font.glyph(ch)
    if g is None:
        return []
    ymin_font = font.bbox[2]
    scale = size / font.height
    gxmin = _glyph_bbox(g)[0]
    out: List[Stroke] = []
    for poly in g.strokes:
        pts = []
        for (fx, fy) in poly:
            x = cur_x + (fx - gxmin) * scale
            y = cur_y + (fy - ymin_font) * scale
            pts.append((x, y))
        out.append(Stroke(pts))
    if optimize and len(out) > 1:
        out = optimize_strokes(out, start=start)
    return out


class _FontChooser:
    """逐字选字体（多字体混排），渲染与分页共用，保证序列一致。"""

    def __init__(self, fonts: Optional[List[GFont]], mode: str = "rotate",
                 seed: Optional[int] = None):
        self.fonts = [f for f in (fonts or []) if f is not None]
        self.mode = mode
        self.seed = seed
        self.reset()

    def reset(self):
        self.idx = 0
        self.rnd = random.Random(self.seed)

    def pick(self, ch: str) -> Optional[GFont]:
        if not self.fonts:
            return None
        if len(self.fonts) == 1 or self.mode == "first":
            font = self.fonts[0]
        elif self.mode == "random":
            font = self.fonts[self.rnd.randrange(len(self.fonts))]
            self.idx += 1
        else:  # rotate：逐字轮换，相邻字必然不同
            font = self.fonts[self.idx % len(self.fonts)]
            self.idx += 1
        if font is not None and not font.has(ch):
            for alt in self.fonts:
                if alt.has(ch):
                    return alt
        return font


class _Cursor:
    """逐字排版游标：选字体、算宽度、自动换行。

    渲染 (text_to_strokes*) 与分页 (paginate_text) 都通过它，
    因此「分页后的每一页单独渲染」不会再二次换行或超出行数。
    """

    def __init__(self, layout: Layout, fonts: Optional[List[GFont]] = None,
                 mode: str = "rotate", seed: Optional[int] = None):
        self.layout = layout
        self.chooser = _FontChooser(fonts, mode=mode, seed=seed)
        self.reset()

    def reset(self):
        lay = self.layout
        self.x = lay.origin_x
        self.y = lay.origin_y
        self.line = 0

    def _wrap_if_needed(self, w: float):
        lay = self.layout
        if lay.page_width and self.x > lay.origin_x and \
                self.x + w > lay.origin_x + lay.page_width:
            self.x = lay.origin_x
            self.y += lay.line_height
            self.line += 1

    def newline(self):
        self.x = self.layout.origin_x
        self.y += self.layout.line_height
        self.line += 1

    def space(self):
        w = _char_width(" ", None, self.layout)
        self._wrap_if_needed(w)
        self.x += w

    def step(self, ch: str) -> Tuple[Optional[GFont], float, float, float]:
        """为下一个非空字定位，返回 (字体, x, y, 宽度)。"""
        font = self.chooser.pick(ch)
        w = _char_width(ch, font, self.layout)
        self._wrap_if_needed(w)
        x, y = self.x, self.y
        self.x += w
        return (font, x, y, w)


def text_to_strokes(text: str, font: GFont, layout: Layout,
                    optimize: bool = False) -> List[Stroke]:
    """把文本渲染为笔画(mm)：按每个字形真实墨迹宽度紧贴排版。

    字间距=0 时相邻字的墨迹边缘相接；滑块值作为额外间隙叠加。
    layout.page_width 有值时自动换行。
    optimize=True 时在每个字内部重排笔画顺序以减少抬笔空行程（字的先后不变）。
    """
    strokes: List[Stroke] = []
    cursor = _Cursor(layout, [font], mode="first")
    pen: Optional[Point] = None
    for ch in text:
        if ch == "\n":
            cursor.newline()
            continue
        if ch in (" ", "\t"):
            cursor.space()
            continue
        _font, x, y, _w = cursor.step(ch)
        gs = _glyph_strokes(font, ch, x, y, layout.size,
                            optimize=optimize, start=pen)
        if gs:
            pen = gs[-1].points[-1] if gs[-1].points else pen
        strokes.extend(gs)
    return strokes


def text_to_strokes_multi(text: str, fonts: List[GFont], layout: Layout,
                          mode: str = "rotate",
                          seed: Optional[int] = None,
                          optimize: bool = False) -> List[Stroke]:
    """多字体混排：逐字在多套字体间切换，模仿人写字的字体变化。

    mode:
      "first"  —— 只用第一套字体
      "rotate" —— 逐字轮换（相邻字必然不同，观感最像换手）
      "random" —— 随机挑（seed 可复现）
    某套字体缺字时自动回退到有该字的字体。排版按真实墨迹宽度紧贴。
    optimize=True 时在每个字内部重排笔画顺序以减少抬笔空行程（字的先后不变）。
    """
    fonts = [f for f in fonts if f is not None]
    if not fonts:
        return []
    strokes: List[Stroke] = []
    cursor = _Cursor(layout, fonts, mode=mode, seed=seed)
    pen: Optional[Point] = None
    for ch in text:
        if ch == "\n":
            cursor.newline()
            continue
        if ch in (" ", "\t"):
            cursor.space()
            continue
        font, x, y, _w = cursor.step(ch)
        if font is None:
            continue
        gs = _glyph_strokes(font, ch, x, y, layout.size,
                            optimize=optimize, start=pen)
        if gs:
            pen = gs[-1].points[-1] if gs[-1].points else pen
        strokes.extend(gs)
    return strokes


def text_to_strokes_multi_grouped(text: str, fonts: List[GFont], layout: Layout,
                                  mode: str = "rotate", seed: Optional[int] = None,
                                  optimize: bool = False
                                  ) -> Tuple[List[List[Stroke]], List[Stroke]]:
    """与 text_to_strokes_multi 完全一致的排版/选字/笔顺优化，
    额外返回与 text 中每个字符一一对应的笔画分组。

    返回一个二元组 (groups, strokes)：
      groups[i] —— text[i] 对应的笔画（换行/空格/缺字为空列表）；
      strokes   —— 所有笔画按顺序拼平后的列表，与直接调用
                   text_to_strokes_multi 的结果完全相同。

    用途：写字时从页面中间某个字起笔，只需取 groups[k:] 的笔画重新生成
    G-code，前面已写完的字不再发送。
    """
    fonts = [f for f in fonts if f is not None]
    if not fonts:
        return ([], [])
    cursor = _Cursor(layout, fonts, mode=mode, seed=seed)
    pen: Optional[Point] = None
    groups: List[List[Stroke]] = []
    strokes: List[Stroke] = []
    for ch in text:
        if ch == "\n":
            cursor.newline()
            groups.append([])
            continue
        if ch in (" ", "\t"):
            cursor.space()
            groups.append([])
            continue
        font, x, y, _w = cursor.step(ch)
        if font is None:
            groups.append([])
            continue
        gs = _glyph_strokes(font, ch, x, y, layout.size,
                            optimize=optimize, start=pen)
        if gs:
            pen = gs[-1].points[-1] if gs[-1].points else pen
        strokes.extend(gs)
        groups.append(gs)
    return groups, strokes


def paginate_text(text: str, layout: Layout, lines_per_page: int,
                  fonts: Optional[List[GFont]] = None,
                  mode: str = "rotate",
                  seed: Optional[int] = None) -> List[str]:
    """把长文本切成多页，返回每页的文本。

    用与渲染完全一致的逐字定位（真实墨迹宽度 / 换行 / 字体选择），
    因此每页单独渲染时行数不会超出 lines_per_page，也不会二次换行。
    fonts 为 None 时按固定字格估算（兼容不提供字体的旧调用）。

    lines_per_page: 每页行数（>=1）
    """
    lines_per_page = max(1, int(lines_per_page))
    pages: List[str] = []
    cur: List[str] = []
    line_idx = 0
    chooser = _FontChooser(fonts, mode=mode, seed=seed)
    x = layout.origin_x
    right = layout.origin_x + layout.page_width if layout.page_width else None

    def new_page():
        nonlocal cur, line_idx, x
        pages.append("".join(cur))
        cur = []
        line_idx = 0
        x = layout.origin_x
        chooser.reset()

    for ch in text:
        if ch == "\n":
            cur.append(ch)
            line_idx += 1
            x = layout.origin_x
            if line_idx >= lines_per_page:
                new_page()
            continue
        if ch in (" ", "\t"):
            w = _char_width(" ", None, layout)
        else:
            font = chooser.pick(ch)
            w = _char_width(ch, font, layout)
        # 与 _Cursor._wrap_if_needed 相同的换行判定
        if right is not None and x > layout.origin_x and x + w > right:
            line_idx += 1
            x = layout.origin_x
            if line_idx >= lines_per_page:
                new_page()
                # 关键：触发换页的这个字属于新页，而渲染新页时会用**重置后的**
                # chooser 重新为它的第一个字挑字体。分页这里已经在换页前 pick 过
                # 一次（用的是旧序列），若不重挑，分页与渲染的字体序列就错开一格，
                # 宽度随之不同，渲染出的页数/行数会比分页算出的多一行（17 行 bug）。
                if ch not in (" ", "\t"):
                    font = chooser.pick(ch)
                    w = _char_width(ch, font, layout)
                else:
                    w = _char_width(" ", None, layout)
        cur.append(ch)
        x += w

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


def clamp_start_page(cur_idx: int, page_count: int) -> int:
    """把“从当前预览页开始写”的起点夹到合法范围 [0, page_count-1]。

    允许用户从任意页起写：起点就是当前预览页，越界时夹回最后一页/第 1 页。
    page_count <= 0 时返回 0（调用方会先拒绝无页的情况）。
    """
    if page_count <= 0:
        return 0
    return max(0, min(int(cur_idx), page_count - 1))

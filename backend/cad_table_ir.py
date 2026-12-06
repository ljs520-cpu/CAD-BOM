# -*- coding: utf-8 -*-
"""通用表格结构重建（P1-1 / TableIR）。

背景
----
每个厂家的明细表形态都不同：K03 是「转置表」（行=编码项、列=材质）、WPDZ 是
明细栏、门单是标题栏。现状是在 cad_album / cad_frame_parts 里各写一套正则 +
硬编码 x 范围（13600~16600），换厂家写「滑轨型号」而不是「滑轨编码」、或列宽
一变，整张表就读不出来。

本模块把「表格还原」抽成与版式无关的一步：

    文字坐标 → 行聚类(y) → 列聚类(x) → TableIR(rows[][]) → 调用方按键值/转置语义取值

设计取舍
--------
- 只处理 CAD 文字层（DXF/DWG 的文字坐标已确定可读），不做图像 OCR —— OCR 是 P2 兜底；
- 纯函数、无副作用、不依赖项目其他模块，便于单测，也便于将来替换成
  PP-StructureV2 / TableMaster（只要实现同一份 TableIR 接口）；
- 聚类容差可传参：不同图幅的字高不同，调用方按实测字高传 row_tol/col_tol。

不做的事
--------
- 不判断哪一列是「键」、哪一列是「值」——那是语义层（外购件词典）的事；
- 不吞掉识别不了的行：还原不了的文字原样留在 rows 里，由调用方决定丢弃与否。
"""


class Cell(object):
    """表格单元格：一格可能由多条文字拼成（CAD 里常被拆成多个 TEXT 实体）。

    bbox = (x0, y0, x1, y1)，保留单元格原始文字范围，供前端/复核定位到图面。
    旧调用 `Cell(text, x, y)` 不传 bbox 时退化为点框，行为不变。
    """

    __slots__ = ("text", "x", "y", "bbox")

    def __init__(self, text="", x=0.0, y=0.0, bbox=None):
        self.text = text
        self.x = float(x)
        self.y = float(y)
        if bbox and len(bbox) >= 4:
            self.bbox = tuple(float(v) for v in bbox[:4])
        else:
            self.bbox = (self.x, self.y, self.x, self.y)

    def __repr__(self):
        return "Cell(%r, x=%.1f, y=%.1f)" % (self.text, self.x, self.y)

    def __bool__(self):
        return bool(str(self.text).strip())

    def __eq__(self, other):
        return isinstance(other, Cell) and self.text == other.text

    def __hash__(self):
        return hash(self.text)


class TableIR(object):
    """统一的表格中间表示：rows[r][c] 为 Cell，空位为 None。

    table_kind / title / header_roles / region 是可选的“表实例索引”：
    同一页可能有多张表，调用方不再靠硬编码 x/y 带猜；读完一张表后可据
    region 做 mask，再找下一张。旧构造 `TableIR(rows=..., row_y=..., col_x=...)`
    不传新字段时保持默认空值。
    """

    __slots__ = ("rows", "row_y", "col_x", "table_kind", "table_kind_cn",
                 "table_kind_reason", "title", "header_roles", "region", "source")

    def __init__(self, rows=None, row_y=None, col_x=None,
                 table_kind="unknown", table_kind_cn="", table_kind_reason="",
                 title="", header_roles=None, region=None, source=""):
        self.rows = rows or []
        self.row_y = row_y or []
        self.col_x = col_x or []
        self.table_kind = str(table_kind or "unknown")
        self.table_kind_cn = str(table_kind_cn or "")
        self.table_kind_reason = str(table_kind_reason or "")
        self.title = str(title or "")
        self.header_roles = list(header_roles or [])
        self.region = tuple(region) if region else None
        self.source = str(source or "")

    # ---- 基本视图 ----
    def __bool__(self):
        return bool(self.rows)

    def __len__(self):
        return len(self.rows)

    @property
    def shape(self):
        return len(self.rows), (len(self.col_x) if self.col_x else
                                max((len(r) for r in self.rows), default=0))

    def texts(self, r):
        return [c.text for c in (self.rows[r] or []) if c is not None]

    # ---- 语义视图 ----
    def kv(self, key_col=0):
        """键值视图：[(key_text, [value_text...], key_x, y)]，按 y 从上到下。

        只做结构还原：key 是第 key_col 列的非空文本，value 是同一行其余各列的非空文本。
        是不是外购件、该不该出 BOM 行，由调用方（词典）判定。
        """
        out = []
        for r, row in enumerate(self.rows):
            cells = [c for c in (row or []) if c is not None and str(c.text).strip()]
            if len(cells) <= key_col:
                continue
            key_cell = cells[key_col]
            vals = [c.text for c in cells[key_col + 1:]]
            out.append((key_cell.text, vals, key_cell.x, key_cell.y))
        return out

    def transposed(self, header_words=None):
        """转置表视图：{materials: [...], rows: [{label, values, y}]}。

        header_words — 表头左侧那个词（如「产品材质」）；None 表示取第一行非空文本当表头。
        材质名 = 表头行除首列以外的各列文本（按 x 升序）。
        行标签 = 后续各行首列文本；该行各列值为 values（与 materials 对齐）。
        """
        words = tuple(header_words or ())
        hdr_r = None
        for r, row in enumerate(self.rows):
            cells = [c for c in (row or []) if c is not None and str(c.text).strip()]
            if not cells:
                continue
            if words and cells[0].text.strip() in words:
                hdr_r = r
                break
            if not words:
                hdr_r = r
                break
        if hdr_r is None:
            return {"materials": [], "rows": []}
        hdr_cells = [c for c in (self.rows[hdr_r] or [])
                     if c is not None and str(c.text).strip()]
        materials = [c.text.strip() for c in hdr_cells[1:]]
        out = []
        for r in range(hdr_r + 1, len(self.rows)):
            cells = [c for c in (self.rows[r] or [])
                     if c is not None and str(c.text).strip()]
            if not cells:
                continue
            label = cells[0]
            vals = [c.text.strip() for c in cells[1:]]
            out.append({"label": label.text.strip(), "values": vals,
                        "y": label.y, "x": label.x})
        return {"materials": materials, "rows": out}


# ---------------------------------------------------------------------------
# 聚类
# ---------------------------------------------------------------------------
def _iter_items(texts):
    for t in texts or []:
        if isinstance(t, dict):
            pos = t.get("pos") or []
            txt = str(t.get("text") or "").strip()
            if len(pos) != 2 or pos[0] is None or pos[1] is None or not txt:
                continue
            bbox = t.get("bbox")
            yield float(pos[0]), float(pos[1]), txt, bbox
        elif isinstance(t, (list, tuple)) and len(t) >= 3:
            x, y, txt = t[0], t[1], str(t[2] or "").strip()
            if x is None or y is None or not txt:
                continue
            bbox = t[3] if len(t) >= 4 else None
            yield float(x), float(y), txt, bbox


def _cluster(values, tol):
    """一维聚类 → [(center, [下标...])]，按坐标**降序**（y 从上到下、x 从右到左）。"""
    order = sorted(range(len(values)), key=lambda i: -values[i])
    clusters = []
    for i in order:
        v = values[i]
        if clusters and abs(clusters[-1][0] - v) <= tol:
            c = clusters[-1]
            c[1].append(i)
            c[0] = sum(values[j] for j in c[1]) / float(len(c[1]))
        else:
            clusters.append([v, [i]])
    return clusters


def _header_role(text):
    s = str(text or "").strip().lower().rstrip(".")
    for key, role in (
        ("图号", "code"), ("圖號", "code"), ("编号", "code"), ("編號", "code"),
        ("编码", "code"), ("編碼", "code"), ("代号", "code"), ("代號", "code"),
        ("件号", "code"), ("件號", "code"), ("code", "code"), ("partno", "code"),
        ("序号", "seq"), ("序號", "seq"), ("no", "seq"),
        ("名称", "name"), ("名稱", "name"), ("品名", "name"), ("description", "name"),
        ("规格", "spec"), ("規格", "spec"), ("尺寸", "spec"), ("spec", "spec"),
        ("数量", "qty"), ("數量", "qty"), ("qty", "qty"), ("quantity", "qty"),
        ("材质", "material"), ("材質", "material"), ("材料", "material"),
        ("备注", "remark"), ("備註", "remark"),
        ("单位", "unit"), ("單位", "unit"), ("unit", "unit"),
    ):
        if s == key or (len(key) >= 2 and key in s):
            return role
    return None


def _header_from_grid(grid):
    """取第一行“像表头”的行 → ([(x, role)], [text])；找不到返回空。"""
    for row in grid or []:
        cells = [c for c in (row or []) if c is not None and str(c.text).strip()]
        if len(cells) < 2:
            continue
        roles = [(c.x, _header_role(c.text)) for c in cells]
        hit = [r for _x, r in roles if r]
        if len(hit) >= 2:
            return [(x, r) for x, r in roles if r], [c.text.strip() for c in cells]
    return [], []


def _classify(header_roles, header_texts, row_count):
    try:
        from backend.cad_table_kind import classify_table_kind
        out = classify_table_kind(header_roles=header_roles,
                                  header_texts=header_texts, row_count=row_count)
        return (str(out.get("kind") or "unknown"),
                str(out.get("kind_cn") or ""), str(out.get("reason") or ""))
    except Exception:                                  # noqa: BLE001
        return "unknown", "未判定表", ""


def build_table_ir(texts, row_tol=25.0, col_tol=60.0, max_rows=200, max_cols=30):
    """把一批带坐标的文字还原成 TableIR。

    row_tol — 同一行的 y 容差（默认 25，约等于 10 号字行距的一半）
    col_tol — 同一列的 x 容差（默认 60，约等于一个单元格的文字偏移容忍）
    返回空 TableIR 表示没有可用文字。
    """
    items = list(_iter_items(texts))
    if not items:
        return TableIR()
    ys = [it[1] for it in items]
    xs = [it[0] for it in items]

    rc = _cluster(ys, row_tol)              # y 降序
    cc = _cluster(xs, col_tol)              # x 降序 → 反转成升序
    cc = cc[::-1]

    row_of, col_of = {}, {}
    for ri, (_c, idxs) in enumerate(rc):
        for i in idxs:
            row_of[i] = ri
    for ci, (_c, idxs) in enumerate(cc):
        for i in idxs:
            col_of[i] = ci

    nr = min(len(rc), max_rows)
    nc = min(len(cc), max_cols)
    grid = [[None for _ in range(nc)] for _ in range(nr)]
    for i, (x, y, txt, bbox) in enumerate(items):
        r, c = row_of.get(i), col_of.get(i)
        if r is None or c is None or r >= nr or c >= nc:
            continue
        cur = grid[r][c]
        if cur is None:
            grid[r][c] = Cell(txt, x, y, bbox)
        else:
            # 同格多文字：按 x 升序拼接，保留全部原文
            cur.text = (cur.text + " " + txt).strip()
            cur.x = min(cur.x, x)
            if bbox and len(bbox) >= 4:
                cb = cur.bbox
                cur.bbox = (min(cb[0], float(bbox[0])), min(cb[1], float(bbox[1])),
                            max(cb[2], float(bbox[2])), max(cb[3], float(bbox[3])))

    region = (min(xs), min(ys), max(xs), max(ys)) if items else None
    header_roles, header_texts = _header_from_grid(grid)
    table_kind, kind_cn, kind_reason = _classify(header_roles, header_texts, len(grid))
    return TableIR(rows=grid,
                   row_y=[c for (c, _i) in rc[:nr]],
                   col_x=[c for (c, _i) in cc[:nc]],
                   table_kind=table_kind, table_kind_cn=kind_cn,
                   table_kind_reason=kind_reason, header_roles=header_roles,
                   region=region, source="cad_text")

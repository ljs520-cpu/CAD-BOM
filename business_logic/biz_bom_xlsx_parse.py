# -*- coding: utf-8 -*-
"""
bom_xlsx_parser.py — 家具拆单 BOM 解析器（非破坏性增量模块）

背景：
  WelcomeScreen 的 CAD/BOM 算价主链路（材料算价主函数.process_one_pdf）目前只认
  「带明细栏的总装图 / DWG 几何」。但实际家具图纸里：
    · 三视图(Gcon) PDF = 产品几何 + 标题栏 + 技术说明，**没有明细栏**，几何解析拿不到部件清单；
    · 真正的「拆单」来自拆单软件导出的 物料清单 / 工件清单 / 开料清单（xlsx 或 pdf）。
  本模块专门解析这类「清单类」文件，把行项归一化成与主函数 parts schema 兼容的结构，
  作为 BOM 的权威来源；三视图 PDF 仅作几何参考/标题栏补全。

设计：
  · 完全独立，不改动 backend/engine_bom.py / web_gui.py（符合「非破坏性增量」约定）。
  · 列映射由「表头行」动态构建（清单 xlsx 多为合并单元格 + 间隔空列，固定列号会错位）。
  · 容错：行项判定宽松、数量带「+1 备品」取基数、空规格/空厚度兜底。
  · 输出：归一化 parts 列表（可直接喂 build_tree / save_workbook）+ 统计 + HTML 预览。

用法：
  python bom_xlsx_parser.py <文件夹或单个xlsx> [--html 输出.html] [--json 输出.json]
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 business_logic/biz_bom_xlsx_parse.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import os
import re
import sys
import json
import argparse

try:
    import openpyxl
except ImportError:
    openpyxl = None


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _norm(s):
    return "" if s is None else str(s).replace("\n", "").strip()


def _parse_qty(s):
    """数量容错：'24+1'→24(取基数)，'1.2'→1.2，'46'→46，空→1。"""
    s = _norm(s)
    if not s:
        return 1.0
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return 1.0
    v = float(m.group(1))
    return int(v) if v == int(v) else v


def _is_end(row):
    """真正的文件结尾标记（用于终止解析）。注意『制表』会同时出现在页眉块，
    不能作为结尾标记；只用页脚的『打印日期/第 1 页/包装方案』。"""
    blob = " ".join(_norm(c) for c in row)
    return any(k in blob for k in ("打印日期", "第 1 页", "第1页", "包装方案"))


def _is_skip(row):
    """子表之间的小结行（数量小计/合计），跳过但不终止。"""
    blob = " ".join(_norm(c) for c in row)
    return any(k in blob for k in ("小计", "合计"))


def _header_map(row, labels):
    """从表头行构建 {字段名: 列号}。labels 按优先级匹配（名称/部件名称 取第一个非空列）。"""
    m = {}
    for i, c in enumerate(row):
        cv = _norm(c)
        for lab in labels:
            if cv == lab and lab not in m:
                m[lab] = i
    return m


# ---------------------------------------------------------------------------
# 物料清单（材料类：板材/封边/软包/五金 —— 全部外购）
# ---------------------------------------------------------------------------
_MAT_SECTIONS = {
    "板材用量": "板材",
    "封边条用量": "封边条",
    "布料海绵": "软包材料",
    "内装五金": "五金",
    "外发五金": "五金",
}


def parse_material_list(path):
    """解析 物料清单.xlsx → parts（外购材料）。返回 (parts, product_meta)。"""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))

    # 产品名称（前几行：产品名称： | B12217-CP-15 ...）
    product = ""
    for r in rows[:4]:
        for i, c in enumerate(r):
            if _norm(c) in ("产品名称：", "产品名称") and i + 1 < len(r):
                product = _norm(r[i + 1])
                break
        if product:
            break

    parts = []
    cur_section = ""
    hmap = None
    for row in rows:
        if hmap is None:
            if any(_norm(c) == "物料编码" for c in row):
                hmap = _header_map(row, ["名称", "物料编码", "材料名称", "规格型号", "单套数", "单位", "备注"])
            continue
        if _is_end(row):
            break
        if _is_skip(row):
            continue

        name_col = hmap.get("名称", 0)
        code_col = hmap.get("物料编码", 1)
        mat_col = hmap.get("材料名称", 6)
        spec_col = hmap.get("规格型号", 11)
        qty_col = hmap.get("单套数", 16)
        unit_col = hmap.get("单位", 18)

        a = _norm(row[name_col]) if name_col < len(row) else ""
        b = _norm(row[code_col]) if code_col < len(row) else ""     # 物料编码
        c = _norm(row[mat_col]) if mat_col < len(row) else ""       # 材料名称
        d = _norm(row[spec_col]) if spec_col < len(row) else ""     # 规格型号
        e = row[qty_col] if qty_col < len(row) else ""              # 单套数
        f = _norm(row[unit_col]) if unit_col < len(row) else ""     # 单位

        # section 标题（合并单元格写在 A 列，含换行）
        for k in _MAT_SECTIONS:
            if k in a:
                cur_section = k
                break

        # 行项判定：有物料编码，或 材料名称 非空且有数量
        if b or (c and _norm(e)):
            cat = _MAT_SECTIONS.get(cur_section, "其它")
            parts.append({
                "name": c or a,
                "part_no": b,
                "material": c if cat in ("板材", "封边条", "软包材料") else (d or c),
                "spec": d,
                "qty": _parse_qty(e),
                "unit": f or "件",
                "make_type": "外购",
                "category": cat,
                "source": "物料清单",
                "processes": [],
                "edge": "",
                "parent": None,
            })
    return parts, {"product": product, "source_file": os.path.basename(path)}


# ---------------------------------------------------------------------------
# 数夫 ERP「订单BOM管理」导出（表头是英文 code，如 fsubgoodscode）
# ---------------------------------------------------------------------------
_ERP_HEADER_KEY = "fsubgoodscode"

# 中文字段 → ERP 英文列 code
_ERP_FIELDS = {
    "品号": "fsubgoodscode",
    "名称": "fsubgoodsname1",
    "净用量": "funitnetqty",
    "单位": "funitcode",
    "类型": "fgoodstype",
    "规格": "fsizedesc1",
    "封边": "fedgedesc",
    "净长": "fnl",
    "净宽": "fnw",
    "净厚": "fnh",
    "类别": "_x_fsortname",
    "制程": "fmrname",
}


def _erp_header_map(row):
    """ERP 导出的表头行 → {中文字段: 0-based 列号}；不是 ERP 表就返回 None。"""
    cells = [_norm(c).lower() for c in row]
    if _ERP_HEADER_KEY not in cells:
        return None
    idx = {}
    for i, v in enumerate(cells):
        idx.setdefault(v, i)
    out = {}
    for label, code in _ERP_FIELDS.items():
        if code in idx:
            out[label] = idx[code]
    return out or None


def parse_erp_order_bom(path):
    """解析数夫 ERP「订单BOM管理」导出 → parts。

    为什么单开一条分支（2026-11-16 实测）：该类 xlsx 的表头是英文 code
    （fsubgoodscode / fsubgoodsname1 / funitnetqty…），没有「物料编码 / 单套数」
    这类中文表头，走 parse_material_list 会一直找不到表头 → 读出 0 行。
    第 3 行是表名「订单BOM管理」，第 4 行是中文表头（只作参照，不取值），
    第 5 行起是明细；A 列为空、只剩金额的行是页面小计，跳过。

    注意：必须用常规模式 load_workbook —— 这些文件的 dimension 标签被写死成 A1，
    read_only=True 会因此只返回一格。
    """
    if openpyxl is None:
        return [], {"product": "", "source_file": os.path.basename(path)}
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    hmap, start = None, 0
    for i, r in enumerate(rows[:6]):
        h = _erp_header_map(r)
        if h:
            hmap, start = h, i + 1
            break
    if not hmap:
        wb.close()
        return [], {"product": "", "source_file": os.path.basename(path)}

    def pick(row, label):
        i = hmap.get(label)
        return row[i] if i is not None and i < len(row) else None

    parts, product = [], ""
    for row in rows[start:]:
        code = _norm(pick(row, "品号"))
        name = _norm(pick(row, "名称"))
        if not code and not name:
            continue                                  # 小计行 / 空行
        if code in ("品号", _ERP_HEADER_KEY) or name in ("货品名称", "fsubgoodsname1"):
            continue                                  # 中文表头行（英文表头下面那行）
        typ = _norm(pick(row, "类型"))
        catname = _norm(pick(row, "类别"))
        spec = _norm(pick(row, "规格"))
        if not spec:                                  # 无规格描述时用净长宽厚拼
            try:
                nl = float(pick(row, "净长") or 0)
                nw = float(pick(row, "净宽") or 0)
                nh = float(pick(row, "净厚") or 0)
            except Exception:                          # noqa: BLE001
                nl = nw = nh = 0.0
            if nl and nw and nh:
                spec = "%g×%g×%g" % (nl, nw, nh)
        if typ == "部件":
            category, make_type = "部件", "自制"
            product = product or name
        elif "板" in catname or "贴面" in catname:
            category, make_type = "板材", "外购"
        elif "封边" in catname:
            category, make_type = "封边条", "外购"
        else:
            category, make_type = "五金", "外购"
        parts.append({
            "name": name or code,
            "part_no": code,
            "material": "",
            "spec": spec,
            "qty": _parse_qty(pick(row, "净用量")),
            "unit": _norm(pick(row, "单位")) or "件",
            "make_type": make_type,
            "category": category,
            "source": catname or typ,
            "processes": [],
            "edge": _norm(pick(row, "封边")),
            "parent": None,
        })
    wb.close()
    return parts, {"product": product, "source_file": os.path.basename(path)}


# ---------------------------------------------------------------------------
# 工件清单（板件开料：底板/侧板/门板/软包 —— 自制）
# ---------------------------------------------------------------------------
_BOARD_RE = re.compile(r"(\d+)\s*mm.*?(刨花|软包|多层|密度|生态|颗粒)", re.I)


def parse_workpiece_list(path):
    """解析 工件清单.xlsx → parts（自制板件，含开料尺寸/封边/工序）。"""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))

    # 产品信息（行内含 产品信息 | B12217-CP-15 1500*250*828）
    product = ""
    for r in rows[:6]:
        m = re.search(r"([A-Z0-9\-]{6,})\s*(\d+)\*(\d+)\*(\d+)", " ".join(_norm(c) for c in r))
        if m:
            product = m.group(1)
            break

    parts = []
    cur_board = ""
    hmap = None
    LABELS = ["序号", "部件名称", "代号", "成品长", "成品宽", "厚", "单套数量",
              "开料长", "开料宽", "封边预铣", "重量", "封边", "备注"]
    for row in rows:
        # 遇到表头行 → 重建列映射（两个子表各有一行表头）
        if any(_norm(c) == "部件名称" for c in row):
            hmap = _header_map(row, LABELS)
            continue
        if _is_end(row):
            break
        if _is_skip(row):
            continue
        # 板材质地段（如 "35mm软包床靠/15mm刨花双面/M11暖白/4*8"）
        blob0 = _norm(row[0]) if row and len(row) > 0 else ""
        mb = _BOARD_RE.search(blob0)
        if mb and not hmap:
            cur_board = blob0
            continue

        if hmap is None:
            continue
        name = _norm(row[hmap["部件名称"]]) if hmap["部件名称"] < len(row) else ""
        if not name:
            continue
        code = _norm(row[hmap["代号"]]) if hmap["代号"] < len(row) else ""
        clen = _norm(row[hmap["成品长"]]) if hmap["成品长"] < len(row) else ""
        cwid = _norm(row[hmap["成品宽"]]) if hmap["成品宽"] < len(row) else ""
        cthk = _norm(row[hmap["厚"]]) if hmap["厚"] < len(row) else ""
        qty = _parse_qty(row[hmap["单套数量"]] if hmap["单套数量"] < len(row) else "")
        kl = _norm(row[hmap["开料长"]]) if hmap.get("开料长", 99) < len(row) else ""
        kw = _norm(row[hmap["开料宽"]]) if hmap.get("开料宽", 99) < len(row) else ""
        edge = _norm(row[hmap["封边"]]) if hmap.get("封边", 99) < len(row) else ""
        # 备注列保留在 DataFrame 里展示；不再用于推断工序（工序只从 craft_rules 出来）。
        # 厚度兜底：从板材质地段取
        if not cthk and cur_board:
            mt = re.search(r"(\d+)\s*mm", cur_board)
            cthk = mt.group(1) if mt else ""
        spec = f"{clen}×{cwid}×{cthk}mm" if (clen and cwid and cthk) else (clen or cwid or "")
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
        #   不再从备注/封边文字里抓「开孔/附图/锣/扪布/收口/封边/预铣」当工序。
        procs = []
        _p = {
            "name": name,
            "part_no": code,
            "material": cur_board or "板材",
            "spec": spec,
            "qty": qty,
            "unit": "件",
            "make_type": "自制",
            "category": "板件工件",
            "source": "工件清单",
            "processes": procs,
            "edge": edge,
            "cut_size": (f"{kl}×{kw}" if kl and kw else ""),
            "parent": None,
        }
        try:
            from business_logic.bom_rules import apply_rule_fields as _apply_rule_fields
            _apply_rule_fields(_p, clear=True, fields=("process", "template"))
        except Exception:                                    # noqa: BLE001
            pass
        parts.append(_p)
    return parts, {"product": product, "source_file": os.path.basename(path)}


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def build_bom(folder):
    """扫描文件夹，解析所有 物料清单/工件清单 xlsx，合并成一份 BOM。"""
    parts = []
    metas = []
    product = ""
    for fn in sorted(os.listdir(folder)):
        if not fn.endswith(".xlsx") or fn.startswith("~$"):
            continue
        fp = os.path.join(folder, fn)
        try:
            if "工件清单" in fn:
                p, meta = parse_workpiece_list(fp)
            elif "物料清单" in fn:
                p, meta = parse_material_list(fp)
            else:
                p, meta = parse_erp_order_bom(fp)      # ERP 订单BOM（英文 code 表头）
                if not p:
                    continue
            parts += p
            metas.append(meta)
            product = product or meta.get("product", "")
        except Exception as e:
            metas.append({"error": f"{fn}: {e}"})
    return {"product": product or "未识别", "count": len(parts), "parts": parts, "sources": metas}


# ---------------------------------------------------------------------------
# HTML 预览
# ---------------------------------------------------------------------------
def render_html(bom, title="拆单 BOM 预览"):
    wp = [p for p in bom["parts"] if p["make_type"] == "自制"]
    buy = [p for p in bom["parts"] if p["make_type"] == "外购"]

    def rows_html(items):
        out = []
        for i, p in enumerate(items, 1):
            procs = "、".join(p.get("processes", []) or [])
            edge = p.get("edge", "") or ""
            extra = edge + (f" ｜ 工序：{procs}" if procs else "")
            out.append(
                f"<tr><td>{i}</td><td>{p['name']}</td><td>{p.get('part_no','') or ''}</td>"
                f"<td>{p.get('material','')}</td><td>{p.get('spec','') or ''}</td>"
                f"<td class='num'>{p.get('qty','')}</td><td>{p.get('unit','')}</td>"
                f"<td>{extra}</td></tr>")
        return "\n".join(out)

    return f"""<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{title}</title><style>
*{{box-sizing:border-box}} body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;
background:#f5f6f8;color:#1f2329;margin:0;padding:24px}}
.card{{background:#fff;border-radius:12px;padding:20px 24px;box-shadow:0 1px 3px rgba(0,0,0,.08);margin-bottom:20px}}
h1{{font-size:20px;margin:0 0 4px}} .sub{{color:#8a8f99;font-size:13px;margin-bottom:12px}}
.stat{{display:flex;gap:24px;margin:8px 0 4px}}
.stat b{{font-size:24px;color:#2b6cff}} .stat span{{color:#8a8f99;font-size:12px;display:block}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}}
th,td{{border-bottom:1px solid #eef0f3;padding:7px 9px;text-align:left}}
th{{background:#fafbfc;color:#5a6068;font-weight:600}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
.tag{{display:inline-block;padding:1px 8px;border-radius:10px;font-size:11px;margin-left:6px}}
.t-wp{{background:#e8f3ff;color:#2b6cff}} .t-buy{{background:#fff1e8;color:#e3730c}}
</style></head><body>
<div class=card>
  <h1>{title}</h1>
  <div class=sub>产品：<b>{bom['product']}</b> ｜ 数据源：物料清单 / 工件清单（xlsx）</div>
  <div class=stat>
    <div><b>{bom['count']}</b><span>总行项</span></div>
    <div><b>{len(wp)}</b><span>自制板件</span></div>
    <div><b>{len(buy)}</b><span>外购材料/五金</span></div>
  </div>
</div>
<div class=card>
  <h3 style="margin:0 0 4px">① 自制板件（工件清单）<span class="tag t-wp">自制</span></h3>
  <table><thead><tr><th>#</th><th>部件名称</th><th>代号</th><th>材料</th>
  <th>规格(长×宽×厚)</th><th>数量</th><th>单位</th><th>封边/工序</th></tr></thead>
  <tbody>{rows_html(wp)}</tbody></table>
</div>
<div class=card>
  <h3 style="margin:0 0 4px">② 外购材料 / 五金（物料清单）<span class="tag t-buy">外购</span></h3>
  <table><thead><tr><th>#</th><th>名称</th><th>物料编码</th><th>材料</th>
  <th>规格</th><th>数量</th><th>单位</th><th>类别</th></tr></thead>
  <tbody>{rows_html(buy)}</tbody></table>
</div>
</body></html>"""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="文件夹或单个 xlsx")
    ap.add_argument("--html", default="")
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    if openpyxl is None:
        print("[错误] 未安装 openpyxl，请先 pip install openpyxl")
        sys.exit(1)

    if os.path.isdir(args.path):
        bom = build_bom(args.path)
    else:
        fn = os.path.basename(args.path)
        if "工件清单" in fn:
            p, meta = parse_workpiece_list(args.path)
        elif "物料清单" in fn:
            p, meta = parse_material_list(args.path)
        else:
            p, meta = parse_erp_order_bom(args.path)
            if not p:
                p, meta = parse_material_list(args.path)
        bom = {"product": meta.get("product", ""), "count": len(p),
               "parts": p, "sources": [meta]}

    print(f"[解析] 产品={bom['product']}  行项={bom['count']}")
    wp = sum(1 for x in bom["parts"] if x["make_type"] == "自制")
    print(f"   自制板件={wp}  外购={bom['count'] - wp}")
    for s in bom["sources"]:
        print("   来源:", s)

    out_json = args.json or (os.path.join(args.path, "BOM.json") if os.path.isdir(args.path)
                             else os.path.splitext(args.path)[0] + "_BOM.json")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(bom, f, ensure_ascii=False, indent=2)
    print(f"[写出] {out_json}")

    out_html = args.html or os.path.splitext(out_json)[0] + ".html"
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(render_html(bom))
    print(f"[写出] {out_html}")


if __name__ == "__main__":
    main()

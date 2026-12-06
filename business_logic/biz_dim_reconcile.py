# -*- coding: utf-8 -*-
"""biz_dim_reconcile —— 用「订单BOM(Excel) / 图纸轮廓」校正解析结果的 spec（尺寸）。

★ 铁律（MEMORY.md #9）：尺寸只信真实标注 / 订单BOM，绝不用 VLM 猜的视觉尺寸。
  VLM 重拼装尺寸常错位（如底板误取顶板 976×585、背板误读 951×535×9、侧板把深×高当宽×高）。
  本模块是「尺寸对账」单一事实来源，与 biz_part_reconcile（物料/单位对账）互不耦合：
    · load_order_bom_xlsx(path)        —— 读订单BOM Excel，抽出「自制件 名称→权威(L,W,T)」
    · normalize_part_name(name)        —— 去 左/右/数字/（LSB板）/（水性漆）/空格，归并到通用键
    · NAME_ALIASES                    —— 抽屉等易歧义件的显式同义（抽底→抽底板 等）
    · reconcile_part(...) / reconcile_parts(...) —— 纯函数，返回 corrections
    · apply_corrections(...) / update_parts_json(...) —— 写回 DB（带 dry_run）

  匹配优先级（reconcile_part）：
    ① 名称归一后直接命中 bom_map          → excel-name
    ② 归一名经 NAME_ALIASES 命中          → excel-alias
    ③ 当前 spec 的「维值多重集」命中 bom    → excel-multiset（应对 L/W 顺序颠倒）
    ④ 等边框/轮廓命中（dxf_contours）      → draw-contour（订单BOM无此件时兜底）
    ⑤ 都不中                                → flag-no-bom（绝不猜，交人工确认）
  命中但尺寸本就一致 → method 仍是命中方式（excel-name/…），只把 changed 置 False；
  apply 时按 changed=False 跳过（不无谓改写）。
  （不存在 method='unchanged' 这个值，别按它写下游判据。）
"""
import re
import json

from common.spec_lwh import format_lwh, lwh

# ---------------------------------------------------------------------------
# 纯函数：解析 / 拼装 spec
# ---------------------------------------------------------------------------
#: 乘号写法三种都在用（2026-11-20 只读探针实测 cad_parse_parts.spec：`*` 195 处、
#: `×` 254 处、`x`/`X` 374 处）—— 旧正则只认 `*`，一半以上的行读不出尺寸。
_SPEC_RE = re.compile(r"^\s*([\d.]+)\s*[*xX×]\s*([\d.]+)\s*[*xX×]\s*([\d.]+)\s*$")


def parse_spec(spec):
    """规格串 → (L, W, T) 浮点；不是三槽尺寸串返回 None。

    口径来源：2026-11-20 审查缺陷 —— 旧实现只认 `*`，而库里实测混用 `×`/`x`
    （`539×680×18`、`2350x100x10`），928 行里 535 行 parse_spec 直接返回 None：
    ③「维值多重集」和 ④「图纸轮廓兜底」于是整段被跳过，明明订单BOM 里有
    同一块板（只是 L/W 颠倒或乘号写法不同）也判成 flag-no-bom，尺寸得不到校正。
    现在：先按三种乘号取「三数直填」；仍不中再回落全项目唯一口径
    :func:`common.spec_lwh.lwh`（带 t / Ø / 单位 / 型材写法都由它判），
    回落取得的三槽只要有一槽为 0（即不足三维，如 `525*60mm`、`待补`）
    仍返回 None —— 保持原来的 None 语义（`abc`、牌号串、两维行不参与对账）；
    「三数直填」命中时即使带 0（`0*0*16`）也照旧返回，不改语义。
    """
    if not spec:
        return None
    m = _SPEC_RE.match(str(spec).strip())
    if m:
        try:
            return (float(m.group(1)), float(m.group(2)), float(m.group(3)))
        except ValueError:
            return None
    _l, _w, _h = lwh(spec)
    if not _l or not _w or not _h:
        return None
    return (float(_l), float(_w), float(_h))


def spec_of(l, w, t):
    """拼 'L*W*T'；格式口径统一在 common.spec_lwh（原序，不重排）。"""
    return format_lwh(l, w, t)


def _multiset(spec):
    """spec 的维值无序集合（用于 L/W 颠倒也能命中）。"""
    p = parse_spec(spec)
    if not p:
        return None
    return tuple(sorted(p))


# ---------------------------------------------------------------------------
# 纯函数：名称归一 + 同义别名
# ---------------------------------------------------------------------------
_PREFIX_DROP = ("26厚平板", "厚平板")
# 抽屉类易歧义：图纸解析名 ↔ 订单BOM 名
NAME_ALIASES = {
    "抽底": "抽底板",
    "抽帮": "抽侧板",
    "抽背": "抽后板",
}


def normalize_part_name(name):
    """把各种写法归并到通用键：
      · 脱括号内容 （LSB板）/（水性漆）/(拖底轨)
      · 去 '26厚平板' 前缀
      · 去首尾空白与内部空白
      · 去尾部数字（抽侧板1 → 抽侧板）
      · 去 左/右/上/下/内/外（左侧板 → 侧板）
    返回小写无关（中文无大小写），保留中文。
    """
    s = str(name or "")
    s = re.sub(r"[（(][^()（）]*[)）]", "", s)        # 脱括号
    for p in _PREFIX_DROP:
        s = s.replace(p, "")
    s = re.sub(r"\s+", "", s).strip()
    s = re.sub(r"[0-9]+$", "", s)                     # 尾部数字
    for c in ("左", "右", "上", "下", "内", "外"):
        s = s.replace(c, "")
    return s


def _norm_bom_key(name):
    return normalize_part_name(name)


# ---------------------------------------------------------------------------
# 读订单BOM Excel → bom_rows / bom_map
# ---------------------------------------------------------------------------
def load_order_bom_xlsx(path):
    """读拆单管理_订单BOM.xlsx，抽出自制件的权威 (L,W,T)。

    返回 dict：
      'rows' : [ {name, L, W, T, make_type, raw} , ... ]  全部读出行（含外购）
      'map'  : { 归一名: (L,W,T) }                         仅自制件，供匹配
    列定位：先找表头行（首列=='品号'），再按列名取
      品名=品名列，来源属性=来源列，净长/净宽/净厚=三净尺寸列。
    """
    import openpyxl
    # ★ 2026-11-16：不能用 read_only —— 数夫 ERP 导出的 dimension 标签被写死成
    #   A1，read_only 会因此只读到 A1 一格（实测 24 行 × 39 列读成 1 格），
    #   板件权威尺寸永远对不上。
    wb = openpyxl.load_workbook(path, data_only=True)
    rows_out = []
    bom_map = {}
    for ws in wb.worksheets:
        data = list(ws.iter_rows(values_only=True))
        if not data:
            continue
        # 找表头
        hdr = None
        hidx = -1
        for i, r in enumerate(data):
            cells = [str(c).strip() if c is not None else "" for c in r]
            low = [c.lower() for c in cells]
            # ★ 2026-11-16：不要求「品号」在首列 —— 数夫 ERP 的 A 列是 soonforflag，
            #   品号在 B 列；英文 code 表头（fsubgoodscode）同样认。
            if "品号" in cells or "fsubgoodscode" in low:
                hdr = cells
                hidx = i
                break
        if hdr is None:
            # 退化：假定第1行是表头
            hdr = [str(c).strip() if c is not None else "" for c in data[0]]
            hidx = 0
        col = {name: idx for idx, name in enumerate(hdr)}

        def _get(r, *names, _col=col):
            for n in names:
                if n in _col:
                    return r[_col[n]] if _col[n] < len(r) else None
            return None

        for r in data[hidx + 1:]:
            if not r or all(c is None or str(c).strip() == "" for c in r):
                continue
            pname = _get(r, "品名", "货品名称", "fsubgoodsname1")
            if not pname:
                continue
            pname = str(pname).strip()
            if pname in ("品名", "货品名称", "fsubgoodsname1"):
                continue                          # 中文表头行（英文表头下面那行）
            make = str(_get(r, "来源属性", "货品类型", "fgoodstype") or "").strip()
            L = _get(r, "净长（MM）", "净长", "fnl")
            W = _get(r, "净宽（MM）", "净宽", "fnw")
            T = _get(r, "净厚（MM）", "净厚", "fnh")
            try:
                L = float(str(L).replace(",", "")) if L not in (None, "") else None
                W = float(str(W).replace(",", "")) if W not in (None, "") else None
                T = float(str(T).replace(",", "")) if T not in (None, "") else None
            except ValueError:
                L = W = T = None
            if not L or not W or not T:              # 0 不是有效板件尺寸（五金行全是 0）
                continue
            rec = {"name": pname, "L": L, "W": W, "T": T, "make_type": make, "raw": r}
            rows_out.append(rec)
            if make in ("自制", "部件"):              # ERP 里类型写「部件」，等价于自制件
                key = _norm_bom_key(pname)
                if key and key not in bom_map:
                    bom_map[key] = (L, W, T)
    return {"rows": rows_out, "map": bom_map}


# ---------------------------------------------------------------------------
# 核心：单件对账（纯函数）
# ---------------------------------------------------------------------------
def reconcile_part(name, spec, bom_map, dxf_contours=None, overrides=None):
    """返回 (new_spec, method, note)。

    name/spec : 解析结果中的部件名/规格
    bom_map   : {归一名:(L,W,T)}（来自 load_order_bom_xlsx['map']）
    dxf_contours: 可选，list of (w,h) 图纸 04轮廓线 闭合多段线尺寸，用于兜底
    overrides : 可选，{归一名:(L,W,T,依据说明)} —— **本单专属**的人工确认覆盖
                 （如「订单BOM 无此件，但图纸确有，按图纸标注校正」）。
                 优先级最高（人工确认 > 订单BOM > 轮廓兜底）。必须由调用方按单传入，
                 绝不写死在模块里（否则会污染其它订单的同名件）。
    """
    cur = parse_spec(spec)
    norm = normalize_part_name(name)

    # ⓿ 人工确认的「按图纸校正」覆盖（本单专属，最高优先级）
    if overrides:
        ov = overrides.get(norm)
        if ov:
            L, W, T = ov[0], ov[1], ov[2]
            why = ov[3] if len(ov) > 3 else "人工确认按图纸校正"
            return spec_of(L, W, T), "draw-override", why

    # ① 名称直接命中
    if norm in bom_map:
        L, W, T = bom_map[norm]
        return spec_of(L, W, T), "excel-name", "按名称命中订单BOM"

    # ② 同义别名命中
    alias = NAME_ALIASES.get(norm)
    if alias:
        akey = _norm_bom_key(alias)
        if akey in bom_map:
            L, W, T = bom_map[akey]
            return spec_of(L, W, T), "excel-alias", "按同义别名[%s]命中订单BOM" % alias

    # ③ 维值多重集命中（L/W 颠倒也能中）
    cm = _multiset(spec)
    if cm is not None:
        for k, (L, W, T) in bom_map.items():
            if _multiset(spec_of(L, W, T)) == cm:
                return spec_of(L, W, T), "excel-multiset", "按尺寸多重集命中订单BOM[%s]" % k

    # ④ 图纸轮廓兜底（订单BOM无此件时）
    if dxf_contours and cur is not None:
        # 用当前 spec 的厚度（最后维）作板厚，人脸尺寸从轮廓取最贴近的一档
        tgt = sorted((cur[0], cur[1]))          # 当前人脸两维
        best = None
        for (w, h) in dxf_contours:
            face = sorted((w, h))
            # 轮廓人脸需含当前两维之一且另一维接近，避免乱配
            if abs(face[0] - tgt[0]) <= 3 or abs(face[1] - tgt[1]) <= 3:
                if best is None or abs(face[0] - tgt[0]) + abs(face[1] - tgt[1]) < \
                        abs(best[0] - tgt[0]) + abs(best[1] - tgt[1]):
                    best = (face[0], face[1])
        if best:
            return spec_of(best[0], best[1], cur[2]), "draw-contour", \
                "订单BOM无此件，按图纸04轮廓线轮廓兜底"

    # ⑤ 都不中 → 标记待人工确认（绝不猜）
    return (spec, "flag-no-bom", "订单BOM无对应件，且图纸轮廓无法稳妥匹配，需人工确认")


def reconcile_parts(parsed, bom_map, dxf_contours=None, overrides=None):
    """批量对账。

    parsed: list of dict，至少含 name/spec，可含 seq
    overrides: 本单专属的人工确认覆盖（见 reconcile_part），透传下去
    返回 list of correction dict：
      {seq, name, old_spec, new_spec, method, note, changed}
    """
    out = []
    for p in (parsed or []):
        name = p.get("name", "")
        spec = p.get("spec", "")
        if not str(spec or "").strip():
            # 空规格（五金/外购件无净尺寸）→ 跳过，不强行补
            out.append({
                "seq": p.get("seq"), "name": name, "old_spec": spec,
                "new_spec": spec, "method": "skip-empty", "note": "空规格，跳过",
                "changed": False,
            })
            continue
        new_spec, method, note = reconcile_part(name, spec, bom_map, dxf_contours, overrides)
        changed = (new_spec != str(spec).strip())
        out.append({
            "seq": p.get("seq"), "name": name, "old_spec": str(spec).strip(),
            "new_spec": new_spec, "method": method, "note": note, "changed": changed,
        })
    return out


# ---------------------------------------------------------------------------
# DB 写回（带 dry_run）
# ---------------------------------------------------------------------------
def _conn_str():
    return ("DRIVER={ODBC Driver 18 for SQL Server};"
            "SERVER=.\\SQLEXPRESS;DATABASE=FurnitureCADDB;"
            "Trusted_Connection=Yes;Encrypt=Yes;TrustServerCertificate=Yes;Timeout=30")


def apply_corrections(pdf_name, corrections, dry_run=True, conn_str=None):
    """把 corrections 写回 cad_parse_parts.spec（仅 changed 的）。

    返回 (applied, skipped) 计数；dry_run=True 时 applied = **拟**变更行数（不执行）。
    """
    import pyodbc
    cs = conn_str or _conn_str()
    cn = pyodbc.connect(cs)
    cur = cn.cursor()
    applied = skipped = 0
    try:
        for c in corrections:
            if not c.get("changed"):
                skipped += 1
                continue
            if dry_run:
                print("  [DRY] seq=%s %-14s %s -> %s  (%s)"
                      % (c.get("seq"), c["name"], c["old_spec"], c["new_spec"], c["method"]))
                # ★ 2026-11-20 修（dry_run 汇总恒为 0）：旧代码这里只打印不计数，
                #   结尾的「拟变更 %d 行」永远打印 0，人工看 dry-run 输出等于什么都没准备改，
                #   实际却可能有几十行待改。dry_run 下 applied 语义 = 拟变更行数。
                applied += 1
                continue
            cur.execute(
                "UPDATE cad_parse_parts SET spec=? WHERE pdf_name=? AND seq=?",
                (c["new_spec"], pdf_name, c["seq"]))
            applied += 1
        if not dry_run:
            cn.commit()
    finally:
        cn.close()
    if dry_run:
        print("  [DRY] 拟变更 %d 行，跳过 %d 行" % (applied, skipped))
    else:
        print("  已写入 %d 行，跳过 %d 行" % (applied, skipped))
    return applied, skipped


def update_parts_json(pdf_name, corrections, dry_run=True, conn_str=None):
    """同步 cad_parse_result.parts_json 中对应部件的 spec（按 seq 索引）。"""
    import pyodbc
    cs = conn_str or _conn_str()
    cn = pyodbc.connect(cs)
    cur = cn.cursor()
    try:
        cur.execute("SELECT parts_json FROM cad_parse_result WHERE pdf_name=?", (pdf_name,))
        row = cur.fetchone()
        if not row or not row.parts_json:
            print("  [parts_json] 无 parts_json，跳过同步")
            return
        data = json.loads(row.parts_json) if isinstance(row.parts_json, str) else row.parts_json
        parts = data if isinstance(data, list) else data.get("parts") or []
        by_seq = {}
        for c in corrections:
            if c.get("changed"):
                by_seq[c.get("seq")] = c["new_spec"]
        changed = 0
        for i, p in enumerate(parts):
            if isinstance(p, dict) and i in by_seq:
                if str(p.get("spec") or "").strip() != by_seq[i]:
                    if not dry_run:
                        p["spec"] = by_seq[i]
                    changed += 1
        if not dry_run:
            cur.execute("UPDATE cad_parse_result SET parts_json=? WHERE pdf_name=?",
                        (json.dumps(data, ensure_ascii=False), pdf_name))
            cn.commit()
            print("  [parts_json] 已同步 %d 个部件 spec" % changed)
        else:
            print("  [parts_json][DRY] 拟同步 %d 个部件 spec" % changed)
    finally:
        cn.close()


def load_db_parts(pdf_name, conn_str=None):
    """读 cad_parse_parts 的 (seq, name, spec)，供 reconcile 输入。"""
    import pyodbc
    cs = conn_str or _conn_str()
    cn = pyodbc.connect(cs)
    cur = cn.cursor()
    try:
        cur.execute(
            "SELECT seq, name, spec FROM cad_parse_parts WHERE pdf_name=? ORDER BY seq",
            (pdf_name,))
        return [{"seq": r.seq, "name": r.name, "spec": r.spec or ""} for r in cur.fetchall()]
    finally:
        cn.close()


def exact_pdf_name(like, conn_str=None):
    """用 LIKE 反查真实 pdf_name（避免手写错文件名）。"""
    import pyodbc
    cs = conn_str or _conn_str()
    cn = pyodbc.connect(cs)
    cur = cn.cursor()
    try:
        cur.execute("SELECT pdf_name FROM cad_parse_result WHERE pdf_name LIKE ?", (like,))
        rows = cur.fetchall()
        return rows[0].pdf_name if rows else None
    finally:
        cn.close()


if __name__ == "__main__":
    # 自测：抽屉同义 + 侧板
    bm = load_order_bom_xlsx if False else None
    _bom = {
        "侧板": (149, 527, 18), "顶板": (976, 585, 18), "底板": (926, 555, 18),
        "背板": (149, 926, 18), "抽面": (164, 923, 25), "抽底板": (858, 500, 15),
        "抽侧板": (500, 105, 15), "抽后板": (848, 78, 15),
    }
    tests = [
        ("左侧板", "585*535*18", "149*527*18", "excel-name"),
        ("底板", "976*585*18", "926*555*18", "excel-name"),
        ("背板", "951*535*9", "149*926*18", "excel-name"),
        ("抽面", "923*164*25", "164*923*25", "excel-name"),
        ("抽底", "878*500*18", "858*500*15", "excel-alias"),
        ("抽帮(左/右)", "500*105*18", "500*105*15", "excel-alias"),
        ("抽背", "890*149*18", "848*78*15", "excel-alias"),
        ("活动层板1", "951*532*18", "951*532*18", "flag-no-bom"),
    ]
    ok = True
    for name, spec, expect, method in tests:
        ns, m, _ = reconcile_part(name, spec, _bom)
        flag = (ns == expect and m == method)
        ok = ok and flag
        print(("PASS" if flag else "FAIL"), name, spec, "->", ns, m)
    print("SELF-TEST", "OK" if ok else "FAILED")

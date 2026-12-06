# -*- coding: utf-8 -*-
"""VLM 识图的 Agentic Loop（2026-11-16）。

为什么要有这个模块
──────────────────
旧链路是「整页一张大 prompt、一次调用、模型自由发挥」：
  · 模型没读过的东西它也照样补全（幻觉没有闸门）；
  · 明细栏小字在整页缩略图上只有几个像素，读错也没人复核；
  · 出问题只能整页重跑，成本高、还未必换到正确结果。

Agentic Loop 把「一次赌一把」换成固定四阶段 + 程序侧校验驱动的补读：

    S1 ORIENT   缩略图定页型，并让模型自报三块 ROI（标题栏 / 明细栏 / 图形区）
    S2 TITLEBAR 只裁标题栏 ROI → 读 7 个权威字段（有 page_facts 时直接跳过）
    S3 BOM      只裁明细栏 ROI → 逐行读（行号 + 各列 + 每行置信）
    S4 VALIDATE **程序**（零成本、可单测）核对行数/单位/材质/图号/序号连续性
    S5 REPAIR   只把「有缺口的那几行」裁出来放大重读，合并回结果，再回到 S4

循环上限 CAD_VLM_AGENTIC_ROUNDS（默认 2）。任何一步异常/超时 → 由调用方
回落到旧的一次性路径，行为不倒退。

「固定思考逻辑」的落实
──────────────────────
每个阶段的 prompt 里都给出**编号思考清单**，并要求模型把清单逐条写进输出
的 "think" 字段（每阶段固定 3~4 步）。这样：
  · 思考路径是固定的、可审计的，不是每页即兴发挥；
  · 落库时能看到模型在哪一步跳过/含糊，定位「为什么这页读错」。
"""
from __future__ import annotations

import os
import time
import tempfile

# ── 开关与预算 ────────────────────────────────────────────────────────────
_MAX_ROUNDS_DEF = 2          # 补读轮次上限（1 = 只校验不补读）
_PAGE_BUDGET_DEF = 900.0     # 单页总预算（秒），超了带着已有结果收尾


def _enabled():
    """CAD_VLM_AGENTIC：默认开；设 0 一键退回旧的一次性整页路径。"""
    try:
        return str(os.environ.get("CAD_VLM_AGENTIC") or "1").strip() != "0"
    except Exception:                                    # noqa: BLE001
        return True


def _max_rounds():
    try:
        return max(0, int(str(os.environ.get("CAD_VLM_AGENTIC_ROUNDS") or _MAX_ROUNDS_DEF).strip()))
    except Exception:                                    # noqa: BLE001
        return _MAX_ROUNDS_DEF


def _page_budget():
    try:
        return max(60.0, float(str(os.environ.get("CAD_VLM_AGENTIC_PAGE_BUDGET")
                                   or _PAGE_BUDGET_DEF).strip()))
    except Exception:                                    # noqa: BLE001
        return _PAGE_BUDGET_DEF


# ★ 2026-11-23（VLM 减负 P0-1）：单页 VLM 调用硬上限。
#   Agentic 每页要跑 S1/S2/S3/S5×N/S3b，实测可达 15 次；加硬闸防止单页把预算烧穿。
_PAGE_CALL_CAP_DEF = 8


def _page_call_cap():
    try:
        return max(1, int(str(os.environ.get("CAD_VLM_AGENTIC_CALL_CAP")
                              or _PAGE_CALL_CAP_DEF).strip()))
    except Exception:                                    # noqa: BLE001
        return _PAGE_CALL_CAP_DEF


def needs_agentic(page_facts):
    """确定性判据（零成本）：只有「整份都没有文本层权威事实」时才需要 Agentic ROI 补读。

    ★ 2026-11-23（VLM 减负 P0-1）：有文本层事实时，一次性整页路径已把标题栏 / 明细原文 /
    尺寸注入 prompt（见 biz_vlm_parse._facts_block_for_batch），Agentic 的 S2/S3 裁图重读
    是纯浪费（每页 3~15 次调用，且裁图辨小字比文本层原文更易错）。因此：
      · 工程图（有 page_facts）→ 走一次性整页路径，每批 1 次；
      · 扫描件 / 无文本层（page_facts 全空）→ Agentic 接管，用 ROI 裁图放大补读。
    page_facts：整份 PDF 的 facts 列表（list[dict|None]）。
    """
    if not page_facts:
        return True
    for f in page_facts:
        if not isinstance(f, dict):
            continue
        if any(f.get(k) for k in ("drawing_title", "product", "bom", "bom_rows")):
            return False
    return True


def rows_from_facts(page_facts):
    """把单页 page_facts 的 bom_rows（文本层明细原文）转成 S3 同构 rows（补 seq/unit/spec）。

    ★ 2026-11-23（VLM 减负 P0-2）：S3 门禁复用。零成本且是文本层原文 —— 比裁图重读小字更准。
    page_facts：单页 dict（不是整份 list）。无有效行返回 []（交回 S3 裁图）。
    """
    if not isinstance(page_facts, dict):
        return []
    src = page_facts.get("bom_rows") or []
    out = []
    for i, r in enumerate(src, 1):
        if not isinstance(r, dict):
            continue
        pno = str(r.get("part_no") or "").strip()
        name = str(r.get("name") or "").strip()
        if not (pno or name):
            continue
        qty = r.get("qty")
        out.append({"seq": i, "part_no": pno, "name": name,
                    "qty": qty if isinstance(qty, (int, float)) and qty > 0 else 1,
                    "material": str(r.get("material") or "").strip(),
                    "spec": "", "unit": "", "parent": "", "sort_code": ""})
    return out


# ── 固定思考逻辑（每阶段的编号清单，模型必须逐条写进 think）────────────────
_S1_PROMPT = """你是机械 CAD 图纸分析专家。只看这张缩略图，完成**排版定向**这一步。

【固定思考清单（逐条作答，写进 think 数组，不许跳）】
1. 这张图是工程图纸还是封面/目录/说明页？依据是什么（图框、标题栏、视图）？
2. 标题栏在画面的哪个象限？明细栏在哪个象限？图形区在哪个象限？
3. 若有明细栏，它的表头一共有几列、大致列名是什么？**序号是从上往下递增（top_down）还是从下往上递增（bottom_up）？**（标准机械图纸明细栏是 bottom_up：序号 1 在最下面、紧贴标题栏；也有软件出图是 top_down —— 看图说话，不许套标准）
4. 页面类型判定：assembly（有明细清单且行数≥2 或图名含 ASS'Y/总装）/ part（单部件无明细）/ other。

【ROI 约定】用 0~1 归一化坐标 [x0, y0, x1, y1]，左上角为原点，必须贴合区块外沿。

只返回 JSON：
{
 "think": ["1) ...", "2) ...", "3) ...", "4) ..."],
 "page_type": "assembly|part|other",
 "title_bar_roi": [x0, y0, x1, y1],
 "bom_roi": [x0, y0, x1, y1],
 "graphic_roi": [x0, y0, x1, y1],
 "bom_columns": ["序号", "代号", "名称", "数量", "材料", "备注"],
 "bom_rows_order": "bottom_up|top_down",
 "evidence": "一句话说明你凭什么这么判"
}"""

_S2_PROMPT = """这是同一张图纸的**标题栏局部放大图**。只读标题栏，不要读图形区。

【固定思考清单（逐条作答，写进 think）】
1. 标题栏里我看到的字段标签有哪些（中文/英文/韩文都算）？
2. 图名（DWG NAME / TITLE）与产品名称（PRODUCT NAME）是不是两个不同字段？各是什么值？
3. 图号、订单号、型号、比例、版本分别是什么？没有的字段留空字符串，**不许从别处推断**。
4. 哪个字段我读不清？（写进 uncertain）

只返回 JSON：
{
 "think": ["1) ...", "2) ...", "3) ...", "4) ..."],
 "drawing_title": "", "product": "", "product_no": "", "order_no": "",
 "model": "", "scale": "", "rev": "", "part_no": "",
 "uncertain": ["读不清的字段名"]
}"""

_S3_PROMPT = """这是同一张图纸的**明细栏（BOM 表）局部放大图**。逐行抄录，不要概括。

【固定思考清单（逐条作答，写进 think）】
1. 表头共几列、列名是什么？
2. 序号列从几到几（最大序号 = 应有行数）？中间有没有跳号/空行？
3. 有没有「分类编号 / 类别代号 / SORTCODE」这一列？有就原样抄（保留前导 0），没有就空字符串，**严禁自编编号**。
4. 材料列里写的是什么（如 304 / Q235 / E1 板 / 亚克力）？单位列写的是什么？

【铁律】
· 只抄图上印着的字；看不清的字段写空字符串并在 row_uncertain 里标注，不许猜。
· 图名/部件名不是部件行，不要凭空多出一行。
· 尺寸标注（∅8.2、25×12.5×0.9t×2709L）属于规格，不是独立行。

只返回 JSON：
{
 "think": ["1) ...", "2) ...", "3) ...", "4) ..."],
 "max_seq": 12,
 "rows": [
   {"seq": 1, "part_no": "", "name": "", "qty": 1, "material": "", "spec": "",
    "unit": "", "parent": "", "sort_code": "", "confident": true}
 ],
 "row_uncertain": [{"seq": 3, "fields": ["material"]}]
}"""

_S5_PROMPT = """这是同一张图纸明细栏里**第 __SEQ__ 行**的放大图（上一轮这一行有字段没读清：__FIELDS__）。
只读这一行，把该行的每个字段重新给出。

【固定思考清单（逐条作答，写进 think）】
1. 这一行的序号/代号/名称/数量/材料/规格分别印着什么？
2. 上一轮标为读不清的字段（__FIELDS__），这一轮能读清了吗？读不清就留空并说明原因。
3. 这一行是否其实是表头或合计行（若是，answer_is_row=false）。

只返回 JSON：
{
 "think": ["1) ...", "2) ...", "3) ..."],
 "answer_is_row": true,
 "row": {"seq": __SEQ__, "part_no": "", "name": "", "qty": 0, "material": "",
          "spec": "", "unit": "", "parent": "", "sort_code": "", "confident": true}
}"""


# ── 工具：局部裁剪放大（零 API 成本）────────────────────────────────────────
def _crop_zoom(image_path, box, scale=3.0, out_dir=None):
    """按 0~1 归一化 box 裁出局部并放大，返回临时 PNG 路径；失败返回 None。

    明细栏小字在整页图上只有几像素，裁出来放大后模型才真的"看得见" ——
    这是 Agentic Loop 里唯一真正改变输入质量的动作，其余都是让模型更多次看。
    """
    try:
        from PIL import Image
        with Image.open(image_path) as im:
            im = im.convert("RGB")
            W, H = im.size
            x0, y0, x1, y1 = [float(v) for v in box]
            x0, x1 = sorted((max(0.0, min(1.0, x0)), max(0.0, min(1.0, x1))))
            y0, y1 = sorted((max(0.0, min(1.0, y0)), max(0.0, min(1.0, y1))))
            if x1 - x0 < 0.005 or y1 - y0 < 0.005:
                return None
            px0, py0 = int(x0 * W), int(y0 * H)
            px1, py1 = int(x1 * W), int(y1 * H)
            if px1 - px0 < 8 or py1 - py0 < 8:
                return None
            crop = im.crop((px0, py0, px1, py1))
            # ROI 偏了就会裁到纯背景 —— 那种图补读必然读不出东西，直接不给模型看，
            # 省一次调用（实测：假 ROI 裁出全黑图，模型只能瞎猜）。
            # 用灰度标准差判定，不假设白底（本项目图纸多是黑底白线）。
            try:
                from PIL import ImageStat
                if max(ImageStat.Stat(crop.convert("L")).stddev or [0.0]) < 6.0:
                    return None
            except Exception:                            # noqa: BLE001
                pass
            cw, ch = crop.size
            nw, nh = int(cw * float(scale)), int(ch * float(scale))
            if nw > 4096 or nh > 4096:                 # 面积/边长双限，防止 4 倍放大后爆掉
                k = min(4096.0 / max(1, nw), 4096.0 / max(1, nh))
                nw, nh = max(8, int(nw * k)), max(8, int(nh * k))
            crop = crop.resize((nw, nh), Image.LANCZOS)
            d = out_dir or tempfile.gettempdir()
            os.makedirs(d, exist_ok=True)
            fp = os.path.join(d, "roi_%d_%d_%s.png"
                              % (px0, py0, str(int(time.time() * 1000))[-6:]))
            crop.save(fp, "PNG")
            return fp
    except Exception:                                    # noqa: BLE001
        return None


def _row_roi(bom_roi, seq, max_seq, bottom_up=True):
    """把明细栏 ROI 按行切成单行 ROI（表头约占该区块高度的 12%，其余均分行）。

    两处易错，都已踩过：
      ① head/span 是**相对 bom_roi 自身高度**的比例，不能直接加到整图绝对 y0 上
         （那样第 2 行就会算出 y>1 的框，裁出来是画面外空白）；
      ② 序号方向：标准机械图纸明细栏是**自下而上**（序号 1 在最下面、紧贴标题栏），
         直接从上往下均分会把 seq=1 裁到最上面那一行 —— 裁错行，补读等于白问。
         所以方向由 S1 的 bom_rows_order 决定，默认 bottom_up。
    """
    try:
        x0, y0, x1, y1 = [float(v) for v in bom_roi]
        H = y1 - y0
        if H <= 0:
            return None
        head = 0.12
        n = max(1, int(max_seq))
        h = H * (1.0 - head) / n
        i = max(0, int(seq) - 1)
        ry0 = y0 + H * head + i * h
        if bottom_up:                                    # 序号 1 在最下面
            ry0 = y1 - (i + 1) * h
            ry1 = min(y1, ry0 + h)
        else:
            ry1 = min(y1, ry0 + h)
        if ry1 - ry0 <= 0:
            return None
        return [x0, max(y0, ry0), x1, ry1]
    except Exception:                                    # noqa: BLE001
        return None


# ── 程序侧校验（零成本，可单测）：返回缺口清单 ──────────────────────────────
_UNIT_OK = ("个", "件", "套", "张", "块", "根", "米", "m", "kg", "千克", "只", "组", "片", "条", "平方", "m2", "m²", "卷")
_MAT_HINT = ("304", "316", "201", "Q235", "Q195", "冷板", "热板", "亚克力", "密度板", "多层板",
             "实木", "刨花板", "PVC", "铝", "不锈钢", "铁", "钢", "E0", "E1")


def validate_rows(rows, max_seq=None):
    """确定性校验：只报「必须补读」的缺口，不评价业务对错。

    每条缺口 = {seq, fields:[...], reason:"..."}，字段名与 S3/S5 输出同构。
    判据刻意保守（宁可少报，不误伤人工补录的行）：
      1. 名称与代号同时为空 → 这行没读到任何身份，必须补读；
      2. qty 缺失或 ≤0 且该行不是合计行 → 数量必读；
      3. 给了 unit 但不在常用单位表 → 单位可疑（空值不算缺口，人工可补）；
      4. 材料/规格互相矛盾（规格里出现 304 而材料不是不锈钢系）→ 需要再看一眼；
      5. 给了 max_seq 而实际行数少于它（跳行/漏行）→ 整表补读。
    """
    gaps = []
    _rows = [r for r in (rows or []) if isinstance(r, dict)]
    if not _rows:
        return [{"seq": 0, "fields": ["*"], "reason": "整表没有解析出任何行"}]

    seen = set()
    for r in _rows:
        seq = r.get("seq")
        try:
            seq = int(seq)
        except Exception:                                # noqa: BLE001
            seq = None
        if seq is not None:
            seen.add(seq)
        name = str(r.get("name") or "").strip()
        pno = str(r.get("part_no") or "").strip()
        f = []
        if not name and not pno:
            f.append("name")
            f.append("part_no")
        qty = r.get("qty")
        try:
            q = float(qty)
        except Exception:                                # noqa: BLE001
            q = None
        if q is None or q <= 0:
            # 合计/表头行常被模型当成数据行，数量为空是它的正常特征，不报
            if not any(k in name for k in ("合计", "小计", "总计", "共")):
                f.append("qty")
        unit = str(r.get("unit") or "").strip()
        if unit and not any(unit.startswith(u) or unit == u for u in _UNIT_OK):
            f.append("unit")
        mat = str(r.get("material") or "").strip()
        spec = str(r.get("spec") or "").strip()
        if mat and spec:
            _mat_low = mat.lower()
            _looks_steel = ("304" in spec or "316" in spec or "SUS" in spec.upper())
            _is_steel = any(k in _mat_low for k in ("钢", "stainless", "sus", "304", "316", "201"))
            if _looks_steel and not _is_steel:
                f.append("material")
        if f:
            gaps.append({"seq": seq if seq is not None else 0, "fields": f,
                         "reason": "字段缺失或可疑"})

    if max_seq:
        try:
            ms = int(max_seq)
            missing = [i for i in range(1, ms + 1) if i not in seen]
            if missing:
                gaps.append({"seq": 0, "fields": ["*"],
                             "reason": "序号 %s 缺行（应有 %d 行，实到 %d 行）"
                                       % (",".join(str(m) for m in missing[:8]), ms, len(_rows))})
        except Exception:                                # noqa: BLE001
            pass
    return gaps


def _merge_rows(base, patch):
    """把补读回来的单行合并进原表（按 seq 覆盖，缺失字段保留原值）。"""
    if not isinstance(patch, dict) or not patch.get("answer_is_row", True):
        return base
    row = patch.get("row")
    if not isinstance(row, dict):
        return base
    try:
        seq = int(row.get("seq"))
    except Exception:                                    # noqa: BLE001
        return base
    out = []
    for r in (base or []):
        if isinstance(r, dict) and str(r.get("seq")) == str(seq):
            merged = dict(r)
            for k, v in row.items():
                if v not in (None, "", []) and (not merged.get(k) or k in ("material", "unit", "spec")):
                    merged[k] = v
            out.append(merged)
        else:
            out.append(r)
    return out


# ── 主循环 ────────────────────────────────────────────────────────────────
def _ask(client, image_path, prompt, max_tokens=2048, tag=""):
    """单次看图提问（走 biz_vlm_parse 的缓存 + 超时重试）。失败返回 None。"""
    from . import biz_vlm_parse as _vp
    try:
        data = _vp._call_vlm(client, image_path, prompt, _max_tokens=max_tokens)
        return data if isinstance(data, dict) else None
    except Exception as _e:                              # noqa: BLE001
        print("[agentic%s] 调用失败 %s: %s" % (tag, type(_e).__name__, str(_e)[:80]))
        return None


def _mk_data(ptype, facts, rows, page_no):
    """把「标题栏事实 + 明细行」拼成与旧链路同构的 data（下游不用改）。"""
    f = facts or {}
    base = {
        "drawing_title": f.get("drawing_title") or "",
        "page_no": str(page_no or ""),
        "model": f.get("model") or "",
        "scale": f.get("scale") or "",
        "rev": f.get("rev") or "",
        "product": f.get("product") or "",
        "product_no": f.get("product_no") or "",
        "order_no": f.get("order_no") or "",
    }
    _rows = []
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        _rows.append({
            "seq": str(r.get("seq") or "").strip(),
            "part_no": str(r.get("part_no") or "").strip(),
            "parent": str(r.get("parent") or "").strip(),
            "name": str(r.get("name") or "").strip(),
            "spec": str(r.get("spec") or "").strip(),
            "material": str(r.get("material") or "").strip(),
            "qty": r.get("qty", 0),
            "unit": str(r.get("unit") or "").strip(),
            "make_type": "",
            "sort_code": str(r.get("sort_code") or "").strip(),
            "features": [],
        })
    if ptype == "assembly":
        d = dict(base)
        d["assemblies"] = []
        d["purchased"] = _rows
        d["tech_requirements"] = []
        d["process_requirements"] = []
        return d
    d = dict(base)
    d["parts"] = _rows
    return d


def agentic_page(image_path, client, page_no=1, page_facts=None, tmp_dir=None,
                 max_rounds=None, verbose=True, rules=""):
    """单页 Agentic Loop。返回 (ptype, data)；无法判定时返回 ("other", None)。

    阶段顺序固定（不因图而异），阶段之间只有两个分支：
      · page_facts 已经齐全 → 跳过 S2（不重复付费读标题栏）；
      · 校验无缺口 → 跳过 S5（不无谓补读）。
    这正是"固定思考逻辑"：**流程固定，跳过只由确定性条件触发**，不由模型决定。

    rules：技能系统注入的业务规则（skill_prompt）。只在 S1/S3 这两个"定页型 / 抄明细"
    的全局阶段前置注入；S2/S5 是局部短任务，不带全量规则（否则每页 3~5 次调用都付长
    prompt 的钱，且局部读字用不上版式规则）。
    """
    if not image_path or client is None:
        return ("other", None)
    rds = _max_rounds() if max_rounds is None else max(0, int(max_rounds))
    t0 = time.time()
    budget = _page_budget()
    cap = _page_call_cap()          # ★ 2026-11-23（P1-7）：单页 VLM 调用硬上限
    _ncall = [0]                    # 本页已用调用数（S1/S2/S3/S5/S3b 共用）
    tag = " p%d" % page_no
    _rules = (str(rules or "").replace("__N__", str(page_no)).strip() + "\n\n") if rules else ""
    if not _rules:
        # ★ 2026-11-17：调用方没传 skill_prompt 时，默认口径**不能空着**。
        #   Agentic 默认开启，`vlm_parse_pages` 一旦被 agentic 接管，旧一次性路径
        #   的默认模板（第二来源 / 每个球标一行 / 字段落位 / 图名条件句）就不会下发 ——
        #   实测三条链路里只有这里会漏（skills prompt 有、单页模板有）。
        #   这里补上同一份 SECOND_SOURCE_RULE，保证「不管走哪条路径，口径逐字一致」。
        try:
            from .biz_vlm_parse import SECOND_SOURCE_RULE as _ssr
            _rules = str(_ssr or "").strip() + "\n\n"
        except Exception:                                    # noqa: BLE001
            _rules = ""

    # ★ 2026-11-23（P1-7）：带硬上限的调用包装 —— 到顶就拒发（省得单页烧穿预算）。
    def ask(img, prompt, max_tokens, tag_s):
        if _ncall[0] >= cap:
            print("[agentic%s] 本页 VLM 调用已达硬上限 %d（%s 拒发）" % (tag, cap, tag_s))
            return None
        _ncall[0] += 1
        return _ask(client, img, prompt, max_tokens=max_tokens, tag=tag + tag_s)

    # ── S1 ORIENT：缩略图定页型 + 自报 ROI ──
    s1 = ask(image_path, _rules + _S1_PROMPT, 1200, "/S1")
    if not s1:
        return None                                     # 交回旧路径
    ptype = str(s1.get("page_type") or "other").strip().lower()
    if ptype not in ("assembly", "part", "other"):
        ptype = "assembly" if s1.get("bom_roi") else "part"
    if ptype == "other":
        return ("other", None)

    # ── S2 TITLEBAR：只裁标题栏 ──
    facts = dict(page_facts or {})
    need_s2 = not any(facts.get(k) for k in ("drawing_title", "product", "product_no", "order_no"))
    if need_s2 and (time.time() - t0) < budget:
        roi = s1.get("title_bar_roi")
        crop = _crop_zoom(image_path, roi, 3.0, tmp_dir) if roi else None
        s2 = ask(crop or image_path, _S2_PROMPT, 900, "/S2")
        if s2:
            for k in ("drawing_title", "product", "product_no", "order_no", "model", "scale", "rev"):
                v = str(s2.get(k) or "").strip()
                if v:
                    facts[k] = v

    # ── S3 BOM：只裁明细栏 ──
    # ★ 2026-11-23（P0-2）：文本层明细原文已在 page_facts.bom_rows → 直接复用，跳过裁图重读
    #   （S2 早有 need_s2 门禁跳标题栏，S3 一直没有同源门禁 —— 这是最该砍的纯浪费：
    #    文本层原文 100% 准确，裁图辨小字既慢又易错）。无文本层（扫描件）仍走 VLM 裁图。
    rows = []
    max_seq = None
    bom_roi = s1.get("bom_roi")
    _fact_rows = rows_from_facts(page_facts)
    if _fact_rows:
        rows = _fact_rows
        max_seq = len(rows)
        print("[agentic%s] 明细表用文本层原文 %d 行（跳过 S3 裁图，省 1 次调用）"
              % (tag, len(rows)))
    elif ptype == "assembly" or bom_roi:
        crop = _crop_zoom(image_path, bom_roi, 3.0, tmp_dir) if bom_roi else None
        s3 = ask(crop or image_path, _rules + _S3_PROMPT, 4096, "/S3")
        if s3:
            rows = [r for r in (s3.get("rows") or []) if isinstance(r, dict)]
            try:
                max_seq = int(s3.get("max_seq") or 0)
            except Exception:                            # noqa: BLE001
                max_seq = None

    # ── S4 VALIDATE + S5 REPAIR 循环 ──
    bottom_up = str(s1.get("bom_rows_order") or "bottom_up").strip().lower() != "top_down"
    gaps = validate_rows(rows, max_seq)
    rnd = 0
    while gaps and rnd < rds and (time.time() - t0) < budget:
        rnd += 1
        todo = [g for g in gaps if g.get("fields") != ["*"] and g.get("seq")]
        if verbose:
            print("[agentic%s] 第 %d 轮补读：%d 条缺口（其中可逐行补 %d 条，序号方向 %s）"
                  % (tag, rnd, len(gaps), len(todo), "自下而上" if bottom_up else "自上而下"))
        # 逐行补读（单轮最多 6 行，防止一页把预算烧光）
        for g in todo[:6]:
            if (time.time() - t0) >= budget:
                break
            roi = _row_roi(bom_roi, g["seq"], max_seq or len(rows), bottom_up) if bom_roi else None
            crop = _crop_zoom(image_path, roi, 4.0, tmp_dir) if roi else None
            if not crop:
                continue
            # 注意：不能对含 JSON 花括号的 prompt 用 .format() —— 会把 {"think": ...}
            # 当占位符解析，直接 KeyError。用字面量占位符替换。
            prompt = (_S5_PROMPT.replace("__SEQ__", str(g["seq"]))
                               .replace("__FIELDS__", "/".join(g["fields"])))
            patch = ask(crop, prompt, 700, "/S5")
            rows = _merge_rows(rows, patch) if patch else rows
        # 整表缺口（跳号/空表）→ 换更大倍数整栏重读一次
        if any(g.get("fields") == ["*"] for g in gaps) and bom_roi:
            crop = _crop_zoom(image_path, bom_roi, 4.5, tmp_dir)
            if crop:
                s3b = ask(crop, _S3_PROMPT, 4096, "/S3b")
                if s3b and isinstance(s3b.get("rows"), list):
                    new_rows = [r for r in s3b["rows"] if isinstance(r, dict)]
                    if len(new_rows) > len(rows):
                        rows = new_rows
                    try:
                        max_seq = int(s3b.get("max_seq") or max_seq or 0) or max_seq
                    except Exception:                    # noqa: BLE001
                        pass
        gaps = validate_rows(rows, max_seq)

    if verbose:
        print("[agentic%s] 完成：%s，%d 行，剩 %d 条缺口，%.1fs，补读 %d 轮"
              % (tag, ptype, len(rows), len(gaps), time.time() - t0, rnd))
    return (ptype, _mk_data(ptype, facts, rows, page_no))


def agentic_parse_pages(image_paths, client, progress_cb=None, skill_prompt="",
                        skill_ids=None, page_facts=None, tmp_dir=None):
    """多页入口：逐页跑 Agentic Loop，返回与 vlm_parse_pages 同构的 list。

    返回 None = 本次不接管（调用方回落旧的一次性整页路径）。触发条件：
      · 开关关闭 / 无 client / 空输入；
      · 任何一页 S1 就失败（说明模型或网络不可用，继续跑只会更慢）。
    逐页而非整批：每页要 3~5 次调用，塞成一批既超时又不便定位。
    """
    if not _enabled() or client is None or not image_paths:
        return None
    # ★ 2026-11-23（P0-1）：按需接管 —— 有文本层权威事实的工程图走一次性整页路径
    #   （每批 1 次），只有扫描件 / 无文本层才用 Agentic 裁图补读（每页 3~15 次）。
    if not needs_agentic(page_facts):
        print("[agentic] 文本层权威事实齐全 → 不接管，走一次性整页路径（省去逐页裁图重读）")
        return None
    out = []
    n = len(image_paths)
    for i, p in enumerate(image_paths, 1):
        try:
            r = agentic_page(p, client, page_no=i,
                             page_facts=(page_facts[i - 1] if page_facts else None),
                             tmp_dir=tmp_dir, rules=skill_prompt)
        except Exception as _e:                          # noqa: BLE001
            print("[agentic] 第 %d 页异常 %s: %s → 回落到旧路径"
                  % (i, type(_e).__name__, str(_e)[:80]))
            return None
        if r is None:
            return None
        if callable(progress_cb):
            try:
                progress_cb(int(i * 100 / max(1, n)), "VLM 识图")
            except Exception:                            # noqa: BLE001
                pass
        out.append(r if isinstance(r, tuple) else ("other", None))
    return out


# -*- coding: utf-8 -*-
"""biz_spec_parse —— 规格串 → 尺寸/单位体积（⑦ 业务逻辑区）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感。
本模块**不再**向引擎做属性转发（已无未迁入属性），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     规格原文 spec（如 `500*300*18` / `φ20*1000` / `40x40x2` / `Ø325.3×壁2.618×L984.999`）
[业务规则] ① _to_num 抽合法数字（剔除图号/超大数）；② _dim_tokens 先剔材质牌号/中文描述/限位注释
           再切分尺寸 token；③ 识别板/管/棒/型材四类截面；④ 面无几何则返回 None（不臆造）
[核心计算] parse_spec：分类 token → 厚度/长度/直径/维度 → 按截面公式算体积(mm³)；
           parse_plate_area_m2：板件面积(㎡，毛用量口径)；_spec_dims：鲁棒整串扫描抽 (D,t,L,dims)；
           _spec_length_mm/part_length_m：下料长度(mm/m)；ai_translate_spec：AI 翻特殊符号（保数字）
[输出]     规格体积(mm³) / 板面积(㎡) / 长度 / 结构化尺寸元组（供 biz_usage_calc、biz_material_lookup 复用）

源函数映射（原 backend/engine_bom.py 行号）
--------------------------------------
_to_num L227 · _dim_tokens L256 · parse_spec L302 · ai_translate_spec L403 ·
parse_plate_area_m2 L2351 · _spec_dims L2861 · _spec_length_mm L3159 · part_length_m L3188
"""


from common.spec_geom import (           # 规格串几何口径的唯一实现
    dim_tokens as _dim_tokens,
    plate_area_m2 as _plate_area_m2_impl,
    parse as _parse_spec_impl,
    to_num as _to_num,
    volume_mm3 as _volume_mm3_impl,
)


# ============ 输入 / 业务规则（token 过滤 · 截面族判定 / 边界条件）============
# ============ 输入 / 业务规则（token 过滤 · 截面族判定 / 边界条件）============
# ★ 2026-10-30 口径收敛：`_to_num` / `_dim_tokens` / 板面积 的唯一实现在
#   common/spec_geom.py。此前同一规格串在本文件、biz_analysis_materials、
#   biz_furnishing_usage、biz_material_class 各有一份实现，对 `446x390x3`
#   分别给出「缺厚度 / 18mm / 3mm」三种答案。现在只留一份，其余模块薄封装。


def parse_spec(spec: str):
    """规格串 → 体积(mm³)。口径唯一实现：common.spec_geom.volume_mm3。

    支持：200x100x5 纯三维 / 200*100*5T 显式厚 / Ø20×300 圆棒 /
          Ø325.3×壁2.618×L984.999 圆管 / 25*12.5*2709L 型材。
    判不出截面返回 None（不臆造）。
    """
    return _volume_mm3_impl(spec)


def parse_plate_area_m2(spec):
    """板件面积（㎡，毛用量口径）。口径唯一实现：common.spec_geom.plate_area_m2。

    圆料(∅)/棒料(带 L)/型材 返回 None —— 它们走长度或质量口径，不按面积计价。
    """
    return _plate_area_m2_impl(spec)


def _spec_dims(spec):
    """规格串 → (diameter, thick, length, dims[])。

    ★ 2026-11-03 口径收敛：委托 `common.spec_geom.parse`（全项目唯一实现）。
    旧版自带 75 行独立扫描逻辑（t/L/D 正则各写一份），与 spec_geom.parse 口径
    漂移（曾出现 316L 材质被当尺寸、Ø325.3×壁2.618 被当实心棒 653kg 等 bug）。
    现在只保留同签名薄封装，所有解析走 spec_geom。
    """
    try:
        g = _parse_spec_impl(spec or "")
        diameter = g.get("diameter")
        thick = g.get("thick")
        length = g.get("length")
        dims = list(g.get("dims") or [])
    except Exception:                                      # noqa: BLE001
        return None, None, None, []
    # 圆棒：直径 + 单个维度（无显式 L）→ 该维度是长度（与 spec_geom.parse 内部同逻辑）
    if diameter is not None and length is None and len(dims) == 1:
        length = dims.pop(0)
    return diameter, thick, length, dims


def _spec_length_mm(spec):
    """从规格串抽长度 mm：优先带 L/l 的 token（2709L），否则仅当只剩一个维度时取它。
    板材『84*64.3*2.0T』无长度含义，不会误把厚度当长度。

    ★ 2026-11-03 口径收敛：委托 `common.spec_geom.parse`（唯一实现）。
    旧版自带 split+循环扫描逻辑，现在只保留同签名薄封装 + 「孤立单维度 fallback」。
    """
    try:
        g = _parse_spec_impl(spec or "")
    except Exception:                                      # noqa: BLE001
        return None
    length = g.get("length")
    if length is not None:
        return length
    # fallback：spec 是纯单维度（如 "2709"）且无 DIA/diameter → 该维度就是长度
    dims = g.get("dims") or []
    if len(dims) == 1 and g.get("diameter") is None:
        return dims[0]
    return None


def part_length_m(part):
    """部件下料长度（米）——用量单位为长度类（m/mm）时用它算用量。
    直接取规格串里的 L 值（如 2709L）。"""
    v = _spec_length_mm(part.get("spec", ""))
    return v / 1000.0 if v else None


# ---------- AI 规格翻译（特殊符号 / 专业用词 → 人话） ----------
#   用户需求（2026-10-11）：解析 BOM 规格时，利用 AI 模型的专业知识把规格串里的
#   特殊符号 / 专业缩写 / 牌号代号翻译为可读中文（如 刨花→刨花板、M11暖白→M11暖白三聚氰胺封边、
#   4*8→4×8尺板料(1220×2440)）。原则：
#   ① 复用 _call_vlm_once（纯文本，不传图）→ 与识图共用同一套 VLM 端点，零新增基础设施；
#   ② 受 use_ai 闸门控制：client 为 None（未配 base_url+model）时直接回退原文，零成本；
#   ③ **保数字**：翻译后必须原样保留尺寸数字与单位（18mm / 0.9t / 2709L / Ø50 / 4*8），
#      否则 parse_spec 算体积会丢数字 → 重量/报价崩。校验：若翻译后 parse_spec 返回 None
#      但原文能解析，说明数字被吃掉了 → 丢弃翻译、回退原文（绝不静默污染计价）；
#   ④ 进程内缓存：同一条 raw_spec 只问一次模型（缓存由引擎侧 _SPEC_TRANS_CACHE 提供，
#      保证 clear_all_caches 清到的是同一份）。
def ai_translate_spec(client, raw_spec, ctx=None, *, vlm_once=None, trans_cache=None):
    """把规格串里的特殊符号 / 专业用词翻译成可读中文。

    入参：client（OpenAI 兼容客户端，None 即跳过）；raw_spec（原始规格串）；
          ctx（可选 dict：name/material/part_no，给模型一点上下文，不参与计算）。
          vlm_once / trans_cache（阶段二注入：引擎的 _call_vlm_once 与 _SPEC_TRANS_CACHE，
          不注入时用本地空缓存兜底，行为不变）。
    返回：翻译后的规格串；任何失败 / 未配置 / 校验不通过都回退 raw_spec（非破坏性）。
    """
    cache = trans_cache if trans_cache is not None else {}
    raw = (raw_spec or "").strip()
    if not raw or client is None:
        return raw
    if raw in cache:
        return cache[raw]
    ctx_s = ""
    if isinstance(ctx, dict):
        bits = [str(ctx.get(k) or "") for k in ("name", "material", "part_no") if ctx.get(k)]
        if bits:
            ctx_s = "（上下文：部件名「%s」）" % " · ".join(bits)
    prompt = (
        "你是家具制造 BOM 规格翻译专家，精通板材/五金/封边/表面处理的中文术语与行业缩写。\n"
        "任务：把下面的规格串里的【特殊符号、专业缩写、牌号代号】翻译成可读中文，"
        "但【必须原样保留所有尺寸数字与单位符号】（例如 18mm、0.9t、2709L、Ø50、4*8、M6 都不要改），"
        "只把符号/缩写/代号翻成人话，不要换算、不要重排、不要删字。\n"
        "要求：只输出翻译后的那一串规格，不要 JSON、不要解释、不要加任何前后缀。\n"
        "示例：\n"
        "输入 18mm刨花双面/M11暖白/4*8 → "
        "输出 18mm 双面刨花板·M11暖白三聚氰胺封边·4×8尺板料(1220×2440)\n"
        "输入 Ø50*1.5 → 输出 Ø50×1.5 不锈钢管\n"
        "输入 5+5 PVB → 输出 5+5mm 夹胶玻璃(PVB 中间膜)\n"
        "%s\n"
        "待翻译规格：%s" % (ctx_s, raw)
    )
    try:
        out = vlm_once(client, [{"type": "text", "text": prompt}], 256, timeout=30)
    except Exception:
        return raw
    out = (out or "").strip().strip('"').strip("'").strip()
    # 清洗：去掉模型可能加的「规格：」「翻译：」等前缀，只留规格串
    for pfx in ("翻译：", "译文：", "规格：", "结果：", "输出："):
        if out.startswith(pfx):
            out = out[len(pfx):].strip()
    if not out or out == raw:
        cache[raw] = raw
        return raw
    # 保数字校验：翻译后不能丢尺寸数字，否则 parse_spec 算不出体积
    if parse_spec(out) is None and parse_spec(raw) is not None:
        cache[raw] = raw
        return raw
    cache[raw] = out
    return out


# ============ 输出（对外契约）============
__all__ = ["_to_num", "_dim_tokens", "parse_spec", "parse_plate_area_m2",
           "_spec_dims", "_spec_length_mm", "part_length_m", "ai_translate_spec"]

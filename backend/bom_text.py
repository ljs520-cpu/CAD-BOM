# -*- coding: utf-8 -*-
"""bom_text —— 名称/图号/订单号/工序名 归一与文本工具（leaf-ish）。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import os
import re

from backend.bom_config import (
    CONFIG,
)

from backend.bom_paths import (
    norm_path,
    resolve_result_dir,
)


def _uniq(seq):
    """保序去重（列表内元素需可哈希）。用于合并确定性抽取与 AI 补全的图纸要求，避免重复项。

    ★ 2026-10-17 去重（通用区）：正文已迁到 common.iter_utils.uniq，本函数做「薄包装」委托。"""
    from common.iter_utils import uniq
    return uniq(seq)
def _norm_name(s):
    """名称归一化：全角→半角、去空白/标点/连字符、转小写。

    用途：把 VLM 从图面（引出标注 / 明细栏 / 标题栏）读到的名称，与 BOM 行名称对齐。
    为什么不用图号：图号在部分图纸里缺失或写法不统一（无图号即外购件，见 BOM 四铁律②），
    只按图号匹配 → 图号不规范的行永远补不上。名称是图上写着的，模型读得到，更可靠。"""
    import unicodedata
    s = unicodedata.normalize("NFKC", str(s or "")).strip().lower()
    s = re.sub(r"[\s_\-－—·、,，.。:：;；/\\()（）\[\]【】<>《》\"'‘’“”]+", "", s)
    return s
def _match_objs_by_name(by_name, by_ref, name, ref):
    """按名称优先、图号兜底，找出所有应回填的 BOM 行（一对多：同名多行全补）。

    返回 (objs, 方式)。匹配顺序：
      1) 名称精确（归一化后相等，且非泛称、长度≥2）；
      2) 名称包含（双向包含，长度≥3，容错 OCR 少字/多字）；
      3) 图号兜底（名称实在对不上时，退回系统内部编号）。"""
    _n = _norm_name(name)
    if _n and len(_n) >= 2:
        _hit = list(by_name.get(_n) or [])
        if _hit:
            return _hit, "name"
        if len(_n) >= 3:                                    # 容错：模型少读/多读几个字
            for _k, _v in by_name.items():
                if len(_k) >= 3 and (_n in _k or _k in _n):
                    return list(_v), "name~"
    _hit = list(by_ref.get(str(ref or "").strip()) or [])
    if _hit:
        return _hit, "ref"
    return [], ""
def _row_qty(row):
    """用量（件）：qty → usage → quantity；取不到按 1 件（最保守 → 不开模）。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）。"""
    from business_logic.biz_process_routing import _row_qty as _impl
    return _impl(row)
def _batch_threshold(row):
    """该件的开模阈值（CONFIG["process_batch_thresholds"] 可覆盖）。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）；CONFIG 以依赖注入传入。"""
    from business_logic.biz_process_routing import _batch_threshold as _impl
    return _impl(row, CONFIG)
def _is_die_family(s):
    """是否板件族（决定「开不开模具」）。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）。"""
    from business_logic.biz_process_routing import _is_die_family as _impl
    return _impl(s)
def _safe_drawing_no(s):
    """图号 → 可安全落盘的文件名片段（去掉 Windows 非法字符与所有空白）。"""
    s = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "-", str(s or "").strip())
    s = re.sub(r"\s+", "", s).strip(" .-")
    return s[:80]
def _frame_file_names(nos):
    """按图号给帧图起名：FBSA2A24001-3.png；重名自动加 _02 后缀；没图号退回 frame_XX.png。

    ⚠️ 必须按**图框下标**一次性算完全量名字（不是只算实际出图的框）——
    空白框被跳过时下标会错位，提前算好才能保证同一个框每次叫同一个名字。"""
    _used, out = {}, []
    for i, n in enumerate(nos or []):
        n = _safe_drawing_no(n)
        if not n:
            out.append("frame_%02d.png" % i)
            continue
        if n not in _used:
            _used[n] = 1
            out.append(n + ".png")
        else:
            _used[n] += 1
            out.append("%s_%02d.png" % (n, _used[n]))
    return out
def _clean_order_text(s):
    r"""去掉 MTEXT 的 {\fFangSong|b0|i0|c134|p49;…} 格式码与 \P 换行，只留纯文字。"""
    s = re.sub(r"\{\\[^;]*;", "", str(s or ""))
    s = re.sub(r"\\[A-Za-z]+\d*", " ", s)
    return s.replace("}", " ").strip()
def drawing_order_no_path(key):
    """【2026-10-20 起仅为向后兼容保留】**订单号已不再落本地文件**。

    订单号是业务状态（决定项目名后缀 / 报价归属），按用户决策「本地状态一律建表入库」，
    已迁至 drawing_master.order_no / order_no_src / order_no_at 三列
    （见 backend.dal.biz_parse_persist.db_save_order_no / db_load_order_no）。
    本函数保留原签名与返回值（旧结果目录下的路径），只用于诊断/迁移提示，不再读写。"""
    return norm_path(os.path.join(resolve_result_dir(key), "order_no.json"))


def save_drawing_order_no(key, order_no, src=""):
    """落库订单号（空也要写，用来清掉上一次解析留下的旧值）。

    ★ 2026-10-20：原写 <结果目录>/order_no.json 本地文件 → 改为写数据库
      drawing_master 三列。落库失败只打日志并返回 False，绝不阻断解析主流程。"""
    try:
        from backend.dal.biz_parse_persist import db_save_order_no as _impl
        return bool(_impl(key, order_no, src))
    except Exception:                                    # noqa: BLE001
        return False


def load_drawing_order_no(key):
    """读订单号；库里无记录/表不可用一律返回 ""（界面上项目名后面就不追加）。"""
    try:
        from backend.dal.biz_parse_persist import db_load_order_no as _impl
        return str(_impl(key) or "").strip()
    except Exception:                                    # noqa: BLE001
        return ""
def _tb(text, pat):
    """从标题栏文本里抽第一个正则捕获组；抽不到返回 ''。"""
    if not text:
        return ""
    m = re.search(pat, text)
    return (m.group(1).strip() if m else "") or ""
_TOTAL_ASM = re.compile(r"ASS'?Y\b|ASSY|总装|装配图", re.I)
_MAT_KW = re.compile(
    r"(Q\d{2,3}[A-Z]?|SUS\d{3}|H6[258]|LY12|6061|6063|2A12|45#?|20#?|Q345|40Cr|Cr12|"
    r"铝合金|不锈钢|黄铜|紫铜|铝|钢|铁|铜|abs|pvc|尼龙|亚克力|45钢|20钢|"
    r"MDF|密度板|颗粒板|刨花板|多层实木|胶合板|OSB|欧松板|PET板|UV板)", re.I)
def _extract_material(s):
    """从文本里抽基础材质词（钢/铝/铜/塑料等）。

    ★ 2026-11-03：先用 `common.process_tag.strip_process_tags` 剥掉工艺词
      （氧化/拉丝/烤漆/镀锌...），再用 _MAT_KW 抽纯材质。
      否则 "6063 阳极氧化铝合金" 里 _MAT_KW 能命中 "铝合金"（没问题），
      但 "不锈钢 拉丝" 里工艺词不影响；反过来 "氧化拉丝" 里找不到材质词也
      不会误判。工艺标签由调用方单独用 `extract_process_tags` 抽。
    """
    if not s:
        return ""
    try:
        from common.process_tag import strip_process_tags as _strip
        s_clean = _strip(s)
    except Exception:                                    # noqa: BLE001
        s_clean = str(s)
    m = _MAT_KW.search(s_clean)
    return m.group(1) if m else ""
def _buy_family_no(no):
    """外购型材族号：FJKA24103A1 / FJKA24103B → FJKA24103（去掉尾部字母+数字变体段）。

    同一外购件（如扶手管）在多张总装图上被引用（借图），图号尾部变体不同但族号相同，
    外购成品按族号归并成**一个**采购节点，而不是每个变体冒一个。"""
    mm = re.match(r"^(.*?\d+)[A-Za-z]\d*$", str(no or "").strip())
    return mm.group(1) if mm else str(no or "").strip()
def _drop_product_body(parts, product_name):
    """去掉「产品本体」那一行，避免界面上出现两个一模一样的名字。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._drop_product_body（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _drop_product_body as _impl
    return _impl(parts, product_name)

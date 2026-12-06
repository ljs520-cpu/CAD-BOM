# -*- coding: utf-8 -*-
"""VLM 解析结果的结构化模型（Pydantic）。

**为什么有这个文件**：大模型返回的是自由 JSON，字段缺失 / 类型不对（比如 qty 回了字符串 "8"、
processes 回了 ["激光切割"] 而非 [{"name":..,"times":..}]、甚至整段被 max_tokens 截断）是常态。
我们用 pydantic 做一层「薄契约」：

  · 所有字段都 `Optional` + 默认空值，模型漏给或不给都不报错；
  · `model_config = ConfigDict(extra="allow")` —— 模型多给的字段一律保留，绝不丢（图纸里
    偶尔冒出来的 `unit` / `note` 之类不会被吞掉）；
  · 提供 `validate_*` 安全助手：校验失败**整体回退到原始 dict/list**，绝不抛异常、
    绝不让上游「静默按 0 计价」或整页丢失 —— 这是非破坏性改造的底线。

下游（`_normalize_vlm_part` / `build_tree` 等）继续当 dict 用即可，本层只做「能校验就校验、
校验不了就原样透传」。
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 common/vlm_models.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict


class VLMProcess(BaseModel):
    """单个工序：名称 + 次数。兼容模型两种写法（新：{name,times} / 旧：纯字符串列表由上层处理）。"""
    model_config = ConfigDict(extra="allow")
    name: Optional[str] = None
    times: Optional[int] = None


class VLMPurchased(BaseModel):
    """明细栏里「无部件图、整件外购」的物料（电机 / 轴承 / 标准件 / 外购板件等）。"""
    model_config = ConfigDict(extra="allow")
    part_no: Optional[str] = None
    name: Optional[str] = None
    material: Optional[str] = None
    qty: Optional[int] = None
    spec: Optional[str] = None
    parent: Optional[str] = None
    # ★ 2026-10-29 数夫分类编号 SortCode：图纸明细栏真有「分类编号/类别代号」列才填，
    #   没有就留空（后端取号时再兜底判，绝不让模型猜编码）。
    sort_code: Optional[str] = None


class VLMAssembly(BaseModel):
    """直接挂在产品下的子部件（有自己部件图 / 子阶 = 本厂自制）。"""
    model_config = ConfigDict(extra="allow")
    name: Optional[str] = None
    part_no: Optional[str] = None
    qty: Optional[int] = None


class VLMPart(BaseModel):
    """一张部件图解析出的一个部件。"""
    model_config = ConfigDict(extra="allow")
    part_no: Optional[str] = None
    parent: Optional[str] = None
    name: Optional[str] = None
    spec: Optional[str] = None
    material: Optional[str] = None
    qty: Optional[int] = None
    unit: Optional[str] = None
    make_type: Optional[str] = None
    # ★ 2026-10-29 数夫分类编号 SortCode（图纸「分类编号/类别代号」列原样，没有留空）
    sort_code: Optional[str] = None
    features: List[str] = []
    processes: List[VLMProcess] = []


class VLMAssemblyData(BaseModel):
    """type=assembly 时的 data：总装图解析结果。"""
    model_config = ConfigDict(extra="allow")
    product: Optional[str] = None
    product_no: Optional[str] = None
    # 2026-10-22（用户反馈「订单号没抓取到 / 产品名称没抓取到」）：标题栏业务字段显式入模。
    # product=标题栏「产品名称」（不是图名）；order_no=标题栏「订单号/合同号」原样。
    order_no: Optional[str] = None
    drawing_title: Optional[str] = None
    page_no: Optional[str] = None
    model: Optional[str] = None
    scale: Optional[str] = None
    rev: Optional[str] = None
    assemblies: List[VLMAssembly] = []
    purchased: List[VLMPurchased] = []
    # 2026-10-12：图纸「技术要求 / 工艺要求」框的逐条原文（模型在解析时已看过图纸，直接抽）。
    # 交由 _ai_supplement_bom 的「强制必跑」图纸要求→AI 过滤补全分支做复核/补全。
    tech_requirements: List[str] = []
    process_requirements: List[str] = []


class VLMPartData(BaseModel):
    """type=part 时的 data：单部件图解析结果（推荐带包壳，也接受纯数组）。"""
    model_config = ConfigDict(extra="allow")
    drawing_title: Optional[str] = None
    page_no: Optional[str] = None
    order_no: Optional[str] = None
    parts: List[VLMPart] = []
    tech_requirements: List[str] = []
    process_requirements: List[str] = []


class VLMPageResult(BaseModel):
    """单页 / 批量解析里每个元素的标准壳：{type, evidence, data}。"""
    model_config = ConfigDict(extra="allow")
    type: Optional[str] = "other"
    evidence: Optional[str] = None
    data: Any = None


# ============================ 安全校验助手 ============================
def _safe_validate(model, obj):
    """校验 obj 为 model；任何失败都回退 obj 本身（绝不抛、绝不丢字段）。"""
    try:
        return model.model_validate(obj).model_dump()
    except Exception:
        return obj


def validate_assembly_data(obj):
    """总装图 data：能校验就返回规范化 dict，否则原样返回。"""
    return _safe_validate(VLMAssemblyData, obj)


def validate_part_data(obj):
    """部件图 data（带包壳形态）。"""
    return _safe_validate(VLMPartData, obj)


def validate_part_list(obj):
    """vlm_parse_part 的返回（纯数组）：逐元素校验，单个失败就保留原 dict。"""
    if not isinstance(obj, list):
        return obj
    out = []
    for el in obj:
        try:
            out.append(VLMPart.model_validate(el).model_dump())
        except Exception:
            out.append(el)
    return out


_TYPE_ALIAS = {
    "assembly": "assembly", "assy": "assembly", "装配图": "assembly",
    "总装图": "assembly", "总成图": "assembly", "装配": "assembly",
    "part": "part", "部件图": "part", "单件图": "part", "部件": "part", "\u96f6\u4ef6图": "part", "\u96f6\u4ef6": "part",
    "other": "other", "封面": "other", "说明页": "other", "目录": "other",
}


def validate_page_result(obj):
    """单页 / 批量里每个元素：校验外壳，并按 type 顺手规范化内层 data。

    2026-11-19：type 归一 —— 模型漂移成 "Assembly"/"总装图" 时旧代码原样放过，
    调用方只认小写三值 → 整页明细按 ("other", None) 丢弃且无告警。这里统一映射。
    """
    if not isinstance(obj, dict):
        return obj
    d = _safe_validate(VLMPageResult, obj)
    if isinstance(d, dict):
        t = _TYPE_ALIAS.get(str(d.get("type") or "other").strip().lower(), "other")
        d["type"] = t
        data = d.get("data")
        if t == "assembly" and isinstance(data, dict):
            d["data"] = validate_assembly_data(data)
        elif t == "part" and isinstance(data, list):
            d["data"] = validate_part_list(data)
        elif t == "part" and isinstance(data, dict):
            d["data"] = validate_part_data(data)
    return d


__all__ = [
    "VLMProcess", "VLMPurchased", "VLMAssembly", "VLMPart",
    "VLMAssemblyData", "VLMPartData", "VLMPageResult",
    "validate_assembly_data", "validate_part_data", "validate_part_list",
    "validate_page_result",
]

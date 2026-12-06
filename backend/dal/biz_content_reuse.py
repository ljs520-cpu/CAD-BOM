# -*- coding: utf-8 -*-
"""biz_content_reuse —— 内容哈希去重 / 同内容图纸结果复用（② 后端区 · dal）。

阶段二（2026-10-15 · 3.K-α）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感 ——
· backend/web_api.py 经引擎模块 m 调用 register_content_digest / find_same_content / clone_parse_result；
· 引擎 3.J 门面 _j_bset() 按名引用 file_digest / find_same_content（喂 frontend/biz_frame_render）。
本模块**不再**向引擎做属性转发（阶段一 __getattr__ 转发壳已下线），故不会重复加载引擎副本。

背景（原引擎注释原意逐字保留）
------------------------------
同一个 DWG 复制改名后重新识图，VLM 输出随机会让 tech_requirements / processes / material / qty
等字段每次不同（实测 47/12/16/3 行差异）→ 同内容不同金额。这是模型随机性，改文件名无罪，
唯一解法是**不让它重跑**：按内容 SHA1 命中已有结果 → 整份复制，逐字段一致。

业务逻辑链（四段）
------------------
[输入]     文件字节 → SHA1（file_digest）→ 按 digest 查表（db_lookup_content_digest）
[业务规则] 索引落库（drawing_content_index 表，2026-10-20 起替代本地 _content_index.json）；
           登记前 digest/key 必须非空（register_content_digest）；
           命中后必须回验源仍在且非空（find_same_content「宁可重跑也别给空结果」）
[核心计算] 乐观登记 → 回验源仍在且非空（find_same_content「宁可重跑也别给空结果」）
[输出]     整份复制源结果到新文件名（clone_parse_result：落库 + 订单号随迁）

依赖注入（引擎侧 _cr_bset() 门面传入，避免按中文名 import 引擎得到第二份副本）
----------------------------------------------------------------------------
· engine ：引擎「依赖门面」（types.SimpleNamespace），提供本模块仍留引擎的部件：
            CONFIG / norm_path / db_load_parse / db_save_parse /
            load_drawing_order_no / save_drawing_order_no。
  惰性兜底 `_engine()`（同其余 biz 模块）仅用于诊断脚本 / 独立运行。

单一事实来源
------------
· 内容→结果键索引只有一份：drawing_content_index 表（本模块只做读写封装）。

源函数映射（迁移前 backend/engine_bom.py 行号）
------------------------------------------
file_digest · register_content_digest · find_same_content · clone_parse_result

> 持久化正文（db_load_parse / db_save_parse 等）在 backend/dal/biz_parse_persist，本模块经门面调用；
> 2026-10-15 取消本地双读后，回验与落库一律走企业库（本地 parse.json 已停写停读）。
"""

import copy
import hashlib
import datetime as dt

# --- 依赖注入（2026-10-15）：引擎「依赖门面」由引擎侧入口注入，避免顶层 import 引擎生成第二份副本 ---
m = None


def _engine():
    """取引擎依赖门面：优先用注入的，未注入则惰性加载一次（兜底，零行为变更）。"""
    global m
    if m is None:
        from backend import engine_bom as _fallback
        m = _fallback
    return m


__all__ = ["file_digest", "register_content_digest", "find_same_content",
           "clone_parse_result"]


# ============ 1 输入（文件指纹）============


def file_digest(path, block=1 << 20):
    """文件内容的 SHA1（只看字节，与文件名 / 修改时间无关）。失败返回 ''。"""
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            while True:
                b = f.read(block)
                if not b:
                    break
                h.update(b)
        return h.hexdigest()
    except Exception:
        return ""

# ============ 2 业务规则（登记约束）============

def register_content_digest(digest, key, n_parts=0):
    """解析完成后登记「内容 → 结果键」，供同名不同名的副本后续复用。返回 True/False。

    ★ 2026-10-20：原写本地 _content_index.json（业务状态）→ 改为写
      drawing_content_index 表（upsert）。"""
    if not (digest and key):
        return False
    try:
        from backend.dal.biz_parse_persist import db_register_content_digest as _impl
        return bool(_impl(digest, key, n_parts))
    except Exception as _e:                                   # noqa: BLE001
        print("[内容索引] 登记失败（%s: %s）" % (type(_e).__name__, _e))
        return False

# ============ 3 核心计算（乐观登记 → 回验源非空）============

def find_same_content(digest, exclude_key=None):
    """查同内容且**确实已有完整结果**的图纸 → (src_key, payload)；否则 None。

    ⚠ 必须回验源还在且非空：库是唯一事实来源，源被删后新文件不能复用空气
      （宁可重跑也别给出空结果）。

    2026-10-20：索引来源由本地 _content_index.json 改为 drawing_content_index 表
    （db_lookup_content_digest）；回验仍走企业库 db_load_parse。"""
    if not digest:
        return None
    try:
        from backend.dal.biz_parse_persist import db_lookup_content_digest as _impl
        k = str(_impl(digest) or "")
    except Exception:
        return None
    if not k or (exclude_key and k == exclude_key):
        return None
    try:
        payload = _engine().db_load_parse(k)
    except Exception:
        return None
    if not payload or not (payload.get("parts") or []):
        return None
    return k, payload

# ============ 4 输出（整份复制落盘 + 落库）============

def clone_parse_result(src_payload, dst_key, dst_path="", src_key="", log=None):
    """把同内容图纸的解析结果整份复制到新文件名下 —— **不调模型**，逐字段一致。

    与源唯一的差异：pdf_name / product_name / product_no-source 身份类字段换成新文件名，
    pdf_path 换成新路径；内容数据（parts / assemblies / 金额相关字段）一个字节都不动。
    返回 (ok, n_parts, n_asms)。
    """
    if not src_payload or not dst_key:
        return (False, 0, 0)
    # ★ 数据源口径：库中为准（2026-10-14 实测踩坑 + 2026-10-15 取消双读）
    #   库里 node_type 已语义化（原材料 / 工序件 / 标准件）且 level 正确；本地
    #   parse.json 是入库前的原始版且已停写。src_payload 来自 find_same_content
    #   的 db_load_parse 回验结果，直接深拷贝即与源逐字段一致。
    payload = copy.deepcopy(src_payload)
    for _f in ("pdf_name", "product_name"):
        payload[_f] = str(dst_key)
    payload["pdf_path"] = str(dst_path or "")
    payload["updated_at"] = dt.datetime.now().isoformat()
    parts = payload.get("parts") or []
    asms = payload.get("assemblies") or []
    try:
        _engine().db_save_parse(dst_key, pdf_path=dst_path, product_name=dst_key,
                      product_no=payload.get("product_no", ""),
                      img_dir=payload.get("img_dir", ""),
                      page_count=payload.get("page_count", 0),
                      parts=parts, assemblies=asms,
                      source=payload.get("source", "cad"),
                      requirements=payload.get("requirements") or {})
    except Exception as _e:                                   # noqa: BLE001
        if log is not None:
            log.append("\u274c 复用后落库失败：%s" % _e)
        return (False, 0, 0)
    # 订单号同内容必然相同 → 一并带过来，省得重新跑一次图纸提取
    if src_key and src_key != dst_key:
        try:
            _ono = _engine().load_drawing_order_no(src_key)
            if _ono:
                _engine().save_drawing_order_no(dst_key, _ono, src="复用于同内容图纸 " + str(src_key))
        except Exception:                                     # noqa: BLE001
            pass
    return (True, len(parts), len(asms))

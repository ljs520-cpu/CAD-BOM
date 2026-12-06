# -*- coding: utf-8 -*-
"""derive_cache —— 建树期派生结果的进程级缓存（模板展开 / 材质分层 / 分析材料派生）。

为什么加（2026-10-30 用户口径）：
  「数据都存在数据库里了，为啥每次都重新计算一遍」
  「不需要一启动就触发这些动作」

实测链路：首页一打开就调 /api/history（= /api/valuations），它会对**每张已解析图纸**
逐张跑 `_valuation_for` → `build_tree`；而 `_build_product_tree` 内部对**每个产品**
都要跑「部件结构模板展开 → 部件自制材质分层 → 分析材料派生」三段。三段都是
「给定 parts/assemblies → 确定性输出」的纯派生，但每次请求都从零重算，
控制台就刷满 [分析材料] / [数据缺口汇总] / [部件结构模板]。

本模块只缓存**派生结果**，不做别的。三条硬约束：

  ① **失效必须可靠**：派生依赖物料库（单价/密度）、部件结构模板库、费用/用量配置。
     缓存键里带上三方**世代号 + 配置指纹**，任何一方变了立即不再命中。
     物料库改写走 reset_material_db()，模板重载走 load_templates(force=True)，
     配置改动由 CONFIG 子集指纹捕捉 —— 都不需要调用方额外通知。
  ② **进出都深拷贝**：三段派生会就地改写 parts（清部件端工序、加材料行），
     缓存若直接返回同一份对象，下一个调用方的原地修改会污染缓存。
  ③ **可关闭**：环境变量 CAD_BOM_DERIVE_CACHE=0 退回每次重算（排障用）。

命中时不打印任何东西（用户要的就是别再刷屏）；未命中才由调用方按原口径打日志。
"""

import copy
import hashlib
import json
import os
import threading
from collections import OrderedDict

_LOCK = threading.RLock()
_STORE = OrderedDict()          # sig -> (parts, assemblies) 快照
_MAX = 48                       # 一份部件表几十 KB，48 份足够覆盖常见图纸集
_HITS = 0
_MISS = 0
_ENABLED = os.environ.get("CAD_BOM_DERIVE_CACHE", "1") != "0"


def enabled():
    return _ENABLED


def _fp(obj):
    """内容指纹：sort_keys 保证同内容不同插入顺序得到同键。"""
    try:
        raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:                                    # noqa: BLE001
        return hashlib.sha1(repr(obj).encode("utf-8", "replace")).hexdigest()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _cfg_fp():
    """只取影响派生的配置子集：损耗率/费率、家居拆单用量参数。

    不取整个 CONFIG —— 里面含连接对象/路径等易变值，会把缓存打成永不命中。
    """
    try:
        from backend.bom_config import CONFIG
    except Exception:                                    # noqa: BLE001
        return "c?"
    sub = {k: CONFIG.get(k) for k in ("overhead", "furnishing_usage")}
    return _fp(sub)


def epoch():
    """当前缓存世代：物料库世代 + 业务规则世代 + 配置指纹。

    ★ 2026-11-16：模板库世代（biz_part_template.template_gen）随模板功能一起下线。
      世代串少一段 → 旧缓存全部不命中一次，属预期（不会拿到含模板展开的旧结果）。
    """
    _m, _r = "m?", "r?"
    try:
        from backend.bom_master_data import mdb_gen
        _m = "m%d" % mdb_gen()
    except Exception:                                    # noqa: BLE001
        pass
    try:
        from backend.biz_rule_store import rules_gen
        _r = "r%d" % rules_gen()
    except Exception:                                    # noqa: BLE001
        pass
    return "%s|%s|%s" % (_m, _r, _cfg_fp())


def cached_derive(stage, parts, assemblies, extra, fn):
    """跑（或复用）一段派生。

    参数：
      stage      —— 派生阶段名（进键，避免不同阶段互相串）
      parts      —— 输入部件列表（只读，不会被本函数修改）
      assemblies —— 输入部件列表
      extra      —— 额外参与键的标量/小结构（如 product_name）
      fn         —— 无参可调用。返回 (parts, assemblies)，或
                    (parts, assemblies, cacheable)。**cacheable=False 时不写入缓存**：
                    派生若因依赖库读不到而降级（例如模板库连不上返回原样），
                    把这份「降级结果」缓存下来会一直错到下次世代变化为止。

    返回 (parts, assemblies, hit)。
    """
    if not _ENABLED:
        p, a = _unpack(fn())
        return p, a, False
    sig = hashlib.sha1(("%s|%s|%s|%s|%s" % (
        stage, epoch(), _fp(parts), _fp(assemblies or []),
        _fp(extra))).encode("utf-8")).hexdigest()
    global _HITS, _MISS
    with _LOCK:
        hit = _STORE.get(sig)
        if hit is not None:
            _HITS += 1
            _STORE.move_to_end(sig)
            return copy.deepcopy(hit[0]), copy.deepcopy(hit[1]), True
    p, a, cacheable = _unpack(fn(), want_flag=True)
    with _LOCK:
        _MISS += 1
        if cacheable:
            _STORE[sig] = (copy.deepcopy(p), copy.deepcopy(a))
            while len(_STORE) > _MAX:
                _STORE.popitem(last=False)
    return p, a, False


def _unpack(res, want_flag=False):
    if isinstance(res, tuple) and len(res) == 3:
        p, a, ok = res
    else:
        p, a = res
        ok = True
    return (p, a, ok) if want_flag else (p, a)


def stats():
    with _LOCK:
        return {"enabled": _ENABLED, "hits": _HITS, "miss": _MISS,
                "size": len(_STORE), "max": _MAX, "epoch": epoch()}


def clear():
    with _LOCK:
        _STORE.clear()

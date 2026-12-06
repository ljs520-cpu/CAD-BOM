# -*- coding: utf-8 -*-
"""cache_registry —— 统一进程内缓存门面（P0 地基）。

背景
----
现有 43 处模块级 dict 缓存各自管理生命周期：多数无 TTL、无容量上限、无主动失效
口径，陈旧结果与残留页风险分散在各业务模块。本模块提供一个命名空间化的统一门面：

  · 按命名空间（namespace）隔离，键不串味；
  · LRU 容量上限，超量淘汰最久未读；
  · 可选 TTL（秒），读取时惰性过期淘汰；
  · 显式失效：按键删 / 按命名空间清空 / 全清；
  · 运行期统计：条目数、命中、未命中、淘汰数；
  · 线程安全（VLM 批间线程池并发读写）。

边界说明
--------
· 本门面只管**进程内**派生/索引/匹配缓存；跨进程的 record 结果缓存仍走
  :mod:`business_logic.biz_cache`（Redis 优先 + 内存降级，已落地本地持久化）。
· 迁移顺序：新缓存一律先注册到本门面；存量模块 dict 分批迁入，迁一处登记一处，
  不在本批次强行替换全部 43 处。

存量缓存分级（2026-11-13 盘点，决定哪些能迁、哪些先保留）
---------------------------------------------------------
A. 快照 / 版本型 —— **保留 dict**，不进 LRU 门面：
   全量主数据平刷、外部持有同一 dict 引用原地 clear+update，或带 ts/gen 版本戳；
   门面暂无「全量快照 + 原地刷新」语义，强行迁会破坏注入约定。
     · biz_usage_calc._WASTE_CACHE（全量损耗率平刷，store 注入持引用）
     · biz_unit._ALIAS_CACHE / biz_part_type._PRICED_CACHE /
       biz_gap_detect._ERP_GOODS_CACHE / biz_erp_autocode._SORT_INDEX_CACHE
       （单对象快照 + ts/gen 版本）
     · biz_gap_detect._KEY_INDEX / _MATCH_CACHE（自增 token 身份键，T0.6 已去掉
       "id(rows) 直接作缓存键"的依赖，键空间为常量级，无需 LRU）
     · biz_vlm_parse._VLM_ONLINE_CACHE（单条探活 + ts 过期）

B. 键值索引型 —— 候选迁入，需各自离线基线比对命中/淘汰行为：
     · biz_cad_recognize._DRAW_SPEC_CACHE
     · biz_erp_push._CODE_FIX_CACHE / _MATERIAL_KEY_CACHE / _GOODS_TYPE_CACHE
     · biz_frame_map._FRAME_PRODUCT_CACHE / _FRAME_NO_CACHE / _ORDER_NO_CACHE
     · biz_part_name_match._CACHE / biz_part_template._CACHE / biz_skill_files._CACHE

C. 被测试按 dict 直接 mock/clear —— 迁移必须先同步改测试与引擎按名导入契约：
     · biz_vlm_parse._VLM_CACHE / _VLM_IMG_CACHE（VP._VLM_CACHE.clear()、
       mp.setattr(..., "_VLM_CACHE", {})）
     · freecad._MEASURE_CACHE / _FC_CMD_CACHE
     · biz_skill_files._CACHE（monkeypatch.setattr(SKF, "_CACHE", {})）

· 纯 stdlib，不引入第三方依赖。
"""
from __future__ import annotations

import time
import threading
from collections import OrderedDict

__all__ = ["registry", "CacheRegistry", "register_meta", "describe"]

#: 命名空间元信息（谁在用、属于哪一级、TTL/容量、失效触发、是否跨进程）。
#: 与真实缓存实现解耦：record 走 Redis、VLM 走模块 dict、模块字典走各自 dict，
#: 这里只做**可审计登记**（方案 1.5 的统一口径表），不接管它们的读写路径 ——
#: 避免"登记即改行为"带来的命中率回归风险。
_NS_META: "dict[str, dict]" = {}
_META_LOCK = threading.RLock()


def register_meta(namespace: str, *, layer: str, owner: str,
                  ttl: "float | None" = None, max_size: "int | None" = None,
                  invalidate_on=(),
                  cross_process: bool = False,
                  implementation: str = "",
                  note: str = "") -> dict:
    """登记一个缓存命名空间的元信息（幂等，重复调用以后一次为准）。

    layer：record / hash / vlm / ai / module（对应方案 1.5 的五级缓存）。
    """
    meta = {
        "namespace": namespace,
        "layer": layer,
        "owner": owner,
        "ttl": ttl,
        "max_size": max_size,
        "invalidate_on": tuple(invalidate_on),
        "cross_process": bool(cross_process),
        "implementation": implementation,
        "note": note,
    }
    with _META_LOCK:
        _NS_META[namespace] = meta
    return meta


def describe() -> "dict[str, dict]":
    """返回全部已登记的命名空间元信息（按 namespace 排序），供评审与运维查看。"""
    with _META_LOCK:
        return {k: dict(_NS_META[k]) for k in sorted(_NS_META)}


class _Namespace:
    """单个命名空间的缓存：LRU + 可选 TTL。"""

    def __init__(self, name: str, max_size: int, ttl: "float | None"):
        self.name = name
        self.max_size = max_size
        self.ttl = ttl
        self._entries: "OrderedDict[str, tuple[float, object]]" = OrderedDict()
        self.lock = threading.RLock()
        self.hits = 0
        self.misses = 0
        self.evicted = 0

    def _expired(self, ts: float, ttl: "float | None") -> bool:
        if ttl is None:
            return False
        return (time.time() - ts) > ttl

    def get(self, key: str, ttl: "float | None" = None):
        with self.lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            ts, payload = entry
            eff_ttl = self.ttl if ttl is None else ttl
            if self._expired(ts, eff_ttl):
                self._entries.pop(key, None)
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return payload

    def set(self, key: str, payload, ttl: "float | None" = None) -> None:
        with self.lock:
            self._entries[key] = (time.time(), payload)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_size:
                self._entries.popitem(last=False)
                self.evicted += 1

    def delete(self, key: str) -> bool:
        with self.lock:
            existed = self._entries.pop(key, None) is not None
            return existed

    def clear(self) -> int:
        with self.lock:
            n = len(self._entries)
            self._entries.clear()
            return n

    def stats(self) -> dict:
        with self.lock:
            return {
                "entries": len(self._entries),
                "max_size": self.max_size,
                "ttl": self.ttl,
                "hits": self.hits,
                "misses": self.misses,
                "evicted": self.evicted,
            }


class CacheRegistry:
    """命名空间缓存注册表。"""

    def __init__(self):
        self._ns: dict[str, _Namespace] = {}
        self._global_lock = threading.RLock()

    def register(self, namespace: str, max_size: int = 256,
                 ttl: "float | None" = None) -> _Namespace:
        """登记一个命名空间；重复登记返回既有实例（参数以首次登记为准）。"""
        with self._global_lock:
            ns = self._ns.get(namespace)
            if ns is None:
                ns = _Namespace(namespace, max_size=max_size, ttl=ttl)
                self._ns[namespace] = ns
            return ns

    def get(self, namespace: str, key: str, ttl: "float | None" = None):
        return self.register(namespace).get(key, ttl=ttl)

    def set(self, namespace: str, key: str, payload, ttl: "float | None" = None) -> None:
        self.register(namespace).set(key, payload, ttl=ttl)

    def delete(self, namespace: str, key: str) -> bool:
        ns = self._ns.get(namespace)
        return ns.delete(key) if ns else False

    def clear(self, namespace: "str | None" = None) -> int:
        """清空某命名空间；namespace 为 None 时清空全部。返回清除条目数。"""
        if namespace is not None:
            ns = self._ns.get(namespace)
            return ns.clear() if ns else 0
        total = 0
        for ns in self._ns.values():
            total += ns.clear()
        return total

    def stats(self) -> dict:
        with self._global_lock:
            return {name: ns.stats() for name, ns in self._ns.items()}


#: 进程级唯一注册表（各业务模块从这里取命名空间）
registry = CacheRegistry()

# --------------------------------------------------------------------------------
# 存量模块字典缓存登记（方案 1.5 第 5 行：模块字典缓存纳入统一登记）
#   只登记元信息，不接管读写 —— 这些缓存分布在 8 个业务模块里，且多数键是
#   「图纸号 / 物料键 / 货物编码」这类**基数天然有界**的编码集合，盲目加 LRU
#   淘汰只会造成重复查库（性能回退），不产生数据错误。故本批次只做可审计登记。
# --------------------------------------------------------------------------------
# (namespace, owner, ttl, max_size, invalidate_on, note)
_MODULE_CACHES = (
    # —— 全量快照 / 版本型（单一对象，随主数据重置换代）——
    ("waste_rate_snapshot", "business_logic.biz_usage_calc", None, None,
     ("reset_waste_db()", "主数据损耗率同步"), "全量 {材质键: 损耗率}，原地 clear+update"),
    ("unit_alias_snapshot", "business_logic.biz_unit", None, None,
     ("reset_unit_db()", "单位主数据同步"), "别名/编码/换算三张映射的合并快照"),
    ("priced_type_snapshot", "business_logic.biz_part_type", None, None,
     ("reset_material_db()", "物料库换代 gen 变化"), "带 gen 版本戳，gen 变即重算"),
    ("erp_goods_snapshot", "business_logic.biz_gap_detect", None, None,
     ("ERP 货物主数据 stamp 变化",), "codes/names 双索引快照"),
    ("sort_index_snapshot", "business_logic.biz_erp_autocode", 600, None,
     ("10min TTL / 分类主数据同步",), "分类编号索引，带 ts 过期"),
    ("gap_rows_index", "business_logic.biz_gap_detect", None, 64,
     ("物料库换代（token 变更）",), "token 身份 + 限量淘汰，供前缀二分"),
    ("gap_match_result", "business_logic.biz_gap_detect", None, 64,
     ("物料库换代（token 变更）",), "token 身份 + 限量淘汰，外购件匹配结果"),
    # —— 键值索引型（键为业务编码，基数有界）——
    ("draw_spec", "business_logic.biz_cad_recognize", None, None,
     ("clear_all_caches()", "图纸规格主数据重载"), "键=图号，基数=图纸数，无上限但天然有界"),
    ("erp_code_fix", "business_logic.biz_erp_push", None, None,
     ("ERP 货物主数据同步",), "键=去前缀候选编码，值为实际存在编码"),
    ("erp_material_key", "business_logic.biz_erp_push", None, None,
     ("ERP 材质主数据同步",), "键=材质键，值为 material_code"),
    ("erp_goods_type", "business_logic.biz_erp_push", None, None,
     ("ERP 货物类型同步",), "键=货物编码，值为类型名（None=查过不存在）"),
    ("frame_product", "business_logic.biz_frame_map", None, None,
     ("图纸目录变更 / 进程重启",), "键=帧签名，值为产品名"),
    ("frame_no", "business_logic.biz_frame_map", None, None,
     ("图纸目录变更 / 进程重启",), "键=帧签名，值为图号"),
    ("order_no", "business_logic.biz_frame_map", None, None,
     ("订单主数据变更 / 进程重启",), "键=图纸键，值为订单号"),
    # 2026-11-16：part_name_template（biz_part_template）/ ai_part_name_match*
    # （biz_part_name_match）两条登记随模板功能一起移出登记表。
    ("skill_files", "business_logic.biz_skill_files", None, None,
     ("技能文件重载 / 自愈",), "技能清单内存镜像"),
)

for _ns, _owner, _ttl, _cap, _inv, _note in _MODULE_CACHES:
    register_meta(_ns, layer="module", owner=_owner, ttl=_ttl, max_size=_cap,
                  invalidate_on=_inv, cross_process=False,
                  implementation="模块级 dict（读写路径未改造）", note=_note)

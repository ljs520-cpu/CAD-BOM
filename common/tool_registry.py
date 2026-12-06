# -*- coding: utf-8 -*-
"""tool_registry —— 统一工具注册表（P1 T1.1）。

方案 2.1 的现状问题：几何解析、VLM、DB、物料/单位/工序查询、ERP 匹配分散在
20+ 模块里，编排代码每一处都直连具体模块函数，无法回答「系统有哪些工具、
各工具是否幂等、有没有副作用」。本模块先建立**可枚举的工具面**：

  · 每个工具登记：名称、分组、模块入口、入参 / 出参字段、是否幂等、副作用等级；
  · 调用经 ``call(name, ...)`` 懒加载解析（``importlib``），避免注册即 import
    带来的启动期循环依赖与副作用；
  · 未登记 / 入口缺失一律抛 ``BizFatal``，不再静默返回 None。

**本轮边界**：只登记与提供取用入口，**不改**任何存量编排的调用路径
（方案 2.5 要求「迁移期双轨、测试全绿后再摘壳」）。等 T1.4 路由按域拆分时，
编排再从这里取工具。
"""
from __future__ import annotations

import importlib

from common.exceptions import BizFatal

#: 副作用等级
SIDE_EFFECTS = ("none", "db_write", "file_write", "external_call")


class ToolSpec:
    """一个工具的静态描述（不持有函数引用，避免注册期 import）。"""

    __slots__ = ("name", "group", "module", "func", "description",
                 "inputs", "outputs", "idempotent", "side_effect", "owner")

    def __init__(self, name, group, module, func, description,
                 inputs=(), outputs=(), idempotent=True,
                 side_effect="none", owner=""):
        if "." not in name:
            raise ValueError(f"工具名必须是 <group>.<verb> 形式：{name!r}")
        if side_effect not in SIDE_EFFECTS:
            raise ValueError(f"未知副作用等级：{side_effect!r}")
        self.name = str(name)
        self.group = str(group)
        self.module = str(module)
        self.func = str(func)
        self.description = str(description)
        self.inputs = tuple(inputs)
        self.outputs = tuple(outputs)
        self.idempotent = bool(idempotent)
        self.side_effect = side_effect
        self.owner = str(owner)

    def as_dict(self) -> dict:
        return {
            "name": self.name, "group": self.group,
            "entry": f"{self.module}:{self.func}",
            "description": self.description,
            "inputs": list(self.inputs), "outputs": list(self.outputs),
            "idempotent": self.idempotent, "side_effect": self.side_effect,
            "owner": self.owner,
        }

    def resolve(self):
        """按需 import 并取函数；失败抛 BizFatal（不静默返回 None）。"""
        try:
            mod = importlib.import_module(self.module)
        except Exception as e:                            # noqa: BLE001
            raise BizFatal("E_FATAL_TOOL_IMPORT", stage="tool.import",
                           artifact=self.name,
                           detail=f"{self.module}: {type(e).__name__}: {e}") from e
        fn = getattr(mod, self.func, None)
        if fn is None:
            raise BizFatal("E_FATAL_TOOL_MISSING", stage="tool.resolve",
                           artifact=self.name,
                           detail=f"{self.entry} 不存在")
        return fn

    def __repr__(self):
        return f"<Tool {self.name} {self.entry} side_effect={self.side_effect}>"


class ToolRegistry:
    """注册表：登记 / 枚举 / 取用。线程安全需求低（只在启动期写），仍加锁。"""

    def __init__(self):
        import threading
        self._lock = threading.RLock()
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        with self._lock:
            if spec.name in self._tools:
                raise ValueError(f"工具重复注册：{spec.name}")
            self._tools[spec.name] = spec
        return spec

    def register_tool(self, name, module, func, description, group=None,
                      **kwargs) -> ToolSpec:
        return self.register(ToolSpec(
            name=name, group=group or name.split(".")[0], module=module,
            func=func, description=description, **kwargs))

    def get(self, name: str) -> ToolSpec:
        spec = self._tools.get(name)
        if spec is None:
            raise BizFatal("E_FATAL_TOOL_UNREGISTERED", stage="tool.get",
                           artifact=name, detail="工具未在注册表登记")
        return spec

    def names(self) -> list[str]:
        return sorted(self._tools)

    def groups(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for spec in self._tools.values():
            out.setdefault(spec.group, []).append(spec.name)
        return {g: sorted(v) for g, v in sorted(out.items())}

    def describe(self) -> dict[str, dict]:
        return {n: s.as_dict() for n, s in sorted(self._tools.items())}

    def call(self, name: str, *args, **kwargs):
        return self.get(name).resolve()(*args, **kwargs)


#: 进程级注册表
registry = ToolRegistry()

# ---------------------------------------------------------------- 存量工具登记
# 只登记本轮已核实存在的入口（模块 + 函数名均取自源码 def，未编造）。
# 后续新增工具只需在此处加一行；T1.4 之后编排统一经 registry.call 取用。
_EXISTING_TOOLS = (
    # —— 解析结果持久化 ——
    ("db.read_parse_parts", "backend.dal.biz_parse_persist", "db_read_parse_parts",
     "按图纸名读回部件明细（表不可用返回 None）", ("key",), ("parts",),
     True, "none", "backend.dal.biz_parse_persist"),
    ("db.save_parse", "backend.dal.biz_parse_persist", "db_save_parse",
     "解析结果落库唯一漏斗（覆盖写，派生材料后入库）", ("key", "parts", "source"),
     ("ok",), False, "db_write", "backend.dal.biz_parse_persist"),
    # —— VLM（外部服务）——
    ("vlm.parse_pages", "business_logic.biz_vlm_parse", "vlm_parse_pages",
     "多页图纸 VLM 解析（外部模型调用）", ("image_paths", "client", "skill_prompt"),
     ("results",), False, "external_call", "business_logic.biz_vlm_parse"),
    ("vlm.online_check", "business_logic.biz_vlm_parse", "check_vlm_online",
     "VLM 在线探测（缓存结果，短超时）", ("cfg", "timeout"), ("online",),
     True, "external_call", "business_logic.biz_vlm_parse"),
    ("vlm.build_client", "business_logic.biz_vlm_parse", "build_vlm_client",
     "按配置构建 VLM 客户端", ("cfg",), ("client",),
     True, "none", "business_logic.biz_vlm_parse"),
    # —— 几何 ——
    ("geom.analyze", "business_logic.biz_cad_recognize", "geom_analyze",
     "单页图纸几何分析（实体 / 尺寸 / 图框）", ("path", "page_index"), ("facts",),
     True, "none", "business_logic.biz_cad_recognize"),
    ("geom.gate", "business_logic.biz_geom_gate", "geom_gate",
     "几何参与计价门禁（判定该行是否按几何计价）", ("p", "parent_unit"), ("verdict",),
     True, "none", "business_logic.biz_geom_gate"),
    # —— 主数据查询 ——
    ("material.db", "backend.bom_master_data", "material_db",
     "物料库单例（进程级，换代码换代时丢弃）", (), ("mdb",),
     True, "none", "backend.bom_master_data"),
    ("unit.options", "business_logic.biz_unit", "unit_options",
     "单位候选清单（含别名与换算）", (), ("options",),
     True, "none", "business_logic.biz_unit"),
    # —— ERP 匹配 / 规则 ——
    ("erp.match_part", "business_logic.biz_erp_fill", "match_part",
     "单件 ERP 物料匹配（供缺料填补）", ("p", "idx", "link"), ("matched",),
     False, "none", "business_logic.biz_erp_fill"),
    ("rules.match_process", "business_logic.bom_rules", "match_process_rules",
     "工序规则匹配（按件类型 / 材质命中工序）", ("part",), ("processes",),
     True, "none", "business_logic.bom_rules"),
)

for _name, _mod, _fn, _desc, _in, _out, _idem, _se, _owner in _EXISTING_TOOLS:
    registry.register_tool(_name, _mod, _fn, _desc, inputs=_in, outputs=_out,
                           idempotent=_idem, side_effect=_se, owner=_owner)

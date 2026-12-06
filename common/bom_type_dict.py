# -*- coding: utf-8 -*-
"""货品类型字典（★ 唯一事实源，2026-11-06 用户口径）。

用户原话
--------
  「BOM数据表字典归类type的字典错误了
    1-产品，2-材料，3-部件，4-设备，5-工模具，6-刀具，7-板件，8-自定义，9-门板自定义」
  「部件自制图纸、自制件都是部件3」「0=项目」「改成2是材料，3是部件」「自制板件/门板归为部件3」
  「0 = 项目、1 = 产品、2 = 材料、3 = 部件（自制图纸 / 自制件 / 自制板件 / 门板都归 3）
    我加了个 10 = 工序」

落地口径
--------
  · `bom_tree.goods_type` 的**存储码**改为 0项目 / 1产品 / 2材料 / 3部件
    —— 相对 2026-11-05 旧版（0项目/1产品/2部件/3材料）就是 **2、3 互换**。
  · `0=项目` 是字典外特例，只有项目根用，保留不改。
  · 自制板件 / 自制门板一律归 **3=部件**，不自动产生 7=板件 / 9=门板自定义。
  · **10=工序**（用户 2026-11-06 追加）：工序独立行不再沿用宿主码，直接落 10。
    工序不是货品 → 准入闸 `is_procurable_material` 会因 !=2 挡住（正确）。
  · 4~9 是字典成员，供 ERP 类别库 / 人工归类 / 界面显示使用；BOM 树自动判定
    （`goods_type_of()`）只输出 0/1/2/3/10，绝不凭名字猜 7/8/9（用户红线：不猜）。
  · ERP 类别库实测还有 `A=部件分类库` / `D=外协工艺`（D 有 29 行真实数据），
    作为**遗留兼容项**保留，不能删，否则界面会显示裸代号。

⚠️ 消费方红线
--------------
  `common/material_fid.is_procurable_material()` 用 goods_type 判「能不能建
  物料主档」：只有 **2=材料** 允许。旧版是 `== 3`，改字典时不同步改它 →
  材料主档不建、材料费静默记 0（2026-11-05 踩过）。见 tests 里的回归闸。
"""
from typing import Dict, Union

# 用户口径 1-9 + 10=工序；0=项目 是本项目项目根专用码
GOODS_TYPE_LABEL: Dict[int, str] = {
    0: "项目", 1: "产品", 2: "材料", 3: "部件",
    4: "设备", 5: "工模具", 6: "刀具", 7: "板件",
    8: "自定义", 9: "门板自定义", 10: "工序",
}

# 前端/ERP 字段是字符串代号，给一份字符串键的镜像
GOODS_TYPE_LABEL_STR: Dict[str, str] = {
    str(k): v for k, v in GOODS_TYPE_LABEL.items()
}

GT_PROJECT = 0
GT_PRODUCT = 1
GT_MATERIAL = 2
GT_PART = 3
GT_PROCESS = 10

# ERP 类别库真实存在、但不在 1-9 用户字典里的遗留代号（保留显示，不可替换）
ERP_SORT_LEGACY_TYPE_LABELS = {"A": "部件分类库", "D": "外协/工艺"}

# 类别库完整显示字典 = 1-9 用户字典 + A/D 遗留项（含 10=工序 的中文，便于界面显示 BOM 类型）
# （0=项目 只属 bom_tree，goods_sort 里不存在，不放进类别库字典免得标签页统计多一类；
#   10=工序 同理也不会出现在 fgoodstype 里，但保留中文名不产生副作用）
ERP_SORT_TYPE_LABELS = {
    k: v for k, v in GOODS_TYPE_LABEL_STR.items() if k != "0"
}
ERP_SORT_TYPE_LABELS.update(ERP_SORT_LEGACY_TYPE_LABELS)


def label_of(code: Union[int, str, None]) -> str:
    """代号 → 中文名；判不了返回空串（绝不替用户猜）。"""
    if code is None or str(code).strip() == "":
        return ""
    return GOODS_TYPE_LABEL_STR.get(str(code).strip().upper(), "")


# 「这行是原材料」的显式构件类型词；只用于 goods_type 为空时兜底，
# 名字里的「金属/非金属/橡胶」是材质不是材料行，不在此列（2026-11-06 实测老数据）。
_MATERIAL_PARTTYPES = (
    "材料", "基材", "原材料", "原料", "板材", "板料", "家居饰面", "饰面",
    "封边条", "封边", "油漆", "涂料", "胶水", "木皮", "面料", "皮革",
)


def infer_goods_type(row):
    """★ 行身份 → goods_type 兜底推断（只在缺值/历史回填时用，只输出 0/1/2/3/10）。

    与 `biz_bom_sheet_export.goods_type_of()` 同口径，区别在于后者能拿到树节点的
    `category`，而 DB 行没有这一列 → 这里用 part_type 上的显式材料词近似。
    ★ 2026-11-06：工序行固定 **10=工序**，不再沿用宿主码（工序不是货品，
      准入闸会因 !=2 挡住；ERP 推送侧也单独拦一道）。

    绝不用名字猜 4~9 / 7板件 / 9门板自定义：用户口径「自制板件/门板归部件3」，
    且「程序绝不代挑、绝不猜」是项目红线。
    """
    row = row or {}
    nt = str(row.get("node_type") or "").strip().lower()
    if nt == "project":
        return GT_PROJECT
    if nt == "product":
        return GT_PRODUCT
    if nt == "process":
        return GT_PROCESS                    # ★ 2026-11-06：工序行也落 10=工序
    if nt in ("assembly", "外购成品"):
        return GT_PART
    make = str(row.get("make_type") or "").strip()
    if make in ("自制", "自制件"):
        return GT_PART                      # 用户口径：自制件 / 自制板件 / 门板 = 3 部件
    pt = str(row.get("part_type") or "").strip()
    if any(w in pt for w in _MATERIAL_PARTTYPES):
        return GT_MATERIAL
    return GT_PART                          # 外购部件/标准件/五金 = 部件（旧 2 → 新 3）


# 旧码 → 新码显式映射表（写反会静默毁掉整表，所以只留这一张表，不写 if/else）
_LEGACY_MAP = {
    0: GT_PROJECT,
    1: GT_PRODUCT,
    2: GT_PART,       # 旧 2=部件 → 新 3=部件
    3: GT_MATERIAL,   # 旧 3=材料 → 新 2=材料
}


def migrate_legacy_code(old):
    """2026-11-05 旧码 → 2026-11-06 新码（0/1 不变，2↔3 互换）。

    None / 非法值返回 None，调用方按行身份推断补全，绝不猜一个默认值。
    ⚠️ 工序行不走这里：旧码是「沿用宿主」的 1/2/3，必须按 node_type 直接置
       GT_PROCESS(10)，见 _scratch/migrate_process_gtype_20261106.py。
    """
    if old in (None, ""):
        return None
    try:
        v = int(old)
    except (TypeError, ValueError):
        return None
    return _LEGACY_MAP.get(v)


__all__ = [
    "GOODS_TYPE_LABEL", "GOODS_TYPE_LABEL_STR",
    "GT_PROJECT", "GT_PRODUCT", "GT_MATERIAL", "GT_PART", "GT_PROCESS",
    "ERP_SORT_LEGACY_TYPE_LABELS", "ERP_SORT_TYPE_LABELS",
    "label_of", "migrate_legacy_code", "infer_goods_type",
]

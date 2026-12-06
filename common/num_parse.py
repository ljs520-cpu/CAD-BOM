# -*- coding: utf-8 -*-
"""数值解析的唯一实现（2026-11-11 代码审查后统一）。

为什么要有这个文件
------------------
审查时发现全项目有 **11 个** 各自定义的 `_num()`，同名但语义不同。实测同一个输入
在三个不同模块里给出三种结果：

    '−3'     → biz_furnishing_usage: 0.0 | biz_process: −3.0 | net_dims: 0.0
    '1,808'  → 全部 0.0/None（只有 biz_part_template 的能正确得 1808.0）
    'abc'    → 0.0 或 None（取决于调用的是哪一份）

这类「同名不同义」是隐性缺陷温床：换个模块复用同一个数值，算出来的成本/用量/尺寸
就悄悄变了，而且不报错。现在按**语义命名**收口，名字本身就说明行为，不再靠记：
  · to_float(v, default)    严格：空串/非数/None → default，不认千分位
  · to_number(v, default)   宽松：认 '1,808'/'1，808'，'null'/'NULL' 当空
  · to_positive(v, default) 正数：<=0 或非数 → default（尺寸/用量专用）
  · to_finite(v, default)   有限：inf/nan → default
  · fmt_num(v, default)     人话字符串：1 位小数，取不到 → '?'
"""
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal

__all__ = ["to_float", "to_number", "to_positive", "to_finite", "fmt_num",
           "money2", "to_qty", "to_row_index", "NULL_LIKE"]


NULL_LIKE = frozenset({"", "null", "NULL", "None", "none"})

# ---------------------------------------------------------------- 金额到分
def money2(v):
    """金额统一口径：**四舍五入到分（ROUND_HALF_UP）**，返回 float。

    口径来源：business_logic/biz_cost_quote.py 2026-11-19 定的「金额禁用二进制
    float round」—— float 的 round() 是「银行家舍入 + 二进制误差」，0.125→0.12、
    2.675→2.67；而报价明细走 Decimal HALF_UP 出 0.13、2.68。同一个部件在
    「报价单」和「BOM 成本表/落库行」里就差 1 分，明细一多与财务/ERP 对不平。
    现在所有**金额落库/导出/展示**都从这里出去，不再各处自己 round(x, 2)。

    非金额（尺寸 mm、工时 h、用量、百分比）不受本函数管辖：它们的精度口径由
    各自业务决定（见 to_float / to_positive 等），别顺手套 money2。
    """
    try:
        return float(Decimal(str(v if v is not None else 0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP))
    except Exception:                                       # noqa: BLE001
        return 0.0


def to_float(v, default=None):
    """严格转 float：None / 空串 / 非数 → default。**不**解析千分位。

    用于数据库数值列（FLOAT/INT）直读：'1,808' 这种带分隔符的串本来就不该出现在
    数值列里，真出现了应当暴露而不是猜。
    """
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and not v.strip():
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def to_number(v, default=None):
    """宽松转 float：先剥掉 ',', '，' 千分位，'null'/'NULL' 当空。

    用于 Excel / 人工表格导入（'1,808' 是真实写法）。
    """
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("，", "")
    if s in NULL_LIKE:
        return default
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def to_positive(v, default=0.0):
    """转 float 并夹到正数区间：<= 0 或非数 → default。

    用于尺寸/长度/厚度这类「0 与负值都等于没维护」的列。
    """
    f = to_float(v, None)
    if f is None or f <= 0:
        return default
    return f


def to_finite(v, default=None):
    """转 float，且必须是有限值（inf / nan → default）。"""
    f = to_float(v, None)
    if f is None or not math.isfinite(f):
        return default
    return f


def fmt_num(v, default="?", digits=1):
    """数字 → 人话字符串；取不到就写 default（默认 '?'）。

    不能把「不知道」印成「0」—— 车间看 '?' 会来问，看 '0' 会直接下料。
    """
    f = to_float(v, None)
    if f is None:
        return default
    return "%g" % round(f, digits)


def to_qty(v, max_qty=9999):
    """取数量：数字/“3件”这类串取首个整数，只在 1..max_qty 内有效。

    模型回填的数量经常带单位或说明，各图路原先各写一份正则；这里统一。
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        q = int(v)
    else:
        m = re.search(r"\d+", str(v))
        if not m:
            return None
        q = int(m.group(0))
    return q if 1 <= q <= max_qty else None


def to_row_index(row):
    """从模型回填 dict 里取行号；兼容 index/idx/no/row/编号/序号。"""
    for k in ("index", "idx", "no", "row", "编号", "序号"):
        v = row.get(k) if isinstance(row, dict) else None
        if v is None or isinstance(v, (dict, list, tuple, bool)):
            continue
        m = re.search(r"\d+", str(v))
        if m:
            return int(m.group(0))
    return None


# -*- coding: utf-8 -*-
"""net_dims —— 净长 / 净宽 / 净高 的**唯一取值编排**（2026-11-07）。

用户口径（2026-11-23 最终确认）
-----------------------------
「材料不取尺寸存档，只能取物料库的尺寸；物料库得把长宽高取过来。」

净尺寸有两个来源，**优先级不能搞反**：

    ① 外购材料 / 派生材料行（物料库里的东西：板材/五金/封边/PVC/型材……）
       → 一律用 **本地物料库 material_master** 的 `length_mm/width_mm/height_mm`。
         物料库的长宽高由 ERP 主档 `erp_goods_info.fnl/fnw/fnh` 回填
         （business_logic/biz_material_dims.py），BOM 侧只读本地物料库。
         物料库查不到时**留空 (0,0,0)**，绝不退回图纸存档、宿主板件尺寸或规格串。
         原因：材料行是从宿主板件派生出来的，行上的 spec/存档尺寸就是宿主板尺寸；
         拿它当材料净尺寸会把「18mm 板材」报成「1450×280×20」的成品尺寸。

    ② 自制件 / 图纸件（方管、板件、机加工件、钣金件……）
       → 没有物料主档（ERP 里也没建档），只能**解析规格串**
         （`common/spec_lwh.lwh`，口径见该模块头；ERP 侧 92.1% 实测吻合）。

判定「是不是外购材料」用 is_material_row（任一成立）：
    · make_type 明确是「外购 / 客户提供」且不是自制；
    · tab/category 是材料且不是自制；
    · 有 ERP 品号绑定且不是自制。

★ 自制件即便在物料库能查到同名（如「方管」既是材料分类又是自制件），
  也**必须**走规格解析 —— 它的尺寸是这张图纸定的，不是采购规格定的。

用法
----
    from common.net_dims import net_dims, net_dims_with_source
    net_l, net_w, net_h = net_dims(part_dict)      # 一次一条，内部带缓存
    dims, src = net_dims_with_source(part_dict)    # 同时拿来源标记

解析落库（`_part_row`）、复核载荷、推 ERP 报文三处都只能走本模块 ——
一个输入永远一个输出，绝不会出现「库里存的」和「推给 ERP 的」不是一个数。
"""
import threading
import re

from functools import lru_cache

from common.spec_lwh import lwh as _lwh
from common.num_parse import to_positive

__all__ = [
    "net_dims", "net_dims_with_source", "erp_index", "invalidate_erp_index",
    "material_lib_index", "invalidate_material_lib_index", "is_material_row",
]


# ---------------------------------------------------------------- ERP 主档索引
# 14.7 万行的 erp_goods_info 全表建索引约 0.3~0.8s，解析一张图要跑几百次查询 →
# 必须批量一次建好复用。数据只在 ERP 同步时变，同步后调 invalidate_erp_index()。
_ERP_CACHE = {"data": None, "lock": threading.Lock()}
_ERP_BUILD_LOCK = threading.Lock()


def erp_index(force=False):
    """ERP 物料主档净尺寸索引：``{品号: (fnl, fnw, fnh)}`` + ``{名称: (…)}``。

    返回 dict，键：
        "by_code"  {fGoodsCode: (L, W, H)}
        "by_name"  {fGoodsName(去空白, 大写): (L, W, H)}   —— 只收唯一命中的名称

    读不到表（没连库 / 表还没建）返回空索引 —— 调用方全部退回规格解析，
    绝不因为「主档读不到」就阻断解析主流程。
    """
    if not force and _ERP_CACHE["data"] is not None:
        return _ERP_CACHE["data"]
    with _ERP_BUILD_LOCK:
        if not force and _ERP_CACHE["data"] is not None:
            return _ERP_CACHE["data"]
        return _build_erp_index()


def _build_erp_index():
    out = {"by_code": {}, "by_name": {}}
    try:
        from sqlalchemy import text as _t
        from common import db_common as _D
        # 只读索引：READ UNCOMMITTED，避免与 ERP 同步 UPDATE 行锁互等
        with _D.engine().execution_options(
                isolation_level="READ UNCOMMITTED").connect() as c:
            rows = c.execute(_t(
                "SELECT fGoodsCode, fGoodsName, fnl, fnw, fnh "
                "FROM erp_goods_info WHERE fActive=1"
            )).fetchall()
    except Exception as e:                                        # noqa: BLE001
        print("[提示] ERP 主档净尺寸索引读取失败（全部退回规格解析）：%s: %s"
              % (type(e).__name__, e))
        rows = []
    dup = set()
    for r in rows:
        code = str(r[0] or "").strip()
        nm = _name_key(r[1])
        try:
            dims = (float(r[2] or 0), float(r[3] or 0), float(r[4] or 0))
        except (TypeError, ValueError):
            continue
        if code:
            out["by_code"][code] = dims
        if nm:
            if nm in out["by_name"]:
                dup.add(nm)         # 同名多号 → 无法定位，名称索引里剔除
            else:
                out["by_name"][nm] = dims
    for nm in dup:
        out["by_name"].pop(nm, None)
    out["n_rows"] = len(rows)
    with _ERP_CACHE["lock"]:
        _ERP_CACHE["data"] = out
    return out


def invalidate_erp_index():
    """ERP 物料主档同步后调一次，下次 net_dims 会重新建索引。"""
    with _ERP_CACHE["lock"]:
        _ERP_CACHE["data"] = None


# ------------------------------------------------------------ 本地物料库索引
# 用户口径「只能取物料库尺寸」：BOM 材料行不再直读 erp_goods_info，而是读
# material_master 的 length_mm/width_mm/height_mm；物料库由 ERP 回填。
_LIB_CACHE = {"data": None, "lock": threading.Lock()}
_LIB_BUILD_LOCK = threading.Lock()
# 复用 MaterialDB 内存行时的世代缓存（gen 变才重拼，避免每次遍历 12.3 万 dict）
_LIB_ROWS_CACHE = {"gen": None, "rows": None}


def _rows_from_material_db():
    """从 backend.bom_master_data 的内存物料库拼「净尺寸索引取数行」。

    返回同序元组 (material_code, erp_goods_code, match_key, name, length_mm,
    width_mm, height_mm)；不可用时返回 None，调用方回退原全表 SQL。

    ★ 2026-11-25（用户口径「物料库应该有对应的索引和唯一值的匹配，不应该这么慢」）：
      12.3 万行 × 7 列全表读实测 1.1~1.5s，而 MaterialDB 已经把所有列都装进内存。
      这里直接取它的 rows 拼同序元组，只在首次/世代变化时拼一次（~0.3s），
      之后零 SQL。erp_goods_code MaterialDB 不取 → 填空串；实测
      「只有 erp_goods_code 无 material_code」的行 = 0（829 行两列都空、走名称匹配），
      所以不会丢编码维度。未装载/异常一律回退 SQL，零行为变化。
    """
    try:
        from backend.bom_master_data import material_db, mdb_gen
    except Exception:                                            # noqa: BLE001
        return None
    try:
        _g = mdb_gen()
        _c = _LIB_ROWS_CACHE
        if _c["gen"] == _g and _c["rows"] is not None:
            return _c["rows"]
        db = material_db()
        rows = [(v.get("material_code") or "", "", str(k), v.get("name") or "",
                 v.get("length_mm"), v.get("width_mm"), v.get("height_mm"))
                for k, v in db.rows.items()]
        _c["gen"] = _g
        _c["rows"] = rows
        return rows
    except Exception:                                            # noqa: BLE001
        return None


def material_lib_index(force=False):
    """本地物料库 material_master 净尺寸索引。

    只收**至少一个维度 > 0** 的行（全 0 等于没维护，不能拿 0 去顶尺寸）。
    键与 erp_index 一致：
        "by_code"  {material_code / erp_goods_code: (L, W, H)}
        "by_name"  {name / match_key（去空白大写）: (L, W, H)}  —— 只收唯一命中

    ★ 2026-11-23 性能修复：物料库 12.3 万行，旧实现缓存为空时所有并发请求各自
    全表 SELECT + 建索引（实测 5+ 线程同时命中，BOM 树接口被拖到 20s 以上）。
    现加 single-flight 锁：首个线程建一次，其余等完成后直接复用。
    """
    if not force and _LIB_CACHE["data"] is not None:
        return _LIB_CACHE["data"]
    with _LIB_BUILD_LOCK:
        if not force and _LIB_CACHE["data"] is not None:
            return _LIB_CACHE["data"]
        return _build_material_lib_index()


def _build_material_lib_index():
    out = {"by_code": {}, "by_name": {}}
    # ★ 2026-11-25：优先复用物料库内存单例（零 SQL）；没有才回退全表读。
    rows = _rows_from_material_db()
    if rows is None:
        try:
            from sqlalchemy import text as _t
            from common import db_common as _D
            # 只读索引：READ UNCOMMITTED，避免与 ERP 同步 UPDATE 行锁互等
            with _D.engine().execution_options(
                    isolation_level="READ UNCOMMITTED").connect() as c:
                # 老库可能还没有这三列；缺列时直接按空索引处理，由回填函数补列。
                rows = c.execute(_t(
                    "SELECT material_code, erp_goods_code, match_key, name, "
                    "length_mm, width_mm, height_mm FROM material_master"
                )).fetchall()
        except Exception as e:                                    # noqa: BLE001
            print("[提示] 本地物料库净尺寸索引读取失败（材料净尺寸按缺口处理）：%s: %s"
                  % (type(e).__name__, e))
            rows = []

    dup = set()
    for r in rows:
        try:
            dims = (float(r[4] or 0), float(r[5] or 0), float(r[6] or 0))
        except (TypeError, ValueError):
            continue
        if not any(_num(v) for v in dims):
            continue
        code_keys = [str(r[0] or "").strip(), str(r[1] or "").strip()]
        name_keys = [_name_key(r[3]), _name_key(r[2])]
        for code in code_keys:
            if code and code not in ("点击选择", "待补"):
                out["by_code"][code] = dims
        for nm in name_keys:
            if not nm:
                continue
            if nm in out["by_name"]:
                prev = out["by_name"][nm]
                if prev != dims:
                    dup.add(nm)     # 同名多条且尺寸冲突 → 不能猜，剔除
            else:
                out["by_name"][nm] = dims
    for nm in dup:
        out["by_name"].pop(nm, None)
    out["n_rows"] = len(rows)
    with _LIB_CACHE["lock"]:
        _LIB_CACHE["data"] = out
    return out


def invalidate_material_lib_index():
    """物料库尺寸回填/编辑后调一次，下次 net_dims 会重新建索引。"""
    with _LIB_CACHE["lock"]:
        _LIB_CACHE["data"] = None


@lru_cache(maxsize=131072)
def _name_key(v):
    """名称归一：去所有空白 + 大写（`PVC 红樱桃（647_9)` 与 `PVC红樱桃(647_9)` 视为同名）。

    ★ 2026-11-27 性能：建物料库索引时对 12.3 万行 ×2 次调用（实测 18.4 万次 0.38s），
      16 万次的内建索引被逐行重复计算；改缓存后同键只算一次。
    """
    s = "".join(str(v or "").split())
    return s.upper()


# 尺寸列：<= 0 与非数都等价于「没维护」→ 统一用 to_positive（2026-11-11 收口到
# common/num_parse；本函数此前有一份本地复刻，与 biz_furnishing_usage 的同名函数
# 对 '-3' 分别给出 0.0 与 -3.0，语义漂移已消除）
_num = to_positive


# ---------------------------------------------------------------- 材料行判定
# 身份「不是自制」才可能走物料库。make_type 取值口径见 common/biz 约定：自制 / 外购 / 客户提供。
_SELF_MADE = ("自制", "自产", "自制件", "派工", "自加工")


def is_material_row(row):
    """行是不是「外购材料」（物料库里的东西，净尺寸信物料库）。

    判据（任一成立即可，都不成立返回 False → 走规格解析）：

        · make_type 明确是「外购 / 客户提供」（且不是自制）；
        · 身份 tab/category 是材料 **且** make_type 不是自制；
        · 有 ERP 品号绑定（erp_material_code / erp_goods_code 非空）且不是自制。

    ★ 自制件即便在物料库能查到同名（如「方管」既是材料分类又是自制件），
      也**必须**走规格解析 —— 它的尺寸是这张图纸定的，不是采购规格定的。
      `120×250×4t×3977L` 的承重柱要是取物料库的 2440×1220×3，报价直接错。
    """
    row = row if isinstance(row, dict) else {}
    mt = str(row.get("make_type") or "").strip()
    if mt in _SELF_MADE:
        return False
    if mt in ("外购", "客户提供", "外购件", "客户提供件"):
        return True
    tab = str(row.get("tab") or "").strip()
    cat = str(row.get("category") or "").strip()
    if tab == "material" or cat == "材料":
        return True
    if str(row.get("erp_material_code") or row.get("erp_goods_code") or "").strip():
        return True
    return False


def is_material_node(n):
    """BOM 节点/行是不是「材料行」（采购件）。

    与 `is_material_row` 的分工：那个判「净尺寸该信物料库还是信图纸」，
    会把外购组件也算成材料；这里只判「这行在 BOM 里是不是材料叶子」。
    用处：材料没有本阶加工制程（只有部件/产品才有），派生、建树、保存都要认这一条。
    """
    if not isinstance(n, dict):
        return False
    return (str(n.get("type") or "").strip() == "material"
            or str(n.get("category") or "").strip() == "材料"
            or bool(n.get("_selfmat")))


def _clean_dims(dims):
    if not dims:
        return None
    out = tuple(_num(v) for v in dims)
    return out if any(out) else None


def _from_erp(row, batch=None):
    """从 ERP 主档取净尺寸；取不到（或全 0）返回 None。"""
    idx = batch if isinstance(batch, dict) and "by_code" in batch else erp_index()
    code = str(row.get("erp_material_code") or row.get("erp_goods_code")
               or row.get("erp_code") or "").strip()
    dims = idx["by_code"].get(code) if code else None
    if dims is None:
        nm = _name_key(row.get("name"))
        dims = idx["by_name"].get(nm) if nm else None
    return _clean_dims(dims)


def _from_material_lib(row):
    """从本地物料库材料行取净尺寸；取不到（或全 0）返回 None。

    查找顺序：编码（ERP品号/物料库编码）→ 名称/材质/匹配键。
    绝不读 spec / spec_note —— 材料行的 spec 是宿主板件尺寸，属于「尺寸存档」，
    正是用户明确要求排除的来源。
    """
    idx = material_lib_index()
    for key in ("erp_material_code", "erp_goods_code", "erp_code", "material_code"):
        code = str(row.get(key) or "").strip()
        if code and code in idx["by_code"]:
            dims = _clean_dims(idx["by_code"][code])
            if dims:
                return dims
    for key in ("material", "name", "match_key"):
        nm = _name_key(row.get(key))
        if nm and nm in idx["by_name"]:
            dims = _clean_dims(idx["by_name"][nm])
            if dims:
                return dims
    return None


# ---------------------------------------------------------------- 主入口
# ---------------------------------------------------------------- CAD 下料长度
# ★ 2026-11-28（BTT1174 根因）：明细表「成品用料」列 = 下料长度（1581 / 336+3 /
#   2022 / 935+10…），旧解析把它当 material/material_code，行上 spec 只有截面
#   （Ø45x1.0 / 20x40x1.0），于是净长恒为 0。这里把「下料长度 + 截面」合成
#   ERP 三槽：L=下料长度，W=截面第一维，H=壁厚/板厚（第二截面维按 spec_lwh 口径丢）。
_CUT_EXPR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)(?:\s*\+\s*(\d+(?:\.\d+)?))?\s*$")
_STRUCT_NAME_RE = re.compile(r"管|鐵|铁|片|板|條|条|柱|桿|杆|線|线|框|架|窗|門|门|扁")
_ROUND_PART_RE = re.compile(r"鐵片|铁片|圓片|圆片|華司|华司|法蘭|法兰|片|板")
_SECTION3_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)(.*)$",
    re.I)


def _cut_expr_value(v):
    m = _CUT_EXPR_RE.match(str(v or ""))
    if not m:
        return 0.0
    try:
        return round(float(m.group(1)) +
                     (float(m.group(2)) if m.group(2) else 0.0), 3)
    except (TypeError, ValueError):
        return 0.0


def _cut_length_of(row):
    """行上的下料长度（mm）；没有返回 0。"""
    for k in ("cut_length", "cut_length_raw", "blank_length", "blank_len"):
        v = _cut_expr_value(row.get(k))
        if v > 0:
            return v
    spec = str(row.get("spec") or row.get("spec_note") or "")
    # 兼容旧解析：纯数字 material_code / material 只有在本行有截面规格、
    # 且名称像结构件时才当下料长度（避免把通用 6 位物料编码误读成长度）。
    if spec and re.search(r"[ØφΦ]|\d\s*[x×*]\s*\d", spec) \
            and _STRUCT_NAME_RE.search(str(row.get("name") or "")):
        v = _cut_expr_value(row.get("material_code"))
        if v > 0:
            return v
        v = _cut_expr_value(row.get("material"))
        if v > 0:
            return v
    return 0.0


def _with_cut_spec(cut, spec):
    """下料长度 + 截面规格 → 带 L 语义的规格串（供 spec_lwh.lwh 唯一口径解析）。

    `2022` + `20x40x1.0` → `20x40x1.0t*2022L`
    （最后一维 ≤20mm 视为壁厚/板厚，标 t 后落在净高；第二截面维按 ERP 口径丢弃）。
    长度标记必须放**末尾后缀**，不能放开头 `L2022` —— dim_tokens 的牌号护栏
    会把首 token `L2022` 当成 316L 那类牌号整条剔掉（实测 L 直接丢失）。
    """
    spec = str(spec or "").strip()
    if cut <= 0:
        return spec
    if not spec:
        return "%gL" % cut
    m = _SECTION3_RE.match(spec)
    if m:
        try:
            if float(m.group(3)) <= 20.0:
                spec = "%sx%sx%st%s" % (m.group(1), m.group(2), m.group(3), m.group(4))
        except (TypeError, ValueError):
            pass
    return "%s*%gL" % (spec, cut)


def _dims_from_cut(row):
    """下料长度 + 截面 → (L, W, H)；无下料长度返回 None。"""
    cut = _cut_length_of(row)
    if cut <= 0:
        return None
    spec = str(row.get("spec") or row.get("spec_note") or "").strip()
    dims = tuple(_num(v) for v in _lwh(_with_cut_spec(cut, spec)))
    if not any(dims):
        dims = (cut, 0, 0)
    # 圆形冲压片（上封口鐵片 Ø44x2.0）：没有下料长度时净长=直径；
    # 管/型材不套这条（它们的净长必须来自下料长度，不能拿直径冒充）。
    if dims[0] == 0 and dims[1] > 0 and spec.startswith(("Ø", "φ", "Φ")) \
            and _ROUND_PART_RE.search(str(row.get("name") or "")) \
            and not re.search(r"管", str(row.get("name") or "")):
        dims = (dims[1], dims[1], dims[2])
    return dims


def net_dims_with_source(row, batch=None):
    """行 dict → ``((NetL, NetW, NetH), src)``，单位 mm。**全项目唯一入口**。

    取值优先级（顺序即优先级，不可调换）：

        1. 外购材料 → **本地物料库 material_master** 的 length/width/height
           （物料库自身由 ERP 主档 fnl/fnw/fnh 回填；编码优先，名称唯一命中）；
           物料库没有 → 直接 ERP 主档兜底（老库尚未回填时的过渡）；
           两者都没有 → (0, 0, 0)，**绝不**退回 spec/存档/宿主尺寸。
        2. 自制件 / 图纸件 → 行上已落库/已算好的真值（人工改过就是最终值），
           没有才解析规格串。
        3. 都没有 → (0, 0, 0)，由调用方如实报缺口。

    src 取值：material=物料库；erp=ERP 主档兜底；spec=规格串；
              manual/stored=行上已有值；missing=无值。
    """
    row = row if isinstance(row, dict) else {}

    # ★ 2026-11-26：图片 BOM 的 AI 估算尺寸是这一条链路的**来源真值**。
    #   旧记录里 net_l/net_w/net_h 常是上一版解析器写死的 550/0/0，
    #   若仍按「落库值优先」会把新估出来的 650×550×1.5 重新抹成 0。
    #   人工改过（net_src=manual）仍然最高优先；除此之外 ai_dims 先于 stored。
    _manual = str(row.get("net_src") or "").strip() == "manual"
    if row.get("_ai_image_bom") and not _manual:
        dims = _clean_dims(row.get("ai_dims"))
        if dims:
            if is_material_row(row):
                lib = _from_material_lib(row)
                if lib is not None:
                    return lib, "material"
                erp = _from_erp(row, batch=batch)
                if erp is not None:
                    return erp, "erp"
            return dims, "ai_est"

    if _manual and any(row.get(k) is not None
                       for k in ("net_l", "net_w", "net_h")):
        return (tuple(_num(row.get(k)) for k in ("net_l", "net_w", "net_h")),
                "manual")

    # ★ 下料长度 + 截面规格：CAD 管件/型材的唯一权威尺寸来源。
    #   放在材料行判断之前 —— 这些行即使被标成「材料/外购」，
    #   图纸明细已经给了下料长度，不能因为材料库查不到就归零。
    _dc = _dims_from_cut(row)
    if _dc and any(_dc):
        return _dc, "cad_cut"

    if is_material_row(row):
        # 材料行：忽略行上的 net_l/net_w/net_h（那可能是从宿主板件继承的存档尺寸）
        lib = _from_material_lib(row)
        if lib is not None:
            return lib, "material"
        erp = _from_erp(row, batch=batch)
        if erp is not None:
            return erp, "erp"
        # ★ 2026-11-26（用户实报：上传沙发照片后材料行净长/宽/高全 0）：
        #   照片 BOM 不是采购主档驱动的，材料行上的 spec 就是这件产品/部件的外形，
        #   没有物料库时如果仍按「材料一律 0」会把 AI 已经估出的尺寸全部抹掉。
        #   只有图片/渲染图 BOM 显式打的 _ai_image_bom 才走这条；CAD/工程图材料行口径不变。
        if row.get("_ai_image_bom"):
            dims = _clean_dims(row.get("ai_dims")) or _clean_dims(_lwh(row.get("spec") or ""))
            if dims:
                return dims, "ai_est"
        return (0, 0, 0), "missing"

    # 自制件 / 图纸件：已有真值优先（人工改过就是最终值）
    #   ★ 判据是「**至少一个槽位非 None**」，不是「键存在」——
    #     上游常把 net_l/net_w/net_h 三个键一律塞进 dict（值可能是 None），
    #     若按「键存在」判，None 会被 _num 成 0 → 返回 (0,0,0)，
    #     把本该走规格解析的行直接判成「没有净尺寸」。
    for keys in (("net_l", "net_w", "net_h"), ("nl", "nw", "nh")):
        if any(row.get(k) is not None for k in keys):
            src = str(row.get("net_src") or "").strip() or "stored"
            return tuple(_num(row.get(k)) for k in keys), src

    # 解析规格串
    _spec = row.get("spec") or row.get("spec_note") or ""
    _dims = tuple(_num(v) for v in _lwh(_spec))
    # 圆形冲压片（上封口鐵片 Ø44x2.0）没有下料长度：净长=直径，三槽 44/44/2。
    # 管/型材不套这条 —— 它们的净长必须来自下料长度，不能拿直径冒充。
    if _dims[0] == 0 and _dims[1] > 0 and str(_spec).strip().startswith(("Ø", "φ", "Φ")) \
            and _ROUND_PART_RE.search(str(row.get("name") or "")) \
            and not re.search(r"管", str(row.get("name") or "")):
        _dims = (_dims[1], _dims[1], _dims[2])
    return _dims, "spec"


def net_dims(row, batch=None):
    """行 dict → ``(NetL, NetW, NetH)``，单位 mm。兼容旧调用方。"""
    return net_dims_with_source(row, batch=batch)[0]

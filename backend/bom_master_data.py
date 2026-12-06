# -*- coding: utf-8 -*-
"""bom_master_data —— 物料库（MaterialDB）+ 几何量算 + 材料用量 + ERP 主数据网关。

2026-10-20 自 engine_bom.py 拆出：MaterialDB 类、ensure_material_master、
usage_* 薄包装（_uc_bset 注入枢纽）、shape_usage_for、ERP ref 读取（db_read_ref/
reload_ref_data）、材料串拆分（_split_material_chain/_composite_material_segs）。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 引擎门面钩子：backend.engine_bom 导入期把 _cad_bset（注入枢纽）绑到本变量，
# 使 _cad_density_of 无需在模块级 import 门面（避免 spec_from_file_location 双载）。
_cad_bset_hook = None


# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from business_logic.biz_material_lookup import DENSITY_TABLE
from business_logic.biz_material_lookup import SHAPE_FORMULAS
from business_logic.biz_material_lookup import _SHAPE_METAL_SET
import math
import os
import re
import threading

from backend.bom_cache import (
    _ENG,
    _MDB,
)

from backend.bom_config import (
    CONFIG,
)

from backend.bom_units import (
    _DIM_BASE,
    _UNIT_ALIAS,
    _UNIT_DIM,
    dim_of,
    norm_unit,
    unit_db,
    unit_label,
)

from common.spec_geom import first_dim_triple      # 三维尺寸段唯一实现（2026-10-30）

_CRUD_MOD = None


def _material_crud():
    """物料主档 CRUD 模块单例。

    ★ 2026-11-23 性能修复：旧代码在 `ensure_material_master` 的每条材料循环里
    用 importlib 新建模块名 exec_module("cad_bom_crud")，而 master_data_crud
    模块底部会执行 ensure_columns() + _fill_empty_fids() —— 等于每补一项材料
    就对 12.3 万行 material_master 做一次全表 UPDATE。实测一张 BOM 触发 9 次，
    审计接口被拖到 37s 且频繁死锁。改为正常 import 一次并缓存。
    """
    global _CRUD_MOD
    if _CRUD_MOD is None:
        from common import master_data_crud as _mod
        _CRUD_MOD = _mod
    return _CRUD_MOD


def _make_fid(match_key):
    """物料 fid 唯一生成规则（委托 common/material_fid，别在本地再抄一份）。

    ★ 2026-11-06 用户口径：「共用一套生成 fid」—— 全项目只有 common/material_fid.make_fid
      定义规则，本模块、解析落库、BOM 树、补全写入全部走它。
    """
    try:
        from common.material_fid import make_fid as _mf
        return _mf(match_key)
    except Exception:                                        # noqa: BLE001
        return str(match_key or "").strip()[:40]


def parse_spec(spec: str):
    """规格串 → 体积(mm³)。★ 阶段二：正文见 business_logic.biz_spec_parse.parse_spec（本函数为兼容入口）。"""
    from business_logic.biz_spec_parse import parse_spec as _impl
    return _impl(spec)
def parse_plate_area_m2(spec):
    """板件面积(㎡，毛用量口径)。★ 阶段二：正文见 business_logic.biz_spec_parse（本函数为兼容入口）。"""
    from business_logic.biz_spec_parse import parse_plate_area_m2 as _impl
    return _impl(spec)
def _density_factor(density):
    """材料 density → kg/mm³ 系数（单位由 CONFIG["density_unit"] 定）。实现见 biz_material_lookup。"""
    from business_logic.biz_material_lookup import _density_factor as _impl
    return _impl(density, CONFIG)
def weight_kg(volume_mm3, material):
    """体积(mm³) × 密度系数 → 重量(kg)。实现见 biz_material_lookup.weight_kg。"""
    from business_logic.biz_material_lookup import weight_kg as _impl
    return _impl(volume_mm3, material, CONFIG)
def _uc_bset():
    """取 business_logic.biz_usage_calc 并注入本引擎实例的依赖门面。

    ★ 2026-10-16：biz_usage_calc 的算料规格需在图纸规格解析不出时回落物料库
      规格备注（_effective_spec）；该模块不能自己 import 引擎（web_gui.py 用
      spec_from_file_location("cad_bom_core") 加载本文件 → 会得到第二份引擎副本），
      故由引擎侧入口显式注入门面（同 _gap_env 的约定）。
    """
    from business_logic import biz_usage_calc as _uc
    _uc.m = _usage_env()
    return _uc
def usage_volume(part):
    """按「规格串」估算材料用量（mm³），返回 (净用量, 毛用量)。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.usage_volume（本函数为兼容入口）。"""
    return _uc_bset().usage_volume(part)
def usage_formula(part):
    """材料用量的计算公式（供人工核对/审计，也写进 Excel）。公式与算法一致。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.usage_formula（本函数为兼容入口）。"""
    return _uc_bset().usage_formula(part)
def usage_breakdown(part):
    """【材料用量唯一计算入口】一次算清某部件的用量，返回 dict。
    口径由 CONFIG["usage_basis"] 决定：gross=毛用量(下料消耗) / net=净用量(净重)。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.usage_breakdown（本函数为兼容入口）。"""
    return _uc_bset().usage_breakdown(part, CONFIG)
def part_usage_weight(part):
    """取该部件的「用量基准重量 kg」：优先复用 build_tree 已算好的 w_basis，
    没有就现算一次——保证任何调用点口径一致。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.part_usage_weight（本函数为兼容入口）。"""
    return _uc_bset().part_usage_weight(part, CONFIG)
def no_geom_measurement(p):
    """判断部件是否「没有几何量算」——仅当没有任何真实提取到的轮廓/尺寸/bbox 时才算。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.no_geom_measurement（本函数为兼容入口）。"""
    return _uc_bset().no_geom_measurement(p)
# ---------------------------------------------------------------------------
# 物料库磁盘快照（2026-11-30）：GitHub msgpack/msgpack-python（2.1k★，活跃）
# 12.3 万行物料库每次服务启动全表重载实测 1.94~4.90s（首屏预热最大单项）。
# 用 msgpack 快照把「库没变」的重载压到 ~0.3s；签名沿用 material_db_sig()
# （行数 + MAX(updated_at)），不符即丢弃回源，语义与 refresh_material_db_if_changed 一致。
# CAD_MDB_DISK_CACHE=0 可关闭（测试 / 排障 / 只读挂载环境）。
# ---------------------------------------------------------------------------
_MDB_DISK_CACHE_PATH = os.path.join(_ROOT, "data", "cache", "material_db.msgpack")
_MDB_DISK_SIG = "CADBOM-MDB-v2"


def _mdb_disk_cache_enabled():
    return (os.environ.get("CAD_MDB_DISK_CACHE") or "").strip().lower() not in (
        "off", "0", "false", "disabled", "none")


def _mdb_disk_sig_key(sig):
    """msgpack 把 tuple 还原成 list，签名必须归一成同一种形态再比对。"""
    return str(list(sig)) if isinstance(sig, (tuple, list)) else str(sig)


def _mdb_disk_load(sig):
    """命中返回 rows 字典；缺失/损坏/签名不符返回 None（静默回源）。"""
    if not sig or not _mdb_disk_cache_enabled():
        return None
    try:
        import msgpack
        with open(_MDB_DISK_CACHE_PATH, "rb") as f:
            blob = msgpack.unpackb(f.read(), raw=False)
        if (not isinstance(blob, dict) or blob.get("v") != _MDB_DISK_SIG
                or blob.get("sig") != _mdb_disk_sig_key(sig)
                or not isinstance(blob.get("rows"), dict)):
            return None
        print("[物料库] 磁盘快照命中（msgpack，跳过全表扫描，%d 行）"
              % len(blob["rows"]))
        return blob["rows"]
    except Exception:                                    # silent-by-design：一律回源
        return None


def _mdb_disk_save(sig, rows):
    """原子落盘；磁盘不可写时保持纯 DB 路径，不影响业务。"""
    if not sig or not _mdb_disk_cache_enabled():
        return
    try:
        import msgpack
        d = os.path.dirname(_MDB_DISK_CACHE_PATH)
        os.makedirs(d, exist_ok=True)
        tmp = _MDB_DISK_CACHE_PATH + ".tmp"
        with open(tmp, "wb") as f:
            f.write(msgpack.packb(
                {"v": _MDB_DISK_SIG, "sig": _mdb_disk_sig_key(sig), "rows": rows},
                use_bin_type=True))
        os.replace(tmp, _MDB_DISK_CACHE_PATH)
    except Exception:                                    # silent-by-design：不可写则跳过
        pass


_MDB_LOAD_LOCK = threading.RLock()


def material_db():
    """物料库：连库时单例缓存（避免每次估价重查整张表）；离线(未连库)时物料主数据来自可变 CONFIG，不缓存每次重读。

    ★ 2026-11-23 性能修复：12.3 万行物料库首次装载要 1~2s，旧实现无装载锁 ——
    ERP 同步后 `reset_material_db()` 把单例置空，并发请求会各自重建一遍（实测 20+ 线程
    同时全表 SELECT，把 SQL Server 打满）。现加 single-flight 锁：只允许一个线程装载，
    其余线程等它完成后直接复用同一份 rows。
    """
    if not CONFIG["erp"].get("connection"):
        return MaterialDB()                      # 离线：CONFIG 可变，每次重建最稳
    global _MDB
    if _MDB is not None:
        return _MDB
    with _MDB_LOAD_LOCK:
        if _MDB is None:
            # 先取一次签名，既给磁盘快照做一致性校验，也留给 refresh_if_changed 比对
            # （旧实现构造后再查一次，两次口径一致但白白多一次往返）。
            try:
                _sig = material_db_sig()
            except Exception:                    # noqa: BLE001
                _sig = None
            _m = MaterialDB(sig=_sig)
            _m.sig = _sig
            _MDB = _m
        return _MDB


def material_db_sig():
    """物料主档轻量签名（行数 + 最大 updated_at），单条 SQL 约 0.05s。

    ★ 2026-11-25：给「库真变了才重置」用 —— 12.3 万行全量重载要 ~2s，
      而调用方（每次保存）绝大多数时候库根本没变。
    ★ 2026-11-25 二次收敛（用户口径「物料库应该有对应的索引和唯一值的匹配」）：
      · 行数改走 sys.dm_db_partition_stats（引擎维护的计数，O(1)），不再每次
        COUNT(*) 扫聚集索引；
      · MAX(updated_at) 走已建的非聚集索引 IX_mm_updated（0.027s → ~2ms）。
      两者都有回退：取不到就退回 COUNT(*)+MAX()，语义不变。
    """
    try:
        from sqlalchemy import text as _t
        from common import db_common as _D
        with _D.engine().connect() as c:
            n = None
            try:
                n = c.execute(_t(
                    "SELECT SUM(row_count) FROM sys.dm_db_partition_stats "
                    "WHERE object_id=OBJECT_ID('material_master') AND index_id IN (0,1)")).scalar()
            except Exception:                                    # noqa: BLE001
                n = None
            mx = c.execute(_t("SELECT MAX(updated_at) FROM material_master")).scalar()
            if n is None:
                n = c.execute(_t("SELECT COUNT(*) FROM material_master")).scalar()
        return (int(n or 0), str(mx or ""))
    except Exception as e:                                       # noqa: BLE001
        print(f"[物料库] 签名查询失败（按需要重置处理）：{type(e).__name__}: {e}")
        return None


def refresh_material_db_if_changed():
    """库签名变了才丢弃单例（12 万行全量重载 ≈2s）；没变直接复用。返回是否重置。

    ★ 2026-11-25（用户实报「一次保存后端处理这么久，就这点数据」）：
      db_save_parse 旧实现每次落库都无条件 reset_material_db() —— 12.3 万行重载 +
      mdb_gen 递增（把派生缓存也全部打掉，随后又整份重派生）。实测一次保存白花 ~2s。
      改为先比对 (行数, 最大 updated_at)：库没变就不重置，派生缓存照旧命中。
    """
    global _MDB
    if _MDB is None:
        return False
    sig = material_db_sig()
    if sig is None:
        return False
    if getattr(_MDB, "sig", None) == sig:
        return False
    reset_material_db()
    return True
def material_show_name(key, lib_row=None):
    """物料键 → **纯中文**显示名（不带「（键）」后缀）的唯一实现。

    ★ 2026-11-25（用户实报「明细表材质写着刨花板，咋还识别出来了英文」）：
      板材别名表把图纸材质「刨花板」归一到计价键 `PB18`，而物料库里恰有一条
      name 也是 `PB18` 的空壳行（无单价/无编码）→ 名称列就打成英文代号。
      规则（名称只做显示，material 仍以键计价）：
        ① 物料库 name 有值且不等于键 → 用它；
        ② 库名缺失/等于键 → 材质别名反向表（PB18→刨花板、ECO18→生态板）；
        ③ 都查不到 → 返回键本身（或库名）。
    """
    _k = str(key or "").strip()
    if not _k:
        return ""
    _nm = str((lib_row or {}).get("name") or "").strip()
    if _nm and _nm != _k:
        return _nm
    try:
        _cn = str(clean_material_name(_k) or "").strip()   # 同模块定义，运行时解析
        if _cn and _cn != _k:
            return _cn
    except Exception:                                        # noqa: BLE001
        pass
    return _nm or _k

def _disp_of_key(key, lib_row):
    """物料键 → 显示名（`名称（键）`）的**唯一实现**；没有中文名时原样返回键。

    ★ 2026-11-25（用户口径「解析过程重复操作可删，共用代码与输出结果」）：
      `MaterialDB.display_name()` 与 `enrich_material_rows()` 都要这条规则 ——
      旧写法两处各抄一遍，改一处就漏一处。现在都以本函数为准。
    ★ 2026-11-25（英文代号问题）：中文名统一由 `material_show_name()` 给，
      它负责「库名等于键时回落材质别名」。
    """
    _k = str(key or "").strip()
    if not _k:
        return ""
    _show = material_show_name(_k, lib_row)
    if not _show or _show == _k:
        return _k
    return "%s（%s）" % (_show, _k)

_DOT_KEY_RE = re.compile(r"^\d+(?:\.\d+)+$")


def _is_dot_material_key(v):
    """材料键本身是不是「点分纯编码」（1.05.01.0770 这种）。

    ★ 2026-11-25（用户口径「封边条在 ERP 没有数据，那些带了 . 的 ERP 编号都得清空」）：
      解析把 ERP 编码当材料名写进 material 列时，物料库里同值那行只是本地占位
      （name=封边条、material_code=1.05.01.0770）。这种值不能当成「已申报 ERP 编码」
      回填到 BOM 行 —— 否则清空以后每建一次树又写回来，缺口永远消不掉。
    """
    return bool(_DOT_KEY_RE.match(str(v or "").strip()))


def enrich_material_rows(rows, pdf_name=None, persist=True, fields=("disp", "name", "erp")):
    """一次遍历补齐材料行的三类字段：`_mat_disp` / `name` / `erp_material_code`。

    ★ 2026-11-25（用户口径「解析过程，有些重复操作可以删除，共用代码以及输出结果，
      杜绝重复计算和重复逻辑」）：旧实现是三个独立函数，读一次 BOM 页对同一批行
      遍历 3 遍、每行对 `material_master` 做 3 次 dict 查找（`_mat_disp` 一遍、
      名称纠正一遍、编码回填一遍），末尾又整体再来一次编码回填。这里收成**唯一实现**：
      每个 material 键只查一次库，三类字段在同一次循环里落位，编码回填写库也只发一条
      UPDATE。三个旧函数退化为 `fields` 选择的薄包装，签名/行为不变（外部调用方无感）。

    fields：disp=材质显示名 / name=存量材料行名称纠正 / erp=按库回填 ERP 编码。
    persist：仅 erp 生效——传 pdf_name 时把回填结果落库（只 UPDATE 仍为空的行）。
    """
    _want_disp = "disp" in fields
    _want_name = "name" in fields
    _want_erp = "erp" in fields
    try:
        mdb = material_db()
    except Exception:                                        # noqa: BLE001
        return rows
    _updates = []
    _lib_cache = {}                    # 同一次调用内：同一 (material, 厚度) 只查一次库

    def _row_thickness(_r, _key):
        """材料行厚度：行上 thickness / net_h → extra_json.thickness → 键里的 t=18[mm]。"""
        for _f in ("thickness", "net_h", "net_h_mm"):
            _v = (_r or {}).get(_f)
            if _v in (None, "", 0, 0.0):
                continue
            try:
                return float(_v)
            except (TypeError, ValueError):
                continue
        _ex = (_r or {}).get("_ex")
        if isinstance(_ex, dict):
            _v = _ex.get("thickness")
            if _v not in (None, ""):
                try:
                    return float(_v)
                except (TypeError, ValueError):
                    pass
        _m = re.search(r"[tT]\s*=\s*(\d+(?:\.\d+)?)", str(_key or ""))
        return float(_m.group(1)) if _m else None

    for r in rows or []:
        if not isinstance(r, dict):
            continue
        _k = str(r.get("material") or "").strip()
        if not _k:
            continue
        # ★ 2026-11-25（用户口径「材料行参与 ERP 编码缺口」）：材料行的 material 常是
        #   「刨花板 t=18mm」这种图纸写法，物料库里同时存在**自动建档占位行**
        #   （price=0 / material_code 空 / category 空）和有价有编码的 **`t=18` 写法行**
        #   —— 旧实现 rows.get(材质串) 拿到的是占位行，编码永远空、缺口永远补不完。
        #   这里在占位行没有编码时复用 MaterialDB._resolve（t=18mm→t=18 写法别名
        #   + 名称+厚度查找），换到真正有编码的那一行。
        _th = _row_thickness(r, _k)
        _ck = (_k, _th)
        if _ck not in _lib_cache:
            _mr = (mdb.rows or {}).get(_k) or {}
            if not str(_mr.get("material_code") or "").strip():
                try:
                    _alt = (mdb.rows or {}).get(
                        mdb._resolve(_k, str(r.get("name") or ""), _th)) or {}
                    if str(_alt.get("material_code") or "").strip():
                        _mr = _alt
                except Exception:                            # noqa: BLE001
                    pass
            _lib_cache[_ck] = _mr
        _mr = _lib_cache[_ck]
        if _want_disp:
            # 库行键与原键不同（解析到 `t=18` 有价行）时按库键显示，避免
            # 「刨花板 t=18（刨花板 t=18mm）」这种同物异写括号。
            _dk = str(_mr.get("key") or "").strip() or _k
            r["_mat_disp"] = _disp_of_key(_dk, _mr)
        # ★ 2026-11-25（用户口径「材料行参与 ERP 编码缺口」）：CAD 解析的派生材料行
        #   行上 kind="material" / is_material / _selfmat，**没有 category 列**；
        #   旧判据只认 category=="材料" 或 kind=="mat"，这批行三处判据全 False，
        #   编码回填从来没跑过（材料行编码永远空）。这里统一成一个材料行判据。
        _kind = str(r.get("kind") or "").strip()
        _is_mat = (str(r.get("category") or "").strip() == "材料"
                   or r.get("is_material") is True
                   or r.get("_selfmat") is True
                   or _kind in ("mat", "material"))
        if _want_name and _is_mat:
            _nm = str(r.get("name") or "").strip()
            # ★ 2026-11-25：中文名统一走 material_show_name（库名等于键时回落材质别名，
            #   如 PB18 → 刨花板）；只改「name 恰等于库键」的行，人工改名/声明材质不碰。
            _show = material_show_name(_k, _mr)
            if _nm == _k and _show and _show != _nm:
                r["name"] = _show
        if (_want_erp and _is_mat
                and str(r.get("erp_match_status") or "").strip().lower() != "manual_clear"
                and not str(r.get("erp_material_code") or "").strip()):
            _code = str(_mr.get("material_code") or "").strip()
            # ★ 2026-11-25（用户口径「带 . 的 ERP 编号都得清空」）：材料键是点分纯编码时
            #   不回填 —— 那不是 ERP 已申报的编码，只是把编码当材料名的占位值。
            if _code and _mr.get("code_declared") and not _is_dot_material_key(_k):
                r["erp_material_code"] = _code
                _seq = r.get("seq")
                if persist and pdf_name and _seq is not None:
                    try:
                        _updates.append({"code": _code, "pdf": str(pdf_name), "seq": int(_seq)})
                    except (TypeError, ValueError):
                        pass
    if _updates:
        try:
            from common import master_crud as _mc
            from sqlalchemy import text as _T
            with _mc.engine().begin() as _c:
                _c.execute(_T("""
                    UPDATE cad_parse_parts SET erp_material_code=:code, updated_at=GETDATE()
                    WHERE pdf_name=:pdf AND seq=:seq
                      AND (erp_material_code IS NULL OR LTRIM(RTRIM(erp_material_code))='')
                """), _updates)
        except Exception as e:                               # noqa: BLE001
            print("[enrich_material_rows] 回写 cad_parse_parts 失败：%r" % (e,))
    return rows

def material_display_map(keys):
    """一批 material 键 → {键: 显示名}，**每个键只查一次库**（重复键只算一次）。

    树节点渲染用：同一材料（如刨花板 t=18）在树里出现 N 次，旧写法逐节点
    `attach_mat_display([node])` 就查 N 次库；这里共享一份结果。
    """
    try:
        mdb = material_db()
        _lib = mdb.rows or {}
    except Exception:                                        # noqa: BLE001
        return {}
    _uniq = {str(k).strip() for k in (keys or []) if str(k or "").strip()}
    return {k: _disp_of_key(k, _lib.get(k) or {}) for k in _uniq}

def attach_mat_display(rows):
    """给一批 BOM 行补 `_mat_disp`（材质列中文显示名）。**只增键，不改 material**。

    ★ 2026-11-02：material 是计价键（拆单物料就是 ERP 品号），界面直接打印成一列数字。
      这里在读路径现算显示名附带过去（不落库），计价/缺口/ERP 匹配全用原键 —— 纯显示。
    ★ 2026-11-25：正文收口到 enrich_material_rows（本函数只保留 `disp` 一段）。
    """
    return enrich_material_rows(rows, fields=("disp",))

def fix_material_row_name(rows):
    """材料行名称回填：名称列补物料库中文名，别让 ERP 品号占名称位。

    ★ 2026-11-25（用户实报 test002「材料 1.05.01.0770」）：派生材料行早期把库键
      直接写进 `name`。字段口径：name ← material_master.name / material·part_no
      ← match_key / erp_material_code ← material_master.material_code。
      只改「材料行 且 name 与 material 完全相同」且库里有不同中文名的行。
    ★ 2026-11-25：正文收口到 enrich_material_rows（本函数只保留 `name` 一段）。
    """
    return enrich_material_rows(rows, fields=("name",))

def attach_mat_erp_code(rows, pdf_name=None, persist=True):
    """材料行按 `material`（= match_key）回填 ERP 编码，只补空值、只认库里真写了的编码。

    ★ 2026-11-25：只补内存会让界面「有编码」而 cad_parse_parts 仍空 → 补缺口弹窗
      看不到、推 ERP 又按空编码取号。传 pdf_name 时把回填落库（只 UPDATE 空行）。
    ★ 2026-11-25：正文收口到 enrich_material_rows（本函数只保留 `erp` 一段）。
    """
    return enrich_material_rows(rows, pdf_name=pdf_name, persist=persist, fields=("erp",))

def reset_material_db():
    """丢弃物料库单例缓存，下次 material_db() 重新读库（界面改完物料数据应用后调用）。

    ★ 2026-10-30：同时递增 mdb_gen()。建树派生结果（derive_cache）以物料库世代为
      缓存键的一部分 —— 改完单价/密度不递增世代的话，缓存会继续返回旧材料行，
      等于改了主数据却不生效。这里递增一次，所有派生缓存立即失效。
    ★ 2026-11-23：置空与递增放进装载锁，避免重置瞬间多个请求同时重建 12.3 万行单例。
    """
    global _MDB, _MDB_GEN
    with _MDB_LOAD_LOCK:
        _MDB = None
        _MDB_GEN += 1
_MDB_GEN = 0


def bump_mdb_gen():
    """只递增物料库世代（派生缓存失效），**不重读整库**。

    ★ 2026-11-25：与 reset_material_db() 的分工 —— 内存行已由
      MaterialDB.apply_patch() 就地改完（价格/单位已是最新），这里只需让
      derive_cache / 密度名称索引认到「世代变了」；再读 12.3 万行纯属白花 4.8s。
    """
    global _MDB_GEN
    with _MDB_LOAD_LOCK:
        _MDB_GEN += 1
    return _MDB_GEN


def patch_material_rows(patches):
    """写库成功后调：把改过的物料行**就地**刷进内存单例，递增世代并同步库签名。

    patches = [{"key": <match_key>, "values": {<material_master 列>: 值}}]
    返回实际更新的内存行数（0 = 键不存在/值没变/离线，调用方无需处理）。

    ★ 2026-11-25（用户实报「一次保存后端处理这么久，就这点数据」）：
      改一条单价的旧路径是 reset_material_db() → 12.3 万行重载 4.8s + mdb_gen 递增。
      就地 patch 只动那几行；库签名必须一起刷新，否则下一次
      refresh_material_db_if_changed() 会判定「库变了」把单例丢掉，等于又整表读一遍。
    """
    if not CONFIG["erp"].get("connection"):
        return 0                       # 离线：CONFIG 即数据源，无需内存副本
    mdb = material_db()
    try:
        n = mdb.apply_patch(patches)
    except Exception:                                       # noqa: BLE001
        return 0
    if n:
        try:
            mdb.sig = material_db_sig()
        except Exception:                                   # noqa: BLE001
            mdb.sig = None
        bump_mdb_gen()
    return n


def add_material_row(row):
    """写库成功后调：把刚新增的物料行就地插进内存单例，递增世代。

    ★ 2026-11-27：material-create 不再 reset_material_db() 整表重载（~3.5s）。
    """
    if not CONFIG["erp"].get("connection"):
        return 0                       # 离线：CONFIG 即数据源，无需内存副本
    try:
        mdb = material_db()
        n = mdb.add_material_row(row)
    except Exception:                                       # noqa: BLE001
        return 0
    if n:
        bump_mdb_gen()
    return n


def mdb_gen():
    """物料库世代号：每次 reset_material_db() 递增（派生缓存失效依据）。"""
    return _MDB_GEN
def _material_name_key(s):
    """材质名归一（共用密度的比对键）。实现见 biz_material_lookup._material_name_key。"""
    from business_logic.biz_material_lookup import _material_name_key as _impl
    return _impl(s)
def _density_by_material_name(mat):
    """按 material_master.name（归一后）共用密度。实现见 biz_material_lookup。"""
    from business_logic.biz_material_lookup import _density_by_material_name as _impl
    return _impl(mat, material_db)
def density_of_material(mat):
    """按材料名查密度（g/cm³）。实现见 biz_material_lookup.density_of_material。"""
    from business_logic.biz_material_lookup import density_of_material as _impl
    return _impl(mat, material_db)
_SHAPE_MAT_CACHE = {}
def _spec_dims(spec):
    """规格串 → (diameter, thick, length, dims[])。★ 阶段二：正文见 business_logic.biz_spec_parse（本函数为兼容入口）。"""
    from business_logic.biz_spec_parse import _spec_dims as _impl
    return _impl(spec)
def specification_shape(spec):
    """父部件规格串 → 截面形状 + 参数 dict；判不出返回 None（交由材料库 spec_shape 兜底）。

    判别规则：
      · 有直径 Ø + 壁厚 t + 长         → round_tube  {D,t,L}
      · 有直径 Ø + 长（无壁厚）        → round_stock {D,h}
      · 有 t + ≥2 维（20×40×0.8t×1018.9）→ rect_tube {W,H,t,L}（最长者为 L）
      · 三维无显式 t（985×91×10）      → panel {L,W}（最小维视为板厚，面积不用它）
      · 两维无厚无直径                 → None（板/管难分，回退材料库）
    """
    dia, th, ln, dims = _spec_dims(spec)
    if dia is not None:
        if th is not None and (ln is not None or dims):
            return {"shape": "round_tube", "D": dia, "t": th,
                    "L": ln if ln is not None else (dims[0] if dims else None)}
        if th is None:
            L = ln if ln is not None else (dims[0] if len(dims) == 1 else None)
            if L:
                return {"shape": "round_stock", "D": dia, "h": L}
        return None
    if th is not None and len(dims) >= 2:
        ds = sorted(dims, reverse=True)
        L = ln if ln is not None else ds[0]
        cross = [d for d in dims if d != L][:2]
        if len(cross) == 2:
            return {"shape": "rect_tube", "W": cross[0], "H": cross[1], "t": th, "L": L}
        return {"shape": "panel", "L": max(dims), "W": min(dims)}
    if th is None and len(dims) == 3:
        ds = sorted(dims)                          # 板件：最小维是板厚，面积取大两维
        return {"shape": "panel", "L": ds[2], "W": ds[1]}
    if th is None and len(dims) == 2:
        # 纯两维、无直径、无壁厚：几何上只能是平板（面积=长×宽），不可能是管
        # （管需 Ø 或 壁厚+长度，至少 3 个数）。但文本带「管/tube」说明是管且规格不全
        # → 缺口，不冒充板面积（如「155×50mm 矩形管」缺壁厚与长度）。
        if "管" not in spec and "tube" not in spec.lower():
            ds = sorted(dims, reverse=True)
            return {"shape": "panel", "L": ds[0], "W": ds[1]}
        return None
    return None
def material_shape_of(mat):
    """材料 → 默认截面公式类型 spec_shape。实现见 biz_material_lookup.material_shape_of。
    ★ 阶段二：注入引擎的 _erp_engine（查 material_master）与 _SHAPE_MAT_CACHE（同 clear_all_caches 对象）。"""
    from business_logic.biz_material_lookup import material_shape_of as _impl
    return _impl(mat, _erp_engine, _SHAPE_MAT_CACHE)
def shape_usage_for(parent_spec, mat, geom=None, linear=False):
    """按「父部件规格 + 材料库公式」算原材料行用量。

    返回 (usage, unit, shape, note)：unit ∈ m2(板件) / kg(管·棒) / None(缺口)。
    geom: 可选 {L,W,th}——父规格判不出且材料库配的是 panel 时按几何算面积。
    ★ linear=True（棒/管/型材等线性构件，2026-10-21 用户实报「圆棒(316)被挂 316板
      按面积计量 0.00」）：圆柱包围盒同样是 L×W(×th)，几何分不出棒和板 ——
      线性件**禁用**几何兜底判板，且规格被两维串（L×Ø）误判成 panel 时按判不出处理；
      只准走截面公式（round_stock/round_tube/rect_tube）按 kg，判不出就老实报缺口
      （材料行已挂、用量待补），绝不冒充板面积。
    """
    ci = specification_shape(parent_spec)
    if ci is not None and linear and ci.get("shape") == "panel":
        ci = None                      # 线性件的两维规格（L×Ø）不是板
    if ci is None:
        shp = material_shape_of(mat)
        if not linear and geom and geom.get("L") and geom.get("W") and geom.get("th"):
            # 几何证明是板件（有包围盒 + 板厚）→ 面积口径，不受材料库默认(管类)误导
            ci = {"shape": "panel", "L": float(geom["L"]), "W": float(geom["W"])}
        elif not linear and shp == "panel" and geom and geom.get("L") and geom.get("W"):
            ci = {"shape": "panel", "L": float(geom["L"]), "W": float(geom["W"])}
        elif shp:
            return None, None, shp, "父规格无截面参数，材料库 spec_shape=%s 也缺尺寸" % shp
        else:
            return None, None, None, "父规格判不出截面，材料库 spec_shape 未配置"
    shape = ci["shape"]
    dens = _cad_density_of(mat)
    if shape == "panel":
        L, W = ci.get("L"), ci.get("W")
        # ★ 2026-10-30：异形件按真实外轮廓面积计料（调用方只在 contour 可信且
        #   明显异形时才传 area_mm2；矩形件不传 → 与改造前逐字节一致）。
        try:
            a_mm2 = float((geom or {}).get("area_mm2") or 0.0)
        except (TypeError, ValueError):
            a_mm2 = 0.0
        if a_mm2 > 0 and L and W and a_mm2 > float(L) * float(W) * 1.001:
            a_mm2 = 0.0                    # 比包围盒还大 → 轮廓取错，回退包围盒
        if a_mm2 > 0:
            _bz = ("，包围盒 %.0f×%.0fmm" % (float(L), float(W))) if (L and W) else ""
            return (round(a_mm2 / 1e6, 4), "m2", shape,
                    "异形外轮廓面积 %.4fm²（按真实轮廓计料%s）"
                    % (a_mm2 / 1e6, _bz))
        if not (L and W):
            return None, None, shape, "板件缺长宽"
        return (round(float(L) * float(W) / 1e6, 4), "m2", shape,
                "板件：长×宽(m²)，不乘密度（%.0f×%.0fmm）" % (float(L), float(W)))
    if dens is None:
        return None, None, shape, "缺密度（%s）" % mat
    if shape == "round_tube":
        D, t, L = ci.get("D"), ci.get("t"), ci.get("L")
        if not (D and t and L):
            return None, None, shape, "圆管缺 D/t/L（%s）" % parent_spec
        kg = math.pi * (D - t) * t * L * dens / 1e6
    elif shape == "round_stock":
        D, h = ci.get("D"), ci.get("h")
        if not (D and h):
            return None, None, shape, "圆棒缺 D/h（%s）" % parent_spec
        kg = math.pi * (D / 2.0) ** 2 * h * dens / 1e6
    elif shape == "rect_tube":
        W, H, t, L = ci.get("W"), ci.get("H"), ci.get("t"), ci.get("L")
        if not (W and H and t and L):
            return None, None, shape, "矩形管缺 W/H/t/L（%s）" % parent_spec
        kg = (W + H - 2 * t) * 2 * t * L * dens / 1e6
    else:
        return None, None, shape, "未知截面 %s" % shape
    return (round(kg, 4), "kg", shape,
            SHAPE_FORMULAS[shape]["note"] + "，ρ=%.2f" % dens)
def _home_material_class_of(name):
    """材质串 → 家居物料分类（panel/linear/count/liquid）。金属牌号返回 None。"""
    try:
        from business_logic.biz_material_class import classify_material
        return classify_material(name)[0]
    except Exception:                                      # noqa: BLE001
        return None
_HOME_UNIT_BY_CLASS = {"panel": "m2", "linear": "m", "count": "个", "liquid": "L",
                       "finish": "m2"}
_HOME_CATEGORY_BY_CLASS = {"panel": "家居板材", "linear": "家居线性材",
                           "count": "家居五金", "liquid": "家居辅料",
                           "finish": "家居饰面"}
def ensure_material_master(parts, log=None):
    """物料主档自动建档/补齐：密度 + 用量单位缺失时写回数据库（单价不猜，仍留 0 报警）。

    用户口径（2026-10-10）：「缺数据就自行插入数据库」。
    只补**可查表的客观属性**（密度是物理常数、用量单位按品类定），
    单价一律不动（已有就保留，没有就 0）—— 价格必须由采购给，猜了就是静默错误计价。
    """
    log = log if log is not None else []
    mats = []
    for p in parts or []:
        m = str(p.get("material") or "").strip()
        if not m:
            continue
        segs = _composite_material_segs(m)
        mats.extend(segs if segs else [m])
    seen, need = set(), []
    for m in mats:
        # 只给**认得出的材料**建档：复合串已拆成各段，「外购件/未分类」这类占位串
        # 不是材料，写进物料主档只会污染库（实测曾把 316L+Q235B 整串建成一条物料）。
        # ★ 2026-10-17 家居物料分类（PRD V2）：命中家居词表的材质（颗粒板/玻璃/LED灯带/
        #   层板板材/铰链…）即使不在密度表/物料库也允许建档 —— 否则 家居新材料永远
        #   进不了库，缺口永远在（实测 银镜/玻璃门 被白名单拒绝）。
        _hcls = _home_material_class_of(m)
        if m and m not in seen and (_is_known_material(m) or _hcls):
            seen.add(m)
            need.append((m, _hcls))
    if not need:
        return []
    db = material_db()
    done = []
    for m, _hcls in need:
        row = db.rows.get(m) or {}
        dens = row.get("density")
        try:
            dens = float(dens) if dens is not None else None
        except (TypeError, ValueError):
            dens = None
        uu = str(row.get("usage_unit") or row.get("price_unit") or "").strip()
        # ★ 2026-10-17 家居口径：panel→m² / linear→m / count→个（采购与用量同单位），
        #   绝不能像金属那样一律建 kg —— 层板板材建 kg 行 → 体积法 0kg（截图实证）。
        _home_uu = _HOME_UNIT_BY_CLASS.get(_hcls)
        if _home_uu:
            need_dens = not dens
            need_unit = (not uu) or (norm_unit(uu) != norm_unit(_home_uu))
        else:
            # 需要补的条件：无密度 或 用量单位是「个/件」（金属/原材料应按 kg 计量才能几何量算）
            need_dens = not dens
            need_unit = (not uu) or (norm_unit(uu) in ("piece", "个", "件", "pcs", "EA"))
        if not (need_dens or need_unit):
            continue
        _d = dens or density_of_material(m)
        if _d is None and not need_unit:
            continue                            # 查不到密度又只是缺密度 → 交人工
        _cat = (_HOME_CATEGORY_BY_CLASS.get(_hcls)
                if _hcls else ("金属" if (_d or 0) > 3 else "非金属"))
        _unit = _home_uu if _home_uu else ("kg" if _d else (uu or "kg"))
        payload = {
            "match_key": m,
            # ★ 2026-11-05：material_code 不再自动填 CAD 解析值（含中文/match_key）。
            #   ERP 编码必须由用户在前端点「🔍 获取ERP编号」→ 从数夫 GetAutoCodeValue 接口取真实编码
            #   → 点「确认」写回。之后所有 CAD 解析进 material_master 的新行 material_code 都为空。
            "material_code": None,
            "name": row.get("name") or m,
            "category": row.get("category") or _cat,
            "price": float(row.get("price") or 0),
            "usage_unit": _unit,
            "purchase_unit": _unit,
            "price_unit": _unit,
            "currency": "RMB",
            "spec_note": (row.get("spec_note") or "") or (
                ("自动建档：家居%s，用量/采购口径=%s，单价待采购补录" % (_hcls, _unit))
                if _hcls else
                "自动建档：密度/计量单位按材料物理属性补齐，单价待采购补录"),
            # ★ 2026-11-05：ERP 状态字段初始化 —— 告诉前端这是「解析补全数据」，需要获取 ERP 编号
            "erp_match_status": "parsed_missing",
            # ★ 2026-11-06 fid 口径统一：跟 common/material_fid 的规则走 ——
            #   fid = LEFT(match_key, 40)，全项目唯一发号处。以前这里写
            #   `row.get("fid") or m`（row 是内存里的物料行，fid 恒空）→ 实际恒等于
            #   match_key，看着"一样"其实是两处规则各写一遍；现在只调一处。
            "fid": _make_fid(m),
        }
        if _d is not None:
            payload["density"] = round(float(_d), 4)
        try:
            if CONFIG["erp"].get("connection"):
                _mod = _material_crud()
                act = _mod.upsert_row("material_master", payload)
            else:
                CONFIG.setdefault("seed_materials", []).append(
                    {"key": m, "name": m, "density": payload.get("density"),
                     "price": payload["price"], "price_unit": payload["usage_unit"],
                     "usage_unit": payload["usage_unit"],
                     "purchase_unit": payload["purchase_unit"],
                     "category": payload["category"]})
                act = "insert"
        except Exception as e:
            log.append(f"[物料建档] {m} 写库失败（{type(e).__name__}：{str(e)[:80]}）→ 保留缺口报警")
            continue
        done.append((m, act, payload.get("density"), payload["usage_unit"]))
    if done:
        reset_material_db()
        # 密度回灌 CONFIG，供 weight_kg 复用（MaterialDB 只在连库首次加载时回灌一次）
        for m, _a, d, _u in done:
            if d is not None:
                CONFIG.setdefault("density", {})[m] = d
        log.append("[物料建档] 自动补齐 %d 项物料主档：%s"
                   % (len(done), "；".join(
                       f"{m}({act}) 密度{d} g/cm³·用量单位{u}" for m, act, d, u in done)))
        log.append("[物料建档] 单价未动（仍为库内原值或 0）—— 价格必须由采购补录，不猜")
    return done
def _spec_length_mm(spec):
    """从规格串抽长度 mm。★ 阶段二：正文见 business_logic.biz_spec_parse（本函数为兼容入口）。"""
    from business_logic.biz_spec_parse import _spec_length_mm as _impl
    return _impl(spec)
def part_length_m(part):
    """部件下料长度（米）。★ 阶段二：正文见 business_logic.biz_spec_parse（本函数为兼容入口）。"""
    from business_logic.biz_spec_parse import part_length_m as _impl
    return _impl(part)
def _cad_density_of(mat):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_density_of；本函数为兼容入口（同签名/同行为）。"""
    global _cad_bset_hook
    if _cad_bset_hook is None:
        from backend import engine_bom as _f
        _cad_bset_hook = _f._cad_bset
    return _cad_bset_hook()._cad_density_of(mat=mat)
def _erp_engine():
    """返回 SQLAlchemy engine（模块级单例缓存，避免每次操作都重建连接池）；未配置连接串则报错。"""
    global _ENG
    conn = CONFIG["erp"].get("connection")
    if not conn:
        raise RuntimeError(
            "未配置 CONFIG['erp']['connection']，无法操作真实数据库。"
            "请先填写 SQLAlchemy 连接串（如 mssql+pyodbc://... 或 mysql+pymysql://user:pwd@host/db）。"
            "注：本项目已移除 sqlite 离线后端（2026-10-20）。")
    from sqlalchemy import create_engine
    if _ENG is None:
        _ENG = create_engine(conn)
    return _ENG
def _home_material_enabled():
    """家居物料分类量算开关（CONFIG.home_material.enabled，默认开）。"""
    v = (CONFIG.get("home_material") or {}).get("enabled")
    return True if v is None else bool(v)
def _home_material_usage(p):
    """懒加载家居物料分类模块并判定；模块缺失/异常返回 None（走原逻辑）。"""
    try:
        from business_logic.biz_material_class import home_material_usage
        return home_material_usage(p)
    except Exception:                                      # noqa: BLE001
        return None
def _is_derived_material_row(p):
    """这一行是「分析材料派生行」吗（基材/封边条/油漆那类挂在板件下的材料行）。

    判据三选一即可：`_selfmat=True`（派生时打的标记）/ `_mat_of`（宿主件名）/
    category=='材料'。**不判 make_type**（占位行同为外购，但真料行也可能是外购）。
    """
    if p.get("_selfmat") is True:
        return True
    if str(p.get("_mat_of") or "").strip():
        return True
    return str(p.get("category") or "").strip() == "材料"


def _usage_mode_of(p):
    """当前行命中的「用量计算」规则值；没配/匹配失败返回空串。

    ★ 2026-12-03（用户口径「让圆片也按 m² 计算」）：派生材料行自带用量口径
      （规则 rows[0].usage_mode，由 analyze 层 _apply_mat_row_rule 落到行上）时
      直接采信 —— 否则材料行 name/material 已经是「HR鐵板 …」，craft_rules 根本
      再命中不到，圆片永远退成按件、材料费恒 0。
    """
    _own = str(p.get("usage_mode") or "").strip()
    if _own:
        try:
            from business_logic.bom_rules import _USAGE_MODE_VALUES as _VM
        except Exception:                                  # noqa: BLE001
            _VM = ("area", "length", "weight", "part_qty", "detail_qty")
        if _own in _VM:
            return _own
    try:
        from business_logic.bom_rules import match_usage_mode
        return match_usage_mode(p) or ""
    except Exception:                                      # noqa: BLE001
        return ""


def _usage_host_qty(p):
    """派生材料行按宿主件数放大；普通行不放大。"""
    if not _is_derived_material_row(p):
        return 1.0
    try:
        q = float(p.get("_host_qty") or 1)
        return q if q > 0 else 1.0
    except (TypeError, ValueError):
        return 1.0


def _circle_disc_area_m2(spec, p):
    """圆片单件面积（m²）＝ π·(D/2)² —— 只看「直径 + 一个不超过半径的第二维」。

    ★ 2026-12-03（BTT1174 实报「上封口鐵片 Ø44x2.0 用量 2 件」）：图纸给圆片只写
      `Ø44x2.0`（直径×料厚），spec_geom 把 2.0 当成了 length，`plate_area_m2` 又
      明确「圆料返回 None」→ 一路退到按件计，材料费按件 0 元。
      圆管/圆棒/型材即便也写 `Ø45x1.0` 也不走这里（名称/材质带管棒丝字样直接排除，
      它们本来就该按长度或重量算），所以这是**圆片专用**口径，不抢既有判定。
    """
    s = str(spec or "").strip()
    if not s:
        return None
    _w = " ".join(str(p.get(k) or "") for k in ("name", "part_type", "material"))
    if any(k in _w for k in ("管", "棒", "杆", "丝", "缆", "型材", "角钢")):
        return None
    if re.search(r"[Ll]\s*\d", s):                  # 显式下料长度（44L / 2709L）→ 不是圆片
        return None
    try:
        from common.spec_geom import parse as _parse_spec
        g = _parse_spec(s) or {}
        d = float(g.get("diameter") or 0)
    except (TypeError, ValueError):
        return None
    except Exception:                                      # noqa: BLE001
        return None
    if d <= 0:
        return None
    for v in (g.get("dims") or []):
        try:
            if float(v) > d / 2.0 + 1e-6:           # 超出半径 → 第二边/长度，不是圆片
                return None
        except (TypeError, ValueError):
            continue
    return round(math.pi * (d / 2.0) ** 2 / 1e6, 8)


def _usage_by_mode(p, mode):
    """判定规则显式指定的用量口径（2026-12-01）。

    只负责「怎么算」，不猜业务：面积/长度/重量算不出时返回 None，由上层报缺口；
    `part_qty` / `detail_qty` 是数量口径，不乘损耗，避免把明细数量改成含损耗数。
    """
    mode = str(mode or "").strip()
    if mode == "part_qty":
        q = p.get("_host_qty") if _is_derived_material_row(p) else p.get("qty")
        if q in (None, ""):
            q = p.get("qty") or 1
        return float(q), "piece"
    if mode == "detail_qty":
        q = p.get("qty") if p.get("qty") not in (None, "") else p.get("usage")
        if q in (None, ""):
            q = 1
        unit = str(p.get("usage_unit") or p.get("unit") or p.get("purchase_unit") or "").strip()
        return float(q), (unit or "piece")

    spec = _effective_spec(p)
    mat = str(p.get("material") or p.get("_declared_material") or "").strip()
    mult = _usage_host_qty(p)
    try:
        waste = float(waste_rate_for(mat, p) or 0.0)
    except (TypeError, ValueError):
        waste = 0.0

    if mode == "area":
        m2 = parse_plate_area_m2(spec)
        if not m2:
            # 圆片（ØD×料厚）按 π·(D/2)² 计料：plate_area_m2 对圆料一律返回 None
            m2 = _circle_disc_area_m2(spec, p)
        if not m2:
            hm = _home_material_usage(p)
            if hm and hm[1] == "m2":
                m2 = hm[0]
        if not m2:
            return None
        return round(float(m2) * mult * (1.0 + waste), 6), "m2"

    if mode == "length":
        # ★ 2026-12-04（BTT1174 实报「立管派生的 RP圓管 用量空白」）：材料行带了宿主的
        #   下料长度就按它算 —— 派生材料行的 spec 是截面规格（Ø45x1.0），
        #   parse_spec_dims 只会把 45 当长度算出 0.045m，甚至算不出。下料长度才是领料量。
        try:
            from common.net_dims import _cut_length_of as _cl
            _cut = float(_cl(p) or 0.0)
        except Exception:                                  # noqa: BLE001
            _cut = 0.0
        if _cut > 0:
            return round(_cut / 1000.0 * mult * (1.0 + waste), 4), "m"
        hm = _home_material_usage(p)
        if hm and hm[1] == "m":
            return round(float(hm[0]) * mult * (1.0 + waste), 4), "m"
        from business_logic.biz_material_class import parse_spec_dims
        L, _W, _T = parse_spec_dims(spec, p.get("qty"))
        if not L:
            ol = p.get("outline_mm") or {}
            try:
                L = max(float(ol.get("L") or 0), float(ol.get("W") or 0))
            except (TypeError, ValueError):
                L = 0.0
        if not L:
            return None
        return round(float(L) / 1000.0 * mult * (1.0 + waste), 4), "m"

    if mode == "weight":
        _ol = p.get("outline_mm") or {}
        try:
            usage, unit, _shape, _note = shape_usage_for(
                spec, mat,
                geom=({"L": _ol.get("L"), "W": _ol.get("W"),
                       "th": p.get("thickness_mm")} if isinstance(_ol, dict) and _ol else None),
                linear=True)
        except Exception:                                  # noqa: BLE001
            usage, unit = None, None
        if unit == "kg" and usage:
            return round(float(usage) * mult * (1.0 + waste), 4), "kg"
        # 板件/无截面：长宽厚×密度补重量；仍算不出就报缺口。
        from business_logic.biz_material_class import parse_spec_dims
        L, W, T = parse_spec_dims(spec, p.get("qty"))
        T = float(p.get("thickness_mm") or T or 0)
        if L and W and T:
            # 不能走 weight_kg(volume, mat)：那个只查 CONFIG["density"] 精确键，
            # 查不到会回落钢的 7.85，颗粒板会被算成 72kg。这里按材料名查密度表。
            dens = density_of_material(mat)
            if dens:
                kg = float(L) * float(W) * T * _density_factor(dens)
                if kg:
                    return round(float(kg) * mult * (1.0 + waste), 4), "kg"
        return None
    return None


def compute_part_usage(p):
    """【强制重算】按 规格/几何 + 综合损耗率 现算用量 —— **不采信 part['usage']**。

    与 build_tree 同口径：用量 = 用量基准 ×(1+综合损耗率)，损耗率分项优先、回落全局。
    · **组件(部件/标准件/工序件)：用量 = 装配件数（整数件），不是几何净重。**
      几何净重是 weight_kg / 原材料行 的概念，绝不算成 kg 冒充用量。实测旧逻辑把
      工序件/部件/标准件 全部喂给 usage_breakdown → 返回上千 kg（如 立柱板下料图
      2328 kg），与 ERP 的 PCS 口径冲突，页面「工序件用量」完全失真。用户 2026-10-11
      明确：工序件用量就是 1（件）。故任何非「原材料」的组件一律走件数口径。
    · **原材料行优先走「截面形状公式」**（2026-10-11 用户口径）：
      板件 panel → 长×宽(m²)，不乘密度；圆管 round_tube / 矩形管 rect_tube / 圆棒
      round_stock → 按截面积×长×ρ 算净重 kg。形状由「父部件规格」判（材料库
      spec_shape 仅兜底），查不到形状（规格缺截面参数）才回落原 体积→质量 口径。"""
    cat = str(p.get("category") or "")
    # ★ 2026-10-17 家居物料分类量算（PRD《几何量算规则重构 V2》P0）：
    #   在金属截面公式**之前**先判家居物料类型（板材→m² / 线性→m / 计数→件）。
    #   家居件规格是自然语言（「含内部搁挡结构」），金属那套「父规格解析截面」
    #   第一步就断 → 曾出现 柜体报「找不到m²用量」、层板 0kg。
    #   安全性：材质命中金属牌号一律放行（biz_material_class 内部排除），
    #   金属件判定路径一行不动 —— 零回归。开关见 CONFIG.home_material.enabled。
    # ★ 2026-11-24 用户实报「封边条 1.05.01.0770 数量 1.88、用量却是 0.4542 平方」：
    #   usage_locked 是派生层按几何算准后打的人工锁（封边=见光边总长 m、型材=m），
    #   也包括采购叶子按明细表件数锁定的「8 件、4 个」。
    #   compute_part_usage 之前无条件按板面面积重算，把 1.88m 覆盖成宿主板的 0.4542m²，
    #   同一行出现「数量 1.88 / 用量 0.4542 / 单位平方」三个口径。锁定行必须原值返回。
    #   ★ 2026-12-01（BTT1174 实报「0.0001 平方」）：旧判断只放行 m/m2/kg，
    #     按件锁定的 piece 会被跳过，继续把 1/4"x9.7x15 当板面积算成 0.0001m²。
    #     锁定就是「不再重算」，与单位无关，故这里只校验有值，不再限定量纲。
    #   ★ 2026-12-01（判定规则统一入口）：`_qty_src=detail` 是「明细数量自动锁」，
    #     不是人工锁；规则显式选了面积/长度/重量时可以覆盖它。人工/几何锁仍优先。
    _um = _usage_mode_of(p)
    _auto_detail_lock = bool(_um and str(p.get("_qty_src") or "") == "detail")
    _is_mat_row = (cat in ("材料", "原材料")
                   or str(p.get("kind") or "").strip() in ("mat", "material"))
    if _is_mat_row and p.get("usage_locked") and not _auto_detail_lock:
        _raw_u = p.get("usage")
        _raw_uu = str(p.get("usage_unit") or p.get("unit") or "").strip()
        if _raw_u not in (None, "", 0) and _raw_uu:
            try:
                return float(_raw_u), _raw_uu
            except (TypeError, ValueError):
                pass
    # ★ 2026-12-01（用户口径「在判定规则里统一设置用量计算方式」）：
    #   命中规则且显式配了「用量计算」→ 按规则口径算，覆盖后面的类型/几何自动判。
    #   配了但算不出（缺长宽/密度）就报缺口，不静默回退到另一种口径。
    if _um:
        _r = _usage_by_mode(p, _um)
        return _r if _r is not None else (None, "")
    if _home_material_enabled():
        try:
            _hm = _home_material_usage(p)
            if _hm is not None:
                _u, _unit = _hm
                _w = waste_rate_for(str(p.get("material") or ""), p)
                # ★ 2026-11-24（门板合并为一行 qty=2 后的耗量口径）：
                #   分析材料行把**宿主件数**写在 `_host_qty`（不写 qty —— qty 在
                #   BOM 页会被归成用量，不能再拿来乘）；几何量是单件面积/长度，
                #   这里只对派生材料行按 _host_qty 放大。旧行没有 _host_qty 不动。
                _mq = 1.0
                if _is_derived_material_row(p):
                    try:
                        _mq = float(p.get("_host_qty") or 1)
                    except (TypeError, ValueError):
                        _mq = 1.0
                    if _mq <= 0:
                        _mq = 1.0
                if _unit == "m2":
                    return round(float(_u) * _mq * (1.0 + _w), 6), "m2"
                if _unit == "m":
                    return round(float(_u) * _mq * (1.0 + _w), 4), "m"
                return _u, _unit
        except Exception:                                  # noqa: BLE001
            pass                                            # 判定失败走原逻辑，绝不阻断
    # ★ 2026-11-13（用户红标注「侧板和子件的数据反了」）：
    #   派生材料行（_selfmat / _mat_of / category=材料）问的是「这件产品要用多少**料**」，
    #   用量必须按材料的耗量口径给（面积 m² / 长度 m / 重量 kg）。
    #   旧口径把它当普通组件走下面的「件数」分支 —— 数值恰好等于宿主件数（侧板 2 件），
    #   界面上就成了「母件的件数跑到材料行、母件的面积留在母件」，看着完全反了。
    #   ⚠ 这里**只**改材料行，宿主件的口径不动（宿主计价/推 ERP 仍按原口径）。
    if _is_derived_material_row(p):
        # ★ 2026-12-01（BTT1174 实报「方管用量 0.0008 平方」）：材料行如果带明细表
        #   下料长度，管/棒/型材按下料长度计米，不能再把截面包围盒面积当 m²。
        #   明细表数量仍是件数，不能拿来乘成面积；这里只用长度 × 件数。
        _cut = 0.0
        try:
            from common.net_dims import _cut_length_of as _cl
            _cut = float(_cl(p) or 0.0)
        except Exception:                                  # noqa: BLE001
            _cut = 0.0
        if _cut > 0:
            try:
                from business_logic.biz_part_type import linear_type_word as _ltw2
                _lin2 = bool(_ltw2(p.get("name")) or _ltw2(p.get("part_type")))
            except Exception:                              # noqa: BLE001
                _lin2 = any(w in str(p.get("name") or "") for w in ("管", "棒", "型材", "角钢", "钢缆"))
            if _lin2:
                _q2 = 1.0
                try:
                    _q2 = float(p.get("qty") or 1)
                except (TypeError, ValueError):
                    _q2 = 1.0
                return round(_cut / 1000.0 * max(_q2, 0.0), 4), "m"
        _ma = parse_plate_area_m2(_effective_spec(p))     # 单件板面面积（与宿主同一几何口径）
        if not _ma:
            # ★ 2026-12-04（BTT1174 实报「HR鐵板 2.0 用量=2 件」）：
            #   圆片 `Ø44x2.0` 的 parse_plate_area_m2 恒返回 None（圆料不算板面积），
            #   材料行就退到下面「按件」分支 —— 推 ERP 时按 2 平方米领料（实际 0.003㎡）。
            #   圆片按 π·(D/2)² 计，再乘宿主件数（_host_qty 优先，回落 qty）。
            _ma = _circle_disc_area_m2(_effective_spec(p), p)
            if _ma:
                _mq = 0.0
                for _k in ("_host_qty", "qty"):
                    try:
                        _mq = float(p.get(_k) or 0)
                    except (TypeError, ValueError):
                        _mq = 0.0
                    if _mq > 0:
                        break
                _ma = float(_ma) * (_mq if _mq > 0 else 1.0)
        if _ma:
            # 与宿主行（家居量算）同一精度：面积先按 4 位小数取，再放大损耗，
            # 否则同一块板会在母件/材料行显示成 0.5642 / 0.5643 两个数。
            _mw = waste_rate_for(str(p.get("material") or p.get("_declared_material") or ""), p)
            return round(round(float(_ma), 4) * (1.0 + _mw), 6), "m2"
    # ★ 组件：用量＝装配件数（整数件），几何净重由 weight_kg / 原材料行承担，
    #   绝不混进用量列（否则 工序件显示 2328 kg、部件显示几十 kg，全错）。
    if cat != "原材料":
        return float(p.get("qty") or 1), "piece"
    # —— 原材料：走截面形状公式（板件 m² / 管·棒 kg）——
    mat = str(p.get("material") or "").strip()
    if mat:
        spec = str(p.get("spec") or "").strip()
        seg0 = (_composite_material_segs(mat) or [mat])[0] if mat else mat
        ol = p.get("outline_mm") or {}
        geom = ({"L": ol.get("L"), "W": ol.get("W"), "th": p.get("thickness_mm")}
                if ol else None)
        # ★ 2026-10-21：棒/管/型材行必须带 linear 锁重算（否则重算路径再次把
        #   L×Ø 规格按两维判成板、按 m² 计 0.00）。判定读行上 part_type/名称。
        try:
            from business_logic.biz_part_type import linear_type_word as _ltw
        except Exception:                                      # noqa: BLE001
            _ltw = None
        _lin = bool(_ltw and (_ltw(p.get("part_type")) or _ltw(p.get("name"))))
        usage, unit, shape, note = shape_usage_for(spec, seg0, geom=geom,
                                                   linear=_lin)
        if unit == "m2":
            _waste = waste_rate_for(mat, p)
            return round(float(usage) * (1.0 + _waste), 6), "m2"
        if unit == "kg":
            _waste = waste_rate_for(mat, p)
            return round(float(usage) * (1.0 + _waste), 4), "kg"
        # unit None：截面形状判不出（规格缺 D/t/L 或材料库未配 spec_shape）。
        # 已知金属型材（板/管/棒）绝不能冒充「件数」——显式缺口，由上层标 size_gap_reason；
        # 尼龙66/TPR 等按件数的非金属则回落原 体积→质量 口径（规格不全即按件数）。
        if seg0 in _SHAPE_METAL_SET:
            return None, ""
        # 非金属/无 spec_shape → 回落原口径
    try:
        ub = usage_breakdown(p)
    except Exception:
        return None, ""
    _waste = waste_rate_for(p.get("material", ""), p)      # 分项优先，回落全局
    w_total = ub["w_basis"] * (1.0 + _waste)
    if ub["basis_mm3"] and ub["basis_mm3"] > 0:
        try:
            val, uu = material_db().usage_qty(p, w_total, None)
        except Exception:
            val, uu = None, ""
        if val is None:
            val, uu = ub["basis_mm3"], "mm³"
        return val, (uu or "kg")
    return float(p.get("qty") or 1), "piece"
def _calc_part_usage(p):
    """写库兜底算用量（与 build_tree / 回填脚本同口径）。

    · **usage_locked=1**（界面人工改过用量）→ 采信原值，单位取 usage_unit；
    · 否则一律重算 —— 历史 bug：只要库里有 usage 就无条件采信，导致
      「改了综合损耗率 / 改了规格，重新算价金额纹丝不动」。
      现在只有人工修订过的用量才是权威值，其余跟随当前主数据与费率现算。"""
    raw = p.get("usage")
    if p.get("usage_locked") and raw not in (None, "", 0):
        try:
            return float(raw), (p.get("usage_unit") or p.get("purchase_unit") or "")
        except (TypeError, ValueError):
            pass
    return compute_part_usage(p)
REF_TABLE_SQL = {
    "material_density": "SELECT match_key, density FROM material_density",
    "unit_alias":       "SELECT alias, unit FROM unit_alias",
}
def db_read_ref(table):
    """读一张引用/配置表，返回 list[dict]（列名 → 值）。界面渲染 + reload 共用。"""
    eng = _erp_engine()
    from sqlalchemy import text
    with eng.connect() as c:
        rows = c.execute(text(REF_TABLE_SQL[table])).mappings().all()
    return [dict(r) for r in rows]
def _ref_fallback():
    """连不上库时：从 common/db_seed.py 内嵌常量兜底（该文件 = 唯一数据源 + 建表灌数脚本）。"""
    import importlib.util
    p = os.path.join(_ROOT, "common", "db_seed.py")
    if not os.path.isfile(p):
        return None
    try:
        spec = importlib.util.spec_from_file_location("cad_bom_seed", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return {
            "density":           dict(mod.REF_DENSITY),
            "fastener_keywords": list(mod.REF_FASTENER),
            "material_alias":    dict(mod.REF_MATERIAL_ALIAS),
            "process_alias":     dict(mod.REF_PROCESS_ALIAS),
            "unit_alias":        dict(mod.REF_UNIT_ALIAS),
            "unit_label":        dict(mod.REF_UNIT_LABEL),
        }
    except Exception as e:
        print(f"[警告] 读取离线兜底数据失败（{e}）")
        return None
def _ref_from_master():
    """从物料库 / 工艺明细派生归一词典（材质别名、工序别名不再单独建表）。

    2026-10-21 用户口径：材质别名就是物料库、工序别名就是 routing_detail 的标准
    工序名。故：
      · 材质别名 = material_master.name → match_key（重名跳过，避免二义）；
      · 工序别名 = routing_detail 的标准工序名自映射。
    内置 REF_MATERIAL_ALIAS / REF_PROCESS_ALIAS 作为覆盖层（Q235B / 45# / CNC
    这类图纸写法无法从主数据名反推，必须保留）。
    连不上库 / 表不存在 → 返回 {}，由内置默认兜底。
    """
    if not CONFIG["erp"].get("connection"):
        return {}
    try:
        from sqlalchemy import text
        with _erp_engine().connect() as c:
            names = c.execute(text("SELECT match_key, name FROM material_master")).all()
            procs = [r[0] for r in c.execute(text(
                "SELECT DISTINCT proc_name FROM routing_detail")).all()]
    except Exception as e:                                    # noqa: BLE001
        print(f"[警告] 从物料库/工艺明细派生归一词典失败（{e}），用内置默认")
        return {}
    by_name, dup = {}, set()
    for key, name in names:
        key, name = str(key or "").strip(), str(name or "").strip()
        if not key or not name:
            continue
        if name in by_name and by_name[name] != key:
            dup.add(name)
        else:
            by_name[name] = key
    for name in dup:                       # 同名多键 → 保留原样，交给内置别名
        by_name.pop(name, None)
    return {"material_alias": by_name,
            "process_alias": {str(p).strip(): str(p).strip()
                              for p in procs if str(p or "").strip()}}


def reload_ref_data():
    """把 6 项引用/配置灌进运行时缓存：
    CONFIG["density"] / CONFIG["fastener_keywords"] / CONFIG["material_alias"] /
    CONFIG["process_alias"] / _UNIT_ALIAS / _UNIT_LABEL。

    数据来源（2026-10-21 三张冗余别名表已删除）：
      · material_density / unit_alias —— 连库时查表，连不上用 db_seed 内置兜底；
      · fastener_keywords —— db_seed.REF_FASTENER（关键词即紧固件本身的词）；
      · material_alias —— 物料库 name→match_key + db_seed.REF_MATERIAL_ALIAS；
      · process_alias —— routing_detail 标准工序名 + db_seed.REF_PROCESS_ALIAS。
    内置别名作为覆盖层，保证 Q235B / 45# / CNC 等图纸写法仍能归一。
    `unit_label` 表已删除：单位显示名 = db_seed.REF_UNIT_LABEL 内置默认，
    再按 `unit_alias` 反查补齐（cm→厘米 之类的别名补充）。"""
    global _UNIT_ALIAS, _UNIT_LABEL
    seed = _ref_fallback() or {}
    data = {"density": dict(seed.get("density") or {}),
            "fastener_keywords": list(seed.get("fastener_keywords") or []),
            "material_alias": dict(seed.get("material_alias") or {}),
            "process_alias": dict(seed.get("process_alias") or {}),
            "unit_alias": dict(seed.get("unit_alias") or {})}
    if CONFIG["erp"].get("connection"):
        try:
            data["density"] = {r["match_key"]: float(r["density"])
                               for r in db_read_ref("material_density")}
            data["unit_alias"] = {r["alias"]: r["unit"] for r in db_read_ref("unit_alias")}
        except Exception as e:
            print(f"[警告] 读取引用配置表失败（{e}），改用离线兜底数据")
        derived = _ref_from_master()
        # 先铺主数据派生项，再用内置映射覆盖（内置优先）
        data["material_alias"].update(derived.get("material_alias") or {})
        data["material_alias"].update(seed.get("material_alias") or {})
        data["process_alias"].update(derived.get("process_alias") or {})
        data["process_alias"].update(seed.get("process_alias") or {})
    labels = dict(seed.get("unit_label") or {})
    # ★ 2026-11-05：unit_alias 表是权威数据源，必须覆盖 db_seed 的兜底值。
    # 同时兼容三层输入：
    #   ① 内部键（piece/m2/kg）—— norm_unit 直接返回；
    #   ② ERP funitcode（S99/PCS/SET）—— norm_unit 转成小写 s99/pcs/set；
    #   ③ 中文别名（公斤/平方米）—— 有人直接传进来也能显示自己。
    # 每个 unit 生成 4 个 keys（原值/小写/大写 + alias 自反），确保任何口径输入都能命中。
    for alias, unit in data["unit_alias"].items():
        alias, unit = str(alias).strip(), str(unit).strip()
        if not unit:
            continue
        labels[unit] = alias                  # S99 → PCS 这类 ERP 原始值
        labels[unit.lower()] = alias           # s99 → PCS（norm_unit 小写后的 key）
        labels[unit.upper()] = alias           # 保险（unit 已是大写时同值）
        if alias and alias != unit:
            labels.setdefault(alias, alias)    # 中文名自反（万一有人直接传"公斤"）
    # ★ ERP funitcode→funitname 覆盖层（2026-11-05 新增 / 2026-11-06 改存储）：
    # 读 erp_dict_unit（自同步自 ADM009_FrmUnit）拿 funitcode=S99 → funitname="个" 这类
    # ERP 原生中文映射。优先级**最高**，覆盖 unit_alias 里 alias="PCS" 这种脏行。
    # 例：S99→"PCS"（unit_alias 脏行）被覆盖成 S99→"个"（erp_dict 正确）。
    # ★★ 2026-11-06：数据源从 data/erp_dict.db（SQLite）改为 SQL Server 的
    #    erp_dict_unit 表（business_logic/biz_erp_dict.py 统一读写）。不再有 .db 文件。
    try:
        from business_logic import biz_erp_dict as _dict
        import re as _re
        for _fc, _fn in (_dict.unit_code_to_name() or {}).items():
            _fc, _fn = str(_fc).strip(), str(_fn).strip()
            if not _fc or not _fn:
                continue
            # ★ 防御：funitname 不是中文/不是 ERP 真正的中文含义 → 跳过（交给下方硬编码兜底）
            if not _re.search(r"[\u4e00-\u9fff]", _fn) and _fn.upper() == _fc.upper():
                # funitcode="S99", funitname="PCS"（脏：别名 funitname 是另一个 funitcode）
                # funitcode="PCS", funitname="个"（正确：中文）
                continue
            labels[_fc] = _fn
            labels[_fc.lower()] = _fn
            labels[_fc.upper()] = _fn
            labels.setdefault(_fn, _fn)
    except Exception:                       # noqa: BLE001 离线兜底不阻断
        pass
    # ★ 最终硬编码兜底（2026-11-05）：处理 ERP 单位脏行。
    # ADM009_FrmUnit 里 S99 的 funitname 是 "PCS"（英文别名），不是 ERP 真实中文"个"。
    # 这类 ERP 内部脏数据在同步时无法分辨，最终由业务侧已知正确映射覆盖。
    _FINAL_UNIT_FIX = {
        # funitcode(any case) → 中文显示名
        "s99": "个",      # ERP 内部"个"的编码（funitname 脏为 PCS）
        "pcs": "个",      # PCS 是 S99 的别名，funitname="个"（正确但覆盖冗余）
    }
    for _k, _v in _FINAL_UNIT_FIX.items():
        labels[_k.lower()] = _v
        labels[_k.upper()] = _v
        labels[_k] = _v
        labels.setdefault(_v, _v)
    CONFIG["density"].clear();        CONFIG["density"].update(data["density"])
    CONFIG["fastener_keywords"] = list(data["fastener_keywords"])
    CONFIG["material_alias"].clear(); CONFIG["material_alias"].update(data["material_alias"])
    CONFIG["process_alias"].clear();  CONFIG["process_alias"].update(data["process_alias"])
    _UNIT_ALIAS = dict(data["unit_alias"])
    _UNIT_LABEL = labels
    # norm_unit / unit_label 的消费方在 bom_units，必须同步到那个模块（原地更新，
    # 保住其它模块导入时拿到的 dict 引用）
    import backend.bom_units as _bu
    _bu._UNIT_ALIAS.clear(); _bu._UNIT_ALIAS.update(_UNIT_ALIAS)
    _bu._UNIT_LABEL.clear(); _bu._UNIT_LABEL.update(_UNIT_LABEL)
    # ★ 2026-11-07（审计第 10 项）：灌「ERP 编号 → 量纲」映射。
    #   unit_alias 按新口径存编号（卷→S021），而量纲表键是中文/英文形态词 →
    #   dim_of("卷") 在 bom_units 侧返回 None、与 common.units/biz_geom_gate 分叉。
    #   编号本身无量纲语义，但「编号 → 中文名 → 量纲」这条链可靠（erp_dict_unit
    #   是权威编号字典：S021→卷），故在这里把链子接上。
    _inject_code_dim()
    out = {k: len(v) for k, v in data.items()}
    out["unit_label"] = len(_UNIT_LABEL)
    return out


def _inject_code_dim():
    """构建并注入「ERP 编号 → 量纲」映射。

    数据源：erp_dict_unit（funitcode → funitname，权威编号字典）
          + unit_alias（alias → unit，本地补充映射）
    链路：编号 → 中文名 → 静态量纲表（common.units.UNIT_DIM）
    量纲表里没有的名字（如 ERP 专有量词 把/版/棵）不猜，量纲留空 →
    dim_of 返回 None，由调用方按「未知单位」上报缺口。
    """
    from common.units import (UNIT_DIM as _SD, DIM_BASE as _DB,
                              norm_unit as _nu, set_code_dim, set_code_unit,
                              dim_of_name)
    code2name = {}
    try:
        from business_logic import biz_erp_dict as _dict
        code2name = {str(k).strip(): str(v).strip()
                     for k, v in (_dict.unit_code_to_name() or {}).items()
                     if str(k).strip() and str(v).strip()}
    except Exception:                       # noqa: BLE001 离线兜底不阻断
        code2name = {}

    mapping = {}
    for code, name in code2name.items():
        # 名称 → 量纲必须过静态 ALIAS（「升」→l、「毫升」→ml，量纲表里没有中文原键）
        d = dim_of_name(name)
        if d:
            mapping[code] = d
    # 中文名本身能直接查到量纲的，也登记（覆盖 erp_dict_unit 缺行的情况）
    for alias, unit in _UNIT_ALIAS.items():
        a = str(alias).strip()
        u = str(unit).strip()
        d = dim_of_name(a)
        if d and u:
            mapping.setdefault(u, d)

    # ★ 2026-11-07：同时注入「编号 → 内部规范单位」，修编号化后同量纲换算失效。
    #   只登记在 DIM_BASE 里**有基准值**的内部键（l/ml/kg/m/mm…），
    #   形态单位（张/根/盒）虽属 form 维但基准值恒 1，跨规格换算必须按部件规则，
    #   这里登记也只会在「同量纲兜底」里算出 1:1 —— 故与 rule() 的物料级规则
    #   优先级不变（factor 先查 rule，查不到才走兜底），不会引入 1 张=1㎡ 的错误。
    code_unit = {}
    for code, name in code2name.items():
        k = _nu(name)
        d = _SD.get(k)
        if d and k in _DB.get(d, {}):
            code_unit[code] = k
    for alias, unit in _UNIT_ALIAS.items():
        a, u = str(alias).strip(), str(unit).strip()
        k = _nu(a)
        d = _SD.get(k)
        if d and u and k in _DB.get(d, {}):
            code_unit.setdefault(u, k)
    set_code_unit(code_unit)
    set_code_dim(mapping)
    return mapping


reload_ref_data()
def _norm_mat(m):
    """图纸里的材质经 material_alias 归一到物料库 match_key。"""
    if not m:
        return ""
    return str(CONFIG.get("material_alias", {}).get(m, m)).strip()


# ★ 2026-11-05：材质显示/存储清洗层
# 用户口径「材质只存中文」。ERP 端 fRmQltCode/fRmQltName 字典实施方没配，
# 推 ERP 继续空串（任何非空值都报「材质[xxx]无效」），本地存中文完全安全。
# clean_material_name 负责：任意格式 → 纯中文。
# ★ 2026-11-27 性能：`MaterialDB._norm_name` 建 7.6 万条「名称+厚度」索引时被调
#   12.3 万次，旧版函数内 `re.sub(r"\s+", ...)` 每次都走 re 模块缓存查表；
#   提到模块级预编译（纯字符串归一，语义不变）。
_WS_RE = re.compile(r"\s+")


_MATERIAL_CODE_RE = re.compile(r'[()（）\[\]【】]\s*[A-Za-z][A-Za-z0-9/\-_]*\s*[()（）\[\]【】]')  # (ECO18) [PB18] 【MDF18】
_MATERIAL_PURE_CODE_RE = re.compile(r"^[A-Za-z]+\d{0,6}[A-Za-z]*$")        # 纯编码检测：ECO18/PB18/304 等
_MATERIAL_BANG_RE = re.compile(r"[!！]")
_MATERIAL_PURE_NUM_RE = re.compile(r"^\d+$")                              # 纯数字：1 / 3500200015 (ERP 品号)
_MATERIAL_FOREIGN_RE = re.compile(r"^[A-Za-z][A-Za-z\-/]*$")              # 纯英文：Washer / Pipe / Nut

# ★ 2026-11-06 硬编码英文→中文（物料库里 name 就是英文，且不属于业内牌号的）
_MATERIAL_EN2CN = {
    "washer": "垫圈",
    "pipe": "管材",
    "nut": "螺母",
    "bolt": "螺栓",
    "screw": "螺丝",
    "cover": "盖板",
    "guide": "导轨",
    "roller": "滚轮",
}


_KEY2ALIAS_CACHE = {"sig": None, "val": {}}


def _build_key2alias():
    """构建 material_alias 的反向字典（key→含中文的 alias）。

    只有当某个 key 存在含中文的 alias 时才做反向映射，避免 Q235 被反向映射
    成 Q235A（都是英文牌号互映射没意义）。含中文的别名（生态板/刨花板/不锈钢）
    才是用户想看的显示名。

    ★ 2026-11-25 性能：clean_material_name 每行都调本函数，别名表 12 万条时
      单次 0.2~0.3s（一次保存 24 次调用 ≈ 6~7s）。改为按别名表对象签名缓存 ——
      reload_ref_data 换掉 alias2key 字典后签名变，自动重算，不会读旧表。
    """
    alias2key = CONFIG.get("material_alias", {}) or {}
    _sig = (id(alias2key), len(alias2key))
    _c = _KEY2ALIAS_CACHE
    if _c["sig"] == _sig:
        return _c["val"]
    _CN_RE = re.compile(r"[\u4e00-\u9fff]")
    key2aliases = {}
    for a, k in alias2key.items():
        _k = str(k).strip()
        _a = str(a).strip()
        key2aliases.setdefault(_k, []).append(_a)
    key2alias = {}
    for _k, _aliases in key2aliases.items():
        _cn = [a for a in _aliases if _CN_RE.search(a)]
        if _cn:
            key2alias[_k] = _cn[0]
    _c["sig"] = _sig
    _c["val"] = key2alias
    return key2alias


def clean_material_name(raw):
    """材质值 → 纯中文显示名。任意格式输入，统一输出中文或业内通用牌号。

    处理规则（按优先级）：
      ① 空 → ""
      ② material_alias 反向字典命中（key→含中文的 alias）→ 直接返回中文
      ③ 纯数字（解析脏值或 ERP 品号）→ 物料库反查中文名；反查不到返回 ⚠脏值
      ④ 纯英文（非业内牌号）→ _MATERIAL_EN2CN 硬编码译；译不到保留
      ⑤ 去掉括号里的编码："生态板 18mm 免漆 (ECO18)" → "生态板 18mm 免漆"
      ⑥ 拆分"编码 中文"格式："ECO18 18mm 免漆" → 保留中文描述
      ⑦ 其余原样返回（316L/Q235 等业内通用牌号保留）

    注意：此函数只处理本地显示/存储。推 ERP 时材质字段继续传空串（ERP
    字典没配，任何值都报「材质[xxx]无效」）。
    """
    if not raw:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    # ① material_alias 反向字典（含中文的 alias → 中文）
    key2alias = _build_key2alias()
    if s in key2alias:
        return key2alias[s]
    # ② 纯数字：ERP 品号（反查物料库中文名）/ 业内牌号（304/316 保留）/ 脏值过滤
    if _MATERIAL_PURE_NUM_RE.match(s):
        if s in key2alias:
            return key2alias[s]
        try:
            row = material_db().rows.get(s)
            if row:
                nm = str(row.get("name") or "").strip()
                if nm and nm != s and any("\u4e00" <= ch <= "\u9fff" for ch in nm):
                    return nm                            # ✅ ERP 品号反查成功
                # name 就是 key 本身 → 业内牌号？还是脏值？
                # 区分：短纯数字（≤2 位）且物料库也只是裸数字名 → 序号脏值
                if len(s) <= 2 and _MATERIAL_PURE_NUM_RE.match(nm or ""):
                    return ""                            # ❌ 序号类脏值
                return s                                # 316/304 等业内牌号保留
        except Exception:                               # noqa: BLE001
            pass
        # 物料库查不到 → 脏值（解析把序号写进材质）
        return ""
    # ③ 纯英文 → 硬编码译（非业内牌号的才译；316L/Q235/ECO18 等在字典里已命中）
    if _MATERIAL_FOREIGN_RE.match(s) and len(s) <= 20:
        low = s.lower()
        if low in _MATERIAL_EN2CN:
            return _MATERIAL_EN2CN[low]
    # ④ 去掉括号/方括号/中文括号里的编码
    s = _MATERIAL_CODE_RE.sub("", s)
    s = _MATERIAL_BANG_RE.sub("", s).strip()
    # ⑤ "编码 描述"：首词是纯编码且后面有内容 → 保留后半段
    parts = s.split()
    if len(parts) >= 2:
        head = parts[0]
        if _MATERIAL_PURE_CODE_RE.match(head):
            rest = " ".join(parts[1:]).strip()
            if rest:
                s = rest
    return s.strip()
def _usage_env():
    """打包引擎依赖门面（SimpleNamespace），供 business_logic.biz_usage_calc 调用。

    ★ 2026-10-16 新增：算料规格需在「图纸规格解析不出」时回落物料库规格备注
      （_effective_spec）——biz 模块不能自己 import 引擎（会得到第二份引擎副本，
      见 _gap_env 说明），故由引擎侧入口显式注入本实例的部件。
    未注入（诊断脚本直调 biz 模块）时 biz 侧跳过回落，行为与改动前一致。
    """
    import types
    return types.SimpleNamespace(
        CONFIG=CONFIG, material_db=material_db, _norm_mat=_norm_mat,
        parse_spec=parse_spec, _effective_spec=_effective_spec)
def _geom_area_to_mass_factor(part, mat):
    """面积→质量的几何推导换算系数：返回 (factor, note)；推不出返回 (None, 原因)。

    factor 方向与 UnitDB.factor 一致：1 kg = factor m²。
    kg/m² = 厚度(mm) × 密度(g/cm³)（数值相等：1mm×1g/cm³ = 1kg/m²）。
    厚度依次取 part.thickness_mm → outline_mm → 规格串末位尺寸(≤100mm，防 'L≤3000' 注释)；
    密度走 density_of_material（先物料库后物理常数表）。推不出绝不按 1:1 蒙。"""
    t = part.get("thickness_mm")
    try:
        t = float(t) if t is not None else None
    except (TypeError, ValueError):
        t = None
    if not t or t <= 0:
        om = part.get("outline_mm") or {}
        if isinstance(om, dict):
            for _k in ("thickness_mm", "T", "t"):
                if om.get(_k):
                    try:
                        t = float(om[_k]); break
                    except (TypeError, ValueError):
                        continue
    if not t or t <= 0:
        _nums = re.findall(r"\d+(?:\.\d+)?", str(part.get("spec") or ""))
        if _nums:
            try:
                _last = float(_nums[-1])
                if 0 < _last <= 100:
                    t = _last
            except ValueError:
                t = None
    if not t or t <= 0 or t > 100:
        return None, "取不到板厚(<=100mm)"
    dens = density_of_material(_norm_mat(mat or ""))
    try:
        dens = float(dens) if dens is not None else None
    except (TypeError, ValueError):
        dens = None
    if not dens or dens <= 0:
        return None, "取不到密度"
    kg_per_m2 = t * dens
    f = 1.0 / kg_per_m2
    return f, f"几何推导 1kg={f:.6g}m2（{t:g}mm×{dens:g}g/cm3，非物料级系数）"
def _part_count_to_mass_factor(part, mat, tu):
    """计数→质量的【按件】推导换算系数：返回 (factor, note)；推不出返回 (None, 原因)。

    factor 方向与 UnitDB.factor 一致：1 <tu 质量单位> = factor <计数单位>。
    单件重 = 该部件【自身规格】体积 × 密度：
      体积依次取 geom_volume_mm3 → parse_spec(三维) → _fastener_volume_mm3(M*d 紧固件)；
      密度走 density_of_material（先物料库后物理常数表）。
    ★ 2026-10-13：坚决不用物料级系数——「1kg=N 件」是把某一件的重量套到同料所有件上：
      316 的 49.86 来自丝杆 20g，M6 螺钉/套筒照着算即数千倍错价，且跨图纸复用污染更大。
      部件自身规格算不出单件重 → 返回 None，交数据缺口上报（绝不静默估价）。
    """
    vol = part.get("geom_volume_mm3")
    try:
        vol = float(vol) if vol is not None else None
    except (TypeError, ValueError):
        vol = None
    if not vol or vol <= 0:
        # ★ 2026-10-16：规格回落物料库规格备注（_effective_spec，用户口径）
        _sp = _effective_spec(part)
        vol = parse_spec(_sp or "")
    if not vol or vol <= 0:
        vol = _fastener_volume_mm3(_effective_spec(part) or "")
    if not vol or vol <= 0:
        return None, "取不到单件规格体积(规格串无三维/非紧固件写法)"
    dens = density_of_material(_norm_mat(mat or ""))
    try:
        dens = float(dens) if dens is not None else None
    except (TypeError, ValueError):
        dens = None
    if not dens or dens <= 0:
        return None, "取不到密度"
    w = vol * _density_factor(dens)
    if not w or w <= 0:
        return None, "单件重算不出"
    tu_n = norm_unit(tu)
    kg_per_tu = _DIM_BASE["mass"][tu_n] / _DIM_BASE["mass"]["kg"]
    f = kg_per_tu / w
    return f, f"按件推导：单件重 {w:.4f}kg（部件自身规格体积×密度）"
def _part_ai_conv(part, u, pu):
    """AI 补缺给出的【部件级】换算系数（1 pu = N u）；没有/不可用返回 None。

    ★ 2026-10-16 用户口径：用量单位 ≠ 采购单位时的换算关系也让 AI 补充
    （_ai_supplement_bom 的 unit_fixes → part["conv_unit"]/["conv_factor"]），
    不让用户手工维护 unit_conversion。

    只作**部件级兜底**（仅本行生效、绝不落物料级系数）：计数↔质量的物料级
    系数会把某一件的单件重套到同料所有件上（316=49.86 事故，2026-10-13 明令
    禁止）。采用条件：conv_unit 与当前采购单位一致，factor 为正数。
    """
    cu = norm_unit(part.get("conv_unit") or "")
    if not cu or cu != norm_unit(pu):
        return None
    try:
        cf = float(part.get("conv_factor"))
    except (TypeError, ValueError):
        return None
    return cf if cf > 0 else None
def _effective_spec(part):
    """算料用的规格串（★ 2026-10-16 用户口径：材料的规格取物料库的规格备注）。

    顺序：① 图纸规格能解析出体积 → 用图纸规格（确定性数据优先，不覆盖）；
          ② 图纸规格解析不出 → 取物料库该材料 spec_note（规格备注）里的三维
             尺寸段；③ 都没有 → 原样返回图纸规格（下游照旧报缺口）。

    只回落三维段，绝不把备注里的价格/数量数字当尺寸（假体积比缺数据更危险）。
    ★ 2026-10-30：三维尺寸段提取收拢到 spec_geom.first_dim_triple（唯一实现）。
    """
    sp = str(part.get("spec") or "").strip()
    if parse_spec(sp) is not None:
        return sp
    try:
        mat = _norm_mat(part.get("material") or "")
        _k = material_db()._resolve(mat, name=part.get("name",""), thickness_mm=part.get("thickness_mm"))
        row = material_db().rows.get(_k) or {}
        note = str(row.get("spec_note") or "")
        _seg = first_dim_triple(note)
        if _seg:
            if parse_spec(_seg) is not None:
                return _seg
    except Exception:                                        # noqa: BLE001
        pass
    return sp
def _sheet_area_m2(row):
    """整张板材的面积(m²)：物料库长/宽(mm) 优先，回退 spec_note 的三维段（如 2440*1220*16）。

    ★ 2026-11-28（用户实报「选材料有尺寸和价格，没带回树表」）：板材按张计价、
    用量按平方米，换算表里没有「1张=?㎡」时材料费恒 0。板材的整张尺寸就在物料库
    （2440*1220），用它换算是确定性数据，不是猜。取不到尺寸返回 None，
    上层照旧报「缺换算 m²→张」，绝不按 1:1 静默计价。"""
    try:
        _l = float(row.get("length_mm") or 0)
        _w = float(row.get("width_mm") or 0)
    except (TypeError, ValueError):
        _l = _w = 0.0
    if not (_l > 0 and _w > 0):
        _seg = first_dim_triple(str(row.get("spec_note") or ""))
        if _seg:
            try:
                _l, _w = [float(x) for x in re.split(r"[xX×*＊]", _seg)[:2]]
            except (TypeError, ValueError):
                _l = _w = 0.0
    if _l > 0 and _w > 0:
        _a = (_l / 1000.0) * (_w / 1000.0)
        return _a if _a > 0 else None
    return None
def _waste_ratio(part, w_total):
    """下料损耗放大系数 = w_total(含损耗基准重量kg) ÷ 净基准重量kg。
    推不出净重（无体积/密度）或比值异常(0.5~3 之外)时返回 1.0 —— 不放大也不猜。
    ★ 阶段二：正文见 business_logic.biz_usage_calc._waste_ratio（本函数为兼容入口）。"""
    from business_logic.biz_usage_calc import _waste_ratio as _impl
    return _impl(part, w_total, CONFIG)
def infer_material_units(name, category=None):
    """推断物料的用量/采购单位与换算系数（1 个 to_unit = factor 个 from_unit）。
    ★ 阶段二：正文见 business_logic.biz_gap_detect.infer_material_units（本函数为兼容入口）。"""
    from business_logic.biz_gap_detect import infer_material_units as _impl
    return _impl(name, category)
def _fastener_volume_mm3(spec):
    """从紧固件规格串（M6×15、M6*15L、DIN7991-M6X10）抽取「直径×长度」体积(mm³)。
    ★ 阶段二：正文见 business_logic.biz_gap_detect._fastener_volume_mm3（本函数为兼容入口）。"""
    from business_logic.biz_gap_detect import _fastener_volume_mm3 as _impl
    return _impl(spec)
class MaterialDB:
    def __init__(self, sig=None):
        self.conn = CONFIG["erp"]["connection"]
        # key -> {name, density, price, usage_unit, purchase_unit, category, spec_note}
        # price 口径 = 元 / 采购单位
        self.rows = {}
        if not self.conn:
            for m in CONFIG["seed_materials"]:
                self.rows[m["key"]] = dict(m)
        else:
            # ★ 2026-11-27 性能：改用进程级单例 engine（common.db_common.engine）。
            #   旧版每次换代都 create_engine 新建连接池 + 首次登录（实测 ~0.3s），
            #   再 dispose 把池全废；本处 connection 与 db_common.db_url() 同一条串
            #   （已逐字核对），没有串库风险。
            from common import db_common as _dbc
            eng = _dbc.engine()
            # ★ 2026-11-23：物料库是只读索引，用 READ UNCOMMITTED 避免与 ERP 同步
            # 的 UPDATE 行锁互相等待（实测 SELECT 被 LCK_M_S 卡 20s+，甚至被选为
            # 死锁牺牲品）。隔离级别只作用于本次连接，连接回池即复位。
            with eng.execution_options(
                    isolation_level="READ UNCOMMITTED").connect() as c:
                # ★ 2026-11-30（GitHub msgpack）：签名一致的磁盘快照直接跳过全表扫描
                #   （实测 12.3 万行 unpack 0.29s vs DB fetchall 1.94s）。
                _disk_rows = _mdb_disk_load(sig)
                if _disk_rows is not None:
                    self.rows = _disk_rows
                # ★ 2026-11-25 性能：12.3 万行逐行 fetchone 实测 4.8s（cProfile 里
                #   pyodbc fetchone 2.85s + SQLAlchemy Row 包装 0.35s）；改
                #   exec_driver_sql + fetchall 一次取原生行，实测 1.94s。
                #   这是「物料库换代」的固定成本，保存链路每次改单位/单价都会走到，
                #   是「一次保存十几秒」的放大器之一。fetchall 后行对象仍是
                #   pyodbc.Row（len()/下标语义与原 Row 一致，已实测）。
                for row in (() if _disk_rows is not None else
                            c.exec_driver_sql(CONFIG["erp"]["material_sql"]).fetchall()):
                    # row: match_key, name, density, price, price_unit, category,
                    #      usage_unit, purchase_unit, spec_note(2026-10-18 新增)
                    key = row[0]
                    # 兼容老库：没有 usage_unit/purchase_unit 时退回 price_unit
                    legacy = (row[4] or "kg") if len(row) > 4 else "kg"
                    self.rows[key] = {
                        "key": key, "name": row[1],
                        "density": float(row[2]) if row[2] is not None else None,
                        "price": float(row[3]),
                        "price_unit": legacy,
                        "usage_unit": (row[6] if len(row) > 6 and row[6] else legacy),
                        "purchase_unit": (row[7] if len(row) > 7 and row[7]
                                          else (row[6] if len(row) > 6 and row[6] else legacy)),
                        "category": row[5] if len(row) > 5 else "",
                        # ★ 2026-10-18：规格备注（外购件尺寸段的来源；老库/种子行无此列 → ""）
                        "spec_note": (str(row[8]) if len(row) > 8 and row[8] else ""),
                        # ★ 2026-10-21 用户口径：material_code = ERP 物料编码；
                        #   key/match_key = 设计图纸上的编码（BOM 的 material 用它匹配）。
                        "material_code": (str(row[9]) if len(row) > 9 and row[9] else ""),
                        # ★ 2026-11-25：库里这一列到底有没有写编码（NULL 不能拿 match_key
                        #   冒充 ERP 编码，否则「未维护」会被当成已维护）
                        "code_declared": bool(len(row) > 9 and row[9]),
                        # ★ 2026-11-09：std_thickness（标准厚 mm）—— 按名称+厚度匹配物料
                        "std_thickness": (float(row[10]) if len(row) > 10 and row[10] is not None else None),
                        # ★ 2026-11-23：物料库长/宽/高（mm）—— 来自 ERP 主档 fnl/fnw/fnh；
                        #   BOM 材料行净尺寸只读这三列，不读 spec_note/宿主存档尺寸。
                        "length_mm": (float(row[11]) if len(row) > 11 and row[11] is not None else None),
                        "width_mm": (float(row[12]) if len(row) > 12 and row[12] is not None else None),
                        "height_mm": (float(row[13]) if len(row) > 13 and row[13] is not None else None),
                        # ★ 2026-11-27（P2）：fid 随同一次全表扫描带回（索引 14），
                        #   供 common/material_fid.FidIndex 直接复用，免掉第二次全表扫。
                        #   自定义 material_sql 没带该列 → 空串，FidIndex 会自动回退原 SQL。
                        "fid": (str(row[14]) if len(row) > 14 and row[14] else ""),
                        # ★ 2026-12-02（订单 BOM 实报 fgoodscode「M-1」ERP 主档查不到）：
                        #   erp_goods_code = 真在 ERP 申报过的编号；material_code 可能只是
                        #   本地占位行的图纸代号。名称规则只认前者。
                        "erp_goods_code": (str(row[15]) if len(row) > 15 and row[15] else ""),
                        "erp_pushed": bool(len(row) > 16 and row[16]),
                    }
                    # 连库时密度回灌 CONFIG["density"]，供 weight_kg 直接复用
                    if self.rows[key]["density"] is not None:
                        CONFIG["density"][key] = self.rows[key]["density"]
            if _disk_rows is not None:
                # 快照命中时上面循环没跑，补回 density 回灌（与原口径逐字一致）
                for _k, _v in self.rows.items():
                    if _v.get("density") is not None:
                        CONFIG["density"][_k] = _v["density"]
            else:
                _mdb_disk_save(sig, self.rows)
            # 不再 dispose：eng 是进程级共享单例，dispose 会把全服务的连接池废掉
        # 补齐缺省单位字段：**只补种子行** —— 连库装配的行在上面已逐字段显式赋值
        # （usage_unit / purchase_unit / spec_note / material_code / code_declared 全给了），
        # 旧版再对 12.3 万行跑 5 次 setdefault，实测纯浪费 ~0.15s/次换代。
        _seed = CONFIG["seed_materials"] if not self.conn else ()
        for _m in _seed:
            v = self.rows.get(_m.get("key"))
            if not v:
                continue
            v.setdefault("usage_unit", v.get("price_unit", "kg"))
            v.setdefault("purchase_unit", v.get("usage_unit"))
            v.setdefault("spec_note", "")          # 种子行无规格备注 → 空串（键必须存在）
            # 种子/离线行没有 ERP 编码列 → 用 match_key 兜底（本地即 ERP 源时的等价口径）
            v.setdefault("material_code", str(v.get("key") or ""))
            v.setdefault("code_declared", False)
        self.cache = {k: v["price"] for k, v in self.rows.items()}
        # ★ 2026-11-09：按「物料名称 + 标准厚」反查 match_key 索引
        #   key = (name_normalized, thickness_mm) → match_key
        #   BOM 行的 material 字段现在存物料名称（如"多层板"），匹配时带 thickness_mm 查
        self._name_thk = {}
        for _k, _v in self.rows.items():
            _nm = str(_v.get("name") or "").strip()
            _th = _v.get("std_thickness")
            if _nm and _th is not None:
                self._name_thk[(self._norm_name(_nm), float(_th))] = _k

    def apply_patch(self, patches):
        """就地更新内存里的物料行（不重读 12.3 万行整表）。返回实际更新的行数。

        patches = [{"key": <match_key>, "values": {<material_master 列>: 值}}]
        只认 rows 里已有的键、只认下表登记的列；未知键/未知列直接跳过（不猜）。

        ★ 2026-11-25（用户实报「一次保存后端处理这么久，就这点数据」）：
          人工改一条单价/单位，旧实现走 reset_material_db() → 12.3 万行重载 4.8s
          （见 __init__ 注释）；这里只改内存那几行：价格缓存 self.cache 与
          名称厚度索引 _name_thk 同步维护，密度回灌 CONFIG["density"]。
          派生缓存的失效由调用方 patch_material_rows() 递增世代负责 ——
          价格/密度参与派生，世代必须变，但**不需要重读库**。
        """
        _col2field = {
            "name": "name", "density": "density", "price": "price",
            "usage_unit": "usage_unit", "purchase_unit": "purchase_unit",
            "category": "category", "spec_note": "spec_note",
            "material_code": "material_code", "std_thickness": "std_thickness",
            "length_mm": "length_mm", "width_mm": "width_mm", "height_mm": "height_mm",
        }
        _num = ("density", "price", "std_thickness", "length_mm", "width_mm", "height_mm")
        touched = 0
        for p in (patches or []):
            if not isinstance(p, dict):
                continue
            key = str(p.get("key") or "").strip()
            row = self.rows.get(key)
            if not key or row is None:
                continue
            _old_nm = self._norm_name(row.get("name"))
            _old_th = row.get("std_thickness")
            changed = False
            for col, val in (p.get("values") or {}).items():
                field = _col2field.get(str(col))
                if field is None:
                    continue
                if field in _num:
                    if str(val).strip() in ("", "None", "nan", "NaN"):
                        new = None
                    else:
                        try:
                            new = float(val)
                        except (TypeError, ValueError):
                            continue                       # 值坏掉就跳过这一列，不写半截
                    if field == "std_thickness" and new is not None:
                        new = round(new, 2)
                elif field == "material_code":
                    new = str(val or "")
                    row["code_declared"] = bool(new.strip())
                else:
                    new = str(val or "")
                if row.get(field) == new:
                    continue
                row[field] = new
                changed = True
            if not changed:
                continue
            self.cache[key] = row.get("price")
            _new_nm = self._norm_name(row.get("name"))
            _new_th = row.get("std_thickness")
            if _old_nm != _new_nm or _old_th != _new_th:
                if _old_th is not None and self._name_thk.get((_old_nm, float(_old_th))) == key:
                    self._name_thk.pop((_old_nm, float(_old_th)), None)
                if _new_nm and _new_th is not None:
                    self._name_thk[(_new_nm, float(_new_th))] = key
            if row.get("density") is not None:
                CONFIG.setdefault("density", {})[key] = row["density"]
            touched += 1
        return touched

    def add_material_row(self, row):
        """加入一条刚写库的新物料行（不重读 12.3 万行）。

        ★ 2026-11-27（用户实报「加一条物料为什么要等几秒」）：
          material-create 旧路径 reset_material_db() 整表重载 ~3.5s；
          新行只影响它自己，就地插进 rows / price 缓存 / 名称厚度索引即可。
        重复键不覆盖（写库前已查过命中；并发下交给库的唯一键兜底）。
        """
        key = str((row or {}).get("key") or "").strip()
        if not key or key in self.rows:
            return 0
        _unit = str(row.get("price_unit") or row.get("usage_unit") or "件").strip() or "件"
        rec = {
            "key": key,
            "name": str(row.get("name") or key),
            "density": row.get("density"),
            "price": float(row.get("price") or 0),
            "price_unit": _unit,
            "usage_unit": str(row.get("usage_unit") or _unit),
            "purchase_unit": str(row.get("purchase_unit") or _unit),
            "category": str(row.get("category") or ""),
            "sort_code": str(row.get("sort_code") or ""),
            "spec_note": str(row.get("spec_note") or ""),
            "material_code": str(row.get("material_code") or ""),
            "code_declared": bool(str(row.get("material_code") or "").strip()),
            "brand": str(row.get("brand") or ""),
            "finish": str(row.get("finish") or ""),
            "supplier": str(row.get("supplier") or ""),
            "price_basis": str(row.get("price_basis") or ""),
            "std_thickness": row.get("std_thickness"),
            "length_mm": row.get("length_mm"),
            "width_mm": row.get("width_mm"),
            "height_mm": row.get("height_mm"),
            "fid": "",
        }
        self.rows[key] = rec
        self.cache[key] = rec["price"]
        _nm = self._norm_name(rec["name"])
        _th = rec.get("std_thickness")
        if _nm and _th is not None:
            self._name_thk[(_nm, round(float(_th), 2))] = key
        if rec.get("density") is not None:
            CONFIG.setdefault("density", {})[key] = rec["density"]
        return 1

    @staticmethod
    def _norm_name(s):
        return _WS_RE.sub("", str(s or "")).lower()

    def find_by_name_thickness(self, name, thickness_mm=None):
        """★ 2026-11-09：按物料名称 + 厚度找 match_key。

        先精确匹配 (name, thickness)；厚度给不出时退而按名称找唯一行；
        名称匹配多行但厚度为 None → 返回第一个（调用方应提示补厚度）。
        """
        nm = self._norm_name(name)
        if not nm:
            return None
        if thickness_mm is not None:
            try:
                th = round(float(thickness_mm), 2)
                # 精确
                hit = self._name_thk.get((nm, th))
                if hit:
                    return hit
                # 容差 ±0.5mm 找最近
                best, best_diff = None, 999.0
                for (_n, _t), _k in self._name_thk.items():
                    if _n == nm:
                        d = abs(_t - th)
                        if d < best_diff:
                            best_diff, best = d, _k
                if best and best_diff <= 1.0:   # 1mm 容差
                    return best
            except (TypeError, ValueError):
                pass
        # 厚度缺失/不匹配 → 按名称找唯一行
        cands = [_k for (_n, _t), _k in self._name_thk.items() if _n == nm]
        if len(cands) == 1:
            return cands[0]
        return None

    def display_name(self, mat):
        """物料键 → 给人看的名字（物料库 name 列），**只用于显示，不参与计价**。

        ★ 2026-11-02（用户口径「需要显示中文，编号是存在 ERP 编号那个字段」）：
          工厂拆单表导入的物料行，**键本身就是 ERP 品号**（纯数字，如 3500200010），
          缺口文案直接打印键 → 「缺物料[3500200010]」看着像乱码物料名。
          但这个品号在同一张单据里是权威计价键（「混油多层板」库里同名 5 行，
          只有品号能区分），所以**键不动、计价口径不动**，只在显示层换成库里的中文名，
          并把品号原样跟在后面（便于照着去基础数据补价）。
          名称缺失 / 名称就等于键（图纸材质自己建档的行）→ 原样返回，不加括号。
        """
        k = str(mat or "").strip()
        if not k:
            return ""
        # ★ 2026-11-25：规则收口到模块级 `_disp_of_key`（与批量富化共用同一份实现）
        return _disp_of_key(k, self.rows.get(k) or {})

    def is_fastener(self, material, name=""):
        kws = CONFIG["fastener_keywords"]
        return any(k.lower() in (material + name).lower() for k in kws)

    def _notation_alias(self, k):
        """同一材质的写法别名：`刨花板 t=18mm` ↔ `刨花板 t=18`。

        用户实报「单价已经补过，缺口还继续要」的根因之一：解析/物料库同一块板
        同时存在 `t=18mm` 与 `t=18` 两个键，价格只落在其中一个，另一个永远 0。
        只折叠「t=数字+mm」这一种纯单位写法，不猜花色/贴面/供应商，避免把
        不同材料误并。"""
        m = re.match(r"^(.*?)\s*[tT]\s*=\s*(\d+(?:\.\d+)?)\s*mm\s*$",
                     str(k or "").strip())
        if not m:
            return ""
        cand = "%s t=%s" % (m.group(1).strip(), m.group(2))
        return cand if cand != k and cand in self.rows else ""

    def _resolve(self, material, name="", thickness_mm=None):
        """★ 2026-11-09：把 BOM 行的 material 字段解析成 self.rows 的 key。

        优先级：
        1. material 直接是 match_key（老数据/牌号）→ 直接返回
        1b. 精确键单价为 0 时，尝试纯写法别名（t=18mm → t=18）的已有价键
        2. material 是物料名称 → 用 find_by_name_thickness(name, thickness_mm) 找
        3. 前缀匹配（Q235B → Q235）
        4. 都找不到 → 返回 material 原值（让上层报缺料）
        """
        k = str(material or "").strip()
        if not k:
            return ""
        if k in self.rows:
            row = self.rows.get(k) or {}
            try:
                priced = float(row.get("price") or 0.0) > 0
            except (TypeError, ValueError):
                priced = False
            if priced:
                return k
            alt = self._notation_alias(k)
            if alt:
                try:
                    if float((self.rows.get(alt) or {}).get("price") or 0.0) > 0:
                        return alt
                except (TypeError, ValueError):
                    pass
            return k
        # 名称+厚度查找
        hit = self.find_by_name_thickness(k, thickness_mm)
        if hit:
            return hit
        if name:
            hit2 = self.find_by_name_thickness(name, thickness_mm)
            if hit2:
                return hit2
        return k

    def price(self, material, name="", thickness_mm=None):
        k = self._resolve(material, name, thickness_mm)
        if k in self.rows:
            return self.rows[k]["price"]
        return 0.0

    def usage_unit_of(self, material, name="", thickness_mm=None):
        """用量单位（BOM 计量口径）：kg / piece / m / m² ..."""
        k = self._resolve(material, name, thickness_mm)
        return norm_unit(self.rows.get(k, {}).get("usage_unit")
                         or self.rows.get(k, {}).get("price_unit") or "kg")

    def purchase_unit_of(self, material, name="", thickness_mm=None):
        """采购单位（供应商计价口径）：t / 盒 / 包 / 根 ... 缺省 = 用量单位"""
        k = self._resolve(material, name, thickness_mm)
        return norm_unit(self.rows.get(k, {}).get("purchase_unit")
                         or self.usage_unit_of(k))

    def unit_of(self, material):
        """兼容旧调用：返回用量单位。"""
        return self.usage_unit_of(material)

    def count_key_by_name(self, name="", part_no=""):
        """在「按个数计价」的物料里按部件名反查物料键。

        场景：模型给外购标准件填的 material 常是材质牌号（螺丝填 Q235），
        但螺丝按「个/盒」买，按重量既算不出（无轮廓）也会算错。
        这里用部件名（内六角半圆头螺丝 / 蝶形螺母 / 铆钉Rivet）回物料库
        找最匹配的计数类物料，命中数最多者胜出；一个词都没命中返回 ""。"""
        s = f"{name} {part_no}".upper()
        if not s.strip():
            return ""
        # 同义归一 + 类型词互斥：螺栓=螺丝、螺帽=螺母、垫圈=垫；
        # 部件是螺丝就不能配到「螺母」物料上（15 元/盒 与 60 元/盒 差 4 倍，配错就是错价）
        syn = lambda x: x.replace("螺栓", "螺丝").replace("螺帽", "螺母").replace("垫圈", "垫")
        s2, TYPE_WORDS = syn(s), ("螺母", "螺丝", "铆钉", "垫", "套", "塞")
        ptypes = {w for w in TYPE_WORDS if w in s2}
        best, best_hit = "", 0
        for k, v in self.rows.items():
            if _UNIT_DIM.get(self.usage_unit_of(k)) != "count":
                continue
            nm = syn(str(v.get("name") or k).upper())
            mtypes = {w for w in TYPE_WORDS if w in nm}
            if mtypes and ptypes and not (mtypes & ptypes):
                continue                          # 类型冲突：跳过
            words = [w for w in re.split(r"[\s\-_/]+", nm) if len(w) >= 2]
            hit = sum(1 for w in (words or [str(k).upper()]) if w in s)
            if hit > best_hit:
                best, best_hit = k, hit
        return best

    def usage_qty(self, part, w_total, u=None):
        """按物料的『用量单位』取出该部件的用量，返回 (用量, 用量单位)。

        kg / t / g  → 重量（内部基准 kg，再换算到目标重量单位）
        piece / 个  → 数量
        m / mm      → 下料长度（轮廓长 → 外接长 → 规格串 L 值）
        面积类      → 暂不支持，返回 0 并由数据缺口提示

        u 可显式传入（图纸标注的单位），默认回退到物料库用量单位。

        **人工修订过的用量直接采信**（part["usage_locked"] + usage_unit 一致）：
        界面人工改过用量即为权威值——若这里还重新按规格串算一遍，
        界面上改了数却不影响报价，那是最让人崩溃的一类 bug。
        反之 **没标 usage_locked 的一律现算**（2026-10-06）：否则改综合损耗率、改规格
        之后重新算价，金额纹丝不动 —— 落库用量会一直冻在第一次解析时的值。"""
        if u is None:
            u = self.usage_unit_of(part.get("material", ""),
                                   name=part.get("name", ""),
                                   thickness_mm=part.get("thickness_mm"))
        pu = norm_unit(part.get("usage_unit") or "")
        if (part.get("usage_locked") and part.get("usage") is not None and pu
                and (not u or norm_unit(u) == pu)):
            try:
                return float(part["usage"]), pu
            except (TypeError, ValueError):
                pass                      # 用量值异常 → 往下按常规口径重算
        d = _UNIT_DIM.get(u)
        if d == "count":
            return float(part.get("qty", 0) or 0), u
        # 下料损耗放大系数：重量口径的损耗已并进 w_total；面积/长度口径原先不走
        # w_total → 板材/型材漏算边角损耗（2026-10-13 修，两口径拉齐）
        _wr = _waste_ratio(part, w_total)
        if d == "length":
            lm = part_length_m(part)
            if lm is None:
                return None, u          # 取不到长度 → 交数据缺口，不猜
            # 与重量/计数口径一致：单件长度 × 件数 = 总长度
            v = unit_db().convert(lm * (part.get("qty", 1) or 1) * _wr, "m", u)
            return (v if v is not None else 0.0), u
        if d == "mass":
            v = unit_db().convert(w_total or 0.0, "kg", u)
            return (v if v is not None else 0.0), u
        if d == "area":
            # ★ 2026-10-30（异形件）：优先**真实轮廓面积** —— L 形/弧形/U 形板按
            #   外形算料，包围盒会多算 10%~30%（实测 L 形门板 0.2138 vs 0.1791 m²）。
            #   只认 profile / 行上显式单件面积 / 矢量实测：取不到再按规格板面两维，
            #   与改造前完全一致（不拿图框包围盒顶规格，避免口径漂移）。
            a = None
            try:
                from common.part_profile import area_of_part
                a = area_of_part(part, profile_only=True).get("area_m2")
            except Exception:                            # noqa: BLE001
                a = None
            if a is None:
                # ★ 2026-10-16：规格回落物料库规格备注（_effective_spec，用户口径）
                a = parse_plate_area_m2(_effective_spec(part))
            if a is None:
                # ★ 2026-12-04（BTT1174 实报「取不到m2用量 · HR鐵板 2.0」）：
                #   圆片 `Ø44x2.0` 的 parse_plate_area_m2 恒返回 None（圆料不算板面积）
                #   → 材料行用量掉成 None → 缺口记 0 价、推 ERP 又退成按件（2 件）。
                #   圆片按 π·(D/2)² 计，与 `_usage_by_mode("area")` 同一口径。
                a = _circle_disc_area_m2(_effective_spec(part), part)
            if a is None:
                return None, u                      # 取不到板面尺寸 → 交数据缺口，不猜
            # 与重量/计数口径一致：单件面积 × 件数 = 总面积（×下料损耗系数）
            v = unit_db().convert(a * (part.get("qty", 1) or 1) * _wr, "m2", u)
            return (v if v is not None else 0.0), u
        return None, u

    def material_cost_detail(self, part, w_total):
        """材料费明细（唯一计价入口）。口径：
            用量(用量单位) → ÷换算系数 → 采购量(采购单位) → ×采购单价 = 材料费

        factor 方向 = 1 采购单位 = factor 用量单位，所以 采购量 = 用量 / factor。
        round_up=1 时采购量向上取整（整盒/整根采购，报价按实际花的钱算）。
        **缺换算时费用记 0 并打标记** —— 绝不按 1:1 静默计价，那是 1000 倍级事故。

        用量单位优先级：① 人工锁定(usage_locked) → ② 物料库 usage_unit（库权威）；
        例外：**分析材料派生行**(_selfmat) 自带面积/长度单位、而库行只是「件」类占位
        且无单价时 → 按派生行单位（2026-10-30 用户口径：0.1791 m² 樱桃板做 3 个门板，
        用量就该是这块板的平方数，不是 3 件）→ ③ 均未知则**默认按「个/piece」补齐**（2026-10-12 用户口径：
        件数与 qty 同量纲、factor=1，最不易造成量级事故；若物料实际按 kg/m 计价，
        后面 u→pu 缺换算照样拦截报警，不会静默错价）。BOM 部件明细永远带单位。
        """
        # 经 material_alias 归一到物料库 match_key：VLM 给的 "Q235B"/"不锈钢" 也能命中
        # 库里的 "Q235"/"SUS304"，否则会「静默零价」或误报材料缺口（同 check_data_gaps 口径）。
        mat = _norm_mat(part.get("material", ""))
        # ★ 2026-10-21：类型/材质分列后，material 为空的行（方管/银镜/PLY18…已进 part_type）
        #   缺口文案不能出现「缺物料[]」这种空括号 —— 用构件类型顶上，让用户一眼看出
        #   「这一行缺的是方管/银镜的材质」，而不是一条看不出所以然的空缺口。
        _mat_show = mat or _norm_mat(part.get("part_type", ""))
        # ★ 2026-11-02 用户口径「需要显示中文」：拆单物料的库键就是 ERP 品号，
        #   缺口文案要报「中文名（品号）」而不是一个纯数字。键本身仍是计价口径。
        _disp = (self.display_name(mat) if mat
                 else (self.display_name(_mat_show) or _mat_show))
        _rk = self._resolve(mat, name=part.get("name",""), thickness_mm=part.get("thickness_mm"))
        in_db = _rk in self.rows
        m = self.rows.get(_rk, {})
        price = float(m.get("price", 0.0) or 0.0)
        # 用量单位（★ 2026-10-16 用户口径：换算关系交给 AI 补充，默认 1:1）：
        #   权威顺序 = ① 人工修订锁定(usage_locked) → ② 物料库 usage_unit
        #   → ③ 图纸/AI 标注 → ④ piece 兜底。
        #   AI 兜底填空的「个」不是「分析出多个单位」—— 物料在库时一律以库的
        #   计量口径为准（材料的采购单位/计价单位即权威，两者默认 1:1），
        #   杜绝「个 vs 吨」式假换算缺口（实测 HLBT15：AI 给 10 个部件全填
        #   piece，与 SUS304 采购单位「吨」对不上即报「缺换算 个→吨」恒 0）。
        explicit_u = norm_unit(part.get("usage_unit") or "")
        _explicit_pu = norm_unit(part.get("purchase_unit") or "")
        # ★ 2026-10-30（用户口径「我用北美樱桃板 0.1791 平方加工出 3 个门板，
        #   这里用量也是材料的用量」）：分析材料派生行（_selfmat）已经从板件几何
        #   算出了「这件要用多少平方/多少米」，而物料库里由图纸材质自动建档的
        #   占位行单位常是「件」—— 若仍按库权威取件，用量就显示成「3 件」
        #   （恰好等于板件件数，看着像有数、其实不是耗材量），材料费也变成「件×0」。
        #   故：派生行声明了面积/长度、库行只是计数占位**且无单价**时，按派生行
        #   自己的几何单位算（有真单价时不动 —— 库权威；单价一律不猜）。
        # ★ 2026-11-02（用户实报 WPDZ 背板「派生材料没出来 / 推理 m² 错误」）：
        #   派生行已按板面几何写死 m²，但库里的占位行单位是 kg/t（自动建档、密度为空、
        #   单价 0）。旧条件只认「库=计数单位」→ 这里又把 m² 覆盖回 kg，
        #   w_total 算不出（无厚度/密度）→ 树里材料行还是 0 kg，等于派生白做。
        #   口径：派生行声明了面积/长度、库行又只是**无单价占位**时，
        #   一律以派生行的几何单位为准（有真单价仍按库权威，不猜）。
        _selfmat_geo = bool(
            part.get("_selfmat") and not part.get("usage_locked") and explicit_u
            and _UNIT_DIM.get(explicit_u) in ("area", "length")
            and in_db and price <= 0
            and _UNIT_DIM.get(self.usage_unit_of(mat)) != _UNIT_DIM.get(explicit_u))
        if part.get("usage_locked") and explicit_u:
            u = explicit_u                # 界面人工改过的单位为权威
        elif _selfmat_geo:
            u = explicit_u                # 派生行的几何单位（占位库行是件数 → 按面积/长度）
        elif in_db:
            u = self.usage_unit_of(mat)   # 库权威：材料自身的用量单位
        else:
            u = explicit_u                # 不在库：图纸/AI 标注才可作为依据
        # ★ 2026-10-12 缺单位默认补「个/pcs」：件数类单位与 qty 同量纲、同单位 factor=1，
        #   是所有单位里兜底最安全的一种；真按重量/长度计价的物料会因缺换算被拦下并报警。
        u = u or "piece"
        if _selfmat_geo:
            # 采购口径跟用量同量纲：占位库行的「件」对板材没有意义（它本来就是按
            # 平方/张买的），强行留件会造出「缺换算 m²→件」的假缺口。
            pu = (_explicit_pu if _UNIT_DIM.get(_explicit_pu) == _UNIT_DIM.get(u) else u)
        else:
            pu = self.purchase_unit_of(mat) if in_db else (_explicit_pu or "")
        pu = pu or "piece"
        # ★ 2026-11-19：板材「㎡→张」不能拿净面积÷整张面积当采购张数（那等于假设套裁 100% 无空隙）。
        #   这里先把用量里的加工损耗退掉，改由 2D 套裁利用率承担（两者叠加会重复放大）。
        _area_to_sheet = (dim_of(u) == "area" and str(pu) == "sheet")
        _usage_w = w_total
        if _area_to_sheet:
            _usage_w = float(w_total or 0.0) / (_waste_ratio(part, w_total) or 1.0)
        usage, _ = self.usage_qty(part, _usage_w, u)
        udb = unit_db()
        has_u = bool(mat and u and pu)
        f = udb.factor(mat, u, pu) if has_u else None
        base = {"material": mat, "usage_unit": u or "", "purchase_unit": pu or "",
                "usage": usage, "price": price, "factor": f,
                "conv": udb.describe(mat, u, pu) if has_u else "",
                "round_up": udb.round_up(mat, u, pu) if has_u else 0,
                "ok": True, "reason": ""}
        if in_db and price <= 0:
            # 已在库却单价=0：绝不当作「免费」，按数据缺口报警，避免报价被静默低估
            base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                        reason=f"缺物料[{_disp}]采购单价(price=0)")
            return base
        if not u:
            # 真·缺单位：图纸没标、物料库也没有 —— 必须进数据缺口，绝不静默填 kg
            base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                        reason="缺用量单位(图纸未标注且物料库无记录)")
            return base
        if not in_db:
            # ★ 2026-11-04 区分两种情况：
            #   ① material 键**非空但物料库查不到**（推断/声明的材质键在库里不存在）
            #      → 报"缺物料[xxx]"（真实的物料库缺口，需要去基础数据补）
            #   ② material 本身就是空（图纸压根没标材质牌号，part_type 是构件形态
            #      如"方管/角钢/钢板"）→ 报"缺材质"（不是缺物料，根本就没声明过）
            #   以前两种情况统一报"缺物料[方管]单价/密度"，但方管是构件形态不是
            #   材质牌号 —— 物料库/密度表永远查不到方管，缺口永远填不上。
            if mat:
                base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                            reason=f"缺物料[{_disp}]单价/密度（物料库无此行）")
            else:
                _pt = str(part.get("part_type") or "").strip()
                if _pt:
                    base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                                reason=f"缺材质（图纸未声明材质牌号，仅知为{_pt}）")
                else:
                    base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                                reason="缺材质（图纸未声明）")
            return base
        if usage is None:
            base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                        reason=f"取不到{u}用量")
            return base
        # 2026-10-10 实测事故：材料行「Q235B」经别名命中库里的 Q235（10 元/个、无密度），
        #   于是按**件**计价 —— 用量为 0 却算出 10 元材料费，这就是静默估价。
        #   原材料必须有体积/面积/长度依据才能出钱；没有依据就按件蒙过去一律记 0 + 报警。
        # ★ 2026-10-16：「规格」按 _effective_spec 判定（图纸规格 → 物料库规格备注），
        #   库里有可信规格的原材料不算「无规格」。
        if (str(part.get("category") or "").strip() == "材料"
                and _UNIT_DIM.get(u) == "count"
                and not str(_effective_spec(part) or "").strip()):
            base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                        reason=f"材料行[{_disp}]按件计价但无规格/体积支撑 → 不估价")
            return base
        if f is None:
            # ★ 2026-10-13：面积→质量（m²→kg）物料级换算缺失时，用部件自身几何推导
            #   （厚度×密度）。确定性算料：厚度=图纸提取、密度=物料主数据；
            #   推不出才报缺口 —— 杜绝「1m²=1kg」跨量纲假系数（几十倍价差事故）。
            if dim_of(u) == "area" and dim_of(pu) == "mass":
                _gf, _gn = _geom_area_to_mass_factor(part, mat)
                if _gf:
                    f = _gf
                    base["factor"] = f
                    base["conv"] = _gn
            # ★ 2026-10-13：计数→质量（个→kg/个→吨）同样按【部件自身规格】推导单件重，
            #   替代已删除的物料级假系数（316=49.86 把丝杆 20g 套到 M6 螺钉 → 数千倍错价）。
            #   推不出（规格无体积/无密度，如 LM6-16 套筒）→ 落缺口报「缺换算」，费用记 0。
            if f is None and dim_of(u) == "count" and dim_of(pu) == "mass":
                _cf, _cn = _part_count_to_mass_factor(part, mat, pu)
                if _cf:
                    # 与面积/长度口径拉齐：按件推导也要含下料损耗（边角废料也要买料）。
                    # 损耗只在这一步加一次 —— count 路径的 usage=qty 本身不带损耗。
                    _wr = _waste_ratio(part, w_total)
                    if _wr and _wr > 1.0:
                        _cf = _cf / _wr
                        _cn += f"（含下料损耗 {(_wr - 1.0):.1%}）"
                    f = _cf
                    base["factor"] = f
                    base["conv"] = _cn
            # ★ 2026-11-28（用户实报「选材料有尺寸和价格，没带回树表」）：
            #   板材「平方米→张」换算表里没有时，用物料库整张尺寸（2440*1220）推：
            #   1张 = 2.9768㎡。这是物料主数据里的确定尺寸，不是估价；推不出才报缺口。
            if f is None and dim_of(u) == "area" and dim_of(pu) == "form":
                _sa = _sheet_area_m2(m)
                if _sa:
                    f = _sa
                    base["factor"] = f
                    base["conv"] = ("按整张板材尺寸换算：1%s≈%.4f%s"
                                    % (unit_label(pu) or pu, _sa, unit_label(u) or u))
            # ★ 2026-10-16：AI 补缺给出的【部件级】换算（conv_unit/conv_factor）——
            #   换算表查不到、几何/规格也推不出时，按 AI 的分析结果计价
            #   （用户口径：用量单位≠采购单位时的换算关系让 AI 补充，不让用户手工填）。
            #   只作部件级兜底、不落物料级系数：计数↔质量的物料级系数会把单件重
            #   套到同料所有件上（316=49.86 事故，2026-10-13 明令禁止）。
            if f is None:
                _cf = _part_ai_conv(part, u, pu)
                if _cf:
                    f = _cf
                    base["factor"] = f
                    base["conv"] = (f"AI补换算：1{unit_label(pu) or pu}"
                                    f"={f:g}{unit_label(u) or u}（待核）")
            if f is None:
                base.update(cost=0.0, buy_qty=None, need_qty=None, ok=False,
                            reason=f"缺换算 {unit_label(u)}→{unit_label(pu)}")
                return base
        # ★ 2026-11-19：板材张数按套裁利用率折算（规则库 nesting.utilization，默认 0.82）。
        #   20㎡ 小板实际要 8 张，旧口径只按 6.7 张计价 —— 板材成本系统性低约 18%。
        _util = 1.0
        if _area_to_sheet:
            try:
                from backend.biz_rule_store import get as _rule_get
                _util = float((_rule_get("nesting") or {}).get("utilization") or 0.82)
            except Exception:                                  # noqa: BLE001
                _util = 0.82
            if not (0.0 < _util <= 1.0):
                _util = 0.82
            # ★ 2026-11-28（用户实报「选材料尺寸没带回」）：整张板直接当一片用时（如
            #   材料行规格就是物料库的 2440*1220*16，一片=一张），没有套裁损耗可摊，
            #   利用率不参与 —— 否则一张板会被算成 1.22 张（¥20 记成 ¥24.39）。
            #   判据：净用量面积刚好等于「整张面积 × 件数」，不靠名字/分类猜。
            try:
                _qty_n = float(part.get("qty") or 1) or 1.0
                _full_sheet = abs(float(usage) - f * _qty_n) <= max(1e-9, 1e-6 * f * _qty_n)
            except (TypeError, ValueError):
                _full_sheet = False
            if _full_sheet:
                _util = 1.0
        need = usage / (f * _util) if _area_to_sheet else usage / f
        buy = math.ceil(need - 1e-9) if base["round_up"] else need
        base.update(cost=price * buy, need_qty=need, buy_qty=buy)
        return base
WASTE_BY_MATERIAL = {}
def load_waste_rates(force=True):
    """从 material_waste_rate 表读分项损耗率 → {material_key: rate}。读失败返回空（回落全局）。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.load_waste_rates；
      注入引擎这份 WASTE_BY_MATERIAL（原地刷新，保持对象同一）。"""
    from business_logic.biz_usage_calc import load_waste_rates as _impl
    return _impl(force, store=WASTE_BY_MATERIAL)
def reset_waste_db():
    """主数据改完后清缓存重读（与 reset_material_db 同一套刷新约定）。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.reset_waste_db。"""
    from business_logic.biz_usage_calc import reset_waste_db as _impl
    return _impl(store=WASTE_BY_MATERIAL)
def waste_rate_for(material="", part=None):
    """取某个部件实际生效的综合损耗率：分项优先，回落全局。
    ★ 阶段二：正文见 business_logic.biz_usage_calc.waste_rate_for（本函数为兼容入口）。"""
    from business_logic.biz_usage_calc import waste_rate_for as _impl
    return _impl(material, part, config=CONFIG, store=WASTE_BY_MATERIAL)
_BOARD_KW = ("刨花", "颗粒", "密度", "中纤", "多层", "实木", "夹板", "欧松",
             "osb", "pvc", "亚克力", "生态板", "大芯板", "指接板", "板")
def _split_material_chain(mat):
    """拆组合材质串 → {"base": 基材, "edge": 封边/饰面, "asm": 成品/部件名, "raw": 原串}。

    认基材的判据：段里同时有「厚度 mm」和板材关键词（刨花/密度/多层…）。
    只有厚度没有板材关键词的段（35mm软包床靠）是成品/部件名，不当基材。
    都认不出来 → 原串整体当基材，绝不返回空（material 空会被按 0 计价）。
    """
    raw = str(mat or "").strip()
    segs = [s.strip() for s in raw.split("/") if s.strip()]
    base, asm, rest = "", "", []
    for s in segs:
        low = s.lower()
        has_mm = bool(re.search(r"\d+(?:\.\d+)?\s*mm", low))
        if not base and has_mm and any(k in low for k in _BOARD_KW):
            base = s
            continue
        if not base and not asm and has_mm:
            asm = s
            continue
        rest.append(s)
    if not base:
        return {"base": raw, "edge": "", "asm": asm, "raw": raw}
    return {"base": base, "edge": "/".join(rest), "asm": asm, "raw": raw}
def _split_top(text, seps=("/",)):
    """按分隔符切分，但**不切括号内部**（`实木(水曲柳/南洋金檀木胡桃色)` 不能被 `/` 截断）。"""
    parts, buf, depth = [], "", 0
    for ch in str(text or ""):
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        if ch in seps and depth == 0:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
    parts.append(buf)
    return [p.strip() for p in parts if p and p.strip()]


# 饰面/色号类关键词：出现这些词的段**不是独立材料**，是基材的颜色/饰面。
_FINISH_RE = re.compile(
    r"(色$|色号|木纹|饰面|贴面|油漆|喷漆|喷塑|烤漆|电镀|拉丝|阳极|"
    r"哑光|亚光|亮光|开放漆|封闭漆|三聚氰胺|防火板|耐磨层)")
_WOOD_BASE_KW = ("水曲柳", "橡木", "松木", "杉木", "桦木", "樱桃木", "胡桃木",
                 "榉木", "柚木", "橡胶木", "实木", "多层板", "密度板", "刨花板",
                 "中纤板", "夹板", "生态板", "指接板")


def _split_base_finish(mat):
    """`水曲柳/南洋金檀木胡桃色` → (基材「水曲柳」, 饰面「南洋金檀木胡桃色」)。

    用户口径（2026-11-20）：南洋金檀木胡桃色是**色号/饰面**，不是第二种基材，
    不能按 `/` 拆成第二条外购材料行（会重复计价，界面还出现 `南洋金檀木胡桃色)`）。
    只有「第一段是木材/已知基材、其后各段全是饰面色号」才返回；
    真正的多材料复合（PA6/Q235）仍交给 _composite_material_segs 拆行。
    """
    raw = str(mat or "").strip()
    if not raw:
        return None
    # 括号写法：实木(水曲柳/南洋金檀木胡桃色) → 基材 实木(水曲柳)、饰面 南洋金檀木胡桃色
    m = re.match(r"^([^（(]*)\(([^()（）]+)\)$", raw)
    if m:
        prefix, inner = m.group(1).strip(), m.group(2).strip()
        isegs = _split_top(inner, "/")
        if len(isegs) >= 2:
            rest = isegs[1:]
            if all(_FINISH_RE.search(s) for s in rest):
                base = (prefix + "(" + isegs[0] + ")") if prefix else isegs[0]
                return base, "/".join(rest)
    segs = _split_top(raw, "/")
    if len(segs) < 2:
        return None
    first, rest = segs[0], segs[1:]
    if _FINISH_RE.search(first):
        return None
    base_like = any(w in first for w in _WOOD_BASE_KW) or _is_known_material(first)
    if not base_like:
        return None
    if not all(_FINISH_RE.search(s) for s in rest):
        return None
    return first, "/".join(rest)


def _composite_material_segs(mat):
    """把「非板材」的复合材质串按 / 拆成多个独立外购材料段。

    2026-10-10 用户口径：像「PA6/Q235」这种复合材质串，要拆成两条**独立外购材料行**，
    而不是把整串当一个材质塞进 material 字段（那样物料库永远匹配不上，只会刷
    「缺物料[PA6/Q235]单价/密度」警告，材料费恒为 0）。

    只拆**认不出板材基材**的串：
      · 板材「18mm刨花双面/M11暖白/4*8」由 _split_material_chain 按
        基材/封边/规格 语义处理（sp['base'] != raw），不能在这里二次拆，否则封边条会被
        误当成一种独立金属/塑料材料。
      · 没有厚度 mm + 板材关键词的多段串（PA6/Q235）才是真·多材料复合，才走这里。
    分隔符：
      · `/`  一律拆（家具/五金图纸惯例，PA6/Q235）；
      · `+`  **只在每一段都是可识别材料**时才拆 —— 316L+Q235B 是不锈钢复合板
        （两种金属层，确实该拆成两条材料行）；而「Q235+喷塑」里「喷塑」是表面处理
        不是材料，拆了就会把表面处理当成材料行，故判据是「段内全部命中材料表」。
    """
    raw = str(mat or "").strip()
    if not raw:
        return []
    sp = _split_material_chain(raw)
    if sp["base"] != raw:          # 已按板材语义拆出基材 → 交给既有板材链路
        return []
    if _split_base_finish(raw):    # 基材+色号/饰面 → 不拆第二材料行（2026-11-20 用户口径）
        return []
    if "/" in raw:
        segs = _split_top(raw, "/")
        return segs if len(segs) >= 2 else []
    if "+" in raw:
        segs = _split_top(raw, "+")
        if len(segs) >= 2 and all(_is_known_material(s) for s in segs):
            return segs
    return []
def _is_known_material(name):
    """这段文字是不是一种**已知材料**（密度表 / 物料主档里能查到）。

    用于区分「316L+Q235B」（两种金属 → 拆）与「Q235+喷塑」（材质+表面处理 → 不拆）。
    """
    s = str(name or "").strip()
    if not s:
        return False
    if s.upper() in DENSITY_TABLE:
        return True
    try:
        if material_db()._resolve(s) in material_db().rows:
            return True
    except Exception:
        pass
    head = re.match(r"[A-Za-z]+[0-9]{0,3}[A-Za-z]?", s)
    return bool(head and head.group(0).upper() in DENSITY_TABLE)
def _material_segments_of(p):
    """部件行上真正要挂成材料行的材质段（复合串按 / 拆；板材链只取基材）。

    材质名与部件名本就不同名 —— 这里只返回**材质**，绝不掺入部件名/图号。
    """
    raw = str(p.get("material_raw") or p.get("material") or "").strip()
    if not raw:
        return []
    bf = _split_base_finish(raw)
    if bf:
        return [bf[0]]          # 只挂基材；色号/饰面进 texture，不建第二材料行
    segs = _composite_material_segs(raw)
    if segs:
        return [s for s in segs if s]
    sp = _split_material_chain(raw)
    return [sp["base"]] if sp.get("base") else []

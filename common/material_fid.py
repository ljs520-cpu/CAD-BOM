# -*- coding: utf-8 -*-
"""物料 fid 的**唯一发源地**（2026-11-06）。

问题（用户实报）
----------------
同一批外购材料，在三条链路上各有一套 fid 生成规则，互不相干：

  · `material_master.fid`   ← master_data_crud._fill_empty_fids 按 LEFT(match_key,40)
  · `cad_parse_parts.fid`   ← 同一函数按 pdf_name-seq-part_no（**一张图 29 行共用一个 fid**）
  · `bom_tree.fid`          ← biz_bom_sheet_export._new_fid() = uuid4（**每次重存 BOM 就变**）

于是「解析产生数据」和「ERP 补全写入」两条路上的 fid 对不上：补全时按 fid 找不回
当初那行，取号回显也对不上账，ERP 编号和物料主档是两张皮。

本模块的口径（用户确认）
------------------------
1. **fid 只由物料主档发**：`fid = LEFT(material_master.match_key, 40)`。
   match_key 是 nvarchar(32) 业务主键，所以 40 位容器永远不会截断，天然唯一。
2. **匹配不到就新增主档行**，把 fid 一起建出来 —— 不是随手 uuid4。
   新行的 match_key 取「物料键 → 图号 → 名称」中能判出的那个（归一化后），
   material_code 留空串（业务含义「尚未取 ERP 编号」，且该列 NOT NULL）。
3. 三条链路（解析落库 / 补全写入 / BOM 树）**一律调本模块**，不各自造 fid。

bom_tree 的行唯一性
-------------------
`bom_tree` 上有唯一索引 `uq_bom_tree_fid`，而同一物料在一张图里可能出现多次
（实测 140 行外购只对应 36 个物料）。所以 `fid_for_tree_row()` 会在「同图同 fid
第 2 次及以后」追加 `#<seq>` 后缀 —— **首行仍是纯物料 fid**（可与主档对齐），
后续行带上行号保证索引不撞；`load_fids()` / 取号仍按行对位，语义不变。

用法
----
    from common.material_fid import fid_index

    idx = fid_index()                 # 进程内缓存，一次读全表（400 行级，O(1) 查）
    fid = idx.fid_of(row)             # 只查：命中返回主档 fid，否则 ""
    fid = idx.fid_of(row, create=True)  # 查不到 → 新增主档行并把 fid 建出来
    fid = idx.fid_for_tree_row(row, seq, pdf_name)   # bom_tree 用（含 #seq 去重）
"""

import re
import threading

from common.bom_type_dict import GT_MATERIAL  # ★ 2026-11-06：2=材料（旧版是 3）

# material_master.fid 的物理列宽（db_seed / ensure_columns 都是 NVARCHAR(40)）
FID_LEN = 40

# 规格里的数字序列（2440*1220*18 → ('2440','1220','18')），用于同名多行时破歧义
_DIGIT_RE = re.compile(r"\d+(?:\.\d+)?")

# ★ 泛型词：**绝不能**当物料身份用。实测两类事故：
#   ① bom_tree 里 140 行外购的 part_type 全是「外购件」—— 拿它查 match_key
#      会命中同一行，把 140 行外购全绑成一个 fid；
#   ② material_master 里存在「金属」「塑料」「钢材」这类建成主档的**类别词**
#      （早期自动建档的遗留），拿它当键会把所有金属件绑到一起。
GENERIC_WORDS = {
    # 行属性（不是物料名）
    "外购件", "外购", "外购成品", "自制", "自制件", "标准件", "五金件", "通用件",
    "其他", "其它", "部件", "\u96f6\u4ef6", "组件", "结构件", "非标件", "成品", "半成品",
    "散件", "配件", "材料", "原料", "辅材", "辅料", "五金", "板材",
    # 类别/材质大类（早期主档遗留的类别行）
    "金属", "非金属", "塑料", "钢材", "钢", "铁", "铝", "玻璃", "面料", "软体",
    "木质", "木材", "实木", "板材类", "五金类",
}

# 物料身份键的最短长度：实测主档里有 304 / 316 / q195 / a1 / lm6 这类 2~4 字符的
# 材质牌号与件号（它们是合法的不同物料），所以下限取 2；1 字符一律不认（噪声太大）。
MIN_KEY_LEN = 2

# 单进程内共享索引（解析一批图会反复调，避免每行都 SELECT 一次）
_IDX = None
_LOCK = threading.RLock()

# ★ 主档准入闸（2026-11-06 实测）：**不是所有判不出主档的行都该新建主档行**。
#   实测 661 行 MISS 里混着 85 行图纸件（`立柱板下料图` / `后夹板展开图` /
#   `Frame Assembly` / `FRAME 1`…）与 162 行自制件 —— 它们不是采购物料。
#   而 create() 写的是 `erp_match_status='parsed_missing'`，该状态属于
#   web_api.ERP_STATUS_PUSHABLE（"推送全部未绑定"会捞它）→ 一旦新建，
#   这些图纸件会被当成材料缺口**推到 ERP 建货品**，材料主档直接脏掉。
#   所以只有「需要向 ERP 采购的材料」才允许在这里建档：
#     · make_type 明确是自制 → 不建（自制件不走材料采购，fid 用行级兜底）
#     · 名称是图纸件形态（下料图/展开图/装配/Assembly/纯件号 FRAME 1）→ 不建
_DRAWING_RE = re.compile(
    r"(assembly|下料图|展开图|装配图|组装图|分解图|爆炸图|示意图|图纸)$", re.I)

# 纯尺寸/规格串（`⌀3*950`、`⌀3*887L`、`08x30`、`2(2)`）—— 是加工尺寸不是物料，
# 实测清理掉的 777 行脏键里就有一批这种孤立尺寸串。
_SIZE_ONLY_RE = re.compile(r"^[\s⌀ΦφØø*×xX/\-_.+~%()（）0-9]+$")
# 带单位的尺寸串（前面可能有 ⌀/Φ 之类的符号）：`⌀3*887L`、`M8*30`、`2440*1220*18`
_SIZE_KEY_RE = re.compile(r"^[\W_]*\d+(?:[.,]\d+)?(?:[*×xX][\d.,]+)+[A-Za-z]{0,2}$")
# 纯件号（图纸位号）形态：字母+空格/横杠，结尾数字。实测 `FRAME 1..6`、
# `LEG 1..6`、`Bracket 1..4`、`Cap 1..3`、`A3`、`C2`、`UPPER 1`、`LINK 4` 全是这个形态。
# ★ 注意：**不能**用「有没有规格数字」来区分 —— 图纸件同样带规格
#   （`□20*40*0.78t*1015` / `51.4*31.5*1.2t`），那是部件截面尺寸，不是采购料规。
_PARTNO_RE = re.compile(r"^[A-Za-z][A-Za-z \-_.]{0,20}\d{1,3}$")

# ★ 2026-11-23 实测误杀：`Q235` / `PA6` / `6061` / `304` 这类**材质牌号**也被
#   _PARTNO_RE 当成图纸位号挡在外面（全库 71 行非采购判定里就混着它们）。
#   牌号是采购料的身份，必须放行；位号是图纸编号，必须挡。
_GRADE_RE = re.compile(
    r"^(?:Q\d{2,3}|SUS\d{3}[A-Z]?|SPHC|SPCC|SECC|SGCC|ALLOY|AL|CU|ABS|POM|PC|PVC|"
    r"PET|PE|PP|PA\d{0,3}|PMMA|TPR|TPU|CF8M|CF3M|304|316L?|6061|5052|7075)", re.I)


# 构件名（这类行的 name 是「构件」不是「件名」，身份要看材质字段）。
# 实测反例即「内六角半圆头螺丝 / 蝶形螺母 / 防滑螺母」——它们 material=Q235，
# 若按材质取键会被并成一条 Q235，螺丝螺母全丢。
_ASSEMBLY_NAME_RE = re.compile(
    r"(侧板|顶板|底板|层板|背板|门板|面板|前板|后板|台面|柜体|柜身|抽屉|门框|"
    r"木皮|色板|封边条|线条|饰面)")


def is_partno_only(v):
    """该值是否**只是图纸位号**（`FRAME 1` / `LEG 2` / `A3` / `LINK4`）。

    材质牌号（Q235 / PA6 / 6061 / 316L）不是位号 —— 它们是可采购物料的身份。
    """
    v = strip_source_tags(v)
    if not v or not _PARTNO_RE.match(v):
        return False
    return not _GRADE_RE.match(v)

# ★ 2026-11-23（物料库清出 444 行 `0.8*18暖白（外购）` / `Q235（外购）` 脏键）：
#   物料名里的「来源/状态标记」括号段不是物料身份的一部分。
#   实测来源：派生材料行的**显示名**被 _key_for_new 直接拿去当 match_key
#   （biz_erp_push 里明写「派生行 name 是 Q235（外购）这种拼出来的显示名」）。
#   这类键既匹配不上任何真行，又会以"物料"名义永久留在主档里 —— 建键前必须先剥离。
_SRC_TAG_RE = re.compile(
    r"[（(]\s*(?:外购成品|外购件|外购|自制件|自制|ROW\d*|重建|待补[^（）()]*|尺寸待补|自动)[^（）()]*[)）]")

# ★ 2026-11-23（全库预演发现 `顶板-M1` / `底板-M1` / `201材料折型展开-M1` 会新建主档行）：
#   末尾的 `-M1`/`-M2` 是图纸的模号（模块）标记，出现在材质字段里时不是材质。
#   不剥掉就会把「顶板-M1」当成一条新物料，而库里早有「顶板」—— 又一个重复脏键。
_MODULE_SUFFIX_RE = re.compile(r"[-_－— ]M\d{1,3}$")


def strip_source_tags(s):
    """去掉物料名里的来源/状态标记括号段（（外购）/(ROW20)/(重建)/(尺寸待补)…）与
    图纸模号后缀（`顶板-M1` → `顶板`）。"""
    v = str(s or "").strip()
    while True:
        v2 = _SRC_TAG_RE.sub("", v).strip(" -/、,，")
        v3 = _MODULE_SUFFIX_RE.sub("", v2)
        if v3 == v:
            return v3
        v = v3


def is_procurable_material(row):
    """该行是否是「能向 ERP 采购的材料」—— create() 的准入门槛。

    返回 False 的行不建主档（fid 由调用方行级兜底），避免污染主档：
    主档 `erp_match_status='parsed_missing'` 属于 `ERP_STATUS_PUSHABLE`，
    一旦写进去就会被「推送全部未绑定」当成材料缺口**推到 ERP 建货品**，
    而 ERP 货品没有删除接口 —— 建错永久残留（实测 2026-11-05 就发生过一次）。

    判定优先级（越靠前越权威，任一命中即挡）：
      ① `goods_type`（bom_tree 语义列 ★2026-11-06：0项目/1产品/2材料/3部件/10工序）—— 最权威
         ⚠ 旧版是 0项目/1产品/2部件/3材料（2/3 相反），2026-11-06 已全量重算；
           1~3 现与 ERP fGoodsType 对齐，0项目/10工序/4~9 是本项目扩展，别混。
         10=工序 会被本闸挡住（!=2），工序本来就不是货品，正确。
         ★ 只有 **2=材料** 才允许建主档；写错这行 → 材料主档不建、材料费静默记 0。
      ② `make_type='自制'` → 自制件不走材料采购。
      ③ 名称是图纸件形态（下料图/展开图/装配图/Assembly/组件）。
      ④ 名称是纯图纸位号（`FRAME 1` / `LEG 2` / `A3` / `C2`）。
         ★ 反例保护：`316L板`、`304材料`、`6061铝板` 这类以字母开头但含中文或
           型号+汉字后缀的是**真材料**，不能被 ④ 误杀（_PARTNO_RE 要求全 ASCII）。
    """
    row = row or {}
    # ① 最权威：BOM 树已算出语义类型，不是「材料」就绝不建
    #    ★ 2026-11-06 字典改为 2=材料（旧版 3=材料）——必须跟着改，
    #      否则材料行被当成部件挡掉 → 主档不建 → 材料费静默记 0。
    gt = row.get("goods_type")
    if gt is not None and str(gt).strip() != "":
        try:
            if int(gt) != GT_MATERIAL:
                return False
        except (TypeError, ValueError):
            pass
    # ② 自制件不进材料主档
    mk = str(row.get("make_type") or "").strip()
    if mk in ("自制", "自制件"):
        return False
    nm = str(row.get("name") or "").strip()
    if not nm:
        return False
    # ③ 图纸件形态
    if _DRAWING_RE.search(nm):
        return False
    # ④ 纯图纸位号（全 ASCII 的「字母+序号」）；材质牌号 Q235/PA6/316L 不算位号
    if is_partno_only(nm):
        return False
    return True


def norm(v):
    """归一化匹配键：去空白 + 小写（与 biz_erp_fill._norm 同口径）。"""
    return str(v or "").strip().lower()


def _usable_key(v):
    """该值能否当物料身份键：非空、够长、不带来源标记、且不是泛型词。"""
    k = norm(strip_source_tags(v))
    if len(k) < MIN_KEY_LEN:
        return False
    return k not in GENERIC_WORDS


def make_fid(match_key):
    """match_key → fid。**唯一生成规则**，全项目只此一处。"""
    return str(match_key or "").strip()[:FID_LEN]


def _spec_digits(spec):
    """规格 → 数字序列元组。`2440*1220*18` → ('2440','1220','18')；无数字 → ()。

    只取数字、丢掉分隔符（* × x X 空格 / ，因为 CAD 里同一块板会写成
    `2440×1220×18`、`2440*1220*18`、`2440*1220*18MM` 三种）。数量级不同就当不同规格，
    这正是板材「同名称不同厚度=不同单价」需要的区分粒度。
    """
    return tuple(m.group(0) for m in _DIGIT_RE.finditer(str(spec or "")))


def _spec_hit(note, spec):
    """主档行（规格存在 spec_note）与解析行规格是否同一规格。

    实测主档把规格放在 `spec_note`（`2440*1220*18`），解析行放在 `spec`。
    口径：数字序列完全相同 → True；数字序列不同 → False；任一侧没数字 → None（判不出）。
    """
    want = _spec_digits(spec)
    if not want:
        return None
    have = _spec_digits(note)
    if not have:
        return None
    return have == want


def is_pure_fid(fid, fid_map=None):
    """该 fid 是不是「纯物料 fid」（不含 #seq 行后缀）。"""
    return bool(fid) and "#" not in str(fid)


def material_identity_key(row, category=""):
    """行 → **物料身份键**（全项目唯一口径）。判不出或不是采购物料 → 返回 ""。

    ★ 2026-11-23（用户口径：物料库只会有外购材料，在树形 BOM 都有，不存在非采购物料）：
      此前三条链路各自决定"这行该建成什么键"：
        · 解析缺口补档：`match_key = 材料名`，material_code 也写成它（假码）；
        · 解析同步接口：`match_key = cad_parse_parts.fid`（`001 (1)#13` 这种**行级键**）
          → 自制板件/工序件/图纸件全被建成物料行，物料库因此堆了上千条非物料；
        · 建档 create()：name → part_no → part_type。
      现在统一到本函数：先过 `is_procurable_material` 准入闸，再取身份键。

    键的取法（顺序有讲究）：
      · 材料行（category=材料 / _selfmat / goods_type=2）→ **material（材质键）** 优先，
        因为这类行 name 是板件名（侧板-M1），拿它做物料会把每个板件建成一条；
      · 外购件/标准件 → **name（件名）** 优先，material 只是它用的钢板牌号（Q235），
        拿它当键会把所有钢件并成一条（主档里 `Q235（外购）` 就是这么来的）。
    """
    row = row or {}
    if not is_procurable_material(row):
        return ""
    cat = str(category or row.get("category") or "").strip()
    _nm_raw = str(row.get("name") or "")
    # ★ 2026-11-23 实测（放行材质牌号 Q235/316 后暴露）：`category=材料` 的行里混着两类，
    #   只用 category 决定「材质优先」会把一整批外购五金并成一条：
    #     · 构件行   name=`侧板`/`顶板`/`封边条`  → 材质才是身份（水曲柳、001 板材）
    #     · 件名行   name=`内六角半圆头螺丝`/`蝶形螺母` material=Q235 → 件名才是身份，
    #       若取材质就会把螺丝、螺母、垫片全并进 `Q235` 一条，物料库丢件。
    #   所以「材质优先」只给**构件名**（或 BOM 树已判 materials）的行。
    prefer_mat = bool(_ASSEMBLY_NAME_RE.search(_nm_raw)) and (
        cat == "材料" or bool(row.get("_selfmat"))
        or str(row.get("goods_type") or "").strip() == str(GT_MATERIAL)
        or str(row.get("material_category") or "").strip() == "材料")

    def _ok(v):
        """候选值能否直接当身份键：不可是行级键(#)、图纸件形态、纯位号、纯尺寸串；
        原文带模号后缀（`顶板-M1`）说明该字段填的是件名而不是材质，也不认。"""
        raw = str(v or "").strip()
        if not raw or _MODULE_SUFFIX_RE.search(raw):
            return False
        v = strip_source_tags(v)
        if not _usable_key(v) or "#" in v or _SIZE_ONLY_RE.match(v) \
                or _SIZE_KEY_RE.match(v):
            return False
        return not (_DRAWING_RE.search(v) or is_partno_only(v))

    _mat = row.get("material")
    _nm = row.get("name")
    order = (_mat, _nm) if prefer_mat else (_nm, _mat)
    for v in order:
        if _ok(v):
            return strip_source_tags(v)
    # 名字/材质都判不出时，才退到件号与类型（都要求通过 _usable_key，泛型词会被挡）
    for fld in ("part_no", "part_type"):
        if _ok(row.get(fld)):
            return strip_source_tags(row.get(fld))
    return ""


def _rows_from_material_db():
    """复用 MaterialDB 已装载的整表行（含 fid 列），取不到返回 None。

    ★ 2026-11-27（P2 性能）：fid 索引原来自己再 `SELECT ... FROM material_master`
      扫一遍 12.3 万行（实测 8.94s），而 MaterialDB 启动时已经把同一张表装进内存。
      `bom_config.material_sql` 末尾追加 fid 后，这里直接借行，启动期全表扫描 2 次 → 1 次。
      自定义 material_sql 没带 fid / 离线种子行 / 库不可用 → 返回 None，走原来的 SQL。
    """
    try:
        from backend.bom_master_data import material_db
        db = material_db()
        rows = [dict(v, match_key=k) for k, v in (db.rows or {}).items()]
        if not rows or "fid" not in rows[0]:
            return None
        return rows
    except Exception:                                            # noqa: BLE001
        return None


class FidIndex:
    """material_master 的 fid 索引（by_key / by_name / by_code → fid）。"""

    def __init__(self, conn=None, autoload=True):
        self.by_key = {}        # match_key(归一) → fid
        self.by_name = {}       # name(归一) → [fid, ...]（判唯一命中 / 规格破歧义）
        self.by_code = {}       # material_code(归一) → fid
        self.rows = {}          # match_key(归一) → 原始行 dict
        self.name_rows = {}     # name(归一) → [原始行 dict, ...]（同名多行按规格挑）
        self.ok = False
        self.created = 0        # 本次新增的主档行数（供调用方记账）
        self._conn = conn
        self._own_conn = False
        if autoload:
            self.load()

    # ------------------------------------------------------------ 加载
    def load(self):
        """优先复用 MaterialDB 的内存行（零 SQL），拿不到才走独立连接读全表。"""
        if self._conn is not None:
            return self.load_from(self._conn)
        rows = _rows_from_material_db()
        if rows:
            return self.load_from_rows(rows)
        try:
            from common.db_common import engine
            with engine().connect() as c:
                return self.load_from(c)
        except Exception:                                        # noqa: BLE001
            self.ok = False
            return self

    def load_from_rows(self, rows):
        """用现成的行列表建索引（行需带 match_key/name/material_code/fid 等键）。"""
        for d in rows or ():
            k = norm(d.get("match_key"))
            fid = str(d.get("fid") or "").strip()
            if not k:
                continue
            self.rows.setdefault(k, d)
            if fid:
                self.by_key.setdefault(k, fid)
            nm = norm(d.get("name"))
            if nm and fid:
                self.by_name.setdefault(nm, []).append(fid)
                self.name_rows.setdefault(nm, []).append(d)
            cd = norm(d.get("material_code"))
            if cd and fid:
                self.by_code.setdefault(cd, fid)
        self.ok = True
        return self

    def load_from(self, conn):
        """用**调用方给的事务内连接**读（master_data_crud 自愈时避免开第二连接死锁）。"""
        try:
            from sqlalchemy import text
            rows = conn.execute(text(
                "SELECT match_key, name, material_code, fid, category, spec_note, "
                "usage_unit, purchase_unit, price_unit, price "
                "FROM material_master")).mappings().all()
        except Exception:                                        # noqa: BLE001
            self.ok = False
            return self
        for r in rows:
            d = dict(r)
            k = norm(d.get("match_key"))
            fid = str(d.get("fid") or "").strip()
            if not k:
                continue
            self.rows.setdefault(k, d)
            if fid:
                self.by_key.setdefault(k, fid)
            nm = norm(d.get("name"))
            if nm and fid:
                self.by_name.setdefault(nm, []).append(fid)
                self.name_rows.setdefault(nm, []).append(d)
            cd = norm(d.get("material_code"))
            if cd and fid:
                self.by_code.setdefault(cd, fid)
        self.ok = True
        return self

    def reset(self):
        self.by_key.clear()
        self.by_name.clear()
        self.by_code.clear()
        self.rows.clear()
        self.name_rows.clear()
        self.created = 0
        return self.load()

    # ------------------------------------------------------------ 查
    def _lookup(self, row):
        """在内存索引里找该行对应的主档 fid → (fid, matched_by, match_key)。

        匹配顺序（**每一条都是实测调出来的，别随意调**）：
          ① 行上已带 ERP 编号 → 按 material_code 反查（最硬，唯一无歧义）
          ② name 唯一命中（同名同料才算同一物料 —— 最贴合「物料」语义）
          ③ part_no → match_key，且**主档名称必须与行名一致**
             （实测 A1 在 '001-1' 是 FRAME 1、在另一张图是 UPPER 1：
              part_no 跨图纸会撞，只认键不看名会把两个部件绑成一个 fid）
          ④ part_type → match_key，同样要求名称一致（「方管」这类真类型才行，
             泛型词在 _usable_key 里已被挡掉）
          **material 不参与匹配**：它是计价键，外购行上是原材料牌号（Q235A），
          拿它当身份会把 LINK 1 / LEG 1 / FRAME 1 全绑到同一块钢板上。
        """
        row = row or {}
        n = norm(row.get("name"))
        # ① 行上已带 ERP 编号
        for fld in ("erp_material_code", "material_code"):
            v = norm(row.get(fld))
            if v and v in self.by_code:
                return self.by_code[v], "erp_code", ""
        # ② 名称命中：唯一 → 直接用；同名多行 → 用规格破歧义
        if n:
            hits = self.by_name.get(n) or []
            if len(hits) == 1:
                return hits[0], "name", self._key_of_fid(hits[0])
            if len(hits) > 1:
                fid, how = self._pick_spec_row(n, row)
                if fid:
                    return fid, how, self._key_of_fid(fid)
                # 规格也分不开 → 不猜（留空交给上层「新建/人工」），绝不随便绑一个
        # ③④ 键命中 + 名称一致
        for fld in ("part_no", "part_type"):
            v = row.get(fld)
            if not _usable_key(v):
                continue
            hit = self.by_key.get(norm(v))
            if not hit:
                continue
            hn = norm((self.rows.get(norm(v)) or {}).get("name"))
            if hn and n and hn != n:
                continue          # 同号不同名 → 是另一个物料，不能绑
            return hit, fld, norm(v)
        return "", "", ""

    def _pick_spec_row(self, name_key, row):
        """同名多行 → 用规格选中唯一那一行。返回 (fid, how)；选不中返回 ("", "")。

        实测必须做的场景（2026-11-06）：`多层板` 主档 6 行，spec_note 分别是
        `2440*1220*9 / *3 / *5`；厚度不同就是不同物料（按 m² 计价，单价不同）。
        只按名称绑会让 6 种多层板 / 30 种封边条全落同一个 fid，材料费必错。
        主档侧规格在 `spec_note`，解析侧在 `spec`（也兼容 `spec_note`）。
        行上没规格、或主档侧没数字 → 判不出，**不猜**。
        """
        want = row.get("spec") or row.get("spec_note") or ""
        cands = []
        for d in (self.name_rows.get(name_key) or []):
            fid = str(d.get("fid") or "").strip()
            if not fid:
                continue
            if _spec_hit(d.get("spec_note"), want) is True:   # 只要明确同规格
                cands.append(fid)
        uniq = list(dict.fromkeys(cands))
        if len(uniq) == 1:
            return uniq[0], "name+spec"
        # 规格分不开时的**确定性**兜底：match_key 与名称逐字相同的那行
        # （实测如 门吸：主档有 'MAGCATCH' 与 '门吸' 两行；'铝合金' vs 'AL' 同理。
        #   名称本身就当主键的行，是"按名称建档"的那一行，语义上正是同名行的正主）
        same = [str(d.get("fid") or "").strip()
                for d in (self.name_rows.get(name_key) or [])
                if norm(d.get("match_key")) == name_key and str(d.get("fid") or "").strip()]
        same = list(dict.fromkeys(same))
        if len(same) == 1:
            return same[0], "name=key"
        return "", ""

    def _key_of_fid(self, fid):
        for k, f in self.by_key.items():
            if f == fid:
                return k
        return ""

    def fid_of(self, row):
        """只查不建：命中返回主档 fid，否则空串。"""
        fid, _how, _k = self._lookup(row)
        return fid

    # ------------------------------------------------------------ 建
    def _key_for_new(self, row):
        """为新物料决定 match_key（主键，NOT NULL，≤32）。

        ★ 优先用 **name**（名称是「物料身份」最贴切的表达），不是 part_no：
          part_no 跨图纸会重复（A1 在两张图上分别是 FRAME 1 / UPPER 1），拿它做主键
          会让后建档的图纸覆盖前一张的物料 —— 主档里就会只剩一行 A1。
        只有名字判不出（空/纯泛型词）才退到 part_no，再退到 part_type。
        material **不参与**：它是计价键（Q235A），拿它建档会把所有钢件建成一条。

        ★ 同名不同规格必须建成**两行**（2026-11-06）：
          主档里「多层板」有 6 行（*3/*5/*9/*18/*25 厚），说明业务口径本身就是
          「同名称不同规格=不同物料」。若新行名字已被一行占住而规格不同，就把规格
          拼进 match_key（`封边条-450x270x9`），否则新行会与老行主键冲突 →
          create() 直接复用老 fid → 两种规格又并成一号，材料费必错。
        """
        base = material_identity_key(row)
        if not base:
            # ★ 2026-11-23（用户口径：物料库里只会有外购材料，不存在非采购物料）：
            #   旧实现这里「退一步哪怕泛型词也建一行」—— 实测就是这么造出
            #   `金属` / `塑料` / `木` 这些类别行，再被基础数据页当物料显示出来的。
            #   判不出物料身份 → 返回空串，让调用方走行级 fid 兜底，**不建主档**。
            return ""
        # 图纸名/图纸页名不能当物料键（解析落库曾把 pdf_name 写成 match_key）
        _pn = norm(row.get("pdf_name"))
        if _pn and norm(strip_source_tags(base)) == _pn:
            return ""
        # ★ 2026-11-09：match_key = 名称（无厚度）或 名称+厚度（有厚度）
        th = row.get("thickness_mm") or row.get("std_thickness")
        if th is not None:
            try:
                th_f = float(th)
                if th_f > 0:
                    base = f"{base}_{('%g' % th_f)}t"
            except (TypeError, ValueError):
                pass
        return self._uniq_key(base, row)

    def _uniq_key(self, base, row):
        """base 未被占用 → 直接用；被占且规格不同 → 拼规格；还撞 → 加序号。"""
        k = norm(base)
        old = self.rows.get(k)
        if old is None:
            return base[:32]
        # 已有这行：规格一致（或两边判不出）→ 视为同一物料，复用
        if _spec_hit(old.get("spec_note"), row.get("spec") or row.get("spec_note") or "") is not False:
            return base[:32]
        spec = str(row.get("spec") or row.get("spec_note") or "").strip()
        spec = re.sub(r"\s+", "", spec)
        cand = ("%s-%s" % (base, spec)) if spec else base
        cand = cand[:32]
        n = 2
        while norm(cand) in self.rows:
            suf = "-%d" % n
            cand = (("%s-%s" % (base, spec))[:32 - len(suf)] + suf) if spec else (base[:32 - len(suf)] + suf)
            n += 1
            if n > 50:                       # 兜底：极端情况下用序号硬开
                return ("%s-%d" % (base, n))[:32]
        return cand

    def create(self, row, category=""):
        """在 material_master 新建一行并返回其 fid（失败返回空串）。

        只写**最低限度**的必填列：match_key / name / material_code(空串) / price=0 /
        单位 / fid。单价与 ERP 编号留待采购补录与取号 —— 绝不臆造价格。
        """
        key = self._key_for_new(row)
        if not key:
            return ""
        k = norm(key)
        if k in self.by_key:                 # 并发/重复调用 → 直接复用
            return self.by_key[k]
        fid = make_fid(key)
        nm = str(row.get("name") or key).strip()[:64] or key
        # ★ 2026-11-23：`usage_unit` 是 NOT NULL 列。旧实现直接取 row 里的单位，
        #   解析行没带单位时就是空串 → INSERT 撞 NOT NULL 报错 → 这条物料**永远建不进档**
        #   （异常被吞成"返回空 fid"，看着像"判不出物料"，实际是写库失败）。
        #   现在空则复用缺口补档的同一套单位推断，再兜底「个」。
        _u = str(row.get("usage_unit") or row.get("purchase_unit") or "").strip()[:8]
        if not _u:
            try:
                from business_logic.biz_gap_detect import infer_material_units
                _u = str(infer_material_units(key)[0] or "").strip()[:8]
            except Exception:                                # noqa: BLE001
                _u = ""
        _u = _u or "个"
        # ★ spec_note 必须落**真实规格**（实测主档就是用这一列存规格：2440*1220*18）。
        #   若这里只写说明文字，新建行的规格就丢了 → 后续同名不同规格的行判不出
        #   `_spec_hit` → 又会被并回同一个 fid，规格区分白做。
        # ★ 2026-11-23：spec_note 是「规格」列（`2440*1220*18`）。旧实现判不出规格时
        #   写一句「自动建档（BOM 行匹配不到物料主档…）」进去 —— 于是基础数据页的
        #   规格列全是这句话，且 `_spec_hit` 拿它跟规格比对永远判不出，同名不同规格
        #   的行会被并回同一个 fid。判不出就留空，别把说明文字当规格存。
        _spec = str(row.get("spec") or row.get("spec_note") or "").strip()[:64]
        payload = {
            "match_key": key,
            # 业务含义「尚未取 ERP 编号」；该列 NOT NULL，所以给空串而不是 None
            "material_code": "",
            "name": nm,
            "category": (str(category or row.get("category") or "").strip()[:32] or None),
            "price": 0,
            "usage_unit": _u,
            "purchase_unit": _u,
            "price_unit": _u,
            "currency": "RMB",
            "spec_note": _spec,
            "erp_match_status": "parsed_missing",
            "fid": fid,
        }
        try:
            from sqlalchemy import text
            from common.db_common import engine
            # ★ 2026-11-06 关键修复：**必须复用调用方的事务连接**。
            #   旧实现无条件 `with engine().begin()` —— 自开独立事务，
            #   调用方 rollback 也撤不掉（实测：回填"预演"把 21 行图纸件
            #   真写进了主档，预演变真写）。有 _conn 就走它，事务边界归调用方。
            if self._conn is not None:
                self._conn.execute(text(
                    "INSERT INTO material_master (match_key, material_code, name, category, "
                    "price, usage_unit, purchase_unit, price_unit, currency, spec_note, "
                    "erp_match_status, fid, updated_at) "
                    "VALUES (:match_key, :material_code, :name, :category, :price, "
                    ":usage_unit, :purchase_unit, :price_unit, :currency, :spec_note, "
                    ":erp_match_status, :fid, GETDATE())"), payload)
            else:
                with engine().begin() as c:
                    # 幂等：主键已存在就只补 fid（并发下先到的赢）
                    c.execute(text(
                        "INSERT INTO material_master (match_key, material_code, name, category, "
                        "price, usage_unit, purchase_unit, price_unit, currency, spec_note, "
                        "erp_match_status, fid, updated_at) "
                        "VALUES (:match_key, :material_code, :name, :category, :price, "
                        ":usage_unit, :purchase_unit, :price_unit, :currency, :spec_note, "
                        ":erp_match_status, :fid, GETDATE())"), payload)
        except Exception:                                        # noqa: BLE001
            # 已存在（PK 冲突）→ 回读一次拿现成 fid；其它失败 → 返回空，调用方兜底
            try:
                from sqlalchemy import text
                from common.db_common import engine
                if self._conn is not None:
                    got = self._conn.execute(text(
                        "SELECT fid FROM material_master WHERE match_key=:k"),
                        {"k": key}).scalar()
                else:
                    with engine().connect() as c:
                        got = c.execute(text(
                            "SELECT fid FROM material_master WHERE match_key=:k"),
                            {"k": key}).scalar()
                if got:
                    self._remember(key, nm, "", str(got), payload)
                    return str(got)
            except Exception:                                    # noqa: BLE001
                pass
            return ""
        self._remember(key, nm, "", fid, payload)
        self.created += 1
        return fid

    def _remember(self, key, name, code, fid, payload=None):
        k = norm(key)
        self.by_key.setdefault(k, fid)
        row = dict(payload or {}, match_key=key, name=name, fid=fid)
        self.rows.setdefault(k, row)
        nm = norm(name)
        if nm:
            self.by_name.setdefault(nm, []).append(fid)
            # ★ name_rows 必须同步，否则本进程内新建的同名第二规格行无法被
            #   _pick_spec_row 看到 → 后续同图行会继续命中「名称唯一」的老 fid
            self.name_rows.setdefault(nm, []).append(row)
        cd = norm(code)
        if cd:
            self.by_code.setdefault(cd, fid)

    def fid_of_or_new(self, row, create=True, category=""):
        """查 → 查不到且 create=True 就新增主档行。返回 (fid, source)。

        source：matched:<field> = 命中主档；created = 本次新建；"" = 判不出/未建。
        ★ create 也有准入闸（is_procurable_material）：图纸件/自制件即使查不到
          主档也不新建，返回空串让调用方走行级兜底 —— 否则它们会被当材料缺口推 ERP。
        """
        fid, how, _k = self._lookup(row)
        if fid:
            return fid, "matched:%s" % how
        if not create:
            return "", ""
        if not is_procurable_material(row):
            return "", "skip:not_material"
        fid = self.create(row, category=category)
        return (fid, "created") if fid else ("", "")

    # ------------------------------------------------------------ BOM 树专用
    def fid_for_tree_row(self, row, seq=None, used=None):
        """bom_tree 行要写的 fid。本图内同一物料第 2 次起追加 `#<seq>`。

        ★★ 索引口径（2026-11-06 已修正，别再改回去）：
          `bom_tree` 上 `uq_bom_tree_fid` = **`(pdf_name, fid)`** 唯一
          （主键另是 `(pdf_name, seq)`）。
          旧定义是 `(fid)` 单列全表唯一 —— 那逼得「同一物料出现在多张图」时，
          除第一张图外所有图的行都得带 `#seq` 后缀，于是 `bom_tree.fid` 永远不等于
          `material_master.fid`，用户要的「共用一套 fid」直接失效（实测 10 张图里
          有 5 组物料跨图重复）。改成 `(pdf_name, fid)` 后：**一张图内**同一物料
          只能出现一次，**跨图**可以共用同一物料 fid —— 语义与主键同构，正确。

        used：**本图**已发 fid 集合（一次 build/save 内维护）。None 则不做去重。
        首行保留纯物料 fid，这样「物料主档 ↔ BOM 首行」能直接对上；
        同图第 2 次出现才加后缀，保证 `(pdf_name, fid)` 不撞。
        """
        fid, _src = self.fid_of_or_new(row)
        if not fid:
            return ""
        if used is None:
            return fid
        if fid in used:
            suf = "" if seq is None else "#%s" % seq
            cand = (fid[:FID_LEN - len(suf)] + suf) if suf else fid
            n = 2
            while cand in used:                       # 极端撞车 → 再叠序号
                suf = "#%s_%d" % ("" if seq is None else seq, n)
                cand = fid[:FID_LEN - len(suf)] + suf
                n += 1
            used.add(cand)
            return cand
        used.add(fid)
        return fid


def fid_index(force=False):
    """进程级共享索引（懒加载）。force=True 强制重读。"""
    global _IDX
    with _LOCK:
        if force or _IDX is None or not _IDX.ok:
            _IDX = FidIndex()
        return _IDX


def reset_index():
    """物料主档有外部写入（补全 / 取号 / 前端编辑）后调一次，让下一次查询看到新行。"""
    global _IDX
    with _LOCK:
        _IDX = None


def fid_of(row, create=False, category=""):
    """便捷入口：单行 → fid（默认只查不建）。"""
    return fid_index().fid_of_or_new(row, create=create, category=category)[0]


def ensure_fid(row, category=""):
    """便捷入口：单行 → fid，查不到就新增主档行（补全/落库用）。"""
    return fid_index().fid_of_or_new(row, create=True, category=category)[0]


def backfill_material_master_fid():
    """主档自愈：把 material_master 里 fid 空/与规则不一致的行按规则补齐。

    幂等。返回 {fixed, total}。只改 fid，不碰任何业务列。
    """
    fixed = total = 0
    try:
        from sqlalchemy import text
        from common.db_common import engine
        with engine().begin() as c:
            rows = c.execute(text(
                "SELECT match_key, fid FROM material_master")).mappings().all()
            total = len(rows)
            for r in rows:
                mk = str(r["match_key"] or "").strip()
                if not mk:
                    continue
                want = make_fid(mk)
                if str(r["fid"] or "").strip() != want:
                    c.execute(text(
                        "UPDATE material_master SET fid=:f WHERE match_key=:k"),
                        {"f": want, "k": mk})
                    fixed += 1
    except Exception:                                            # noqa: BLE001
        pass
    if fixed:
        reset_index()
    return {"fixed": fixed, "total": total}

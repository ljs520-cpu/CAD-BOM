# -*- coding: utf-8 -*-
"""biz_confirm —— 人工确认态 + 反馈闭环（2026-10-23）。

背景（实测「无锡26040277建发青江悦府2-2-102混油柜单」）
--------------------------------------------------
该 DWG **没有任何明细表**（DXF 全布局 + 59 个块扫描零命中）→ ATTRIB 直读为空
→ 走「视觉主提取」，20 行 BOM **全部**由 VLM 推断（每行 `_src="ai"`）。
人工复核后发现 12/13 块板件规格错（把横剖图总深 600 当成了柜高，柜高其实是 185）。

这暴露出两个问题：
  ① **AI 推断没法被看见、被认可** —— 界面上没有「这行是 AI 猜的、已被谁确认过」
     的留痕，人只能凭记忆改表，改完下次解析又打回原形。
  ② **人工修正没有沉淀** —— 今天纠正的「左侧板 585×185×18」，下次解析另一张
     混油柜图纸时模型仍然不知道「这类柜子的侧板规格该长这样」。

所以本模块做两件事（缺一不可）：

  A. **确认态**（每行）：`confirm_state` / `confirm_by` / `confirm_at` /
     `confirm_note`，值 = pending(未确认) / confirmed(已确认) / edited(人工修正)。
     写在部件行里 → 随 parts_json 与 cad_parse_parts.extra_json 落库（免改 DDL），
     程序里的「只补空不覆盖」铁律不受影响（确认态是**标记**，不是业务字段）。

  B. **确认样本库**（跨图纸）：人工确认/修正过的行 → upsert 进
     `parse_confirm_sample` 表（键 = 产品名 + 部件名）。下次解析同类图纸时，
     把这些「已确认口径」检索出来注入 AI 提示词 —— 模型沿用**口径**
     （命名写法 / 规格格式 / 材质键 / 计量单位），但**尺寸与数量仍按本图实测重算**
     （绝不照抄历史数值，否则就是拿旧图编新图）。

  C. **命中率**：AI 行里有多少已被人工确认/修正 —— 可观测的「AI 准不准」指标。

口径边界（项目铁律）
------------------
· 本模块**只标记、只检索、只统计**，绝不改 BOM 的数量 / 用量 / 规格 / 材质；
· 样本注入只提供「口径」，数值一律要求模型按本图重算（提示词里明写）；
· 样本库是**只增不删**的累积资产；同一 key 后写的覆盖先写的（保留最新口径 + 命中计数）；
· 任何 DB 异常一律静默降级（返回空/False），绝不拖垮解析主流程。

相似度口径
----------
· 部件名相似度 = **字符二元组 Jaccard**（中文无空格分词，二元组最稳）：
  「左侧板」vs「左侧板B」→ 高；「左侧板」vs「背板」→ 低。
· 品类关键词：从产品名/文件名里抽「床头柜 / 鞋柜 / 书柜 / 衣柜 / 电视柜 / 柜 /
  桌 / 椅 / 沙发 / 茶几 / 床 …」（长词优先），用于粗筛。
· 综合得分 = 品类命中 + 部件名 Jaccard；同产品名（sample_key 前段全等）额外加权。
"""

import datetime as dt
import json
import os as _os
import re
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

# --------------------------------------------------------------------------
# 确认态取值
# --------------------------------------------------------------------------
ST_PENDING = "pending"        # 未确认（AI 推断行默认态；图纸行不需要确认）
ST_CONFIRMED = "confirmed"    # 人工看过，确认无误
ST_EDITED = "edited"          # 人工改过（改后的值才是权威值）

STATE_FIELD = "confirm_state"
BY_FIELD = "confirm_by"
AT_FIELD = "confirm_at"
NOTE_FIELD = "confirm_note"

# --------------------------------------------------------------------------
# 品类关键词（长词优先：先命中「床头柜」再命中「柜」）
# --------------------------------------------------------------------------
_CATEGORY_RULES = [
    ("床头柜", "床头柜"), ("玄关柜", "玄关柜"), ("电视柜", "电视柜"),
    ("餐边柜", "餐边柜"), ("储物柜", "储物柜"), ("书柜", "书柜"),
    ("鞋柜", "鞋柜"), ("衣柜", "衣柜"), ("酒柜", "酒柜"),
    ("斗柜", "斗柜"), ("吊柜", "吊柜"), ("地柜", "地柜"),
    ("茶几", "茶几"), ("榻", "榻"), ("沙发", "沙发"),
    ("柜", "柜"), ("桌", "桌"), ("椅", "椅"), ("床", "床"),
    ("镜", "镜"), ("板", "板"),
]

# 规格里的数字 → 占位符，得到「规格写法模板」（###x###x##）
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

# --------------------------------------------------------------------------
# 建表 DDL（SQL Server；与 common/db_seed.py 的方言化 DDL 同步登记）
# --------------------------------------------------------------------------
SAMPLE_TABLE_SQL = """
CREATE TABLE parse_confirm_sample (
    id             BIGINT IDENTITY(1,1) PRIMARY KEY,
    sample_key     NVARCHAR(256)  NOT NULL,
    pdf_name       NVARCHAR(128)      NULL,
    product_name   NVARCHAR(128)      NULL,
    category       NVARCHAR(32)       NULL,
    part_name      NVARCHAR(128)  NOT NULL,
    part_no        NVARCHAR(64)       NULL,
    spec           NVARCHAR(256)      NULL,
    spec_pattern   NVARCHAR(64)       NULL,
    material       NVARCHAR(64)       NULL,
    part_type      NVARCHAR(64)       NULL,
    qty            DECIMAL(18,4)      NULL,
    usage          DECIMAL(18,4)      NULL,
    usage_unit     NVARCHAR(16)       NULL,
    make_type      NVARCHAR(16)       NULL,
    parent         NVARCHAR(64)       NULL,
    confirm_state  NVARCHAR(16)       NULL,
    confirm_by     NVARCHAR(64)       NULL,
    confirm_at     DATETIME           NULL,
    note           NVARCHAR(500)      NULL,
    hit_count      INT                NULL,
    created_at     DATETIME           NULL,
    updated_at     DATETIME           NULL,
    CONSTRAINT uk_parse_confirm_sample UNIQUE (sample_key)
)"""

_READY = set()
_ENGINES = {}


# ---------------------------------------------------------------- 基础工具
def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def _fit(v, n):
    return _s(v)[:n]


def _f(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _now():
    return dt.datetime.now()


def _stamp():
    return _now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 归一 / 相似度
def norm_text(s):
    """归一：去空白 + 全角转半角 + 小写。用于部件名 / 产品名比对。"""
    s = _s(s)
    if not s:
        return ""
    out = []
    for ch in s:
        code = ord(ch)
        if code == 0x3000:
            out.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out).strip().lower()


def category_of(*texts):
    """从产品名/文件名里抽品类关键词（长词优先）；抽不到返回空串。"""
    blob = " ".join(_s(t) for t in texts if _s(t))
    if not blob:
        return ""
    for kw, cat in _CATEGORY_RULES:
        if kw in blob:
            return cat
    return ""


def bigrams(s):
    """字符二元组集合（中文相似度用；单字返回 {字}）。"""
    s = norm_text(s)
    if not s:
        return set()
    if len(s) == 1:
        return {s}
    return {s[i:i + 2] for i in range(len(s) - 1)}


def jaccard(a, b):
    """二元组 Jaccard 相似度（0~1）。"""
    A, B = bigrams(a), bigrams(b)
    if not A or not B:
        return 0.0
    return round(len(A & B) / float(len(A | B)), 4)


def spec_pattern(spec):
    """规格写法模板：585x600x18 → ###x###x##（数字统一占位）。

    给模型看的是**写法**不是数值 —— 数值必须按本图实测重算。
    """
    s = _s(spec)
    if not s:
        return ""
    return _NUM_RE.sub("#", s)


def sample_key(product_name, part_name, category=""):
    """样本唯一键 = 品类关键词 | 归一部件名。

    为什么**不**把产品名放进键里：产品名带项目号/订单号（「无锡26040277建发青江
    悦府2-2-102混油柜单」），每张图都不一样 —— 用它做键，样本永远只对得上这一张图，
    闭环就成了空转。按「品类 + 部件名」建键，才能跨图纸复用（这才是闭环的意义）。
    代价：同品类同部件名只留一条口径 —— **后确认的覆盖先确认的**（人工修正优先）。
    """
    cat = category or category_of(product_name, part_name)
    return "%s|%s" % (cat, norm_text(part_name))


# ---------------------------------------------------------------- 确认态读写
def confirm_state(part):
    """取一行的确认态；没标过返回 pending。"""
    if not isinstance(part, dict):
        return ST_PENDING
    st = _s(part.get(STATE_FIELD)).lower()
    return st if st in (ST_CONFIRMED, ST_EDITED, ST_PENDING) else ST_PENDING


def is_ai_row(part):
    """该行是否是 AI 语义层推断出来的（_src='ai'）。"""
    return isinstance(part, dict) and _s(part.get("_src")).lower() == "ai"


def is_product_body_row(part):
    """该行是不是「产品本体」行（总装图那一行），不参与部件复核统计。

    ★ 2026-11-24（用户实报「为啥多了条数据 圆弧切角边柜」）：产品本体行在建树时
      已经折进产品节点（界面上它是产品那一层，不是可点的部件行）。旧统计把它算成
      「1 行 AI 推断待确认」，页头提示「还有 1 行没人复核」，列表里却找不到该行 ——
      提示与实际行数对不上。产品行在这里一律不计入 AI 行/待复核。
    """
    if not isinstance(part, dict):
        return False
    if part.get("_is_product_row") or part.get("_product_self_row") \
            or part.get("_is_product_body"):
        return True
    if str(part.get("goods_type") or "").strip() == "1":
        return True
    _ex = part.get("extra_json")
    if isinstance(_ex, str) and _ex.strip():
        try:
            _ex = json.loads(_ex)
        except Exception:                                  # noqa: BLE001
            _ex = {}
    return isinstance(_ex, dict) and bool(_ex.get("_is_product_row"))


def set_confirm(part, state, by="", at=None, note=""):
    """就地写确认态（返回同一 dict）。"""
    part[STATE_FIELD] = state
    if by:
        part[BY_FIELD] = _fit(by, 64)
    part[AT_FIELD] = at or _stamp()
    if note:
        part[NOTE_FIELD] = _fit(note, 500)
    return part


def clear_confirm(part):
    """清除确认态（回到未确认）。"""
    if isinstance(part, dict):
        part.pop(STATE_FIELD, None)
        part.pop(BY_FIELD, None)
        part.pop(AT_FIELD, None)
        part.pop(NOTE_FIELD, None)
    return part


def mark_parts(parts, part_nos=None, action="confirm", by="", note="",
               ai_only=False, at=None):
    """批量标记确认态。

    参数
    ----
    parts     : 部件行列表（**不被修改**，返回新副本）
    part_nos  : 要标记的部件号（None/空 = 全部符合条件的行）
    action    : confirm=已确认 / edit=人工修正 / reset=清空确认态
    by        : 操作人
    note      : 备注
    ai_only   : True=只作用于 AI 推断行（图纸原生行本来就不需要确认）

    返回 (new_parts, report)
    ----
    """
    act = _s(action).lower() or "confirm"
    if act not in ("confirm", "edit", "reset"):
        raise ValueError("action 只能是 confirm / edit / reset")
    want = {str(x).strip() for x in (part_nos or []) if str(x).strip()}
    at = at or _stamp()
    new_parts = [dict(p) if isinstance(p, dict) else p for p in (parts or [])]
    report = {"action": act, "by": _fit(by, 64), "note": _fit(note, 500),
              "ai_only": bool(ai_only), "marked": [], "skipped": [],
              "count": 0}
    for p in new_parts:
        if not isinstance(p, dict):
            continue
        no = _s(p.get("part_no")) or _s(p.get("name"))
        if want and no not in want:
            report["skipped"].append({"part_no": no, "name": _s(p.get("name")),
                                      "reason": "不在选中范围"})
            continue
        if ai_only and not is_ai_row(p):
            report["skipped"].append({"part_no": no, "name": _s(p.get("name")),
                                      "reason": "非 AI 推断行"})
            continue
        if act == "reset":
            clear_confirm(p)
        else:
            set_confirm(p, ST_CONFIRMED if act == "confirm" else ST_EDITED,
                        by=by, at=at, note=note)
        report["marked"].append({"part_no": no, "name": _s(p.get("name")),
                                 "state": ("pending" if act == "reset"
                                           else (ST_CONFIRMED if act == "confirm"
                                                 else ST_EDITED))})
    report["count"] = len(report["marked"])
    return new_parts, report


def quality_report(parts):
    """AI 确认命中率（可观测指标）。

    · ai        —— AI 推断行数
    · confirmed —— 已人工确认
    · edited    —— 已人工修正
    · pending   —— 还没人看过（**这才是真正的风险行**）
    · hit_rate  —— (confirmed+edited)/ai，None 表示本图没有 AI 行
    """
    ai = [p for p in (parts or [])
          if is_ai_row(p) and not is_product_body_row(p)]
    confirmed = edited = 0
    for p in ai:
        st = confirm_state(p)
        if st == ST_CONFIRMED:
            confirmed += 1
        elif st == ST_EDITED:
            edited += 1
    n = len(ai)
    return {
        "total": len(parts or []),
        "ai": n,
        "confirmed": confirmed,
        "edited": edited,
        "pending": max(0, n - confirmed - edited),
        "hit_rate": (round((confirmed + edited) / float(n), 4) if n else None),
    }


# ---------------------------------------------------------------- 样本构造
def build_samples(parts, pdf_name="", product_name="", by="", at=None):
    """从部件行里挑出「已确认 / 已修正」的行 → 样本 dict 列表（纯函数，不落库）。

    只有确认过的行才进样本库 —— 未经确认的 AI 推断值不能反过来教 AI（那是
    把猜测固化成「历史经验」）。
    """
    out = []
    at = at or _stamp()
    prod = _s(product_name) or _s(pdf_name)
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        st = confirm_state(p)
        if st not in (ST_CONFIRMED, ST_EDITED):
            continue
        name = _s(p.get("name"))
        if not name:
            continue
        spec = _s(p.get("spec"))
        cat = category_of(prod, name)
        out.append({
            "sample_key": sample_key(prod, name, cat),
            "pdf_name": _fit(pdf_name, 128),
            "product_name": _fit(prod, 128),
            "category": _fit(cat, 32),
            "part_name": _fit(name, 128),
            "part_no": _fit(p.get("part_no"), 64),
            "spec": _fit(spec, 256),
            "spec_pattern": _fit(spec_pattern(spec), 64),
            "material": _fit(p.get("material"), 64),
            "part_type": _fit(p.get("part_type"), 64),
            "qty": _f(p.get("qty")),
            "usage": _f(p.get("usage")),
            "usage_unit": _fit(p.get("usage_unit"), 16),
            "make_type": _fit(p.get("make_type"), 16),
            "parent": _fit(p.get("parent"), 64),
            "confirm_state": st,
            "confirm_by": _fit(by or p.get(BY_FIELD), 64),
            "confirm_at": at,
            "note": _fit(p.get(NOTE_FIELD), 500),
        })
    return out


def rank_samples(samples, product_name="", part_names=None, limit=40,
                 min_score=0.34):
    """同类样本检索：按「产品名 + 部件名相似度」排序。

    samples   : 样本 dict 列表（来自 DB 或测试夹具）
    product   : 本图产品名（文件名 / 图纸产品名）
    part_names: 本图出现的部件名（用来判「这个部件是不是同款」）
    返回按得分降序的样本列表（每条附加 score / matched_part）。
    """
    prod = norm_text(product_name)
    cat = category_of(product_name)
    names = [norm_text(n) for n in (part_names or []) if _s(n)]
    scored = []
    for s in (samples or []):
        if not isinstance(s, dict):
            continue
        sp = norm_text(s.get("product_name"))
        sname = norm_text(s.get("part_name"))
        score = 0.0
        reason = []
        # ★ 从规则配置读取评分权重
        from business_logic.bom_rules import get_rules as _get_rules
        _conf_rules = _get_rules("confirm_rules") or {}
        _score_exact = float(_conf_rules.get("score_exact_match", 0.6))
        _score_fuzzy = float(_conf_rules.get("score_fuzzy_match", 0.25))

        if prod and sp and prod == sp:
            score += _score_exact
            reason.append("同产品")
        elif cat and _s(s.get("category")) == cat:
            score += _score_fuzzy
            reason.append("同品类")
        best = 0.0
        best_n = ""
        for n in names:
            j = jaccard(sname, n)
            if j > best:
                best, best_n = j, n
        if best >= min_score:
            score += best * 0.6
            reason.append("部件名相似")
        if score <= 0:
            continue
        item = dict(s)
        item["score"] = round(score, 4)
        item["reason"] = "、".join(reason) or "弱相关"
        item["matched_part"] = best_n
        scored.append(item)
    scored.sort(key=lambda x: (-x["score"], x.get("part_name") or ""))
    return scored[:max(0, int(limit or 0)) or 40]


def prompt_payload(samples, limit=40):
    """把样本压成注入 AI 提示词的精简载荷（只给口径，不给可照抄的数值）。"""
    out = []
    for s in (samples or [])[:max(0, int(limit or 0)) or 40]:
        if not isinstance(s, dict):
            continue
        item = {
            "part": _s(s.get("part_name")),
            "spec_format": _s(s.get("spec_pattern")) or spec_pattern(s.get("spec")),
            "material_key": _s(s.get("material")),
            "part_type": _s(s.get("part_type")),
            "unit": _s(s.get("usage_unit")),
            "make_type": _s(s.get("make_type")),
        }
        if _s(s.get("note")):
            item["note"] = _s(s.get("note"))[:120]
        out.append(item)
    return out


def prompt_rules(samples, limit=40):
    """生成提示词里的「已确认口径」文字块（没有样本返回空串）。"""
    items = prompt_payload(samples, limit)
    if not items:
        return ""
    lines = []
    for it in items:
        bits = ["部件名写法「%s」" % it["part"]]
        if it.get("spec_format"):
            bits.append("规格写法模板 %s（数值按本图实测填）" % it["spec_format"])
        if it.get("material_key"):
            bits.append("材质键参考 %s（本图能读出材质则以本图为准）" % it["material_key"])
        if it.get("part_type"):
            bits.append("类型 %s" % it["part_type"])
        if it.get("unit"):
            bits.append("用量单位 %s" % it["unit"])
        if it.get("make_type"):
            bits.append("自制/外购 %s" % it["make_type"])
        if it.get("note"):
            bits.append("备注 %s" % it["note"])
        lines.append("- " + "；".join(bits))
    return ("【已确认口径（历史同类图纸经人工复核，优先沿用）】\n"
            + "\n".join(lines)
            + "\n⚠ 只沿用**写法与口径**（命名 / 规格格式 / 材质键 / 单位 / 自制外购）；"
              "**尺寸与数量必须按本图实测重新计算**，严禁照抄历史数值。")


# ---------------------------------------------------------------- 连接 / 建表
def _local_url():
    """本地库连接串（★ 2026-10-30 收拢：common.master_crud.local_url）。"""
    from common import master_crud as _mc
    return _mc.local_url()


def _engine(url=None):
    """按连接串缓存 engine（样本库独立于主连接池）。
    ★ 2026-10-30 收拢：common.master_crud.engine。"""
    from common import master_crud as _mc
    return _mc.engine(url, _ENGINES, _local_url)


def ensure_table(eng=None):
    """幂等建 parse_confirm_sample；失败抛异常（由 API 翻译成 500）。
    ★ 2026-10-30 收拢：common.master_crud.ensure_table。"""
    from common import master_crud as _mc
    return _mc.ensure_table("parse_confirm_sample", SAMPLE_TABLE_SQL,
                            ready=_READY, label="确认", eng=eng)


# ---------------------------------------------------------------- 样本库读写
def upsert_samples(samples, url=None):
    """把样本写进样本库（同 key 覆盖，保留首次创建时间 + 累加命中数）。

    返回写入条数；DB 异常静默返回 0（不拖垮解析/保存主流程）。
    """
    rows = [s for s in (samples or []) if isinstance(s, dict) and _s(s.get("sample_key"))]
    if not rows:
        return 0
    try:
        eng = _engine(url)
        ensure_table(eng)
        now = _now()
        payload = []
        for s in rows:
            payload.append({
                "k": _fit(s.get("sample_key"), 256),
                "pdf": _fit(s.get("pdf_name"), 128),
                "prod": _fit(s.get("product_name"), 128),
                "cat": _fit(s.get("category"), 32),
                "pname": _fit(s.get("part_name"), 128),
                "pno": _fit(s.get("part_no"), 64),
                "spec": _fit(s.get("spec"), 256),
                "pat": _fit(s.get("spec_pattern"), 64),
                "mat": _fit(s.get("material"), 64),
                "ptype": _fit(s.get("part_type"), 64),
                "qty": _f(s.get("qty")),
                "usage": _f(s.get("usage")),
                "uunit": _fit(s.get("usage_unit"), 16),
                "mtype": _fit(s.get("make_type"), 16),
                "parent": _fit(s.get("parent"), 64),
                "cstate": _fit(s.get("confirm_state"), 16),
                "cby": _fit(s.get("confirm_by"), 64),
                "cat_at": s.get("confirm_at") or now,
                "note": _fit(s.get("note"), 500),
                "t": now,
            })
        with eng.begin() as c:
            for p in payload:
                hit = c.execute(text(
                    "SELECT id, hit_count FROM parse_confirm_sample WHERE sample_key=:k"),
                    {"k": p["k"]}).first()
                if hit:
                    c.execute(text(
                        "UPDATE parse_confirm_sample SET pdf_name=:pdf, product_name=:prod,"
                        " category=:cat, part_name=:pname, part_no=:pno, spec=:spec,"
                        " spec_pattern=:pat, material=:mat, part_type=:ptype, qty=:qty,"
                        " usage=:usage, usage_unit=:uunit, make_type=:mtype,"
                        " parent=:parent, confirm_state=:cstate,"
                        " confirm_by=:cby, confirm_at=:cat_at, note=:note,"
                        " updated_at=:t WHERE sample_key=:k"), p)
                else:
                    c.execute(text(
                        "INSERT INTO parse_confirm_sample (sample_key, pdf_name, product_name,"
                        " category, part_name, part_no, spec, spec_pattern, material, part_type,"
                        " qty, usage, usage_unit, make_type, parent, confirm_state,"
                        " confirm_by, confirm_at, note, hit_count, created_at, updated_at)"
                        " VALUES (:k, :pdf, :prod, :cat, :pname, :pno, :spec, :pat, :mat, :ptype,"
                        " :qty, :usage, :uunit, :mtype, :parent, :cstate, :cby,"
                        " :cat_at, :note, 0, :t, :t)"), p)
        return len(payload)
    except Exception as e:                                       # noqa: BLE001
        print("[提示] 确认样本入库失败（不影响本次确认）：%s: %s"
              % (type(e).__name__, str(e)[:120]))
        return 0


def delete_samples_by_pdf(pdf_name, url=None):
    """删除某份图纸沉淀的样本（撤销确认时用）。异常静默返回 0。

    为什么必须删：人工 reset（撤销确认）后样本若还留着，下次解析同类图纸仍会
    把它注入提示词 —— 用户明明撤销了，AI 却继续照它推断（2026-10-24 实测）。
    """
    key = _s(pdf_name)
    if not key:
        return 0
    try:
        eng = _engine(url)
        ensure_table(eng)
        with eng.begin() as c:
            r = c.execute(text(
                "DELETE FROM parse_confirm_sample WHERE pdf_name=:p"), {"p": key})
            return int(r.rowcount or 0)
    except Exception as e:                                       # noqa: BLE001
        print("[提示] 确认样本清理失败（忽略）：%s: %s"
              % (type(e).__name__, str(e)[:120]))
        return 0


def sync_record_samples(pdf_name, parts, product_name="", by="", url=None):
    """让样本库与本记录**当前确认态**一致：先删本记录旧样本，再按已确认行重建。

    只 upsert 不删会让「撤销确认」失效（旧口径仍被注入提示词），所以每次落库
    都按当前确认态重建本记录的样本。返回 (删除数, 写入数)。
    """
    key = _s(pdf_name)
    if not key:
        return (0, 0)
    n_del = delete_samples_by_pdf(key, url=url)
    smp = build_samples(parts, pdf_name=key, product_name=product_name, by=by)
    n_up = upsert_samples(smp, url=url) if smp else 0
    return (n_del, n_up)


def mark_samples_hit(sample_keys, url=None):
    """样本被真正注入 AI 提示词时计一次命中（hit_count）。异常静默返回 0。"""
    keys = [str(k).strip() for k in (sample_keys or []) if str(k).strip()]
    if not keys:
        return 0
    try:
        eng = _engine(url)
        ensure_table(eng)
        with eng.begin() as c:
            for k in keys:
                c.execute(text(
                    "UPDATE parse_confirm_sample SET hit_count=ISNULL(hit_count,0)+1"
                    " WHERE sample_key=:k"), {"k": k})
        return len(keys)
    except Exception as e:                                       # noqa: BLE001
        print("[提示] 确认样本命中计数失败（忽略）：%s: %s"
              % (type(e).__name__, str(e)[:120]))
        return 0


def query_samples(url=None, limit=500):
    """读样本库（全部，供上层做相似检索）。异常返回 []。"""
    try:
        eng = _engine(url)
        ensure_table(eng)
        with eng.connect() as c:
            rows = c.execute(text(
                "SELECT TOP (:lim) sample_key, pdf_name, product_name, category, part_name,"
                " part_no, spec, spec_pattern, material, part_type, qty, usage, usage_unit,"
                " make_type, parent, confirm_state, confirm_by, confirm_at, note,"
                " hit_count FROM parse_confirm_sample ORDER BY updated_at DESC"),
                {"lim": int(limit or 500)}).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d["qty"] = _f(d.get("qty"))
            d["usage"] = _f(d.get("usage"))
            for k in ("pdf_name", "product_name", "category", "part_name", "part_no",
                      "spec", "spec_pattern", "material", "part_type", "usage_unit",
                      "make_type", "parent", "confirm_state", "confirm_by", "note"):
                d[k] = _s(d.get(k))
            out.append(d)
        return out
    except Exception as e:                                       # noqa: BLE001
        print("[提示] 确认样本读取失败（按无样本处理）：%s: %s"
              % (type(e).__name__, str(e)[:120]))
        return []


def similar_samples(product_name="", part_names=None, limit=40, url=None,
                    min_score=0.34):
    """便捷入口：读库 → 相似检索 → 返回样本列表（解析链用）。"""
    alls = query_samples(url=url)
    if not alls:
        return []
    return rank_samples(alls, product_name=product_name,
                        part_names=part_names, limit=limit, min_score=min_score)


def sample_stats(url=None):
    """样本库统计（界面展示用）。异常返回空统计。"""
    base = {"total": 0, "products": 0, "categories": 0, "confirmed": 0, "edited": 0}
    try:
        eng = _engine(url)
        ensure_table(eng)
        with eng.connect() as c:
            row = c.execute(text(
                "SELECT COUNT(*) AS n, COUNT(DISTINCT product_name) AS p,"
                " COUNT(DISTINCT category) AS g,"
                " SUM(CASE WHEN confirm_state='confirmed' THEN 1 ELSE 0 END) AS cf,"
                " SUM(CASE WHEN confirm_state='edited' THEN 1 ELSE 0 END) AS ed"
                " FROM parse_confirm_sample")).mappings().first()
        if row:
            base = {"total": int(row.get("n") or 0),
                    "products": int(row.get("p") or 0),
                    "categories": int(row.get("g") or 0),
                    "confirmed": int(row.get("cf") or 0),
                    "edited": int(row.get("ed") or 0)}
    except Exception as e:                                       # noqa: BLE001
        print("[提示] 确认样本统计失败：%s: %s" % (type(e).__name__, str(e)[:120]))
    return base

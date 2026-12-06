# -*- coding: utf-8 -*-
"""规则目录生成器：从审计报告 markdown 抽取结构化规则目录
    -> web/static/data/rule_catalog.json（前端「解析规则」页的单一真源）。

2026-11-23 产品经理重构：审计报告仍是语义来源，但目录不再按 2.1–2.8
细阶段平铺 84 条；在抽取完原 84 条后，用 scripts/rule_merge_map.py 合并为
5 个业务大类 / 28 条规则。原 R 编号保留在每条规则的 merged_from 里可追溯，
底层算法函数保持原实现，避免为了「合并目录」改坏解析行为。

剔除口径：R78/R79（quantity/filter 数据段，代码已删）不抽取；
R62（订单 BOM / Excel 对账）是用户测试数据，不进程序目录（见 EXCLUDE_RULE_IDS）。

用法：python scripts/gen_rule_catalog.py
数据源单一：docs/识图拆图规则审计报告_20261114.md。审计报告更新后重跑本脚本即可刷新目录，
不要在前端或 JSON 里手改规则（手改会在下次生成时丢失）。
"""
import json, re, os, datetime
from collections import Counter
from rule_merge_map import MERGE_CATEGORIES, MERGE_GROUPS, validate as validate_merge_map

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "docs", "识图拆图规则审计报告_20261114.md")
OUT = os.path.join(ROOT, "web", "static", "data", "rule_catalog.json")

text = open(SRC, encoding="utf-8").read()
start = text.index("## 2. 规则清单")
end = text.index("## 3. 逐条价值判定")
sec = text[start:end]

# 阶段标题: ### 2.1 图框与图号识别（R01–R12）
stage_re = re.compile(r"^### (2\.\d+)\s+(.+?)（(.+?)）\s*$", re.M)
# 只取 2.1-2.8（2.9 是剔除区，不参与执行顺序）
EXEC_STAGES = {"2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "2.7", "2.8"}

# ★ 2026-11-23 用户口径：R62（订单 BOM / Excel 尺寸对账）是用户自己验证用的测试数据，
#   从未要求写进程序规则目录 —— 从抽取阶段直接排除，不参与合并、不参与计数。
EXCLUDE_RULE_IDS = {"R62"}

STAGE_TYPE = {
    "2.1": "识别类", "2.2": "抽取类", "2.3": "补齐类", "2.4": "判定类",
    "2.5": "计算类", "2.6": "计算类", "2.7": "构建类", "2.8": "溯源类",
}
# 阶段输入（= 上一阶段产物）。★ 2026-11-16 审查 P0-1 修正：
#   原 2.5 输入误标"规格/标注/轮廓"（那是 2.5 的处理对象，不是 2.4 的产物）；
#   2.4 三桶拆分的真实产物是"三桶行"，故 2.4 输出 / 2.5 输入统一为下方文本。
STAGE_FLOW = {
    "2.1": "原始 DWG/DXF 图纸", "2.2": "图框分区 + 文字层",
    "2.3": "构件行集合", "2.4": "部件行（含声明串）",
    "2.5": "三桶行（类型/材质/工艺已分）", "2.6": "带尺寸板件行",
    "2.7": "部件行 + 装配件", "2.8": "最终 parts + BOM 树",
}
# 阶段输出（真实产物）。与下一阶段输入语义一致，避免"当前阶段输出 = 下阶段处理对象"的错位。
STAGE_FLOW_OUT = {
    "2.1": "图框分区 + 文字层", "2.2": "构件行集合",
    "2.3": "部件行（含声明串）", "2.4": "三桶行（类型/材质/工艺已分）",
    "2.5": "带尺寸板件行", "2.6": "部件行 + 装配件",
    "2.7": "最终 parts + BOM 树", "2.8": "最终 BOM / 缺口报告",
}
STAGE_ACTION = {
    "2.1": "切出产品边界、定来源图号", "2.2": "把明细栏/文字还原成候选行",
    "2.3": "归一成部件行、补齐外购五金", "2.4": "三桶拆分：类型/材质/表面工艺",
    "2.5": "解析规格、算净尺寸与用量", "2.6": "派生基材/封边/油漆、算张数",
    "2.7": "算父子层级、建树、推工序", "2.8": "落库、溯源、缺口检测、单位归一",
}
# 阶段 → 可编辑配置类别（对应前端「阶段内类别按钮」的 data-cat）。
# ★ 2026-11-16 二次修正：按「源码真实消费点」重建映射，解决「点进阶段只剩一条规则」。
#   旧映射把 2.1/2.2 留空、2.3/2.4/2.6/2.8 各只给 1 类 → 用户点进去只有 1 个类别按钮，
#   而后端规则数据其实是完整的（part_type 17 / process 17 / material 12 / hierarchy 2 + 4 参数类）。
#   新口径：每类规则映射到「真正调用它的业务阶段」，跨阶段消费的类出现在多个阶段；
#   保证 ① 每个阶段至少有 1 个可编辑类别（不再有空阶段）② 8 类都至少有一个归属（无孤儿）。
#   逐类消费实证：
#     cad_geom_rules   → biz_cad_recognize:121(图框识别/几何副驾驶) / biz_drawing_preflight:132(预检) →2.1；
#                        min_valid_area 等轮廓阈值 → 尺寸求解 2.5
#     confirm_rules    → biz_confirm:404(BOM 确认评分) →2.2(明细抽取后确认)/2.5
#     panel_face_rules → biz_panel_face(面芯材标注识别) →2.2(抽取)/2.8(落库字段)
#     craft_rules  → biz_part_type:264 infer_part_type_from_name →2.3/2.4/2.7
#     craft_rules   → biz_analysis_materials:758 match_craft_rules →2.4(材质桶)/2.6(派生)
#     craft_rules    → biz_process_routing:438 match_craft_rules →2.4(表面工艺)/2.7(工序)
#     dim_chain_rules  → biz_dim_chain / biz_dimension_solver / biz_drawing_ir →2.5
#     ★ 2026-11-26：层级规则（hierarchy_rules）整套退役，工序固定挂材料行（判定规则已覆盖）。
STAGE_EDIT_CATS = {
    "2.1": ["cad_geom_rules"],
    "2.2": ["confirm_rules", "panel_face_rules"],
    "2.3": ["craft_rules"],
    "2.4": ["craft_rules", "craft_rules", "craft_rules"],
    # ★ 2026-11-23：尺寸容差统一由 dim_chain_rules 一份承担；柜体展开规则已删除，
    #   2.5 阶段不再挂 dimension_rules / cabinet_rules 两个重复/无入口类别。
    "2.5": ["cad_geom_rules", "confirm_rules", "dim_chain_rules"],
    "2.6": ["craft_rules"],
    "2.7": ["craft_rules", "craft_rules"],
    "2.8": ["panel_face_rules"],
}

# S3 仍保留参数总入口：图纸几何 / 尺寸链 / 结果确认三类都可在同一张参数表里看，
# 合并后旧 dimension/cabinet 已删，避免尺寸容差出现两个入口。
STAGE_EXTRA_EDIT_CATS = {"S3": ["cad_geom_rules"]}

# 第 3 章标为「修正」的 12 条 + 依据（报告 3 章逐条价值判定表）
FIX_MAP = {
    "R08": "兜底号（产品名造号）不再作为来源图号：样本 source 列出现产品名被当编号的实证",
    "R29": "部件行落 drawing_no（CAD 路径）：原行级图号只在内存，库里查不到",
    "R73": "外购成品 part_no 不再用 drawing_no 顶替：语义混用导致采购/ERP 匹配错误",
    "R74": "Excel 图号列不再用 part_no 顶替",
    "R35": "声明串拆解只在 _resolved=False 时触发：实测「免漆板」被剥前缀",
    "R36": "判材质不查 material_master 成员身份：该表混装导致模块整体失效",
    "R38": "外购成品不参与拆串：否则五金钱+材料钱双算",
    "R39": "工艺词另立一桶（不进材质）：消除假材料与假缺口",
    "R51": "第三维判数量的判据收紧：3/5mm 背板 qty=1 被误判成数量",
    "R57": "净尺寸按书写顺序填：ERP 基准 92.1% vs 降序 75.3%（+16.8pp）",
    "R59": "自制件不取物料库/ERP 主档：同名「方管」会把长料填成标准板",
    "R66": "未标厚度不进套裁：板种未知强行排板=假张数",
}


# ★ 2026-11-16 审查 P0-2：5 条规则的 source 标"配置/数据库"，但 infer_config()
#   只看 location 文件名关键词就误判成"硬编码需改代码"。按源码实证显式指定真实配置位置。
#   - R42 infer_part_type_from_name 走 match_craft_rules（前端 craft_rules 可编辑）
#   - R60 net_dims.is_material_row 判据 + ERP 主档 erp_index（只读 erp_goods_info）
#   - R67 _grain_locked 读 biz_rule_store.get("nesting").grain_locked_words（前端工艺规则可改）
#   - R68 _sheet_specs 读 biz_rule_store.get("nesting").sheets（前端工艺规则可改）
CONFIG_OVERRIDE = {
    "R42": "config/bom_rules.json → craft_rules（规则引擎 match_craft_rules，前端可编辑）",
    "R60": "本地物料库 material_master.length_mm/width_mm/height_mm（由 ERP 主档 fnl/fnw/fnh 回填，biz_material_dims.py）+ 行上 make_type；非本地配置",
    "R67": "biz_rule_config 表 → nesting.grain_locked_words（前端「工艺规则」可改）",
    "R68": "biz_rule_config 表 → nesting.sheets（前端「工艺规则」可改）",
}

# ★ 2026-11-16 审查 P0-2：source/role/trigger/boundary 按源码实证纠正（其余以报告为准）。
# ★ 2026-11-23 用户口径：R62（订单 BOM / Excel 对账）是用户测试数据，已整体移出程序规则目录，
#   因此不再为它保留任何 source / 文案 override。
SOURCE_OVERRIDE = {}

RULE_TEXT_OVERRIDE = {
    # P1-3：原报告文案"异常返回{}静默"与实现不符——compute_furnishing_usage 的 except
    #   实际经 _lg() 回调/print 记日志（docstring 明写"返回{}并打日志"），并非静默吞异常。
    "R70": {
        "boundary": "任何异常返回 {} 但经 _lg 回调（可注入 logger）/print 记日志后非阻塞跳过；带 default_drawing_no 保证产出有图号",
    },
}

# ★ 2026-11-16 审查 P2-1：模糊触发条件补可判定阈值/词表指向（不改 role，只补 trigger 精度）。
TRIGGER_OVERRIDE = {
    "R27": "轮廓面积≥cad_geom_rules.min_valid_area_mm2 且有标注绑定且 AI 结果非空",
    "R33": "图框文字命中数量校准词表（按弹层/活层/活屉，见 biz_cad_recognize 常量）",
    "R67": "件名命中 nesting.grain_locked_words 词表（门板/面板/见光侧板等，前端可改）",
}

# ★ 2026-11-16 审查 P2-2：审计 §4.2 覆盖度实测 45 分的薄弱区，在对应规则上打标记。
COVERAGE_NOTE = {
    "R45": "覆盖薄弱：异形板样本少，真实轮廓语义仅少数图纸验证",
    "R46": "覆盖薄弱：孔/窗特征样本不足，内环点数上限未经大数据校准",
    "R56": "覆盖薄弱：圆料/棒料/型材无面积口径样本（返回 None 走长度/质量）",
    "R66": "覆盖薄弱：未标厚度件占比高，2D 套裁样本有限",
}

# ★ 2026-11-16 审查 P1-1：判定以审计报告第 3 章价值判定表为权威（FIX_MAP 依据），
#   第 2 章清单表 R35/R36/R38/R39/R51/R57/R59/R66 原标"保留"属未同步；verdict_source 留痕。
def verdict_source_of(rid, has_fix):
    if has_fix:
        return "审计报告第3章价值判定表（本轮已改码，附依据）"
    return "审计报告第2章规则清单表（判定=保留）"


def norm_verdict(v):
    v = v.replace("*", "").strip()
    for k in ("剔除", "修正", "新增", "保留"):
        if k in v:
            return k
    return "保留"


def infer_source(loc, role="", boundary=""):
    """数据来源按「规则定义在哪/由谁提供」分四类，供前端来源视图聚合。"""
    l, ctx = loc.lower(), (loc + " " + role + " " + boundary)
    # VLM/AI 模型给出的语义判定（图号兜底、命名匹配、语义层成行）
    if ("vlm" in l or "biz_ai" in l or "ai_match" in l
            or "ai 读图" in ctx or "ai语义" in ctx or "ai 语义" in ctx
            or "模型" in ctx or "大模型" in ctx):
        return "模型推理(VLM/AI)"
    # DB 物料库 / 工艺规则表 / 词表深合并
    if ("biz_rule_store" in l or "db_seed" in l or "物料库" in ctx
            or "物料主档" in ctx or "erp 主档" in ctx or "规则库" in ctx):
        return "数据库配置"
    # 规则引擎 JSON 类别（工序/材料/类型/层级/数量/过滤）
    if "bom_rules" in l or "config" in l or "规则引擎" in ctx:
        return "配置文件(JSON)"
    return "代码内置(硬编码)"


def infer_config(loc):
    l = loc.lower()
    if "bom_rules" in l:
        return "config/bom_rules.json（规则引擎类别，前端可编辑）"
    if "biz_rule_store" in l:
        return "biz_rule_config 表（DB 深合并覆盖，前端「工艺规则」可改）"
    if "cad_geom_rules" in l or "dim_chain_rules" in l:
        return "config/bom_rules.json（参数型类别）"
    first = loc.split(" ")[0].strip("`")
    return "硬编码于 " + first + "（改动需改代码）"


def split_io(s):
    if "→" in s:
        a, b = s.split("→", 1)
        return a.strip(), b.strip()
    return s.strip(), ""


heads = list(stage_re.finditer(sec))
stages = []
for i, m in enumerate(heads):
    sno, sname, rrange = m.group(1), m.group(2).strip(), m.group(3).strip()
    nxt = heads[i + 1].start() if i + 1 < len(heads) else len(sec)
    block = sec[m.end():nxt]
    rules = []
    if sno not in EXEC_STAGES:
        continue
    for line in block.splitlines():
        line = line.strip()
        if not line.startswith("| R"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 8:
            continue
        rid, loc, role, trig, bound, io, bomf, verdict = cells[:8]
        inp, out = split_io(io)
        src = infer_source(loc, role, bound)
        v = norm_verdict(verdict)
        # ★ 剔除项不进入目录：其代码已从源码删除（quantity/filter 数据段 + 死常量），
        #   审计依据保留在审计报告与下方 ISSUES，前端不再展示已删规则。
        if v == "剔除" or rid in EXCLUDE_RULE_IDS:
            continue
        reason = ""
        has_fix = rid in FIX_MAP
        if has_fix:
            v, reason = "修正", FIX_MAP[rid]
        override = RULE_TEXT_OVERRIDE.get(rid, {})
        role_ = override.get("role", role)
        trig_ = override.get("trigger", trig)
        bound_ = override.get("boundary", bound)
        # P2-1：触发条件精度提升（仅补 trigger，不动 role）
        trig_ = TRIGGER_OVERRIDE.get(rid, trig_)
        item = {
            "id": rid,
            "name": (re.search(r"[a-zA-Z_]\w*", loc).group(0) if re.search(r"[a-zA-Z_]\w*", loc) else loc),
            "location": loc,
            "role": role_,
            "trigger": trig_,
            "input": inp,
            "output": out,
            "boundary": bound_,
            # P0-2：显式 override 优先，否则走 infer_config
            "config": CONFIG_OVERRIDE.get(rid, infer_config(loc)),
            "bom_fields": bomf,
            "verdict": v,
            "verdict_raw": verdict.replace("*", "").strip(),
            "verdict_source": verdict_source_of(rid, has_fix),   # P1-1 判定来源留痕
            "reason": reason,
            "type": STAGE_TYPE.get(sno, "其他类"),
            "source": SOURCE_OVERRIDE.get(rid, src),
            # P2-2：覆盖薄弱标记（仅薄弱规则有此键）
            **({"coverage_note": COVERAGE_NOTE[rid]} if rid in COVERAGE_NOTE else {}),
        }
        rules.append(item)
    stages.append({
        "id": "S%d" % (i + 1), "order": len(stages) + 1, "no": sno,
        "name": sname, "range": rrange,
        "type": STAGE_TYPE.get(sno, "其他类"),
        "action": STAGE_ACTION.get(sno, ""),
        "edit_cats": STAGE_EDIT_CATS.get(sno, []),
        "flow_in": STAGE_FLOW.get(sno, ""),
        "flow_out": STAGE_FLOW_OUT.get(sno, "最终 BOM / 缺口报告"),
        "rules": rules,
    })

# 剔除项（审计报告 2.9 的 X01-X04 与清单里判「剔除」的 R78/R79）已从源码删除，
# 不进入目录——其依据见审计报告与下方 ISSUES；前端不展示已删规则。

all_rules = [r for s in stages for r in s["rules"]]
source_by_id = {r["id"]: r for r in all_rules}
validate_merge_map()           # 先自检：84 条逐条覆盖、无重复

# 合并后规则：按 5 个业务大类重排；每条的六维内容取合并组定义，
# 判定/来源/覆盖薄弱标记从原规则继承，保证审计可追溯。
merged_stages = []
review_counts = Counter()
for cat in MERGE_CATEGORIES:
    cat_groups = [g for g in MERGE_GROUPS if g["category"] == cat["no"]]
    merged_rules = []
    for g in cat_groups:
        srcs = [source_by_id[rid] for rid in g["from"]]
        verdicts = [x.get("verdict", "保留") for x in srcs]
        if "修正" in verdicts:
            verdict = "修正"
        elif "新增" in verdicts:
            verdict = "新增"
        else:
            verdict = "保留"
        raw_values = sorted({x.get("verdict_raw", "") for x in srcs if x.get("verdict_raw")})
        # 只有原判完全一致时才保留 raw，避免合并卡片出现「原判 A/B → 本轮 C」的噪声
        verdict_raw = raw_values[0] if len(raw_values) == 1 else ""
        reasons = "；".join(sorted({x.get("reason", "") for x in srcs if x.get("reason")}))
        coverage = "；".join(sorted({x.get("coverage_note", "") for x in srcs if x.get("coverage_note")}))
        sources = Counter(x.get("source", "") for x in srcs)
        src = sources.most_common(1)[0][0] if sources else ""
        bom_fields = "、".join(sorted({x.get("bom_fields", "") for x in srcs if x.get("bom_fields")}))
        item = {
            "id": g["id"],
            "name": g["name"],
            # 合并组可显式覆盖：P18 这类「原先目录有卡、源码无实现」的项，
            # 不能再自动写成「原实现见 Rxx」，否则等于把审计结论反着说。
            "location": g.get("location") or ("合并实现：scripts/rule_merge_map.py；原实现见 "
                                              + "、".join(g["from"])),
            "role": g["role"],
            "trigger": g["trigger"],
            "input": g["input"],
            "output": g["output"],
            "boundary": g["boundary"],
            "config": g["config"],
            "bom_fields": g.get("bom_fields") or bom_fields,
            "verdict": verdict,
            "verdict_raw": verdict_raw,
            "verdict_source": "合并前审计判定；合并后按 修正>新增>保留 取最高优先级",
            "reason": g.get("reason") or reasons,
            "type": cat["type"],
            "source": src,
            "review": g["review"],
            "merge_note": g["merge_note"],
            "merged_from": g["from"],
            "merged_count": len(g["from"]),
            **({"coverage_note": coverage} if coverage else {}),
        }
        merged_rules.append(item)
        review_counts[g["review"]] += 1
    # 阶段可编辑类别 = 本阶段所有合并规则 edit_cats 的并集（按出现顺序去重）
    edit_cats = []
    for g in cat_groups:
        for c in g.get("edit_cats", []):
            if c not in edit_cats:
                edit_cats.append(c)
    for _must in STAGE_EXTRA_EDIT_CATS.get(cat["id"], []):
        if _must not in edit_cats:
            edit_cats.append(_must)
    merged_stages.append({
        "id": cat["id"], "order": cat["order"], "no": cat["no"],
        "name": cat["name"], "range": cat["range"],
        "type": cat["type"], "action": cat["action"],
        "edit_cats": edit_cats,
        "flow_in": cat["flow_in"], "flow_out": cat["flow_out"],
        "rules": merged_rules,
    })

merged_rules_all = [r for s in merged_stages for r in s["rules"]]
merged_counts = {}
for r in merged_rules_all:
    merged_counts[r["verdict"]] = merged_counts.get(r["verdict"], 0) + 1

# 审计发现的问题项（重复/冲突/缺失/不合理）—— 依据来自审计报告 3/4/5 章
ISSUES = [
    {"kind": "重复", "target": "proc_round_bar", "desc": "配置中同 id 同 priority 定义两次（命中即停，第二条永远不生效）",
     "evidence": "config/bom_rules.json:172 与 :408（改前）；bom_rules.py:192 与 :282（改前）",
     "action": "2026-11-16 已从 config/bom_rules.json 与 DEFAULT_RULES 双删重复定义，各保留一条", "status": "已处置"},
    {"kind": "不合理", "target": "quantity_rules / filter_rules", "desc": "规则数据段配了不生效（匹配函数全仓 0 引用）——留着只会误导「改它有用」",
     "evidence": "审计报告 2.9 / §5.1 T6；函数 0 引用实证", "action": "已从 bom_rules.py 与 config/bom_rules.json 彻底删除代码与配置，前端下拉同步移除", "status": "已处置"},
    {"kind": "不合理", "target": "global_settings / vlm_rules / skill_match_rules / product_group_rules",
     "desc": "4 个参数型类别挂在编辑入口，但业务代码全仓 0 消费（get_rules/load_rules 无调用点；子键各模块硬编码或读别的源）——改了不生效",
     "evidence": "2026-11-16 消费点审查：仅 cad_geom/dimension/confirm/process/material/part_type/hierarchy/panel_face 8 类有真实调用；4 类只有定义与路由 PARAM_CATS 声明",
     "action": "已从 DEFAULT_RULES、config/bom_rules.json、PARAM_CATS、PARAM_LABELS、前端编辑入口彻底删除；阶段 edit_cats 同步收口", "status": "已处置"},
    {"kind": "缺失", "target": "cost_rules", "desc": "模块文档声明有成本规则类别，但 DEFAULT_RULES 中无此类定义",
     "evidence": "bom_rules.py:15 声明 vs DEFAULT_RULES 无对应键", "action": "从规则类别清单移除该声明", "status": "已处置"},
    {"kind": "冲突", "target": "材质占位口径", "desc": "规则文案仍称「材料库未先占位，标记待补材质」，与现行「不生成待补材质占位行、缺口如实上报」口径冲突",
     "evidence": "审计报告 F-11；CHANGELOG 2026-11-14；旧文案见原面板描述", "action": "新页面采用现行口径文案", "status": "已处置"},
    {"kind": "缺失", "target": "行级来源图号 drawing_no", "desc": "887 行历史全空（只加列不回填）；行级图号 0% 覆盖",
     "evidence": "审计报告 §4.1 完整性 62 分；§6.2", "action": "程序不编造、不回填，重解析或人工补", "status": "数据缺口"},
    {"kind": "口径", "target": "erp_bom_link.match_key",
     "desc": "797/797 为空属**阶段归属**问题，不是解析缺陷：该表只由 ERP 绑定/复核阶段写"
             "（取号 autocode 547 行 / 补全 auto 218 行 / 推产品 product_push 1 行），"
             "解析链路（cad_recognize → bom_pipeline → bom_tree）一个字节都不写它，"
             "也**不发起任何 ERP 请求** —— 唯一的 ERP 相关读取是 _cad_erp_info 只读本地 "
             "dbo.drawing_spec（查不到静默返回空，解析照旧完成）。",
     "evidence": "2026-11-16 实测：erp_bom_link 797 行 match_key 全空但 material_code 全有；"
                 "material_code 在 material_master 零命中（取号绑的是新 ERP 品号，没有图纸编码可对齐）；"
                 "material_master 1457 行 match_key 全非空",
     "action": "已改口径：解析阶段不涉 ERP，本项不再作为解析缺口跟踪（原 T5 排查项撤销）",
     "status": "已澄清"},
    {"kind": "重复", "target": "84 条细粒度规则", "desc": "图框、明细行、三桶、尺寸、套裁、落库等规则按审计条目拆得过细；同一业务对象 3–8 条，编辑入口重复，用户无法判断改哪条",
     "evidence": "原目录 8 阶段 84 条；同一业务链内多次重复出现同类开关/分支",
     "action": "2026-11-23 产品经理重构：合并为 5 大类 / 28 条；原 R 编号保留在 merged_from，底层实现不变",
     "status": "已处置"},
]

merge_groups_summary = [
    {"id": g["id"], "name": g["name"], "category": g["category"],
     "merged_from": g["from"], "review": g["review"], "merge_note": g["merge_note"]}
    for g in MERGE_GROUPS
]

catalog = {
    "meta": {
        "title": "CAD 解析 BOM 全流程 · 解析规则目录",
        "source_doc": "docs/识图拆图规则审计报告_20261114.md",
        "generated": datetime.date.today().isoformat(),
        "total_rules": len(merged_rules_all),
        "active_rules": len(merged_rules_all),
        "stage_count": len(merged_stages),
        "verdict_counts": merged_counts,
        "original_rules": len(all_rules),
        "merged_count": len(merged_rules_all),
        "removed_duplicate_count": len(all_rules) - len(merged_rules_all),
        "review_counts": dict(review_counts),
        "merge": {
            "original_count": len(all_rules),
            "merged_count": len(merged_rules_all),
            "removed_duplicate_count": len(all_rules) - len(merged_rules_all),
            "review_counts": dict(review_counts),
            "note": "按业务对象合并重复/碎片规则：84 条 → 28 条 → 5 个大类；原 R01–R87 编号保留在每条 merged_from 中，底层算法函数不做物理合并，避免改变解析行为。",
        },
        "note": "2026-11-23 产品经理重构：不再按审计报告 2.1–2.8 细阶段展示，改为 5 个业务大类 / 28 条合并规则；每条含作用/触发/输入/输出/边界/配置六维度 + 合理性体检。"
                "原 84 条 = R01–R87 去掉 R78/R79（quantity/filter 数据段，已删）及 1 条用户自测规则（按用户要求移出目录，见 EXCLUDE_RULE_IDS），再按业务对象合并；判定取合并前最高优先级。"
                "计数换算：84 条原规则 → 28 条合并规则，合并掉 56 条重复/碎片。"
    },
    "stages": merged_stages,
    "merge_groups": merge_groups_summary,
    "issues": ISSUES,
}

with open(OUT, "w", encoding="utf-8") as f:
    json.dump(catalog, f, ensure_ascii=False, indent=2)

print("stages:", len(merged_stages))
for s in merged_stages:
    print("  %s %s: %d 条" % (s["no"], s["name"], len(s["rules"])))
print("active:", len(merged_rules_all), "verdicts:", merged_counts,
      "reviews:", dict(review_counts))
print("written:", OUT)

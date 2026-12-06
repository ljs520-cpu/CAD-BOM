# -*- coding: utf-8 -*-
"""缺口确认后的「知识沉淀」：用模型把确认出来的口径提炼成可复用规则条目。

背景（用户 2026-11-20 口径）：
  「缺口确认完后，需要进行用模型提炼知识沉淀到技能中」

落点与落盘方式（用户 2026-11-20 明确选定）：
  · 沉淀落点 = skills/system/references/confirmed_knowledge.md
    —— cad_ai 的 system 提示词从这里读（`_sys_prompt('confirmed_knowledge')`），
    和 ai_system / bom_rules 同一套磁盘化机制，改即生效、不用重启。
  · 落盘方式 = **先出「待采纳」清单，人点采纳才写**
    —— 程序绝不代挑（沿用 2026-11 全项目口径）；模型写错的条目不会自己生效。

三段职责：
  1) collect_evidence(key) —— 只取该图纸里**已确认 / 已修正**的行（biz_confirm.build_samples），
     外加这些行上真实记录的缺口（_mat_gap / qty_pending / material 空…）。
     未经确认的 AI 推断不进证据：那是把猜测固化成"历史经验"。
  2) distill(key) —— 拼 prompt → cad_ai._vlm_chat（OpenAI 兼容 /chat/completions）
     → 解析 JSON 草案 → 存 pending（biz_rule_store: knowledge_distill_pending）。
     返回 {trace, items, model, cost_s, n_rows}，前端可见「调了模型、调了多久、用哪条模型」。
  3) adopt(key, ids) —— 采纳条目追加进 confirmed_knowledge.md（带来源图纸/日期/trace），
     并从 pending 移除。写盘失败不删 pending（可重试）。
"""

import datetime as _dt
import json
import os
import re
import time

# ★ 2026-11-20（实测踩坑）：待采纳清单**不能**存 biz_rule_store ——
#   那张表有规则键白名单（`save()` 里 `if key not in DEFAULT_RULES: return False, "未知规则键"`），
#   新键会「保存成功返回」其实没写库，清单永远空。改独立 JSON 文件（原子替换）。
KEY_PENDING = "knowledge_distill_pending"
_MD_REL = ("skills", "system", "references", "confirmed_knowledge.md")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PENDING_FILE = os.path.join(_ROOT, "data", "knowledge_pending.json")


def _load_pending():
    try:
        with open(_PENDING_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except FileNotFoundError:
        return []
    except Exception as e:                                   # noqa: BLE001
        print("[知识沉淀] 待采纳清单读取失败：%s: %s" % (type(e).__name__, e), flush=True)
        return []


def _write_pending(raw):
    try:
        d = os.path.dirname(_PENDING_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = _PENDING_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _PENDING_FILE)
        return True, ""
    except Exception as e:                                   # noqa: BLE001
        print("[知识沉淀] 待采纳清单写入失败：%s: %s" % (type(e).__name__, e), flush=True)
        return False, "%s: %s" % (type(e).__name__, e)

# 允许的规则阶段（与「解析规则」页 2.1~2.8 对齐，超出的丢弃）
_STAGES = ("2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "2.7", "2.8")
_MAX_ITEMS = 40
_MAX_EVIDENCE_ROWS = 120


def _now():
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _md_path():
    return os.path.join(_ROOT, *_MD_REL)


# ---------------------------------------------------------------- 证据
def collect_evidence(key):
    """取证据：该图纸「已确认/已修正」的历史样本 + 该图纸现在真实存在的缺口。

    ★ 2026-11-20（实测纠正）：确认态**不在** cad_parse_parts（该表无 confirm_state 列），
      而是保存时由 biz_confirm.sync_record_samples 汇入 `parse_confirm_sample`。
      所以证据主源必须是样本库（按 pdf_name 过滤），不是当前 parts ——
      否则每张图都"0 行已确认"，提炼永不触发。
    """
    from business_logic import biz_confirm as _cf

    try:
        all_s = _cf.query_samples(limit=1000) or []
    except Exception:                                        # noqa: BLE001
        all_s = []
    rows, product = [], ""
    for s in all_s:
        if str(s.get("pdf_name") or "") != str(key):
            continue
        product = product or str(s.get("product_name") or "")
        rows.append({
            "name": s.get("part_name"), "part_no": s.get("part_no"),
            "spec": s.get("spec"), "spec_pattern": s.get("spec_pattern"),
            "material": s.get("material"), "part_type": s.get("part_type"),
            "make_type": s.get("make_type"), "qty": s.get("qty"),
            "usage": s.get("usage"), "usage_unit": s.get("usage_unit"),
            "parent": s.get("parent"), "category": s.get("category"),
            "state": s.get("confirm_state"), "note": s.get("note"),
        })
    if len(rows) > _MAX_EVIDENCE_ROWS:
        rows = rows[:_MAX_EVIDENCE_ROWS]
    return {"pdf_name": key, "product_name": product, "rows": rows,
            "gaps": _material_gaps(key), "n_lib": len(all_s)}


def _material_gaps(key):
    """该图纸现在行上真实存在的缺口（材质空 / 数量 0 / 用量 0）。读不到就返回 []。"""
    from business_logic import biz_confirm as _cf
    try:
        from sqlalchemy import text as _text
        eng = _cf._engine(None)
        with eng.connect() as c:
            rs = c.execute(_text(
                "SELECT name, material, qty, usage FROM cad_parse_parts "
                "WHERE pdf_name=:k"), {"k": str(key)}).mappings().all()
    except Exception:                                        # noqa: BLE001
        return []
    out = []
    for r in rs:
        nm = str(r.get("name") or "").strip()
        if not nm:
            continue
        _mat = str(r.get("material") or "").strip()
        _q = r.get("qty")
        _u = r.get("usage")
        if not _mat:
            out.append("%s：材质未声明" % nm)
        elif _q in (None, 0):
            out.append("%s：数量 0（qty 未落）" % nm)
        elif _u in (None, 0):
            out.append("%s：用量/换算未落（usage=0）" % nm)
    return out[:_MAX_EVIDENCE_ROWS]



# ---------------------------------------------------------------- 提炼
_PROMPT = """你是家具 CAD→BOM 解析的「知识提炼」助手。

下面是某张图纸里**已被人确认/修正**的部件行（可作为经验），以及这些行暴露的缺口。
请从中归纳可复用的解析规则，不要复述单行数据。

【硬约束】
1) 只从给到的证据归纳；没有证据支持的规则不输出 —— 宁可少一条，不可编一条。
2) 每条必须能在别的图纸上用：写成「当…时，应…」的可执行口径，禁止拿某个具体部件名当规则。
3) 同一条规则不要拆成多条；证据不足的并入 evidence 字段说明。
4) stage 只能是 2.1~2.8 之一（2.1 图框图号 / 2.2 明细抽取 / 2.3 部件归一 / 2.4 三桶拆分
   / 2.5 规格用量 / 2.6 材料派生 / 2.7 层级建树 / 2.8 落库溯源缺口）。
5) 每条输出字段：name(≤24字)、stage、kind(规则|口径|映射|校验)、rule(一句话口径)、
   evidence(引用哪些部件/字段，≤120字)、confidence(0~1)、scope(global|product)。
6) 只返回 JSON 数组，不要任何解释文字。
"""


def _strip_json(txt):
    """从模型回复里抠出 JSON 数组（容忍 ```json 包裹与前后废话）。"""
    s = str(txt or "").strip()
    s = re.sub(r"^```(?:json)?", "", s).strip()
    s = re.sub(r"```$", "", s).strip()
    try:
        d = json.loads(s)
        if isinstance(d, list):
            return d
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d["items"]
    except Exception:                                        # noqa: BLE001
        pass
    a, b = s.find("["), s.rfind("]")
    if a >= 0 and b > a:
        try:
            d = json.loads(s[a:b + 1])
            if isinstance(d, list):
                return d
        except Exception:                                    # noqa: BLE001
            return []
    return []


def _clean_item(it):
    if not isinstance(it, dict):
        return None
    name = str(it.get("name") or "").strip()[:40]
    rule = str(it.get("rule") or "").strip()
    if not name or not rule:
        return None
    stage = str(it.get("stage") or "").strip()
    if stage not in _STAGES:
        stage = "2.8"
    try:
        conf = float(it.get("confidence"))
    except Exception:                                        # noqa: BLE001
        conf = 0.5
    return {
        "name": name,
        "stage": stage,
        "kind": str(it.get("kind") or "规则").strip()[:8],
        "rule": rule[:400],
        "evidence": str(it.get("evidence") or "").strip()[:300],
        "confidence": max(0.0, min(1.0, conf)),
        "scope": "product" if str(it.get("scope") or "").strip() == "product" else "global",
    }


def distill(key, use_model=True):
    """提炼 → 草案写进 pending（不落 md）。返回结构化结果，供前端展示。"""
    ev = collect_evidence(key)
    trace = "kd-%s" % _dt.datetime.now().strftime("%Y%m%d%H%M%S%f")[-14:]
    out = {"ok": False, "trace": trace, "key": key, "items": [], "model": "",
           "cost_s": 0.0, "n_rows": len(ev["rows"]), "n_gaps": len(ev["gaps"]),
           "msg": ""}
    if not ev["rows"]:
        out["msg"] = ("该图纸还没有「已确认 / 已修正」的行 —— 没有可提炼的经验。"
                      "先在 BOM 表里确认或改几行，再点提炼"
                      "（样本库现有 %d 条，来自其它图纸）" % int(ev.get("n_lib") or 0))
        return out
    if not use_model:
        out["msg"] = "未调用模型（勾了「只收集证据」）"
        return out

    from backend import cad_ai as _ai
    from backend import engine_bom as _m
    cfg = dict((_m.CONFIG or {}).get("vlm", {}) or {})
    if not (cfg.get("base_url") and cfg.get("model")):
        out["msg"] = ("未配置 VLM base_url/model（配置页 → 模型），无法提炼。"
                      "证据已收集：%d 行 / %d 条缺口" % (len(ev["rows"]), len(ev["gaps"])))
        return out

    payload = json.dumps({"已确认行": ev["rows"], "缺口": ev["gaps"]},
                         ensure_ascii=False)[:60000]
    msgs = [{"role": "system", "content": _PROMPT},
            {"role": "user", "content": "【证据】\n" + payload}]
    t0 = time.time()
    try:
        res = _ai._vlm_chat(cfg, msgs, timeout=180, max_tokens=8192, retries=1)
        txt = _ai._first_content(res)
    except Exception:                                        # noqa: BLE001
        out["msg"] = "模型调用失败（详见服务端日志 [知识提炼] %s）" % trace
        print("[知识提炼] %s 调用失败" % trace, flush=True)
        raise
    out["cost_s"] = round(time.time() - t0, 2)
    out["model"] = str(cfg.get("model") or "")

    raw = _strip_json(txt)
    items = []
    for it in (raw or [])[:_MAX_ITEMS]:
        c = _clean_item(it)
        if c:
            c["id"] = "K%02d" % (len(items) + 1)
            c["from_key"] = key
            c["trace"] = trace
            c["created_at"] = _now()
            items.append(c)
    if not items:
        if len(ev["rows"]) < 5:
            out["msg"] = ("模型返回空 —— 证据只有 %d 行，按「证据不足不硬凑」的硬约束它不会编规则。"
                          "多确认几行（或让它跑一遍缺口确认补齐）再提炼。" % len(ev["rows"]))
        else:
            out["msg"] = "模型没有给出可采纳的规则（输出无法解析或证据自相矛盾）"
        print("[知识提炼] %s 模型输出无可用条目：%r" % (trace, str(txt)[:200]), flush=True)
        return out

    _save_pending(ev, items, trace)
    out.update({"ok": True, "items": items,
                "msg": "已提炼 %d 条候选规则（待采纳，未写入技能）" % len(items)})
    print("[知识提炼] %s 模型 %s 用时 %.2fs → %d 条候选（证据 %d 行 / %d 缺口）"
          % (trace, out["model"], out["cost_s"], len(items), len(ev["rows"]), len(ev["gaps"])),
          flush=True)
    return out


# ---------------------------------------------------------------- 待采纳清单
def _save_pending(ev, items, trace):
    old = list_pending(include_adopted=True)
    rec = {"trace": trace, "key": ev["pdf_name"], "product_name": ev["product_name"],
           "created_at": _now(), "items": items,
           "n_rows": len(ev["rows"]), "n_gaps": len(ev["gaps"])}
    keep = [x for x in old if str(x.get("trace")) != trace]
    keep.insert(0, rec)
    keep = keep[:20]                                    # 只留最近 20 批
    ok, err = _write_pending(keep)
    if not ok:
        print("[知识提炼] 待采纳清单未落盘：%s" % err, flush=True)


def list_pending(include_adopted=False):
    raw = _load_pending()
    if not isinstance(raw, list):
        return []
    out = []
    for r in raw:
        if not isinstance(r, dict):
            continue
        items = [x for x in (r.get("items") or []) if isinstance(x, dict)]
        if not include_adopted:
            items = [x for x in items if not x.get("adopted")]
            if not items:
                continue
        out.append(dict(r, items=items))
    return out


def _mark_adopted(trace, ids):
    raw = _load_pending()
    for r in raw:
        if str(r.get("trace")) != str(trace):
            continue
        for it in (r.get("items") or []):
            if str(it.get("id")) in ids:
                it["adopted"] = True
                it["adopted_at"] = _now()
    _write_pending(raw)


# ---------------------------------------------------------------- 采纳落盘
def _read_md():
    p = _md_path()
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""
    except Exception as e:                               # noqa: BLE001
        print("[知识沉淀] 读技能文件失败：%s: %s" % (type(e).__name__, e), flush=True)
        return ""


def adopt(trace, ids=None, by=""):
    """把 pending 里的条目追加进 confirmed_knowledge.md。ids 为空 = 该批全部。"""
    raw = list_pending(include_adopted=True)
    batch = None
    for r in raw:
        if str(r.get("trace")) == str(trace):
            batch = r
            break
    if not batch:
        return {"ok": False, "msg": "找不到这批提炼结果（trace=%s）" % trace, "n": 0}
    want = {str(x) for x in (ids or [])} or None
    items = [x for x in (batch.get("items") or [])
             if isinstance(x, dict) and not x.get("adopted")
             and (want is None or str(x.get("id")) in want)]
    if not items:
        return {"ok": False, "msg": "这批里没有可采纳的新条目", "n": 0}

    head = ""
    cur = _read_md()
    if not cur.strip():
        head = ("# 已采纳的确认知识（缺口确认后由模型提炼，人采纳才写进来）\n\n"
                "> 本文件由「知识沉淀」流程追加，cad_ai 会把它整段并入 VLM system 提示词。\n"
                "> 每条都带来源图纸与 trace，便于回溯；不确定的条目不要在这里手改，"
                "回到 BOM 表重新确认再提炼。\n\n")
    _lines = []
    for it in items:
        ev = str(it.get("evidence") or "").strip()
        _lines.append("- **[%s %s] %s** —— %s%s" % (
            it.get("stage") or "2.8", it.get("kind") or "规则", it.get("name") or "",
            it.get("rule") or "",
            ("（依据：%s）" % ev) if ev else ""))
    sec = ("## %s · 来源图纸 `%s`（trace=%s%s）\n\n%s\n\n" % (
        _now(), batch.get("key") or "", trace,
        ("· " + by) if by else "",
        "\n".join(_lines)))

    try:
        with open(_md_path(), "a", encoding="utf-8") as f:
            if head:
                f.write(head)
            f.write(sec)
    except Exception as e:                               # noqa: BLE001
        print("[知识沉淀] 写技能文件失败：%s: %s" % (type(e).__name__, e), flush=True)
        return {"ok": False, "msg": "写技能文件失败：%s" % e, "n": 0}

    _mark_adopted(trace, {str(x.get("id")) for x in items})
    print("[知识沉淀] %s 采纳 %d 条 → %s" % (trace, len(items), _md_path()), flush=True)
    return {"ok": True, "n": len(items), "path": _md_path(),
            "msg": "已写入技能 %d 条（cad_ai 下次调用即生效）" % len(items)}

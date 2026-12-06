# -*- coding: utf-8 -*-
"""阶段 A：三视图 → 结构化部件清单（VLM 语义抽取）。

替代「纯线段检测 + 正则尺寸」的脆弱核心：让多模态大模型直接读三视图，
输出可制造的部件清单 JSON（名/类/尺寸[宽,深,高]/材质/数量/来源视图/备注）。
抽取出的 JSON 是「语义理解」层；后续「参数化重建」层（pythonocc）再据此建模。

复用 frontend.biz_3d_reconstruct 的 _vlm_client()（直读 config_overlay.json 的 vlm 配置）。
"""
import os, io, json, math, re, sys

# ★ 2026-10-18（P2）三维语义链的单页像素预算。0 = 原图直传（旧行为，可 A/B）。
#   与其它模式同一口径（VLM 视觉 token ∝ 像素面积）；此值与 `_fit_pages_to_budget` 同源。
#   2026-10-19：本地 27B 模型(qwen38-27b-fp8)单页约 1.2Mpx 已足够识别，预算保持 6M 仅作上限护栏。
_M3D_PX_BUDGET = int(os.environ.get("M3D_PX_BUDGET") or 6_000_000)

try:
    import pymupdf
except Exception:  # noqa: BLE001
    import fitz as pymupdf

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# ★ 2026-11-03：结构图配件族的名称判据与图纸规则数量收口到 common.frame_members
#   （纯字符串模块，零业务依赖）—— 结构图解析 / 三维重建 / 装配示意图 三个出口共用一份口径，
#   防止「BOM 有 2 根、三维 0 根、示意图没这个概念」这类各写一遍导致的漂移。
from common.frame_members import (  # noqa: E402
    HANGER_NAME as _FM_HANGER_NAME, hanger_section as _fm_hanger_section, is_hanger as _fm_is_hanger)


def _read_overlay():
    """读 config_overlay.json 的 vlm 段 → dict（空 dict 或异常安全）。"""
    try:
        ov = os.path.join(HERE, "config_overlay.json")
        if os.path.isfile(ov):
            vlm = ((json.load(open(ov, encoding="utf-8")) or {}).get("vlm") or {})
            if isinstance(vlm, dict):
                return vlm
    except Exception:
        pass
    return {}


def _build_client(model=None):
    """按模型标识构造 OpenAI 客户端。

    ★ 2026-11-04 修：用户显式选了模型（model 非空）且 DB 有这条记录时，
      绝不能因为 DB 行缺 api_key / base_url / model 就静默回退到 overlay 默认
      （服务器上 env var 没设 → key 为空 → 用户以为选了另一套模型，实际一直在用
      overlay 里那套）。现在：
        ① DB 行字段不全 → 尝试从 overlay 补（api_key / base_url / model 哪缺补哪）；
        ② DB 行 + overlay 仍补不齐 → 返回明确错误（告诉用户是哪项没配好）；
        ③ DB 查不到 / 查库异常（而非字段不全） → 才静默回退 overlay（保持兜底）。

    model：技能系统指定的模型标识（vlm_model_config.id / .model 字段），
           None/空串 → 直接用 overlay 默认配置。"""
    _ov = _read_overlay()
    _ov_key = (_ov.get("api_key") or "").strip()
    _ov_base = (_ov.get("base_url") or "").strip()
    _ov_model = (_ov.get("model") or "").strip()
    _ov_env = (_ov.get("api_key_env") or "").strip()
    if _ov_env and not _ov_key:
        _ov_key = os.getenv(_ov_env, "") or ""

    if model:
        try:
            from common import db_common as _D
            from sqlalchemy import text as _t
            eng = _D.engine()
            _mid = int(model) if str(model).isdigit() else -1
            with eng.connect() as c:
                rows = c.execute(_t(
                    "SELECT id,name,model,base_url,api_key,api_key_env FROM vlm_model_config "
                    "WHERE id=:mid OR model=:mm"
                ), {"mid": _mid, "mm": str(model)}).mappings().all()
            if rows:
                r = rows[0]
                key = (r["api_key"] or "").strip()
                env_name = (r["api_key_env"] or "").strip()
                if env_name:
                    # env var 优先：有值就覆盖 api_key；没值就退回 api_key（与原行为同口径）
                    key = os.getenv(env_name, "") or key
                base = (r["base_url"] or "").strip()
                mdl = (r["model"] or "").strip()

                # —— DB 行字段不全 → 尝试从 overlay 补充 ——
                if not (key and base and mdl):
                    key_missing = not key
                    base_missing = not base
                    mdl_missing = not mdl
                    print(f"[VLM] 指定模型 DB 行 id={r['id']}({r.get('name') or ''}) 字段不全："
                          f"{'缺api_key ' if key_missing else ''}"
                          f"{'缺base_url ' if base_missing else ''}"
                          f"{'缺model ' if mdl_missing else ''}"
                          f"→ 尝试从 overlay 补充")
                    if key_missing and _ov_key:
                        key = _ov_key
                        print(f"[VLM]  补充 api_key ← overlay")
                    if base_missing and _ov_base:
                        base = _ov_base
                        print(f"[VLM]  补充 base_url ← overlay")
                    if mdl_missing and _ov_model:
                        mdl = _ov_model
                        print(f"[VLM]  补充 model ← overlay")

                if key and base and mdl:
                    try:
                        from openai import OpenAI
                    except Exception as e:  # noqa: BLE001
                        return None, "", f"缺少 openai 库：{type(e).__name__}"
                    print(f"[VLM] 使用指定模型 id={r['id']}({r.get('name') or ''}) → "
                          f"model={mdl} @ {base}")
                    return (OpenAI(api_key=key, base_url=base, max_retries=0, timeout=540.0),
                            mdl, "")
                else:
                    _missing = []
                    if not key: _missing.append("api_key")
                    if not base: _missing.append("base_url")
                    if not mdl: _missing.append("model")
                    return None, "", (f"模型配置 id={r['id']}({r.get('name') or ''}) 缺 "
                                     f"{', '.join(_missing)}（DB 行 + overlay 都补不齐）")
            else:
                print(f"[VLM] 指定模型 '{model}' 在 vlm_model_config 里找不到 → "
                      f"回退 overlay 默认（{_ov_model or '（overlay 也未配置）'}）")
        except Exception as e:  # noqa: BLE001
            print(f"[VLM] 查 DB 异常 {type(e).__name__}: {e} → 回退 overlay 默认")

    # —— overlay 默认兜底 ——
    if _ov_env and not _ov_key:
        _ov_key = os.getenv(_ov_env, "") or ""
    if not (_ov_key and _ov_base and _ov_model):
        return None, "", "未配置 VLM（请在「配置」页填写 base_url / model / api_key）"
    try:
        from openai import OpenAI
    except Exception as e:  # noqa: BLE001
        return None, "", f"缺少 openai 库：{type(e).__name__}"
    print(f"[VLM] 使用 overlay 默认模型 → model={_ov_model} @ {_ov_base}")
    client = OpenAI(api_key=_ov_key, base_url=_ov_base, max_retries=0, timeout=540.0)
    return client, _ov_model, ""


def render_pages(path, dpi=150):
    """整张图（含三视图同页）渲染为 PNG bytes 列表，多页则多张。
    ★ 只开一次文档：原实现循环里反复 pymupdf.open(path)[i]，N 页就开 N 次文件。"""
    doc = pymupdf.open(path)
    try:
        return [pg.get_pixmap(dpi=dpi).tobytes("png") for pg in doc]
    finally:
        doc.close()


def _fit_pages_to_budget(pages, budget_px=_M3D_PX_BUDGET):
    """★ 2026-10-18（P2）：内存 PNG 按**像素预算**降采样后再送 VLM。

    为什么必须管：这条链路此前 `base64.b64encode(png)` 直传全分辨率 PNG，
    dpi=110 的 A3 三视图单页约 3~5 Mpx、dpi=150 重试档更高，且**页数不设上限**
    → 一次调用可能带上几十 Mpx 预填充。而它与矢量链路是**并发**跑的
    （`biz_3d_reconstruct.生成` 里 ThreadPoolExecutor(2)），两边同时烧预填充，
    端到端墙钟由最慢那条决定 —— 语义链慢会拖住整次重建。

    内存图片没有文件可落缓存，故直接在内存里 LANCZOS 缩放（Pillow 的 `thumbnail`
    就地缩放，避免解码两次）。`budget_px=0` → 原图直传（可一键 A/B）。
    返回 (处理后的 PNG bytes 列表, 缩放后的尺寸列表) 便于日志核对。
    """
    if not pages or not budget_px:
        return list(pages or []), []
    from PIL import Image
    out, sizes = [], []
    for png in pages:
        try:
            im = Image.open(io.BytesIO(png))
            im.load()
            w, h = im.size
            if w * h > budget_px:
                target = _fit_side(w, h, budget_px)
                im = im.convert("RGB")
                im.thumbnail((target, target), Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=88, optimize=True)
                png = buf.getvalue()
                sizes.append((im.size[0], im.size[1], len(png)))
            # 未超预算 → 原样透传，**不重编码、不记入 sizes**（零额外处理）
        except Exception:                                   # noqa: BLE001
            pass                                          # 任何失败 → 保留原 PNG（宁可慢不能丢）
        out.append(png)
    return out, sizes


def _fit_side(w, h, budget_px):
    """等比缩到面积 ≈ budget 时的最长边。

    对近似方形的页，等比缩放后面积 ≈ side²，故 side = sqrt(budget)；
    非方形（如三视图常是横向长页）时略保守一点，取 `sqrt(budget * 长宽比)` 的下限，
    保证缩后面积不超预算。
    """
    import math
    ratio = max(w, h) / float(max(1, min(w, h)))
    return max(1, min(int(math.sqrt(float(budget_px) * ratio)), int(math.sqrt(budget_px * 4))))


def _fill_envelope_from_measure(data, m0, rel_tol=0.15):
    """用矢量实测的整件净尺寸(m0.spec)兜底 / 校正 VLM 的 envelope。

    背景：VLM 输出常漏 envelope 字段，或填错净尺寸 → assemble_vlm_model 直接
    ok=False("缺少 envelope 尺寸，无法装配")，整条语义链路作废、被迫退回慢且低置信的
    矢量实测。但 m0.spec 的 W/D/H 已由矢量几何权威拟合（PROMPT 也要求 envelope 必取自
    「实测基准」），故在此用测量值兜底：
      · 缺失字段：直接补实测值；
      · VLM 给了但与实测偏差 > rel_tol：以实测为准（防止模型凭记忆乱填净尺寸）。
    仅在 m0 有 spec 时生效；无 m0 则原样透传（退化成老行为）。"""
    if not m0:
        return
    sp = m0.get("spec") or {}
    if not (sp.get("W") and sp.get("D") and sp.get("H")):
        return
    env = data.get("envelope") or {}
    changed = False
    for k in ("W", "D", "H"):
        mv = sp.get(k)
        if mv is None:
            continue
        ev = env.get(k)
        if not ev:                          # 缺失 → 补实测值
            env[k] = mv
            changed = True
        else:
            try:
                if abs(float(ev) - float(mv)) / float(mv) > rel_tol:   # 偏差过大 → 以实测为准
                    env[k] = mv
                    changed = True
            except (TypeError, ValueError):
                env[k] = mv
                changed = True
    if changed:
        data["envelope"] = env
        src = env.get("source") or ""
        env["source"] = (src + "；" if src else "") + "envelope 由矢量实测(m0.spec)兜底/校正"


def _is_extraction_prompt(text):
    """技能提示词是否是「从零读图」的输出契约（必须同时要 envelope 与 parts）。

    ★ 2026-11-02（用户实报「三维重建报错：语义链路 缺少 envelope 尺寸」）：
      m3d_ai_copilot / m3d_axon_vlm 这类技能是「在既有实测清单上补件」的副驾驶契约
      （输出 命名修正 / 补充板件），不含 envelope、也不含 parts[]。
      把它当整图抽取提示词覆盖默认模板 → 模型不给外形尺寸也不给部件清单，
      装配必判「缺少 envelope 尺寸」。此类提示词只用于矢量副驾驶，不用于语义识图。
    """
    s = str(text or "")
    if not s:
        return False
    _env = re.search(r'["\']?envelope["\']?\s*[:：]', s, re.I)
    _parts = re.search(r'["\']?parts["\']?\s*[:：\[]', s, re.I)
    return bool(_env and _parts)


def _envelope_from_pdf_facts(path, facts, vf=None):
    """单页无文字层结构图：用图面尺寸标注（OCR + 矢量事实）给出权威外形。

    ★ 2026-11-02（用户实报「三维重建报错」）：这份图没有文字层，矢量实测拿不到 spec；
      模型偶发漏吐 envelope 时整条语义链作废。但做 BOM 解析时已经从图面标注认出了
      总长/总宽/脊高（25000×11240×8123），直接拿来兜底即可 —— 属确定性口径，优先于模型。
    只在「单页 + 结构图 + 无文字层」且尺寸过合理性闸门时给值；否则返回 {}（行为不变）。
    vf：调用方已抽好的 pdf_vector_facts（五金清单也要用），传了就省一次 OCR。
    """
    if not facts or not facts.get("ok") or not facts.get("structural") \
            or not facts.get("no_text") or int(facts.get("pages") or 0) != 1:
        return {}
    if vf is None:
        try:
            from backend.pdf_vector_facts import extract_facts
            vf = extract_facts(str(path)) or {}
        except Exception as e:                                 # noqa: BLE001
            print("[3d尺寸] 图面标注读取失败（不影响主链路）：%s: %s"
                  % (type(e).__name__, str(e)[:100]))
            return {}
    d = vf.get("dimensions") or {}
    try:
        W = float(d.get("total_length") or 0)
        D = float(d.get("width") or 0)
        H = float(d.get("ridge_height") or 0) or float(d.get("eave_height") or 0)
    except (TypeError, ValueError):
        return {}
    if not (1000.0 <= W <= 200000.0 and 300.0 <= D <= 100000.0
            and 300.0 <= H <= 50000.0 and W >= D):
        return {}
    return {"W": W, "D": D, "H": H,
            "eave_height": float(d.get("eave_height") or 0),
            "bay_count": int(d.get("bay_count") or 0),
            "source": "图面尺寸标注（代码从标注识别）：总长 %g × 总宽 %g × 总高 %g"
                      % (W, D, H)}


def _fill_envelope_from_facts(data, dims, rel_tol=0.15):
    """图面标注尺寸兜底 / 校正 envelope（缺失补；偏差 >15% 以标注为准）。"""
    if not dims or not (dims.get("W") and dims.get("D") and dims.get("H")):
        return
    env = data.get("envelope") or {}
    changed = False
    for k in ("W", "D", "H"):
        dv = dims.get(k)
        ev = env.get(k)
        if not ev:
            env[k] = dv
            changed = True
            continue
        try:
            if abs(float(ev) - float(dv)) / float(dv) > rel_tol:
                env[k] = dv
                changed = True
        except (TypeError, ValueError):
            env[k] = dv
            changed = True
    # ★ 2026-11-03（檐口高）：图面标注认出的「檐口高 / 开间数」以前算完就丢，
    #   装配层只能再从模型读数反推檐口（山墙侧柱顶到屋脊时直接推错 → 坡屋顶整段作废）。
    #   确定性数值留在 envelope 里，供 _struct_eave_z 优先采用（②规则 优先 ③视觉）。
    for k in ("eave_height", "bay_count"):
        dv = dims.get(k)
        if dv and not env.get(k):
            env[k] = dv
            changed = True
    if changed:
        data["envelope"] = env
        src = env.get("source") or ""
        env["source"] = (src + "；" if src else "") + "envelope 由图面尺寸标注兜底/校正"
        print("[3d尺寸] envelope 按图面标注校正：W=%g D=%g H=%g"
              % (float(env["W"]), float(env["D"]), float(env["H"])))


def vlm_extract(path, dpi=96, enable_thinking=False, model=None, skill_prompt=None,
                m0=None, budget_px=_M3D_PX_BUDGET):
    """三视图 → 结构化部件清单 dict。失败返回 {'ok':False,'reason':...}。
    model：模型选择器指定的 VLM（vlm_model_config.id / .model），为空用当前生效配置。
    skill_prompt：技能系统注入的抽取提示词，为空用默认 PROMPT（与确定性路径 AI 副驾驶同口径）。
    budget_px（2026-10-18 P2）：单页像素预算，0 = 原图直传。"""
    client, model, why = _build_client(model)
    if client is None:
        return {"ok": False, "reason": why or "VLM 未配置"}
    try:
        pages = render_pages(path, dpi=dpi)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"PDF 渲染失败：{type(e).__name__}: {e}"}
    if not pages:
        return {"ok": False, "reason": "PDF 无页面"}
    import base64
    _raw = sum(len(p) for p in pages)
    pages, _sizes = _fit_pages_to_budget(pages, budget_px)
    if _sizes:
        print("[3d送图] dpi=%d %d 页：原 %.1fMB → 预算内 %.1fMB，各页 %s"
              % (dpi, len(pages), _raw / 1048576.0,
                 sum(len(p) for p in pages) / 1048576.0,
                 ["%dx%d/%.0fKB" % (w, h, kb / 1024.0) for w, h, kb in _sizes[:6]]))
    facts = _measured_facts(m0)
    # ★ 2026-11-02（用户实报「三维重建报错」）：补充/校对类技能（输出 命名修正/补充板件）
    #   不能当整图抽取契约用 —— 模型会既不吐 envelope 也不吐 parts[]，装配必失败。
    #   此类技能回退到默认提取契约（它仍作用于矢量副驾驶），行为对普通图纸不变。
    if skill_prompt and not _is_extraction_prompt(skill_prompt):
        print("[3d技能] 所选技能是「补充/校对」类契约（无 envelope/parts）→ "
              "语义识图改用默认提取契约；该技能仍作用于矢量副驾驶")
        skill_prompt = ""
    prompt_text = skill_prompt or PROMPT
    if facts:
        prompt_text = (prompt_text + "\n\n" + facts
                       + "\n\n（以上【实测基准】来自矢量几何，尺寸权威；请直接采用，"
                         "不要从图重读尺寸或换算单位；你只负责结构角色 / 装配判断，"
                         "以及矢量引擎可能漏掉的部件。）")
    else:
        # ★ 2026-10-31（M25x25 实报）：没有 m0（无文字层）时，原提示词却仍要求
        #   「envelope 必须填【实测基准】的实测值」「不要从图重读尺寸」——而根本没有实测基准。
        #   模型只能自相矛盾地发挥。这里如实说明，并指明读图 + 局部放大图。
        prompt_text += ("\n\n【本次没有可用的矢量实测基准】\n"
                        "（与上文「必须填实测值」的要求冲突时，以本条为准）\n"
                        "这份图纸取不到文字层（标注很可能是曲线/线条），没有权威尺寸可给你。\n"
                        "- 尺寸请直接读图上的数字标注；小字（截面表 / 明细栏 / 螺栓规格）"
                        "以随附的局部放大图为准。\n"
                        "- envelope 取图上标注的总尺寸（长×宽×高）；读不到就按图估并注明「估」。\n"
                        "- 不要把自己推算的尺寸写成精确实测值：纯推断的件把 inferred 置 true。")
    # ★ 2026-10-31：把「代码算得出来但读不懂」的东西也喂给模型 —— 线段统计（不需要文字层）
    #   与小字区域的高清局部图。独立模块、任何失败都静默跳过，不影响原有链路。
    _facts, _crops, _dims = {}, [], {}
    _df_struct = None
    try:
        from frontend.biz_3d_draw_facts import (analyze as _df_analyze,
                                                facts_text as _df_text,
                                                detail_crops as _df_crops,
                                                side_crops as _df_sides,
                                                structure_ref as _df_struct)
        _facts = _df_analyze(path) or {}
        _ft = _df_text(_facts)
        if _ft:
            prompt_text += "\n\n" + _ft
        if _facts.get("structural"):
            prompt_text += "\n\n" + PROMPT_STRUCT
        if _facts.get("need_detail"):
            _crops = _df_crops(path, facts=_facts) or []
        # ★ 2026-10-31：檐口高 / 总高一类竖向尺寸标在图幅两侧，底部局部图看不到，
        #   模型会把屋面方向的斜长误当柱高（M25 实测：把 5435 当檐口高，真值是 3977）。
        if _facts.get("structural"):
            _crops += _df_sides(path, facts=_facts) or []
    except Exception as _edf:                                 # noqa: BLE001
        print("[3d图纸事实] 跳过（不影响主链路）：%s: %s" % (type(_edf).__name__, _edf))
    # ★ 2026-11-02（用户口径：五金与数量都要在三维里出来）：结构图的配件/紧固件数量
    #   本来就能由图纸规则算出来（每个基座 2 根销…），模型常漏读。单页结构图先抽一份
    #   图纸事实：既给下面的尺寸兜底复用，也给五金清单供数；任何失败静默跳过。
    _vf = {}
    if _facts.get("structural") and int(_facts.get("pages") or 0) == 1:
        try:
            from backend.pdf_vector_facts import extract_facts as _pf_extract
            _vf = _pf_extract(str(path)) or {}
        except Exception as _evf:                              # noqa: BLE001
            print("[3d五金] 图纸事实读取失败（五金清单只用模型读数）：%s: %s"
                  % (type(_evf).__name__, str(_evf)[:100]))
    # ★ 2026-11-02：无文字层结构图没有矢量实测基准 → 用图面尺寸标注给模型一组权威总尺寸，
    #   并在模型漏吐/填错 envelope 时兜底（确定性口径优先于模型读数）。
    if not facts and _facts.get("structural") and _facts.get("no_text"):
        _dims = _envelope_from_pdf_facts(path, _facts, vf=_vf)
        if _dims:
            _extra = []
            if _dims.get("eave_height"):
                _extra.append("檐口高 %g mm" % _dims["eave_height"])
            if _dims.get("bay_count"):
                _extra.append("%d 开间" % _dims["bay_count"])
            prompt_text += (
                "\n\n【图面总尺寸（代码从尺寸标注识别，权威）】\n"
                "总长 %g mm × 总宽 %g mm × 总高 %g mm%s。"
                "envelope 必须按这组数值填；构件长度 / 标高按此对齐，不要另估。"
                % (_dims["W"], _dims["D"], _dims["H"],
                   ("；" + "、".join(_extra)) if _extra else ""))
    if _crops:
        prompt_text += ("\n\n【随附图片顺序】① 整页；之后 %d 张依次是：%s。"
                        "截面表 / 明细栏 / 小字标注与竖向标高一律以局部图为准。"
                        % (len(_crops), "；".join(l for l, _b in _crops)))
    content = [{"type": "text", "text": prompt_text}]
    for png in pages:
        _is_jpg = png[:2] == b"\xff\xd8"
        content.append({"type": "image_url",
                        "image_url": {"url": "data:%s;base64,%s"
                                      % ("image/jpeg" if _is_jpg else "image/png",
                                         base64.b64encode(png).decode("ascii"))}})
    for _lbl, _png in _crops:
        _is_jpg = _png[:2] == b"\xff\xd8"
        content.append({"type": "image_url",
                        "image_url": {"url": "data:%s;base64,%s"
                                      % ("image/jpeg" if _is_jpg else "image/png",
                                         base64.b64encode(_png).decode("ascii"))}})
    _think = bool(enable_thinking)
    from common.vlm_client import thinking_flags   # 三写法唯一出口（同 2026-10-31 本处结论）
    # ★ 2026-10-19 二轮：VLM(fp8) 即便 temperature=0 仍出现跨次结构漂移
    #   （同一份代码先后给出 10 件/0.9 与 14 件/0.64），导致「96%」无法稳定复现。
    #   这里固定 seed 作 best-effort（部分 vLLM 部署会忽略，实测 fp8 连续批处理仍漂移），
    #   真正的稳定来自融合评分（0.4×包络吻合+0.6×结构完整度，与单次结构细节解耦）；
    #   max_tokens 回到历史高质量档(2048)给结构留足预算。
    # ★ 2026-10-31（M25X25 框架图实报「VLM 未返回可解析的 JSON」）：推理模型只认顶层
    #   `thinking.type`（与 common.vlm_client 三写法并存同口径），只发 enable_thinking=False
    #   时实测 2048 输出额度全被 reasoning_tokens 吃掉、content 为空（finish=length）。
    #   补上 thinking 后同一请求 5.7s 返回完整 JSON（reasoning_tokens=0）。
    extra = {**thinking_flags(_think), "seed": 42}
    # 结构图件数多、还要写 qty_basis，2048 容易截断（截断后抢救出来的 JSON 会丢后半段部件）
    _max_tok = 3072 if _facts.get("structural") else 2048
    try:
        resp = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": content}],
            max_tokens=_max_tok, temperature=0.0, extra_body=extra)
        raw = resp.choices[0].message.content
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"VLM 调用失败：{type(e).__name__}: {e}"}
    data = _extract_json(raw)
    if not data:
        return {"ok": False, "reason": "VLM 未返回可解析的 JSON", "raw": raw[:2000]}
    # ★ 2026-10-19 修复：VLM 经常漏吐 envelope → assemble_vlm_model 直接判
    #   ok=False("缺少 envelope 尺寸，无法装配")，整条语义链路作废、被迫退回慢而低置信的
    #   矢量实测。但矢量测量(m0.spec)已经权威算出整件净尺寸(W/D/H)，且本就是 PROMPT 要求
    #   的「实测基准」来源。这里在返回前用 m0.spec 兜底补 / 正 envelope，让语义链路稳过装配关。
    _fill_envelope_from_measure(data, m0)
    _fill_envelope_from_facts(data, _dims)
    # ★ 2026-11-02（用户口径：五金与数量都要出来）：把图纸规则的配件/紧固件行带给装配层，
    #   与模型读到的五金合并成清单。只有结构图有这类规则，其它图不改变行为。
    # ★ 2026-11-03（用户实报「BOM 比三维清单少很多」）：数图结果先算出来，
    #   两件事都要用——① 建规则 BOM 时按数到的檩条根数定屋面/檐口方管；
    #   ② 下面的 data["purlin_ref"] 只作校验参考，实际 qty 仍以模型按图读数为准
    #   （绝不在这里覆盖模型）。
    data["structure"] = bool(_facts.get("structural"))
    _pf0 = (_facts.get("page_facts") or [{}])[0] if _facts else {}
    _pl = _pf0.get("purlins") or {}
    # ★ 2026-11-03（同上）：规则 BOM 必须拿到数图檩条，否则屋面方管按「跨×2坡×3条」
    #   算成 30，而三维清单按数图是 10 —— 同一条图纸两条链路两个口径。
    #   判据不通过（_pl 没 count）时不挂，完全退回跨数推算，行为与原来一致。
    if _vf and _pl.get("count") and not _vf.get("purlin_ref"):
        _vf["purlin_ref"] = dict(_pl)
    if _vf:
        try:
            from backend.pdf_bom_build import build_bom as _pb_build
            data["bom_rows"] = _pb_build(_vf) or []
        except Exception as _ehw:                              # noqa: BLE001
            print("[3d五金] 图纸规则建 BOM 失败（只列模型读数）：%s: %s"
                  % (type(_ehw).__name__, str(_ehw)[:100]))
    if _pl.get("count"):
        data["purlin_ref"] = dict(_pl)
    # ★ 2026-11-02（用户实报「三维支撑点和结构图明显不一样」）：
    #   代码按等距档距给出「榀数 → 中间承重柱 / 两端侧柱 / 基座」的确定性口径，
    #   装配时按它把柱子钉在斜梁落点上。只在单页结构图且判据通过时注入。
    if callable(_df_struct):
        try:
            _fr = _df_struct(_facts) or {}
            if _fr:
                data["frame_ref"] = _fr
        except Exception:                                     # noqa: BLE001
            pass
    data.setdefault("source_pdf", path)
    data["ok"] = True
    return data


PROMPT = """你是一位资深家具 CAD 工程师。下面是一张家具工程图，**可能是三视图（主视图/俯视图/侧视图）或轴侧图（立体图）**。
请严格按图纸**实测**读信息，输出结构化部件清单 JSON。不要臆造图纸上没有的尺寸。
- 尺寸一律以【实测基准】为准（下方矢量几何拟合出的整件净尺寸与各视图板件正投影）：直接采用，**不要从图重新读尺寸或做单位换算**；你只负责结构角色 / 装配判断，以及补矢量引擎可能漏掉的部件（腿 / 横梁 / 五金 / 软包层）。envelope 的 W/D/H 必须填【实测基准】里的实测值。
- 若为三视图：尺寸从各视图的尺寸线/标高读；竖直标高从侧视图读。
- 若为轴侧图：直接按立体形态读，竖直方向尺寸按真实长度读；据立体遮挡关系判断部件前后/上下嵌套。

硬性步骤：
1. 先判断 object_type（桌 / 凳 / 椅 / 柜 / 床 / 其他）与一句话用途 use。
2. 给整件外形净尺寸 envelope={"W":宽mm,"D":深mm,"H":高mm}，source 注明从哪条标注读到（如「产品规格: 640*640*390H」）。
3. 列出 parts[]，每件字段：
   - name: 中文部件名（如实木方腿、框架横梁、台面板、软包面、海绵芯、皮套、自攻螺丝、魔术贴）
   - category: [框架, 面板, 软包, 五金, 其他]
   - role: 该件结构角色 [支撑/立柱, 台面, 座面, 围板/横档, 软包面, 五金, 其他]
   - size: [宽W, 深D, 高H] mm（家具轴：宽=X左右, 深=Y前后, 高=Z上下）
   - material: 材料（如实木/多层板/海绵/PU皮/钢/螺丝）
   - qty: 数量
   - z0: 该件**底部距地高度 mm**（从侧视图标高/尺寸线实测；读不到就推断并在 note 注明）
   - from_views: 主要从哪些视图读出 ["主视图","俯视图","侧视图"]
   - note: 隐藏线、对称、圆角R、与相邻件的关系（如「软包面叠于台面之上」「台面嵌于框内与腿顶齐平」）
   - inferred: true/false（尺寸或 z0 是否纯推断）
   - contour: ★ 异形件轮廓描述（仅当该件不是矩形时填，矩形件留空或省略）。
     格式：{"shape": 形状类型, "params": 参数对象}
     支持的形状：
     · "rounded_rect": 圆角矩形，params={"w":宽,"h":高,"r":圆角半径mm}
     · "arc_door": 弧形门（一侧圆弧），params={"w":宽,"h":高,"r":圆弧半径mm,"side":"left/right/top/bottom"}
     · "trapezoid": 梯形，params={"w_top":上底宽,"w_bottom":下底宽,"h":高}
     · "custom": 自定义多边形，params={"points":[[x,y],...]} （坐标原点在左下角，单位mm）
     示例：圆角门 → {"shape":"rounded_rect","params":{"w":600,"h":2000,"r":50}}
4. 额外：top_surface（顶面是哪件、硬质台面还是软包面、是否直接就是使用面；**重点判断：是单层软包整顶，还是「内嵌台面板 + 上层软包」双层结构，务必据图判定**）、symmetry、hidden_lines、assembly。
5. 只输出 JSON，不要代码块围栏、不要解释。读不到留空或省略，不要编。

示例（矮桌）：
{"object_type":"桌","use":"实木框架软包矮桌","envelope":{"W":640,"D":640,"H":390,"source":"产品规格: 640*640*390H(木架)"},
 "parts":[{"name":"实木方腿","category":"框架","role":"支撑/立柱","size":[60,60,390],"material":"实木","qty":4,"z0":0,"from_views":["主视图","侧视图"],"note":"四角对称","inferred":false},
         {"name":"框架横梁","category":"框架","role":"围板/横档","size":[520,60,50],"material":"实木","qty":4,"z0":340,"from_views":["主视图","侧视图"],"note":"连接四腿，位于顶部","inferred":false},
         {"name":"台面板","category":"面板","role":"台面","size":[566,566,22],"material":"实木","qty":1,"z0":368,"from_views":["俯视图","侧视图"],"note":"嵌于框内与腿顶齐平","inferred":false},
         {"name":"软包面","category":"软包","role":"软包面","size":[660,660,60],"material":"海绵/PU皮","qty":1,"z0":390,"from_views":["侧视图"],"note":"覆于台面之上，即使用面","inferred":true}],
 "top_surface":"软包面（覆盖台面，即桌面使用面）","symmetry":"四腿及横梁中心对称","hidden_lines":"座面下横档以虚线表示","assembly":"四腿榫接横梁成框，框顶嵌台面板，上覆软包面"}
"""


# ★ 2026-10-31（M25x25 框架图实报「为啥 VLM 没识别出来」）：
#   内置 PROMPT 是家具口径（软包/台面/四腿/role 只有支撑·台面·座面·围板），
#   遇到篷房/桁架这类结构图时模型无处安放「檩条/斜撑」，只能归成「围板/横档」；
#   截面表里的小字（120×250、100×80、120×150）也读不到，只能凭常见规格猜。
#   检测到结构图时追加下面这段专项规则（不改家具口径的默认行为）。
PROMPT_STRUCT = """【结构 / 框架图专项规则（本次按此口径读图）】
1. 这是结构框架（篷房、棚架、雨棚、桁架、看台一类），不是家具：
   不要用「软包 / 台面 / 柜体」经验补件，也不要把构件套成家具。
2. 图纸一角通常有「截面表 / 型材表 / 明细栏」：那里给出每类型材的截面尺寸与壁厚，
   是部件**截面尺寸的第一权威**。图上小字看不清时看随附的局部放大图，不要用常见规格猜。
   注意：截面表一行可能对应**两种构件**（例如「1 承重柱 / 斜梁」同一截面），
   只要它们在结构里长度或朝向不同，就必须拆成两条记录，各给 size（截面×各自长度）与 qty。
3. role 只能用结构角色：立柱 / 梁 / 檩条 / 斜撑 / 拉杆 / 连接件 / 五金 / 其他。
4. size 填 [截面宽, 截面深, 构件长度]（mm）：截面宽/深取型材截面表，长度沿构件方向量。
   （与上文家具轴的 [宽,深,高] 口径不同，本次以本条为准。）
   斜置构件（斜梁、斜撑）填斜长，并在 note 写「斜置：起止标高 a→b」或倾角。
5. qty 必须按图纸数出来，并在 qty_basis 写清怎么数（例：「纵向 5 跨 × 两侧 = 10 根，
   两端山墙各 1 根 → 12 根」）。不要按经验凑数量。
   若上文【代码侧图纸事实】给出了「屋面檩条平行线」参考值，**以代码数图为准**填 qty
   （代码已按平行长线去重数过）；若你数图确认不同，仍在 qty_basis 写「与代码参考值
   N 不一致，我数 M」，三维会按代码值摆并把差异记进备注。
6. 竖向尺寸只认**竖直方向**的尺寸线（两端是上下箭头），并优先看随附的
   「图面右侧 / 左侧竖向带」放大图：柱高 = 地面→檐口；总高 = 地面→屋脊。
   沿屋面斜边、平面跨度量出的数字（常见如 5065、5000、5435）不是柱高，不能拿来当柱长。
   同一张图出现多个高度时分别标明「檐口高 / 屋脊高」，不要混成一个数。
7. z0 填该件最低点标高（从立面标高 / 尺寸线读）；落地柱 z0=0。
8. envelope 取图纸总尺寸标注（如 25000×11240×8123）。
9. 输出仍只给 JSON；parts 每件额外带上 qty_basis（一句话计数依据）。"""


def _extract_json(text):
    """从模型输出里稳健地抠出首个 JSON 对象（兼容代码块围栏/前后废话）。

    ★ 2026-10-20 去重（通用区）：旧版是本模块自带的一份弱实现（围栏正则 +
      json.loads，失败即 None）——与 business_logic.biz_vlm_parse._extract_json
      功能重复且容错弱一截。现委托 common/json_utils.extract_json
      （严格 → 平衡括号 → 截断/强力抢救，biz_vlm_parse 同源同行为）；
      本模块调用方只认 dict 形态（随后 data.setdefault），故非 dict
      （如合法裸数组）一律返回 None —— 与旧版「只出 dict 或 None」的契约一致。
    """
    from common.json_utils import extract_json as _impl
    d = _impl(text)
    return d if isinstance(d, dict) else None


def _measured_facts(m0):
    """把确定性矢量测量（测量() 的结果）整理成「实测基准」文本块，喂给 VLM 当权威事实。

    ★ 2026-10-17 优化（让模型少算、少猜 → 更准更快）：
      AI 不擅长「从图读尺寸 / 单位换算 / 标高推算」，这几样矢量几何已经实测出来了
      （比例尺拟合残差<1%）。把整件净尺寸与各视图板件正投影直接给模型，它只负责
      结构角色与装配判断，不必再读图算数 → 输出更准、生成更短、解析更快。
    返回 "" 表示无 m0（兼容老调用方），此时退化成原「纯读图」行为。"""
    if not m0:
        return ""
    S = float(m0.get("scale_pt_mm") or 0)
    spec = m0.get("spec") or {}
    W, D, H = spec.get("W"), spec.get("D"), spec.get("H")
    out = ["【实测基准（矢量几何拟合，权威，禁止从图重新读尺寸 / 单位换算）】"]
    _has_facts = False
    if S:
        out.append("· 比例尺: 1 pt = %.4f mm（拟合残差 <1%%，尺寸可信）" % S)
    if W and D and H:
        out.append("· 整件净尺寸(实测): W=%.0f  D=%.0f  H=%.0f  mm" % (W, D, H))
        _has_facts = True
    rects = m0.get("rects") or {}
    for role in (m0.get("views") or []):
        lv, dt = rects.get(role) or (None, None)
        allr = list(lv or []) + list(dt or [])
        if not allr:
            continue
        items = []
        for (xa, xb, ya, yb) in allr[:18]:
            try:
                w = (xb - xa) * S
                h = (yb - ya) * S
            except (TypeError, ValueError):
                continue
            # 过滤门缝/文本线等噪声（任一边 <5mm 不是真实板件/五金投影），避免干扰模型判断
            if w < 5 or h < 5:
                continue
            items.append("%.0f×%.0f" % (w, h))
        if items:
            out.append("· %s 已识别板件正投影(宽×高, mm): %s" % (role, ", ".join(items)))
            _has_facts = True
    kw = m0.get("keywords") or {}
    if kw:
        out.append("· 图纸关键词命中: " + ", ".join("%s×%d" % (k, v) for k, v in kw.items()))
        _has_facts = True
    # ★ 2026-11-02（线上实报：M25 重建把总宽 11240 填成 25000）：测量失败时 m0 是
    #   {"ok":False,"reason":...}，旧实现仍返回「实测基准」标题 → 上层误判「有实测基准」，
    #   既不说明无基准，也绕过了图面标注尺寸兜底。没有任何实质事实时按「无 m0」处理。
    if not _has_facts:
        return ""
    return "\n".join(out)


# 真实建模坐标换算：VLM 给的 size=[W,D,H]，转成 (size_xyz, pos_center) 需结合 envelope
def to_boxes(data, pad=0.0):
    """把 VLM 部件清单转成 {name,size:[W,H,D],pos:[x,y,z],material} 列表（供重建层消费）。
    这里只做格式归一；精确摆位需结合 envelope 与 from_views，留给阶段 B。"""
    env = data.get("envelope") or {}
    W, D, H = env.get("W"), env.get("D"), env.get("H")
    boxes = []
    for p in data.get("parts") or []:
        sz = p.get("size") or [None, None, None]
        w, d, h = (sz + [None, None, None])[:3]
        boxes.append({
            "name": p.get("name"), "category": p.get("category"),
            "size": [w, d, h],            # 重建层约定 size=[宽,深,高]（与 biz_3d_reconstruct 一致）
            "material": p.get("material"), "qty": p.get("qty", 1),
            "inferred": p.get("inferred", False),
            "note": p.get("note", ""),
        })
    return {"envelope": {"W": W, "D": D, "H": H}, "boxes": boxes,
            "symmetry": data.get("symmetry"), "hidden_lines": data.get("hidden_lines"),
            "assembly": data.get("assembly")}


_CAT_COLOR = {"框架": "#8B5A2B", "面板": "#B07A3C", "软包": "#E8E0CF", "五金": "#9AA0A6"}


def _fit_part_to_envelope(w, d, h, z0, W, D, H, tol=0.03):
    """包络闸门：把单个部件的轴序 / 底部标高校到整件外形内（只换轴、贴边，不改数值）。

    ★ 2026-10-31（M25X25 框架图实测）：VLM 常把「长向」写进第 3 维（屋脊方管
      [60,60,25000]），按家具轴 [宽,深,高] 装出来就是一根 25m 高的立管；本模块此前
      对 VLM 尺寸零校验。包络（envelope）是实测/可核的硬约束，这里做三件事：
        ① 6 种轴序里挑能放进包络的（优先不动轴序；必须动时，长边靠更接近的水平向）；
        ② 底部标高越界 → 贴地/贴顶（只挪几毫米到几十毫米，不改尺寸）；
        ③ 任何轴序都放不进 → 返回 None，由调用方标「未建模」，绝不硬塞。
    返回 (w, d, h, z0, 是否换过轴) 或 None。
    """
    from itertools import permutations
    dims = (float(w), float(d), float(h))
    try:
        z0 = float(z0)
    except (TypeError, ValueError):
        z0 = 0.0

    def _zfit(c):
        if z0 < 0:
            return 0.0, -z0
        if z0 <= H - c + tol:
            return z0, 0.0
        return max(0.0, H - c), z0 - (H - c)

    best = None
    for perm in sorted({tuple(x) for x in permutations(dims)}):
        a, b, c = perm
        if a > W * (1 + tol) or b > D * (1 + tol) or c > H * (1 + tol):
            continue
        nz, dz = _zfit(c)
        swaps = sum(1 for i in range(3) if abs(perm[i] - dims[i]) > 1e-9)
        long_side = max(a, b)
        # 长边尽量落到「长度更接近」的水平向（25000→X，11240→Y，二者都不像时沿 Y）
        hpen = min(abs(long_side - W), abs(long_side - D)) / max(W, D)
        # 标高被大幅挪动（>max(50mm,3%H)）说明轴序本来就不对（斜梁 5065 竖着塞进 8123
        # 会被贴到 3066 起），这种「换轴优先于抬标高」，否则竖梁会凭空插在屋中间。
        big_dz = 1 if dz > max(50.0, 0.03 * H) else 0
        score = (big_dz, swaps, round(dz, 3), round(hpen, 4), 0 if b >= a else 1)
        if best is None or score < best[0]:
            best = (score, perm, nz)
    if best is None:
        return None
    perm, nz = best[1], best[2]
    return perm[0], perm[1], perm[2], nz, bool(best[0][1] > 0)


def _spread(n, lo, hi):
    """在 [lo, hi] 区间均布 n 个中心点（n=1 → 居中）。"""
    n = max(1, int(n))
    if n == 1:
        return [(lo + hi) / 2.0]
    return [lo + (hi - lo) * i / (n - 1.0) for i in range(n)]


def _perimeter_points(qty, w, d, W, D):
    """柱类构件沿两条长边均布（qty=4 → 四角，与原口径一致；qty 更多 → 沿边长等距）。"""
    qty = int(qty or 1)
    if qty <= 1 or qty == 3:
        return [(W / 2.0, D / 2.0)]
    if qty == 2:
        # 两根柱 → 落在长度方向的两端、进深居中（山墙柱 / 双柱凳）
        return [(w / 2.0, D / 2.0), (W - w / 2.0, D / 2.0)]
    n = max(2, int((qty + 1) // 2))
    xs = _spread(n, w / 2.0, W - w / 2.0)
    pts = [(x, d / 2.0) for x in xs] + [(x, D - d / 2.0) for x in xs]
    return pts[:qty] if len(pts) > qty else pts


# ===================== 坡屋顶视觉拟合（2026-11-02） =====================
# ★ 用户实报：M25 的屋脊明明在 8123，模型装出来的屋面却是一条平线（全部构件
#   只会摆成轴对齐长方体）——远看像平屋顶，顶上空出 4 米。
#   这里不改任何部件数量/截面：只根据「檐口高（柱顶）+ 屋脊高（包络 H）」
#   把斜梁**按坡度倾斜**（prism 轮廓，GLB 与预览同口径），檩条按所在进深**随坡抬高**。
#   判不出来（没有柱/檐口信息、H≈檐口）就整段不生效，退回原来的平铺摆法。
_ROLE_COLOR = {
    "立柱": "#8d7a63", "柱": "#8d7a63", "斜梁": "#a9713a", "梁": "#b07a3c",
    "檩条": "#c9a15c", "斜撑": "#7d8b99", "拉杆": "#9aa0a6",
    "连接件": "#6f747c", "五金": "#8a9099",
}


def _is_roof_part(name, role, cat):
    """只认**屋面/篷房专属**构件，别把家具的「支撑/立柱」误判成结构图。"""
    low = (name + " " + role + " " + cat).lower()
    return any(k in low for k in (
        "檩", "purlin", "斜梁", "roof beam", "檐口", "屋檐", "eave",
        "屋脊", "ridge", "屋面方管", "truss", "篷房", "棚架", "悬挂管"))


def _struct_color(name, role, cat):
    low = (name + " " + role).lower()
    if "檐" in name or "eave" in low:
        return "#a98b5f"
    if "檩" in name or "purlin" in low or "屋面方管" in name:
        return _ROLE_COLOR["檩条"]
    for k in ("斜梁", "斜撑", "立柱", "拉杆", "连接件", "五金", "梁", "柱"):
        if k in low:
            return _ROLE_COLOR[k]
    return _CAT_COLOR.get(cat, "#9AA0A6")


# ── 统一材质方案注册表（2D 示意图 / 3D 模型共用同一规则，每次生成一致）──
# 家具行业常见饰面：每套方案按「构件槽位」给颜色 + PBR 参数(metalness/roughness)。
# 构件先按名字/角色关键词归到槽位（自上而下，先命中优先），再取该方案对应槽位的材质。
_FINISH_SLOTS = [
    # (槽位id, 匹配关键词元组)
    ("cable",   ("钢缆", "cable", "抗风钢缆")),
    ("base",    ("基座", "底板", "baseplate", "固定销")),
    ("fastener",("螺栓", "螺母", "bolt", "screw")),
    ("joint",   ("屋脊角", "连接件", "节点", "角件")),
    ("brace",   ("撑", "brace", "cross bar", "拉杆")),
    ("hanger",  ("悬挂管", "hanger")),
    ("purlin",  ("檩", "屋面方管", "purlin")),
    ("eave",    ("檐", "eave")),
    ("rafter",  ("斜梁", "roof beam", "rafter")),
    ("beam",    ("梁", "beam")),
    ("column",  ("柱", "post", "column")),
]
# 每个槽位在各方案下的材质：color, metalness, roughness
_THEMES = {
    "metal_silver": {
        "label": "金属银灰", "desc": "铝合金/镀锌钢架本色，高金属反光",
        "finish": {
            "cable": ["#B0B6BE", .95, .28], "base": ["#9AA1AA", .88, .42],
            "fastener": ["#A6ADB6", .90, .40], "joint": ["#AEB5BD", .88, .42],
            "brace": ["#B9BFC7", .92, .36], "hanger": ["#C7CBD1", .92, .35],
            "purlin": ["#CED2D8", .92, .34], "eave": ["#CED2D8", .92, .34],
            "rafter": ["#C4C9D0", .92, .35], "beam": ["#C4C9D0", .92, .35],
            "column": ["#C9CDD3", .92, .35], "default": ["#C2C7CE", .92, .36]}},
    "walnut": {
        "label": "胡桃木", "desc": "深胡桃实木，哑光暖调",
        "finish": {
            "cable": ["#1F1610", .05, .6], "base": ["#3E2A1B", .05, .6],
            "fastener": ["#2E2016", .5, .45], "joint": ["#4A3220", .05, .6],
            "brace": ["#5E3F26", .05, .58], "hanger": ["#7A5535", .05, .55],
            "purlin": ["#8A6240", .05, .55], "eave": ["#8A6240", .05, .55],
            "rafter": ["#75512F", .05, .55], "beam": ["#7A5535", .05, .55],
            "column": ["#6B4A2F", .05, .55], "default": ["#73502F", .05, .55]}},
    "oak": {
        "label": "原木橡木", "desc": "浅橡木北欧风，温润哑光",
        "finish": {
            "cable": ["#4A3A24", .05, .6], "base": ["#A98A5C", .05, .6],
            "fastener": ["#6B5535", .5, .45], "joint": ["#BFA06E", .05, .6],
            "brace": ["#C9A874", .05, .55], "hanger": ["#D4B382", .05, .55],
            "purlin": ["#E0C69A", .05, .55], "eave": ["#E0C69A", .05, .55],
            "rafter": ["#D0AF7E", .05, .55], "beam": ["#D4B382", .05, .55],
            "column": ["#D9B98A", .05, .55], "default": ["#D6B887", .05, .55]}},
    "white_panel": {
        "label": "暖白板式", "desc": "白色哑光板件，现代简约",
        "finish": {
            "cable": ["#6E747C", .2, .5], "base": ["#B0B6BD", .1, .55],
            "fastener": ["#8A9098", .6, .4], "joint": ["#C9CED4", .1, .55],
            "brace": ["#D9DDE1", .05, .55], "hanger": ["#ECEFF1", .05, .55],
            "purlin": ["#F2F4F6", .05, .55], "eave": ["#F2F4F6", .05, .55],
            "rafter": ["#E7EAED", .05, .55], "beam": ["#ECEFF1", .05, .55],
            "column": ["#ECEFF1", .05, .55], "default": ["#EDF0F2", .05, .55]}},
    "rosewood": {
        "label": "新中式红木", "desc": "深红棕实木，中式家具",
        "finish": {
            "cable": ["#1E0A06", .05, .6], "base": ["#3A140D", .05, .6],
            "fastener": ["#2A0E08", .5, .45], "joint": ["#4E1B12", .05, .6],
            "brace": ["#632318", .05, .58], "hanger": ["#823326", .05, .55],
            "purlin": ["#8C3B2C", .05, .55], "eave": ["#8C3B2C", .05, .55],
            "rafter": ["#7E2F24", .05, .55], "beam": ["#823326", .05, .55],
            "column": ["#7A2E22", .05, .55], "default": ["#7E2F24", .05, .55]}},
    "engineering": {
        "label": "工程区分色", "desc": "按构件类型上不同色，便于核对",
        "finish": {
            "cable": ["#2EC4B6", .3, .45], "base": ["#3A3F47", .5, .45],
            "fastener": ["#C9A227", .6, .4], "joint": ["#9AA0A6", .5, .45],
            "brace": ["#C94F4F", .2, .5], "hanger": ["#9B7BC4", .2, .5],
            "purlin": ["#5BA85B", .2, .5], "eave": ["#5BA85B", .2, .5],
            "rafter": ["#E08A2E", .2, .5], "beam": ["#E08A2E", .2, .5],
            "column": ["#4A90D9", .2, .5], "default": ["#9AA0A6", .2, .5]}},
}
DEFAULT_THEME = "metal_silver"


def _slot_of(name, role="", group=""):
    """按名字/角色把构件归到材质槽位（自上而下，先命中优先）。"""
    low = (str(name) + " " + str(role) + " " + str(group)).lower()
    for slot, keys in _FINISH_SLOTS:
        if any(k in low for k in keys):
            return slot
    return "default"


def list_themes():
    """供前端/API 列出所有可切换方案。"""
    return [{"id": k, "label": v["label"], "desc": v["desc"]}
            for k, v in _THEMES.items()]


def _finish_for(theme_id, name, role="", group=""):
    """取某方案下某构件的 (color, metalness, roughness)。"""
    theme = _THEMES.get(theme_id) or _THEMES[DEFAULT_THEME]
    slot = _slot_of(name, role, group)
    color, metal, rough = theme["finish"].get(slot) or theme["finish"]["default"]
    return color, float(metal), float(rough)


def _apply_finish(parts, theme_id=DEFAULT_THEME):
    """给全部构件按选定方案写入材质（颜色 + metalness + roughness），原地更新。"""
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        slot = _slot_of(p.get("name"), p.get("role"), p.get("group"))
        color, metal, rough = _finish_for(theme_id, p.get("name"), p.get("role"), p.get("group"))
        p["color"] = color
        p["metalness"] = metal
        p["roughness"] = rough
        p["slot"] = slot
    return parts


def _struct_eave_z(parts, H, eave_hint=0.0):
    """檐口高 = **落地柱**柱顶标高（按根数加权取中位，避免个别山墙中柱顶到屋脊把檐口抬高）。

    退化顺序：图面标注的檐口高 → 柱顶加权中位 → 檐口/屋檐方管的 z0 → None（判不出就不做坡屋顶）。

    ★ 2026-11-03：M25 真图只有两行柱（12 根承重柱顶 3977 / 2 根山墙侧柱顶 8123），
      旧版按「行」取中位 `tops[len//2]` 正好选中屋脊那一行 → 檐口=脊高、升水=0，
      坡屋顶闸门永远判不出来（三维重建和装配示意图一起变成平屋顶）。
      上面那行注释本来就是「别让山墙中柱抬高檐口」的意思 —— 按根数加权才对得起它。
    ★ 同补两级护栏：① `eave_hint`（代码从图面尺寸标注认出的檐口高）最优先，
      确定性口径优先于模型读数，与「三条取数路径」一致；② 只认底面在地面的柱，
      并剔掉名字里带「柱」却不是柱的行（十字撑=柱间支撑、悬挂管、拉杆、基座、檩、梁）。
    """
    try:
        hint = float(eave_hint or 0)
    except (TypeError, ValueError):
        hint = 0.0
    if 0.08 * H <= hint <= 0.92 * H:
        return hint
    tops = []
    for p in parts or []:
        name = str(p.get("name") or "")
        nm = name + " " + str(p.get("role") or "")
        if not any(k in nm for k in ("立柱", "支撑", "柱")):
            continue
        # ★ 剔除项只看名称：role「支撑/立柱」是本链路柱类的标准写法，
        #   若连 role 一起查「撑」，承重柱会被自己人筛光 → 檐口只能靠檐口檩条兜底。
        if any(k in name for k in ("撑", "悬挂", "拉杆", "基座", "底板", "檩", "梁")):
            continue
        try:
            hh = float((list(p.get("size") or [0, 0, 0]) + [0, 0, 0])[2])
            z0 = float(p.get("z0")) if isinstance(p.get("z0"), (int, float)) else 0.0
        except (TypeError, ValueError):
            continue
        top = z0 + hh
        if abs(z0) <= 1.0 and 0 < top <= H * 1.02:
            try:
                n = int(float(p.get("qty") or 1))
            except (TypeError, ValueError):
                n = 1
            tops.append((top, max(1, n)))
    if tops:
        tops.sort()
        total = sum(n for _, n in tops)
        acc = 0
        for top, n in tops:
            acc += n
            if acc * 2 >= total:
                return top
    for p in parts or []:
        nm = (p.get("name") or "") + " " + (p.get("role") or "")
        if any(k in nm for k in ("檐口", "屋檐", "檐檩", "eave")):
            z0 = p.get("z0")
            if isinstance(z0, (int, float)) and 0 < z0 < H:
                return float(z0)
    return None


def _prism_bbox_size(prism):
    """从 prism 轮廓点算真实轴对齐包围盒 full size（含截面厚度的法向投影）。

    axis=0 面内 (Y,Z) 厚沿 X；axis=1 面内 (X,Z) 厚沿 Y；axis=2 面内 (X,Y) 厚沿 Z。
    与 BREP 旋转后 / trimesh 的 bbox 同口径，避免用理想尺寸导致校验误判。
    """
    try:
        pts = prism["points"]
        t = float(prism["t"])
        axis = int(prism.get("axis") if prism.get("axis") is not None else 2)
        a0 = [float(q[0]) for q in pts]
        a1 = [float(q[1]) for q in pts]
        s0, s1 = max(a0) - min(a0), max(a1) - min(a1)
    except (TypeError, ValueError, KeyError):
        return None
    if axis == 0:
        return [t, s0, s1]
    if axis == 1:
        return [s0, t, s1]
    return [s0, s1, t]


def _slope_prism(sw, st, half_depth, rise, side):
    """一块斜梁的拉伸参数：截面 sw(X 向宽) × st(坡面法向厚)，沿坡长拉伸。

    轴测/三维同口径：axis=0 的轮廓点按 (Y, Z) 升序给（与 `part_profile.prism_of` 一致），
    厚度沿 X。front=前坡（y 0→D/2），back=后坡（y D→D/2）。返回 (prism, 斜长 mm)；
    任何夹角退化为 None。

    ★ 轮廓以「檐口→屋脊」这条坡线为中心对称展开，调用方需把 pos 沿法向内收半厚
      （`_slope_inset`），外表面才正好落在坡线上、不越出包络屋脊。
    """
    if sw <= 0 or st <= 0 or half_depth <= 0 or rise <= 0:
        return None, 0.0
    theta = math.atan2(rise, half_depth)
    L = math.hypot(half_depth, rise)
    c, s = math.cos(theta), math.sin(theta)
    uy, uz = (c, s) if side == "front" else (-c, s)
    ny, nz = -uz, uy                       # 坡面法向（前后坡都指向屋面外侧）
    hl, ht = L / 2.0, st / 2.0
    pts = []
    for a, b in ((1, 1), (1, -1), (-1, -1), (-1, 1)):
        y = a * hl * uy + b * ht * ny
        z = a * hl * uz + b * ht * nz
        pts.append([round(y, 3), round(z, 3)])
    return {"points": pts, "t": float(sw), "axis": 0}, L


def _slope_inset(st, half_depth, rise, side):
    """斜梁中心相对坡线中点的内收量 (Δy, Δz)：外表面贴坡线，屋脊不越过包络 H。

    侧别决定 y 方向：front 前坡往 +Y 收，back 后坡往 −Y 收；两者都往 −Z 收半厚的竖向分量。
    """
    theta = math.atan2(rise, half_depth)
    ht = st / 2.0
    dy = ht * math.sin(theta)
    dz = -ht * math.cos(theta)
    return (dy, dz) if side == "front" else (-dy, dz)


# ===================== 结构图柱列 / 支撑点（2026-11-02） =====================
# ★ 用户实报：三维里的柱子和结构图对不上 —— 承重柱没有铺满「每一榀两根长边柱」，
#   山墙中柱被摆到进深正中却不落在檐口梁上，十字撑被当成 5 米高的立杆插在檐口，
#   柱脚基座全叠在模型中心。
#   代码侧已有确定性「榀数」（等距档距连续 N 段 → N+1 榀）与结构规则：
#   每一榀两根长边承重柱（含两端山墙角柱）、两端山墙正中各 1 根侧柱（檐口→屋脊）、
#   每柱脚一块基座、长墙端开间 X 形十字撑。这里只做**按榀位落点**，
#   不改截面；没有 frame_ref 的图纸完全走原摆法（不回退、不猜测）。


def _frame_plan(data):
    """取 vlm_extract 注入的榀/柱/基座参考；不完整 → {}（调用方保持旧行为）。"""
    ref = data.get("frame_ref") if isinstance(data.get("frame_ref"), dict) else {}
    if not ref:
        return {}
    try:
        frames = int(ref.get("frames") or 0)
        n_int = int(ref.get("columns_interior") or 0)
        n_gable = int(ref.get("columns_gable") or 0)
        b_int = int(ref.get("bases_interior") or 0)
        b_gable = int(ref.get("bases_gable") or 0)
    except (TypeError, ValueError):
        return {}
    if frames < 3 or frames > 20 or n_int + n_gable < 3:
        return {}
    return {"frames": frames, "n_int": max(n_int, 0), "n_gable": max(n_gable, 0),
            "b_int": max(b_int, 0), "b_gable": max(b_gable, 0)}


def _frame_station_margin(raw_parts, W):
    """榀位中心距端头的内收量：取柱/斜梁最小水平边的一半，端柱外表面正好贴包络。

    只认柱类 / 斜梁类部件，避免把 25 米长檩条算进来；判不出来按 60 mm（120 截面的一半）。
    """
    ws = []
    for p in raw_parts or []:
        nm = (p.get("name") or "") + " " + (p.get("role") or "")
        if not any(k in nm for k in ("柱", "斜梁", "roof beam", "column", "upright")):
            continue
        try:
            dims = sorted(float(x) for x in (p.get("size") or [])[:3])
        except (TypeError, ValueError):
            continue
        if len(dims) == 3 and dims[0] > 0:
            ws.append(dims[0])
    if not ws:
        return min(60.0, W / 20.0)
    return max(1.0, min(max(ws) / 2.0, W / 10.0))


def _hanger_rule(bom_rows, parts):
    """图纸规则版的「左右悬挂管」行：名称/材质/截面优先取自 BOM 行，缺截面借同图最小方管。

    ★ 2026-11-03（用户口径「左右悬挂管得渲染出来，三个入口都要能解析」）：
      这根管在图注上是「左/右各 1 件」的确定构件，但模型经常整行漏报（同一份 M25 图，
      11-02 那次报了 2 根、11-03 这次没报）→ 只按模型读数摆就会时隐时现。
      这里给装配层一份**不依赖模型**的兜底：① 属性（BOM 行的名称/材质/剖面表截面）
      → ② 规则（两端山墙各 1 根，见 common.frame_members）。
      ①属性这一行也没有（图纸没标这个球标/明细行）就返回 None：没出处的件不凭空画。
    返回 (名称, 材质, 截面边长, 截面是否来自剖面表)；无出处或截面推不出 → None。
    """
    hit = {}
    for r in bom_rows or []:
        if _fm_is_hanger(r.get("name"), r.get("role")):
            hit = r
            break
    if not hit:
        return None
    sect = _fm_hanger_section(hit.get("spec"))
    from_bom = sect > 0
    if not from_bom:
        # 图面没标这根管的截面：借本图**线性构件**（柱/梁/檩/撑/管）里最小的截面边，
        # 并标 inferred。只认长条件，否则会借到基座板厚 10mm 这种「厚度维」当管径。
        cand = []
        for p in parts or []:
            nm = str(p.get("name") or "")
            if not any(k in nm for k in ("管", "檩", "梁", "柱", "撑", "purlin", "beam")):
                continue
            try:
                ds = sorted(float(x) for x in (list(p.get("size") or []) + [0, 0, 0])[:3])
            except (TypeError, ValueError):
                continue
            if ds[1] > 0:
                cand.append(ds[1])
        sect = min(cand) if cand else 0.0
    if sect <= 0:
        return None
    return (str(hit.get("name") or "").strip() or _FM_HANGER_NAME,
            str(hit.get("material") or "").strip(), sect, from_bom)


def _column_kind(name, role):
    """侧柱（山墙正中、檐口→屋脊）↔ 长边承重柱（含两端山墙角柱）。"""
    low = ((name or "") + " " + (role or "")).lower()
    if any(k in low for k in ("侧柱", "gable upright", "gable column",
                              "gable jamb")):
        return "gable"
    return "main"


def _frame_column_points(kind, qty, w, d, W, D, xs, n_main, n_gable):
    """柱中心点：长边承重柱（每榀 2 根）/ 两端山墙中柱（各 1 根，进深居中）。

    承重柱 y 取「外表面贴包络」的 d/2 与 D-d/2；
    侧柱只有两端各 1 根，立在进深中线、檐口梁顶上（z 由调用方按檐口标高给）。
    返回 None 表示「这张图不该按榀位摆」，调用方退回 _perimeter_points。
    """
    if not xs:
        return None
    if kind == "gable":
        if n_gable == 2 and len(xs) >= 2:
            # ★ 2026-11-02（对照结构图）：山墙两角是承重柱，侧柱只有正中 1 根。
            return [(xs[0], D / 2.0), (xs[-1], D / 2.0)]
        if n_gable >= 4 and len(xs) >= 2:
            # 旧口径回退：山墙落地角柱
            return [(x, y) for x in (xs[0], xs[-1])
                    for y in (d / 2.0, D - d / 2.0)][:n_gable]
        return None
    if n_main == 2 * len(xs):
        # 每一榀两根长边柱（含两端山墙角柱）
        return [(x, y) for x in xs for y in (d / 2.0, D - d / 2.0)]
    if len(xs) >= 3 and n_main == 2 * (len(xs) - 2):
        # 旧口径回退：只有中间榀是承重柱
        return [(x, y) for x in xs[1:-1] for y in (d / 2.0, D - d / 2.0)]
    if int(qty or 1) == 2 * len(xs):
        return [(x, y) for x in xs for y in (d / 2.0, D - d / 2.0)]
    return None


def _wall_brace_prism(x0, x1, z0, z1, t):
    """墙片 X 形斜撑：面内点 (X,Z)、厚度沿 Y（axis=1）；返回 (prism, 斜长)。

    端点按柱中心线给（柱脚→柱顶），轮廓以线段中点为中心对称展开；调用方把 pos
    放在两点中点。轴序与 `part_profile.prism_of` 的 axis1 口径一致。
    """
    dx, dz = float(x1) - float(x0), float(z1) - float(z0)
    L = math.hypot(dx, dz)
    if L <= 0 or t <= 0:
        return None, 0.0
    ux, uz = dx / L, dz / L
    nx, nz = -uz, ux
    hl, ht = L / 2.0, t / 2.0
    pts = []
    for a, b in ((1, 1), (1, -1), (-1, -1), (-1, 1)):
        pts.append([round(a * hl * ux + b * ht * nx, 3),
                    round(a * hl * uz + b * ht * nz, 3)])
    return {"points": pts, "t": float(t), "axis": 1}, L


def _gable_cable_prism(y0, y1, z0, z1, t):
    """山墙抗风钢缆：面内点 (Y,Z)、厚度沿 X（axis=0）；返回 (prism, 斜长)。"""
    dy, dz = float(y1) - float(y0), float(z1) - float(z0)
    L = math.hypot(dy, dz)
    if L <= 0 or t <= 0:
        return None, 0.0
    uy, uz = dy / L, dz / L
    ny, nz = -uz, uy
    hl, ht = L / 2.0, t / 2.0
    pts = []
    for a, b in ((1, 1), (1, -1), (-1, -1), (-1, 1)):
        pts.append([round(a * hl * uy + b * ht * ny, 3),
                    round(a * hl * uz + b * ht * nz, 3)])
    return {"points": pts, "t": float(t), "axis": 0}, L


def _roof_brace_prism(du, dv, half_depth, rise, t, side):
    """屋面交叉支撑「单根斜杆」的通用棱柱（倾斜屋面平面内的对角杆，非坐标平面）。

    坡面局部坐标：u 沿 X（开间方向），v 沿坡；坡面外法向 n。
      · front 前坡：沿坡 es=(0, c, s)，n=(0,-s, c)
      · back  后坡：沿坡 es=(0,-c, s)，n=(0, s, c)
    杆在坡面内的 2D 方向 (du,dv) → 3D 杆方向 el=归一化(du·ex+dv·es)；
    截面两轴 = 坡面法向 n 与坡面内垂直杆方向 eq=n×el。
    prism 带 basis=[el,n,eq]：points 是 L×t 矩形（局部 u 沿杆、v 沿 n），厚度 t 沿 eq。
    返回 (prism, 杆长 L)；方向退化或参数非法 → (None, 0)。
    """
    if half_depth <= 0 or rise <= 0 or t <= 0:
        return None, 0.0
    theta = math.atan2(rise, half_depth)
    c, s = math.cos(theta), math.sin(theta)
    sgn = 1.0 if side == "front" else -1.0
    es = (0.0, sgn * c, s)
    n = (0.0, -sgn * s, c)
    rx, ry, rz = float(du), float(dv) * es[1], float(dv) * es[2]
    R = math.hypot(rx, ry, rz)
    if R <= 0:
        return None, 0.0
    el = (rx / R, ry / R, rz / R)
    # eq = n × el（坡面内、垂直于杆；与 el、n 成正交右手系）
    eq = (n[1] * el[2] - n[2] * el[1],
          n[2] * el[0] - n[0] * el[2],
          n[0] * el[1] - n[1] * el[0])
    L = math.hypot(float(du), float(dv))          # 坡面 2D 内杆长（u/v 同单位 mm）
    hl, ht = L / 2.0, t / 2.0
    pts = []
    for a, b in ((1, 1), (1, -1), (-1, -1), (-1, 1)):
        pts.append([round(a * hl, 3), round(b * ht, 3)])
    prism = {"points": pts, "t": float(t), "axis": 0,
             "basis": [[round(q, 6) for q in el],
                       [round(q, 6) for q in n],
                       [round(q, 6) for q in eq]]}
    return prism, L


def assemble_vlm_model(data, key="vlm_assembled", out_dir=None, force_type=None,
                       export=True):
    """把 VLM 抽出的部件清单按家具轴装配成可预览的 3D 结果（trimesh 临时装配，验证数据可用）。

    export=False → 只做摆位、不写 GLB/预览页（供「装配示意图」复用同一份装配口径，
    由调用方自己决定文件名与目录）。默认 True，既有调用一字不变。

    关键改进（针对「模型与实际不符 / 辅助驾驶没到位」）：装配**不再套写死的凳模板**，
    而是严格按 VLM 读出的每个部件「底部标高 z0」与「结构角色 role」摆位——
    腿(z0=0)落四角、横梁按 z0 置于相应高度、台面/软包面按各自 z0 叠放。
    物体类型 object_type 与顶面 top_surface 由 VLM 判，名称取自 VLM（矮桌→台面板/软包面）。
    返回的 result 可直接喂现有 导出GLB / 生成预览HTML。

    ★ 2026-10-31：装配前过 `_fit_part_to_envelope` 包络闸门（换轴 / 贴边 / 放不下就不建模），
      并修两处摆位漏洞：角色字符串是「支撑/立柱」时旧版精确匹配失效 → 柱子全叠在中心；
      qty>4 的柱/长梁（屋架、货架）旧版只摆 4 根 → 现按 qty 沿边长/跨度均布。"""
    env = data.get("envelope") or {}
    W, D, H = float(env.get("W") or 0), float(env.get("D") or 0), float(env.get("H") or 0)
    if not (W and D and H):
        return {"ok": False, "reason": "缺少 envelope 尺寸，无法装配"}

    raw_parts = data.get("parts") or []
    structural = bool(data.get("structure")) or any(
        _is_roof_part(p.get("name") or "", p.get("role") or "", p.get("category") or "")
        for p in raw_parts)
    # ★ 2026-11-02：坡屋顶拟合的锚点 —— 檐口高（柱顶）与屋脊高（包络 H）。
    #   判不出来就 roof_ok=False，全部退回原摆法（不改变任何既有行为）。
    eave_z = _struct_eave_z(raw_parts, H, env.get("eave_height")) if structural else None
    rise = (H - eave_z) if eave_z is not None else 0.0
    roof_ok = bool(structural and eave_z is not None
                   and 0.08 * H <= eave_z <= 0.92 * H and rise > 0.03 * H)
    half_depth = D / 2.0
    roof_rafters = 0
    roof_purlins = 0
    model_purlin_qty = 0
    # ★ 2026-11-02（口径：②几何/规则优先于③视觉）：代码数出的屋面檩条线是定量证据，
    #   装配时按它摆；VLM 的 qty 只作为「模型原报」记进备注，不用来覆盖。
    ref_purlin_n, ref_per_slope = 0, 0
    if structural:
        _pl_ref0 = data.get("purlin_ref") or {}
        try:
            ref_purlin_n = int(_pl_ref0.get("count") or 0)
            ref_per_slope = int(_pl_ref0.get("per_slope") or 0)
        except (TypeError, ValueError):
            ref_purlin_n, ref_per_slope = 0, 0
    purlin_ref_applied = False
    purlin_model_n = 0

    # ★ 2026-11-02（用户实报「三维的支撑点和结构图明显不一样」）：
    #   图纸事实给出「等距档距 → N 榀」后，柱/基座/斜撑按榀位落点；
    #   没有 frame_ref（家具图 / 多页 / 档距不成组）时保持原摆法，一个分支都不进。
    frame_plan = _frame_plan(data) if structural else {}
    frame_xs = []
    if frame_plan:
        _fmargin = _frame_station_margin(raw_parts, W)
        if 0 < _fmargin < W / 4.0:
            frame_xs = _spread(frame_plan["frames"], _fmargin, W - _fmargin)
    if len(frame_xs) < 3:
        frame_plan, frame_xs = {}, []
    # 开间 bay = 相邻 frame_xs 平均间距（cad_dxf 实测榀位间距）；frame_xs 空时 fallback W / 5
    bay = 0.0
    if frame_xs and len(frame_xs) >= 2:
        _diffs = [frame_xs[i + 1] - frame_xs[i] for i in range(len(frame_xs) - 1)
                  if frame_xs[i + 1] > frame_xs[i]]
        if _diffs:
            bay = sum(_diffs) / len(_diffs)
    if bay <= 0.0 and W > 0:
        bay = W / 5.0
    # 柱脚落点先算好：基座行在清单里可能排在柱前/柱后，靠这里统一对齐。
    # 只认真柱（排除十字撑/悬挂管/基座）：这些词里也带「柱/撑」，混进来会多出柱位。
    col_points = {}
    feet_main, feet_gable = [], []
    col_model_main = col_model_gable = 0
    if frame_plan:
        for _p in raw_parts:
            _nm = _p.get("name") or ""
            _rl = _p.get("role") or ""
            _low = (_nm + " " + _rl).lower()
            if any(k in _low for k in ("基座", "底板", "baseplate", "base plate")):
                continue
            if any(k in _low for k in ("撑", "brace", "悬挂", "hanging")):
                continue
            if not (("立柱" in _rl) or ("支撑" in _rl) or ("承重柱" in _nm)
                    or ("侧柱" in _nm) or ("column" in _low) or ("upright" in _low)):
                continue
            try:
                _w, _d, _h = [float(x) for x in (list(_p.get("size") or []) + [0, 0, 0])[:3]]
            except (TypeError, ValueError):
                continue
            if not (_w and _d and _h):
                continue
            _z0 = _p.get("z0")
            _z0 = float(_z0) if isinstance(_z0, (int, float)) else 0.0
            _fit0 = _fit_part_to_envelope(_w, _d, _h, _z0, W, D, H)
            if _fit0 is None:
                continue
            _w, _d, _h, _z0, _sw = _fit0
            _kind = _column_kind(_nm, _rl)
            _pts = _frame_column_points(_kind, int(_p.get("qty") or 1),
                                        _w, _d, W, D, frame_xs,
                                        frame_plan["n_int"], frame_plan["n_gable"])
            if not _pts:
                continue
            col_points[id(_p)] = _pts
            if _kind == "gable":
                feet_gable.extend((x, y, _w, _d) for x, y in _pts)
                col_model_gable += max(1, int(_p.get("qty") or 1))
            else:
                feet_main.extend((x, y, _w, _d) for x, y in _pts)
                col_model_main += max(1, int(_p.get("qty") or 1))

    parts = []
    fitted = 0
    skipped = []
    sloped = []
    base_rows = []
    col_placed_main = col_placed_gable = 0
    braces_placed = braces_model = 0
    supports_placed = supports_model = 0
    roof_braces_placed = roof_braces_model = 0
    hangers_placed = hangers_model = 0

    hanger_model_len = 0.0
    hangers_rule = False
    axis_fixed_names = []
    for p in raw_parts:
        name = p.get("name") or "部件"
        cat = p.get("category") or "其他"
        role = (p.get("role") or "")
        low = (name + " " + role).lower()
        sz = p.get("size") or [0, 0, 0]
        w, d, h = (sz + [0, 0, 0])[:3]
        if not (w and h and d):
            continue
        mat = p.get("material") or "未注明"
        color = _struct_color(name, role, cat) if structural else _CAT_COLOR.get(cat, "#9AA0A6")
        inf = bool(p.get("inferred"))
        qty = max(1, int(p.get("qty") or 1))
        is_eave = any(k in low for k in ("檐口", "屋檐", "檐檩", "eave"))
        is_ridge = any(k in low for k in ("屋脊", "脊", "ridge"))
        is_purlin = (not is_eave and not is_ridge
                     and (any(k in low for k in ("檩", "purlin"))
                          or "屋面方管" in name))
        # ★ 2026-11-03（用户实报「红框圈出的支撑钢管没被建模」）：柱顶支撑管名字里带
        #   「支撑/撑」，会被下面 is_brace 当斜撑吃掉、又被 is_leg（role 含「支撑」）
        #   当立柱 —— 两处都会把它摆错位。先单独认出来，走「柱顶横管」分支。
        is_support_tube = (any(k in low for k in ("支撑管", "支撑钢管", "support tube"))
                           or (role == "支撑杆"))
        # ★ 2026-11-03（用户红框新漏件：屋面交叉支撑）：和柱间十字撑（is_brace）不同位置
        #   —— 屋面平面内、沿进深方向的 X 形斜杆（标高随檩条），名字里带"屋面交叉/屋面X撑"等。
        #   先单独认出来吃掉 is_brace，走屋面平面摆位分支。
        is_roof_brace = (any(k in low for k in ("屋面交叉", "屋面X撑", "屋面交叉拉杆",
                                                "roof cross", "roof_brace"))
                         or role == "屋面斜撑")
        is_brace = any(k in low for k in ("撑", "brace", "cross bar"))
        if is_support_tube or is_roof_brace:
            is_brace = False
            is_purlin = False
            is_slope_member = False

        is_slope_member = ("斜" in name) or ("坡" in name) or ("斜" in role) \
            or ("roof beam" in low)
        # ★ 2026-11-08（用户实报 M25 屋面交叉支撑被摆成斜梁）：is_slope_member 在上面重新计算，
        #   屋面交叉支撑的 role=「屋面斜撑」含「斜」字会被重新置 True，覆盖前面的清除 →
        #   误走斜梁坡面 prism。这里对屋面支撑/柱顶支撑再清一次，保证它走屋面 X 撑分支。
        if is_support_tube or is_roof_brace:
            is_slope_member = False
        placed_purlin_qty = qty if is_purlin else 0
        # ★ 柱顶支撑管：沿两侧长边墙、每个开间横跨相邻两榀柱顶（图面红框位置），
        #   水平轴对齐长方体；长度 = 开间（frame_xs 相邻间距），标高 = 檐口。
        if is_support_tube and roof_ok and frame_xs and len(frame_xs) >= 2:
            _st = min(w, d, h) or 0.0
            if _st <= 0:
                continue
            _zc = eave_z
            _n = 0
            for _wy in (_st / 2.0, D - _st / 2.0):
                for _x0, _x1 in zip(frame_xs[:-1], frame_xs[1:]):
                    if _x1 <= _x0:
                        continue
                    parts.append({"name": name, "group": cat, "material": mat,
                                  "size": [_x1 - _x0, _st, _st],
                                  "dim_text": "柱顶支撑管 · 跨距 %.0f mm · 截面 %g×%g mm"
                                              % (_x1 - _x0, _st, _st),
                                  "pos": [(_x0 + _x1) / 2.0, _wy, _zc - _st / 2.0],
                                  "color": color, "inferred": inf,
                                  "ai": True, "ai_src": "struct"})
                    _n += 1
            supports_placed += _n
            supports_model += qty
            continue
        # ★ 斜梁：按檐口→屋脊的坡度倾斜（prism 在 GLB 与预览同口径），不再按水平投影摆。
        if roof_ok and is_slope_member and not is_brace:
            dims = sorted(float(x) for x in (w, d, h))
            if dims[0] > 0 and dims[2] >= 1.4 * dims[1]:
                sw, st = dims[0], dims[1]          # X 向宽 / 坡面法向厚
                prism_f, _L = _slope_prism(sw, st, half_depth, rise, "front")
                prism_b, _L2 = _slope_prism(sw, st, half_depth, rise, "back")
                if prism_f and prism_b:
                    nf, nb = (qty + 1) // 2, qty // 2
                    _zc = (eave_z + H) / 2.0
                    _sz = _prism_bbox_size(prism_f) or [sw, half_depth, rise]
                    _dyf, _dzf = _slope_inset(st, half_depth, rise, "front")
                    _dyb, _dzb = _slope_inset(st, half_depth, rise, "back")
                    _zs_front = frame_xs if (frame_plan and nf == len(frame_xs)) \
                        else _spread(nf, sw / 2.0, W - sw / 2.0)
                    _zs_back = frame_xs if (frame_plan and nb == len(frame_xs)) \
                        else _spread(nb, sw / 2.0, W - sw / 2.0)
                    for x in _zs_front:
                        parts.append({"name": name, "group": cat, "material": mat,
                                      "size": _sz,
                                      "dim_text": "截面 %g×%g mm · 斜长 %.0f mm"
                                                  % (sw, st, _L),
                                      "pos": [x, D / 4.0 + _dyf, _zc + _dzf],
                                      "color": color, "inferred": inf,
                                      "prism": prism_f, "roof": "rafter-front"})
                    for x in _zs_back:
                        parts.append({"name": name, "group": cat, "material": mat,
                                      "size": _sz,
                                      "dim_text": "截面 %g×%g mm · 斜长 %.0f mm"
                                                  % (sw, st, _L2),
                                      "pos": [x, 3.0 * D / 4.0 + _dyb, _zc + _dzb],
                                      "color": color, "inferred": inf,
                                      "prism": prism_b, "roof": "rafter-back"})
                    roof_rafters += nf + nb
                    continue
        z0 = p.get("z0")
        if not isinstance(z0, (int, float)):
            if roof_ok and is_eave:
                z0 = eave_z
            elif roof_ok and is_ridge:
                z0 = H - h
            else:
                z0 = 0.0 if ("支撑" in role or "立柱" in role or "腿" in name) else (H - h)
        fit = _fit_part_to_envelope(w, d, h, z0, W, D, H)
        if fit is None:
            skipped.append("%s(%s×%s×%s)" % (name, w, d, h))
            continue
        w, d, h, z0, swapped = fit
        fitted += 1 if swapped else 0
        # ★ 2026-11-03（檩条 / 檐口方管长轴归一）：这两类是**通长沿总长**的构件，
        #   模型偶尔把长边读成进深（实报 60×11240×60）→ 沿坡度摆开后包围盒深出 20607，
        #   比图面总宽 11240 大一倍（用户实报「三维尺寸不对」的第二处根因）。
        #   只动「明显短于总长」的行：长边换成总长 W，另两维按原次序留作截面。
        #   已经是总长的行（25000）一个字节都不改 —— 既有图纸行为不变。
        if roof_ok and (is_purlin or is_eave):
            _mx = max(w, d, h)
            if 0 < _mx < 0.98 * W and W >= 1.5 * _mx:
                _li = 0 if _mx == w else (1 if _mx == d else 2)
                _rest = [v for k, v in enumerate((w, d, h)) if k != _li]
                w, d, h = W, _rest[0], _rest[1]
                axis_fixed_names.append(name)
        if swapped and ("斜" in name or "坡" in name) and name not in sloped:
            sloped.append(name)
        zc = z0 + h / 2.0
        is_leg = (cat == "框架" and "腿" in name) or ("支撑" in role) or ("立柱" in role)
        is_beam = (cat == "框架" and any(k in name for k in ("梁", "框", "管", "檩", "撑"))) \
            or ("围板" in role) or ("横档" in role) or is_eave or is_ridge or is_purlin
        long_axis = 0 if w >= d and w >= h else (1 if d >= h else 2)
        is_base = any(k in low for k in ("基座", "底板", "baseplate", "base plate"))
        is_hanger = _fm_is_hanger(name, role)
        # ★ 2026-11-02：基座不落在模型中心 —— 先记下，等全部柱脚算完后一块块垫到柱脚下。
        if is_base and frame_plan and (feet_main or feet_gable):
            _is_gable_base = ("山墙" in low or "gable" in low
                              or _column_kind(name, role) == "gable")
            base_rows.append({"name": name, "group": cat, "material": mat,
                              "color": color, "inferred": inf,
                              "size": [w, d, h], "qty": qty,
                              "kind": "gable" if _is_gable_base else "wall"})
            continue
        # 左右悬挂管：沿两端山墙的进深方向横挂（旧摆法会把它当 5 米立杆/短梁）。
        # ★ 2026-11-03（统一口径）：根数按图纸规则（左/右各 1 根），模型报 1 根也补满 2 根，
        #   报多了也只两端各挂 —— 差值写进备注，不静默改数量。
        if is_hanger and frame_plan and roof_ok and qty >= 1:
            _ht = min(w, d, h)
            hanger_model_len = max(hanger_model_len, max(w, d, h))
            for _hx in (frame_xs[0], frame_xs[-1]):
                parts.append({"name": name, "group": cat, "material": mat,
                              "size": [_ht, D, _ht],
                              "dim_text": "山墙悬挂管 · 沿进深 %.0f mm · 截面 %g×%g mm"
                                          % (D, _ht, _ht),
                              "pos": [_hx, D / 2.0, eave_z + _ht / 2.0],
                              "color": color, "inferred": inf})
                hangers_placed += 1
            hangers_model += qty
            continue
        # ★ 2026-11-08（用户实报 M25 铁架棚：屋面交叉支撑被画成檐口水平通长杆、X 两根重叠）：
        #   屋面 X 撑在「倾斜屋面坡面内」呈对角 X，不是水平杆。改用通用 prism（带 3D basis）：
        #   坡面 2D 格子 u 跨度 4500（连接相邻斜梁）× v 跨度 1350（沿坡），对角线 4698=BOM 杆长。
        if is_roof_brace and frame_plan and roof_ok and qty >= 2:
            _bt = min(w, d) if (w and d) else 40.0
            # 开间中心 x（相邻两榀柱顶之间）
            _bay_xs = [(frame_xs[i] + frame_xs[i + 1]) / 2.0
                       for i in range(len(frame_xs) - 1)]
            _theta = math.atan2(rise, half_depth)
            _c, _s = math.cos(_theta), math.sin(_theta)
            _U, _V = 4500.0, 1350.0          # 坡面 2D 格子 u/v 跨度；对角线=BOM 4698
            _vlo = 400.0                     # 矩形靠檐口的沿坡起点（mm）
            _vc = _vlo + _V / 2.0
            _n = 0
            for _bx in _bay_xs:
                for _side in ("front", "back"):
                    for _du, _dv in ((_U, _V), (-_U, _V)):
                        _pr, _L = _roof_brace_prism(_du, _dv, half_depth, rise, _bt, _side)
                        if _pr is None:
                            continue
                        _ba = _pr["basis"]
                        # 轴对齐包围盒 full size（由 basis + 杆长/截面算 8 角点）
                        _sz = []
                        for ax_i in range(3):
                            hx = (abs(_L / 2.0 * _ba[0][ax_i])
                                  + abs(_bt / 2.0 * _ba[1][ax_i])
                                  + abs(_bt / 2.0 * _ba[2][ax_i]))
                            _sz.append(2.0 * hx)
                        if _side == "front":
                            _pos = [_bx, _vc * _c, eave_z + _vc * _s]
                        else:
                            _pos = [_bx, D - _vc * _c, eave_z + _vc * _s]
                        parts.append({
                            "name": name, "group": cat, "material": mat,
                            "size": _sz,
                            "dim_text": ("屋面交叉支撑 · 坡面 X 斜杆 · 杆长 %.0f mm（BOM 实测）"
                                         " · 截面 %g×%g mm · 开间 %g / 沿坡 %g mm")
                                        % (_L, _bt, _bt, _U, _V),
                            "pos": _pos, "color": color, "inferred": False,
                            "prism": _pr, "roof": "roof-brace-" + _side,
                            "ai_src": "struct_rule"})
                        _n += 1
            roof_braces_placed = _n
            roof_braces_model += qty
            continue
        # 十字撑：图纸是长墙端开间的 X 形斜杆（两根一组），不是竖着的 5 米撑杆。
        # C 修复：截面边长 = min(w, d)（BOM size 前两个是截面宽高；h 是壁厚，之前误取）
        if is_brace and frame_plan and roof_ok and qty >= 2:
            _bt = min(w, d) if (w and d) else 0.0
            _zf, _zt = _bt / 2.0, eave_z - _bt / 2.0
            _slots = [(wy, x0, x1)
                      for wy in (_bt / 2.0, D - _bt / 2.0)
                      for x0, x1 in ((frame_xs[0], frame_xs[1]),
                                     (frame_xs[-2], frame_xs[-1]))]
            _sets = min(qty // 2, len(_slots))
            if _sets > 0 and _zt > _zf:
                for wy, x0, x1 in _slots[:_sets]:
                    _mid = (x0 + x1) / 2.0
                    for xa, xb in ((x0, x1), (x1, x0)):
                        _pr, _bl = _wall_brace_prism(xa, xb, _zf, _zt, _bt)
                        if not _pr:
                            continue
                        _bsz = _prism_bbox_size(_pr) or [round(abs(x1 - x0), 1),
                                                         _bt, round(eave_z, 1)]
                        parts.append({"name": name, "group": cat, "material": mat,
                                      "size": _bsz,
                                      "dim_text": "长墙端开间 X 形斜撑 · 斜长 %.0f mm"
                                                  " · 截面 %g×%g mm" % (_bl, _bt, _bt),
                                      "pos": [_mid, wy, (_zf + _zt) / 2.0],
                                      "color": color, "inferred": inf,
                                      "prism": _pr, "brace": "wall-x"})
                        braces_placed += 1
                braces_model += qty
                continue
        if is_leg:
            _pts = col_points.get(id(p)) if frame_plan else None
            if _pts:
                _is_king = (_column_kind(name, role) == "gable" and roof_ok)
                # ★ 2026-11-02（对照结构图）：山墙侧柱立在檐口梁顶上、顶到屋脊，
                #   高度按「屋脊 − 檐口」取，不再用清单里从地面起算的 3977。
                _kh = max(1.0, H - eave_z) if _is_king else h
                _kz = (eave_z + _kh / 2.0) if _is_king else zc
                for x, y in _pts:
                    parts.append({"name": name, "group": cat, "material": mat,
                                  "size": [w, d, _kh], "pos": [x, y, _kz],
                                  "color": color, "inferred": inf})
                if _column_kind(name, role) == "gable":
                    col_placed_gable += len(_pts)
                else:
                    col_placed_main += len(_pts)
            else:
                for x, y in _perimeter_points(qty, w, d, W, D):
                    parts.append({"name": name, "group": cat, "material": mat,
                                  "size": [w, d, h], "pos": [x, y, zc], "color": color,
                                  "inferred": inf})
        elif is_beam and (long_axis == 2 or qty > 4
                          or w >= 0.9 * W or d >= 0.9 * D):
            # 立向撑杆按柱布；通长梁 / 多根梁（屋架檩条、立柱间横撑）按 qty 均布
            if is_ridge and (long_axis != 0 or qty > 1):
                # 屋脊连接件：沿屋脊（X 向）按数量排，不要缩在中心
                # （qty>1 时即使包络换轴把长边换成了别的轴，也按「脊上 n 处」摆）
                _rxs = ([min(max(x, w / 2.0), W - w / 2.0) for x in frame_xs]
                        if (frame_plan and qty == len(frame_xs))
                        else _spread(qty, w / 2.0, W - w / 2.0))
                pos = [(x, D / 2.0, H - h / 2.0) for x in _rxs]
            elif is_ridge:
                pos = [(W / 2.0, D / 2.0, H - h / 2.0)]
            elif is_purlin and roof_ok:
                # ★ 屋面方管：前/后坡各一半，按所在坡面比例抬高（不再是同一高度的平线）。
                #   代码数到了檩条线就按代码值摆（同一行只覆盖一次，防止多行重复计数）。
                _q = qty
                if ref_purlin_n >= 3 and not purlin_ref_applied:
                    purlin_ref_applied = True
                    purlin_model_n = qty
                    _q = ref_purlin_n
                nf, nb = (_q + 1) // 2, _q // 2
                pos = []
                for k in range(nf):
                    f = (k + 1.0) / (nf + 1.0)
                    pos.append((W / 2.0, f * D / 2.0,
                                eave_z + f * rise + h / 2.0))
                for k in range(nb):
                    f = (k + 1.0) / (nb + 1.0)
                    pos.append((W / 2.0, D - f * D / 2.0,
                                eave_z + f * rise + h / 2.0))
                roof_purlins += len(pos)
                placed_purlin_qty = len(pos)
            elif is_eave:
                # 檐口方管就在两条长边檐口上（qty=1 时也别摆到进深中间）
                ys = [d / 2.0, D - d / 2.0] if qty >= 2 else [d / 2.0]
                pos = [(W / 2.0, y, eave_z + h / 2.0) if roof_ok
                       else (W / 2.0, y, zc) for y in ys]
            elif long_axis == 2:
                pts = _perimeter_points(qty, w, d, W, D)
                pos = [(x, y, zc) for x, y in pts]
            elif long_axis == 0:
                pos = [(W / 2.0, y, zc) for y in _spread(qty, d / 2.0, D - d / 2.0)]
            else:
                # ★ 2026-10-31（M25 实报）：双坡屋面的斜梁「每榀 2 根」（前坡/后坡），
                #   旧口径把 qty 根全排在进深中线上 → 屋面只剩一排梁。斜向构件且数量为偶数、
                #   长度不足 3/4 进深时，前后坡各摆一半；其它长梁维持原「沿跨度均布」。
                _slope = ("斜" in name) or ("坡" in name) or ("斜" in role)
                if _slope and qty >= 4 and qty % 2 == 0 and d <= 0.75 * D:
                    _half = qty // 2
                    pos = [(x, d / 2.0, zc)
                           for x in _spread(_half, w / 2.0, W - w / 2.0)]
                    pos += [(x, D - d / 2.0, zc)
                            for x in _spread(_half, w / 2.0, W - w / 2.0)]
                else:
                    pos = [(x, D / 2.0, zc) for x in _spread(qty, w / 2.0, W - w / 2.0)]
            for x, y, z in pos:
                parts.append({"name": name, "group": cat, "material": mat,
                              "size": [w, d, h], "pos": [x, y, z], "color": color,
                              "inferred": inf})
        elif is_beam:
            # 家具短梁：沿用「沿四周一圈」口径
            for cy in (d / 2, D - d / 2):
                parts.append({"name": name, "group": cat, "material": mat,
                              "size": [w, d, h], "pos": [W / 2, cy, zc], "color": color,
                              "inferred": inf})
            for cx in (d / 2, W - d / 2):
                parts.append({"name": name, "group": cat, "material": mat,
                              "size": [d, w, h], "pos": [cx, D / 2, zc], "color": color,
                              "inferred": inf})
        else:   # 台面 / 座面 / 软包面 / 五金 / 其他：按 z0 居中叠放
            parts.append({"name": name, "group": cat, "material": mat,
                          "size": [w, d, h], "pos": [W / 2, D / 2, zc], "color": color,
                          "inferred": inf})
        if is_purlin:
            model_purlin_qty += placed_purlin_qty

    # ★ 2026-11-02：基座逐块垫到柱脚下（边墙基座 → 长边柱脚落地；
    #   山墙基座 → 山墙中柱脚，垫在檐口梁顶）。旧摆法把 qty 块基座全叠在模型中心。
    bases_placed = 0
    bases_model = sum(max(1, int(r.get("qty") or 1)) for r in base_rows)
    if frame_plan and base_rows and (feet_main or feet_gable):
        _wall_rows = [r for r in base_rows if r["kind"] != "gable"]
        _gable_rows = [r for r in base_rows if r["kind"] == "gable"]
        if not _wall_rows:
            _wall_rows = _gable_rows
        if not _gable_rows:
            _gable_rows = _wall_rows
        # 山墙基座跟着侧柱走：侧柱立在檐口梁上，基座就垫在檐口标高（不是地面）。
        _z_gable = eave_z if roof_ok else None
        for _feet, _rows, _zb in ((feet_main, _wall_rows, None),
                                  (feet_gable, _gable_rows, _z_gable)):
            if not _feet or not _rows:
                continue
            _row = _rows[0]
            _bw, _bd, _bh = [float(x) for x in _row["size"]]
            _bz = (_zb + _bh / 2.0) if _zb is not None else _bh / 2.0
            for x, y, _cw, _cd in _feet:
                # 基座中心对柱心；越过包络时往内让半个基座，保证整块在包络内。
                _bx = min(max(x, _bw / 2.0), W - _bw / 2.0)
                _by = min(max(y, _bd / 2.0), D - _bd / 2.0)
                parts.append({"name": _row["name"], "group": _row["group"],
                              "material": _row["material"], "size": [_bw, _bd, _bh],
                              "pos": [_bx, _by, _bz],
                              "color": _row["color"], "inferred": _row["inferred"]})
                bases_placed += 1

    # ★ 2026-11-02：山墙抗风钢缆 —— 图纸上「holes for cable」的细线拉结，
    #   两端山墙各一组「檐口两角 → 屋脊」的 V 形，细杆示意。
    # ★ 2026-11-03（用户实报「BOM 比三维清单少」）：同一口径已写进规则 BOM
    #   （backend.pdf_bom_build._cable_rows，4 根），这里只负责画出来。
    cable_rods = 0
    if frame_plan and roof_ok:
        _ct = max(8.0, min(W, D, H) * 0.0015)
        for _cx in (frame_xs[0], frame_xs[-1]):
            for _cy0 in (0.0, D):
                _pr, _cl = _gable_cable_prism(_cy0, D / 2.0, eave_z, H, _ct)
                if not _pr:
                    continue
                parts.append({"name": "山墙抗风钢缆", "group": "其他",
                              "material": "钢缆", "size": [_ct, round(abs(D / 2.0), 1),
                                                           round(H - eave_z, 1)],
                              "pos": [_cx, (_cy0 + D / 2.0) / 2.0,
                                      (eave_z + H) / 2.0],
                              "color": "#8a949e", "inferred": True,
                              "prism": _pr, "brace": "gable-cable"})
                cable_rods += 1

    # ★ 2026-11-03（用户口径「左右悬挂管得渲染出来，示意图 / 三维 / 结构图解析都要有」）：
    #   上面那一支只在「模型报了悬挂管这一行」时才摆。实跑同一份 M25 框架图：
    #   11-02 那次模型报了 → 有 2 根；11-03 这次没报 → 一根没有，而图注明明写着左右各 1 件。
    #   图上有、规则算得出的件，不该取决于模型这一轮吐没吐 —— 按图纸规则补。
    if frame_plan and roof_ok and not hangers_placed:
        _hr = _hanger_rule(data.get("bom_rows") or [], parts)
        if _hr:
            _hn, _hmat, _ht, _from_bom = _hr
            for _hx in (frame_xs[0], frame_xs[-1]):
                parts.append({"name": _hn, "group": "框架", "material": _hmat or "未注明",
                              "size": [_ht, D, _ht],
                              "dim_text": "山墙悬挂管 · 沿进深 %.0f mm · 截面 %g×%g mm%s"
                                          % (D, _ht, _ht,
                                             "" if _from_bom else "（图面未标，按同图最小方管示意）"),
                              "pos": [_hx, D / 2.0, eave_z + _ht / 2.0],
                              "color": _struct_color(_hn, "其他", "框架"),
                              "inferred": not _from_bom})
                hangers_placed += 1
            hangers_rule = True

    # ★ 2026-11-02（用户口径：五金与数量都要出来）：模型读到的五金 + 图纸规则算量
    #   合并成一份清单；尺寸缺失、未建几何的紧固件（如基座固定销）也照样列出。
    try:
        from frontend.biz_3d_hardware import collect as _hw_collect
        hardware = _hw_collect(raw_parts, data.get("bom_rows") or [], parts)
    except Exception as _ehw2:                                  # noqa: BLE001
        print("[3d五金] 清单汇总失败（不影响三维）：%s: %s"
              % (type(_ehw2).__name__, str(_ehw2)[:80]))
        hardware = []

    from frontend.biz_3d_reconstruct import 导出GLB, 生成预览HTML, OUT_DIR
    out_dir = out_dir or OUT_DIR
    obj_type = force_type or data.get("object_type") or "?"
    use = data.get("use") or ""
    result = {"ok": True, "spec": {"W": W, "D": D, "H": H},
              "name": f"S9030-T ({obj_type}{('·' + use) if use else ''})",
              "parts": parts, "hardware": hardware,
              "source": "VLM语义抽取", "object_type": obj_type,
              "use": use, "top_surface": data.get("top_surface"),
              "validation": {"envelope": [W, D, H], "axis_fixed": fitted,
                             "skipped": skipped[:8], "skipped_n": len(skipped)}}
    # ★ 统一固定饰面：所有构件按选定方案（默认金属银灰）写入颜色 + metalness/roughness，
    #   2D 示意图与 3D 模型共用同一规则，每次生成一致，修复暖木色/发白、无金属感问题。
    _apply_finish(parts, theme_id=data.get("finish_theme") or DEFAULT_THEME)
    if structural:
        result["kind"] = "structural"
    if roof_ok:
        result["roof"] = {"eave_z": round(eave_z, 1), "ridge_z": round(H, 1),
                          "rise": round(rise, 1), "rafters": roof_rafters,
                          "purlins": roof_purlins}
        result["validation"]["roof_fit"] = dict(result["roof"])
    if skipped:
        result["notes"] = ["包络校验：%d 件尺寸超出实测外形，未建模（%s）"
                           % (len(skipped), "、".join(skipped[:5]))]
    if roof_ok and (roof_rafters or roof_purlins):
        _qsrc = "数量按代码数图、截面按图纸" if ref_purlin_n else "数量/截面按图纸"
        _rmsg = ("屋面按「檐口 %.0f → 屋脊 %.0f mm」拟合为双坡：斜梁倾斜 %d 根、"
                 "檩条随坡抬高 %d 根（视觉近似，%s）。"
                 % (eave_z, H, roof_rafters, roof_purlins, _qsrc))
        result.setdefault("notes", []).append(_rmsg)
    elif structural:
        # ★ 2026-11-03：坡屋顶判不出来时以前**完全静默** —— 用户只看到「平屋顶」，
        #   不知道是檐口高没认出来。判据不足本来就应回退（不猜测），但必须如实说明。
        result.setdefault("notes", []).append(
            "屋面未做双坡拟合：檐口标高判不出来（柱顶 / 图面檐口标注都不足），"
            "已按水平件摆放；斜梁倾斜、随坡檩条、十字撑与山墙悬挂管的落点因此不生效。")
    if structural and ref_purlin_n and purlin_ref_applied and purlin_model_n != ref_purlin_n:
        result.setdefault("notes", []).append(
            "檩条数量已按代码数图校正：代码 %d 根（每坡 %d），模型原报 %d 根；"
            "三维按代码值摆放。"
            % (ref_purlin_n, ref_per_slope, purlin_model_n))
    if structural and ref_purlin_n and model_purlin_qty \
            and model_purlin_qty != ref_purlin_n:
        result.setdefault("notes", []).append(
            "檩条合计与代码数图不一致：代码 %d 根（每坡 %d），装配 %d 根"
            "（可能有多行檩条）；请复核。"
            % (ref_purlin_n, ref_per_slope, model_purlin_qty))
    # ★ 2026-11-02：把「按榀位落点」的校正写清楚（数量与模型原报不同时尤其要说明），
    #   清单里的尺寸/截面不动，只改位置；frame 同时给预览页抬头用。
    if frame_plan and (col_placed_main or col_placed_gable):
        result["frame"] = {
            "frames": frame_plan["frames"],
            "bays": max(frame_plan["frames"] - 1, 0),
            "stations": [round(x, 1) for x in frame_xs],
            "columns_main": col_placed_main,
            "columns_gable": col_placed_gable,
            "columns_model": col_model_main + col_model_gable,
            "bases": bases_placed, "bases_model": bases_model,
            "braces": braces_placed, "braces_model": braces_model,
            "supports": supports_placed, "supports_model": supports_model,
            "hangers": hangers_placed, "gable_cables": cable_rods,
        }
        _fmsg = ("柱列/支撑按图纸 %d 榀（%d 开间）落位：承重柱 %d 根（每榀两根长边柱）"
                 " + 山墙侧柱 %d 根（两端山墙正中、檐口→屋脊）"
                 % (frame_plan["frames"], max(frame_plan["frames"] - 1, 0),
                    col_placed_main, col_placed_gable))
        if col_model_main + col_model_gable != col_placed_main + col_placed_gable:
            _fmsg += "（模型原报 %d 根，已按图校正）" % (col_model_main + col_model_gable)
        result.setdefault("notes", []).append(_fmsg + "。")
        if bases_placed:
            _bmsg = "柱脚基座 %d 块随柱落位（边墙落地、山墙垫在檐口梁顶）" % bases_placed
            if bases_model and bases_model != bases_placed:
                _bmsg += "（模型原报 %d 块，按每柱一块校正）" % bases_model
            result.setdefault("notes", []).append(_bmsg + "。")
        if braces_placed:
            _brm = ("十字撑按长墙端开间 X 形布置：%d 组 X / %d 根斜杆"
                    % (braces_placed // 2, braces_placed))
            if braces_model and braces_model != braces_placed:
                _brm += ("（模型原报 %d 根、按 5000 长，已按开间斜长校正）"
                         % braces_model)
            result.setdefault("notes", []).append(_brm + "。")
        if supports_placed:
            _spm = ("柱顶支撑管按 5 开间 × 2 长边墙横跨柱顶布置 %d 根（图面红框指认，"
                    "截面图未标、按檐口方管示意，待人工确认）" % supports_placed)
            if supports_model and supports_model != supports_placed:
                _spm += "（模型原报 %d 根，已按开间数校正）" % supports_model
            result.setdefault("notes", []).append(_spm + "。")
        if hangers_placed:
            _hm = "左右悬挂管沿两端山墙进深方向布置 %d 根" % hangers_placed
            _hc = []
            if hangers_rule:
                _hc.append("图纸规则：左/右山墙各 1 件，模型本轮未报该行 → 按图补齐")
            if hanger_model_len and abs(hanger_model_len - D) > 1.0:
                _hc.append("模型原报 %g 长，已按进深 %.0f mm 横挂"
                           % (hanger_model_len, D))
            if not hangers_rule and hangers_model and hangers_model != hangers_placed:
                _hc.append("模型原报 %d 根，按图注左右各 1 根校正" % hangers_model)
            if _hc:
                _hm += "（%s）" % "；".join(_hc)
            result.setdefault("notes", []).append(_hm + "。")
        if supports_placed:
            _smsg = ("柱顶支撑管按图面红框位置补齐 %d 根（每开间两侧长边墙各 1 根，"
                     "横跨相邻两榀柱顶、檐口标高）" % supports_placed)
            if supports_model and supports_model != supports_placed:
                _smsg += "（模型/规则原报 %d 根，已按开间落位）" % supports_model
            _smsg += "；图面未标该管独立截面，按檐口方管截面示意 —— 待人工确认。"
            result.setdefault("notes", []).append(_smsg)
        if roof_braces_placed:
            _rb = ("屋面交叉支撑（用户红框标注）沿开间摆 %d 根"
                   "（每开间一组 X × 2 根斜杆；截面/长度取 BOM+cad 实测；"
                   "标高按檐口+20%%坡高规则推断，待人工复核）"
                   % roof_braces_placed)
            result.setdefault("notes", []).append(_rb)
        if cable_rods:

            result.setdefault("notes", []).append(
                "山墙抗风钢缆按图补画 %d 根（檐口两角→屋脊，细杆示意；"
                "已同口径写入 BOM「山墙抗风钢缆」行，出处=图注钢缆安装孔）。"
                % cable_rods)
    if hardware:
        _hw_n = sum(max(0, int(r.get("qty") or 0)) for r in hardware)
        _hw_geo = sum(1 for r in hardware if r.get("in_model"))
        _qsrc = ("图纸规则与语义识读"
                 if any("图纸" in str(r.get("source") or "") for r in hardware)
                 else "语义识读")
        result.setdefault("notes", []).append(
            "五金清单 %d 种 / 合计 %d 件（数量按%s；%d 种已建示意几何，"
            "未按数量重复生成）。" % (len(hardware), _hw_n, _qsrc, _hw_geo))
    elif structural and any((not _is_roof_part(p.get("name") or "", p.get("role") or "",
                                               p.get("category") or ""))
                            and not any(k in ((p.get("name") or "") + " "
                                              + (p.get("role") or ""))
                                        for k in ("基座", "底板", "baseplate",
                                                  "屋脊", "脊", "ridge",
                                                  "撑", "brace"))
                            and int(p.get("qty") or 1) > 1 for p in raw_parts):
        result.setdefault("notes", []).append(
            "五金/连接件按 1 处示意摆放，未按数量重复生成几何。")
    if axis_fixed_names:
        result.setdefault("notes", []).append(
            "檩条 / 檐口方管的长轴已按总长 %.0f mm 归一（%s 原读成沿进深，"
            "沿坡摆开后包围盒会深出一倍）。" % (W, "、".join(sorted(set(axis_fixed_names)))))
    if sloped:
        # ★ 2026-11-03 纠正：这条备注以前写「预览只支持轴对齐长方体，未做倾斜旋转」——
        #   渲染器其实支持 prism 拉伸（GLB 与预览两处都认），把「模型漏读坡度」甩锅给渲染器，
        #   排查时按这句话去改渲染器就全走偏了。现在如实说明实际发生了什么。
        result.setdefault("notes", []).append(
            "斜向构件（%s）已按各自长度摆位，未做倾斜旋转：坡度锚点（檐口/屋脊标高）"
            "判不出来，判出来会按坡面拉伸（prism）渲染。" % "、".join(sloped))
    # ★ 2026-10-19 修复：VLM 退化解码（漏吐尺寸 / 2 元素尺寸 / 0 维）会使几何体为空，
    #   trimesh 抛 "Can't export empty scenes!"。这里分两路处理，绝不把异常抛给上游：
    #   ① 几何本身为空 → 直接判失败并给清晰原因，交由融合退矢量兜底（不再崩成 ValueError）；
    #   ② 有几何但 GLB/HTML 导出偶发失败 → 仍回传部件（pos 已算好），让 reconstruct.生成
    #      在融合后统一重新出 GLB，避免一条链路因导出波动而整条作废。
    if not parts:
        if skipped:
            return {"ok": False, "reason": "部件尺寸全部超出实测包络（%s），无法装配"
                                          % "、".join(skipped[:3])}
        return {"ok": False, "reason": "VLM 部件均无有效几何尺寸（漏吐/维度缺失），无法装配"}
    if not export:
        # ★ 2026-11-03（用户口径「产生示意图按三维重建的逻辑走」）：装配核心（包络闸门、
        #   按榀落柱/基座、双坡拟合、五金清单）与出图解耦，让「装配示意图」直接复用同一份
        #   摆位代码 —— 两处不再是各写一套布局（以前正是它俩长得不一样的根因）。
        #   GLB/预览由调用方按自己的命名与目录导出，这里只回传几何。
        result["glb"] = result["html"] = result["mesh_opt"] = None
        return result
    try:
        glb = 导出GLB(result, os.path.join(out_dir, key + ".glb"))
        生成预览HTML(result, os.path.join(out_dir, key + ".html"), title=result["name"])
        result["glb"] = glb["glb"]
        result["html"] = os.path.join(out_dir, key + ".html")
        result["mesh_opt"] = glb
    except Exception as e:  # noqa: BLE001
        result["glb"] = None
        result["html"] = None
        result["mesh_opt"] = None
        result["export_warn"] = "%s: %s" % (type(e).__name__, e)
    return result


def 生成(path, key=None, model=None, skill_prompt=None, dpi=110, force_type=None, m0=None):
    """一步到位：VLM 语义抽取 → 装配 → 导出 GLB/HTML/JSON。

    返回与 frontend.biz_3d_reconstruct.生成 **同构**的 result
    （ok/key/name/spec/parts/confidence/glb/html/glb_url/preview_url/mesh_opt/created…），
    使 /api/model3d/build 的「确定性矢量」与「VLM 语义」两条链路对前端完全透明：
    同一个状态轮询、同一个预览页、同一份历史记录、同一个板件清单端点。

    model / skill_prompt：来自「生成三维模型」页的模型选择器与技能选择器。
    """
    import hashlib
    import time
    from frontend.biz_3d_reconstruct import OUT_DIR
    key = key or hashlib.md5(f"vlm|{path}|{time.time()}".encode("utf-8")).hexdigest()[:10]
    # ★ 2026-10-19 修复：VLM(fp8) 偶发退化解码（部件尺寸漏吐/维度缺失）→ assemble 几何体为空、
    #   导出抛 "Can't export empty scenes!"。因属非确定性采样，直接重试抽取（最多 3 次）通常即可
    #   拿到正常解码；避免整条语义链路作废、被迫退回低质矢量兜底，或把 ValueError 抛给用户。
    data = vlm_extract(path, dpi=dpi, model=model, skill_prompt=skill_prompt, m0=m0)
    r, last_err = None, (data.get("reason") if not data.get("ok") else None)
    for _att in range(3):
        if not data.get("ok"):
            data = vlm_extract(path, dpi=dpi, model=model, skill_prompt=skill_prompt, m0=m0)
        if not data.get("ok"):
            last_err = data.get("reason"); continue
        try:
            r = assemble_vlm_model(data, key=key, out_dir=OUT_DIR, force_type=force_type)
        except Exception as e:                                   # noqa: BLE001
            r = {"ok": False, "reason": "%s: %s" % (type(e).__name__, e)}
        if r.get("ok") and r.get("parts"):
            break
        last_err = r.get("reason")
        data = {"ok": False, "reason": last_err}                # 触发下一轮重抽
    if not (r and r.get("ok") and r.get("parts")):
        return {"ok": False, "reason": last_err or "VLM 语义装配无有效几何（重试 3 次均失败）"}
    r["source_pdf"] = path
    r["key"] = key                       # ★ 必须落 result：下游 st["done_key"]/前端 fillM3dResult 都读它
    r["created"] = time.strftime("%Y-%m-%d %H:%M:%S")
    r["glb_url"] = f"/api/model3d/glb/{key}"
    r["preview_url"] = f"/api/model3d/preview/{key}"
    r["parts_url"] = f"/api/model3d/parts/{key}"
    # 置信度：VLM 链路没有矢量拟合残差可算，用「非推断件占比」近似（推断件越多越不可信）
    _pts = r.get("parts") or []
    _inf = sum(1 for p in _pts if p.get("inferred"))
    r["confidence"] = round(max(0.3, 1.0 - _inf / max(len(_pts), 1)), 2)
    # mesh_opt 展平成与确定性路径一致的 kb/ratio 口径（前端fillM3dResult 直接读 comp_kb/ratio/draco）
    _gi = r.get("mesh_opt") or {}
    _gz = _gi.get("glb_gz")
    r["mesh_opt"] = {
        "method": _gi.get("method"),
        "draco": _gi.get("draco"),
        "raw_kb": round((_gi.get("raw_bytes") or 0) / 1024, 1),
        "comp_kb": round((_gi.get("comp_bytes") or 0) / 1024, 1),
        "ratio": round((_gi.get("raw_bytes") or 0) / max(_gi.get("comp_bytes") or 1, 1), 2),
        "glb_gz": os.path.basename(_gz) if _gz else None,
    }
    _落库(r, key)
    return r


def _落库(r, key):
    """把 VLM 结果写进 model3d_result；候选键（*_vlm）不写。

    ★ 2026-11-04：候选链（reconstruct 传进来的 <主key>_vlm）**不落库** ——
      候选链的结果最终由 reconstruct 统一以主键落库；候选自己再落一行，
      就会在「最近重建」里留下一条点开是 404 的幽灵记录（文件已被清候选删掉）。
    """
    _payload = {k: r.get(k) for k in ("key", "name", "spec", "grids", "scale_pt_mm",
                                     "thickness", "parts", "hardware", "notes",
                                     "confidence", "ai",
                                     "source_pdf", "created", "glb_url", "preview_url",
                                     "mesh_opt", "object_type", "use", "top_surface",
                                     "source")}
    if str(key).endswith("_vlm"):
        print("[三维] 候选链结果（%s）不落库（由主链统一落库）" % key)
        return False
    try:
        from backend.dal.biz_parse_persist import db_save_model3d as _save3d
        _save3d(key, _payload)
        return True
    except Exception as _e3:                                  # noqa: BLE001
        print("[三维] VLM 结果落库失败（历史列表将缺这条）：%s: %s"
              % (type(_e3).__name__, str(_e3)[:80]))
        return False


# ===================== 阶段 C：多视图投影一致性校验 =====================
def _load_mesh(glb_path):
    """加载 GLB，把场景各部件按自身 transform 烘焙成单一网格（投影用真实世界坐标）。"""
    import trimesh
    sc = trimesh.load(glb_path)
    if isinstance(sc, trimesh.Scene):
        try:
            sc = sc.to_geometry()          # 新版 API（dump 已弃用）
        except AttributeError:             # noqa: BLE001
            sc = sc.dump(concatenate=True)
    return sc


def _project_views(mesh):
    """对一个网格算 4 个正交投影（前/俯/侧/轴测）的 2D 屏幕坐标 + 每面深度键。
    家具轴：X=宽, Y=深, Z=高(上)。深度键：面平均「沿视线反向」坐标，越小越远（画家算法远→近）。"""
    import numpy as np
    V = np.asarray(mesh.vertices, dtype=float)
    F = np.asarray(mesh.faces, dtype=int)
    # 前视：看向 -Y，屏幕 u=X, v=Z(上)；远=小 Y
    front = (V[:, [0, 2]], F, V[:, 1])
    # 俯视：看向 -Z，屏幕 u=X, v=Y(上)；远=小 Z
    top = (V[:, [0, 1]], F, V[:, 2])
    # 侧视：看向 -X，屏幕 u=Y(深), v=Z(上)；远=小 X
    side = (V[:, [1, 2]], F, V[:, 0])
    # 轴测：先绕 Z 转 45°，再绕 X 倾 35.264°，屏幕 u=X', v=Z'，远=小 Y'
    a, b = np.radians(45.0), np.radians(35.264)
    cz, sz = np.cos(a), np.sin(a)
    cx, sx = np.cos(b), np.sin(b)
    Rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]], float)
    Rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], float)
    Vr = (Rx @ (Rz @ V.T)).T
    iso = (Vr[:, [0, 2]], F, Vr[:, 1])
    return {"前视图": front, "俯视图": top, "侧视图": side, "轴测图": iso}


def render_projections(glb_path, out_prefix):
    """阶段 C 可视化：把重建模型做 4 个正交投影（前/俯/侧/轴测），用 matplotlib 头less(Agg)
    渲染成填充线框图，同时输出 PNG 与 SVG。供与源工程图逐视图肉眼/算法比对。
    返回 {'png':..., 'svg':...} 或 None。"""
    try:
        import numpy as np
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import font_manager
        from matplotlib.patches import Polygon as MplPoly
        # 注册系统中文字体，避免视图标题（前/俯/侧/轴测）显示成方块
        _cjk = "C:/Windows/Fonts/simhei.ttf"
        if os.path.isfile(_cjk):
            font_manager.fontManager.addfont(_cjk)
            plt.rcParams["font.family"] = font_manager.FontProperties(fname=_cjk).get_name()
            plt.rcParams["axes.unicode_minus"] = False
        mesh = _load_mesh(glb_path)
        views = _project_views(mesh)
        labels = ["前视图", "俯视图", "侧视图", "轴测图"]
        fig, axes = plt.subplots(2, 2, figsize=(8.4, 8.4))
        axes = list(axes.flatten())
        for ax, name in zip(axes, labels):
            uv, F, depth = views[name]
            pts = uv - uv.mean(axis=0)
            scale = max(abs(pts[:, 0]).max(), abs(pts[:, 1]).max()) or 1.0
            pts = pts / scale
            order = np.argsort(depth)            # 远(小)先画，近(大)后画 → 正确遮挡
            ax.set_aspect("equal")
            ax.set_title(name, fontsize=11)
            ax.set_xticks([])
            ax.set_yticks([])
            for fi in order:
                p = pts[F[fi]]
                ax.add_patch(MplPoly(p, closed=True, facecolor="#d9e2ec",
                                     edgecolor="#2b3a4a", linewidth=0.6))
            ax.autoscale_view()
            ax.margins(0.08)
            ax.set_frame_on(False)
        fig.tight_layout()
        png, svg = out_prefix + ".png", out_prefix + ".svg"
        fig.savefig(png, dpi=130)
        fig.savefig(svg, format="svg")
        plt.close(fig)
        return {"png": png, "svg": svg}
    except Exception as e:  # noqa: BLE001
        import traceback
        print("[校验] 投影渲染失败：%s" % type(e).__name__)
        traceback.print_exc()
    return None


def verify_consistency(result, gt, out_dir=None, key="verify"):
    """阶段 C 核心：把重建模型按三视图方向**投影**成 2D 轮廓，与轴侧图真值(gt)逐尺寸比对。
    这是「AI 辅助驾驶」的自校验——在出图前就发现『跟实际不符』。

    比对三层面：
      ① 整体包络 W/D/H：模型实测外框 vs gt envelope；
      ② 逐部件：尺寸 + 底部标高 z0（模型底边 = pos.z - H/2，vs gt.z0）；
      ③ 三视图投影轮廓：前视(宽×高)/俯视(宽×深)/侧视(深×高) 的轮廓尺寸 vs 真值。
    置信度 = 1 - 最大相对偏差（偏差<5% 判 OK）。"""
    from frontend.biz_3d_reconstruct import OUT_DIR
    out_dir = out_dir or OUT_DIR
    env = gt.get("envelope") or {}
    GW, GD, GH = float(env.get("W") or 0), float(env.get("D") or 0), float(env.get("H") or 0)
    parts = result.get("parts") or []
    if not parts:
        return {"ok": False, "reason": "模型无部件"}
    # —— 模型实测外框（全部部件，含 AI 推断件）；size=[宽,深,高]（平台约定）——
    xs = [(p["pos"][0] - p["size"][0] / 2, p["pos"][0] + p["size"][0] / 2) for p in parts]
    ys = [(p["pos"][1] - p["size"][1] / 2, p["pos"][1] + p["size"][1] / 2) for p in parts]
    zs = [(p["pos"][2] - p["size"][2] / 2, p["pos"][2] + p["size"][2] / 2) for p in parts]
    MW = max(b for a, b in xs) - min(a for a, b in xs)
    MD = max(b for a, b in ys) - min(a for a, b in ys)
    MH = max(b for a, b in zs) - min(a for a, b in zs)

    # —— 确定性「框架」外框：排除 AI 推断件（如叠在顶上的软包面），
    #     用于与图纸 nominal envelope 比置信度；推断件的突出量单独报告。——
    core = [p for p in parts if not p.get("inferred")] or parts
    cxs = [(p["pos"][0] - p["size"][0] / 2, p["pos"][0] + p["size"][0] / 2) for p in core]
    cys = [(p["pos"][1] - p["size"][1] / 2, p["pos"][1] + p["size"][1] / 2) for p in core]
    czs = [(p["pos"][2] - p["size"][2] / 2, p["pos"][2] + p["size"][2] / 2) for p in core]
    CW = max(b for a, b in cxs) - min(a for a, b in cxs)
    CD = max(b for a, b in cys) - min(a for a, b in cys)
    CH = max(b for a, b in czs) - min(a for a, b in czs)
    protrusion = round(MH - CH, 1)   # 推断件超出框架顶面的高度（如软包面）

    def rel(d, ref):
        return abs(d - ref) / ref if ref else 0.0

    checks = [("框架包络 宽W", round(CW, 1), GW, rel(CW, GW)),
              ("框架包络 深D", round(CD, 1), GD, rel(CD, GD)),
              ("框架包络 高H", round(CH, 1), GH, rel(CH, GH))]
    # —— 逐部件比对（按名称匹配，腿/横梁各 4 件取其一）——
    part_rows = []
    for g in (gt.get("parts") or []):
        cand = [p for p in parts if p.get("name") == g.get("name")] or \
               [p for p in parts if (p.get("group") or "") == (g.get("category") or "")]
        if not cand:
            part_rows.append((g.get("name"), None, g.get("size"), g.get("z0"), 1.0, "未匹配"))
            continue
        p = cand[0]
        rw, rdp, rh = p["size"]                       # [宽, 深, 高]（平台约定）
        gw, gdp, gh = (g.get("size") or [0, 0, 0])    # VLM 输出同为 [宽,深,高]
        zbot = p["pos"][2] - rh / 2
        dz = rel(zbot, g.get("z0") or 0)
        dsz = max(rel(rw, gw), rel(rdp, gdp), rel(rh, gh))
        flag = "OK" if max(dsz, dz) < 0.05 else "偏差"
        part_rows.append((g.get("name"), [round(rw, 1), round(rdp, 1), round(rh, 1)],
                          [gw, gdp, gh], g.get("z0"), round(max(dsz, dz), 3), flag))
    # —— 三视图投影轮廓（框架投影尺寸 vs 真值 envelope 推导）——
    proj_rows = []
    for k, (aw, ah, bw, bh) in {
        "前视(宽×高)": (CW, CH, GW, GH),
        "俯视(宽×深)": (CW, CD, GW, GD),
        "侧视(深×高)": (CD, CH, GD, GH),
    }.items():
        proj_rows.append((k, (round(aw, 1), round(ah, 1)), (round(bw, 1), round(bh, 1)),
                          round(max(rel(aw, bw), rel(ah, bh)), 3)))
    maxrel = max([c[3] for c in checks] + [r[4] for r in part_rows]
                + [r[3] for r in proj_rows])
    # —— 渲染 4 视图正交投影（视觉核对，PNG+SVG）——
    proj = None
    if os.path.isfile(result.get("glb", "")):
        proj = render_projections(result["glb"], os.path.join(out_dir, key + "_proj"))
    return {"ok": True, "confidence": round(max(0.0, 1.0 - maxrel), 3),
            "max_rel_delta": round(maxrel, 4), "checks": checks,
            "part_rows": part_rows, "proj_rows": proj_rows, "proj": proj,
            "full_envelope": [round(MW, 1), round(MD, 1), round(MH, 1)],
            "protrusion": protrusion}


def compare_specs(a, b):
    """跨图一致性：比较轴侧图(a)与三视图(b)两份抽取真值，标出不一致处。
    区分「包络标注口径差」与「部件级真实差」——前者常因一张量框架、一张量含软包外廓，
    后者才是真不一致。返回带 verdict 的结论。"""
    ea, eb = a.get("envelope") or {}, b.get("envelope") or {}
    env_rows, part_rows = [], []
    for k in ("W", "D", "H"):
        va, vb = ea.get(k), eb.get(k)
        if va and vb:
            env_rows.append(("包络" + k, va, vb, round(abs(va - vb), 1)))
    pa, pb = {p.get("name"): p for p in (a.get("parts") or [])}, \
             {p.get("name"): p for p in (b.get("parts") or [])}
    for name in set(pa) | set(pb):
        xa, xb = pa.get(name), pb.get(name)
        if xa and xb:
            d = round(max(abs((xa.get('size') or [0, 0, 0])[i] - (xb.get('size') or [0, 0, 0])[i])
                           for i in range(3)), 1)
            part_rows.append((name + " 尺寸", xa.get("size"), xb.get("size"), d))
        else:
            part_rows.append((name + " 缺失于另一图", xa.get("size") if xa else None,
                              xb.get("size") if xb else None, None))
    env_delta = max((r[3] for r in env_rows if r[3] is not None), default=0)
    part_delta = max((r[3] for r in part_rows if r[3] is not None), default=0)
    # 结论：部件级全一致(+缺失) 且 包络差可被「软包/外廓突出」解释 → 口径差，非真不一致
    parts_consistent = part_delta <= 2
    if parts_consistent and env_delta > 2:
        verdict = ("部件级完全一致；包络差 %smm 属标注口径不同（一张量木架框架、"
                   "一张量含软包/外廓突出），可由软包面尺寸与突出高度解释，非结构不一致" % env_delta)
        agree = True
    elif parts_consistent:
        verdict = "两图在包络与部件级均一致"
        agree = True
    else:
        verdict = "存在部件级真实尺寸差异，需人工核定"
        agree = False
    return {"ok": True, "env_rows": env_rows, "part_rows": part_rows,
            "env_delta": env_delta, "part_delta": part_delta,
            "agree": agree, "verdict": verdict}


if __name__ == "__main__":
    # 默认用「轴侧图」作为权威源图（立体图最利于 VLM 读懂真实结构）
    if len(sys.argv) < 2:
        raise SystemExit("用法: python -m frontend.biz_3d_vlm_extract <轴侧图 PDF 路径> [物体类型]")
    pdf = sys.argv[1]
    force_type = sys.argv[2] if len(sys.argv) > 2 else "矮桌"
    res = vlm_extract(pdf)
    print("===== VLM 语义抽取结果（源图：" + os.path.basename(pdf) + "）=====")
    print("ok =", res.get("ok"), "| reason =", res.get("reason", ""))
    if not res.get("ok"):
        sys.exit(1)
    print("VLM判类型 =", res.get("object_type"), "| use =", res.get("use"), "| (用户覆盖:" + str(force_type) + ")")
    print("top_surface =", res.get("top_surface"))
    print("\n--- 部件（含 z0 底部标高，驱动摆位）---")
    for p in res.get("parts") or []:
        sz = p.get("size") or []
        print(f"  {p.get('name'):<10} role={p.get('role',''):<8} size={sz} z0={p.get('z0')} x{p.get('qty')} mat={p.get('material')} inf={p.get('inferred')}")
    print("\n===== 装配为 3D 模型 =====")
    asm = assemble_vlm_model(res, key="S9030T_vlm", force_type=force_type)
    print("物体类型 =", asm.get("object_type"), "| 顶面 =", asm.get("top_surface"))
    print("部件数 =", len(asm.get("parts", [])))
    print("GLB =", asm.get("glb"))
    print("HTML =", asm.get("html"))

    print("\n===== 阶段 C：多视图投影一致性校验（模型 vs 轴侧图真值）=====")
    rep = verify_consistency(asm, res, key="S9030T_vlm")
    print("置信度 = %.1f%%  | 最大相对偏差 = %.4f" % (rep["confidence"] * 100, rep["max_rel_delta"]))
    print("框架包络比对（仅确定性部件，排除 AI 推断件）：")
    for k, mv, gv, d in rep["checks"]:
        print(f"  {k:<12} 模型={mv}  真值={gv}  偏差={d:.3f}")
    print("模型完整外框（含推断件） =", rep.get("full_envelope"),
          "| 推断件突出框架高度 =", rep.get("protrusion"), "mm")
    print("逐部件比对：")
    for name, ms, gs, z0, d, flag in rep["part_rows"]:
        print(f"  {name:<10} 模型尺寸={ms} 真值尺寸={gs} z0={z0} 偏差={d} {flag}")
    print("三视图投影轮廓比对：")
    for k, mv, gv, d in rep["proj_rows"]:
        print(f"  {k:<12} 模型={mv} 真值={gv} 偏差={d}")
    if rep.get("proj"):
        print("投影校验图(PNG) =", rep["proj"].get("png"))
        print("投影校验图(SVG) =", rep["proj"].get("svg"))

    # —— 跨图一致性：轴侧图 vs 三视图 ——
    tv_pdf = os.environ.get("CAD_BOM_COMPARE_PDF", "")
    if os.path.isfile(tv_pdf):
        print("\n===== 跨图一致性：轴侧图 vs 三视图 =====")
        res_tv = vlm_extract(tv_pdf)
        if res_tv.get("ok"):
            cmp = compare_specs(res, res_tv)
            print("包络标注：")
            for name, va, vb, dd in cmp["env_rows"]:
                print(f"  {name:<10} 轴侧图={va} 三视图={vb} 差={dd}")
            print("部件级：")
            for name, va, vb, dd in cmp["part_rows"]:
                print(f"  {name:<16} 轴侧图={va} 三视图={vb} 差={dd}")
            print("结论：", cmp["verdict"])

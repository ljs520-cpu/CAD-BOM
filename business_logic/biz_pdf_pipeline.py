# -*- coding: utf-8 -*-
"""biz_pdf_pipeline —— 单图纸主编排（process_one_pdf）+ Excel 导出（save_workbook）。

2026-10-20 自 business_logic/biz_bom_pipeline.py 拆出：BOM_HEADER（25 列，界面/ERP 共用）、
process_one_pdf（模式分流 cad/vlm → 识别 → 补缺 → 建树 → 落库）、save_workbook（分层 BOM 扁平化导出）。

2026-10-20 monolith split：正文自 business_logic/biz_bom_pipeline.py 按职责迁出，
门面 biz_bom_pipeline 保留全量同名 re-export，调用方无感。
"""
# 自举：直接 import 本模块（测试/工具）时项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


from business_logic import biz_vlm_parse as _zvlm
from common import cancel_ctx as _cx      # 2026-10-21：阶段间取消检查（ContextVar，免改签名）
from collections import defaultdict
from common.num_parse import money2 as _money2   # 2026-11-23 金额统一口径
import os
import re
import time
import json


def _group_parts_by_frame_products(parts, assemblies, frame_products):
    """按逐帧 VLM 的 frame_products 分组部件。

    优先用 **frame_idx**（缓存回放 / 产品前缀变化时仍然稳），没有 frame_idx
    才退回 product_prefix。返回 (multi, orphan_count)；multi 每项与
    cad_multi_product_parts 的返回结构兼容。
    """
    _fp = list(frame_products or [])
    if len(_fp) <= 1 or not parts:
        return [], 0
    by_pfx, by_frame = {}, {}
    for row in parts:
        _k = str(row.get("product_prefix") or row.get("product") or "").strip()
        by_pfx.setdefault(_k, []).append(row)
        _fi = row.get("frame_idx")
        if isinstance(_fi, int):
            by_frame.setdefault(_fi, []).append(row)
    asm_pfx, asm_frame = {}, {}
    for a in (assemblies or []):
        if not isinstance(a, dict):
            continue
        _k = str(a.get("product_prefix") or a.get("product") or "").strip()
        asm_pfx.setdefault(_k, []).append(a)
        _fi = a.get("frame_idx")
        if isinstance(_fi, int):
            asm_frame.setdefault(_fi, []).append(a)
    multi, used = [], set()
    for fpm in _fp:
        _fi = fpm.get("frame_idx")
        _k = str(fpm.get("product_prefix") or "").strip()
        gp = by_frame.get(_fi) if isinstance(_fi, int) else None
        ga = asm_frame.get(_fi, []) if isinstance(_fi, int) else None
        if not gp:
            gp = by_pfx.get(_k) or []
            ga = asm_pfx.get(_k) or []
        if not gp:
            continue
        for row in gp:
            used.add(id(row))
        multi.append({
            "drawing_no": str(fpm.get("drawing_no") or _k),
            "name": re.sub(r"\s+", " ", str(fpm.get("product_name") or "")).strip(),
            "material": "",
            "surface_treatment": "",
            "has_bom": True,
            "parts": gp,
            "assemblies": ga or [],
        })
    orphan = sum(1 for x in parts if id(x) not in used)
    return multi, orphan


def _extract_order_no(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_frame_map.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_extract_order_no", spy) 即生效
    （与引擎侧 _l_bset()._extract_order_no() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._extract_order_no(*_a, **_k)


def pdf_img_dir_for(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_frame_map.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "pdf_img_dir_for", spy) 即生效
    （与引擎侧 _l_bset().pdf_img_dir_for() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp.pdf_img_dir_for(*_a, **_k)


def export_to_dwg_img(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_ai_read.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "export_to_dwg_img", spy) 即生效
    （与引擎侧 _l_bset().export_to_dwg_img() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp.export_to_dwg_img(*_a, **_k)


def _cad_finalize_enrich(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_gap_fix.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_cad_finalize_enrich", spy) 即生效
    （与引擎侧 _l_bset()._cad_finalize_enrich() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._cad_finalize_enrich(*_a, **_k)


def _finalize_vlm_parse(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_vlm_finalize.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_finalize_vlm_parse", spy) 即生效
    （与引擎侧 _l_bset()._finalize_vlm_parse() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._finalize_vlm_parse(*_a, **_k)


def _count_rows(parts):
    """统一口径：分出行类型，返回 (部件行数, 派生材料行数)。

    ★ 口径规则（S24/S31/S32 三处"数部件"的唯一事实来源）：
      · **部件行** = 图纸识别出的实体构件（自制板件/钢管/外购铰链等），
        `category != "材料"` 且 `_selfmat != True`。S24 融合后、S28 派生前数它 = N；
      · **派生材料行** = S28「分析材料」从自制板件拆出来的基材/封边条/油漆，
        `category == "材料"` 且 `_selfmat == True`。这些是**计价用料行，不是新部件**。
    落库/建树的 parts 列表 = 部件行 + 派生材料行（长度 N+M），但对外说"部件数"必须恒为 N，
    不能把 M 条派生材料算进去——否则 S24=N、S31/S32=N+M 三个节点对不上。
    """
    n_part = n_mat = 0
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if p.get("category") == "材料" or p.get("_selfmat") is True:
            n_mat += 1
        else:
            n_part += 1
    return n_part, n_mat


def _render_bom_fallback(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_vlm_finalize.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_render_bom_fallback", spy) 即生效
    （与引擎侧 _l_bset()._render_bom_fallback() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._render_bom_fallback(*_a, **_k)


def _engine():
    """引擎依赖门面：委托 business_logic.biz_bom_pipeline._engine()。

    注入状态（m）只存在于门面一份（backend.engine_bom._l_bset 注入）；
    子模块不 import 门面顶层，避免 spec_from_file_location 双载时状态分裂。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._engine()


def _existing_parts_state(key):
    """直查库：这张图（含带/不带扩展名变体）**已有多少部件行**。

    返回 (has_parts: bool, n_records: int)：
      · has_parts —— 库里已有部件（parts_json 非空 或 cad_parse_parts 有行）
      · n_records —— 命中了几条 cad_parse_result 记录（0 = 库里本来就没这张图）
    查库异常 → (True, 0)：**不可知时按「有旧数据」处理**（保守：不动旧数据）。

    ★ 为什么要直查库（2026-10-26 用户实报事故）：
      「无锡26040271混油门单」0 部件，把此前 12 个部件的好数据清成了空。
      旧判据用 `db_load_parse(key)` 的 truthiness，而它一抛异常就被 except 吞成 None
      （=「库里没有」）→ 明明有 12 部件也被判成「没有」→ 误 purge 清光。
      这里改成**直查 + 异常保守**，不再依赖任何会吞异常的封装函数。
    """
    try:
        eng = _engine()._erp_engine()
        from sqlalchemy import text
        _ks = list(_engine().key_variants(key) or [key])
        n_rec = 0
        has = False
        with eng.connect() as c:
            for k in _ks:
                row = c.execute(text(
                    "SELECT parts_json FROM cad_parse_result WHERE pdf_name=:k"),
                    {"k": k}).first()
                if row is None:
                    continue
                n_rec += 1
                try:
                    pj = json.loads(row[0]) if row[0] else []
                except Exception:                                # noqa: BLE001
                    pj = []
                if isinstance(pj, list) and pj:
                    has = True
                try:                                            # 规范化表可能另有行
                    cnt = c.execute(text(
                        "SELECT COUNT(1) FROM cad_parse_parts WHERE pdf_name=:k"),
                        {"k": k}).scalar()
                    if int(cnt or 0) > 0:
                        has = True
                except Exception:                                # noqa: BLE001
                    pass
        return has, n_rec
    except Exception:                                            # noqa: BLE001
        return True, 0        # 不可知 → 保守：当作「有旧数据」，绝不覆盖


# 分层 BOM 表头（Excel 与 Gradio 界面共用同一定义，避免两处表头漂移）
# ★ 2026-10-12 用户口径：导出的 Excel 必须带「图号」列（部件/外购成品都按图号
#   精确对应，界面/ERP 对接都靠它）。插在「名称」之后、与导出 flatten() 各分支同步。
# ★ 2026-10-21：新增「ERP编码」列（紧贴「材质」之后，与 BOM 页列序一致），
#   flatten() 五个行分支同步插入，避免表头与数据错位。
# ★ 2026-10-21：新增「类型」列（part_type：方管/圆管/PLY18/银镜/木饰面/铰链…），
#   紧贴「材质」之前。以前图纸把构件类型写进「材质」列，把真材质（316L/Q235/多层板）
#   覆盖掉 → 计价查不到密度/单价、材料费静默记 0。现在两列分开（见 biz_part_type.py）。
BOM_HEADER = ["层级", "名称", "图号", "规格", "类型", "材质", "ERP编码", "形状", "自制/外购",
              "数量", "净用量(kg)", "毛用量(kg)",
              "用量单位", "用量", "采购单位", "采购量", "换算说明", "采购单价(元)",
              "材料费(元)", "工序/次数", "工时(h)", "人工费(元)", "小计(元)", "用量计算公式",
              "技术要求", "工艺要求"]


def process_one_pdf(pdf_path, mode, client, force=False, cancel_event=None,
                    progress_cb=None, frame_indices=None, zone_indices=None,
                    skill_prompt="", skill_target="", skill_ids=None):
    """处理单个 CAD PDF：识别 → 建树 → 缺口核对。返回 (product, parts, missing)。

    skill_prompt / skill_target：技能系统注入的提示词与落点。
    skill_ids：所选技能 id 列表（用于输出后按方法论机检，只告警不改写数据）。
      skill_target ∈ {vlm_pages, img_draw, genbom, any}；非空时才把 skill_prompt 应用到对应链路，
      不匹配当前 mode 的链路则忽略（保持默认提示词），避免张冠李戴。

    复用规则（省 API 调用费）：识别键 = **PDF 文件名**（不含扩展名）——
      · 库里已有该文件的解析结果 且 force=False → 直接读库用，**一次大模型都不调**；
      · 没有 / force=True → 正常识图，解析完自动落库，下次就能复用；
      · 界面里人工改过并保存的明细即为权威数据，之后一律以库里为准。
    2026-10-09：local / demo 模式已下线，可用模式只剩 vlm(PDF) / cad(DWG) / img(图片)。
    来源写在 product["parse_source"]："db:vlm" / "db:manual" / "vlm" / "cad" / "db:cad" / "img" / "db:img"。
    frame_indices / zone_indices：前台勾选的图框 / 大分区下标（cad 模式生效，见 CAD图层解析.analyze）。
    progress_cb(pct, stage)：可选回调，把阶段进度实时推给界面（2026-10-10 加，解决「进度太短/看不到」）。"""
    # ★ 2026-10-13 用户硬约束：解析必须 AI 辅助，且「解析开始就检查模型连通性，
    #   没成功不进行下一步」。所有模式（vlm/cad/img）统一走此门禁；缓存保证 web 层
    #   已探测过时这里不重复 ping。连不上直接抛错 → 调用方（web/CLI）据错误中止。
    # ★ 2026-10-29 性能优化：process_one_pdf 主函数里 _engine() 被调 50+ 次
    #   → 入口缓存一份 _m，全部子调用复用（消除约 50 次 sys.modules 查找）
    _m = _engine()
    # ★ 2026-11-19：引擎主流程起止落日志（worker 已开 run，这里补「引擎内部」视角）
    try:
        from common import run_log as _rl
        _rl.event("engine.start", ins={"path": str(pdf_path), "mode": mode,
                                        "force": bool(force)},
                  outs={"mode": mode})
    except Exception:                                    # noqa: BLE001
        _rl = None
    _ai_ok, _ai_detail = _m.check_vlm_online()
    if not _ai_ok and mode != "cad":
        raise RuntimeError("模型未连接，解析中止：" + _ai_detail)
    if not _ai_ok:
        # ★ 2026-12-02：CAD 模式放行——几何解析不依赖模型，语义层按 use_ai 降级
        print("[cad] 模型不可用（%s）→ 纯矢量解析继续，AI 语义层跳过" % _ai_detail)
    def _prog(pct, stage):
        if progress_cb:
            try:
                progress_cb(max(0, min(100, int(pct))), stage)
            except Exception:      # noqa: BLE001
                pass
    _prog(3, "准备中")
    # ★ P0 状态收口：product_name / product_no 是跨图纸残留回边（L4）。每轮解析入口先
    #   复位为空，由本轮各模式分支重新写入；读取点均有 parse_key / 空串兜底，复位不丢同轮值。
    #   静态配置（vlm/erp/overhead 等）不在此复位范围。
    try:
        _m.CONFIG["product_name"] = ""
        _m.CONFIG["product_no"] = ""
    except Exception:  # silent-by-design: 门面未暴露 CONFIG 时复位不阻断解析入口
        pass
    parse_src, parse_key, parse_dir = "", "", ""
    assumptions, data_gaps = None, None   # img 模式：模型给出的量化假设 / 人兜底缺口清单
    # ★ 2026-11-16（P0-2）：本轮解析审计（结果核对 + 技能机检）。仅 vlm 分支会填，
    #   其余模式保持空 dict —— 供收尾统一挂 product["audit"]。
    _vm_audit = {}
    _multi = []                           # cad 多产品：[{drawing_no,name,parts,assemblies}]，非多产品为空
    _vlm_req = {}                         # vlm/img 解析抽到的「图纸要求」，落库/挂产品树时填充
    tb_meta = {}                          # cad 标题栏元数据；非 DWG/DXF 的错误路径下不会赋值 → 先兜底
    _llog = []                            # 各模式解析日志收集器（genbom 分支 log=_llog.append 要用；
                                          #   cad 分支会就地重赋，故这里先给空列表兜底，避免 UnboundLocalError）
    # ★ 2026-10-17（性能 · 内容哈希复用）：同一份图纸（字节级 SHA1 相同）且未强制重跑
    #   → 跳过整个 VLM 识图，直接复用已落库的解析结果（省去数百秒模型调用，秒级返回）。
    #   与 2026-10-12「移除文件名缓存」不冲突：当时是为防「同名不同内容」给陈旧结果；
    #   此处按「内容字节」判同 —— 内容改了 digest 就变 → 仍走全新 AI 识图。force=True 一律重跑。
    #   开关：环境变量 CAD_BOM_CONTENT_REUSE=0 可关闭（退回每次重新识图）。
    parse_key = _m.parse_key_of(pdf_path)
    _reused = False
    parts = recognized = parse_dir = parse_src = None
    assumptions = data_gaps = None
    tb_meta = {}
    _vlm_req = {}
    _multi = []
    if (not force) and os.environ.get("CAD_BOM_CONTENT_REUSE", "1") != "0":
        try:
            _dig = _m.file_digest(pdf_path)
            _hit = _m.find_same_content(_dig) if _dig else None
        except Exception as _re:                               # noqa: BLE001
            _hit = None
            print(f"[复用] 指纹/索引读取失败（{type(_re).__name__}），退回重新识图")
        if _hit:
            _src_key, _payload = _hit
            if _src_key != parse_key:
                try:
                    _m.clone_parse_result(_payload, parse_key, pdf_path, _src_key)
                    print(f"[复用] 内容相同（SHA1 命中 {_src_key}）→ 克隆到本文件名，跳过 VLM 识图")
                except Exception as _ce:                       # noqa: BLE001
                    print(f"[复用] 克隆落库失败（{type(_ce).__name__}），仍用内存结果复用")
            else:
                print(f"[复用] 内容相同（SHA1 命中自身 {_src_key}）→ 跳过 VLM 识图，秒级复用")
            parts = _payload.get("parts") or []
            recognized = _payload.get("assemblies") or None
            parse_src = "db:" + str(_payload.get("source", "") or "vlm")
            parse_dir = _payload.get("img_dir", "") or ""
            assumptions = _payload.get("assumptions")
            data_gaps = _payload.get("data_gaps")
            # 复用结果带的「图纸要求」经 _vlm_req（vlm/img 尾部据此挂 requirements）回填，
            # 不再塞进 tb_meta（那是 cad 标题栏元数据，复用路径用不到）。
            _vlm_req = _payload.get("requirements") or {}
            tb_meta = {}
            _reused = True
    # ★ 2026-11-02（用户实报「PDF 走 vlm 还是没解析出想要的数据」）：
    #   旧逻辑猜出来的结构图结果（M25 实测 7 行全「外购」、数量全 1、截面全错）
    #   会被内容哈希一直复用 —— 用户点多少次「开始解析」都是同一份错数据。
    #   判定「单页无文字层结构图 + 旧结果没有任何『自制+截面规格』行」→ 放弃复用，
    #   继续走下面的结构图矢量捷径；其它图纸照旧复用（省 API 调用费的口径不变）。
    if _reused and mode == "vlm":
        try:
            from business_logic.biz_pdf_structural import reused_parts_conflict
            _stale = reused_parts_conflict(pdf_path, parts)
        except Exception as _re:                               # noqa: BLE001
            _stale = False
            print(f"[复用] 旧结果冲突判定跳过：{type(_re).__name__}")
        if _stale:
            print("[复用] 旧结果是通用 VLM 猜的骨架（无「自制+截面规格」行）"
                  "→ 放弃复用，改走结构图矢量链")
            _reused = False
            parts = recognized = parse_dir = parse_src = None
            assumptions = data_gaps = None
            tb_meta = {}
            _vlm_req = {}
    if not _reused and mode == "vlm":
        parse_key = _m.parse_key_of(pdf_path)
        _sm_name = ""          # ★ 结构图矢量捷径命中的产品名（标题栏确定性抽取）
        # ★ 2026-10-12：文件名缓存复用逻辑已移除（用户要求），但字节级内容哈希复用见上方 2026-10-17 块。
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("用户取消了解析")
        _prog(6, "渲染页面图片")
        t_r = time.time()
        imgs = _m.render_pdf(pdf_path,
                          pdf_img_dir_for(parse_key) if _m.CONFIG.get("save_images") else None)
        print(f"[渲染] 完成 {len(imgs)} 页（用时 {time.time()-t_r:.1f}s）")
        _cx.check_cancelled()      # 渲染期间用户可能已点取消 → 不再进入识图
        _prog(10, f"渲染完成，共 {len(imgs)} 页")
        # ★ 2026-10-17（Task3·解析提速/提准）：解析开始前确定性抽取标题栏 + 明细清单权威事实
        #   （图名/型号/比例/版本/图号/页号 + BOM 行列对齐原文，来自 PDF 文本层），注入 VLM
        #   提示词，让模型少读小字、少换算、qty/材料直接采用原文 → 更快更准。无文本层（扫描件）
        #   自动跳过，零风险。返回等长 list（无事实页为 None），按全局页号对齐。
        try:
            page_facts = _zvlm._extract_page_facts(pdf_path, len(imgs))
            _n_fact = sum(1 for _f in page_facts if _f)
            if _n_fact:
                print(f"[识图] 已确定性抽取 {_n_fact}/{len(imgs)} 页标题栏+明细清单权威事实（注入提示词）")
        except Exception as _fe:                           # noqa: BLE001
            page_facts = []
            print(f"[识图] 标题栏事实抽取跳过（{type(_fe).__name__}）")
        # ★ 2026-11-16（P1-2）：扫描件/无文本层 → 用「标题栏小任务」补权威事实。
        #   旧行为：无文本层页 page_facts 全 None → 提示词零事实，模型只能从小字硬读
        #   图名/型号/比例/订单号（扫描件错得最多的几项）。
        #   只补前 _FACTS_ONLY_MAX_PAGES 页（标题栏通常在首页/总图页），且只补「真无事实」的页，
        #   已有文本层事实的页不重复花钱；补出来的 facts 带 facts_source 标记，
        #   注入提示词时按「模型读图·仅供参考」降级措辞（不当 100% 权威）。
        try:
            page_facts = list(page_facts or [])
            if len(page_facts) < len(imgs):
                page_facts += [None] * (len(imgs) - len(page_facts))
            _blank = [i for i, _f in enumerate(page_facts)
                      if _f is None or not (_f.get("drawing_title") or _f.get("part_no")
                                            or _f.get("bom_rows"))]
            if _blank and client is not None:
                _cap = min(len(_blank), _zvlm._FACTS_ONLY_MAX_PAGES)
                _prog(12, f"扫描件标题栏补读（{_cap} 页）")
                for _i in _blank[:_cap]:
                    _cx.check_cancelled()
                    _fo = _zvlm.vlm_facts_only(imgs[_i], client)
                    if _fo:
                        page_facts[_i] = _fo
                print(f"[识图] 扫描件标题栏补读：{_cap} 页候选 → 事实页 "
                      f"{sum(1 for _f in page_facts if _f)}/{len(imgs)}")
        # silent-by-design: 取消信号必须原样上抛，不是吞错
        except InterruptedError:
            raise
        except Exception as _pfe:      # noqa: BLE001
            print(f"[识图] 扫描件标题栏补读跳过（{type(_pfe).__name__}）")
        # ★ 2026-10-17（P1#4·预分类）：封面/目录/纯说明页不送 VLM（按 other 占位）。
        #   判据来自文本层/矢量层（零模型成本）；无文本层（扫描件）一律保留，不能误杀。
        #   page_facts 与 imgs 等长，工程页判定取 f.get("engineering", True)。
        _keep = [bool((f or {}).get("engineering", True)) for f in (page_facts or [])]
        _sk = []          # ★ 2026-11-16（P1-3）：被预分类跳过的页（1-based），回退判据用
        if page_facts and not all(_keep):
            _sk = [i + 1 for i, k in enumerate(_keep) if not k]
            print(f"[预分类] {len(_sk)}/{len(imgs)} 页判为非工程页，跳过 VLM"
                  f"（按 other 占位）：第 {_sk} 页")
            _vimgs = [p for p, k in zip(imgs, _keep) if k]
            _vfacts = [f for f, k in zip(page_facts, _keep) if k]
        else:
            _vimgs, _vfacts = imgs, page_facts
        # ★ 2026-11-02（用户实报「PDF 走 vlm 还是没解析出想要的数据」）：
        #   单页结构图（无文字层 / 无明细清单的框架图）先走**确定性矢量链** ——
        #   图面事实（标题栏/截面表/图注/尺寸）+ 程序数檩条 → 规则建 BOM，
        #   再让 VLM 对着底部/侧边高清局部图复核。闸门不满足 / 建不出骨架
        #   → 原样走通用 vlm_parse_pages，行为与改动前完全一致。
        #   ★ 2026-11-02 续（用户实报「重启 + 强制识别后数量还是全 1」）：
        #     旧逻辑只要选了 vlm 页技能就不接管 —— 实测用户解析时带了一个
        #     target=vlm_pages 的技能，结构图又被整页识图读成 12 行、数量全 1。
        #     确定性规则（①②）优先级高于技能提示词（③）；技能仍作用于
        #     非结构图 / 闸门不满足的图纸，行为不变。
        _sm = None
        _slog = []
        try:
            from business_logic.biz_pdf_structural import try_structural_pdf
            _sm = try_structural_pdf(
                pdf_path, len(imgs), page_facts=page_facts,
                cfg=(_m.CONFIG.get("vlm") or {}), cancel_event=cancel_event,
                log=_slog,
                progress_cb=lambda _st, _fr=0.0, _tx="": _prog(
                    12 + int(45 * max(0.0, min(1.0, float(_fr)))),
                    "结构图矢量解析" + (("：" + str(_tx)) if _tx else "")))
        except Exception as _se:                                  # noqa: BLE001
            _sm = None
            print(f"[vlm] 结构图矢量捷径跳过：{type(_se).__name__}: {str(_se)[:120]}")
        for _ln in _slog:
            print(_ln)
        if _sm and skill_prompt and skill_target in ("vlm_pages", "any"):
            print("[vlm] 结构图：确定性矢量链优先，本次不用所选技能提示词做整页识图"
                  "（技能仍作用于其他图纸）")
        if _sm:
            _stb = _sm.get("tb_meta") or {}
            _sreq = _stb.get("requirements") or {}
            _srows = _sm.get("rows") or []
            _sasm = _sm.get("assemblies") or []
            _sm_name = str(_stb.get("name") or "").strip()
            # 与 vlm_parse_pages 的返回同构：(type, data) —— 直接进 _finalize_vlm_parse
            page_results = [("part", {
                "product": _sm_name,
                "parts": _srows,
                "tech_requirements": _sreq.get("tech_requirements") or [],
                "process_requirements": _sreq.get("process_requirements") or [],
            })]
            # ★ 2026-11-03（用户实报「没挂所属部件且我选不到」）：结构部件行走
            #   assembly 项进 recognized，落库后「所属部件」下拉才有得选。
            if _sasm:
                page_results.append(("assembly", {
                    "product": _sm_name,
                    "assemblies": _sasm,
                    "purchased": [],
                }))
            print("[vlm] 结构图 → 确定性矢量链：%d 行（截面/图注来自图面事实，"
                  "数量已标待核对；VLM 只做局部图复核）" % len(_srows))
        else:
            page_results = _m.vlm_parse_pages(
                _vimgs, client, progress_cb=progress_cb,
                skill_prompt=(skill_prompt if skill_target in ("vlm_pages", "any") else ""),
                skill_ids=(skill_ids if skill_target in ("vlm_pages", "any") else None),
                page_facts=_vfacts)
            _cx.check_cancelled()      # vlm_parse_pages 已在内部快速退出；这里再兜一层
            # ★ 2026-11-16（P0-2）：取走本次解析的审计（明细表核对 + 技能方法论机检）。
            #   走旁路而非返回值：vlm_parse_pages 的契约仍是 list[(type,data)]（6+ 测试依赖）。
            try:
                _vm_audit = _zvlm.pop_last_audit() or {}
            # silent-by-design: 审计是旁路诊断产物，取不到只影响指标采集，绝不阻断解析
            except Exception:      # noqa: BLE001
                _vm_audit = {}
            # 展开回全页长度：跳过页按 ("other", None) 占位，与 imgs / 后续收尾按页号对齐
            page_results = _zvlm._expand_skipped_results(_keep, page_results, len(imgs))
            # ★ 2026-11-16（P1-3）：预分类误杀回退 —— 被跳过的页不是永久丢弃。
            #   判据：保留下来的页解析出的总行数明显偏少（< 跳页数 × 3），说明被跳的页里
            #   很可能有真结构页（预分类把带明细表的页/装配图误判成说明页），补送一次；
            #   非 other 则替换占位，仍是 other 就保持跳过（不为空页白花钱）。
            if _sk and page_results:
                try:
                    _rows0 = 0
                    for _rt, _rd in page_results:
                        if isinstance(_rd, dict):
                            _rows0 += len(_rd.get("parts") or [])
                            _rows0 += len(_rd.get("assemblies") or [])
                            _rows0 += len(_rd.get("purchased") or [])
                    if _rows0 < len(_sk) * 3:
                        _prog(58, f"预分类回退：补送 {len(_sk)} 页被跳过页")
                        _hit = 0
                        for _gi in _sk:
                            _cx.check_cancelled()
                            try:
                                _rr = _zvlm.vlm_parse_page(imgs[_gi - 1], client)
                            # silent-by-design: 取消信号必须原样上抛，不是吞错
                            except InterruptedError:
                                raise
                            except Exception as _e1:      # noqa: BLE001
                                print(f"[预分类回退] 第 {_gi} 页补送失败（{type(_e1).__name__}）")
                                continue
                            if isinstance(_rr, tuple) and _rr[0] in ("assembly", "part"):
                                page_results[_gi - 1] = _rr
                                _hit += 1
                        print(f"[预分类回退] 保留页仅 {_rows0} 行 < 跳页 {len(_sk)}×3 → "
                              f"补送 {len(_sk)} 页，命中 {_hit} 页")
                # silent-by-design: 取消信号必须原样上抛，不是吞错
                except InterruptedError:
                    raise
                except Exception as _re:      # noqa: BLE001
                    print(f"[预分类回退] 跳过（{type(_re).__name__}: {str(_re)[:120]}）")
            # ★ 2026-11-19：先看有没有「识别失败页」—— 失败页也表现为 other，若直接走下面的
            #   效果图推测，就会把工程图当渲染图凭空猜出一套 BOM（数量/材质全错且无标记）。
            #   有失败页 → 不推测，明细缺口交给缺口流程与人工重跑。
            _failed_pages = [i + 1 for i, (_t, _d) in enumerate(page_results or [])
                             if isinstance(_d, dict) and _d.get("_parse_failed")]
            if _failed_pages:
                print(f"[vlm] 第 {_failed_pages} 页识别失败 → 禁止效果图推测 BOM，转缺口/人工重跑")
            # ★ 2026-10-16：整份都判为 other（渲染图 / 照片 / 效果图，非工程图）→ 用 AI 推测内部部件 BOM。
            #   典型场景：用户把「效果图.png」按 vlm 模式跑（render_pdf 出 1 页）→ 全页 other → 0 件。
            # ★ 2026-11-23（P2-9）：分离为可控开关 —— 配置 allow_render_infer=False 时不自动凭空猜
            #   （避免把识别失败的工程图当效果图猜出一套全错 BOM）；skill_target=genbom 是显式
            #   "效果图推测"入口，始终允许。默认 True 保持存量行为不倒退。
            elif imgs and all(((_t or "other") == "other") for (_t, _d) in page_results):
                _allow_infer = (_m.CONFIG.get("vlm") or {}).get("allow_render_infer", True)
                if skill_target in ("genbom", "any"):
                    _allow_infer = True
                if not _allow_infer:
                    print("[vlm] 全部 other，但 allow_render_infer=False 且非 genbom 技能 → "
                          "不自动推测 BOM（转缺口/人工确认，避免凭空猜错）")
                else:
                    from business_logic.biz_vlm_parse import vlm_infer_render_bom
                    try:
                        _rt, _rd, _rasm, _rgap = vlm_infer_render_bom(
                            imgs[0], client,
                            skill_prompt=(skill_prompt if skill_target in ("genbom", "any") else ""))
                        if _rt in ("assembly", "part") and _rd:
                            page_results = [(_rt, _rd)]
                            assumptions, data_gaps = _rasm, _rgap
                            print("[vlm] 全部页面判为 other（疑似渲染图 / 照片）→ 已改用 AI 识图推测内部部件 BOM")
                    except Exception as _e:                          # noqa: BLE001 —— 兜底失败不影响主流程
                        print(f"[vlm] 渲染图推测回退失败：{type(_e).__name__}: {str(_e)[:120]}")
        _prog(60, "识图完成，正在归一化")
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("用户取消了解析")
        # ★ 2026-10-22（用户反馈「订单号没抓取到」）：vlm 模式原先只 cad/genbom 落订单号，
        #   PDF 解析完项目名后永远不挂单号。订单号来源按优先级：
        #   ① page_facts——PDF 文本层确定性抽取（右带/竖排/合并正则，见 _extract_page_facts）；
        #   ② 模型识读返回值兜底（schema 无该字段时恒空，不影响 ①）。
        #   取不到落空串：清掉上一次解析的旧值，与 cad 分支同口径（不猜、不补）。
        _ono_facts = ""
        for _f in (page_facts or []):
            _o = str((_f or {}).get("order_no") or "").strip()
            if _o:
                _ono_facts = _o
                break
        # ★ 2026-10-22（用户反馈「产品名称没抓取到」）同源确定性抽取，口径与
        #   _ono_facts 逐字一致：只取文本层标题栏「产品名称」。模型识读到的产品名
        #   由 _finalize_vlm_parse 内部 assembly_product 优先处理，hint 仅兜底，
        #   所以这边**不叠模型兜底**（叠了会把确定性值让位给模型猜测）。
        #   ⚠ 2026-10-24 修复：此前调用处用了 _pname_facts 却从未定义 →
        #   vlm 模式解析一到收尾就 NameError 整条链路崩掉（回归测试实锤）。
        _pname_facts = ""
        for _f in (page_facts or []):
            _p = str((_f or {}).get("product_name") or "").strip()
            if _p:
                _pname_facts = _p
                break
        _ono_model = ""
        for _pt, _pd in (page_results or []):
            if isinstance(_pd, dict) and str(_pd.get("order_no") or "").strip():
                _ono_model = str(_pd["order_no"]).strip()
                break
        _ono_vlm = _ono_facts or _ono_model
        if _ono_vlm:
            print(f"[识图] 订单号：{_ono_vlm}"
                  + ("（文本层确定性抽取）" if _ono_facts else "（模型识读）"))
        parts, recognized, parse_dir, parse_src, _vlm_req = _finalize_vlm_parse(
            page_results, parse_key, pdf_path, "vlm", progress_cb=progress_cb,
            order_no=_ono_vlm,
            # 结构图捷径的产品名来自 pdf_vector_facts 标题栏（无文字层时是 OCR 确定性值），
            # 优先级低于 page_facts 文本层值、高于模型猜测。
            product_name_hint=(_pname_facts or _sm_name),
            # ★ 2026-11-02：把本次渲出的页图交给 AI 补缺，避免通配目录吃到上次解析的残留页
            #   （实测 1 页 PDF 送出 2 张图，第二张是 10-31 留下的 page_01.png → 可能凭空补件）。
            page_images=imgs)
        _cx.check_cancelled()
    elif not _reused and mode == "img":
        # 以图识别BOM结构：单张图纸/照片 → 视觉大模型直接拆 BOM（复用 vlm 收尾链路）
        parse_key = _m.parse_key_of(pdf_path)
        # ★ 2026-10-16（用户口径）：img 模式识别的图也要存在
        #   <result_root>/{文件名}解析结果/dwg_img —— 与 CAD 出图 / genbom 爆炸图同目录，
        #   人工翻看只用这一个文件夹。先复制进 dwg_img，再让落库/界面的 img_dir 也指向它。
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("用户取消了解析")
        _img_dir = export_to_dwg_img(pdf_path, parse_key)
        ptype, pdata, assumptions, data_gaps = _m.vlm_parse_drawing_image(
            pdf_path, client, progress_cb=_prog,
            skill_prompt2=(skill_prompt if skill_target in ("img_draw", "any") else ""))
        # ★ 2026-10-16：渲染图 / 照片常被判成 other → 用 AI 识图推测内部部件 BOM 兜底
        ptype, pdata, assumptions, data_gaps = _render_bom_fallback(
            pdf_path, client, ptype, pdata, assumptions, data_gaps, "img",
            skill_prompt=(skill_prompt if skill_target in ("genbom", "any") else ""))
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("用户取消了解析")
        # ★ 2026-10-22：img 模式是单张图片、无 PDF 文本层，订单号只能来自模型识读
        #   （schema 增 order_no 字段后模型才会返回；取不到落空串清旧值）。
        _ono_img = ""
        if isinstance(pdata, dict):
            _ono_img = str(pdata.get("order_no") or "").strip()
        parts, recognized, parse_dir, parse_src, _vlm_req = _finalize_vlm_parse(
            [(ptype, pdata)], parse_key, pdf_path, "img", img_dir=_img_dir,
            progress_cb=progress_cb, order_no=_ono_img)
        parse_dir = _img_dir or (os.path.dirname(pdf_path) or "") or parse_dir
        if assumptions:
            print("[量化假设] " + "；".join(str(x) for x in assumptions))
    # ★ 2026-10-16 修复（CAD架构师复盘抓出）：原 `if data_gaps:` 误插在模式分发链里，
    #   导致其 `elif mode=="genbom"` 抢走了 vlm/img 之后本应接在 `if mode=="vlm"/elif mode=="img"`
    #   后面的 genbom/cad 分发——vlm/img 模式（data_gaps 正常为 None）会被一路带入末尾 else，
    #   打印「未知解析模式」并把已识别的 parts 清零。把 data_gaps 打印挪出分发链，
    #   让 vlm/img/genbom/cad 恢复成干净的 if/elif/elif/else。
    elif not _reused and mode == "genbom":
        # 渲染效果图 → 推测内部部件 BOM（可插拔生图后端：ComfyUI+FLUX / FreeCAD / VLM 回退）。
        # 详见 business_logic.biz_genbom.genbom_parse。genbom 始终落库（即使 0 件也占位，避免估价 404）。
        parse_key = _m.parse_key_of(pdf_path)
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("用户取消了解析")
        from business_logic.biz_genbom import genbom_parse
        _g = genbom_parse(pdf_path, client, cfg=_m.CONFIG.get("image_gen"),
                          log=_llog.append, cancel_event=cancel_event,
                          skill_prompt=(skill_prompt if skill_target in ("genbom", "any") else ""))
        (parts, recognized, parse_dir, parse_src,
         assumptions, data_gaps, _adb_name, _adb_note) = _g
        parse_src = "genbom"
        _vlm_req = {}
        # 把 genbom 元数据（后端/假设/是否推测）塞进 requirements，随库落盘、随产品树带出界面
        genbom_meta = {"genbom": {"adapter": _adb_name, "note": _adb_note,
                                  "assumptions": assumptions, "data_gaps": data_gaps,
                                  "inferred": True}}
        tb_meta = genbom_meta
        if assumptions:
            for _a in assumptions[:8]:
                print("[genbom·假设] " + str(_a))
        if _adb_note:
            print("[genbom] " + _adb_note)
        # genbom 始终落库（即使 0 件也占位，避免估价 404；记录明确标注「AI 推测、需人工确认」）
        try:
            _m.db_purge_by_stem(os.path.splitext(parse_key)[0])
        except Exception as _e:                       # noqa: BLE001
            print(f"[warn] 清旧解析记录失败（不阻断落库）：{type(_e).__name__}: {_e}")
        try:
            _ono = _extract_order_no(pdf_path, _llog)
            _m.save_drawing_order_no(parse_key, _ono, os.path.basename(str(pdf_path or "")))
        except Exception:                            # noqa: BLE001
            pass
        _m.db_save_parse(parse_key, pdf_path=pdf_path,
                      product_name=_m.CONFIG.get("product_name", ""),
                      product_no=_m.CONFIG.get("product_no", ""),
                      img_dir=parse_dir, page_count=len(parts),
                      parts=parts, assemblies=recognized, source=parse_src,
                      # ★ genbom 元数据（后端/假设/是否推测）原样随库落盘：tb_meta=genbom_meta，
                      #   注意这里不要 .get("requirements")（那只会拿到空），否则元数据被静默丢弃。
                      requirements=tb_meta)
        if parts:
            print(f"[genbom] 模式识别完成：{len(parts)} 个部件已落库（source=genbom）")
        else:
            print("[genbom] 渲染图无可识别结构 → 仍以 genbom 占位落库（0 件，避免估价 404）")
    elif not _reused and mode == "cad":
        _t_cad = time.time()
        # DWG/DXF 模式识别：①解析层 ②预处理层 ③语义层（配了 VLM 才调）→ 构件树
        # ★ 2026-10-12（用户口径：明明都是按图纸解析）：落库键**永远=图纸名**，
        #   勾选大分区/图框只影响「这次解析哪些矢量」，不再生成 #sel: 独立键 ——
        #   旧版子集另立键导致同一张图在记录列表出现两条（A项目图纸 / A项目图纸#sel:z2_f13-44），
        #   界面上就是「解析数据重复了」。且缓存复用已移除（每次重新识别），
        #   独立键已无「保护全量结果」的作用，只剩分裂存储的副作用。
        parse_key = _m.parse_key_of(pdf_path)
        # ★ 2026-10-31：cad 模式加入矢量 PDF（用户口径「参考 dwg 解析逻辑识别 PDF 的
        #   BOM 结构」）。PDF 走 cad_recognize 内的 PDF 专用链路（图面事实 → 结构规则
        #   → VLM 复核），输出与 DWG 同构，下面所有规则/落库/建树代码原样复用。
        if os.path.splitext(pdf_path)[1].lower() not in (".dwg", ".dxf", ".pdf"):
            # 2026-10-09：原先这里自动回退 local_parse()；local 下线后改为明确报错。
            # 传错文件时宁可 0 部件 + 一条清楚的错误，也别偷偷换个模式出一份不可信结果。
            print(f"[cad] {os.path.basename(pdf_path)} 不是 DWG/DXF/PDF → 无法走模式识别，"
                  f"请改用 vlm 模式（PDF）或 cad 模式（DWG/DXF/矢量 PDF）")
            parts, recognized, _llog = [], None, []
            parse_src = "cad"
        else:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("用户取消了解析")
            parts, recognized, _llog, tb_meta = _m.cad_recognize(
                pdf_path, use_ai=_ai_ok, cancel_event=cancel_event,
                frame_indices=frame_indices,
                zone_indices=zone_indices, progress_cb=_prog)
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("用户取消了解析")
            for s in _llog[:25]:
                print("    " + s)
            parse_src = "cad"
            recognized = recognized or None
            # ===== ★ 模型计算 BOM（2026-10-10 主口径）=====
            #   层级/部件/材料/尺寸/用量全部由图纸数据算出来：
            #     父子 = 明细表归属（谁有明细表谁就是父），不是图号前缀启发式；
            #     第一层是「项目」而不是硬标的「产品」，节点只带 level + category；
            #     尺寸 = 图框内主体视图几何 L×W + 文本板厚 T；
            #     材料 = 挂在自制件/工序件下的原材料行（kg 计重）。
            _multi = []
            _mmeta = {}
            _product_meta = {}   # ← 2026-11-30：产品层身份/外廓，落库随 bom_view 一起持久化
            _used_model = False
            if (tb_meta or {}).get("model_tree", {}).get("roots"):
                _prog(81, "cad · 模型计算 BOM（层级/材料/尺寸/用量）")
                try:
                    _t_mb = time.time()
                    _mparts, _masms, _mmeta = _m.cad_model_bom(tb_meta, log=_llog)
                    print("[计时] 模型计算 BOM cad_model_bom %.1fs（%d 部件）"
                          % (time.time() - _t_mb, len(_mparts or [])))
                except Exception as _me:                     # noqa: BLE001
                    _mparts, _masms, _mmeta = [], None, {}
                    _llog.append(f"[cad] 模型层级构建失败（{type(_me).__name__}: "
                                 f"{str(_me)[:160]}）→ 退化为旧路径")
                _prog(84, "cad · 模型 BOM 完成（%d 个部件）" % len(_mparts or []))
                if _mparts:
                    parts = _mparts
                    recognized = _masms
                    _used_model = True
                    # 顶层是「项目」容器（一张 DWG 可能含多个产品，也可能是某个产品的分图）
                    _m.CONFIG["product_name"] = parse_key
                    # 按根产品分组：借图件图号相同但属于不同产品，必须各建各的树，
                    # 否则所有产品的同名子件会被合并（详见 cad_model_bom 注释）。
                    _grp = {}
                    for _p in _mparts:
                        _g = _grp.setdefault(str(_p.get("_root") or ""),
                                             {"parts": [], "assemblies": []})
                        _g["parts"].append(_p)
                    for _a in (_masms or []):
                        _grp.setdefault(str(_a.get("_root") or ""),
                                        {"parts": [], "assemblies": []})["assemblies"].append(_a)
                    for _r in (_mmeta.get("roots") or []):
                        _rn = str(_r.get("drawing_no") or "")
                        _g = _grp.get(_rn) or {"parts": [], "assemblies": []}
                        # 根产品自己也是个装配节点；再把它塞进 assemblies 会让树多一层
                        # （产品根节点下面又挂一个同名的产品节点）。这里剔掉它本身。
                        _g["assemblies"] = [a for a in _g["assemblies"]
                                            if str(a.get("part_no") or "") != _rn]
                        # ★ 2026-10-12 修复「幽灵裸图号装配行」（实测出现 FBSA2A24006 /
                        #   FBSA2A24005 / FBSA2A24001 / FHLBD13A24001 四个空名行）：
                        #   根产品本身已从 assemblies 剔除（避免产品节点下再挂一个同名节点），
                        #   但它的**直接子件**（部件，parent 仍==根图号 _rn）在
                        #   group_parts_by_assembly 里找不到名叫 _rn 的装配 → canon() 把 _rn
                        #   当裸图号拼出一个隐式装配节点，凭空多套一层。
                        #   这些直接子件本就是产品的顶层子件，把 parent 清成 "" 即可正确挂到
                        #   产品下；清空前同步清掉 _parent_locked，避免 group_parts 仍按旧 parent 找父。
                        for _p in _g["parts"]:
                            if str(_p.get("parent") or "") == _rn:
                                _p["parent"] = ""
                                _p["source"] = ""
                                _p.pop("_parent_locked", None)
                        for _a in _g["assemblies"]:
                            if str(_a.get("parent") or "") == _rn:
                                _a["parent"] = ""
                        _multi.append({"drawing_no": _rn, "name": _r.get("name") or _rn,
                                       "material": _r.get("material") or "",
                                       "surface_treatment": _r.get("surface_treatment") or "",
                                       # ★ 2026-11-30：产品身份/外廓随根元数据一路带到落库，
                                       #   否则模型 BOM 路径把合成根丢弃后产品行又变空。
                                       "spec": _r.get("spec") or "",
                                       "spec_source": _r.get("spec_source") or "",
                                       "net_l": _r.get("net_l"), "net_w": _r.get("net_w"),
                                       "net_h": _r.get("net_h"),
                                       "net_src": _r.get("net_src") or "",
                                       "has_bom": bool(_g["parts"]),
                                       "parts": _g["parts"], "assemblies": _g["assemblies"]})
                    for s in _llog[-4:]:
                        print("    " + s)
                    # 单产品必须用标题栏产品名（餐边柜），多产品才用文件名当项目容器名
                    if len(_multi) == 1:
                        _m.CONFIG["product_name"] = (
                            str(_multi[0].get("name") or "").strip() or parse_key)
                    print(f"[cad·模型] {_mmeta.get('root_count', 0)} 个根 / "
                          f"{_mmeta.get('node_count', 0)} 行（原材料 "
                          f"{_mmeta.get('raw_rows', 0)} 行，缺尺寸 "
                          f"{_mmeta.get('missing_size', 0)} 行）→ 顶层按「项目」建树")
            if not _mmeta.get("node_count"):
                # ===== ②d 多产品（仅当模型层级不可用 且 产品确有明细表数据）=====
                # ★ 2026-10-27 修正（无锡26040271 混油门单实测）：门单/柜单类图纸
                #   「无图号、无明细栏、只有三视图几何」——product_tree 确有 4 个根
                #   （extract_multi_products 已修），但每个根 row_count=0、drawing_no=''。
                #   若照旧直接进 cad_multi_product_parts，它只从 rows 重搭部件 → 4 个空产品
                #   → 整张图 0 部件 → 示意图直接没了（旧单产品路径靠 VLM 整图读出的件全被丢弃）。
                #   故这里加闸门：product_tree>1 且**至少有一个根带明细表（row_count>0 或图号）**
                #   才走多产品拆分；否则保留单产品路径的 VLM 部件（不丢件、不出 0 部件）。
                _pt = (tb_meta or {}).get("product_tree") or []
                # ★ 2026-11-30（SJ酒店1 实测）：图号真实 ≠ 有明细表。这张酒店图
                #   4 个产品框的标题栏都有图号 2026-11-06，但 0 条明细行；
                #   旧判据「有图号」让它进 cad_multi_product_parts（只从 rows 重搭），
                #   拆出 0 件 → 触发「多产品拆分缩水 34→0」→ 退回单产品，4 个产品
                #   被合成一个「床垫」。没有明细行时改走逐帧 VLM 的 frame_products
                #   分组（见下方 _multi 兜底），产品身份和逐帧部件都不丢。
                _pt_has_bom = any(
                    (r.get("row_count") or 0) > 0
                    for r in _pt)
                if len(_pt) > 1 and _pt_has_bom:
                    try:
                        _multi = _m.cad_multi_product_parts(tb_meta, log=_llog)
                    except Exception as _me:                 # noqa: BLE001
                        _multi = []
                        _llog.append(f"[cad] 多产品拆分失败（{type(_me).__name__}: "
                                     f"{str(_me)[:160]}）→ 退化为单产品")
            # ★ 2026-11-16（用户实报「亚振无锡项目图纸解析完没有数据」）：
            #   多产品闸门把「补出来的图号」当明细表证据（见上方 _pt_has_bom 注释），
            #   于是「柜体布置图」这类图也会进 cad_multi_product_parts —— 而该函数
            #   **只从 product_tree 各节点的明细表 rows 重搭部件**，本图 14 个图框块内
            #   0 条 ATTRIB / 明细行 → 重建出 2 件，把单产品路径已收好的 127 件
            #   （属性块 3 + 图面板件标注 11 + 逐帧 VLM 融合）整批丢弃。
            #   实测该图：cad_recognize「127 个部件（含 14 个装配结构）」→ 落库「部件 2」，
            #   这就是界面上「解析完没有行」的直接原因。
            #   缩水保护：多产品并集部件数不足单产品路径的一半 → 判为「图面无明细表可拆」
            #   → 放弃拆分、保留单产品部件。宁可不分组，也不丢件（用户长期口径）。
            if _multi:
                _mp_total = sum(len(_pr.get("parts") or []) for _pr in _multi)
                _sp_total = len(parts or [])
                if _sp_total > 0 and _mp_total < _sp_total * 0.5:
                    _llog.append(
                        "[cad] 多产品拆分仅得 %d 件，单产品路径已有 %d 件"
                        "（不足一半 → 判为图面无明细表可拆）→ 放弃拆分、保留单产品部件"
                        % (_mp_total, _sp_total))
                    print("[cad] 多产品拆分缩水 %d→%d 件 → 回退单产品路径（不丢件）"
                          % (_sp_total, _mp_total))
                    _multi = []
            # ★ 2026-11-30（SJ酒店1 实测）：产品树没有明细行（row_count=0）时，
                #   cad_multi_product_parts 只能从 rows 重搭 → 0 件，但逐帧 VLM 已经
                #   按图框角色产出了 4 个产品 / 34 行。直接用 frame_products 的
                #   product_prefix 分组，别把 4 个产品退回成一个「床垫」。
            _fp = (tb_meta or {}).get("frame_products") or []
            if not _multi and len(_fp) > 1 and parts:
                _multi, _orphan_n = _group_parts_by_frame_products(parts, recognized, _fp)
                if _multi and _orphan_n:
                    # 无 frame_idx/前缀的少量行 → 并入首个产品（不丢件）
                    _used = {id(x) for p in _multi for x in (p.get("parts") or [])}
                    _multi[0]["parts"].extend([x for x in parts if id(x) not in _used])
                    _llog.append("[cad] 逐帧产品分组：%d 行无产品归属 → 并入首个产品（不丢件）"
                                 % _orphan_n)
                if len(_multi) <= 1:
                    _multi = []
                else:
                    print("[cad] 逐帧 VLM 按产品分组："
                          + "；".join("%s(%d件)" % (p.get("name") or p.get("drawing_no"),
                                                    len(p.get("parts") or []))
                                      for p in _multi))

            # ★ 2026-11-17（用户实报「出现重复数据 · 6 个同名空部件」）：
            #   带「产品面」的柜体图里，同一面（602#厨房橱柜 A面）会在 01A/01B/01C
            #   多个图框重复绘制，逐帧链路每个图框各产一条部件行 → 落库 14 条同名
            #   assemblies（A面×7 / B面×4 / C面×3），界面上就是同名空部件并列。
            #   落库前按 (名称, 产品前缀) 兜底去重，保留首个；部件各自带 product_prefix，
            #   去重不丢件。
            if recognized:
                _seen_a = set()
                _ded_a = []
                for _a in recognized:
                    if not isinstance(_a, dict):
                        _ded_a.append(_a)
                        continue
                    _apfx = str(_a.get("product_prefix") or _a.get("product") or "").strip()
                    _ak = _apfx if _apfx else str(_a.get("name") or "").strip()
                    if _ak in _seen_a:
                        continue
                    _seen_a.add(_ak)
                    _ded_a.append(_a)
                if len(_ded_a) != len(recognized):
                    _llog.append("[cad] 落库前部件行去重 %d → %d 行（同名同产品面合并）"
                                 % (len(recognized), len(_ded_a)))
                    recognized = _ded_a
            # ★ 2026-11-17（用户实报「派生材料有的三行，有的四行」）：
            #   图面标注直读（_src=board_label）是**全图聚合**的权威件数 ——
            #   顶板×8 已经把 6 个图框里的那块板只数一次；而逐帧 VLM 又按每个产品面
            #   各补一行同名板件（顶板 01A/01B/01C 各 1 件）。两者并存 → 树里同一块板
            #   出现 3~4 行，材料跟着派 3~4 条，界面上就是「同一材质重复 3~4 行」。
            #   口径：件名已由标注直读覆盖的，VLM 同名行只把材质/规格补过去，
            #   不再单列部件行（数量已在标注行的全图件数里，再加就是双计）。
            if parts:
                _bl_names = {str(x.get("name") or "").strip()
                             for x in parts
                             if str(x.get("_src") or "") == "board_label"}
                if _bl_names:
                    _bl_row = {}
                    for x in parts:
                        if str(x.get("_src") or "") == "board_label":
                            _bl_row.setdefault(str(x.get("name") or "").strip(), x)
                    _kept = []
                    _dropped = 0
                    for x in parts:
                        _nmx = str(x.get("name") or "").strip()
                        if (_nmx in _bl_names
                                and str(x.get("_src") or "") != "board_label"):
                            _tgt = _bl_row.get(_nmx)
                            if isinstance(_tgt, dict):
                                # 材质/规格不丢：VLM 读到的声明材质回填给标注行
                                _decl_bl = (str(x.get("material") or "").strip()
                                            or str(x.get("material_raw") or "").strip())
                                if _decl_bl and not (str(_tgt.get("material") or "").strip()
                                                     or str(_tgt.get("material_raw") or "").strip()):
                                    _tgt["material_raw"] = _decl_bl
                                if (not str(_tgt.get("spec") or "").strip()
                                        and str(x.get("spec") or "").strip()):
                                    _tgt["spec"] = x.get("spec")
                            _dropped += 1
                            continue
                        _kept.append(x)
                    if _dropped:
                        _llog.append(
                            "[cad] 同名板件行去重 %d → %d（图面标注直读数已含这些板，"
                            "VLM 同名行只补材质不单列）" % (len(parts), len(_kept)))
                        parts = _kept
            if _multi:
                # parts = 各产品部件并集（供算价与落库），每个产品单独建树、单独去本体行
                parts = []
                _buy_seen = {}
                _buy_rows = []   # 2026-11-23：外购成品占位行事后补 BOM 契约用
                # ★ 2026-10-29 修复：循环变量名冲突（原代码 _multi 元素叫 _m，与入口
                #   引擎缓存 _m = _engine() 撞名）→ 改成 _pr
                for _pr in _multi:
                    _pn = str(_pr.get("name") or _pr.get("drawing_no") or "")
                    if _pn:
                        _pr["parts"] = _m._drop_product_body(_pr.get("parts") or [], _pn)
                    # ★ 2026-10-12：总装图无明细（0 件）且名称命中外购型材/五金关键词
                    #   （如 扶手管）→ 按族号归并补一条「外购成品」占位行进 BOM。
                    #   否则该总装图整组被丢弃，界面/导出都看不到它 —— 用户口径：
                    #   总装图但无明细表、又无上级图纸 = 买来的成品，必须出现在顶层。
                    #   （双板立柱-xx 等无明细变体不命中关键词 → 不补，仍是待补明细的空图。）
                    _mno = str(_pr.get("drawing_no") or "").strip()
                    if (not (_pr.get("parts") or _pr.get("assemblies"))) and _mno \
                            and any(k in str(_pr.get("name") or "") for k in _m._BUY_PROFILE_KW):
                        _fam = _m._buy_family_no(_mno)
                        if _fam and _fam not in _buy_seen:
                            _buy_seen[_fam] = True
                            _buy_row = {
                                "part_no": _fam, "drawing_no": _mno,
                                "name": str(_pr.get("name") or "外购成品"),
                                "make_type": "外购", "category": "部件",
                                # ★ 2026-10-12 修复 KeyError: 'material'：
                                #   占位行要进 build_tree→make_leaf→infer/usage_breakdown，
                                #   这些函数对 material/spec/shape 是硬取键；占位行若只给
                                #   make_type 不给材质，会整条解析链路 500（实测 FJKA24103A1
                                #   扶手管 外购成品占位直接崩在 infer）。补齐成本路径必需键。
                                "material": "", "spec": "", "shape": "",
                                "raw": "", "unit": "件", "thickness_mm": None,
                                "source": "", "parent": "", "qty": 1, "_src": "vector",
                                "product_prefix": _fam,
                                "product_name": str(_pr.get("name") or "外购成品"),
                                "_buy_placeholder": True,
                            }
                            parts.append(_buy_row)
                            _buy_rows.append((_pr, _buy_row))
                            print(f"[cad] 外购成品占位：{_mno}（{_pr.get('name')}）"
                                  f"总装图无明细 → 按族号 {_fam} 保留为外购成品")
                    parts.extend(_pr.get("parts") or [])
                # ★ 2026-11-23（第 14 轮审查·契约补齐）：外购成品占位行是这里现造的，
                #   cad_multi_product_parts 里的逐产品 attach 覆盖不到 → 这里按同一口径补：
                #   产品身份取该产品自己的 图号/名称/版本（_pr），文件级信息取 tb_meta。
                #   不补的后果：该行没有 config_id/revision/provenance，BOM 页契约列空白、
                #   按 config_id 归集的 ERP/MES 导出少一行（该行本身是用户口径
                #   「总装图无明细=买来的成品，必须出现在顶层」的那类行）。
                for _pr, _row in _buy_rows:
                    if _row.get("config_id"):
                        continue
                    try:
                        from common.bom_contract import attach_bom_contract as _attach_c
                        _tb_p = dict(tb_meta) if isinstance(tb_meta, dict) else {}
                        _tb_p["name"] = str(_pr.get("name") or _tb_p.get("name") or "")
                        _tb_p["drawing_no"] = str(_pr.get("drawing_no") or _tb_p.get("drawing_no") or "")
                        if _pr.get("version"):
                            _tb_p["version"] = _pr["version"]
                        _mt_b = _attach_c([_row], [], _tb_p, source="cad_2d")
                        if isinstance(tb_meta, dict) and _mt_b:
                            _mx = {str(_x.get("config_id")): _x
                                   for _x in (tb_meta.get("config_matrix") or [])}
                            for _k, _v in _mt_b.items():
                                _mx.setdefault(_k, {"config_id": _k, **_v})
                            tb_meta["config_matrix"] = [_mx[_k] for _k in sorted(_mx)]
                    except Exception as _ac_e:                             # noqa: BLE001
                        _llog.append("[cad·BOM契约] 外购成品占位行补契约失败（不阻断）：%s: %s"
                                     % (type(_ac_e).__name__, str(_ac_e)[:80]))
                recognized = [a for _pr in _multi for a in (_pr.get("assemblies") or [])] or None
                # 多产品没有「唯一产品名」，用图纸文件名当容器名；单产品必须用产品树根名
                # （标题栏「产品名称」= 餐边柜），不能落成文件名/图号。
                if len(_multi) == 1:
                    _m.CONFIG["product_name"] = (str(_multi[0].get("name") or "").strip()
                                                 or parse_key)
                    # ★ 2026-11-30（BTT1174）：多产品路径只写了 product_name，
                    #   product_no 一直沿用入口复位的空串 → 标题栏 BTT1174 明明读到了，
                    #   落库产品图号仍是空，BOM 产品行“件号”只能显示 —。
                    _m.CONFIG["product_no"] = (str(_multi[0].get("drawing_no") or "").strip()
                                               or str(_multi[0].get("code") or "").strip())
                    _tb_pm = tb_meta if isinstance(tb_meta, dict) else {}
                    _product_meta = {
                        "part_no": str(_multi[0].get("drawing_no")
                                       or _m.CONFIG["product_no"] or "").strip(),
                        "drawing_no": str(_multi[0].get("drawing_no")
                                          or _m.CONFIG["product_no"] or "").strip(),
                        "name": str(_multi[0].get("name")
                                    or _m.CONFIG["product_name"] or "").strip(),
                        "spec": str(_multi[0].get("spec")
                                    or _tb_pm.get("spec") or "").strip(),
                        "spec_source": str(_multi[0].get("spec_source")
                                           or ("drawing_text_overall"
                                               if _tb_pm.get("spec") else "")),
                        "net_l": _multi[0].get("net_l"), "net_w": _multi[0].get("net_w"),
                        "net_h": _multi[0].get("net_h"),
                        "net_src": str(_multi[0].get("net_src")
                                       or ("cad_text_overall"
                                           if _tb_pm.get("spec") else "")),
                    }
                else:
                    _m.CONFIG["product_name"] = parse_key
                print(f"[cad] 多产品 {len(_multi)} 个："
                      + "；".join(f"{_pr.get('drawing_no') or '?'}"
                                  f"({len(_pr.get('parts') or [])}件)"
                                  for _pr in _multi[:12])
                      + ("…" if len(_multi) > 12 else ""))
            elif not _used_model:
                # 2026-10-09：产品名必须由「这张图」自己给出（顶层总装件图号 → 中文名 → 文件名），
                # 不能用 CONFIG 里上一次解析残留的值（demo 时代的默认值 SBF-STR-1400QK 就是这么串图的）。
                _m.CONFIG["product_name"] = _m._cad_product_identity(parts, recognized, parse_key,
                                                             title_meta=tb_meta)
                if _m.CONFIG["product_name"]:
                    print(f"[cad] 产品身份（取自图纸顶层总装件）：{_m.CONFIG['product_name']}")
                # 总装件本体不再作为部件行重复出现（详见 _drop_product_body 注释）
                parts = _m._drop_product_body(parts, _m.CONFIG["product_name"])
                if _m.CONFIG.get("product_name"):
                    _tb_pm = tb_meta if isinstance(tb_meta, dict) else {}
                    _product_meta = {
                        "part_no": str(_tb_pm.get("root_code")
                                       or _tb_pm.get("drawing_no")
                                       or _m.CONFIG.get("product_no") or "").strip(),
                        "drawing_no": str(_tb_pm.get("drawing_no")
                                          or _m.CONFIG.get("product_no") or "").strip(),
                        "name": str(_m.CONFIG.get("product_name") or "").strip(),
                        "spec": str(_tb_pm.get("spec") or "").strip(),
                        "spec_source": ("drawing_text_overall"
                                        if _tb_pm.get("spec") else ""),
                        "net_l": None, "net_w": None, "net_h": None, "net_src": "",
                    }
            # ===== ★ 2026-10-16 合并工序：cad 分支「⑧+⑩ 一步」收口 =====
            #   enrich 已在 cad_recognize 单次 ai_semantic 内产出并挂到 tb_meta["_ai_enrich"]；
            #   · 模型BOM路径（_used_model）会重算 parts/recognized → 早期 enrich 不可靠 → 回退旧多 VLM；
            #   · 否则用 enrich 一次性回填（零额外 VLM 调用）。
            #   _cad_finalize_enrich 内部已含「去重 + 工序模板 + 工序归位」，与原 ⑩ 块顺序一致。
            _enrich = tb_meta.pop("_ai_enrich", None) if (not _used_model) else None
            try:
                _cad_finalize_enrich(parts, recognized, tb_meta,
                                     _m.CONFIG.get("vlm", {}), _llog, pdf_path,
                                     enrich=_enrich, progress_cb=progress_cb)
            except Exception as _ae:                           # noqa: BLE001
                _llog.append(f"[AI补缺] 解析期补缺失败（不影响落库）：{type(_ae).__name__}: {str(_ae)[:120]}")
            # 2026-10-21：取消后绝不落库 —— 否则用户以为「已取消」，库里却被写入了半成品
            _cx.check_cancelled()
            if parts:
                # ★ 2026-10-12 用户口径：重新解析（无论是否强制/是否勾选图框）→
                #   先清掉该文件名下所有旧解析记录（全量/带扩展名/#sel 子集），再落库本次。
                #   放在「有 parts」之后：识别失败(0件)不误删旧的好数据。
                try:
                    _m.db_purge_by_stem(os.path.splitext(parse_key)[0])
                except Exception as _e:                       # noqa: BLE001
                    print(f"[warn] 清旧解析记录失败（不阻断落库）：{type(_e).__name__}: {_e}")
                # ★ 2026-10-14（用户要求）：解析期**只提取一次**订单号 → 挂到项目顶阶名称后面。
                #   没提取到就落空串，界面上项目名后面不追加任何东西（不猜、不补）。
                try:
                    _ono = _extract_order_no(pdf_path, _llog)
                    _m.save_drawing_order_no(parse_key, _ono, os.path.basename(str(pdf_path or "")))
                    if _ono:
                        _llog.append(f"[cad] 订单号：{_ono}（挂在项目名称后面）")
                    else:
                        _llog.append("[cad] 订单号：图纸里没找到「订单号」标签 → 留空")
                except Exception as _oe:                    # noqa: BLE001
                    _llog.append(f"[cad] 订单号提取失败（不影响落库）：{type(_oe).__name__}")
                # ★ 2026-10-26：门单饰面收口（最终部件清单口径）——AI 行在
                #   _cad_parts_from_ai 内已收口，但 ②b 属性块/几何路径的行
                #   （图面无材质标注实测 material 全空）不走那里 → 落库前统一收口。
                try:
                    from business_logic.biz_cad_recognize import apply_face_clue as _afc
                    _afc(parts, os.path.splitext(os.path.basename(str(pdf_path or "")))[0], _llog)
                except Exception as _fe:                    # noqa: BLE001
                    print(f"[warn] 饰面收口失败（不阻断落库）：{type(_fe).__name__}: {_fe}")
                _t_db = time.time()
                _saved_ok = _m.db_save_parse(parse_key, pdf_path=pdf_path,
                              product_name=_m.CONFIG.get("product_name", ""),
                              product_no=_m.CONFIG.get("product_no", ""),
                              img_dir="", page_count=len(parts),
                              parts=parts, assemblies=recognized, source=parse_src,
                              requirements=(tb_meta or {}).get("requirements") or {},
                              product_meta=_product_meta)
                print("[计时] 落库 db_save_parse %.1fs（部件 %d + 材料行 %d）"
                      % (time.time() - _t_db, *_count_rows(parts)))
                # ★ 2026-10-20 修复：原代码无论落库成败都打印「已落库」→ 实测事故
                #   「26款大配饰屋(1)」解析跑完、库却 0 行，界面报「没有解析记录」。
                #   落库是估价的前提，失败必须显式喊出来，不能谎报成功。
                _np, _nm = _count_rows(parts)
                if _saved_ok:
                    print(f"[cad] 模式识别完成：{_np} 个部件 + {_nm} 条派生材料行已落库（source={parse_src}）")
                else:
                    print(f"[错误] 「{parse_key}」{_np} 个部件**未落库**"
                          f"（db_save_parse 返回 False，详见上方 [警告]/[错误] 日志）→ "
                          f"该图纸在列表/估价页会报「没有解析记录」，请按日志修复后重解析")
                print("[计时] cad 分支累计（矢量解析→落库）%.1fs" % (time.time() - _t_cad))
            else:
                # 2026-10-08 去兜底：不再造一个「未分类单部件」顶上。
                # 空结果不落库（db_save_parse 不会被调用）→ 库里已有的好数据不会被覆盖。
                print(f"[警告] 「{parse_key}」模式识别未识别到任何部件 → **不兜底**，"
                      f"结果为 0 部件（明细见上方 [cad] 日志）")
                # ★ 2026-10-26 修复（用户实报：「无锡26040271混油门单」0 部件，
                #   且把此前 12 个部件的好数据清成了空）：
                #   旧逻辑在「库里本来就没有」时会调 db_purge_by_stem() —— 而那个函数自己的
                #   契约写着「调用方必须先确认本次解析有部件，识别失败 0 件不调这里，
                #   否则一次失败解析会把旧的好数据清光」。0 件分支恰恰调了它 → 违反契约；
                #   而且判据 `if not _has_old` 依赖 db_load_parse，它一抛异常就被 except
                #   吞成 None（=「库里没有」）→ 明明有 12 部件也被判成没有 → 误 purge 清光。
                #   现在：① 0 件**一律不 purge**（旧好数据一律保留）；
                #        ② 旧部件存在时**连占位记录都不写**（避免把好数据顶成 0 件）；
                #        ③ 只有「真的一条旧记录都没有」时才落 0 件占位，并写明失败原因。
                _has_parts, _n_rec = _existing_parts_state(parse_key)
                if _has_parts:
                    print(f"[保护] 「{parse_key}」库里有旧的好数据（{_n_rec} 条记录）"
                          f"→ **0 部件不覆盖**（本次解析失败，原因见上方 [cad] 日志；"
                          f"库里的旧 BOM 保持可用）")
                else:
                    # ★ 2026-10-20 闭环修复：0 部件也**落一条占位记录**（与 genbom 同口径）。
                    #   实测事故：「26款大配饰屋(1)」矢量层明细行 rows=0（属性块只提到 3 行残缺数据）
                    #   + VLM 不支持图片 → 0 部件 → 旧版不落库 → 库里 0 行 →
                    #   前端估价页报「没有「26款大配饰屋(1)」的解析记录」，用户完全看不出
                    #   真实原因是「这张图没识别出部件」，排查绕大弯。
                    #   现在落一条 0 件占位记录：界面能显示「已解析 · 0 个部件（识别失败）」，
                    #   估价页有明确提示，而不是含糊的 404。
                    #   ★ 不覆盖旧的好数据：只在**库里本来就没有该图纸**时落占位；
                    #   已有好数据时保持「0 部件不覆盖」的既有语义。
                    try:
                        _m.db_purge_by_stem(os.path.splitext(parse_key)[0])
                    except Exception as _pe:                   # noqa: BLE001
                        print(f"[warn] 清旧解析记录失败（不阻断占位落库）：{type(_pe).__name__}: {_pe}")
                    _ph_req = {
                        "parse_failed": True,
                        "reason": "矢量解析未提取到任何明细行（属性块为空/残缺），"
                                  "且 AI 语义层未补全",
                        "hint": "该图纸未识别出部件：请确认明细表是否为图块属性（ATTRIB）"
                                "承载，或改用支持视觉的 VLM 模型重解析",
                    }
                    _ok_ph = False
                    try:
                        _ok_ph = _m.db_save_parse(
                            parse_key, pdf_path=pdf_path,
                            product_name=parse_key, product_no="", img_dir="",
                            page_count=0, parts=[], assemblies=[], source="cad",
                            requirements=_ph_req)
                    except Exception as _se:                   # noqa: BLE001
                        print(f"[警告] 0 部件占位落库失败：{type(_se).__name__}: {_se}")
                    if _ok_ph:
                        print("[cad] 已落 0 件占位记录（source=cad，parse_failed=True）→ "
                              "界面会显示「已解析 · 0 个部件（识别失败）」，"
                              "不再出现「没有解析记录」的含糊报错")
                    else:
                        print("[错误] 0 件占位记录未落库 → 该图纸在列表/估价页仍会报「没有解析记录」")
    # 2026-10-09：local（本地几何解析）模式整个分支已删除。
    # 原分支做的事：local_parse() 抽 PDF 矢量 + 标题栏/明细栏文本，不调模型。
    # 下线后 PDF 只有 vlm 一条路（另加 bom 直读清单 xlsx）。
    elif not _reused:
        # 2026-10-09：原 else 分支 = demo 模式兜底（parts = DEMO_PARTS）。
        # demo 下线后，未知模式一律判为错误：宁可 0 部件并明确报错，
        # 也绝不能悄悄塞一份内置样例 —— 那会让用户误以为图纸解析成功了。
        print(f"[错误] 未知解析模式 {mode!r}（可用：vlm / cad / img / genbom）→ 结果为 0 部件")
        parts, recognized = [], None
    # ★ 2026-10-16 修复配套：人兜底缺口打印挪到模式分发链之外（img/genbom 会设置 data_gaps），
    #   确保既不会抢走 genbom/cad 的 elif 分发，也能在 vlm/img/genbom 之后正常输出缺口提示。
    if data_gaps:
        print("[人兜底缺口] " + "；".join(str(x) for x in data_gaps))
    if cancel_event and cancel_event.is_set():
        raise InterruptedError("用户取消了解析")
    # 产品名兜底：各模式解析出的值 → 再退到文件名（parse_key），避免产品节点顶着一个
    # 跟本图无关的名字，也避免与图内同号部件撞名（两个一模一样的 SBF-STR-1400QK 就是这么来的）。
    # ★ 2026-10-12：项目根 = 文件名（整体文件是「项目」）；树形状（项目→N 个产品→上层部件→子部件）
    #   由 build_tree 按 product_prefix 分组生成，此处只补挂多产品元数据，不再替换 children
    #   （旧代码在这里把 children 换成「每张总装图一棵树」，与「一个总装图号=一个产品」口径不符）。
    # ★ 2026-10-16d：部件 ↔ 物料库 规格/单位对齐（单一事实来源；vlm/img 与 cad 在此统一）。
    #   外购材料规格以基础资料库为准：命中库则物料键/用量单位/采购单位一律取库，
    #   消掉 AI 误锁"个" vs 库"张" 的假「缺换算 个→张」。cad 经 _attach_materials_to_parts
    #   已带库口径、此处幂等补强；vlm/img 经此获得与 cad 完全一致的对齐（用户要求 img==cad）。
    #   库权威：即便图纸/AI 锁了单位，只要与库不符就以库为准（用户口径：规格就是库的规格）。
    from business_logic.biz_part_reconcile import reconcile_parts
    _t_rc = time.time()
    reconcile_parts(parts, _engine().material_db())
    print("[计时] 部件↔物料库对齐 reconcile_parts %.1fs（%d 部件）"
          % (time.time() - _t_rc, len(parts)))
    # ★ 2026-10-24「分析材料」派生阶段（用户口径：部件自制由材料加工而成）：
    #   把每个自制板件拆成 基材/封边条/油漆 材料行，工序从部件移挂到基材行（用量按几何算准），
    #   父阶装配的几何（面积/体积）由下属板件聚合。材料规格/单位取材料库（c）。
    #   放在 reconcile 之后：派生出的材料行再跑一次对齐，确保库权威。
    try:
        from business_logic.biz_analysis_materials import derive_analysis_materials_safe
        _pn = _m.CONFIG.get("product_name") or parse_key
        if "混油" in parse_key and "混油" not in _pn:
            _pn = parse_key                       # 文件名含「混油」优先用于油漆派生判定
        _t_am = time.time()
        parts, recognized = derive_analysis_materials_safe(
            parts, recognized, _m.CONFIG, product_name=_pn,
            mdb=_engine().material_db(), log=(_llog.append if _llog else None))
        _np, _nm = _count_rows(parts)
        print("[计时] 分析材料派生 derive_analysis_materials %.1fs（部件 %d + 派生材料行 %d）"
              % (time.time() - _t_am, _np, _nm))
        reconcile_parts(parts, _engine().material_db())
    except Exception as _ame:                     # noqa: BLE001
        print("[警告] 分析材料派生跳过（%s: %s）" % (type(_ame).__name__, _ame))
    # ★ P0 T0.2（2026-11-13）parts 契约只读审计：在最终形态（含派生材料行）进建树前
    #   量一次脏行面（缺名 / qty 类型异常 / 携带编排态键）。**只读不改值** ——
    #   直接对输出做 normalize 会改变既有数字口径，须等四模式基线快照落地后再切。
    try:
        from common.part_schema import audit_parts as _audit_parts
        _aud = _audit_parts(parts)
        if _aud["missing_name"] or _aud["bad_qty"]:
            print("[契约审计] %d 行：缺名 %d · qty 类型异常 %d · 带编排态键 %d %s"
                  % (_aud["rows"], _aud["missing_name"], _aud["bad_qty"],
                     _aud["internal_key_rows"],
                     ("样本：" + " | ".join(_aud["warn_samples"][:3])) if _aud["warn_samples"] else ""))
        # 影子比对：试算归一结果并**只报告差异**（不替换原值）。这组数据是
        #   「normalize_part 正式接线」的前置依据 —— 差异面为 0 才可安全切换。
        from common.part_schema import shadow_diff as _shadow_diff
        _sd = _shadow_diff(parts)
        if _sd["changed"]:
            _sample = " | ".join(
                "%s: %r→%r" % (d["key"], d["before"], d["after"]) for d in _sd["items"][:3])
            print("[契约影子] 归一将改动 %d 处（%d 行）%s"
                  % (_sd["changed"], _sd["rows"], ("样本：" + _sample) if _sample else ""))
    except Exception as _cae:                     # noqa: BLE001
        print("[契约审计] 跳过（%s: %s）" % (type(_cae).__name__, str(_cae)[:60]))
    _t_bt = time.time()
    product = _m.build_tree(parts, assemblies=recognized,
                         product_name=(_m.CONFIG.get("product_name") or parse_key),
                         project_name=parse_key)
    print("[计时] 建树 build_tree %.1fs" % (time.time() - _t_bt))
    # ★ 2026-10-17 家居制造用量（板材张数 / 封边长度）—— 挂到产品上供前端展示。
    #   非阻塞：技能缺失或算不出来一律不挂，不影响估价主流程。
    try:
        from business_logic.biz_furnishing_usage import compute_furnishing_usage as _cflu
        _fu = _cflu(parts, _m.CONFIG, log=_llog.append if _llog else None,
                    default_drawing_no=str((tb_meta or {}).get("drawing_no") or "").strip())
        if _fu and isinstance(product, dict):
            product["furnishing_usage"] = _fu
    except Exception as _fe:                             # noqa: BLE001
        print("[家居用量] 跳过（%s: %s）" % (type(_fe).__name__, str(_fe)[:80]))
    if _multi:
        # _multi 是按「模型根图纸」拆的（可能细到每张总装图），这里按 product_prefix
        # 归并到产品节点上，只补元数据（表面处理/材质/has_bom），不动树形状。
        _info = {}
        # ★ 2026-10-30c：循环变量**绝不能叫 _m** —— _m 是入口缓存的引擎对象，
        #   跑到这里被覆盖成「产品信息 dict / None」，后面 _m.check_data_gaps() 直接崩
        #   （实测：多产品 PDF 解析 78% 报 'NoneType' object has no attribute 'check_data_gaps'）。
        #   与 2026-10-29 那次 _pr 改名同一类问题，本次把整段都改成 _pm。
        for _pm in _multi:
            _pf = ""
            for _p in (_pm.get("parts") or []):
                _pf = str(_p.get("product_prefix") or "").strip()
                if _pf:
                    break
            if not _pf:
                for _a in (_pm.get("assemblies") or []):
                    _pf = str(_a.get("product_prefix") or "").strip()
                    if _pf:
                        break
            if _pf and _pf not in _info:
                _info[_pf] = _pm
        for _c in (product.get("children") or []):
            if _c.get("type") != "product":
                continue
            _pm = _info.get(str(_c.get("product_prefix") or ""))
            if _pm:
                _c["surface_treatment"] = _pm.get("surface_treatment") or ""
                _c["material"] = _pm.get("material") or _c.get("material") or ""
                _c["has_bom"] = bool(_pm.get("has_bom"))
        product["multi_product"] = True
        _set_multi_product_counts(product)
    product["parse_source"] = parse_src      # db:vlm / db:manual / vlm / cad / img —— 界面据此提示来源
    product["parse_key"] = parse_key
    product["img_dir"] = parse_dir
    # ★ 2026-11-16（P0-2）：解析审计随产品树带出（明细表核对 + 技能机检）。
    #   只有 vlm 分支会填；其余模式不挂这个键 —— 前端/落库按「有则读」处理，
    #   这样「结果验证通过率」才第一次有可采集的数据源。
    if _vm_audit:
        product["audit"] = _vm_audit
    # img 模式：把模型给出的「量化基准假设」「人兜底缺口清单」挂到产品节点，
    # 供 BOM 确认页/前端展示（对应「以图识别BOM结构」输出逻辑的人兜底部分）
    if assumptions:
        product["assumptions"] = assumptions
    if data_gaps:
        product["data_gaps"] = data_gaps
    # ★ 2026-10-12，Item 4：图纸要求（技术要求/工艺要求）随产品树带出，
    #   供 web_gui  capture 进 STATE，再挂到 BOM 树根节点写库展示。
    #   vlm/img 路径走 _vlm_req（来自 _finalize_vlm_parse 汇总的 tb_meta），cad 路径走 tb_meta。
    if mode in ("vlm", "img"):
        _req = _vlm_req or {}
    elif "tb_meta" in locals():
        _req = (tb_meta or {}).get("requirements") or {}
    else:
        _req = {}
    if _req:
        product["requirements"] = _req
    # ★ 2026-11-10：缺口检测移到所有处理（建树/家居用量/多产品合并/requirements）完成后
    #   的最后一步，确保 parts 是最终状态再查缺口。
    _t_gap = time.time()
    missing = _m.check_data_gaps(parts)
    _np, _nm = _count_rows(parts)
    print("[计时] 数据缺口检测 check_data_gaps %.1fs（部件 %d + 材料行 %d，缺口 %d）"
          % (time.time() - _t_gap, _np, _nm, len(missing or [])))
    # ★ 2026-11-19：引擎最终产出（部件/材料行/缺口/产品）落日志
    if _rl:
        try:
            _rl.event("engine.finish", duration_s=time.time() - _t_gap,
                      # ★ 口径来源：树根上写的是 product_count / products（bom_tree 与
                      #   本函数），**没有** product_list 这个键 —— 旧写法恒取到 0，
                      #   多产品解析在 engine.finish 日志里永远显示 0 个产品，
                      #   现场按日志判断「产品丢了没丢」会被误导。
                      outs={"parts": len(parts or []), "material_rows": _nm,
                            "gap": len(missing or []),
                            "products": _out_product_count(product)},
                      snapshot={"product_name": (product or {}).get("name")
                                if isinstance(product, dict) else None},
                      extra={"note": "process_one_pdf 返回值（建树/缺口后）"})
        except Exception:                                # noqa: BLE001
            pass
    return product, parts, missing


def _out_product_count(product):
    """日志用的产品数：优先读 product_count，回退按清单/根节点类型推断。

    ★ 口径来源同 _set_multi_product_counts（只数 type=="product"）。
    """
    if not isinstance(product, dict):
        return None
    n = product.get("product_count")
    if isinstance(n, int):
        return n
    # 没写 product_count（单产品/老数据）就按同一口径自己数：只数 type=="product"
    n = len([c for c in (product.get("children") or [])
             if isinstance(c, dict) and c.get("type") == "product"])
    if n:
        return n
    n = len(product.get("products") or [])
    if n:
        return n
    return 1 if product.get("type") == "product" else 0


def _set_multi_product_counts(product):
    """多产品：在项目根上写「产品数 / 产品清单」，返回被计入的产品子节点。

    ★ 口径来源：backend/bom_tree.py::build_tree（第 796 行）——「产品数」只数
    `type == "product"` 的子节点，外购成品（`type == "外购成品"`）不计入自制产品数。

    2026-11-23 审查缺陷：这里原先写 `len(product["children"])`，把挂在项目层的
    外购成品/散件也算成产品，并且**覆盖**了 build_tree 已经算对的 product_count；
    实测「产品数」比界面产品列表多，还与同一个 dict 里按 type 过滤出来的
    `products` 自相矛盾（一个数 5、一个列 3）。
    """
    kids = [c for c in (product.get("children") or [])
            if isinstance(c, dict) and c.get("type") == "product"]
    product["product_count"] = len(kids)
    product["products"] = [{"drawing_no": _c.get("product_prefix") or "",
                            "name": _c.get("name") or "",
                            "material": _c.get("material") or "",
                            "surface_treatment": _c.get("surface_treatment") or "",
                            "has_bom": bool(_c.get("has_bom")),
                            "part_count": sum(1 for n in (_c.get("children") or [])
                                              if n.get("type") == "part")}
                           for _c in kids]
    return kids


def save_workbook(product, parts, missing, out):
    """构建并保存 Excel（含【单位换算】【数据缺口】表）。返回实际写入的路径
    （可能与传入的 out 不同——目标被占用时自动另存）。"""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = openpyxl.Workbook()
    ws = wb.active; ws.title = "分层BOM"
    hdr = BOM_HEADER
    ws.append(hdr)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0F5C8C")
        c.alignment = Alignment(horizontal="center")
    rows = []
    _engine().flatten(product, 0, rows)
    for r in rows:
        ws.append(r)

    # ★ 2026-10-13：在表头右侧空白格标注导出时间 —— 防止「旧窗口没关 / 旧副本」被当成最新导出
    #   （真实案例：用户开着改前解析的旧 Excel 对照界面，误判「层级不一致」；
    #    其实最新导出已与界面逐行一致。有时间戳一眼可辨文件新旧。）
    try:
        import datetime as _dt
        _tc = ws.cell(row=1, column=len(BOM_HEADER) + 2)
        _tc.value = f"导出时间：{_dt.datetime.now():%Y-%m-%d %H:%M:%S}"
        _tc.font = Font(bold=True, color="808080")
    except Exception:                                            # noqa: BLE001  # silent-by-design: 导出时间水印失败不影响 BOM 数据
        pass

    ws2 = wb.create_sheet("按部件汇总")
    ws2.append(["部件", "净用量(kg)", "毛用量(kg)", "材料费(元)", "人工费(元)", "工时(h)", "小计(元)"])
    for c in ws2[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="0F5C8C")
    # 递归列出所有产品与部件(含嵌套子部件)，部件套部件结构下不漏掉任何一层
    def _walk_summary(nodes):
        for nd in nodes:
            if nd.get("type") not in ("product", "assembly", "外购成品"):
                continue
            # ★ 2026-10-12：部件(装配件)行材料费不卷连累加下属外购/自制件费用，
            #   只计人工；产品行仍显示其总材料费(node.mat=下属叶子材料费之和)。
            _is_asm = nd.get("type") == "assembly"
            # ★ 2026-11-23 金额口径收口：材料费/人工费/小计三列是「元」，与报价明细同源，
            #   必须走 common.num_parse.money2（Decimal HALF_UP）；原先 float round(x,2)
            #   在 x.xx5 上会少一分，用户在报价单与这张汇总表之间对不平。kg/h 保持原精度。
            _mat = 0.0 if _is_asm else _money2(nd["mat"])
            _lab = _money2(nd["labor"])
            ws2.append([nd["name"], round(nd.get("w_net", 0), 4), round(nd.get("w_gross", 0), 4),
                        _mat, _lab, round(nd.get("hours", 0), 3), _money2(_mat + _lab)])
            _walk_summary(nd["children"])
    _walk_summary(product["children"])

    ws3 = wb.create_sheet("工序汇总")
    ws3.append(["工序", "单价(元/次)", "工时(小时/次)", "总次数", "工时合计(h)",
                "人工费合计(元)", "折合费率(元/小时)"])
    for c in ws3[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="0F5C8C")
    proc_sum = defaultdict(lambda: {"cnt": 0, "cost": 0.0, "price": 0.0, "hrs": 0.0, "unit_hrs": 0.0})
    owner_codes = {p.get("source", "") for p in parts}
    proc_db = _engine().process_db(owner_codes=owner_codes)
    for p in parts:
        comp_code = p.get("source", "")
        for proc, cnt in proc_db.infer(p):
            u = proc_db.price_of(proc, comp_code)
            punit = proc_db.unit_of(proc, comp_code)
            w = _engine().part_usage_weight(p)      # 复用 build_tree 的用量基准，口径一致
            # ★ 2026-10-11 修复导出崩溃：导出前 build_tree 用的是 p.get("qty",1)（缺省 1），
            #   但此处直接 p["qty"]；库里老记录/外购件可能没写 qty → KeyError 让整张表导不出。
            #   与 build_tree 同口径取 .get("qty",1)，视图能看、导出也能出。
            base = w if punit == "kg" else (p.get("qty") or 1)
            amt = u * cnt * base
            proc_sum[proc]["cnt"] += cnt * base
            proc_sum[proc]["cost"] += amt
            proc_sum[proc]["price"] = u
            # 工时与金额同基数：单次工时(小时/次) × 次数 × 基数
            proc_sum[proc]["unit_hrs"] = proc_db.hours_of(proc, comp_code)
            proc_sum[proc]["hrs"] += proc_db.hours_of(proc, comp_code) * cnt * base
    # 组装：逐层累加每个「部件」直属的部件数 × 该部件级组装单价（部件套部件各自递归）。
    # 注意：product["children"] 可能直接挂 leaf 部件（未分类），叶子没有 children 键，
    # 且嵌套子部件不应被重复计入其父的「组装」次数 —— 故递归只对 assembly 节点走直属部件。
    def _asm_cost(node):
        if node.get("type") != "assembly":
            return
        n_part = sum(1 for c in node.get("children", []) if c.get("type") == "part")
        pc = node["name"]
        p = proc_db.price_of("组装", comp_code=pc)
        h = proc_db.hours_of("组装", comp_code=pc)
        proc_sum["组装"]["cnt"] += n_part
        proc_sum["组装"]["cost"] += p * n_part
        if proc_sum["组装"]["price"] == 0.0:
            proc_sum["组装"]["price"] = p
            proc_sum["组装"]["unit_hrs"] = h
        proc_sum["组装"]["hrs"] += h * n_part
        for c in node.get("children", []):
            if c.get("type") == "assembly":
                _asm_cost(c)
    for nd in product["children"]:
        _asm_cost(nd)
    # 总装：逐产品汇总（每个产品树内部已按 comp_code=产品名 计过一次总装，项目根不重复计）。
    # 单价/单次工时按次数加权，避免多产品总装价不同时显示错值。
    _prods = [c for c in product["children"] if c.get("type") == "product"] or [product]
    for _p in _prods:
        _q = _p.get("qty") or 1
        _pn = _p.get("name") or ""
        proc_sum["总装"]["cnt"] += _q
        proc_sum["总装"]["cost"] += proc_db.price_of("总装", comp_code=_pn) * _q
        proc_sum["总装"]["hrs"] += proc_db.hours_of("总装", comp_code=_pn) * _q
    _tc = proc_sum["总装"]["cnt"] or 0
    if _tc:
        proc_sum["总装"]["price"] = round(proc_sum["总装"]["cost"] / _tc, 4)
        proc_sum["总装"]["unit_hrs"] = round(proc_sum["总装"]["hrs"] / _tc, 4)
    for proc, v in proc_sum.items():
        # 折合费率 = 人工费 ÷ 工时，反推「这台设备/这道工序实际多少钱一小时」
        # 人工费合计/折合费率都是金额 → 同一口径（工时仍 3 位、工序单价保持 4 位）
        rate = _money2(v["cost"] / v["hrs"]) if v["hrs"] else 0.0
        ws3.append([proc, v["price"], v["unit_hrs"], v["cnt"], round(v["hrs"], 3),
                    _money2(v["cost"]), rate])

    ws4 = wb.create_sheet("成本汇总")
    ws4.append(["项目", "金额(元)", "口径说明"])
    for c in ws4[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="0F5C8C")
    # 与界面、CSV 共用同一套口径：唯一来源 cost_summary()，避免导出与界面数值不一致
    _c = product.get("cost") or _engine().cost_summary(product)
    ws4.append([f"材料费合计（含损耗 {_c['waste_rate'] * 100:.1f}%）", round(_c["mat"], 2),
                "Σ 用量×(1+损耗率) → 换算采购单位 × 采购单价；废料也要买，故并入材料费"])
    ws4.append(["人工费合计", round(_c["labor"], 2), "Σ 工序次数 × 工序单价（含组装/总装）"])
    ws4.append(["小计（材料费+人工费）", round(_c["base"], 2), "= 材料费 + 人工费（三费计提基数）"])
    ws4.append([f"销售费用（{_c['sales_rate'] * 100:.1f}%）", round(_c["sales"], 2),
                "= 小计 × 销售费用率"])
    ws4.append([f"管理费用（{_c['admin_rate'] * 100:.1f}%）", round(_c["admin"], 2),
                "= 小计 × 管理费用率"])
    ws4.append([f"财务费用（{_c['finance_rate'] * 100:.1f}%）", round(_c["finance"], 2),
                "= 小计 × 财务费用率"])
    ws4.append(["期间费用合计", round(_c["period"], 2), "= 销售 + 管理 + 财务"])
    ws4.append(["总成本", round(_c["total"], 2), "= 小计 + 期间费用合计（对外报价基准）"])
    ws4.append(["工时合计(h)", round(product.get("hours", 0), 3), "Σ 工序单次工时 × 次数 × 基数"])
    _hrs = product.get("hours", 0)
    ws4.append(["人工费率(元/小时)", round(_c["labor"] / _hrs, 2) if _hrs else 0.0,
                "= 人工费 ÷ 工时（反推实际每小时人工成本）"])

    # 单位换算表：把所有用到物料的 采购单位→用量单位 换算摊开，供人工核对
    # ★ 2026-11-20（P3）：配置矩阵独立成一页 —— BOM 发 ERP/MES 时按 config_id
    #   区分同前缀的不同变体（宽/深/高/材质/门型），不再把多个配置折成一行。
    _cfg = {}
    for _p in parts or []:
        _cid = str(_p.get("config_id") or "").strip()
        if not _cid:
            continue
        _d = _cfg.setdefault(_cid, {
            "product": "", "label": "", "revision": "", "source": "",
            "attrs": {}, "count": 0, "conflict": 0,
        })
        _d["count"] += 1
        if _p.get("config_conflict"):
            _d["conflict"] += 1
        _nm = str(_p.get("name") or "").strip()
        _is_prod = bool(
            _p.get("_is_product_row")
            or str(_p.get("spec_note") or "").upper().startswith("PRODUCT"))
        if _is_prod:
            _d["product"] = _nm or _d["product"]
            _d["label"] = str(_p.get("config_label") or _d["label"])
            _d["revision"] = str(_p.get("revision") or _d["revision"])
            _d["source"] = str(_p.get("bom_source") or _d["source"])
            _d["attrs"] = dict(_p.get("variant_attrs") or _d["attrs"])
        else:
            _d["label"] = _d["label"] or str(_p.get("config_label") or "")
            _d["revision"] = _d["revision"] or str(_p.get("revision") or "")
            _d["source"] = _d["source"] or str(_p.get("bom_source") or "")
            _d["attrs"] = _d["attrs"] or dict(_p.get("variant_attrs") or {})
    if _cfg:
        ws_cfg = wb.create_sheet("配置矩阵")
        ws_cfg.append(["配置ID", "产品", "配置标签", "版本", "来源", "选项集",
                       "行数", "冲突行数"])
        for _c in ws_cfg[1]:
            _c.font = Font(bold=True, color="FFFFFF")
            _c.fill = PatternFill("solid", fgColor="0F5C8C")
        for _cid in sorted(_cfg):
            _d = _cfg[_cid]
            ws_cfg.append([
                _cid, _d["product"], _d["label"], _d["revision"], _d["source"],
                json.dumps(_d["attrs"], ensure_ascii=False, sort_keys=True),
                _d["count"], _d["conflict"],
            ])

    ws5 = wb.create_sheet("单位换算")
    ws5.append(["物料", "用量单位", "采购单位", "换算(1采购=?用量)", "采购单价(元)",
                "折合单价(元/用量单位)", "整单位进位", "说明"])
    for c in ws5[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="0F5C8C")
    mat_db = _engine().material_db()
    udb = _engine().unit_db()
    used = {}
    for p in parts:
        used.setdefault(p.get("material", ""), 0)
        used[p.get("material", "")] += p.get("qty", 0) or 0
    for mat in sorted(used):
        u = mat_db.usage_unit_of(mat)
        pu = mat_db.purchase_unit_of(mat)
        f = udb.factor(mat, u, pu)
        price = mat_db.rows.get(mat, {}).get("price", 0.0)
        unit_price = (price / f) if f else None
        # ★ 2026-11-02（用户口径「需要显示中文」）：「物料」列出中文名（品号跟在括号里），
        #   拆单物料的键是 ERP 品号，纯数字这张表没人看得懂；键本身仍是查库口径，没改。
        ws5.append([mat_db.display_name(mat) or mat, _engine().unit_label(u), _engine().unit_label(pu),
                    udb.describe(mat, u, pu),
                    round(price, 4),
                    round(unit_price, 6) if unit_price is not None else "缺换算",
                    "是" if udb.round_up(mat, u, pu) else "否",
                    udb.note(mat, u, pu)])

    # 数据缺口：材料库 / 工艺库 / 换算 / 单价 / 密度缺失清单（回答“缺啥数据”）
    ws6 = wb.create_sheet("数据缺口")
    ws6.append(["类型", "缺失项", "涉及部件"])
    for c in ws6[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="C0392B")
    # ★ 2026-10-14：改走 _gap_rows（与界面「数据缺口」页同源）。
    #   旧写法在这里另写一遍分类顺序与措辞，界面少算 7 类 ⇒ 「界面无缺口、Excel 有缺口」。
    _grows = _engine()._gap_rows(missing)
    if not _grows:
        ws6.append(["✓", "材料库/工艺库/换算/单价/密度数据齐全", "—"])
    else:
        for _r in _grows:
            ws6.append([_r["type"], _r["item"], ", ".join(_r["parts"])])

    path = _engine().safe_output_path(out)
    # 导出前统一「文本化」：凡以 = 开头的单元格内容（如 "= 各部件累加"、"= 材料费 + 人工费"），
    # openpyxl 会当成公式写入，Excel 打开显示 #NAME?、pandas 读成 NaN。这里强制降级为纯文本。
    try:
        for _ws in wb.worksheets:
            for _row in _ws.iter_rows():
                for _cell in _row:
                    if isinstance(_cell.value, str) and _cell.value.startswith("="):
                        _cell.data_type = "s"
    except Exception:                                            # silent-by-design: 文本化失败不阻断导出，Excel 仍可打开
        pass
    try:
        wb.save(path)
    except PermissionError as e:
        raise PermissionError(
            f"无法写入 {path}\n"
            f"已自动尝试另存仍失败，常见原因：\n"
            f"  ① Excel/WPS 正开着同名文件（关掉即恢复）\n"
            f"  ② 目录只读或无写权限：{os.path.dirname(path)}\n"
            f"  ③ 云同步盘(OneDrive/坚果云)正在同步占用") from e
    return path

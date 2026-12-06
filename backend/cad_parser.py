# -*- coding: utf-8 -*-
"""backend/cad_parser.py — CAD→BOM 三层架构门面（2026-10-20 单体拆分后）。

正文已按职责拆至六个子模块，本文件只做入口编排与按名 re-export：
  cad_dxf       DWG/DXF 转换与原始实体抽取
  cad_geometry  几何预处理（辅助层/轮廓/标注/视图聚类）
  cad_text      标题栏 / 明细表 / 文本 BOM 抽取
  cad_ai        VLM 调度与 JSON 打捞
  cad_frames    图框 / 区域检测与读图入口
  cad_trees     产品 / 模型树与帧候选

★ 铁律：re-export 一律**绝对点号路径**（from backend.cad_dxf import …）。
  2026-10-20 实测事故：斜杠写法（from backend/cad_dxf import …）是语法错误，
  整仓库 import 即崩；tests/test_no_slash_imports.py 已锁死该形态。

入口 analyze() 与 _analyze_impl() 保留在本文件（编排六模块的总装线）；
外部消费者（biz_cad_recognize / frame_quick_scan / biz_frame_render /
web_api / 各测试）经本门面的引用一律不变。
"""

from backend.cad_dxf import (  # noqa: F401  （按名 re-export）
    _ENT_RAW_KEY,
    _LIBREDWG_CACHE,
    _MTEXT_ESC,
    _MTEXT_FMT,
    _PROGRESS_CB,
    _dxf_codepage,
    _ent_repr_point,
    _ezdxf_raw,
    _libredwg_to_dxf,
    _oda_to_dxf,
    _pg,
    clean_mtext,
    find_libredwg,
    resolve_dxf,
    set_progress_cb,
)

from backend.cad_text import (  # noqa: F401  （按名 re-export）
    _ATTR_CORE_FIELDS,
    _ATTR_FIELD_MAP,
    _BOM_CODE_PATTERNS_STRICT,
    _BOM_CODE_PATTERN_RELAXED,
    _BOM_COL_ALIAS,
    _BOM_HEADER_BLOCK_RE,
    _MINGXI_NAME_KW,
    _TITLEBLOCK_NAME_KW,
    _TITLEBLOCK_TAGS,
    _attr_field_of,
    _build_attr_row,
    _cluster_rows,
    _detect_field,
    _infer_col_roles,
    _is_bom_code,
    _is_mingxi_row,
    _is_titleblock,
    _map_attribs,
    _map_col_to_field,
    _split_rows_by_code,
    _titleblock_meta_from,
    extract_block_attributes,
    extract_text_bom,
    extract_titleblock,
)

from backend.cad_geometry import (  # noqa: F401  （按名 re-export）
    AUX_LAYER_KW,
    _FRAMELESS_MAX_VIEWS,
    _FRAMELESS_MIN_ENTITIES,
    _TYPE_KW,
    _bind_annotations,
    _filter_aux,
    _grid_around,
    _grid_at,
    _group_contours,
    _guess_type,
    _is_aux_layer,
    _uniform_grid,
    cluster_views,
    fallback_view_frames,
    preprocess,
)

from backend.cad_ai import (  # noqa: F401  （按名 re-export）
    AI_ENRICH_APPEND,
    AI_IMG_MAX_COUNT,
    AI_IMG_MAX_SIDE,
    AI_SYSTEM,
    AI_TASK,
    AI_TASK_VISION,
    AI_TIMEOUT_DEGRADE,
    AI_TIMEOUT_MAIN,
    _ai_build_text_content,
    _DRAWNO_PREF,
    _FV_PAT,
    _TEXT_LABEL_MAP,
    _TITLE_BLOCK_NOISE,
    _ai_assign_text_fields,
    _ai_cache_key,
    _ai_chat_with_degrade,
    _ai_semantic_impl,
    _centroid_of,
    _extract_json_region,
    _field_value_ok,
    _img_part,
    _is_frame_like,
    _is_number,
    _loads_loose,
    _repair_json_round,
    _salvage_json_any,
    _salvage_truncated_array,
    _select_images_for_ai,
    _slim_for_ai,
    _text_label_field,
    _vlm_chat,
    ai_semantic,
    extract_text_sheets,
    summarize_blocks,
)

from backend.cad_frames import (  # noqa: F401  （按名 re-export）
    _FRAME_ASPECT_HI,
    _FRAME_ASPECT_LO,
    _FRAME_MIN_H,
    _FRAME_MIN_W,
    _FRAME_NAME_RE,
    _OUTLINE_GAP_RATIO,
    _TB_MARKERS,
    _TB_SHEET_PAT,
    _TB_STD_PAT,
    _TB_TOKEN_PAT,
    _THICK_PATS,
    _ZONE_FILL_RATIO,
    _ZONE_MAX_N,
    _ZONE_MIN_TEXT_H,
    _cluster_intervals,
    _detect_frames_by_titleblock,
    _merge_geometric_frames,
    _drop_container_frames,
    _drop_oversized_frames,
    _drawing_no_from_texts,
    _frame_index_of,
    _frame_meta,
    _frame_rows,
    _is_frame_block_size,
    _poly_area,
    _raw_ent_point,
    _read_cad_zones,
    _tb_has_drawing_no,
    _tb_marker_count,
    _tb_rect_texts,
    assign_to_frames,
    detect_frames,
    detect_frames_full,         # ★ 2026-11-26 检查/解析统一图框口径
    detect_residual_frames,     # ★ 2026-11-17 双遍检测（第二遍抓散线漏框）
    detect_zones,
    extract_multi_products,
    filter_raw_by_zones,
    frame_outline,
    frame_thickness,
    read_cad,
)

from backend.cad_trees import (  # noqa: F401  （按名 re-export）
    _DRAW_SUFFIX_RE,
    _STD_NO_RE,
    _product_key_of,
    build_model_tree,
    build_product_tree,
    list_frame_candidates,
)
import os  # noqa: F401  （_analyze_impl 用）
import re  # noqa: F401  （文本明细表产品归属用）


def analyze(path, cfg=None, image_path=None, use_ai=True,
            freecad_geom=None, multi=True, cancel_event=None, frame_indices=None,
            zone_indices=None, progress_cb=None, images=None, image_provider=None,
            keep_render_doc=False):
    """三层串联：① 解析 → ② 预处理 + 属性块直读 → ③ (可选)AI 语义兜底补全。

    frame_indices：前台勾选的图框下标集合（见 list_frame_candidates）。
        None / 空  = 用后台自动判定的全部图框（旧行为）；
        给了       = 只把这些框当图纸，其余一律忽略。

    zone_indices：前台勾选的大分区下标（见 list_frame_candidates 的 zones / detect_zones）。
        None / 空  = 不按分区筛选（旧行为，解析整个 DWG）；
        给了       = **矢量剔除**（2026-10-16 起下沉到①解析层）：read_cad 内部
                     doc 只读一次 → detect_frames + detect_zones → 分区外实体在
                     **抽取前就跳过**（不建 dict、不算面积），②预处理/②b属性块/
                     标题栏拿到的 raw 天生只剩选中分区；图框也只在选中分区内挑
                     （分区内无标准图框则无框，上层退化为单产品，不再造虚拟图框）。

    image_provider：可选回调 cb(frames, dxf_path, zones) → [图片路径]，语义层（③）出图用。
        None / 没给 = 用现成的 images 列表（旧行为）；
        给了       = **惰性按需**：只有真正要调③时才出图，且拿到的是②d 裁好的图框
                     （勾了分区/图框 → 只有选中区域），并带 limit 只渲语义层要的那几张。
                     旧版在 analyze 之前就把全图图框渲完（40 框渲 40 张只用 4 张），
                     且「属性块已覆盖 → 语义层跳过」时图照样白渲。

    2026-10-08 口径调整（用户明确）：**矢量解析为主，AI 识别为辅**。
      ②b 属性块直读是主路径 —— 图纸里填好的 ATTRIB 是权威数据，不调模型、不猜；
      ③  AI 只补矢量够不到的部分（无属性块的轮廓、扫描件、非标准块），
         并且会把 ②b 已确认的部件放进提示词，明确要求「不要重复输出」。
    """
    # ① keep_dxf：多产品模式要留着中间 DXF 给图框检测用（见 _ezdxf_raw 注释）
    #   return_doc：把已解析的 doc 顺手带出来，下面 detect_frames 直接复用，
    #   免得同一份 24MB DXF 被 ezdxf.readfile 解析两遍（实测省 4.8s）
    #   progress_cb：把「①解析层→②预处理→②b→②d」各阶段实时推给界面进度条。
    #     改前 cad 模式全程只有一个「准备中 3%」，用户盯着进度条完全不知道卡在哪
    #   （实测被反馈「解析进度预览不要用心跳机制给我读秒」）。现在每个真实节点都上报。
    set_progress_cb(progress_cb)
    try:
        return _analyze_impl(path, cfg, image_path, use_ai,
                             freecad_geom, multi, cancel_event, frame_indices,
                             zone_indices, images=images,
                             image_provider=image_provider,
                             keep_render_doc=keep_render_doc)
    finally:
        set_progress_cb(None)


def _products_from_text_tables(rows, tb_meta):
    """用「表 → 下方图号」构造产品/子装配，而不是靠图框矩形猜。

    ★ 2026-11-27（BTT1174 实测）：标题栏矩形切出来的 19 个框没有图号/名称，
    `extract_multi_products` 只能产出 19 个空根；而 126 行明细表本身已经带
    `_parent_code`（BTT1174-01…A5）。这里直接用表归属建产品：
      · 根产品：总装图号 BTT1174 / TT床（rows = 各子装配一行）
      · 子装配：BTT1174-01 / 左前右後立管 …（rows = 该表 4 行明细）
    这样 build_model_tree 的「N 的明细表列了 M」才有真实父子可展开。
    """
    if not rows:
        return []
    _groups = {}
    for r in rows:
        _pc = str(r.get("_parent_code") or "").strip()
        _pn = str(r.get("_parent_name") or "").strip() or _pc
        if not _pc:
            continue
        _groups.setdefault((_pc, _pn), []).append(r)
    if len(_groups) < 2:
        return []
    _root_code = str((tb_meta or {}).get("root_code") or "").strip()
    if not _root_code:
        _first = next(iter(_groups))[0]
        _root_code = re.match(r"^([A-Za-z]{2,}\d{2,})", _first).group(1) \
            if re.match(r"^([A-Za-z]{2,}\d{2,})", _first) else _first
    _root_name = str((tb_meta or {}).get("root_name") or "").strip() or _root_code
    _root_rows = []
    _sub_products = []
    _summary_codes = []
    _pack_kw = ("PE袋", "外箱", "紙板", "纸板", "保麗龍", "保丽龙", "束帶", "束带",
                "護角", "护角", "波浪紙", "波浪纸", "內盒", "内盒", "說明書", "说明书")
    _hw_kw = ("螺絲", "螺丝", "華司", "华司", "扳手", "螺母", "彈簧", "弹簧")
    for (_pc, _pn), _rs in _groups.items():
        if _pc == _root_code:
            continue
        # ★ 2026-11-27（BTT1174 实测）：A1-A3 的标题是「物料總表」，内容是
        #   01~19 各子装配的**汇总副本**（A1=01~04 16 行、A2=04~06 13 行…），
        #   把它们也挂进树 = 同一批部件计两遍。A4/A5 虽同名，但内容是五金/包装，
        #   明细表里没有对应子装配 → 单独保留并命名。
        _names = " ".join(str(r.get("name") or "") for r in _rs)
        if "物料總表" in _pn:
            if any(k in _names for k in _hw_kw) and any(k in _names for k in _pack_kw):
                _pn = "五金/包裝"
            elif any(k in _names for k in _hw_kw):
                _pn = "五金配件"
            elif any(k in _names for k in _pack_kw):
                _pn = "包裝材料"
            else:
                _summary_codes.append(_pc)
                continue          # A1-A3 汇总副本，不进树（明细表已覆盖）
        _root_rows.append({"code": _pc, "name": _pn, "qty": "1",
                           "drawing_no": _pc,
                           "_src": "text_root", "_seq": str(len(_root_rows) + 1)})
        # ★ 2026-11-27（BTT1174 实测）：子装配下的明细行很多是「序號」列
        #   （code_from_seq），没有自己的图号；它们实际画在标题为 _pc 的
        #   子装配图里 → 图号必须继承表标题的 _pc，而不是留空或拿行号顶。
        for _r in _rs:
            if not str(_r.get("drawing_no") or "").strip():
                _r["drawing_no"] = _pc
        _sub_products.append({
            "outline": None, "thickness_mm": None,
            "drawing_no": _pc, "name": _pn,
            "project_name": "", "content": "", "face": "",
            "material": "", "scale": "", "version": "",
            "process_route": "", "surface_treatment": "",
            "rows": _rs, "row_count": len(_rs),
            "dims": [], "texts": [], "frame": {},
            "frame_block": "text_table",
            "frame_role": "assembly", "role_cn": "子装配",
            "is_product": True,
        })
    _root = {
        "outline": None, "thickness_mm": None,
        "drawing_no": _root_code, "name": _root_name,
        "project_name": "", "content": "", "face": "",
        "material": "", "scale": "", "version": "",
        "process_route": "", "surface_treatment": "",
        "rows": _root_rows, "row_count": len(_root_rows),
        "dims": [], "texts": [], "frame": {},
        "frame_block": "text_table_root",
        "frame_role": "assembly", "role_cn": "产品总装图",
        "is_product": True,
    }
    if isinstance(tb_meta, dict):
        tb_meta["summary_codes"] = list(_summary_codes)
    return [_root] + _sub_products


def _analyze_impl(path, cfg=None, image_path=None, use_ai=True,
                  freecad_geom=None, multi=True, cancel_event=None, frame_indices=None,
                  zone_indices=None, images=None, image_provider=None,
                  keep_render_doc=False):
    """analyze() 的实现体（拆出来只为让 progress_cb 的安装/清理成对出现）。

    image_provider —— 可选回调 cb(frames, dxf_path, zones) → [图片路径]，语义层出图用。
      给了就**惰性调用**：只有真正要调③语义层时才出图，且拿到的是②d 裁好的图框
      （勾了分区/图框 → 只有选中区域）；没给就用现成的 images 列表（旧行为）。
    """
    # ★ 大分区矢量剔除（2026-10-16 起下沉到①解析层）：前台勾了分区 →
    #   read_cad(zone_indices=…) 内部就在抽取前把分区外实体跳过了（详见 _read_cad_zones），
    #   ②预处理/②b属性块/标题栏拿到的 raw 天生只剩选中分区，不存在「切完框再裁已污染」。
    # ★ 2026-12-01：检查阶段需要同一份 doc 继续出图；旧版在②d 用完就丢，
    #   导致 `_prepare_drawing_images` 再 readfile 一遍 122MB DXF（A12 实测）。
    #   默认 False 保持解析调用方行为不变；只有 cad_precheck.prepare 显式请求保留。
    _render_doc = None
    raw = read_cad(path, keep_dxf=bool(multi), return_doc=bool(multi),
                   zone_indices=zone_indices, no_copy=bool(keep_render_doc))      # ①
    _pg(18, "① 解析层完成（%s）→ 进入 ② 预处理层" % (raw.get("reader") or "?"))
    # ★★ 过滤铁律（2026-10-12 用户指令「所有代码都得加这个过滤」）：只要前台勾选了分区，
    #   剔除就必须成功生效 —— 分区识别失败 / 勾选下标越界 / 抽取未带分区结果 一律**报错中止**，
    #   绝不允许静默退化成全量解析（旧版 except 后 _zone_keep_frames=None 继续跑，
    #   用户拿到的就是没过滤的「假全量」，且毫无提示）。
    _zone_keep_frames = None
    if zone_indices:
        # read_cad 内部识别不到分区 / 下标越界会直接抛 RuntimeError；这里再兜一层
        # （raw 被外部替换等极端情况），保证铁律在任何分支下都成立。
        _sel = raw.get("_zones") or []
        _keep = raw.get("_zone_keep_frames")
        if not _sel or _keep is None:
            raise RuntimeError(
                "大分区过滤未生效 → 按铁律中止解析（绝不静默全量）：raw 未带分区剔除结果")
        _zone_keep_frames = _keep
        _zf = raw.get("zone_filtered") or {}
        _pg(20, "① 解析层 · 分区剔除完成（保留 %s）：剔除图元 %s"
              % ("/".join(str(z.get("name") or "") for z in _sel),
                 " ".join("%s-%d" % (k, v) for k, v in (_zf.get("dropped") or {}).items()
                          if v) or "无"))
    prepared = preprocess(raw)        # ②
    # ★ 2026-10-19（性能）：把**源文件路径**写进 layer2 —— AI 语义层结果缓存键
    #   必须锚定它。旧口径拿 prepared["dxf_path"]（LibreDWG 重转的中间 DXF）当键，
    #   每次进程重启/重转该文件 mtime 都变 → 缓存永远 miss（实测复解析照调模型 62.5s）。
    #   源 DWG 路径 + 自身 mtime 才是稳定锚点；独立调用方（无 src_path）退回旧口径。
    prepared["src_path"] = path
    _pg(49, "② 预处理完成（轮廓 %d）→ ②b 属性块直读"
          % (prepared.get("contour_count") or 0))
    prepared["dxf_path"] = raw.get("source") or ""
    attrs, tb_meta = extract_block_attributes(prepared)     # ②b 矢量解析（主）
    _pg(53, "②b 属性块直读成功（%d 行，权威数据不经过模型）" % len(attrs))
    # ★ 2026-11-26：3DSOLID 三维 DWG 走 OpenCADStudio 量测兜底。
    #   这类图纸 LibreDWG→DXF 会把 ACIS 数据丢掉（B12217 实测 297 个 3DSOLID、
    #   acis_data 0 字节），②b 必然 0 行；OCS 能直接读原 DWG，按实体包围盒
    #   产出「几何 BOM 行」（同尺寸聚合数量），并渲染整图预览。
    #   只在属性块/文本 BOM 为空时接管，绝不污染已有二维料单。
    _solid3d = None
    try:
        from backend import cad_solid3d as _s3
        if _s3.has_3d_solids(path, raw.get("source") or "", raw=raw):
            _pg(53, "②b-3 三维实体：OpenCADStudio 量测中（3DSOLID 不丢数据）")
            _dn = (raw.get("source_identity") or {}).get("drawing_no") or ""
            if not _dn:
                _dn = os.path.splitext(os.path.basename(path))[0]
                _dn = _dn.replace(" 三视图", "").strip()
            _solid3d = _s3.extract(path, drawing_no=_dn, capture=True)
            if _solid3d:
                _pg(54, "②b-3 三维实体量测完成：%d 个实体 / %d 个有效 / 最大装配 %d 件"
                      % (_solid3d.get("solid_count") or 0,
                         _solid3d.get("valid_count") or 0,
                         _solid3d.get("selected_cluster_solids") or 0))
                if (not attrs) and (_solid3d.get("rows") or []):
                    attrs = list(_solid3d.get("rows") or [])
                    _pg(54, "②b-3 三维实体接管料单：%d 行几何 BOM（材质留空交物料规则）"
                          % len(attrs))
    except Exception as _s3e:                               # noqa: BLE001
        print("[三维实体] 接入失败（不阻断主解析）：%s: %s"
              % (type(_s3e).__name__, str(_s3e)[:120]))
    # ★ 2026-10-19：②b-2 文本 BOM 提取（块内 TEXT 实体模式）
    #   ATTRIB 为空但图纸有 BOM 表头块（bom_spec_01 等）+ 独立 TEXT 数据时，
    #   走文本提取路径。与 ATTRIB 路径互补，不互相覆盖。
    # ★ 2026-11-27（BTT1174 实测根因）：旧版 `if not attrs` 才走文本明细表 —
    #   属性块只要读出**标题栏**的 3 行（標記/審核/未注公差）就把 130 行真明细表
    #   整条跳过。明细表是图纸的权威料单，必须**无条件提取**，再按行数/表头证据
    #   决定谁主谁补；标题栏行永远不能覆盖表格行。
    try:
        text_rows, text_tb = [], {}
        text_rows, text_tb = extract_text_bom(prepared)
        if text_rows:
            _txt_n = len(text_rows)
            _attr_n = len(attrs or [])
            # 表头锚定的表格行数 ≥ 属性块行数（且至少 3 行）→ 表格接管。
            # 属性块仍是权威的场景（真 ATTRIB 明细表，行更多）不会被抢。
            if _txt_n >= max(3, _attr_n):
                attrs = text_rows
                _pg(53, "②b-2 文本明细表接管（%d 行 / %d 张表，属性块 %d 行让位）"
                    % (_txt_n, int((text_tb or {}).get("table_count") or 0), _attr_n))
            elif _attr_n:
                # 属性块更多：表格行只补属性块没有的行（按 code+_table 去重）
                _seen = {(str(a.get("code") or "").strip(),
                          str(a.get("_table") or "").strip()) for a in attrs}
                for _r in text_rows:
                    _k = (str(_r.get("code") or "").strip(),
                          str(_r.get("_table") or "").strip())
                    if _k not in _seen:
                        attrs.append(_r)
                        _seen.add(_k)
                _pg(53, "②b-2 文本明细表补充 %d 行（属性块 %d 行保留为主）"
                    % (len(text_rows), _attr_n))
        # ★ 2026-11-30 修正（BTT1174 二次实测）：标题栏回退**不能在 `if text_rows`
        #   里面做** —— 属性块明细表能读出 80 行、文本明细表 0 行时，整段被跳过，
        #   `tb_meta` 只剩空 dict：产品名/图号/組立尺寸全丢，产品根合成与规格自然
        #   不成立。标题栏是图纸身份的唯一权威，与明细表走哪条路无关，必须无条件合流。
        if text_tb:
            tb_meta.update(text_tb)
        _pre_tb = prepared.get("titleblock") or {}
        for _k in ("drawing_no", "name", "spec", "width_mm", "depth_mm",
                   "height_mm", "material", "process_route", "surface_treatment"):
            if not tb_meta.get(_k) and _pre_tb.get(_k):
                tb_meta[_k] = _pre_tb[_k]
        if not tb_meta.get("root_code") and tb_meta.get("drawing_no"):
            tb_meta["root_code"] = tb_meta["drawing_no"]
        if not tb_meta.get("root_name") and tb_meta.get("name"):
            tb_meta["root_name"] = tb_meta["name"]
    except Exception as _tb_e:                           # noqa: BLE001
        print("[文本BOM] 提取异常（不阻断，交 AI 层）：%s: %s"
              % (type(_tb_e).__name__, _tb_e))
    # ②d 多产品：一张图框 = 一张图纸 = 一个产品（2026-10-10）
    #    旧版全图混在一起聚合，多图框图纸的 titleblock_meta 会互相覆盖、明细表分不清归属。
    #    这里先切框再解析，products 为空时上层行为与旧版完全一致。
    frames, products, product_tree = [], [], []
    model_tree = {"roots": [], "flat": [], "node_count": 0}
    _resid = []      # ★ 2026-11-17 双遍检测的散线候选框（只报告，不并入 frames）
    if multi:
        try:
            # 复用 read_cad 已解析的 doc；用完立刻释放，不随 raw 长期持有
            _doc = raw.pop("_doc", None)
            if keep_render_doc:
                _render_doc = _doc
            try:
                _pg(55, "②d 图框检测中（按图框块切分图纸）")
                # ★ 2026-10-16：分区模式下 ①解析层（_read_cad_zones）已经在**同一份 doc**
                #   上跑过 detect_frames 了 —— 直接复用，不拿同一份 24MB doc 再扫一遍
                #   （旧版这里会重复扫一次，纯浪费）。非分区模式照旧自己检测。
                _pre = raw.get("_zone_frames_all")
                # ★ 2026-11-26：图框检测统一走 detect_frames_full（检查阶段同一入口）。
                #   这里只取块框 + 散线候选；标题栏几何补框仍留在下面按
                #   「前台是否勾选分区/图框」决定是否执行，保持原解析口径不变。
                _full = detect_frames_full(
                    raw, doc=_doc, prepared=prepared,
                    initial=(_pre if _pre is not None else None),
                    allow_geometric=False)
                frames = list(_full.get("frames") or [])
                _resid = list(_full.get("residual") or [])
                if _pre is not None:
                    _pg(60, "②d 图框复用①解析层结果（%d 个图框 = %d 张图纸）"
                          % (len(frames), len(frames)))
                else:
                    _pg(60, "②d 图框检测成功（%d 个图框 = %d 张图纸）"
                          % (len(frames), len(frames)))
                # ★ 2026-11-17（外部调用流水线第 2 招：双遍检测）：
                #   第一遍只认「块名含图框」的 INSERT —— 散线画的图框永远认不出
                #   （亚振实测：数据层 14 个 2026新图框1 块实例，而图纸上共 15 个图框，
                #   第 15 个是散线画，那一张图的产品整张丢失）。
                #   第二遍：对**未被任何已有框覆盖**的线条聚簇，产出候选框。
                #   ⚠ 只产出候选、**不并入 frames** —— 自动并入会把图外说明栏/大样图
                #   当产品框，凭空多出假产品（假改善比不改善更糟）。交前端/人工确认。
                if _resid:
                    _pg(60, "②d 双遍检测：发现 %d 个未被认领的散线候选框（未并入，"
                            "待确认）" % len(_resid))
                else:
                    _pg(60, "②d 双遍检测：无漏框嫌疑")
                _frames_all = frames        # 全量引用：分区下标口径要与 /api/cad/frames 一致
                # 前台勾选过滤（下标选出 index=True 的框）。None/空 = 不做过滤，与旧行为一致。
                # ⚠ 必须在 extract_multi_products 之前裁好 —— 产品树是按框归组的，
                #   先解析再裁会让 already_confirmed / 明细表归属全部错位。
                if frame_indices:
                    keep = {int(x) for x in frame_indices}
                    frames = [f for i, f in enumerate(frames) if i in keep]
                # ★ 大分区裁框（detect_zones，2026-10-12）：只保留选中分区内的图框。
                #   别区矢量已在①解析层抽取时剔除（见 read_cad 的 zone_indices），
                #   这里只裁「哪些框算图纸」；分区内无标准图框 → 无框，
                #   上层退化为单产品（用户明确：那两个分区不需要解析，能剔干净即可）。
                #   ⚠ 下标口径：frame_indices / _zone_keep_frames 都按**全量** frames 编号，
                #     而上面的 frame_indices 过滤已把 frames 换成新 list（enumerate 会重编号）——
                #     所以这里必须回到 _frames_all 上做「分区 ∩ 勾选」交集，不能用裁过的 frames。
                if _zone_keep_frames is not None:
                    _fi_keep = {int(x) for x in frame_indices} if frame_indices else None
                    frames = [f for i, f in enumerate(_frames_all)
                              if i in _zone_keep_frames
                              and (_fi_keep is None or i in _fi_keep)]
                    _pg(62, "②d 分区裁框完成（选中分区内 %d 张图纸）" % len(frames))
                    if not frames:
                        print("[分区] 选中分区内没有标准图框 → 不建多产品"
                              "（该分区矢量已保留，按单产品退化）")
            finally:
                _doc = None
            # ★ 2026-11-06（用户铁律「框内有栏位即图框」）：无论块判定是否已出帧，都跑几何
            #   兜底，把「框内含栏位的独立框」并回来（重叠去重，避免与块帧重复计入）。
            #   覆盖「图框是画出来的线、块名识别不到」的图纸（如 Module Sofa-Seat module.dwg：
            #   仅靠块判定只认出 1 个组件块，实际 12 个手绘图框全被漏掉）。
            #   ⚠ 前台已勾选分区/图框时必须严格尊重用户选择，不偷偷加框 → 此分支跳过。
            if not zone_indices and not frame_indices:
                try:
                    _tb_frames = _detect_frames_by_titleblock(prepared)
                except Exception as _tbe:                        # noqa: BLE001
                    _tb_frames = []
                    print("[图框] 标题栏矩形切分异常（不阻断，退视图聚类）：%s: %s"
                          % (type(_tbe).__name__, str(_tbe)[:80]))
                if _tb_frames:
                    if not frames:
                        frames = _tb_frames
                        _pg(61, "②d 无图框块 → 按标题栏矩形切分成功（%d 张图纸）" % len(frames))
                    else:
                        _before = len(frames)
                        frames = _merge_geometric_frames(frames, _tb_frames)
                        # ★ 2026-11-14 诊断：逐帧打印尺寸与框内文字数，用于判定容器帧
                        #   （YD108B 的整图纸块帧 vs 8 个标题栏框，谁才是「一张图纸」）。
                        try:
                            _tg = prepared.get("texts") or []
                            _ds = []
                            for _fi, _fr in enumerate(frames):
                                _fx0 = float(_fr.get("x0")); _fx1 = float(_fr.get("x1"))
                                _fy0 = float(_fr.get("y0")); _fy1 = float(_fr.get("y1"))
                                _fw = abs(_fx1 - _fx0); _fh = abs(_fy1 - _fy0)
                                _fn = 0
                                for _t in _tg:
                                    _p = _t.get("pos") or (None, None)
                                    if _p[0] is None or _p[1] is None:
                                        continue
                                    if _fx0 <= _p[0] <= _fx1 and _fy0 <= _p[1] <= _fy1:
                                        _fn += 1
                                _ds.append("#%d %.0f×%.0f 文字%d" % (_fi, _fw, _fh, _fn))
                            _pg(61, "②d 帧诊断：%s（全图文字 %d）"
                                    % (" | ".join(_ds), len(_tg)))
                        except Exception:                    # noqa: BLE001
                            pass
                        # ★ 2026-11-13（出图提速）：丢掉「把 ≥2 个更细图框整个包住」的
                        #   容器帧（YD108B：$CAXA_FRAM 整图纸块 + 8 个标题栏框，9 帧里
                        #   第 1 帧完全覆盖其余 8 帧 → 整图白重画一遍，单帧约 200s）。
                        _n_c = len(frames)
                        frames = _drop_container_frames(frames)
                        if _n_c - len(frames) > 0:
                            _pg(61, "②d 剔除容器帧 %d 个（内容已被内层图框完整覆盖，"
                                    "避免整图重复渲染）→ 保留 %d 张图纸"
                                 % (_n_c - len(frames), len(frames)))
                        # ★ 2026-11-14（出图提速）：再剔「尺度异常」的整图纸容器帧。
                        #   YD108B 的块帧 bbox 148500×105000mm（A3 应为 420×297，块参照被
                        #   放大约 353 倍），框内 55514 图元 ≈ 全量 → 单帧出图 521s、9 帧 78 分钟；
                        #   而它与 8 个标题栏框不同区域，_drop_container_frames 的中心点判据剔不掉。
                        _n_o = len(frames)
                        frames = _drop_oversized_frames(frames)
                        if _n_o - len(frames) > 0:
                            _pg(61, "②d 剔除尺度异常帧 %d 个（整图纸块被缩放，框内≈全量图元，"
                                    "单帧重画整图）→ 保留 %d 张图纸"
                                 % (_n_o - len(frames), len(frames)))
                        if len(frames) > _before:
                            _pg(61, "②d 几何补帧：块判定 %d 帧 + 标题栏矩形补 %d 帧 = %d 张图纸"
                                 % (_before, len(frames) - _before, len(frames)))
                    # ★ 2026-11-16（亚振无锡实测，用户「解析不出 BOM」）：14 个图框块
                    #   `2026新图框1` 引用 14 次，但块定义里只有 2 个实体、0 条文字 ——
                    #   全是**空框**；顶层文字只有 41 条，且全是柜体布置标注
                    #   （冰箱/油烟机/碗碟篮客供/cm 标尺/√），没有标题栏、没有明细表、
                    #   没有板件名与规格。BOM 抽不出来是**数据本身没有**，不是链路卡住。
                    #   这里显式写出来，避免用户把「无料单」误判成「解析死循环」。
                    if frames and not any(str(f.get("drawing_no") or "").strip() for f in frames):
                        _pg(61, "②d 警告：%d 个图框全部无图号/无标题栏 —— 本图不含明细表，"
                                "抽不出料单只能靠图面文字推断（亚振这份是柜体布置图，"
                                "图上只有冰箱/油烟机/拉篮与 cm 标尺）。如需完整 BOM，"
                                "请提供带标题栏与明细表的生产图纸" % len(frames))
                    # ★ 2026-11-17 坐标口径标记（修「按框出图全空白」）：
                    #   本函数在 raw/doc 上按 mm_per_unit 做了单位归一（放大绘制的图会被
                    #   缩回真 mm，YD108B 实测 148500 单位 → 297mm），**图框 bbox 也随之
                    #   变成 mm**；而按框出图读的是磁盘 DXF（仍是原始单位）→ 框与图面
                    #   坐标系错 500 倍，裁出来的图必然空白。这里打标，出图侧按同一因子换算。
                    try:
                        _mmu = float((raw.get("units") or {}).get("mm_per_unit") or 1.0)
                    except Exception:                    # noqa: BLE001
                        _mmu = 1.0
                    if _mmu != 1.0:
                        for _f in frames:
                            _f["_in_mm"] = True
                            _f["_mm_per_unit"] = _mmu
                        _pg(61, "②d 图框坐标已随单位归一（1 单位 = %g mm）→ 出图侧需换算回绘图单位"
                                % _mmu)
                    _frames_all = frames
            products = extract_multi_products(prepared, frames, cancel_event=cancel_event)
            # ★ 2026-11-27（BTT1174 实测）：标题栏矩形框没有图号/名称时，多产品
            #   只会产出空根；但文本明细表每行已带 `_parent_code`（表下方图号）。
            #   有 ≥2 张表 → 用表归属重建产品/子装配，这是图纸自己写死的层级。
            _tp = _products_from_text_tables(text_rows, text_tb)
            if _tp and len(_tp) >= 3:
                products = _tp
                _pg(62, "②d 文本明细表建产品：1 个总装 + %d 个子装配（%d 行明细）"
                      % (len(_tp) - 1, len(text_rows)))
                # ★ 2026-11-27（BTT1174 实测）：A1-A3「物料總表」是上方 01~04/04~06…
                #   的汇总副本，产品树已排除；但 attrs 仍带着这 43 行，会被落成
                #   cad_parse_parts → bom_tree 再按同名造出「床板橫管#1」等幽灵节点。
                #   汇总副本只保留在 trace（text_rows）里，**不进部件行**。
                _sum_codes = set(text_tb.get("summary_codes") or [])
                if _sum_codes:
                    _n_before = len(attrs)
                    attrs = [r for r in attrs
                             if str(r.get("_parent_code") or "") not in _sum_codes]
                    _pg(62, "②d 剔除物料總表汇总副本 %d 行（attrs %d→%d）"
                          % (_n_before - len(attrs), _n_before, len(attrs)))
            #   ⚠ 产品数按 is_product 计（非产品框并入最近总装图、以 _not_product 随行）；
            #     基号=图号去尾序（26040271-01…04 → 26040271）仅供对订单，不代表产品数。
            product_tree = build_product_tree(products)
            # ★ 2026-11-16（亚振无锡实测）：**产品数是归集后的根节点数，不是图框数**。
            #   旧口径把「14 张图纸」直接当「14 个产品」打进日志，看起来像解析出了 14 个产品，
            #   实际同一产品的多张视图（A 立面的立面/剖面/平面共 7 张）靠图号合并成 1 个产品。
            #   这里改成根节点数，日志与前端显示同口径。
            _pt = product_tree or []
            _n_prod = len(_pt.get("roots") or []) if isinstance(_pt, dict) else len(_pt)
            _pg(63, "②d 多产品装配成功（%d 张图纸 → %d 个产品 / %d 个基号）"
                  % (len(frames), _n_prod,
                     len({(p.get("drawing_no") or "").split("-")[0]
                           for p in products if p.get("drawing_no")})))
            # ★ 模型计算层级（明细表归属关系，非图号前缀启发式）—— 2026-10-10 主口径
            model_tree = build_model_tree(products)
            _pg(67, "②d 模型层级计算成功（%d 个节点，父子取自明细表）"
                  % (model_tree.get("node_count") or 0))
        except InterruptedError:                            # 取消解析：必须原样上抛，否则会被下面的 except Exception 吞掉
            raise
        except Exception:                                   # noqa: BLE001
            frames, products, product_tree = [], [], []
            model_tree = {"roots": [], "flat": [], "node_count": 0}
        # ★ 2026-10-22（去重复动作）：中间 DXF（DWG→ *_lrdwg.dxf）**不删**。
        #   旧版图框检测用完就删，但紧接其后的两个消费方要同一份文件：
        #   ③ 几何副驾驶 FreeCAD 量测、语义层按图框出图。删了 → cad_dxf 的磁盘级
        #   缓存（mtime 守卫）失效，同一张 DWG 一次解析至少重转 2 遍（实测 5~15s/遍）。
        #   保留符合 cad_dxf 既有设计（「盘上产物比源文件新就直接用」）；源 DWG
        #   改名/改内容 → mtime 守卫自动失效重转，不会误命中。
    # ★ 2026-10-19（性能）：0 图框 → 「视图聚类」兜底框**在解析层就地算**：
    #   raw 已在手，cluster_views 零额外 I/O；结果随 view_frames 带出，语义层
    #   出图直接拿去渲染。旧行为是出图阶段把 14MB DXF 整个重读一遍再聚类
    #   （实测 ~16s/次，每次解析必犯）。勾了分区时不造（分区语义由图框/分区
    #   矩形承载，兜底聚类会跨区混图）。
    _view_frames = []
    if not frames and not zone_indices:
        try:
            # ★ 2026-10-21：复用 preprocess 已算好的 views —— 旧版这里让
            #   fallback_view_frames 内部再 cluster_views 一次，同一份 raw 聚两遍。
            #   实测 A项目 124 个视图、单次聚类 2.3s，等于每次解析白烧 2.1s。
            _view_frames = fallback_view_frames(raw, views=prepared.get("views"))
        except Exception:                                    # noqa: BLE001
            _view_frames = []
    # 多产品时标题栏取「根产品」的（图号不含 '-'），避免被部件图/下料图的标题栏覆盖
    if products:
        for p in products:
            no = (p.get("drawing_no") or "").strip()
            if no and "-" not in _DRAW_SUFFIX_RE.sub("", no) and p.get("name"):
                _keep_tb = dict(tb_meta or {})
                tb_meta.update({"drawing_no": p.get("drawing_no"), "name": p.get("name"),
                                "material": p.get("material"), "scale": p.get("scale"),
                                "version": p.get("version"),
                                "process_route": p.get("process_route"),
                                "surface_treatment": p.get("surface_treatment")})
                # ★ 2026-11-30：旧实现整字典重赋，把文本表 root_code/root_name
                #   和 Model 标题栏 spec 一起丢掉 → 后续 _apply_overall_dims 拿不到
                #   产品图号，产品行只剩名称。这里保留已有键，只覆盖产品身份字段。
                for _k, _v in _keep_tb.items():
                    if _k not in tb_meta or not tb_meta.get(_k):
                        tb_meta[_k] = _v
                tb_meta["root_code"] = tb_meta.get("root_code") or p.get("drawing_no") or ""
                tb_meta["root_name"] = tb_meta.get("root_name") or p.get("name") or ""
                break
    # ★ 2026-10-16 口径：图纸要求（技术要求 / 工艺要求）抽取**不再放在 ②b 属性块直读这里**，
    #   统一收口到融合步（business_logic/biz_cad_recognize.cad_recognize 的「AI + 轮廓一次分析」段）
    #   确定性抽取；②b 只管明细栏 / 标题栏 ATTRIB 直读。
    #   单位/换算/单价/工序/规格翻译等缺口统一收口到「解析期一次性 AI 补缺」(_ai_supplement_bom, 合并 1 次调用)
    _unit_gaps = []
    # 收集仍缺单位的部件（交给红标缺口流程，不再默认成「件」）
    def _walk_u(ns):
        for n in ns:
            if isinstance(n, dict):
                if not (n.get("unit") or "").strip() and n.get("name"):
                    _unit_gaps.append(str(n.get("name") or ""))
                _walk_u(n.get("children") or [])
    for _p in (products or []):
        _walk_u([_p])
    # ★ 2026-11-17（方法层落地）：尺寸链重建（C）→ 语义分类（D）→ 确定性补链（E）。
    #   判据只认「图上有尺寸标注」（prepared["dims"] 非空），不看 attrs：
    #   亚振这张图 attributes=3，但那 3 条是**标尺刻度被误当编码**（审计报告 P0-2），
    #   不是明细表；拿 attrs 非空当"有明细表"会把最需要这条路径的图直接挡掉。
    #   纯确定性、零模型成本、不读文件（入参是 prepared 已有的 dims + frames），
    #   实测 1085 标注建 498 条链耗时 0.01s；有明细表的图多算一次也无害（可反向复核尺寸）。
    #   产出挂 out["dim_chains"]，供 AI 语义层与前端共用；链明细只留多段链并截断 80 条，
    #   单段链已有 stats 统计口径，不占体积。
    _dim_chains = None
    _all_chains = []
    try:
        if prepared.get("dims"):
            from . import cad_dim_chain as _dch
            _sum = _dch.summarize(prepared.get("dims"), frames=frames or _view_frames)
            _all_chains = _sum["chains"]
            _dim_chains = dict((k, v) for k, v in _sum.items() if k != "chains")
            _dim_chains["chains"] = [c for c in _sum["chains"] if c["n_seg"] > 1][:80]
            # ★ 写回 layer2 供语义层（cad_ai）与融合步直接读 —— 它们拿的是 prepared，
            #   不是本函数的 out。只放**摘要 + 前 20 条链的精简版**（不含逐段明细），
            #   避免 prepared 落盘体积膨胀；完整明细留在 out["dim_chains"]。
            try:
                prepared["dim_chains"] = {
                    "n_dim": _sum["n_dim"], "n_chain": _sum["n_chain"],
                    "n_chain_multi": _sum["n_chain_multi"],
                    "n_fill": _sum["n_fill"], "stats": _sum["stats"],
                    "chains": [{"key": c.get("key"), "frame_idx": c.get("frame_idx"),
                                "axis": c.get("axis"), "base": c.get("base"),
                                "span": c.get("span"), "covered": c.get("covered"),
                                "gap": c.get("gap"), "n_seg": c.get("n_seg"),
                                "values": [s.get("value") for s in (c.get("segs") or [])][:12]}
                               for c in _sum["chains"] if c["n_seg"] > 1][:20]}
            except Exception:                            # noqa: BLE001
                prepared.pop("dim_chains", None)
            _pg(72, "②e 尺寸链重建：%d 个标注 → %d 条链（多段 %d），语义分类 %s，"
                    "确定性补链 %d 段"
                  % (_sum["n_dim"], _sum["n_chain"], _sum["n_chain_multi"],
                     "/".join("%s%d" % (k, v) for k, v in _sum["stats"].items()),
                     _sum["n_fill"]))
    except Exception as _dce:                               # noqa: BLE001
        print("[尺寸链] 异常（不阻断主解析）：%s: %s"
              % (type(_dce).__name__, str(_dce)[:100]))
    # ★ 2026-11-19（用户口径）：产品三视图尺寸 = 标注值 + CAD 底层坐标匹配。
    #   先产品（每个柜宽分段 → W，同 x 立面垂直链 → H，平面同 x 垂直链 → D），
    #   再交给柜体展开算板件；不再按柜型默认值猜高/深。
    _product_dims = None
    try:
        if prepared.get("dims") and (frames or _view_frames):
            from .cad_product_dims import resolve_products as _resolve_products
            _product_dims = _resolve_products(
                prepared.get("dims"), frames or _view_frames, prepared.get("texts"))
            prepared["product_dims"] = _product_dims
            _pg(75, "②h 产品尺寸：%d 个柜体（标注值+坐标匹配，缺项留空）"
                  % len(_product_dims))
    except Exception as _pde:                               # noqa: BLE001
        print("[产品尺寸] 异常（不阻断主解析）：%s: %s"
              % (type(_pde).__name__, str(_pde)[:100]))
    # ★ 2026-11-17（方法层 F：人工锚定表）：**零配置约定** —— 项目根放 `cad_anchors.json`
    #   就自动生效，没有就跳过（锚定是可选增强，缺了绝不能影响主解析）。
    #   锚定表里只有业务判断（图框/轴/基线 → 这段墙叫什么），尺寸一律从链里自动取回，
    #   所以每个数字仍能追到某条 DIMENSION。锚定链有缺口 → 报警交人，不自动补。
    _anchors = None
    try:
        if _all_chains:
            from . import cad_anchor_table as _atb
            _apath = os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "cad_anchors.json")
            _tbl = _atb.load_table(_apath)
            if _tbl:
                _anchors = _atb.apply(_all_chains, _tbl)
                prepared["dim_anchor_table"] = _anchors
                _pg(74, "②g 人工锚定：%d 个锚点命中 %d 条链，未命中 %d、缺口报警 %d"
                      % (len(_tbl), _anchors["n_matched"],
                         len(_anchors["unmatched_anchors"]), _anchors["n_gap_alert"]))
    except Exception as _ane:                               # noqa: BLE001
        print("[人工锚定] 异常（不阻断主解析）：%s: %s"
              % (type(_ane).__name__, str(_ane)[:100]))
    # ★ 2026-11-17（方法层落地）：设计标注 → BOM 候选行（方法层 A/B）。
    #   表格路径（cad_text.extract_text_bom）的前提是"图上画了一张表"：按 y 聚类成行、
    #   按 x 间隙拆列、按 code 列分割。亚振这类**设计施工图** TABLE/ACAD_TABLE=0、
    #   带属性 INSERT=0，表格路径必然产出 rows=[]（独立审计实测召回 0%）。
    #   本路径不假设表格，分别提取部件/五金、否定约束及材料声明，无计数词留空。
    #   有真明细表的图不跑（避免用"标注猜测"污染已经抽好的料单）：
    #   判据是 attrs 里存在「有名称且数量非空」的行。亚振 attributes=3 但那是
    #   标尺刻度被误当编码（name 为空），所以仍会走本路径。
    _design_rows = None
    try:
        _has_real_table = bool(attrs) and any(
            str(_a.get("name") or "").strip() and _a.get("qty") is not None
            for _a in (attrs or []) if isinstance(_a, dict))
        if prepared.get("texts") and not _has_real_table:
            from . import cad_design_bom as _dbm
            _design_rows, _dmeta = _dbm.extract_design_bom(
                prepared, frames=frames or _view_frames)
            prepared["design_bom_rows"] = _design_rows      # 供融合步消费
            prepared["design_constraints"] = _dmeta["constraints"]
            prepared["material_declarations"] = _dmeta["material_declarations"]
            _pg(73, "②f 设计标注 BOM 候选：%d 条文字 → %d 行（否定语境跳过 %d）"
                  % (_dmeta["n_text"], _dmeta["n_row"], _dmeta["n_skipped_neg"]))
    except Exception as _de:                                # noqa: BLE001
        print("[设计标注BOM] 异常（不阻断主解析）：%s: %s"
              % (type(_de).__name__, str(_de)[:100]))
    out = {"source": path, "layer1_reader": raw.get("reader"),
           "layer2": prepared, "layer3": None,
           "attributes": attrs, "titleblock_meta": tb_meta,
           "dxf_path": raw.get("source"),      # 实际被 ezdxf 解析的 DXF 路径（DWG 已转 DXF）
           "frames": frames, "products": products, "product_tree": product_tree,
           "model_tree": model_tree,
           "view_frames": _view_frames,        # ★ 2026-10-19：0 图框时的视图聚类兜底框
           "dim_chains": _dim_chains,          # ★ 2026-11-17：无明细表图纸的尺寸链（C/D/E）
           "product_dims": _product_dims,      # ★ 2026-11-19：产品三视图尺寸（标注+坐标）
           "design_bom_rows": _design_rows,    # ★ 2026-11-17：设计标注候选行（A/B）
           "dim_anchor_table": _anchors,       # ★ 2026-11-17：人工锚定结果（F，可选）
           # ★ 2026-11-26：三维实体量测摘要（OpenCADStudio）；rows 已并入 attributes
           "solid3d": _solid3d,
           # ⚠ 命名铁律：**不能叫 dim_anchors** —— prepared["dim_anchors"] 是
           #   cad_dim_anchor 的「标注→面板」几何锚定（biz_cad_recognize 读它），
           #   两者名字撞了会让人把人工锚定表当成几何锚定用。本键叫 dim_anchor_table。
           # ★ 2026-11-17：双遍检测的散线候选框（只报告、未并入 frames）。
           #   空 list = 没有漏框嫌疑；非空 = 这些区域可能还有一张图没被认出来。
           "residual_frames": _resid,
           "raw": raw, "unit_gaps": _unit_gaps,
           "parse_issues": raw.get("parse_issues") or [],
           "source_identity": raw.get("source_identity") or {},
           "design_constraints": prepared.get("design_constraints") or [],
           "material_declarations": prepared.get("material_declarations") or []}
    if _render_doc is not None:
        out["_doc"] = _render_doc
    # ★ 2026-10-16：AI 语义层（③）与几何量测已移出 analyze，统一在融合步
    #   （business_logic/biz_cad_recognize.cad_recognize）做「AI + 轮廓一次分析」——
    #   这里不再调模型、也不再量测；layer3 由融合步回填（属性块已覆盖则 skipped）。
    return out


if __name__ == "__main__":
    import sys, json
    if len(sys.argv) > 1:
        print(json.dumps(analyze(sys.argv[1], use_ai=False), ensure_ascii=False, indent=2))

# -*- coding: utf-8 -*-
"""图纸解析路由（委托模式）：上传、解析、状态、取消、技能、CAD 几何、概览。

本模块只做 HTTP 参数解析与错误翻译，真实实现由主文件 inject_core 注入，
避免循环导入，同时保证与主文件单一事实来源一致。
"""
from fastapi import APIRouter, UploadFile, File, HTTPException, Request

router = APIRouter(prefix="/api", tags=["图纸解析"])

# 注入的真实实现
_ENGINE = None
_SAVE_UPLOAD = None
_IMPL = {}


def inject_core(engine, save_upload_file, impl):
    """主文件启动后注入引擎、上传函数与真实实现函数表。"""
    global _ENGINE, _SAVE_UPLOAD, _IMPL
    _ENGINE = engine
    _SAVE_UPLOAD = save_upload_file
    _IMPL = dict(impl or {})


@router.get("/image/geometry")
def image_geometry(key: str = ""):
    """图片解析后的 AI 轮廓 / 整体尺寸摘要（含标注图/剪影 URL）。"""
    return _call("image_geometry", key=key)


# ---------- 人工确认覆盖层（体检明细弹窗，2026-11-29）----------
@router.get("/manual-confirm/gaps")
def manual_confirm_gaps(key: str = "", name: str = "", code: str = "", path: str = ""):
    """第一步快检：明确 / 不明分开说；path 给定时用 cadrender 0.08s 快扫补身份。"""
    return _call("manual_confirm_gaps", key=key, name=name, code=code, path=path)


@router.get("/manual-confirm")
def manual_confirm_get(key: str = ""):
    """回显当前人工确认值（按图纸 + 全局）。"""
    return _call("manual_confirm_get", key=key)


@router.post("/manual-confirm")
def manual_confirm_save(body: dict = None):
    """保存人工确认值；body.key 指定图纸，其余字段走白名单。"""
    payload = body or {}
    return _call("manual_confirm_save", key=payload.get("key") or "", body=payload)


def _call(fn_name, **kwargs):
    """统一调用注入函数：HTTPException 透传，ValueError→400，其余→500。

    ★ 2026-11-29：第一个形参从 `name` 改为 `fn_name` —— 业务接口本身有 `name`
    参数（体检已读到的图名），旧签名会在这里撞 `multiple values for argument 'name'`。
    """
    fn = _IMPL.get(fn_name)
    if fn is None:
        raise HTTPException(501, f"实现未注入：{fn_name}")
    try:
        return fn(**kwargs)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")


# ---------- 上传 ----------
@router.post("/upload")
async def upload(file: UploadFile = File(...)):
    """上传 CAD 图纸文件（DWG/DXF/PDF）。"""
    return await _SAVE_UPLOAD(file)


# ---------- 解析任务 ----------
@router.post("/parse")
def start_parse(body: dict = None, request: Request = None):
    """启动图纸解析任务（含技能合成、并发锁、同内容复用、后台 worker）。"""
    return _call("parse", body=body or {}, request=request)


@router.get("/parse/status")
def parse_status(task_id: str = ""):
    """查询解析任务状态。"""
    return _call("parse_status", task_id=task_id)


@router.post("/parse/cancel")
def cancel_parse(task_id: str = ""):
    """取消正在进行的解析任务。"""
    return _call("parse_cancel", task_id=task_id)


@router.get("/parse-modes")
def parse_modes():
    """获取支持的解析模式说明。"""
    return _call("parse_modes")


@router.get("/parse-log")
def parse_log(key: str = ""):
    """读取某张图纸最后一次解析会话的完整日志与步骤秒数。"""
    return _call("parse_log", key=key)


@router.post("/preflight")
def preflight(body: dict = None):
    """图纸解析前体检：检查图纸是否具备解析条件。"""
    return _call("preflight", body=body or {})


@router.post("/drawing/check")
def drawing_check(body: dict = None):
    """图纸检查 + 独立出图；不启动 AI 解析。"""
    return _call("drawing_check", body=body or {})


@router.get("/drawing/structure")
def drawing_structure(key: str = ""):
    """读取已落盘的结构骨架 JSON；不重跑 DXF。"""
    return _call("drawing_structure", key=key)


@router.post("/drawing/structure-to-bom")
def structure_to_bom(body: dict = None):
    """按单柜根节点把结构骨架建成 BOM；不重跑解析。"""
    return _call("structure_to_bom", body=body or {})


@router.get("/drawing/standard/doc")
def drawing_standard_doc():
    """下载第①步图纸体检依据的规范规则书。"""
    return _call("drawing_standard_doc")


@router.get("/drawing/standard/pdf")
def drawing_standard_pdf():
    """在线预览第①步图纸体检依据的规范规则书（PDF）。"""
    return _call("drawing_standard_pdf")


# ---------- 技能 / 专家系统 ----------
@router.get("/skills")
def skills_list():
    """获取可用的识别技能列表。"""
    return _call("skills_list")


@router.get("/skills/{skill_id}")
def skill_detail(skill_id: str):
    """获取单个技能详情。"""
    return _call("skill_detail", skill_id=skill_id)


@router.post("/skills/recommend")
def skill_recommend(body: dict = None):
    """根据图纸内容推荐技能。"""
    return _call("skill_recommend", body=body or {})


@router.post("/skills/match")
def skills_match(body: dict = None):
    """按专家匹配规则自动选默认专家（文件名 / 图纸类型 / 内容）。"""
    return _call("skills_match", body=body or {})


@router.post("/skills/validate")
def skill_validate(body: dict = None):
    """验证技能识别结果。"""
    return _call("skill_validate", body=body or {})


@router.post("/skills/review")
def skill_review(body: dict = None):
    """低置信复核：标出该人工确认的行（主动学习入口）。"""
    return _call("skill_review", body=body or {})


@router.post("/skills/save-labels")
def skill_save_labels(body: dict = None):
    """把人工纠正的标签追加进标注文件。"""
    return _call("skill_save_labels", body=body or {})


# ---------- CAD 图框 / 图层 / 几何 ----------
@router.get("/geom")
def geom(path: str = "", page: int = 0, scale: float = None):
    """DWG/DXF/PDF 矢量几何提取。"""
    return _call("api_geom", path=path, page=page, scale=scale)


@router.get("/cad-layers")
def cad_layers(path: str = "", ai: int = 0, thickness: float = 1.0,
               img: str = None, frame_indices: str = None, zone_indices: str = None):
    """DWG/DXF 三层架构解析。"""
    # thickness 是既有 OpenAPI 契约参数；当前实现不消费它，不能透传导致 TypeError。
    return _call("api_CAD图层解析", path=path, ai=ai,
                 img=img, frame_indices=frame_indices, zone_indices=zone_indices)


@router.get("/cad/frames")
def cad_frames(path: str = "", min_w: float = None, min_h: float = None,
               legacy: int = 0):
    """列出自动判定的图框候选。"""
    return _call("api_cad_frames", path=path, min_w=min_w, min_h=min_h,
                 legacy=legacy)


# ---------- 概览统计 ----------
@router.get("/overview")
def overview():
    """首页概览统计：图纸数、部件数、待处理数。

    口径：图纸/部件走 cad_parse_result / cad_parse_parts（默认 schema）；
    待处理 = drawing_status 中状态非「已确认」的图纸（待BOM确认 + 待基础维护）。
    """
    try:
        from common import db_common as _D
        from sqlalchemy import text as _t
        with _D.engine().connect() as c:
            total_drawings = c.execute(
                _t("SELECT COUNT(*) FROM cad_parse_result")).scalar() or 0
            total_parts = c.execute(
                _t("SELECT COUNT(*) FROM cad_parse_parts")).scalar() or 0
            pending = c.execute(
                _t("SELECT COUNT(*) FROM drawing_status WHERE status <> N'已确认'")
            ).scalar() or 0
        return {"ok": True, "stats": {
            "total_drawings": total_drawings,
            "total_parts": total_parts,
            "pending": pending}}
    except Exception as e:
        raise HTTPException(500, f"概览统计失败：{type(e).__name__}: {e}")


# ---------- 面芯材标注（SS面/PS面）识别 ----------
@router.get("/panel-face/rules")
def panel_face_rules():
    """读取面芯材识别规则（库覆盖 + 代码默认）+ 提示词预览 + 中文字段规格。

    前端「工艺规则」页用它渲染编辑器；`prompt_block` 是**同一份规则**拼给 VLM 的
    原文，前端把它并排显示，用户改完规则能立刻看到「模型会收到什么」——
    这就是「前端规则 ↔ 识别结果」一一对应的可见证据。

    另附（2026-11-13 用户口径：字段名与取值全部中文）：
      · `task_spec`   —— 四条规则整理成的可执行中文任务说明（含输出格式与铁律）
      · `params`      —— 每个参数的中文名/说明/控件/中文枚举值
      · `fields`      —— 输出明细的六列中文表头
      · `unrecognized`—— 「未识别」占位词（前端不再硬编码）
    """
    try:
        from business_logic import biz_panel_face as _PF
        r = _PF.panel_face_rules()
        return {"ok": True, "rules": r,
                "prompt_block": _PF.build_prompt_block(r),
                "task_spec": _PF.task_spec(r),
                "params": _PF.panel_face_param_items(r),
                "fields": [{"key": k, "label": v} for k, v in _PF.OUTPUT_FIELDS],
                "unrecognized": _PF.UNRECOGNIZED}
    except Exception as e:                                    # noqa: BLE001
        raise HTTPException(500, f"读取面芯材规则失败：{type(e).__name__}: {e}")


@router.post("/panel-face/prompt")
def panel_face_prompt(body: dict = None):
    """用当前表单规则生成提示词预览（前端不再自己拼提示词/做类型转换）。

    body: {"form": {"path": 原始值...}, "base_rules": {...}}
          或 {"rules": {...}}（兼容直接传已归一规则）
    返回 prompt_block/task_spec/rules/errors；正则无效时 errors 非空，
    前端只展示红字，不再用 new RegExp 做业务校验。
    """
    import re as _re
    b = body or {}
    form = b.get("form")
    rules = b.get("rules")
    try:
        from business_logic import biz_panel_face as _PF
        _errors = []
        if form is not None:
            base = b.get("base_rules")
            if not isinstance(base, dict):
                base = _PF.panel_face_rules()
            rules, _ferrs = _PF.apply_form_values(base, form)
            _errors.extend(_ferrs)
        if not isinstance(rules, dict):
            raise HTTPException(400, "rules 或 form 必须提供")
        for _k in ("code_pattern", "angle_thickness_pattern"):
            _v = rules.get(_k)
            if _v:
                try:
                    _re.compile(str(_v))
                except _re.error as _e:
                    _errors.append("%s 正则无效：%s" % (_k, _e))
        _prompt = _PF.build_prompt_block(rules)
        return {"ok": not _errors, "prompt_block": _prompt,
                "task_spec": _PF.task_spec(rules), "rules": rules,
                "errors": _errors}
    except HTTPException:
        raise
    except Exception as e:                                    # noqa: BLE001
        raise HTTPException(500, f"生成面芯材提示词失败：{type(e).__name__}: {e}")


@router.post("/process-rules/compose")
def process_rules_compose(body: dict = None):
    """把「工艺规则」页的原始表单值编成落库规则（数字/百分比/词表/规格解析都在后端）。"""
    b = body or {}
    base = b.get("base")
    if not isinstance(base, dict):
        base = {}
    form = b.get("form")
    if not isinstance(form, dict):
        raise HTTPException(400, "form 必须是对象")
    try:
        from business_logic import bom_rules as _BR
        jobs, errors, rules = _BR.compose_process_rule_jobs(base, form)
        return {"ok": not errors, "jobs": [{"key": k, "value": v} for k, v in jobs],
                "errors": errors, "rules": rules}
    except Exception as e:                                    # noqa: BLE001
        raise HTTPException(500, f"工艺规则归一失败：{type(e).__name__}: {e}")


@router.post("/panel-face/parse")
def panel_face_parse(body: dict = None):
    """按当前规则把 VLM 转录的标注项归一成部件明细。

    body: {"items": [{"code":"PT33-2","kind":"code","y":100},
                     {"kind":"height","text":"223","side":"left","y":100},
                     {"kind":"angle","text":"1:5-17","y":100}],
           "section": "SS",          # 可选，整批默认分区
           "rules": {...}}           # 可选，用这套规则试算（不传=库里生效的规则）

    返回：{"parts":[…], "issues":[…], "rules_echo":{…}}
      · `parts`     —— 内部结构（英文键，供程序消费）
      · `rows_cn`  —— **纯中文键值行**，缺值一律「未识别」，界面/导出直接用它
    —— `rules_echo` 回传本次生效的关键规则，前端逐项对照即可证明规则与结果同源。
    """
    b = body or {}
    items = b.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(400, "items 必须是数组")
    rules = b.get("rules")
    if rules is not None and not isinstance(rules, dict):
        raise HTTPException(400, "rules 必须是对象")
    try:
        from business_logic import biz_panel_face as _PF
        out = _PF.extract_panel_face(items, rules=rules, section=b.get("section"))
        _rows_cn = _PF.to_chinese_parts(out.get("parts"))
        _unrec = _PF.UNRECOGNIZED
        _n_un = sum(1 for _row in _rows_cn for _v in _row.values() if _v == _unrec)
        _echo = out.get("rules_echo") or {}
        return {
            "ok": True,
            **out,
            # 中文键：中文列名 | 中文取值（未识别 → 「未识别」）
            "rows_cn": _rows_cn,
            "summary": {"rows": len(_rows_cn), "unrecognized_count": _n_un,
                        "pairs_complete": _echo.get("pairs_complete"),
                        "pair_strategy": _echo.get("pair_strategy") or ""},
            "fields": [{"key": k, "label": v} for k, v in _PF.OUTPUT_FIELDS],
            "unrecognized": _unrec,
        }
    except Exception as e:                                    # noqa: BLE001
        raise HTTPException(500, f"面芯材解析失败：{type(e).__name__}: {e}")

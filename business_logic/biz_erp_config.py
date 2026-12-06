# -*- coding: utf-8 -*-
"""⑧ ERP 对接配置 · 面板读写（基础数据页 › 维护 › ERP 配置）

用户口径（2026-11-04）
----------------------
「ERP 配置放维护组，这里还得能维护对应按钮的 ip 和请求」——原来的「⚙ ERP 配置」弹窗
写的是浏览器 localStorage（`erp_auth`），而后端从来没读过它（所有推送都走代码里硬编码的
地址账号），所以那个弹窗等于摆设。本模块把「哪个按钮打哪个接口」摊平成表格：

    每行 = 一个（或一组）按钮 → 一条 config_app.json 里的接口配置段

面板看到的字段就是 `base_url`（IP/端口）/ `path`（请求路径）/ `form_code`+`inter_code`
（取数的表单号与接口号）/ 账号密码。保存走 `common.app_config.save_config_patch()`，
读路径本来就是每次重读文件，**改完立即生效、不用重启**。

为什么单独一个模块
------------------
用户既定口径「新增能力优先独立模块 + 惰性导入 + 保守判定 + 回退，不改既有契约」：
本模块只做「读快照 / 校验 / 转交写盘」，不碰各业务模块的取数与推送逻辑；
某一段配置坏了，面板照常打开（该行标红），业务侧仍按自己的默认值跑。
"""

# ---------------------------------------------------------------- 行定义
# fields: 该行允许改的键（顺序即界面列顺序）
# inherit: True = 该段留空时继承 erp_api 的地址/账号（面板上显示「继承」提示）
_F_PICK = ("form_code", "inter_code")
# ★ 2026-11-26（用户「得抽取出来放到上方被共用集成关系，然后加多个账套名称」）：
#   连接三件套（IP/账号/密码）从各子段**抽走**，只在顶部「ERP 通用接口」维护一份；
#   子段卡片只保留业务参数（请求路径 / 表单号 / 接口号 / code / 并发）。
#   子段配置里若还留着旧的 base_url/username/password，业务侧仍按"本段优先"生效
#   （既有契约不变），面板上用 shared.own 把这件事显式标出来，避免静默不一致。
_CONN_KEYS = ("base_url", "username", "password")
ROWS = (
    {
        "key": "erp_api",
        "label": "ERP 通用接口（地址与账号源头）",
        # ★ 2026-11-16：用户同步已有独立段 erp_api_user（见下方 user 行），
        #   这里不再把它算作本段的按钮，避免同一个按钮挂在两行、用户不知道改哪行。
        "buttons": "ERP 复核弹窗登录 · 其它段没填时都继承这里",
        "section": "erp_api",
        "fields": ("base_url", "path", "form_code", "inter_code", "username", "password"),
        "inherit": False,
    },
    {
        "key": "material",
        "label": "物料库同步",
        "buttons": "⟳ 同步 ERP 物料库",
        "section": "erp_api_material",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        "key": "process",
        "label": "工序库同步",
        "buttons": "⟳ 同步 ERP 工序库",
        "section": "erp_api_process",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        "key": "unit",
        "label": "单位库同步",
        "buttons": "⟳ 同步 ERP 单位库 · 🔄 同步单位字典",
        "section": "erp_api_unit",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        # ★ 2026-11-25（用户「通用接口加个 COP011_FrmClr / COPM_ClrMst，加个颜色表」）：
        #   颜色库只读同步，落本地 erp_dict_color；物料/产品/部件同步时颜色字段一起落库。
        "key": "color",
        "label": "颜色库同步（读）",
        "buttons": "物料/产品/部件颜色列 · ⟳ 同步颜色库",
        "section": "erp_api_color",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        "key": "goods_sort",
        "label": "类别树（读）",
        "buttons": "产品 / 部件 / 材料类别页 · ⟳ 同步 ERP 产品类别",
        "section": "erp_api_goods_sort",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        # ★ 2026-11-23（用户「通用接口加个 BOM 模板，加个表，拉取ERP按钮拉取」）：
        #   BOM 模板主数据（form=BOM091_FrmBOMTemplateMng / inter=Mst）只读同步，
        #   落到本地 bom_template 表，基础数据「数据表 › BOM模板」直接看/改。
        "key": "bom_template",
        "label": "BOM 模板（读）",
        "buttons": "基础数据 › 数据表 › BOM模板 · 📥 拉取ERP「模板」组",
        "section": "erp_api_bom_template",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        "key": "sort_save",
        "label": "新增类别（写）",
        "buttons": "ERP 复核弹窗「在 ERP 里建类别」",
        "section": "erp_api_sort_save",
        "fields": ("path",),
        "inherit": True,
    },
    {
        "key": "autocode",
        "label": "自动取号（写）",
        "buttons": "ERP 复核弹窗「向 ERP 取新编码」",
        "section": "erp_api_autocode",
        # workers：同分类多行是「一个对象一条报文」，这里配并发路数
        #（数夫同一台服务，太高会把连接池打满；1 = 强制串行）
        "fields": ("path", "workers"),
        "inherit": True,
    },
    {
        "key": "goods",
        "label": "货品资料新增（写）",
        "buttons": "➕ 新增产品资料 · ➕ 新增部件资料 · 🚀 推数夫 ERP",
        "section": "erp_api_goods",
        "fields": ("path", "code_product", "code_part"),
        "inherit": True,
    },
    {
        "key": "goods_info",
        "label": "货品资料拉取（读）",
        "buttons": "ERP货品资料页 ⟳ 从 ERP 拉取产品资料",
        "section": "erp_api_goods_info",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        "key": "bom",
        "label": "标准 BOM / BOR 回写（写）",
        "buttons": "ERP 复核弹窗 📤 同步标准BOM · 📤 同步标准BOR",
        "section": "erp_api_bom",
        "fields": ("path", "bor_path"),
        "inherit": True,
    },
    {
        "key": "routing",
        "label": "制程同步（读）",
        "buttons": "⟳ 同步 ERP 制程",
        "section": "erp_api_routing",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    # ★ 2026-11-16（用户「那得加到配置文件，然后代码得读取配置文件」）：
    #   这两行以前是**空的幽灵行**——对应的配置段在 config_app.json 里不存在，
    #   业务代码也不读取，面板永远空白，用户会误判成「没配 → 功能坏了」。
    #   现在两个段已写进 config_app.json，并各有真实读取方，所以恢复这两行：
    #   · user         → business_logic/biz_user.py::_api_cfg() 优先读 erp_api_user，
    #                    三件套留空时回退 erp_api；
    #   · push_material→ frontend/biz_erp_push.py::auth_from_config() 优先读
    #                    erp_api_push_material（path 留空回退 erp_api_goods），
    #                    SoonforERP.code_material() 读本段 code（缺省 RmData_Inter）。
    {
        "key": "user",
        "label": "用户同步（读）",
        "buttons": "⟳ 同步 ERP 用户",
        "section": "erp_api_user",
        "fields": ("path",) + _F_PICK,
        "inherit": True,
    },
    {
        "key": "push_material",
        "label": "材料推送（写）",
        "buttons": "推材料至 ERP · 🚀 批量推数夫",
        "section": "erp_api_push_material",
        # code：/sfapi/action 的业务码（RmData_Inter）。原先只有 code_product/code_part
        # 会被界面渲染，本行的 code 字段根本画不出来，所以「其它参数」列显示 —。
        "fields": ("path", "code"),
        "inherit": True,
    },
    {
        # 订单附图共享目录（存储域，非 ERP 接口）：订单 BOM 推 ERP 成功后，把 frames
        # 高清帧图按订单号子目录复制过去，同名覆盖。UNC 共享才需账号密码，本机/映射盘留空。
        "key": "image_share",
        "label": "订单附图共享目录",
        "buttons": "订单 BOM 推成功后 · 按订单号子目录复制帧图",
        "section": "image_share",
        "fields": ("path", "username", "password"),
        "field_labels": {"path": "共享路径"},
        "inherit": False,
    },
)

_FIELD_LABELS = {
    "base_url": "IP / 地址",
    "path": "请求路径",
    "bor_path": "BOR 请求路径",
    "form_code": "表单号",
    "inter_code": "接口号",
    "code_product": "产品接口 code",
    "code_part": "部件接口 code",
    "code": "业务码",
    "username": "用户名",
    "password": "密码",
    "workers": "并发路数",
    "account_sets": "账套名称（多个用 ; 分隔）",
    "account_set": "当前账套",
}


# ---------------------------------------------------------------- 读
def _ac():
    """惰性导入 app_config（面板打不开也不该把 web 服务带崩）。"""
    from common import app_config as _a
    return _a


def _section_of(section):
    """取某段的**当前生效值**（含默认值合并），失败返回 {}。"""
    try:
        return dict((_ac().load_app_config().get(section) or {}))
    except Exception:                                            # noqa: BLE001
        return {}


def _file_raw(section):
    """取某段在**落盘文件**里的原值（不含默认/环境变量）。

    拆分后 ERP 各段统一落在 config_erp.json；老部署该段还只在旧 config_app.json 时，
    从旧文件整份并入（兼容回退，保留其它段）。返回 (path, raw_dict)。
    """
    import os as _os
    ac = _ac()
    path = ac.config_path_for(section)
    reader = getattr(ac, "_read_file", None)
    raw = reader(path) if reader else {}
    if not isinstance(raw, dict):
        raw = {}
    legacy_path = ac.app_config_path()
    if _os.path.normpath(path) != _os.path.normpath(legacy_path):
        legacy = reader(legacy_path) if reader else {}
        if isinstance(legacy, dict):
            raw = ac._merge(raw, legacy)
    return path, raw


def _accset_of(sec):
    """从 erp_api 段取账套列表 + 当前账套（兼容旧的分号字符串写法）。"""
    raw = (sec or {}).get("account_sets") or []
    if isinstance(raw, str):
        raw = raw.replace("，", ";").replace(",", ";").split(";")
    names = []
    for n in (raw if isinstance(raw, (list, tuple)) else []):
        s = str(n or "").strip()
        if s and s not in names:
            names.append(s)
    cur = str((sec or {}).get("account_set") or "").strip()
    if not cur and names:
        cur = names[0]
    return names, cur


def _write_json_atomic(path, cfg):
    """原子写回配置文件（首次写留 .bak，写失败自动清 .tmp）。clear_fields / 账套共用。"""
    import json as _json
    import os as _os
    try:
        bak = path + ".bak"
        if _os.path.isfile(path) and not _os.path.isfile(bak):   # 首次写留原始备份
            import shutil as _sh
            try:
                _sh.copy2(path, bak)
            except Exception:                                     # noqa: BLE001
                pass
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        _os.replace(tmp, path)
    except Exception as e:                                        # noqa: BLE001
        try:
            if _os.path.isfile(path + ".tmp"):
                _os.remove(path + ".tmp")
        except OSError:
            pass
        raise RuntimeError("写回 %s 失败：%s" % (_os.path.basename(path), e))


def account_sets():
    """账套列表 + 当前账套（顶栏与共用集成面板共用）。"""
    names, cur = _accset_of(_section_of("erp_api"))
    return {"ok": True, "names": names, "current": cur}


def save_account_sets(names, current=""):
    """保存账套名称列表与当前账套 → config_erp.json 的 erp_api 段。

    ★ 为什么不走 save_config_patch：白名单里非 int 的键会被强转 str，list 会变成
      "['A','B']" 字符串。账套是真正的列表，这里按「读文件原值 → 改 erp_api 段 →
      原子写回」同一套口径直写，保留其它键与 _说明。
    """
    clean = []
    for n in (names or []):
        s = str(n or "").strip()
        if not s:
            continue
        s = s[:40]
        if s not in clean:
            clean.append(s)
    cur = str(current or "").strip()[:40]
    if cur and cur not in clean:
        clean.append(cur)
    # ★ 2026-11-26（用户口径）：不要预置账套，只留一个字段给填值；
    #   传空 = 清空（顶栏不再显示），不再报错。
    path, cfg = _file_raw("erp_api")
    sec = cfg.get("erp_api")
    if not isinstance(sec, dict):
        sec = {}
        cfg["erp_api"] = sec
    sec["account_sets"] = clean
    sec["account_set"] = cur
    _write_json_atomic(path, cfg)
    return {"ok": True, "names": clean, "current": cur, "file": path}


def rows():
    """面板数据：每行 = 按钮组 + 当前生效的接口配置（密码只回 has_password）。

    ★ 2026-11-26：连接三件套（IP/账号/密码）已从子段抽到顶部「共用集成」，
    子段只回业务参数；连接信息统一放进 `shared`（生效值 + 本段是否另有独立值）。
    """
    ac = _ac()
    base = _section_of("erp_api")
    out = []
    for spec in ROWS:
        cur = _section_of(spec["section"])
        # ★ 2026-11-26：连接三件套已不在子段 fields 里，密码状态必须先算，
        #   否则循环永远不会走到 password 分支 → 子段恒显示"密码未设置"。
        has_pwd = bool(str(cur.get("password") or "").strip()
                       or (spec["inherit"] and str(base.get("password") or "").strip()))
        values = {}
        for f in spec["fields"]:
            if f == "password":
                continue                      # ★ 密码绝不回显明文，只回 has_password
            values[f] = str(cur.get(f) or "")
        own = {f: bool(str(cur.get(f) or "").strip()) for f in _CONN_KEYS}
        # 生效的连接值 = 本段自己填的（若有，业务侧本就本段优先）→ 否则继承顶部
        shared = {
            "base_url": str(cur.get("base_url") or "").strip()
                        or (str(base.get("base_url") or "").strip() if spec["inherit"] else ""),
            "username": str(cur.get("username") or "").strip()
                        or (str(base.get("username") or "").strip() if spec["inherit"] else ""),
            "has_password": has_pwd,
            "path": str(cur.get("path") or "").strip() or str(base.get("path") or ""),
            "own": own,
            "inherit": bool(spec["inherit"]),
        }
        out.append({
            "key": spec["key"],
            "label": spec["label"],
            "buttons": spec["buttons"],
            "section": spec["section"],
            "enabled": bool(ac.api_section_enabled(spec["section"])),
            "fields": [{"k": f, "label": (spec.get("field_labels") or {}).get(f)
                        or _FIELD_LABELS.get(f, f),
                        "value": values.get(f, "")} for f in spec["fields"]],
            "has_password": has_pwd,
            "own": own,
            "shared": shared,
            "base_url_effective": shared["base_url"],
        })
    return out


def snapshot():
    """GET /api/erp/config 的返回体。"""
    ac = _ac()
    try:
        path = ac.config_path_for("erp_api")
        import os as _os
        exists = bool(path) and (_os.path.isfile(path) or _os.path.isfile(ac.app_config_path()))
    except Exception:                                            # noqa: BLE001
        path, exists = "", False
    base = _section_of("erp_api")
    sets, cur_set = _accset_of(base)
    return {"ok": True, "file": path, "file_exists": exists,
            "rows": rows(), "field_labels": dict(_FIELD_LABELS),
            "account_sets": sets, "account_set": cur_set,
            "shared_connection": {
                "base_url": str(base.get("base_url") or ""),
                "username": str(base.get("username") or ""),
                "has_password": bool(str(base.get("password") or "").strip()),
            }}


# ---------------------------------------------------------------- 写
def save(patch):
    """保存面板改动。patch = {"<段>": {键: 值}}，只认 ROWS 里出现过的段与字段。

    双重白名单：这里先按行定义过滤一次（拒绝表外面板乱塞的字段），
    `app_config.save_config_patch()` 再按 WRITABLE_* 过滤一次。
    """
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 {段: {键: 值}} 形式的对象")
    allowed = {r["section"]: set(r["fields"]) for r in ROWS}
    clean, rejected = {}, []
    for sec, kv in patch.items():
        sec = str(sec or "").strip()
        if sec not in allowed:
            rejected.append(sec)
            continue
        if not isinstance(kv, dict):
            continue
        keep = {}
        for k, v in kv.items():
            k = str(k or "").strip()
            if k in allowed[sec]:
                keep[k] = v
            else:
                rejected.append("%s.%s" % (sec, k))
        if keep:
            clean[sec] = keep
    if not clean:
        raise ValueError("没有可保存的字段（可改：%s）" % "、".join(sorted(allowed)))
    res = _ac().save_config_patch(clean)
    res["rejected"] = rejected
    return res


def set_enabled(section, enabled):
    """启用 / 禁用某段接口（默认启用；只写 `enabled`，不动地址/路径/账号）。

    ★ 禁用语义：读接口拿不到 base_url 时按既有契约回落 SQL；写接口没有 SQL 回落，
      会在调用时报「未配置」——这比偷偷打 ERP 更安全。
    """
    section = str(section or "").strip()
    known = {r["section"] for r in ROWS}
    if section not in known:
        raise ValueError("未知配置段：%s" % section)
    res = _ac().save_config_patch({section: {"enabled": 1 if enabled else 0}})
    return {"ok": True, "section": section, "enabled": bool(enabled),
            "changed": res.get("changed", False), "written": res.get("written", {})}


# ---------------------------------------------------------------- 工具：清除单段独立设置
def clear_fields(section, keys):
    """删掉某一段自己填的 base_url / username / password → 该段重新继承「ERP 通用接口」。

    为什么单开一个而不是 save(patch)（2026-11-05 面板改版）：
      · `save_config_patch()` 把空密码当「不改」→ 写空串清不掉密码；
      · `normalize_inheritance()` 只清理和顶行**相同**的地址/账号，不同值清不掉。
    这里统一用「删键」语义（留 .bak、原子写），与 normalize 的落盘方式一致。
    只读**文件里的原值**再删，不读合并后的配置 —— 避免把环境变量里的密码写进文件。
    """
    ac = _ac()
    known = {r["section"] for r in ROWS}
    section = str(section or "").strip()
    if section not in known:
        raise ValueError("未知配置段：%s" % section)
    if section == "erp_api":
        raise ValueError("「ERP 通用接口」是继承源头，直接在上方连接设置里改")
    # ★ 2026-11-26：连接三件套已从子段 fields 抽走（面板不再逐段编辑），
    #   但历史配置里可能还留着独立值 → 仍然允许按 _CONN_KEYS 清掉。
    keys = [str(k or "").strip() for k in (keys or [])]
    keys = [k for k in keys if k in _CONN_KEYS]
    if not keys:
        raise ValueError("没有可清除的字段（可清：base_url / username / password）")

    path, cfg = _file_raw(section)
    sec = cfg.get(section)
    if not isinstance(sec, dict):
        return {"ok": True, "section": section, "cleared": []}
    removed = [k for k in keys if k in sec]
    if not removed:
        return {"ok": True, "section": section, "cleared": []}
    for k in removed:
        sec.pop(k, None)
    _write_json_atomic(path, cfg)
    return {"ok": True, "section": section, "cleared": removed}


# ---------------------------------------------------------------- 工具：一键清理重复配置
def normalize_inheritance():
    """把所有子段里和「ERP 通用接口」完全相同的 base_url / username 清掉 → 让它们自然继承。

    场景：用户之前在每行都手动填了同样的 IP/账号 → 面板上看不到继承提示。
    调完这个，只有第一行（erp_api）留完整值，子段对应字段清空。
    path / form_code / inter_code **不清理** —— 这些通常不同，且不是继承对象。

    ★ 2026-11-07：落盘只读/只改**文件原值**（不写合并后的配置），且原子替换，
      与 clear_fields() 同口径。绝不把环境变量里的密钥写进 config_app.json。
    """
    ac = _ac()
    base = _section_of("erp_api")
    base_url = str(base.get("base_url") or "").strip()
    base_user = str(base.get("username") or "").strip()
    if not base_url and not base_user:
        return {"ok": False, "msg": "ERP 通用接口的 base_url 和 username 都是空 —— 先在第一行填上"}

    patch, cleaned = {}, []
    for spec in ROWS:
        if not spec.get("inherit"):                # 第一行（通用接口）不碰
            continue
        cur = _section_of(spec["section"])
        sub_patch = {}
        for f, base_val in (("base_url", base_url), ("username", base_user)):
            cur_val = str(cur.get(f) or "").strip()
            if cur_val and cur_val == base_val:    # 和顶行一样 → 清掉
                sub_patch[f] = ""                  # save_config_patch 会把空值理解为"不写"
        if sub_patch:
            patch[spec["section"]] = sub_patch
            cleaned.append("%s (%s)" % (spec["label"], ", ".join(sub_patch.keys())))

    if not patch:
        return {"ok": True, "msg": "✅ 所有子段已经是继承态 —— 没什么可清的", "cleaned": []}

    # ★ 2026-11-07 架构审计 G3（P0 凭证落盘）：这里**只能读写文件里的原值**。
    #   旧实现 `cfg = ac.load_app_config()` 拿到的是「内置默认 + 文件 + 环境变量」
    #   合并后的完整配置，再 `open(path,"w")` 整份写回磁盘，三个后果：
    #     ① 环境变量注入的 CAD_BOM_SA_PWD / CAD_BOM_ERP_API_PWD 等明文被永久落盘
    #        （app_config 顶部明确写了「生产用环境变量注入、不落盘」，直接破防）；
    #     ② 全部内置 DEFAULT_* 被实体化进文件，此后 load_app_config 的分层失效；
    #     ③ 直写 + 每次覆盖 .bak：写一半崩掉毁配置，且第二次调用就把原始备份冲掉。
    #   `clear_fields()` 早就是「读文件原值再删」的正确口径，这里与它对齐。
    #   比较「是否重复」仍用 _section_of() 的生效值（顶行可能来自环境变量），
    #   但**落盘动作只针对文件里真实存在的键**。
    import json as _json
    import os as _os
    # 按段归集到各自落盘文件（ERP 段统一 config_erp.json；老部署回退旧单文件）
    pending: dict[str, dict] = {}
    removed = []
    for sec, kv in patch.items():
        path, raw = _file_raw(sec)
        if path not in pending:
            pending[path] = raw
        raw = pending[path]
        cur = raw.get(sec)
        if not isinstance(cur, dict):
            continue                              # 该值来自默认/环境变量，文件里没有 → 不用改
        for k in kv:
            if k in cur:
                cur.pop(k, None)
                removed.append("%s.%s" % (sec, k))
    if not removed:
        return {"ok": True,
                "msg": "✅ 重复项都来自默认配置/环境变量，文件里无需改写（已保持继承态）",
                "cleaned": []}

    for path, raw in pending.items():
        try:
            bak = path + ".bak"
            if not _os.path.isfile(bak) and _os.path.isfile(path):
                import shutil as _sh
                try:
                    _sh.copy2(path, bak)          # 只留首次原始备份，重复调用不覆盖
                except Exception:                                    # noqa: BLE001
                    pass
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                _json.dump(raw, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
            _os.replace(tmp, path)                # 原子替换：写失败不会毁掉原配置
        except Exception as e:                                       # noqa: BLE001
            try:
                if _os.path.isfile(tmp):
                    _os.remove(tmp)
            except (OSError, UnboundLocalError):
                pass
            return {"ok": False, "msg": "写回 %s 失败：%s" % (_os.path.basename(path), e),
                    "cleaned": cleaned}

    return {"ok": True, "msg": "✅ 已清理 %d 个子段的重复 base_url/username —— 现在它们自动继承顶行" % len(cleaned),
            "cleaned": cleaned}

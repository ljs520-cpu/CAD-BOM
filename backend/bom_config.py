# -*- coding: utf-8 -*-
"""bom_config —— 运行配置 CONFIG + 配置覆盖 + 主数据种子加载（leaf，无项目内依赖）

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from common.db_common import db_url
import os

# ★ 2026-10-20：解析结果落盘根目录改读配置（common/app_config.py → config_app.json），
#   此前写死本机目录 —— 换机器/换盘要改代码源码。
#   优先级：环境变量 CAD_BOM_RESULT_ROOT > config_app.json > 项目根/解析结果（任何机器都能跑）。
try:
    from common.app_config import result_root as _result_root
    _DEFAULT_RESULT_ROOT = _result_root()
except Exception:                                        # noqa: BLE001 —— 配置异常时回落
    _DEFAULT_RESULT_ROOT = _os.path.normpath(_os.path.join(_ROOT, "解析结果"))

# ERP 源配置（config_app.json → erp；环境变量最高优先级）。见 common/app_config.py。
try:
    from common.app_config import erp_settings_dict as _erp_settings
    _ERP_SRC = _erp_settings()
except Exception:                                        # noqa: BLE001
    _ERP_SRC = {}

CONFIG = {
    # 2026-10-09：默认模式改 vlm。原默认值 demo 已随演示模式一并下线，
    # 留着会导致「什么都没传」时走进一条不存在的分支。
    "mode": "vlm",
    # 2026-10-09：这里原写死 "SBF-STR-1400QK"（demo 时代的样例产品）。
    # 危害：cad 模式从不回写它 → 任何 DWG 解析出的产品都叫这个名字，跟图纸无关；
    # 一旦图里有同号部件，界面就出现两个一样的名字。现在留空，由各模式从图纸里推。
    "product_name": "",
    "save_images": True,   # False=不保存页面图片(vlm模式用临时目录)；True=存到 pdf_img_dir 便于排查
    "pdf_img_dir": "",   # 不再硬编码某张图纸：留空 → 由 pdf_img_dir_for(stem) 按上传文件名派生
    # 解析结果落盘根目录：不同 CAD 文件各自建 <文件名>解析结果 文件夹（与用户现有布局一致）
    "result_root": _DEFAULT_RESULT_ROOT,
    # 历史文件夹命名兼容：键=上传文件名(无扩展名)，值=实际文件夹名（用户手动命名过，避免重复建目录）
    "result_dir_map": {},   # 空=纯按上传文件名派生 <stem>解析结果（旧 001-(1) 已统一改名）

    # ---- 费用口径（界面可改，这里是默认值）----
    #   waste_rate      加工损耗率：材料用量 ×(1+waste) —— 废料也得买，所以并进材料费
    #   sales/admin/finance  销售 / 管理 / 财务费用率，计费基数 =(材料费+人工费)
    "overhead": {"waste_rate": 0.03, "sales": 0.10, "admin": 0.05, "finance": 0.05},

    # ---- 家居制造拆单用量（接 ~/.workbuddy/skills/home-furnishing-bom）----
    #   只在 cad 模式、且部件里认出板件时生效；纯锦上添花，**失败一律静默跳过**，
    #   不参与材料费计算，只作为「板材张数 / 封边长度」参考挂到 product["furnishing_usage"]。
    #   ★ 参数优先级：这里写了的 > 技能包 config.json（行业通行值）。
    #     正式报价前必须把 利用率 / 板厚 / 封边损耗率 换成厂里真实值。
    "furnishing_usage": {
        "enabled": True,
        # 技能包目录；留空用 ~/.workbuddy/skills/home-furnishing-bom
        "skill_dir": "",
        # 企业实参数（None = 沿用技能包 config.json 的行业通行值）
        "板厚_柜体": None, "板厚_背板": None,
        "利用率": None, "封边损耗率": None,
        "门缝_mm": None, "备损率_普通": None,
        "profile": False,      # 含异形封边（斜边/圆弧）→ 附加 10% 损耗
    },

    # ---- 家居物料分类量算（PRD《几何量算规则重构 V2》P0）----
    #   板材→m² / 线性(灯带/封边条)→m / 计数(铰链/滑轨)→件 / 装配级→件。
    #   只在材质命中家居词表时激活；金属牌号一律放行走原截面公式（零回归）。
    "home_material": {"enabled": True},

    # ★ 2026-11-16 删除 part_template 段（部件名语义匹配开关 / AI 超时）。
    #   用户口径「页面 + 解析补下阶一起删」：biz_part_template 与 biz_part_name_match
    #   已整块下线，此配置不再有读取方，保留会变成与 erp_api_user 同类的幽灵配置。

    "vlm": {
        "api_key_env": "DATA_API_KEY",
        "base_url": "https://ws-amhdwj0n1c5631b0.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        "model": "qwen3-vl-plus",
    },

    "erp": {
        # 默认连同机的 SQL Server（本机登录）：[DB_INSTANCE] / FurnitureCADDB
        # 由 common/db_seed.py 建表 + 灌数；改库只需改上面的 CONN_TRUSTED / CONN_SA，
        # 或设环境变量：CAD_BOM_ODBC（指定实例）/ CAD_BOM_BACKEND=raw + CAD_BOM_DB_URL。
        # 注：SQLite 离线后端已于 2026-10-06 移除——主数据全在库里，离线拿不到单价，算的价不可信。
        "connection": db_url(),
        # ---- ERP 源（2026-10-21）----
        # 空 = 本地 material_master 即 ERP 主数据；非空 = 外部只读 ERP 库连接串。
        # 可由 config_app.json 的 erp.source_connection 或环境变量 CAD_BOM_ERP_URL 配置。
        "source_connection": str(_ERP_SRC.get("source_connection") or ""),
        "source_material_sql": str(_ERP_SRC.get("material_sql") or ""),
        "source_routing_sql": str(_ERP_SRC.get("routing_sql") or ""),
        "source_drawing_sql": str(_ERP_SRC.get("drawing_sql") or ""),
        # 用户表：登录下拉的用户代码/用户名（biz_user 同步用，只读）
        "source_user_sql": str(_ERP_SRC.get("user_sql") or ""),
        "max_rows": int(_ERP_SRC.get("max_rows") or 200000),
        # 连库时按物料库的 match_key 对齐大模型归一后的材质名；density/price/单位三件套全取自库
        # price 的口径是「元 / 采购单位」，不是「元/kg」——见 unit_conversion
        # ★ 2026-10-18：补查 spec_note（规格备注）——外购件图纸无规格时，尺寸段从库备注回填
        #   （reconcile_part_with_library / _effective_spec 回落都读它；此前不查该列 →
        #   MaterialDB.rows 里恒无 spec_note，「尺寸取物料库」形同虚设）。
        # ★ 2026-10-21 用户口径：material_code = ERP 物料编码，match_key = 设计图纸上的
        #   物料编码（BOM 的 material 用它匹配）。两列分工不同，不能互相顶替。
        #   追加在末尾（索引 9）而不是插到前面 —— MaterialDB 按下标解析，老调用零回归。
        # ★ 2026-11-23 用户口径「材料只能取物料库尺寸，物料库得把长宽高取过来」：
        #   末尾追加 length_mm/width_mm/height_mm（索引 11/12/13），BOM 材料行净尺寸读它们；
        #   spec_note 仍保留给「算料用规格」使用，但不再作为净尺寸来源。
        # ★ 2026-11-27（P2 性能）：末尾追加 fid（索引 14）。
        #   原先 fid 索引另起一条 `SELECT ... FROM material_master`（common/material_fid.py），
        #   等于启动时把 12.3 万行同一张表**扫两遍**（实测 fid 索引 8.94s）。
        #   这一列只加在末尾、只加进内存行（MaterialDB.rows[..]["fid"]），
        #   老调用按下标读 0..13 全部不受影响。
        # ★ 2026-12-02（订单 BOM 实报 PtItem.fgoodscode「M-1」ERP 主档查不到）：
        #   末尾追加 erp_goods_code / erp_pushed（索引 15/16）。
        #   material_code 只是本地行的编码列，解析自动建的占位行会把图纸代号
        #   （M-1、DB01 这类）写进去；只有 erp_goods_code 才是真在 ERP 申报过的编号。
        #   名称规则命中时必须以 erp_goods_code 为准，否则假匹配会把占位代号推进 ERP。
        "material_sql": ("SELECT match_key, name, density, price, price_unit, category, "
                         "usage_unit, purchase_unit, spec_note, material_code, std_thickness, "
                         "length_mm, width_mm, height_mm, fid, erp_goods_code, erp_pushed "
                         "FROM material_master"),
        # 单位换算表：采购单位 → 用量单位。1 采购单位 = factor 用量单位
        #   material_key='*' 为通用行（同量纲，如 1 吨=1000 kg）；具体物料行覆盖通用行
        #   round_up=1 表示必须整单位采购（如 1000 个/盒的铆钉，用 50 个也得买 1 盒）
        #   注意：:keys 是列表参数，加载时会自动补上 '*'；SQLAlchemy 用 expanding 绑定展开成 IN (?,?,…)
        "unit_sql": ("SELECT material_key, from_unit, to_unit, factor, dimension, round_up, note "
                     "FROM unit_conversion WHERE material_key IN :keys"),
        # 连库时按「工艺路线 主辅表」取工序单价：
        #   主表 routing_master 按 产品(product)/部件(component) 归属；
        #   辅表 routing_detail 列出该路线下的工序明细(工序名/单价/计价单位)。
        # 解析顺序：先查 部件(component)级路由，再回退 产品(product)级路由（主辅表继承）。
        "process_sql": (
            "SELECT m.owner_code, m.owner_type, d.proc_name, d.unit_price, d.price_unit, d.std_hours "
            "FROM routing_master m "
            "JOIN routing_detail d ON d.routing_code = m.routing_code "
            "WHERE (m.owner_code = :pc AND m.owner_type = 'product') "
            "   OR (m.owner_code IN :ocs AND m.owner_type = 'component')"
        ),
    },

    # 密度表：不再写死 —— 由 reload_ref_data() 从 material_density 表灌入
    # （连不上库时用 common/db_seed.py 内嵌数据兜底）。_default 为缺省密度。
    "density": {},
    # 材料库 density 字段的单位（代码内部统一换算到 SI: kg/m³ 再算重）。
    # 若你们 ERP 的 density 列是 kg/m³（如钢=7850），把这里改成 "kg/m3" 即可，无需改公式。
    "density_unit": "g/cm3",

    # 需用量的计算基准（仅对「需加工的自制件」生效；外购件按 price_unit 直接计价，不看轮廓）：
    #   "gross" = 毛用量：板件按外接矩形下料（下料消耗/报价常用，含边角料）
    #   "net"   = 净用量：按图形轮廓净面积（部件实际含料量/净重）
    # 两者都会算出来写进 Excel，这里只决定「材料费按哪个算」。
    "usage_basis": "gross",

    # 物料主数据（与 material_master 表一一对应）。
    # 【双单位口径】每个物料都有两个单位，price 是「元 / 采购单位」：
    #   usage_unit    用量单位：BOM 算出来的量的单位（kg / piece / m / m²）
    #   purchase_unit 采购单位：供应商卖给你的单位（t / 盒 / 包 / 根 / 张 …）
    # ── 主数据：不再写死在代码里（取消代码写死）─────────────────────────────
#   连库时：从 material_master / unit_conversion / routing_master+detail 实时读取与写回；
#   未连库时：从 common/db_seed.py 内嵌常量读取（不再需要 demo_seed.json）。
#   编辑入口：Web 界面「主数据表格」页（/api/table/*），可直写数据库。
    "seed_materials": [],
    "unit_conversion": [],
    # 采购是否默认整单位进位；0=按用量比例摊（报价常用），物料行的 round_up 优先于此
    "purchase_round_up": False,
    # 紧固件判定关键词：不再建表 —— 由 reload_ref_data() 用 db_seed.REF_FASTENER 灌入
    "fastener_keywords": [],
    "seed_routing": [],

    # 真实 CAD 识别出的材质名常杂乱（如 Q235B / AL6061 / 不锈钢），归一为材料库键名
    # —— 由 reload_ref_data() 用「物料库 name→match_key + 内置 REF_MATERIAL_ALIAS」灌入
    "material_alias": {},

    # 大模型识别出的工序名常是自由文本（切割/折弯/喷塑…），归一为成本库标准工序名
    # —— 由 reload_ref_data() 用「routing_detail 标准工序名 + 内置 REF_PROCESS_ALIAS」灌入
    "process_alias": {},

    # ---- genbom 模式「揭示内部部件」的生图后端（渲染效果图 → 推测内部部件 BOM）----
    # backend: auto / none / comfyui / freecad。auto 时按下面各后端的可用性自动选。
    "image_gen": {
        "backend": "auto",
        "comfyui": {
            # ComfyUI 服务地址（HTTP API）。留空 = 不使用 ComfyUI。
            "url": "",
            # 工作流：直接写工作流 dict，或指向一个 workflow JSON 文件（workflow_path）。
            # 工作流需含一个 LoadImage 节点（本适配器把效果图喂给它）+ 一个 SaveImage 节点（出图）。
            "workflow": {},
            "workflow_path": "",
            "params": {"steps": 25, "cfg": 5.0, "denoise": 0.85},
            "timeout": 180,
            # ★ 2026-10-16 算法优化（详见 backend/biz_image_gen.py 模块 docstring）：
            # variants —— 一次出几张内部结构图（爆炸/剖切）。单视角必遮挡内部部件，
            #   多视角并行生成可成倍增加 BOM 推测信号。默认 4。
            "variants": 4,
            # cache —— 同图同工作流同参数命中缓存则复用已出图，不重复烧 GPU。默认开。
            "cache": True,
            # prompts —— 正向提示词注入：沿 KSampler.positive 链路按图找到正向 CLIPTextEncode，
            #   把爆炸图指令拼到用户原提示词前面（不覆盖原提示、不动负向提示）。
            #   inject=False 可关闭；positive 可覆盖默认英文爆炸指令。
            "prompts": {"inject": True, "positive": ""},
        },
        "freecad": {
            # FreeCAD 命令行（FreeCADCmd.exe / freecadcmd）。留空 = 不使用。
            "cmd": "",
            # 从 .FCStd 出图（爆炸/剖视）的自定义脚本（绝对路径）。留空 = 仅支持「纯效果图→NotApplicable 回退」。
            "script": "",
            "timeout": 300,
        },
        # ★ 2026-10-16：OpenCV + 领域模板兜底（无需大模型、无需联网）。
        #   当 VLM 对渲染图推不出 BOM 时，用 CV 检测常见品类（浴室柜等）的可见结构并套模板出 BOM。
        "cv_fallback": {
            "enabled": True,
            # category：当前支持 bathroom_vanity；auto 留待后续按文件名/图像特征自动识别。
            "category": "bathroom_vanity",
        },
        "prompts": {},
    },
}
def load_seed():
    """读内置主数据种子（未连库时用）。数据源 = common/db_seed.py 内嵌常量，不再需要 JSON。"""
    import importlib.util
    bp = os.path.join(_ROOT, "common", "db_seed.py")
    if not os.path.isfile(bp):
        print(f"[提示] 找不到 {bp}（主数据种子与建表脚本），未连库时将无种子数据可用。")
        return None
    try:
        spec = importlib.util.spec_from_file_location("cad_bom_seed", bp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return {"seed_materials": [dict(x) for x in mod.SEED_MATERIALS],
                "unit_conversion": [dict(x) for x in mod.SEED_UNITS],
                "seed_routing": [dict(x) for x in mod.SEED_ROUTING]}
    except Exception as e:
        print(f"[警告] 读取主数据种子失败：{e}")
        return None
if not CONFIG["erp"].get("connection"):
    _SD = load_seed()
    if _SD:
        CONFIG["seed_materials"] = _SD.get("seed_materials", []) or []
        CONFIG["unit_conversion"] = _SD.get("unit_conversion", []) or []
        CONFIG["seed_routing"] = _SD.get("seed_routing", []) or []
_OVERHEAD_PATH = os.path.join(_ROOT, "config_overlay.json")
def _load_overhead_overlay():
    """启动时把落盘的 overlay 合并进 CONFIG['overhead']，使上次设置生效。

    ★ 2026-10-15（B2 通用区去重）：实现已抽入 common/config_overlay.apply_overhead，
      本函数仅作「薄包装」委托（路径用本模块 _OVERHEAD_PATH，行为不变）。"""
    from common.config_overlay import apply_overhead as _impl
    _impl(CONFIG, _OVERHEAD_PATH)
def get_overhead():
    """返回当前生效的费用比例（CONFIG 默认 + 落盘 overlay 覆盖）。"""
    return dict(CONFIG.get("overhead", {}) or {})
def save_overhead(rates):
    """把费用比例写回 CONFIG 并落盘 overlay.json，后续 cost_summary 实时生效。

    ★ 2026-10-15（B2 通用区去重）：实现已抽入 common/config_overlay.save_overhead，
      本函数仅作「薄包装」委托（行为不变）。"""
    from common.config_overlay import save_overhead as _impl
    return _impl(CONFIG, _OVERHEAD_PATH, rates)
def _load_vlm_overlay():
    """启动时把落盘 overlay 里的 vlm 配置（api_key/base_url/model）合并进 CONFIG['vlm']。

    ★ 2026-10-15（B2 通用区去重）：实现已抽入 common/config_overlay.apply_vlm，
      本函数仅作「薄包装」委托（行为不变）。"""
    from common.config_overlay import apply_vlm as _impl
    _impl(CONFIG, _OVERHEAD_PATH)
def save_vlm_config(base_url=None, model=None, api_key=None, enable_thinking=None):
    """把 VLM 连接配置写回 CONFIG 并落盘 overlay（保留已有的 overhead，不清掉）。

    只覆盖显式传入且非空的字段；返回当前生效的 vlm 配置。
    enable_thinking 单独处理：bool 的 False 是有效值（关闭思考），不能按「非空才写」处理。

    ★ 2026-10-15（B2 通用区去重）：实现已抽入 common/config_overlay.save_vlm，
      本函数仅作「薄包装」委托（行为、签名、返回值均不变）。"""
    from common.config_overlay import save_vlm as _impl
    return _impl(CONFIG, _OVERHEAD_PATH, base_url, model, api_key, enable_thinking)
_load_overhead_overlay()
_load_vlm_overlay()          # 视觉模型凭证：从 overlay 读回，避免「配置页填了重启就丢」

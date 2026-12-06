# -*- coding: utf-8 -*-
"""app_config —— 部署级配置（数据库 / 日志 / 存储路径）的**单一事实来源**。

【兼容性补丁 2026-11-04：MSVC 14.50 CRT 预载】
-----------------------------------------------------------------------
在本模块最前端（任何 onnxruntime import 之前）显式 LoadLibrary 程序目录下的
MSVC 14.50 运行时，解决 onnxruntime 1.31 在老 CRT（system32 14.16）上的
_Cnd_wait 条件变量段错误（0xc0000005）。

选在 app_config.py 里做这件事的原因：
  · 它是全站 import 链的最底层（web_api / engine_bom / pdf_vector_facts 都会 import）
  · PyInstaller 打包的 exe 和源码部署两种形态都命中（PyInstaller 把它冻在 PYZ 里）
  · ctypes.WinDLL 在冻结包里同样可用（它是 Python 内置的）

失败静默——不是所有机器都有这个问题，也不是所有路径都需要。
-----------------------------------------------------------------------

为什么要有这个模块（2026-10-20 用户口径：这三类要「能直接读配置文件」）
--------------------------------------------------------------------------
这三类配置原本散落硬编码在代码里，改一处要找五个文件，且互相抄来抄去已经抄出
不一致（实证：`common/db_common.py` 的备用账号是 `UID=ljs`，
`common/db_seed.py` 抄了一份却是 `UID=sa` —— 同库不同号，属真实事故隐患）：

  · 数据库连接串 —— db_common.py / db_seed.py 各写一份（账号已漂移）
  · 日志路径     —— run_server.py 2 处、web_api.py 2 处、biz_cost_quote.py 1 处，
                    且估价 traceback 直接落**项目根目录**（`_valuation_traceback.log`）
  · 解析结果路径 —— bom_config.py 的 `result_root` 曾写死本机目录

现在统一读 `config_app.json`（项目根），并保留**环境变量最高优先级**（容器/生产
环境注入用）。配置文件缺失/损坏一律回落到内置默认值 —— 保证「删了配置也能跑」，
不因配置问题把服务起不来。

三级优先级（从高到低）
----------------------
    ① 环境变量（如 CAD_BOM_DB_SERVER）   ← 生产/CI 注入，不落盘、便于密钥管理
    ② 配置文件 config_app.json           ← 日常改这个
    ③ 本模块内置 DEFAULT_*              ← 兜底，配置文件缺失时用

与 `common/config_overlay.py` 的分工（别搞混）
----------------------------------------------
  · **config_app.json（本模块）** = 部署级、**一般不常改**：连哪个库、日志放哪、
    解析结果存哪。改这类要动环境，通常是「换台机器/换个项目目录」时改一次。
  · **config_overlay.json**         = 运行级、**界面可改**：VLM 凭证、AI读图并发等。
    界面上的「配置页」写的就是它，改完立即生效、重启不丢。
  · 二者互不覆盖：一个是「环境在哪」，一个是「环境里怎么跑」。

用法
----
    from common.app_config import (
        db_odbc_trusted, db_odbc_sa, db_settings_dict, logs_dir, log_path,
        result_root, export_dir, cache_dir,
    )

    log_path("web_backend")       → <logs_dir>/web_backend.log
    result_root()                 → 解析结果根目录（每个图纸派生 <文件名>解析结果/）

密码（sa_password）落盘在配置文件里只适合内网/本机；对外环境请用环境变量
`CAD_BOM_SA_PWD` 注入，配置文件里留空即可（本模块会优先取环境变量）。
"""
import copy
import json
import os
import sys as _sys
from typing import Any          # ★ 2026-11-23：_route_raw_for 的 dict[str, Any] 缺导入 → 全站 import 崩

# ---- 预载程序目录下的 MSVC 14.50 运行时（解决老 CRT 混用段错误） ----
def _preload_local_msvcrt():
    try:
        import ctypes
    except ImportError:
        return
    _crt_names = ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll")
    _preloaded = []
    _frozen = getattr(_sys, "frozen", False)
    _candidates = []
    if _frozen:
        # PyInstaller 单目录：exe 同级
        _candidates.append(os.path.dirname(_sys.executable))
    else:
        # 源码布局：项目根（app_config.py 的父目录 → 再上一级）
        _candidates.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    _candidates = [p for p in _candidates if p and os.path.isdir(p)]
    for _crt in _crt_names:
        for _dir in _candidates:
            _full = os.path.join(_dir, _crt)
            if os.path.isfile(_full):
                try:
                    ctypes.WinDLL(_full, mode=ctypes.RTLD_GLOBAL)
                    _preloaded.append(_crt)
                except OSError:
                    pass
                break
    if _preloaded:
        print(f"[crt] 预载 MSVC 14.50 CRT: {_preloaded}", flush=True)
_preload_local_msvcrt()

# --------------------------------------------------------------------------
# 为什么要有这个模块（2026-10-20 用户口径：这三类要「能直接读配置文件」）
# --------------------------------------------------------------------------
# 这三类配置原本散落硬编码在代码里，改一处要找五个文件，且互相抄来抄去已经抄出
# 不一致（实证：`common/db_common.py` 的备用账号是 `UID=ljs`，
# `common/db_seed.py` 抄了一份却是 `UID=sa` —— 同库不同号，属真实事故隐患）：
#
#   · 数据库连接串 —— db_common.py / db_seed.py 各写一份（账号已漂移）
#   · 日志路径     —— run_server.py 2 处、web_api.py 2 处、biz_cost_quote.py 1 处，
#                     且估价 traceback 直接落**项目根目录**（`_valuation_traceback.log`）
#   · 解析结果路径 —— bom_config.py 的 `result_root` 曾写死本机目录
#
# 现在统一读 `config_app.json`（项目根），并保留**环境变量最高优先级**（容器/生产
# 环境注入用）。配置文件缺失/损坏一律回落到内置默认值 —— 保证「删了配置也能跑」，
# 不因配置问题把服务起不来。
#
# 三级优先级（从高到低）
# ----------------------
#     ① 环境变量（如 CAD_BOM_DB_SERVER）   ← 生产/CI 注入，不落盘、便于密钥管理
#     ② 配置文件 config_app.json           ← 日常改这个
#     ③ 本模块内置 DEFAULT_*              ← 兜底，配置文件缺失时用
#
# 与 `common/config_overlay.py` 的分工（别搞混）
# ----------------------------------------------
#   · **config_app.json（本模块）** = 部署级、**一般不常改**：连哪个库、日志放哪、
#     解析结果存哪。改这类要动环境，通常是「换台机器/换个项目目录」时改一次。
#   · **config_overlay.json**         = 运行级、**界面可改**：VLM 凭证、AI读图并发等。
#     界面上的「配置页」写的就是它，改完立即生效、重启不丢。
#   · 二者互不覆盖：一个是「环境在哪」，一个是「环境里怎么跑」。
#
# 用法
# ----
#     from common.app_config import (
#         db_odbc_trusted, db_odbc_sa, db_settings_dict, logs_dir, log_path,
#         result_root, export_dir, cache_dir,
#     )
#
#     log_path("web_backend")       → <logs_dir>/web_backend.log
#     result_root()                 → 解析结果根目录（每个图纸派生 <文件名>解析结果/）
#
# 密码（sa_password）落盘在配置文件里只适合内网/本机；对外环境请用环境变量
# `CAD_BOM_SA_PWD` 注入，配置文件里留空即可（本模块会优先取环境变量）。

# 项目根（本文件在 <root>/common/ 下，故上溯一层）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# --------------------------------------------------------------------------
# 配置文件按域拆分（2026-11-23，用户口径「配置文件不要都写一起，这样也好处理」）
# --------------------------------------------------------------------------
# 旧版所有部署级配置挤在单个 config_app.json；现按域拆成三份，各管一块：
#   · config_db.json       数据库连接（db）
#   · config_storage.json  日志目录/文件名（logs）、结果/导出/缓存/上传目录（storage）
#   · config_erp.json      ERP 主数据 SQL（erp）+ 数夫 sfapi 各接口（erp_api_*）
# VLM 等运行级配置仍走 config_overlay.json（界面可改），不在本模块。
#
# 兼容回退：新文件缺失时，旧单文件 config_app.json 里对应段仍被读取 —— 老部署
# 不需要一次性迁移；界面保存（save_config_patch）按段路由写到对应新文件。
# 发布包只带 *.example.json 模板，绝不带真实配置。
APP_CONFIG_FILENAME = "config_app.json"            # 旧单文件（兼容回退用）
APP_CONFIG_EXAMPLE_FILENAME = "config_app.example.json"

# 段 → 所属配置文件（同文件内的段共用一份落盘文件）
_SECTION_FILE = {
    # db 域
    "db": "config_db.json",
    # storage 域
    "logs": "config_storage.json",
    "storage": "config_storage.json",
    "image_share": "config_storage.json",
    # erp 域
    "erp": "config_erp.json",
    "erp_api": "config_erp.json",
    "erp_api_material": "config_erp.json",
    "erp_api_process": "config_erp.json",
    "erp_api_routing": "config_erp.json",
    "erp_api_goods_sort": "config_erp.json",
    "erp_api_bom_template": "config_erp.json",
    "erp_api_color": "config_erp.json",
    "erp_api_unit": "config_erp.json",
    "erp_api_autocode": "config_erp.json",
    "erp_api_sort_save": "config_erp.json",
    "erp_api_goods": "config_erp.json",
    "erp_api_goods_info": "config_erp.json",
    "erp_api_bom": "config_erp.json",
    "erp_api_user": "config_erp.json",
    "erp_api_push_material": "config_erp.json",
}
# 各域示例模板名（ensure_deploy_config 首次生成用）
_DOMAIN_EXAMPLE = {
    "config_db.json": "config_db.example.json",
    "config_storage.json": "config_storage.example.json",
    "config_erp.json": "config_erp.example.json",
}
# 段 → 归属域（defaults 分组键，与 _SECTION_FILE 对齐）
_DB_SECTIONS = ("db",)
_STORAGE_SECTIONS = ("logs", "storage")
_ERP_SECTIONS = tuple(s for s, f in _SECTION_FILE.items() if f == "config_erp.json")


# ============ ③ 内置默认值（配置文件缺失时的兜底）============
DEFAULT_DB = {
    # ODBC 驱动名：本机装的是 ODBC Driver 18（默认加密，不加 TrustServerCertificate 会握手失败）
    "driver": "ODBC Driver 18 for SQL Server",
    "server": r".\SQLEXPRESS",
    "database": "FurnitureCADDB",
    "trusted_connection": True,
    "encrypt": True,
    "trust_server_certificate": True,
    "sa_user": "ljs",
    "sa_password_env": "CAD_BOM_SA_PWD",
    "sa_password": "",
    # 超时（秒）。0 = 用 ODBC 默认。显式给值可避免网络抖动时挂死
    "timeout": 30,
    "login_timeout": 15,
}


DEFAULT_LOGS = {
    # 相对 ROOT 或绝对路径均支持；相对路径按项目根解析
    "dir": "logs",
    # 2026-12-01：历史日志自动清理（run/parse 归档与启动归档），
    # 共享错误日志 web_backend.log / api_errors.log / parse_match.log 始终保留。
    "auto_clean": True,
    "retention_days": 14,
    "max_total_mb": 100,
    "files": {
        "web_backend": "web_backend.log",        # 看门狗启动/崩溃日志
        "worker_mark": "worker_mark.log",        # worker 进度打点
        "parse_traceback": "parse_worker_traceback.log",  # 解析 worker 未捕获异常
        "server_lock": "web_server.lock",        # 单实例锁
        "valuation_traceback": "_valuation_traceback.log",  # 估价异常 traceback
    },
}

DEFAULT_STORAGE = {
    # 解析结果根目录：每个 CAD 文件在其下派生「<文件名>解析结果/」
    #   内含 pdf_img（页面图）/ dwg_img（图纸大图）/ anim（三维动画）/ parse.json
    # ★ 默认空串 → result_root() 回落到「项目根/解析结果」，任何机器都能跑；
    #   部署时必须在 config_app.json 里改成服务器上真实存在且有写权限的目录。
    "result_root": "",
    # 导出目录（Excel/三维模型等交付物）。空 = 项目根/导出
    "export_dir": "",
    # 缓存根目录（AI读图缓存 / 图框快扫 / LibreDWG 盘缓存等，可安全删除重建）
    "cache_dir": ".cache",
    # 交付文档落盘目录（用户操作说明/设计文档）。留空 = 跟随 result_root
    "docs_dir": "",
    # 上传原始图纸落盘目录。留空 = result_root/uploads；绝不落系统临时目录
    "upload_dir": "",
}

# 订单附图共享目录（订单 BOM 推 ERP 成功后，把 frames 高清帧图按订单号子目录复制过去）。
# path 留空 = 不启用转发；UNC 共享（\\server\share\...）才需要填 username/password，
# 本机目录或已映射盘可留空。重复触发按同名覆盖，不累积历史副本。
DEFAULT_IMAGE_SHARE = {
    "enabled": True,
    "path": "",
    "username": "",
    "password": "",
}

# ---- ERP 源（2026-10-21）----
# 口径：material_master.match_key = 设计图纸上的物料编码（BOM 用它匹配）；
#       material_master.material_code = ERP 物料编码（一一对应的目标字段）。
# source_connection 留空 = 本地 FurnitureCADDB 的 material_master 就是 ERP 主数据
# （当前部署即如此）；接入独立 ERP 库时填它的 SQLAlchemy 连接串，本系统只读。
DEFAULT_ERP = {
    "source_connection": "",
    # 六类主数据的 ERP 视图查询。留空 = 用 biz_erp_fill 的默认视图名：
    #   material -> v_erp_item / unit_conversion -> v_erp_unit_conversion
    #   routing_master -> v_erp_routing_master / routing_detail -> v_erp_routing_detail
    #   material_density -> v_erp_item_density / unit_alias -> v_erp_unit_alias
    # 视图字段契约见 docs/ERP对接需求_表结构与数据要求_20261021.md
    "material_sql": "",
    "unit_conversion_sql": "",
    "routing_master_sql": "",
    "routing_detail_sql": "",
    "material_density_sql": "",
    "unit_alias_sql": "",
    # 应用用户：用户代码 + 用户名。留空 = 默认视图 v_erp_user；
    # 查询只读，至少包含 user_code / user_name 两列（别名见 biz_user）。
    "user_sql": "",
    # 兼容旧配置（routing_sql 作为 routing_master_sql 的兜底；drawing_sql 预留）
    "routing_sql": "",
    "drawing_sql": "",
    # 单次拉取上限：防误配大表把内存打满（0 = 不限制）
    "max_rows": 200000,
}

# ---- 数夫 sfapi HTTP 接口（2026-10-23）----
# 口径：用户同步等「表单接口取数」统一走 common/sfapi_client.py，
#       IP/端口/账号只写这里，代码里不出现硬编码地址。
# base_url 留空 = 不启用接口源，用户同步回落到 erp.user_sql。
# 密码落盘只适合内网/本机；对外环境请用环境变量 CAD_BOM_ERP_API_PWD 覆盖。
DEFAULT_ERP_API = {
    "base_url": "",                       # 例：http://<ERP_SERVER>:1203
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "sf",
    "password": "",
    "username_env": "CAD_BOM_ERP_API_USER",
    "password_env": "CAD_BOM_ERP_API_PWD",
    "timeout": 20,
    "retries": 2,
    "retry_delay": 1.0,
    # —— 取数默认值（业务层可覆盖）——
    "form_code": "ADM001",
    "inter_code": "ADM_USRMST",
    "return_fields": "fUsrName",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
    # ★ 2026-11-26：多账套（数夫一套服务多个账套名）。名称列表 + 当前账套，
    #   由「基础数据 › 接口/连接」顶部共用集成维护，顶栏「本地服务 8011」显示当前账套。
    "account_sets": [],
    "account_set": "",
}

# 数夫 sfapi 物料库接口（2026-10-23，与 erp_api 同源但取数表单/接口号不同）
#   取物料主数据：form=BOM005_FrmRM / inter=BOM005_RMMst
#   字段映射见 business_logic/biz_material._MAT_ALIASES：
#     fGoodsCode→物料代号(ERP编码,PK)  fGoodsName→材料名称  fSortName→类别
#     fBusinessUnitName→计价单位  fStdUnitName→用量单位  fStkUnitName→采购单位
#     fBrandName→品牌  fClrName→颜色  fSizeDesc→规格  fToQty2→换算数量(标准→库存)
#     fLastPchUp→采购价(单价)  fGoodsId→ERP内部ID
#     fnl/fnw/fnh→净长/净宽/净高（长宽高，2026-11-08 加入 return_fields；
#       biz_material 落到 app_material.length_mm/width_mm/height_mm）
#   注：用户给的映射文本写的是 fToQty3，但数夫实际返回字段是 fToQty2（已实测），
#       故 return_fields 用 fToQty2；biz_material 别名同时兼容 ftoqty2/ftoqty3。
DEFAULT_ERP_API_MATERIAL = {
    "base_url": "",                       # 例：http://<ERP_SERVER>:1203（与 erp_api 同机）
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "",                       # ★ 2026-11-05 改为空（继承 erp_api），之前硬编码 "sf" 导致子段看不到继承提示
    "password": "",
    "username_env": "CAD_BOM_ERP_API_MATERIAL_USER",
    "password_env": "CAD_BOM_ERP_API_MATERIAL_PWD",
    "timeout": 60,                        # 物料库约 7.5 万行，单次取数偏慢，放宽超时
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,                   # 7.5 万行不截断
    # —— 取数默认值（业务层可覆盖）——
    "form_code": "BOM005_FrmRM",
    "inter_code": "BOM005_RMMst",
    "return_fields": "fGoodsName,fGoodsCode,fSortName,fBusinessUnitName,fStdUnitName,fStkUnitName,fBrandName,fClrCode,fClrName,fSizeDesc,fToQty2,fLastPchUp,fnl,fnw,fnh",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}

# 数夫 sfapi 工艺路线/工序接口（2026-10-23，与 erp_api 同源但取数表单/接口号不同）
#   取工序主数据：form=Formcommon / inter=PRCMST
#   字段映射见 business_logic/biz_process._PROC_ALIASES：
#     fPrcCode  → process_code  (工序代号/ERP编号, PK)
#     fStdHUp   → price         (工序标准工价(小时)/工序单价)
#     fPrcName  → process_name  (工序名称/工序名)
#   币种默认 RMB；计价单位取材料的计价单位（本接口不返回，按物料绑定/算价时解析，
#   故 app_process.price_unit 预留 NULL）；工艺路线编号默认 product:*（通配）。
#   注：数夫返回字段全小写（fprccode / fstdhup / fprcname）。
DEFAULT_ERP_API_PROCESS = {
    "base_url": "",                       # 例：http://<ERP_SERVER>:1203（与 erp_api 同机）
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "",                       # ★ 2026-11-05 改为空（继承 erp_api），之前硬编码 "sf" 导致子段看不到继承提示
    "password": "",
    "username_env": "CAD_BOM_ERP_API_PROCESS_USER",
    "password_env": "CAD_BOM_ERP_API_PROCESS_PWD",
    "timeout": 30,                        # 工序主数据体量一般不大，30s 足够
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,
    # —— 取数默认值（业务层可覆盖）——
    "form_code": "Formcommon",
    "inter_code": "PRCMST",
    "return_fields": "fPrcCode,fStdHUp,fPrcName",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}

# 数夫 sfapi 工艺路线明细（制程/工序）接口（2026-11-04，与 erp_api 同源）
#   取制程与工序：form=BOM009_FrmMRouting / inter=Query
#   字段映射见 business_logic/biz_routing_sync._ROUTING_ALIASES：
#     fPrcCode → proc_code        (ERP工序代号)
#     fPrcName → 工序名（用于与本地 routing_detail.proc_name 逐字匹配）
#     fMRCode  → mr_code          (ERP制程代号)
#     fMRName  → process_category (制程名称；该列语义已由「工序类别」改为「制程名称」)
#   fMachiningTime / fMachiningTimes / fMachiningUp 只随接口返回，**暂不落库**：
#   本地 unit_price / std_hours 是算价口径，不拿 ERP 加工参数覆盖（避免静默改价）。
#   本接口只读；base_url / 账号继承 erp_api（同一台数夫服务），不重复落盘凭证。
DEFAULT_ERP_API_ROUTING = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/BaseFormInter/GetData",
    "save_path": "/sfapi/action?code=MRoutingData_Inter",   # 新增制程（写 ERP）
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_ROUTING_USER",
    "password_env": "CAD_BOM_ERP_API_ROUTING_PWD",
    "timeout": 30,                        # 制程/工序体量一般不大，30s 足够
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,
    # —— 取数默认值（业务层可覆盖；字段名严格按用户给的 payload）——
    "form_code": "BOM009_FrmMRouting",
    "inter_code": "Query",
    "return_fields": "fPrcName,fPrcCode,fMRName,fMRCode,fMachiningTime,fMachiningTimes,fMachiningUp",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}

# 数夫 sfapi 产品类别库接口（2026-10-26，与 erp_api 同源，表单/接口号不同）
#   取产品类别树：form=Formcommon / inter=COPM_GoodsAllSortMst
#   字段映射见 business_logic/biz_goods_sort._SORT_ALIASES：
#     fSortCode  → fsortcode  (ERP 类别代号, PK)
#     fSortName  → fsortname  (类别名称)
#     fPSortCode → fpsortcode (上级类别代号, 用于前端树形递归)
#     fGoodsType → fgoodstype (货品类型 ★2026-11-06 用户口径完整字典：
#                              1=产品 2=材料 3=部件 4=设备 5=工模具 6=刀具
#                              7=板件 8=自定义 9=门板自定义 10=工序（bom_tree 专用）；
#                              0=项目 也是 bom_tree 专用；
#                              A=部件分类库 D=外协/工艺 是 ERP 实测遗留代号，保留显示；
#                              2026-10-29 加，用来把一棵树拆成
#                              「产品类别 / 部件类别 / 材料类别」三个标签页)
#   本接口只读；base_url / 账号继承 erp_api（同一台数夫服务），不重复落盘凭证。
DEFAULT_ERP_API_GOODS_SORT = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_GOODS_SORT_USER",
    "password_env": "CAD_BOM_ERP_API_GOODS_SORT_PWD",
    "timeout": 30,                        # 类别库体量一般不大，30s 足够
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,
    # —— 取数默认值（业务层可覆盖）——
    "form_code": "Formcommon",
    "inter_code": "COPM_GoodsAllSortMst",
    "return_fields": "fSortName,fSortCode,fPSortCode,fGoodsType",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}

# 数夫 sfapi 颜色库接口（2026-11-25，与 erp_api 同源，表单/接口号不同）
#   用户口径「通用接口加个 fFormCode=COP011_FrmClr / fInterCode=COPM_ClrMst，
#   同步 fClrCode 颜色代号 / fClrName 颜色，加个颜色表」。
#   取颜色主数据：form=COP011_FrmClr / inter=COPM_ClrMst
#   字段映射见 business_logic/biz_erp_dict：
#     fClrCode → fclrcode 颜色代号（本地业务主键）
#     fClrName → fclrname 颜色名称
#   本接口只读；base_url / 账号继承 erp_api（同一台数夫服务），不重复落盘凭证。
DEFAULT_ERP_API_COLOR = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_COLOR_USER",
    "password_env": "CAD_BOM_ERP_API_COLOR_PWD",
    "timeout": 30,                        # 颜色库体量小，30s 足够
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,
    # —— 取数默认值（业务层可覆盖）——
    "form_code": "COP011_FrmClr",
    "inter_code": "COPM_ClrMst",
    "return_fields": "fClrCode,fClrName",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}

# 数夫 sfapi BOM 模板接口（2026-11-23，与 erp_api 同源，表单/接口号不同）
#   取 BOM 模板主数据：form=BOM091_FrmBOMTemplateMng / inter=Mst
#   字段映射见 business_logic/biz_bom_template：
#     fBomTempCode → fbomtempcode 模板代号（本地业务主键）
#     fBomTempName → fbomtempname 模板名称
#     fCFlag       → fcflag       审核状态（0 未审核 / 1 已审核）
#     fCDate       → fcdate       建立日期
#     fApprover    → fapprover    审核人
#   本接口只读；base_url / 账号继承 erp_api（同一台数夫服务），不重复落盘凭证。
DEFAULT_ERP_API_BOM_TEMPLATE = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_BOM_TEMPLATE_USER",
    "password_env": "CAD_BOM_ERP_API_BOM_TEMPLATE_PWD",
    "timeout": 30,
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,
    # —— 取数默认值（业务层可覆盖）——
    "form_code": "BOM091_FrmBOMTemplateMng",
    "inter_code": "Mst",
    "return_fields": "fBomTempCode,fBomTempName,fCFlag,fCDate,fApprover",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}

# 数夫 sfapi 单位库接口（2026-11-04，与 erp_api 同源，表单/接口号不同）
#   取计量单位：form=ADM009_FrmUnit / inter=ADM009_FrmUnit_QUERY
#   字段映射见 business_logic/biz_unit._UNIT_ALIASES：
#     fUnitName  → funitname  (单位名称，如「公斤」「张」) → 本地 unit_alias.alias
#     fUnitCode  → funitcode  (单位代号，如 kg / PCS)     → 本地 unit_alias.unit
#   本接口只读；base_url / 账号继承 erp_api（同一台数夫服务），不重复落盘凭证。
DEFAULT_ERP_API_UNIT = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_UNIT_USER",
    "password_env": "CAD_BOM_ERP_API_UNIT_PWD",
    "timeout": 30,                        # 单位库体量小，30s 足够
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,
    # —— 取数默认值（业务层可覆盖）——
    "form_code": "ADM009_FrmUnit",
    "inter_code": "ADM009_FrmUnit_QUERY",
    "return_fields": "fUnitName,fUnitCode",
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}


# 数夫 sfapi 自动编号（取 ERP 新编码）接口（2026-10-29）
#   ERP 复核里「匹配不上」的 BOM 行要向 ERP 申请一个新货品编号，走的是 action 接口，
#   不是取数接口：路径 /sfapi/action?code=GetAutoCodeValue，请求体 {"Datas":[{...}]}。
#   2026-10-29 实测契约（写死在 business_logic/biz_erp_autocode.py 的 docstring 里）：
#     · Datas 里 11 个键必须全部出现（少一个 SP 报「列名 'xxx' 无效」），fID 不能缺；
#     · HTTP 恒 200，业务成败看 body 的 Succeed / Status / ErrorMessage；
#     · 成功回 Datas:[{AutoName, fid(小写回显), AutoCode}]；同一分类重复调用回同一个号。
#   base_url / 账号继承 erp_api（同一台数夫服务），不重复落盘凭证。
DEFAULT_ERP_API_AUTOCODE = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/action?code=GetAutoCodeValue",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_AUTOCODE_USER",
    "password_env": "CAD_BOM_ERP_API_AUTOCODE_PWD",
    "timeout": 20,
    "retries": 1,                         # 取号有业务副作用（占号），少重试
    "retry_delay": 1.0,
    # ★ 2026-11-05：同分类多行是「一个对象一条报文」，行多时并发投递。
    #   8 = 实测稳的档位（数夫同一台服务，并发太高会把 SQL Server 连接池打满）；
    #   0 或不填 = 用业务层默认（8）；1 = 强制串行（排查问题时用）。
    "workers": 8,
}

# 数夫 sfapi 类别资料保存（新增 ERP 类别）接口（2026-11-04）
#   BOM 分析出来的「ERP 里还没有的类别」要能在程序里建，走 action 接口
#   /sfapi/action?code=SortData_Inter，请求体 {"DataId","Datas":{"TbMst":[...]},"SyncDate"}。
#   2026-11-04 Postman 直连实测（契约写死在 business_logic/biz_erp_sort_save.py 顶部）：
#     · 地址/账号与取号、取数同一台同一套 → 只覆盖 path，不落新凭证；
#     · HTTP 恒 200，成败看 body；实测成功回 {"Succeed": true, "Status": 200,
#       "ErrorMessage": ""} —— Succeed 是布尔、Status 是数字，与文档的 "1"/"404" 不同；
#     · 必填 fGoodsType(1 产品/2 材料/3 部件) + fSortCode + fSortName，其余四个可空。
#   写入有业务副作用（真在 ERP 建类别），重试次数保持 1、超时给到 30s。
DEFAULT_ERP_API_SORT_SAVE = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/action?code=SortData_Inter",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_SORT_SAVE_USER",
    "password_env": "CAD_BOM_ERP_API_SORT_SAVE_PWD",
    "timeout": 30,
    "retries": 1,
    "retry_delay": 1.0,
    "page_size": 50,                      # 一次发多少条类别（数夫 action 单次包体别太大）
}

# 数夫 sfapi 货品资料「新增」接口（2026-11-04，基础数据页「➕ 新增产品资料 / ➕ 新增部件资料」）
#   与取数接口不同，这是 action 写接口：POST {host}{path}?code=FGData_Inter（产品）
#                                                    ?code=PtData_Inter（部件）
#   历史遗留：frontend/biz_erp_push.py 里 DEFAULT_BASE_URL/USERNAME/PASSWORD 是硬编码的，
#   界面改不动 → 本段是它的**可维护版本**，留空即回落到硬编码默认值（旧 CLI 行为不变）。
DEFAULT_ERP_API_GOODS = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/action",              # 与 code_product / code_part 拼成完整 URL
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_GOODS_USER",
    "password_env": "CAD_BOM_ERP_API_GOODS_PWD",
    "timeout": 15,
    "code_product": "FGData_Inter",       # 产品资料
    "code_part": "PtData_Inter",          # 部件资料
}

# 数夫 sfapi 货品资料「拉取」接口（2026-11-04，「ERP货品资料」页 ⟳ 从 ERP 拉取产品资料）
#   取货品全字段：form=POM006_FrmFoolproofRulesSet / inter=WindowsOpenGoods
#   字段映射见 business_logic/biz_erp_goods_sync._norm_row（ERP 返回全小写 fgoodscode…）。
DEFAULT_ERP_API_GOODS_INFO = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/BaseFormInter/GetData",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_GOODS_INFO_USER",
    "password_env": "CAD_BOM_ERP_API_GOODS_INFO_PWD",
    "timeout": 60,                        # 货品全表体量较大
    "retries": 2,
    "retry_delay": 1.0,
    "max_rows": 200000,
    "form_code": "POM006_FrmFoolproofRulesSet",
    "inter_code": "WindowsOpenGoods",
    "return_fields": ("fGoodsCode,fGoodsID,fGoodsName,fGoodsType,"
                      "fnh,fnl,fnw,fQuickQuery,fSizeDesc,fStdUnit,fClrCode,fClrName"),
    "oth_where": "1=1",
    "order": "",
    "if_open_custom_fld": False,
    "f_user_code": "Administrator",
    "f_user_name": "System Manager",
}

# 数夫 sfapi 标准 BOM / BOR 回写接口（2026-11-04，ERP 复核弹窗「📤 同步标准BOM / 标准BOR」）
#   同一台数夫服务、同一个 action 网关，只是 code 不同 → 两个路径一起放本段。
DEFAULT_ERP_API_BOM = {
    "base_url": "",                       # 同源：默认继承 erp_api 的 base_url
    "path": "/sfapi/action?code=SFStdBOM",
    "bor_path": "/sfapi/action?code=SFStdBOR",
    "username": "",                       # 继承 erp_api
    "password": "",                       # 继承 erp_api
    "username_env": "CAD_BOM_ERP_API_BOM_USER",
    "password_env": "CAD_BOM_ERP_API_BOM_PWD",
    "timeout": 30,
    "retries": 1,                         # 写入有业务副作用，少重试
    "retry_delay": 1.0,
}


# ============ 配置文件读写 ============
def app_config_path():
    """旧单文件 config_app.json 的绝对路径（兼容回退用，固定项目根）。"""
    return os.path.join(ROOT, APP_CONFIG_FILENAME)


_DEFAULT_LEGACY_PATH = os.path.join(ROOT, APP_CONFIG_FILENAME)


def config_path_for(section: str) -> str:
    """段 → 对应拆分配置文件的绝对路径（固定项目根）。

    兼容口径：若 `app_config_path()` 被外部（测试/旧部署）整体覆盖成某个单文件，
    则所有段都回退该路径 —— 保持「单文件」行为；否则按段路由到域文件。
    """
    legacy = app_config_path()
    if os.path.normpath(legacy) != os.path.normpath(_DEFAULT_LEGACY_PATH):
        return legacy
    fname = _SECTION_FILE.get(section, APP_CONFIG_FILENAME)
    return os.path.join(ROOT, fname)


def ensure_deploy_config(verbose=True):
    """首次部署兜底：缺域配置时按「模板 → 当前生效值」顺序生成，已存在**一个字节都不动**。

    返回 True 表示这次新生成了至少一份配置（调用方可打印提示）。
    兼容：旧 config_app.json 存在时直接沿用，不拆不迁；界面保存时再按段路由写入。
    发布包只带 *.example.json 模板，不带真实配置。
    """
    generated = bool(bootstrap_domain_configs(verbose=verbose))
    # 旧单文件仍存在（老部署）：不迁移，继续作为兼容回退源读取
    if verbose and os.path.isfile(app_config_path()) and not generated:
        print("[配置] 旧版 %s 仍存在：已兼容读取，域文件优先。" % APP_CONFIG_FILENAME,
              flush=True)
    return generated


def _write_json_atomic(path, data):
    """原子写 JSON（先写 .tmp 再 os.replace），与在线保存同一套写法。"""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:                                              # noqa: BLE001
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _builtin_defaults():
    """内置默认值的**深拷贝** —— 单一来源（载入配置与首启落盘共用）。

    ★ 2026-11-07 架构审计 G6：必须深拷贝，否则 `_apply_env_overrides()` 会改写
    `DEFAULT_*` 本体——环境变量撤销后旧值仍以「内置默认」身份生效，且串味跨请求。
    """
    return copy.deepcopy({
        "db": DEFAULT_DB, "logs": DEFAULT_LOGS,
        "storage": DEFAULT_STORAGE, "image_share": DEFAULT_IMAGE_SHARE,
        "erp": DEFAULT_ERP,
        "erp_api": DEFAULT_ERP_API,
        "erp_api_material": DEFAULT_ERP_API_MATERIAL,
        "erp_api_process": DEFAULT_ERP_API_PROCESS,
        "erp_api_routing": DEFAULT_ERP_API_ROUTING,
        "erp_api_goods_sort": DEFAULT_ERP_API_GOODS_SORT,
        "erp_api_bom_template": DEFAULT_ERP_API_BOM_TEMPLATE,
        "erp_api_color": DEFAULT_ERP_API_COLOR,
        "erp_api_unit": DEFAULT_ERP_API_UNIT,
        "erp_api_autocode": DEFAULT_ERP_API_AUTOCODE,
        "erp_api_sort_save": DEFAULT_ERP_API_SORT_SAVE,
        "erp_api_goods": DEFAULT_ERP_API_GOODS,
        "erp_api_goods_info": DEFAULT_ERP_API_GOODS_INFO,
        "erp_api_bom": DEFAULT_ERP_API_BOM,
    })


def _merged_file_config():
    """落盘配置的合并视图（**不含环境变量**）：旧单文件 → 三份域文件。

    顺序与 `load_app_config` 严格一致，用来判断「当前生效值到底是什么」，
    首启落盘据此写，保证不改变运行行为。
    """
    out = _read_file(app_config_path())
    if os.path.normpath(app_config_path()) == os.path.normpath(_DEFAULT_LEGACY_PATH):
        for fname in _DOMAIN_EXAMPLE:
            out = _merge(out, _read_file(os.path.join(ROOT, fname)))
    return out


def bootstrap_domain_configs(verbose=True):
    """把缺失的域配置落盘：有模板按模板，无模板按**当前生效值**（等价迁移，不改行为）。

    为什么不再只打印「未找到…按内置默认值启动」：
      ① 老部署只有 config_app.json 时，段全在里面，落盘只是把它按域拆出来，
         读到的值一模一样（含密码等字段原样保留），后续界面保存也能正确路由；
      ② 新部署没有任何配置时，落盘内容 = 内置默认值，与「按默认值启动」等价，
         但用户能在界面上直接改，不必再手抄模板。
    返回本次新生成的文件名列表。
    """
    import shutil
    made = []
    merged = _merged_file_config()
    defaults = _builtin_defaults()
    for fname, example_name in _DOMAIN_EXAMPLE.items():
        path = os.path.join(ROOT, fname)
        if os.path.isfile(path):
            continue
        example = os.path.join(ROOT, example_name)
        if os.path.isfile(example):
            try:
                shutil.copyfile(example, path)
                made.append(fname)
                if verbose:
                    print("[配置] 首次启动：已按模板生成 %s —— 请按《服务器部署说明》填好后重启。"
                          % fname, flush=True)
            except Exception as e:                                 # noqa: BLE001
                if verbose:
                    print("[配置] 生成 %s 失败（%s: %s），按内置默认值启动。"
                          % (fname, type(e).__name__, e), flush=True)
            continue
        # 无模板：按当前生效值落盘（缺的段用内置默认），一个字段都不改
        secs = [s for s, f in _SECTION_FILE.items() if f == fname]
        raw = {}
        for s in secs:
            v = merged.get(s)
            raw[s] = copy.deepcopy(v) if isinstance(v, dict) else copy.deepcopy(defaults.get(s) or {})
        try:
            _write_json_atomic(path, raw)
            made.append(fname)
            if verbose:
                print("[配置] 首次启动：已按当前生效值生成 %s（%s）。" % (fname, "/".join(secs)),
                      flush=True)
        except Exception as e:                                     # noqa: BLE001
            if verbose:
                print("[配置] 生成 %s 失败（%s: %s），按内置默认值启动。"
                      % (fname, type(e).__name__, e), flush=True)
    return made


def _read_file(path):
    """读 JSON → dict。缺失/损坏/非 dict 一律返回 {}（绝不抛，配置问题不能拖垮服务）。"""
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:                                              # noqa: BLE001
        pass
    return {}


def _merge(base, over):
    """dict 递归合并（over 覆盖 base；base 不被修改，返回新 dict）。"""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def _env(*names):
    """按顺序取第一个非空环境变量（生产注入用）。"""
    for n in names:
        v = os.environ.get(n)
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return ""


def _truthy(v, default=False):
    """'1'/'true'/'yes'/'on' → True；'0'/'false'/'no'/'off' → False；空 → default。"""
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def api_section_enabled(section: str) -> bool:
    """某个接口配置段是否启用（缺省/空值 = 启用，兼容全部旧配置）。

    2026-11-30（用户「接口支持禁用和启用，现在默认启用」）：只在配置里写 `enabled: 0`
    才视为禁用；历史配置没有这个键，一律按启用，避免升级后接口全灭。
    """
    try:
        sec = load_app_config().get(str(section or "").strip()) or {}
    except Exception:                                              # noqa: BLE001
        return True
    v = sec.get("enabled") if isinstance(sec, dict) else None
    if v is None or str(v).strip() == "":
        return True
    return str(v).strip().lower() not in ("0", "false", "no", "off", "disabled", "禁用", "停用")


def load_app_config(reload=False):
    """载入合并后的配置：内置默认 + 配置文件 + 环境变量。

    返回 dict，形如 {"db": {...}, "logs": {...}, "storage": {...}}。
    reload=True 时强制重读（测试/界面「重新加载配置」用）。"""
    # 配置来源按优先级合并：旧单文件（兼容回退） → 三份拆分文件（覆盖旧文件同段）。
    # 新文件缺失的段仍能从旧 config_app.json 读到；两者都缺则走内置默认。
    legacy_cfg = _read_file(app_config_path())
    file_cfg: dict[str, Any] = {}
    # 若旧单文件路径被整体覆盖（测试/旧部署口径），不再叠加 ROOT 下的域文件；
    # 否则按域读三份拆分文件（覆盖旧单文件同段）。
    if os.path.normpath(app_config_path()) == os.path.normpath(_DEFAULT_LEGACY_PATH):
        for fname in _DOMAIN_EXAMPLE:
            file_cfg = _merge(file_cfg, _read_file(os.path.join(ROOT, fname)))
    file_cfg = _merge(legacy_cfg, file_cfg)
    # ★ 2026-11-07 架构审计 G6：默认值必须**深拷贝**（`_builtin_defaults()` 内已 copy），
    #   否则 `_apply_env_overrides()` 会改写 DEFAULT_* 本体，导致环境变量撤销后旧值
    #   仍以「内置默认」身份生效、并跨请求/跨测试串味。
    defaults = _builtin_defaults()
    cfg = _merge(defaults, file_cfg)
    _apply_env_overrides(cfg)
    return cfg


def _apply_env_overrides(cfg):
    """环境变量覆盖（优先级最高）：CAD_BOM_DB_* / CAD_BOM_LOG_* / CAD_BOM_RESULT_ROOT。"""
    db = cfg.setdefault("db", {})
    _set_if(_env("CAD_BOM_DB_DRIVER"), db, "driver")
    _set_if(_env("CAD_BOM_DB_SERVER"), db, "server")
    _set_if(_env("CAD_BOM_DB_NAME"), db, "database")
    _set_if(_env("CAD_BOM_DB_USER"), db, "sa_user")
    _set_if(_env("CAD_BOM_SA_PWD", "CAD_BOM_DB_PASSWORD"), db, "sa_password")
    for env_name, key in (("CAD_BOM_DB_TRUSTED", "trusted_connection"),
                          ("CAD_BOM_DB_ENCRYPT", "encrypt"),
                          ("CAD_BOM_DB_TRUST_CERT", "trust_server_certificate")):
        v = _env(env_name)
        if v:
            db[key] = _truthy(v, bool(db.get(key)))

    lg = cfg.setdefault("logs", {})
    _set_if(_env("CAD_BOM_LOG_DIR"), lg, "dir")
    _v = _env("CAD_BOM_LOG_AUTO_CLEAN")
    if _v:
        lg["auto_clean"] = _truthy(_v, True)
    _v = _env("CAD_BOM_LOG_RETENTION_DAYS")
    if _v:
        try:
            lg["retention_days"] = max(1, int(_v))
        except ValueError:
            pass
    _v = _env("CAD_BOM_LOG_MAX_MB")
    if _v:
        try:
            lg["max_total_mb"] = max(1, int(_v))
        except ValueError:
            pass

    st = cfg.setdefault("storage", {})
    _set_if(_env("CAD_BOM_RESULT_ROOT"), st, "result_root")
    _set_if(_env("CAD_BOM_EXPORT_DIR"), st, "export_dir")
    _set_if(_env("CAD_BOM_CACHE_DIR"), st, "cache_dir")
    _set_if(_env("CAD_BOM_DOCS_DIR"), st, "docs_dir")
    _set_if(_env("CAD_BOM_UPLOAD_DIR"), st, "upload_dir")

    # 订单附图共享目录：路径 / 账号 / 密码 / 启用可被环境变量接管（生产不落盘凭据）
    ish = cfg.setdefault("image_share", {})
    _set_if(_env("CAD_BOM_IMAGE_SHARE_PATH"), ish, "path")
    _set_if(_env("CAD_BOM_IMAGE_SHARE_USER"), ish, "username")
    _set_if(_env("CAD_BOM_IMAGE_SHARE_PWD"), ish, "password")
    _v = _env("CAD_BOM_IMAGE_SHARE_ENABLED")
    if _v:
        ish["enabled"] = _truthy(_v, True)

    er = cfg.setdefault("erp", {})
    _set_if(_env("CAD_BOM_ERP_URL", "CAD_BOM_ERP_SOURCE_URL"), er, "source_connection")
    _set_if(_env("CAD_BOM_ERP_MATERIAL_SQL"), er, "material_sql")
    _set_if(_env("CAD_BOM_ERP_UNIT_SQL"), er, "unit_conversion_sql")
    _set_if(_env("CAD_BOM_ERP_ROUTING_MASTER_SQL"), er, "routing_master_sql")
    _set_if(_env("CAD_BOM_ERP_ROUTING_DETAIL_SQL"), er, "routing_detail_sql")
    _set_if(_env("CAD_BOM_ERP_DENSITY_SQL"), er, "material_density_sql")
    _set_if(_env("CAD_BOM_ERP_UNIT_ALIAS_SQL"), er, "unit_alias_sql")
    _set_if(_env("CAD_BOM_ERP_USER_SQL"), er, "user_sql")
    _set_if(_env("CAD_BOM_ERP_ROUTING_SQL"), er, "routing_sql")
    _set_if(_env("CAD_BOM_ERP_DRAWING_SQL"), er, "drawing_sql")

    # 数夫 sfapi 接口：地址/账号/密码可被环境变量整体接管（生产不落盘）
    ea = cfg.setdefault("erp_api", {})
    _set_if(_env("CAD_BOM_ERP_API_URL"), ea, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_USER"), ea, "username")
    _set_if(_env("CAD_BOM_ERP_API_PWD"), ea, "password")
    _set_if(_env("CAD_BOM_ERP_API_PATH"), ea, "path")

    # 物料库 sfapi 接口（同机不同表单/接口号）：环境变量独立接管
    em = cfg.setdefault("erp_api_material", {})
    _set_if(_env("CAD_BOM_ERP_API_MATERIAL_URL"), em, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_MATERIAL_USER"), em, "username")
    _set_if(_env("CAD_BOM_ERP_API_MATERIAL_PWD"), em, "password")
    _set_if(_env("CAD_BOM_ERP_API_MATERIAL_PATH"), em, "path")

    # 工序 sfapi 接口（同机不同表单/接口号）：环境变量独立接管
    ep = cfg.setdefault("erp_api_process", {})
    _set_if(_env("CAD_BOM_ERP_API_PROCESS_URL"), ep, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_PROCESS_USER"), ep, "username")
    _set_if(_env("CAD_BOM_ERP_API_PROCESS_PWD"), ep, "password")
    _set_if(_env("CAD_BOM_ERP_API_PROCESS_PATH"), ep, "path")

    # 产品类别库 sfapi 接口（同机不同表单/接口号）：环境变量独立接管
    # （base_url / 账号通常继承 erp_api，仅在需要独立地址/账号时才用环境变量覆盖）
    eg = cfg.setdefault("erp_api_goods_sort", {})
    _set_if(_env("CAD_BOM_ERP_API_GOODS_SORT_URL"), eg, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_SORT_USER"), eg, "username")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_SORT_PWD"), eg, "password")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_SORT_PATH"), eg, "path")

    # 单位库 sfapi 接口（同机不同表单/接口号）：环境变量独立接管
    eu = cfg.setdefault("erp_api_unit", {})
    _set_if(_env("CAD_BOM_ERP_API_UNIT_URL"), eu, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_UNIT_USER"), eu, "username")
    _set_if(_env("CAD_BOM_ERP_API_UNIT_PWD"), eu, "password")
    _set_if(_env("CAD_BOM_ERP_API_UNIT_PATH"), eu, "path")

    # 自动编号（取 ERP 新编码）action 接口：同机，通常只继承 erp_api 的地址/账号
    ea_ = cfg.setdefault("erp_api_autocode", {})
    _set_if(_env("CAD_BOM_ERP_API_AUTOCODE_URL"), ea_, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_AUTOCODE_USER"), ea_, "username")
    _set_if(_env("CAD_BOM_ERP_API_AUTOCODE_PWD"), ea_, "password")
    _set_if(_env("CAD_BOM_ERP_API_AUTOCODE_PATH"), ea_, "path")

    # 类别资料保存（新增 ERP 类别）action 接口：同机，通常只继承 erp_api 的地址/账号
    es_ = cfg.setdefault("erp_api_sort_save", {})
    _set_if(_env("CAD_BOM_ERP_API_SORT_SAVE_URL"), es_, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_SORT_SAVE_USER"), es_, "username")
    _set_if(_env("CAD_BOM_ERP_API_SORT_SAVE_PWD"), es_, "password")
    _set_if(_env("CAD_BOM_ERP_API_SORT_SAVE_PATH"), es_, "path")

    # 货品资料新增（产品 FGData_Inter / 部件 PtData_Inter）action 写接口
    egd = cfg.setdefault("erp_api_goods", {})
    _set_if(_env("CAD_BOM_ERP_API_GOODS_URL"), egd, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_USER"), egd, "username")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_PWD"), egd, "password")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_PATH"), egd, "path")

    # 货品资料拉取（POM006/WindowsOpenGoods）取数接口
    egi = cfg.setdefault("erp_api_goods_info", {})
    _set_if(_env("CAD_BOM_ERP_API_GOODS_INFO_URL"), egi, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_INFO_USER"), egi, "username")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_INFO_PWD"), egi, "password")
    _set_if(_env("CAD_BOM_ERP_API_GOODS_INFO_PATH"), egi, "path")

    # 标准 BOM / BOR 回写 action 接口
    ebo = cfg.setdefault("erp_api_bom", {})
    _set_if(_env("CAD_BOM_ERP_API_BOM_URL"), ebo, "base_url")
    _set_if(_env("CAD_BOM_ERP_API_BOM_USER"), ebo, "username")
    _set_if(_env("CAD_BOM_ERP_API_BOM_PWD"), ebo, "password")
    _set_if(_env("CAD_BOM_ERP_API_BOM_PATH"), ebo, "path")


def _set_if(value, target, key):
    """value 非空才写（空字符串视为「未配置」，不覆盖默认）。"""
    if value:
        target[key] = value


def _db_val(d, key, default):
    """取 db 配置项；**空串/空白视为未配置** → 回落到内置默认。"""
    v = d.get(key)
    if v is None or str(v).strip() == "":
        return default
    return v


# 驱动 fallback 优先级列表（从新到旧）
_ODBC_DRIVER_PREFER = [
    "ODBC Driver 18 for SQL Server",
    "ODBC Driver 17 for SQL Server",
    "ODBC Driver 13 for SQL Server",
    "ODBC Driver 11 for SQL Server",
    "SQL Server",  # 内置老驱动（MSDASQL 自带，兜底）
]


def _get_installed_odbc_drivers():
    """返回本机已安装的 ODBC 驱动名称列表（pyodbc.drivers()）。
    pyodbc 未安装时返回空列表（不让探测本身炸掉）。"""
    try:
        import pyodbc
        return list(pyodbc.drivers())
    except Exception:
        return []


_cached_driver_resolve = None   # 模块级缓存，避免每次拼连接串都扫一遍


def _resolve_odbc_driver(configured_driver):
    """把配置里的 driver 名字 → 系统里真实存在的驱动名。

    规则：
      1. 配置名（非空）在系统里存在 → 直接用（尊重用户显式选择）
      2. 配置名在系统里找不到 → 按 _ODBC_DRIVER_PREFER 顺序挑第一个存在的
      3. 系统里一个都没有 → 返回配置原值（让 pyodbc 报 IM002，方便排查）

    ★ 服务器上配置可能写 Driver 18 但只装了 17 —— 这时候自动切到 17，
      不用用户改 config，也不用改代码默认值。
    """
    global _cached_driver_resolve
    if _cached_driver_resolve is not None:
        return _cached_driver_resolve

    installed = _get_installed_odbc_drivers()
    installed_lower = {d.lower(): d for d in installed}

    cfg = (configured_driver or "").strip()
    if cfg and cfg.lower() in installed_lower:
        _cached_driver_resolve = installed_lower[cfg.lower()]
    else:
        # 配置指定的没装 → 走 fallback 链
        picked = None
        for cand in _ODBC_DRIVER_PREFER:
            if cand.lower() in installed_lower:
                picked = installed_lower[cand.lower()]
                break
        if picked is None:
            # 真的一个都没装 → 回配置原值，让 pyodbc 报 IM002
            picked = cfg or _ODBC_DRIVER_PREFER[0]
        if cfg and cfg.lower() != picked.lower():
            print(f"[提示] 配置的 ODBC 驱动 '{cfg}' 本机未安装 → 自动用 '{picked}'")
        _cached_driver_resolve = picked

    return _cached_driver_resolve


def _reset_driver_cache():
    """（测试/运行时切换驱动用）清缓存。"""
    global _cached_driver_resolve
    _cached_driver_resolve = None


# ============ 对外：数据库 ============
def db_settings_dict():
    """当前生效的数据库配置（已含环境变量覆盖）。"""
    return load_app_config().get("db", {})


def db_odbc_trusted():
    """连接串：当 trusted_connection=true 时走 Windows 集成登录，
    否则自动降级为带 UID/PWD 的 SQL 账号登录（与 db_odbc_sa 等价）。

    ★ 这个函数名字叫 trusted 是历史原因（改造前只有 Windows 集成登录一条路）。
    现在统一入口，调方不需要关心用的是哪种登录方式 —— 配 trusted_connection=true/false 即可。"""
    d = db_settings_dict()
    _driver = _resolve_odbc_driver(_db_val(d, "driver", DEFAULT_DB["driver"]))
    parts = [
        "DRIVER={%s};" % _driver,
        "SERVER=%s;" % _db_val(d, "server", DEFAULT_DB["server"]),
        "DATABASE=%s;" % _db_val(d, "database", DEFAULT_DB["database"]),
    ]
    if _truthy(d.get("trusted_connection"), True):
        # Windows 集成登录（本机首选）
        parts.append("Trusted_Connection=yes;")
    else:
        # SQL 账号登录（远程 DB）
        _env_name = d.get("sa_password_env") or "CAD_BOM_SA_PWD"
        _pwd = (_env(_env_name, "CAD_BOM_DB_PASSWORD")
                or str(d.get("sa_password") or "")).strip()
        if not _pwd:
            raise RuntimeError(
                "SQL Server 密码未配置：请设置环境变量 %s / CAD_BOM_DB_PASSWORD，"
                "或在 config_app.json 的 db.sa_password 中显式配置；"
                "如需 Windows 集成登录请将 db.trusted_connection 设为 true。" % _env_name
            )
        parts.append("UID=%s;PWD=%s;" % (d.get("sa_user", ""), _pwd))
    if d.get("encrypt", True):
        parts.append("Encrypt=yes;")
    if d.get("trust_server_certificate", True):
        parts.append("TrustServerCertificate=yes;")   # 本地自签证书，Driver18 默认加密必需
    if d.get("timeout"):
        parts.append("Connection Timeout=%d;" % int(d["timeout"]))
    return "".join(parts)


def db_odbc_sa():
    """SQL 账号登录连接串（备用）。密码优先级：
    环境变量(默认 CAD_BOM_SA_PWD) > 配置文件 sa_password。
    严禁内置默认口令；未配置时直接抛错，避免历史兜底口令被复用。
    生产环境请用 CAD_BOM_SA_PWD 环境变量 / config_app.json 显式配置，
    并轮换该账号口令（历史值已随源码/部署包扩散，不宜继续当真凭据）。"""
    d = db_settings_dict()
    _env_name = d.get("sa_password_env") or "CAD_BOM_SA_PWD"
    _pwd = (_env(_env_name, "CAD_BOM_DB_PASSWORD")
            or str(d.get("sa_password") or "")).strip()
    if not _pwd:
        raise RuntimeError(
            "SQL Server 密码未配置：请设置环境变量 %s / CAD_BOM_DB_PASSWORD，"
            "或在 config_app.json 的 db.sa_password 中显式配置。" % _env_name
        )
    _driver = _resolve_odbc_driver(_db_val(d, "driver", DEFAULT_DB["driver"]))
    parts = [
        "DRIVER={%s};" % _driver,
        "SERVER=%s;" % _db_val(d, "server", DEFAULT_DB["server"]),
        "DATABASE=%s;" % _db_val(d, "database", DEFAULT_DB["database"]),
    ]
    if _pwd:
        parts.append("UID=%s;PWD=%s;" % (d.get("sa_user", ""), _pwd))
    if d.get("encrypt", True):
        parts.append("Encrypt=yes;")
    if d.get("trust_server_certificate", True):
        parts.append("TrustServerCertificate=yes;")
    if d.get("timeout"):
        parts.append("Connection Timeout=%d;" % int(d["timeout"]))
    return "".join(parts)


def db_redacted_info():
    """给日志/界面看的连接信息（**密码脱敏**为 ********，防手滑泄露到日志或截图）。"""
    d = db_settings_dict()
    _env_name = d.get("sa_password_env") or "CAD_BOM_SA_PWD"
    _pwd = _env(_env_name, "CAD_BOM_DB_PASSWORD") or str(d.get("sa_password") or "")
    return {
        "driver": d.get("driver") or DEFAULT_DB["driver"],
        "server": d.get("server") or DEFAULT_DB["server"],
        "database": d.get("database") or DEFAULT_DB["database"],
        "auth": "Windows 集成登录" if _truthy(d.get("trusted_connection"), True)
                else ("SQL 账号: %s" % d.get("sa_user")),
        "password": "********" if _pwd else "(未设置)",
        # ★ 2026-11-30：页面要能改数据库，必须回传**可编辑原值**；
        #   旧接口只给 auth 文案，前端无法判断当前是 Windows 还是 SQL 账号。
        "trusted_connection": bool(_truthy(d.get("trusted_connection"), True)),
        "sa_user": str(d.get("sa_user") or ""),
        "encrypt": bool(_truthy(d.get("encrypt"), True)),
        "trust_server_certificate": bool(_truthy(d.get("trust_server_certificate"), True)),
        "timeout": int(d.get("timeout") or DEFAULT_DB["timeout"]),
        "login_timeout": int(d.get("login_timeout") or DEFAULT_DB["login_timeout"]),
    }


# ============ 对外：ERP 源 ============
def erp_settings_dict():
    """当前生效的 ERP 源配置（已含环境变量覆盖）。

    source_connection 为空 = 本地 FurnitureCADDB 即 ERP 主数据源。
    """
    return load_app_config().get("erp", {}) or {}


def erp_api_settings_dict():
    """当前生效的 sfapi 接口配置（已含环境变量覆盖）。

    base_url 为空 = 未启用接口源，用户同步回落到 erp.user_sql。
    """
    return load_app_config().get("erp_api", {}) or {}


def erp_api_material_settings_dict():
    """当前生效的 sfapi 物料库接口配置（已含环境变量覆盖）。

    base_url 为空 = 未启用接口源，物料同步回落到 erp.material_sql。
    """
    return load_app_config().get("erp_api_material", {}) or {}


def erp_api_process_settings_dict():
    """当前生效的 sfapi 工序接口配置（已含环境变量覆盖）。

    base_url 为空 = 未启用接口源，工序同步回落到 erp.routing_master_sql。
    """
    return load_app_config().get("erp_api_process", {}) or {}


def erp_api_routing_settings_dict():
    """当前生效的 sfapi 工艺路线明细（制程/工序）接口配置（已含环境变量覆盖）。

    base_url 为空 = 未配置；业务层 _api_cfg 会自动继承 erp_api 的
    base_url / 账号（同一台数夫服务），无需重复落盘凭证。
    """
    return load_app_config().get("erp_api_routing", {}) or {}


def erp_api_goods_sort_settings_dict():
    """当前生效的 sfapi 产品类别库接口配置（已含环境变量覆盖）。

    base_url 为空 = 未启用接口源；业务层 _api_cfg 会自动继承 erp_api 的
    base_url / 账号（同一台数夫服务），无需重复落盘凭证。
    """
    return load_app_config().get("erp_api_goods_sort", {}) or {}


def erp_api_bom_template_settings_dict():
    """当前生效的 sfapi BOM 模板接口配置（已含环境变量覆盖）。

    base_url 为空 = 未启用接口源；业务层 _api_cfg 会自动继承 erp_api 的
    base_url / 账号（同一台数夫服务），无需重复落盘凭证。
    """
    return load_app_config().get("erp_api_bom_template", {}) or {}


def erp_api_color_settings_dict():
    """当前生效的 sfapi 颜色库（COP011_FrmClr / COPM_ClrMst）接口配置。

    base_url 为空 = 未启用接口源；业务层 _api_cfg 会自动继承 erp_api 的
    base_url / 账号（同一台数夫服务），无需重复落盘凭证。
    """
    return load_app_config().get("erp_api_color", {}) or {}


def erp_api_unit_settings_dict():
    """当前生效的 sfapi 单位库接口配置（已含环境变量覆盖）。

    base_url 为空 = 未启用接口源；业务层 _api_cfg 会自动继承 erp_api 的
    base_url / 账号（同一台数夫服务），无需重复落盘凭证。
    """
    return load_app_config().get("erp_api_unit", {}) or {}


def erp_api_autocode_settings_dict():
    """当前生效的 sfapi 自动编号（GetAutoCodeValue）接口配置（已含环境变量覆盖）。

    base_url 为空 = 未配置；业务层 autocode_cfg() 会自动继承 erp_api 的
    base_url / 账号（同一台数夫服务），无需重复落盘凭证。
    """
    return load_app_config().get("erp_api_autocode", {}) or {}


def erp_api_sort_save_settings_dict():
    """当前生效的 sfapi 类别资料保存（SortData_Inter）接口配置（已含环境变量覆盖）。

    base_url 为空 = 未配置；业务层 sort_save_cfg() 会自动继承 erp_api 的
    base_url / 账号（同一台数夫服务），无需重复落盘凭证。
    """
    return load_app_config().get("erp_api_sort_save", {}) or {}


def erp_api_goods_settings_dict():
    """当前生效的 sfapi 货品资料新增（FGData_Inter / PtData_Inter）接口配置。

    2026-11-04（用户口径「ERP 配置要能维护对应按钮的 ip 和请求」）：「➕ 新增产品资料 /
    ➕ 新增部件资料」这两个按钮以前只能用 frontend/biz_erp_push.py 里硬编码的地址账号，
    界面改不动。现在 base_url 留空 = 仍回落到硬编码默认值（旧行为不变），填了则以配置为准。
    """
    return load_app_config().get("erp_api_goods", {}) or {}


def erp_api_goods_info_settings_dict():
    """当前生效的 sfapi 货品资料拉取（POM006/WindowsOpenGoods）接口配置。"""
    return load_app_config().get("erp_api_goods_info", {}) or {}


def erp_api_bom_settings_dict():
    """当前生效的 sfapi 标准 BOM / BOR 回写接口配置。"""
    return load_app_config().get("erp_api_bom", {}) or {}


def erp_api_user_settings_dict():
    """当前生效的 sfapi 用户同步（读）接口配置（ADM001 / ADM_USRMST）。

    ★ 2026-11-16（用户「那得加到配置文件，然后代码得读取配置文件」）：
      用户同步以前没有独立段、直接借用 erp_api 通用段（business_logic/biz_user.py
      的 _api_cfg() 收拢成 master_crud.api_cfg(None)），面板上那行配置因此永远是空的。
      现在独立成段，由 biz_user._api_cfg() 优先读取；本段关键字段留空时仍回退
      erp_api，旧部署行为不变。
    """
    return load_app_config().get("erp_api_user", {}) or {}


def erp_api_push_material_settings_dict():
    """当前生效的 sfapi 材料推送（写）配置：/sfapi/action + code=RmData_Inter。

    ★ 2026-11-16：材料推送以前固定用 erp_api_goods 段的地址+账号、业务码硬编码在
      frontend/biz_erp_push.py 的 SoonforERP.CODE_MATERIAL；独立成段后 path 与 code
      都可维护，留空仍回退 erp_api_goods / RmData_Inter。
    """
    return load_app_config().get("erp_api_push_material", {}) or {}


# ============ 对外：日志路径 ============
def _resolve(p):
    """相对路径按项目根解析为绝对路径；已是绝对路径则原样规范化。"""
    p = str(p or "").strip()
    if not p:
        return ""
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(ROOT, p))


def logs_dir(create=True):
    """日志根目录（默认 <项目根>/logs）。create=True 时确保目录存在。"""
    d = _resolve(load_app_config().get("logs", {}).get("dir") or DEFAULT_LOGS["dir"])
    if create:
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:                                          # noqa: BLE001
            pass
    return d


def log_path(key, create_dir=True):
    """按名称取日志文件绝对路径。key ∈ {web_backend, worker_mark, parse_traceback,
    server_lock, valuation_traceback}；未知 key 视为文件名直接拼到 logs_dir 下。"""
    files = load_app_config().get("logs", {}).get("files") or {}
    fn = files.get(str(key)) or (
        str(key) if str(key).endswith(".log") or str(key).endswith(".lock")
        else "%s.log" % key)
    d = logs_dir(create=create_dir)
    return os.path.join(d, fn) if d else os.path.normpath(os.path.join(ROOT, str(fn)))


# ============ 对外：存储路径 ============
def _storage(key, default=""):
    st = load_app_config().get("storage", {}) or {}
    v = st.get(key) or default
    return _resolve(v) if v else ""


def result_root():
    """解析结果根目录（每个 CAD 文件在其下派生「<文件名>解析结果/」）。

    优先级：config_app.json > 环境变量 CAD_BOM_RESULT_ROOT > 项目根/解析结果。
    任何情况下都返回一个确定的、可写的绝对路径 —— 绝不返回空串或 None。"""
    v = _storage("result_root")
    if v:
        return v
    # 没有配置 → 回落到项目根/解析结果（相对路径按 ROOT 解析）
    return os.path.normpath(os.path.join(ROOT, "解析结果"))


def export_dir():
    """导出目录（Excel / 三维模型等交付物）。未配置时回落项目根下的「导出/」。"""
    return _storage("export_dir") or os.path.normpath(os.path.join(ROOT, "导出"))


def cache_dir():
    """缓存根目录（AI读图缓存 / 图框快扫 / LibreDWG 盘缓存…可安全删除重建）。"""
    return _storage("cache_dir", DEFAULT_STORAGE["cache_dir"])


def docs_dir():
    """交付文档落盘目录（docs/文档生成.py 产出用户操作说明/设计文档等）。

    未单独配置时**跟随 result_root**（与解析结果放在同一工作目录，符合用户既有习惯）；
    两者都拿不到时才回落项目根下 docs/。"""
    v = _storage("docs_dir")
    if v:
        return v
    return result_root() or os.path.normpath(os.path.join(ROOT, "docs"))


def upload_dir():
    """上传原始图纸落盘目录。

    优先级：config_app.json 的 storage.upload_dir > 环境变量 CAD_BOM_UPLOAD_DIR >
    result_root 下的 uploads 子目录（与解析产物同盘同工作区，持久可追溯）。

    ★ 2026-11-13：旧实现写死系统 Temp（tempfile.gettempdir()/cad_bom_uploads），
      磁盘清理/临时文件清理/重启后原始图纸会被清空；且漏接配置口径。现与
      result_root/export_dir 同一套配置读取。绝不落系统临时目录。"""
    v = _storage("upload_dir")
    if v:
        return v
    return os.path.join(result_root(), "uploads")


def image_share_settings_dict():
    """当前生效的订单附图共享目录配置（已含环境变量覆盖）。

    path 为空 = 未配置共享目录，转发动作跳过；enabled=0 同样跳过。"""
    return load_app_config().get("image_share", {}) or {}


def ensure_dir(path):
    """确保目录存在（失败静默 —— 目录建不出来不该让解析流程崩掉）。"""
    try:
        if path:
            os.makedirs(path, exist_ok=True)
    except Exception:                                              # noqa: BLE001
        pass
    return path


# ============ 对外：界面写配置（2026-11-04）============
# 口径（用户原话「ERP配置放维护组，这里还得能维护对应按钮的 ip 和请求」）：
#   只允许改 **接口连接类** 的字段，且只限下面这些段；库/日志/存储路径一概不开放，
#   避免把服务连到错库或写错目录。
WRITABLE_SECTIONS = (
    "erp_api", "erp_api_material", "erp_api_process", "erp_api_goods_sort",
    "erp_api_unit", "erp_api_autocode", "erp_api_sort_save",
    "erp_api_goods", "erp_api_goods_info", "erp_api_bom",
    # ★ 2026-11-16 补齐：面板上早就有这几行，但段名不在白名单 →
    #   「制程同步（读）」「用户同步（读）」「材料推送（写）」在界面上改了会被静默忽略。
    "erp_api_routing", "erp_api_user", "erp_api_push_material",
    "erp_api_bom_template",
    # ★ 2026-11-25：颜色库（COP011_FrmClr / COPM_ClrMst）—— ERP 配置面板新增一行
    "erp_api_color",
    # 订单附图共享目录（存储域，非 ERP 接口）
    "image_share",
)
WRITABLE_KEYS = (
    "base_url", "path", "bor_path", "form_code", "inter_code", "return_fields",
    "oth_where", "order", "username", "password", "timeout", "retries",
    "page_size", "code_product", "code_part", "code",
    "workers", "enabled",
)
_INT_KEYS = ("timeout", "retries", "page_size", "workers")
_BOOL_KEYS = ("enabled",)
_PWD_PLACEHOLDERS = {"", "********"}          # 界面上「没动密码」的两种回传值


def _route_raw_for(section: str) -> dict[str, Any]:
    """按段定位落盘文件，并读回其当前内容。

    写回一律进拆分后的域文件；若该段现存配置只在旧 config_app.json 里（老部署），
    先把旧文件整份并入新文件（含其它段），再在新文件上改 —— 完成首次「迁移式落盘」，
    旧单文件不再被回写（仅留作兼容读取回退）。
    """
    new_path = config_path_for(section)
    raw = _read_file(new_path)
    legacy_path = app_config_path()
    # 单文件口径（旧部署/测试覆盖）：raw 就是该文件本身，不再并入；
    # 拆分口径：首次迁移把旧单文件整份并入域文件，保留其它段。
    if os.path.normpath(new_path) != os.path.normpath(legacy_path):
        legacy = _read_file(legacy_path)
        if isinstance(legacy, dict):
            # 与 load_app_config 同口径：拆分域文件覆盖旧单文件。
            # 若反过来（legacy 覆盖 raw），保存日志/存储时会把旧 config_app.json
            # 里的相对默认路径写回，覆盖用户已改好的绝对目录。
            raw = _merge(legacy, raw)
    return raw


def _write_pending_files(pending: dict[str, dict]) -> None:
    """把 {绝对路径: 完整 JSON} 原子写盘（首次写留 .bak，失败清 .tmp）。"""
    for path, raw in (pending or {}).items():
        backup = path + ".bak"
        tmp = path + ".tmp"
        try:
            if os.path.isfile(path) and not os.path.isfile(backup):
                with open(path, "rb") as src, open(backup, "wb") as dst:
                    dst.write(src.read())         # 第一次在线改之前留一份原始配置
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)                 # 原子替换：写一半断电也不会留半截配置
        except Exception as e:                                        # noqa: BLE001
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise RuntimeError("写 %s 失败：%s: %s"
                               % (os.path.basename(path), type(e).__name__, e))


def save_config_patch(patch):
    """把界面上改的接口配置按域写回对应拆分配置文件（原子写 + 首次写留 .bak）。

    patch 形如 {"erp_api": {"base_url": "http://...", "password": ""}, ...}：
      · 段名/键名不在白名单 → **忽略**（不报错、不写入），保证以后加段不会误伤；
      · password 传空串或 ******** → 视为「没改」，保留原值（界面不回显密码）；
      · 只动 patch 里出现的键，其余键（含 `_说明`）原样保留；
      · 段按域路由：erp_api_* 段 → config_erp.json。
    返回 {"ok": True, "files": {段: 路径}, "written": {段: [键...]}}；读写失败抛 RuntimeError。
    """
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 dict（{段: {键: 值}}）")

    # 先按目标文件归集各段改动，避免同一份文件被重复读写
    pending: dict[str, dict[str, dict]] = {}
    written: dict[str, list[str]] = {}
    target_files: dict[str, str] = {}
    for sec, kv in patch.items():
        sec = str(sec or "").strip()
        if sec not in WRITABLE_SECTIONS:
            continue
        if not isinstance(kv, dict):
            continue
        path = config_path_for(sec)
        if path not in pending:
            # 读回落盘文件整份内容（含其它段），写回时原样保留
            pending[path] = copy.deepcopy(_route_raw_for(sec))
        raw = pending[path]
        cur = raw.get(sec)
        if not isinstance(cur, dict):
            cur = {}
            raw[sec] = cur
        hit = []
        for k, v in kv.items():
            k = str(k or "").strip()
            if k not in WRITABLE_KEYS:
                continue
            if k == "password" and str(v if v is not None else "").strip() in _PWD_PLACEHOLDERS:
                continue                      # 密码留空（含纯空格）= 不改
            if k in _INT_KEYS:
                try:
                    v = int(str(v).strip())
                except (TypeError, ValueError):
                    continue
                if v < 0:
                    continue
            elif k in _BOOL_KEYS:
                # enabled 用真布尔落盘，读侧 api_section_enabled 兼容 "0"/"false"
                v = 1 if _truthy(v, True) else 0
            else:
                v = str(v if v is not None else "").strip()
            cur[k] = v
            hit.append(k)
        if hit:
            written[sec] = hit
            target_files[sec] = path

    if not written:
        return {"ok": True, "files": {}, "written": {}, "changed": False}

    _write_pending_files(pending)
    # 读路径每次 load_app_config() 都重读文件 → 这里不需要清缓存，改完立即生效
    return {"ok": True, "files": target_files, "written": written, "changed": True}


_APP_WRITABLE = {
    "db": ("driver", "server", "database", "trusted_connection", "sa_user",
           "sa_password", "encrypt", "trust_server_certificate", "timeout",
           "login_timeout"),
    "logs": ("dir", "auto_clean", "retention_days", "max_total_mb"),
    "storage": ("result_root", "export_dir", "cache_dir", "docs_dir", "upload_dir"),
}
_APP_BOOL_KEYS = ("trusted_connection", "encrypt", "trust_server_certificate", "auto_clean")
_APP_INT_KEYS = ("timeout", "login_timeout", "retention_days", "max_total_mb")


def save_app_config(patch):
    """保存页面「数据库 / 存储 / 日志」卡片（app-config）的修改。

    与 ERP 配置分开：`save_config_patch` 的白名单刻意不含 db/storage，避免误改库；
    本函数是**用户明确要求开放页面修改**后才提供的专用入口，仍只认
    上面 `_APP_WRITABLE` 里的键。密码留空/******** = 不改；目录留空 = 回落默认。
    """
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 {db/logs/storage: {键: 值}} 形式的对象")
    pending: dict[str, dict] = {}
    written: dict[str, list[str]] = {}
    target_files: dict[str, str] = {}
    for sec, kv in patch.items():
        sec = str(sec or "").strip()
        if sec not in _APP_WRITABLE or not isinstance(kv, dict):
            continue
        path = config_path_for(sec)
        if path not in pending:
            pending[path] = copy.deepcopy(_route_raw_for(sec))
        raw = pending[path]
        cur = raw.get(sec)
        if not isinstance(cur, dict):
            cur = {}
            raw[sec] = cur
        hit = []
        for k, v in kv.items():
            k = str(k or "").strip()
            if k not in _APP_WRITABLE[sec]:
                continue
            if k == "sa_password" and str(v if v is not None else "").strip() in _PWD_PLACEHOLDERS:
                continue
            if k in _APP_BOOL_KEYS:
                v = bool(_truthy(v, True))
            elif k in _APP_INT_KEYS:
                try:
                    v = int(str(v).strip())
                except (TypeError, ValueError):
                    continue
                if v <= 0:
                    continue
            else:
                v = str(v if v is not None else "").strip()
                # 库名/服务器/驱动为空会把服务连到错误实例 → 不写空值，保留原值
                if k in ("driver", "server", "database") and not v:
                    continue
            cur[k] = v
            hit.append(k)
        if hit:
            written[sec] = hit
            target_files[sec] = path
    if not written:
        return {"ok": True, "files": {}, "written": {}, "changed": False}
    _write_pending_files(pending)
    return {"ok": True, "files": target_files, "written": written, "changed": True}


def describe():
    """当前配置的完整快照（**密码已脱敏**）—— 界面「查看当前配置」/ 排障打印用。"""
    split_files = {fname: os.path.isfile(os.path.join(ROOT, fname))
                   for fname in _DOMAIN_EXAMPLE}
    legacy_exists = os.path.isfile(app_config_path())
    _lg = load_app_config().get("logs", {})
    return {
        "config_file": app_config_path(),                 # 兼容字段：旧单文件路径
        "config_file_exists": legacy_exists,
        "config_files": split_files,                      # 拆分后三份域文件及存在性
        "legacy_config_exists": legacy_exists,
        "db": db_redacted_info(),
        "logs_dir": logs_dir(create=False),
        "logs": {
            "dir": logs_dir(create=False),
            "auto_clean": bool(_lg.get("auto_clean", True)),
            "retention_days": int(_lg.get("retention_days", 14) or 14),
            "max_total_mb": int(_lg.get("max_total_mb", 100) or 100),
        },
        "log_files": {k: log_path(k, create_dir=False)
                      for k in (load_app_config().get("logs", {}).get("files") or {})},
        "storage": {
            "result_root": result_root(),
            "export_dir": export_dir(),
            "cache_dir": cache_dir(),
            "docs_dir": docs_dir(),
            "upload_dir": upload_dir(),
        },
        "erp": {
            "source_connection": ("本地库（FurnitureCADDB）"
                                  if not erp_settings_dict().get("source_connection")
                                  else "外部 ERP 库（已配置，只读）"),
        },
        "erp_api": {
            "base_url": erp_api_settings_dict().get("base_url") or "(未配置，用户同步走 SQL)",
            "form_code": erp_api_settings_dict().get("form_code"),
            "inter_code": erp_api_settings_dict().get("inter_code"),
            "username": erp_api_settings_dict().get("username"),
            "password": "********" if (erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_material": {
            "base_url": erp_api_material_settings_dict().get("base_url") or "(未配置，物料同步走 SQL)",
            "form_code": erp_api_material_settings_dict().get("form_code"),
            "inter_code": erp_api_material_settings_dict().get("inter_code"),
            "username": erp_api_material_settings_dict().get("username"),
            "password": "********" if (erp_api_material_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_MATERIAL_PWD")) else "(未设置)",
        },
        "erp_api_process": {
            "base_url": erp_api_process_settings_dict().get("base_url") or "(未配置，工序同步走 SQL)",
            "form_code": erp_api_process_settings_dict().get("form_code"),
            "inter_code": erp_api_process_settings_dict().get("inter_code"),
            "username": erp_api_process_settings_dict().get("username"),
            "password": "********" if (erp_api_process_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_PROCESS_PWD")) else "(未设置)",
        },
        "erp_api_goods_sort": {
            "base_url": erp_api_goods_sort_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "form_code": erp_api_goods_sort_settings_dict().get("form_code"),
            "inter_code": erp_api_goods_sort_settings_dict().get("inter_code"),
            "username": erp_api_goods_sort_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_goods_sort_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_GOODS_SORT_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_bom_template": {
            "base_url": erp_api_bom_template_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "form_code": erp_api_bom_template_settings_dict().get("form_code"),
            "inter_code": erp_api_bom_template_settings_dict().get("inter_code"),
            "username": erp_api_bom_template_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_bom_template_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_BOM_TEMPLATE_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_color": {
            "base_url": erp_api_color_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "form_code": erp_api_color_settings_dict().get("form_code"),
            "inter_code": erp_api_color_settings_dict().get("inter_code"),
            "username": erp_api_color_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_color_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_COLOR_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_autocode": {
            "base_url": erp_api_autocode_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "path": erp_api_autocode_settings_dict().get("path"),
            "username": erp_api_autocode_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_autocode_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_AUTOCODE_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_sort_save": {
            "base_url": erp_api_sort_save_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "path": erp_api_sort_save_settings_dict().get("path"),
            "username": erp_api_sort_save_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_sort_save_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_SORT_SAVE_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_goods": {
            "base_url": erp_api_goods_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "path": erp_api_goods_settings_dict().get("path"),
            "code_product": erp_api_goods_settings_dict().get("code_product"),
            "code_part": erp_api_goods_settings_dict().get("code_part"),
            "username": erp_api_goods_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_goods_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_GOODS_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_goods_info": {
            "base_url": erp_api_goods_info_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "path": erp_api_goods_info_settings_dict().get("path"),
            "form_code": erp_api_goods_info_settings_dict().get("form_code"),
            "inter_code": erp_api_goods_info_settings_dict().get("inter_code"),
            "username": erp_api_goods_info_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_goods_info_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_GOODS_INFO_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
        "erp_api_bom": {
            "base_url": erp_api_bom_settings_dict().get("base_url")
                        or erp_api_settings_dict().get("base_url")
                        or "(未配置，继承 erp_api)",
            "path": erp_api_bom_settings_dict().get("path"),
            "bor_path": erp_api_bom_settings_dict().get("bor_path"),
            "username": erp_api_bom_settings_dict().get("username")
                        or erp_api_settings_dict().get("username") or "(继承 erp_api)",
            "password": "********" if (erp_api_bom_settings_dict().get("password")
                                       or erp_api_settings_dict().get("password")
                                       or _env("CAD_BOM_ERP_API_BOM_PWD")
                                       or _env("CAD_BOM_ERP_API_PWD")) else "(未设置)",
        },
    }


__all__ = [
    "ROOT", "APP_CONFIG_FILENAME", "DEFAULT_DB", "DEFAULT_LOGS", "DEFAULT_STORAGE",
    "DEFAULT_ERP", "DEFAULT_ERP_API", "app_config_path", "config_path_for",
    "load_app_config", "describe",
    "save_config_patch", "save_app_config", "WRITABLE_SECTIONS", "WRITABLE_KEYS",
    "api_section_enabled",
    "db_settings_dict", "db_odbc_trusted", "db_odbc_sa", "db_redacted_info",
    "erp_settings_dict", "erp_api_settings_dict", "erp_api_material_settings_dict",
    "erp_api_process_settings_dict", "erp_api_goods_sort_settings_dict",
    "erp_api_bom_template_settings_dict",
    "erp_api_color_settings_dict",
    "erp_api_autocode_settings_dict", "erp_api_sort_save_settings_dict",
    "erp_api_unit_settings_dict",
    "erp_api_goods_settings_dict", "erp_api_goods_info_settings_dict",
    "erp_api_bom_settings_dict",
    "logs_dir", "log_path",
    "result_root", "export_dir", "cache_dir", "docs_dir", "upload_dir", "ensure_dir",
    "image_share_settings_dict",
]

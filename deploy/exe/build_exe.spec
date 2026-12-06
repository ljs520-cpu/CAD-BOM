# -*- coding: utf-8 -*-
"""PyInstaller spec —— 把 CAD→BOM Web 服务打包成「单目录」exe。

用法（在 项目根 执行）：
    .venv/Scripts/pyinstaller.exe deploy/exe/build_exe.spec --noconfirm

产物：
    dist/CAD_BOM_Server/CAD_BOM_Server.exe   （单目录，含 3D 重建分支）

为什么能直接冻结本项目
----------------------
项目大量用 `importlib.util.spec_from_file_location(..., os.path.join(HERE,"backend",...))`
在运行时按**磁盘路径**加载模块，并用 `os.path.dirname(os.path.abspath(__file__))`
反推项目根（HERE / _ROOT / ROOT）。

PyInstaller 单目录模式下：
  · 冻结模块的 `__file__` = `<exe目录>/<包>/<模块>.py`（虚拟路径）；
  · 故 `web_api.__file__` = `<dist>/CAD_BOM_Server/backend/web_api.py`，
    `dirname` 两次 → `<dist>/CAD_BOM_Server` = 项目根，与原开发布局完全一致；
  · 因此我们再把这些源目录整体 `--add-data` 复制进单目录，磁盘文件与虚拟路径**重合**，
    `spec_from_file_location` 与所有静态资源（web/ docs/ templates/ config/ libredwg/
    schema.sql）全部命中。

关键点
------
  · libredwg：find_libredwg() 在项目根 glob `libredwg-*`，故放单目录根；
  · 配置：数据库连接段永不进包；`config_app.json` 只保留日志/产物目录，
    config_overlay.json` 只保留 VLM 地址/模型（api_key 置空），其余配置模板为
    `*.example.json`（server/账号/密码留空）；
  · 3D 分支：web_api 静态 `from frontend import biz_3d_reconstruct`，自动随依赖打包进来。
"""
import json
import glob
import os
import shutil
from PyInstaller.utils.hooks import (collect_submodules, collect_all,
                                     collect_data_files, collect_dynamic_libs,
                                     copy_metadata)

# PyInstaller 执行 spec 时注入 SPECPATH（= 本 spec 所在目录 deploy/exe）。
# 项目根 = SPECPATH 上两级。
ROOT = os.path.dirname(os.path.dirname(SPECPATH))        # 项目根

# ---------------- 运行配置脱敏：数据库连接/凭据绝不进包 ----------------
# 2026-11-29 用户口径：包内不带数据库信息；但 config_app 的日志/产物目录、
# config_overlay 的 VLM 地址与模型仍要保留，保证现场行为与当前版本一致。
_RELEASE_CFG_DIR = os.path.join(SPECPATH, ".release_config")
os.makedirs(_RELEASE_CFG_DIR, exist_ok=True)
_SECRET_KEYS = {"api_key", "password", "passwd", "secret", "token",
                "access_key", "secret_key", "sa_password"}


def _scrub_secrets(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS and isinstance(item, str) and item.strip():
                out[key] = ""
            else:
                out[key] = _scrub_secrets(item)
        return out
    if isinstance(value, list):
        return [_scrub_secrets(item) for item in value]
    return value


def _stage_sanitized_config(filename):
    src = os.path.join(SPECPATH, "data", filename)
    if not os.path.isfile(src):
        return None
    with open(src, "r", encoding="utf-8") as f:
        data = json.load(f)
    if filename == "config_app.json":
        # 数据库连接段整段剔除；日志/产物目录原样保留。
        data.pop("db", None)
        data["_说明"] = ("部署级配置（exe 便携版）。数据库连接不随包发布，"
                        "首次启动由 config_db.example.json 生成 config_db.json；"
                        "result_root/导出/缓存/logs 仍按本文件执行。")
    elif filename == "config_db.example.json":
        # 模板也只留空位：不把开发机的实例名/账号带出去。
        _db = data.setdefault("db", {})
        _db["server"] = ""
        _db["sa_user"] = ""
        _db["sa_password"] = ""
    data = _scrub_secrets(data)
    dst = os.path.join(_RELEASE_CFG_DIR, filename)
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return dst


_SANITIZED_CONFIGS = []
for _name in ("config_app.json", "config_overlay.json", "config_db.example.json"):
    _path = _stage_sanitized_config(_name)
    if _path:
        _SANITIZED_CONFIGS.append((_path, "."))

# ★ 2026-11-30（打包审计）：config/ 里 bom_rules.json 是“现场运行规则”，
#   不能随全量包覆盖服务器上人工改过的规则。只发只读配置 + 出厂默认种子，
#   首装时 load_rules() 发现 bom_rules.json 缺失会自动从 default 落盘；
#   老服务器升级则保留自己的 bom_rules.json 不被冲掉。
_RELEASE_CONFIG_TREE = os.path.join(_RELEASE_CFG_DIR, "config")
if os.path.isdir(_RELEASE_CONFIG_TREE):
    shutil.rmtree(_RELEASE_CONFIG_TREE, ignore_errors=True)
shutil.copytree(
    os.path.join(ROOT, "config"), _RELEASE_CONFIG_TREE,
    ignore=shutil.ignore_patterns(
        "bom_rules.json",
        "bom_rules.type_match_legacy.json",
        "bom_rules.type_match_legacy.default.json",
    ),
)

# ---------------- 数据文件：源目录整包复制（磁盘路径加载靠它们） ----------------
datas = [
    (os.path.join(ROOT, "backend"), "backend"),
    (os.path.join(ROOT, "business_logic"), "business_logic"),
    (os.path.join(ROOT, "common"), "common"),
    (os.path.join(ROOT, "frontend"), "frontend"),
    (os.path.join(ROOT, "docs"), "docs"),
    (os.path.join(ROOT, "web"), "web"),
    (os.path.join(ROOT, "skills"), "skills"),   # 技能系统（SKILL.md/prompt.md）
    # ★ 2026-11-23 补：Jinja2 页面模板（web_api.py 的 _TEMPLATE_DIR 指向 HERE/templates，
    #   上一版漏带，/bom-tree、/goods-sort 两个表页在现场会 500）。
    (os.path.join(ROOT, "templates"), "templates"),
    # ★ 2026-11-23 补：业务规则 / 制程映射 / VLM profile 等只读配置。
    #   这三份不含任何凭据（已逐文件扫描 password/api_key/secret/token，均无命中），
    #   与数据库连接配置是两回事，必须随包带上，否则规则链回落到代码内置默认值。
    # ★ 2026-11-30：只发只读配置与出厂默认规则；运行规则 config/bom_rules.json
    #   不进包，避免升级覆盖现场人工配置（load_rules 缺失时自动从 default 落盘）。
    (_RELEASE_CONFIG_TREE, "config"),
    (os.path.join(ROOT, "libredwg-0.14.8599-win64"), "libredwg-0.14.8599-win64"),
    # ★ 2026-11-30 补：OpenCADStudio 是 3DSOLID 三维量测/出图的实际外部程序，
    #   `backend/cad_solid3d.py` 按 `<exe>/_tools/OpenCADStudio/extracted/...` 查找。
    #   上一版漏带 → 现场 `available()` 返回 False，三维链路静默退回二维解析。
    (os.path.join(ROOT, "_tools", "OpenCADStudio"), "_tools/OpenCADStudio"),
    # ★ 2026-11-30 补：内置 Redis（Windows 端口）。backend/web_api.py 的
    #   _ensure_local_redis() 只认 <exe>/redis/app/redis-server.exe；上一版没带
    #   redis 目录 → 现场启动时静默回落进程内缓存，重启即丢缓存/任务状态。
    (os.path.join(ROOT, "redis", "app"), "redis/app"),
    (os.path.join(ROOT, "redis", "redis.conf"), "redis"),
    # 版本号文件（common/version.py 按磁盘路径读取；漏带会显示 unknown）
    (os.path.join(ROOT, "VERSION"), "."),
    # ★ 单文件 add-data 的第二项必须是「目标目录」而不是文件名：
    #   写 "schema.sql" 会生成 schema.sql/schema.sql 双层目录，配置/DDL 就读不到（实测踩过）。
    (os.path.join(ROOT, "schema.sql"), "."),
    # ROOT_FILES：磁盘加载 + 启动脚本（PyInstaller 把它们当入口冻结，不自动复制到 dist 根）
    (os.path.join(ROOT, "web_gui.py"), "."),
    (os.path.join(ROOT, "run_server.py"), "."),
    (os.path.join(ROOT, "start_server.bat"), "."),
    # 人工锚定表只带示例模板；真实 cad_anchors.json 是现场图纸锚点，不打包。
    (os.path.join(ROOT, "cad_anchors.example.json"), "."),
    # ★ 2026-11-19（用户口径「配置文件不应该打出去」）：
    #   包里只放 **.example 模板**，绝不打包 config_db.json / config_storage.json /
    #   config_erp.json / config_overlay.json —— 全量覆盖解压时不会把服务器上已经
    #   配好的数据库连接、ERP 账号、VLM api_key 冲掉。
    # ★ 2026-11-23：部署配置按域拆三份（db / storage / erp），首次启动由
    #   ensure_deploy_config() 从对应 *.example.json 各生成一份。
    (os.path.join(SPECPATH, "data", "config_storage.example.json"), "."),
    (os.path.join(SPECPATH, "data", "config_erp.example.json"), "."),
    (os.path.join(SPECPATH, "data", "config_overlay.example.json"), "."),
    # 部署说明随包发布，内容以本文件为准（避免每次手工拷旧说明）
    (os.path.join(SPECPATH, "data", "服务器部署说明.txt"), "."),
    # ★ 2026-11-19：服务器专用启动脚本（GBK）。根目录 start_server.bat 是开发机
    #   venv 版（写死本机 .venv 路径），服务器上跑不起来，不能当部署入口。
    (os.path.join(SPECPATH, "data", "启动服务.bat"), "."),
    # 部署 SQL 属数据库侧资料，不随 exe；根 schema.sql 仍保留（代码初始化需要）。
    (os.path.join(ROOT, "deploy", "README.md"), "deploy"),
    (os.path.join(ROOT, "deploy", "requirements-deploy.txt"), "deploy"),
    # ★ 2026-11-30 补：部署资料是服务器首装必需，上一版只带了 README/requirements，
    #   导致文档里的 deploy\config 模板、deploy\sql 建表脚本、deploy\tools 自检脚本全部缺失。
    (os.path.join(ROOT, "deploy", "config"), "deploy/config"),
    (os.path.join(ROOT, "deploy", "sql"), "deploy/sql"),
    (os.path.join(ROOT, "deploy", "tools"), "deploy/tools"),
] + _SANITIZED_CONFIGS

binaries = []
hiddenimports = []

# ---------------- 项目自有包：全部收进冻结包（含中文子模块） ----------------
for _pkg in ("backend", "business_logic", "common", "frontend", "docs"):
    hiddenimports += collect_submodules(_pkg)

# ---------------- 第三方科学/AI 栈：整包收集（含 .pyd/.dll/数据） ----------------
for _m in ("numpy", "cv2", "trimesh", "shapely", "ezdxf", "cadrender", "PIL", "scipy", "redis",
           "pandas", "msgpack", "curl_cffi", "playwright"):
    try:
        _b, _d, _h = collect_all(_m)
        binaries += _b
        datas += _d
        hiddenimports += _h
    except Exception:  # noqa: BLE001
        pass

# ★ 2026-11-29：知识库（DINOv2/FAISS）属于现场数据，不随包；代码/配置仍完整。
#   （用户口径：不要漏的是代码和配置文件，不是数据库/知识库数据。）

# OCR（矢量 PDF 无文字层时读标注尺寸用，backend/pdf_vector_facts.py 里惰性导入）。
#   必须 collect_all：onnxruntime 要带 .dll，rapidocr 要带模型 .onnx + 默认 .yaml。
#   只做 hiddenimports 的话 exe 里 import 得到、跑到推理才炸，比不带还难查。
#   漏掉不会让整个服务起不来 —— pdf_vector_facts 抛 PdfFactsUnavailable，
#   调用方自动回退整页 VLM（慢且规格靠运气），所以这是个「静默降级」项，只能靠冒烟确认。
#   pyclipper 是 RapidOCR 的**间接依赖**（clipper 库的 Python 绑定），collect_all("rapidocr_onnxruntime")
#   不自动带上它，漏了 RapidOCR 会在 import 阶段就报 ModuleNotFoundError。必须显式补。
for _m in ("onnxruntime", "rapidocr_onnxruntime", "pyclipper"):
    try:
        _b, _d, _h = collect_all(_m)
        binaries += _b
        datas += _d
        hiddenimports += _h
    except Exception:  # noqa: BLE001
        pass

# ---------------- 2026-11-23 补齐：上一版漏收、源码实际 import 的栈 ----------------
# 这些是 PyInstaller 静态分析抓不到的模块级/函数内惰性导入；上一版 dist 实测缺失，
# 会导致对应链路在现场静默降级或直接 500。逐一对应源码 import：
#   jinja2       backend/web_api.py（_tpl_env 模板渲染）
#   starlette    backend/web_api.py（Response 等响应封装；FastAPI 的底层）
#   multipart / python_multipart  FastAPI 文件上传表单解析
#   requests     backend/erp_auto_pull.py（ERP 自动拉取本地回环调用）
#   networkx     trimesh 拓扑/遍历的间接依赖（trimesh 内部懒导入）
#   openpyxl     business_logic 多张 Excel 导入/导出
#   pymupdf      PDF 事实抽取（fitz 兼容名）
#   pyodbc       SQL Server 直连（.pyd 绑定，必须带二进制）
#   fontTools    backend/engine_bom.py 中文字体度量
#   matplotlib   框架渲染 / 3D 配图（collect_all 带字体与后端数据）
#   lxml / mapbox_earcut / ezdxf 子依赖，随整包补齐
for _m in ("jinja2", "starlette", "multipart", "python_multipart", "requests",
           "httpx", "networkx", "openpyxl", "pymupdf", "pyodbc", "fontTools",
           "matplotlib", "lxml", "mapbox_earcut"):
    try:
        _b, _d, _h = collect_all(_m)
        binaries += _b
        datas += _d
        hiddenimports += _h
    except Exception:  # noqa: BLE001
        pass

# ★ 2026-12-01：Word 标准文档导出（backend/standard_doc.py）在函数内
#   `import pythoncom / win32com.client`，PyInstaller 的静态分析不保证
#   把 pywin32 的 .pyd/子模块收全；上一版依赖清单也没有 pywin32。
#   现场点「导出标准文档」会报 ModuleNotFoundError。这里显式整包收，
#   并补上 COM 初始化需要的 pythoncom。
for _m in ("win32com", "pythoncom"):
    try:
        _b, _d, _h = collect_all(_m)
        binaries += _b
        datas += _d
        hiddenimports += _h
    except Exception:  # noqa: BLE001
        pass
hiddenimports += ["pythoncom", "win32com", "win32com.client"]

# ★ 2026-11-30：3D B-Rep 的 CadQuery runner 是写在临时 .py 字符串里的，
#   PyInstaller 静态分析看不到 `import cadquery/OCP`；上一版 dist 里没有这两个包，
#   现场走到 B-Rep 校验才报 ModuleNotFoundError，然后静默退回轻量几何。
#   OCP 是一个 90MB 的 OCP.pyd + 薄包装 .py，不能 collect_all("OCP")（会把
#   全部子模块当 hiddenimports，额外拖进 PySide6/torch 等无关栈）。
hiddenimports += ["cadquery", "OCP"]
try:
    _b, _d, _h = collect_all("cadquery")
    binaries += _b
    datas += _d
    hiddenimports += _h
    datas += collect_data_files("cadquery", include_py_files=True)
    datas += copy_metadata("cadquery")
    binaries += collect_dynamic_libs("OCP")
    datas += collect_data_files("OCP", include_py_files=True)
    datas += copy_metadata("vtk")
except Exception:  # noqa: BLE001
    pass

# cadquery 的纯 Python 依赖（PyInstaller 只收 cadquery 自身时会漏）：
#   runtype / multimethod 在 cadquery/__init__ 的 utils/sketch 链上；
#   nlopt 在 occ_impl.sketch_solver；
#   typing_extensions 在 occ_impl.shape_protocols；
#   pyparsing 在选择器语法。
for _m in ("runtype", "multimethod", "nlopt", "pyparsing", "typing_extensions"):
    try:
        _b, _d, _h = collect_all(_m)
        binaries += _b
        datas += _d
        hiddenimports += _h
    except Exception:  # noqa: BLE001
        pass
hiddenimports += ["typing_extensions", "runtype", "multimethod", "nlopt", "pyparsing"]
try:
    import typing_extensions as _te
    if os.path.isfile(_te.__file__):
        datas.append((_te.__file__, "."))
except Exception:  # noqa: BLE001
    pass

# `OCP.IVtkOCC` 先 `import vtk` 再导入 OCP 的 IVtk 绑定；只带 vtkmodules
# 不带顶层 vtk.py 时，CadQuery 会在 `from OCP.IVtkOCC import ...` 处抛
# ImportError（现场表现为 3D 直接回退）。vtk.py 是 7KB 的转发壳。
try:
    import vtk as _vtk
    if os.path.isfile(_vtk.__file__):
        datas.append((_vtk.__file__, "."))
except Exception:  # noqa: BLE001
    pass

# CadQuery 的 assembly.solver 在 import 阶段就 import casadi；casadi 带 _casadi.pyd
# 和同目录 DLL，只收 .py 会在 `import cadquery` 时 DLL load failed。
try:
    _b, _d, _h = collect_all("casadi")
    binaries += _b
    datas += _d
    hiddenimports += _h
    # collect_all 把 casadi 目录当数据收了，但 SWIG 扩展 _casadi.pyd 没进 binaries；
    # 不显式补会在 `import casadi` 时报 DLL load failed。
    binaries += collect_dynamic_libs("casadi")
    hiddenimports += ["casadi._casadi"]
    # collect_dynamic_libs 在部分 casadi wheel 上不识别 _casadi.pyd（实测 3.7.2），
    # 再显式扫一遍，避免 `import casadi` 直接 DLL load failed。
    _casadi_dir = os.path.dirname(__import__("casadi").__file__)
    for _p in glob.glob(os.path.join(_casadi_dir, "_casadi*.pyd")):
        binaries.append((_p, "casadi"))
except Exception:  # noqa: BLE001
    pass

# cadquery.occ_impl.shapes 强制 import vtkmodules.vtkCommonDataModel；
# vtkmodules 的 hook 会带 vtk.libs 的 264MB DLL。CadQuery 建模只用数据模型，
# 不用 VTK 渲染，但 import 链绕不开，必须带。
try:
    _b, _d, _h = collect_all("vtkmodules")
    binaries += _b
    datas += _d
    hiddenimports += _h
except Exception:  # noqa: BLE001
    pass

# OCP 的 delvewheel 依赖目录（与 OCP 包同级），不带会缺 vtk/OCCT 的 DLL。
_OCP_DIR = os.path.dirname(__import__("OCP").__file__)
_CQ_OCP_LIBS = os.path.abspath(os.path.join(_OCP_DIR, "..", "cadquery_ocp.libs"))
if os.path.isdir(_CQ_OCP_LIBS):
    datas.append((_CQ_OCP_LIBS, "cadquery_ocp.libs"))


for _m in ("fastapi", "uvicorn", "pydantic", "sqlalchemy", "openai", "httpx",
          "numpy", "trimesh", "cv2", "ezdxf", "cadrender", "shapely", "matplotlib", "openpyxl",
          "python_multipart", "fonttools", "jinja2", "starlette", "requests",
          "networkx", "pymupdf", "pandas", "msgpack", "curl_cffi", "playwright",
          "cadquery", "vtk"):
    try:
        datas += copy_metadata(_m)
    except Exception:  # noqa: BLE001
        pass

# ★ 2026-12-03：collect_all 会把三方包的 tests 子模块当 hiddenimports / data 收进来
#   （实测 75 个 tests 目录 / 41 MB，运行时永不导入，只增加构建时间与包体积）。
#   在这里一次性剔掉，后续新增 collect_all 也不用逐个补 excludes。
_TEST_SEG = os.sep + "tests" + os.sep
datas = [d for d in datas
         if not (isinstance(d[0], str) and _TEST_SEG in (os.path.abspath(d[0]) + os.sep))]
hiddenimports = [m for m in hiddenimports if ".tests" not in m]

a = Analysis(
    [os.path.join(ROOT, "web_gui.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=None,
    noarchive=False,
    excludes=[
        # 重 GUI 框架（Web 服务不需要）
        "PyQt5", "PyQt6", "PySide2", "PySide6", "tkinter",
        "matplotlib.pyplot",   # 仅后端渲染用，不拉 GUI 后端
        # ❌ 深度学习全家桶（项目用 onnxruntime，TensorFlow hook 会卡）
        "tensorflow", "tensorboard", "keras",
        # 知识库 DINOv2/FAISS 属现场可选数据，本次不随包；避免 PyInstaller
        # 从 knowledge_base.py 的函数内 import 把 400MB+ torch 拖进来。
        "torch", "torchvision", "faiss", "rembg",
        # CadQuery 的可视化/曲线扩展（vis.py → numba；B-Rep 校验不走）
        "numba", "sympy", "pytest", "IPython", "jupyter",
        # 缓存 / 运行期数据（打包前应已清理，但 PyInstaller 会扫到 __pycache__）
        ".cache", "__pycache__",
        # 开发/测试/备份（绝不进包）
        "tests", "grzsk", "debug", "_scratch", "scripts",
        "_bak_20261020_1713_AI读图", "_bak_20261020_1713__ai_cache",
        "_bak_20261020_1713_图框快扫", "_bak_20261020_1808_scheme",
        "_repro_316l",
        # 运行期产物 / 本机数据库 / 上传与导出（便携包不夹带现场数据）
        "logs", "uploads", "outputs", "work", "info", "perf-report",
        "解析结果", "导出", "cad_out",
        # 打包产物（防递归收集）
        "build", "build_*", "dist", "dist_*", "dist_full",
    ],
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CAD_BOM_Server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    contents_directory=".",   # 经典单目录布局：所有文件（含 config/libredwg/输出）都在 exe 同级
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="CAD_BOM_Server",
    contents_directory=".",
)

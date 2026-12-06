# CAD→BOM 服务端 · 单目录 exe 构建说明

把 CAD→BOM 的 FastAPI Web 服务（含 3D 重建分支）打包成一个**单目录**可执行程序，
双击 `CAD_BOM_Server.exe` 即可在本机 `http://127.0.0.1:8011` 启动，无需安装 Python 环境。

---

## 1. 构建（开发机上，一次性）

前置：本机 `.venv` 已装好 PyInstaller 与全部依赖（见 `deploy/requirements-deploy.txt`）。

```bash
cd <项目根>
.venv/Scripts/pyinstaller.exe deploy/exe/build_exe.spec --noconfirm
```

产物：`dist/CAD_BOM_Server/CAD_BOM_Server.exe`（单目录，旁边是 `backend/ business_logic/ common/ frontend/ docs/ web/ libredwg-*/ config_*.json ...`）。

构建核心思路（为什么现成代码能直接冻）：

- 项目用 `spec_from_file_location(..., os.path.join(HERE,"backend",...))` 按**磁盘路径**加载引擎，
  并用 `dirname(abspath(__file__))` 反推根目录。PyInstaller 单目录模式下冻结模块的
  `__file__` 等于 `<exe目录>/<包>/<模块>.py`，与原源码布局完全一致；
  再把源目录整体 `--add-data` 复制进单目录，磁盘路径与虚拟路径重合，所有运行时加载全部命中。
- `libredwg`：`find_libredwg()` 在项目根 glob `libredwg-*`，故放单目录根。
- `config_overlay.json` 打包的是**脱敏版**（api_key 留空），真实 VLM 凭据请在 UI 配置页填写，或
  用环境变量 `CAD_BOM_SA_PWD` / VLM 的 `api_key_env` 注入。

---

## 1b. 一键打包工具（推荐，下次手工触发用这个）

仓库已附带 `deploy/exe/build_exe.bat`，**双击即可**重新打出完整可运行包，无需记命令：

- 每次用时间戳唯一目录做 `--workpath/--distpath`（**不删除**旧 `dist`，规避 safe-delete 钩子）；
- 构建完用 `robocopy /E` 增量覆盖进 `dist/CAD_BOM_Server`（只覆盖不删除，旧残留无害）；
- 自动压缩为 `dist/CAD_BOM_Server.zip` 便于分发（`make_zip.py`，Python zipfile；
  2026-10-21 起弃用 Compress-Archive——实测大包会**静默丢根目录文件**：exe/schema.sql/config_*.json 全部缺失）；
- 配置走脱敏版（`deploy/exe/data/`，`api_key` 为空）。

> ⚠️ `build_exe.bat` 的 `robocopy /E` **只覆盖不删除**：如果目标 `dist/CAD_BOM_Server`
> 曾经跑过冒烟或源码服务，里面的 `config_db.json`（真实密码）、`logs`、`解析结果`、
> `导出`、`data`、`__pycache__` 会原样留下。正式发布前必须清理这些现场文件，
> 或直接用 `python build_exe.py` 做一次干净全量构建。

> 若双击无反应，可在项目根命令行手动跑：`.venv/Scripts/python.exe deploy/exe/build_exe.bat`
> （注意：该 bat 内含 `pause`，非交互环境跑完会等待回车；CI/远程请用 `build_exe.spec` 直接构建，见上方 §1。）
>
> 统一入口：`python build_exe.py` 已改为直接调用 `deploy/exe/build_exe.spec`，产物固定为
> `dist/CAD_BOM_Server`，不再维护第二份打包清单。需要**一次干净全量构建**时优先用它，
> 不要再走 `build_exe.bat` 的「时间戳 dist + robocopy 增量覆盖」路径，避免旧残留混入发布包。

## 2. 运行（目标机/本机）

1. 把 `dist/CAD_BOM_Server/` 整目录拷到任意位置（路径可含中文，建议纯英文避免个别 CAD 工具链坑）。
2. 双击 `CAD_BOM_Server.exe`：
   - 监听 `0.0.0.0:8011`，本机用 `http://127.0.0.1:8011` 打开；
   - 同 WiFi 同事用 `http://<你的局域网IP>:8011` 访问；
   - 端口固定 8011，不支持 `WEB_PORT` 覆盖。
3. 首次启动若提示「ODBC Driver 18 for SQL Server」缺失：到微软官网装 **Microsoft ODBC Driver 18 for SQL Server**。
4. 数据库连接在 `config_db.json`（`db` 段；不是 `config_app.json`）。首次启动会从
   `config_db.example.json` 生成模板，本机首选 Windows 集成登录（`[DB_INSTANCE]`）；
   换机器改这个文件后重启即可，无需重打包。

> 解析结果默认落在 exe 同级 `解析结果/`（便携版配置）；日志在 `logs/`；缓存 `.cache/`。

---

## 3. 与外部依赖

| 依赖 | 是否打包 | 说明 |
|------|----------|------|
| Python 运行时 / 第三方库 | ✅ 已冻结进 exe | numpy/opencv/trimesh/ezdxf/shapely/matplotlib/fastapi/uvicorn/sqlalchemy/openai/... |
| 业务源码（`backend/` 等） | ✅ 作为数据随包，按路径加载 | 保证 `spec_from_file_location` 命中 |
| libredwg（DWG→DXF） | ✅ 已随包 | `libredwg-0.14.8599-win64/` |
| 内置 Redis（端口/任务缓存） | ✅ 已随包 | `redis/app/redis-server.exe` + `redis/redis.conf`；6379 被占时复用已有实例 |
| CadQuery / OCP / VTK / CasADi（3D B-Rep） | ✅ 已随包 | `cadquery` 的 runner 在冻结进程内执行，不再依赖系统 Python；VTK 为 CadQuery import 链必需 |
| Playwright（以图搜同款） | ✅ Python 驱动已随包 | 浏览器仍复用目标机系统 **Edge**（`channel="msedge"`），不额外下载 Chromium |
| `web/` 前端、`docs/help_img` 配图 | ✅ 已随包 | 静态资源 |
| SQL Server + ODBC 18 驱动 | ❌ 目标机自备 | 仅本机 Windows 集成登录可零配置 |
| VLM api_key | ❌ 不打包真实密钥 | UI 配置页 / 环境变量注入 |
| 家居拆单技能（~/.workbuddy/skills/home-furnishing-bom） | ❌ 可选 | 缺失时该子功能自动跳过，不影响主流程 |

---

## 4. 构建踩坑记录（实测，改 spec 前必读）

| 现象 | 根因 | 解法 |
|------|------|------|
| `NameError: name '__file__' is not defined` | PyInstaller 执行 spec 时**不注入** `__file__` | 用其注入的 `SPECPATH`（= spec 所在目录）推根：`ROOT = dirname(dirname(SPECPATH))` |
| `ERROR: script '<deploy>/web_gui.py' not found` | 把 `SPECPATH` 当项目根（少上溯一级） | 项目根 = `SPECPATH` 上两级 |
| 配置/DDL 读不到，`result_root` 回落成 `D:/Desktop/...` | 单文件 `add-data` 第二项写了**文件名**，生成 `config_app.json/config_app.json` 双层目录 | 单文件的第二项必须写 `"."`（目标目录） |
| 产物全在 `_internal/` 里，config/libredwg 被埋一层 | PyInstaller 6.x 默认 `contents_directory="_internal"` | `EXE(...)/COLLECT(...)` 都传 `contents_directory="."` 恢复经典布局 |
| 构建报 `SAFE_DELETE_BULK_CONFIRM_REQUIRED` | 工作区 safe-delete 钩子拦截大批量删除（PyInstaller 覆盖 `base_library.zip` 会算成数千文件） | 换全新 `--workpath/--distpath`，避免任何删除动作 |
| 解析体检报「未发现 LibreDWG」 | **源码既有缺陷（已修，2026-10-21）**：`biz_drawing_preflight.find_dwg_converters()` 原只用 `shutil.which()`，不查项目内便携版；而真正转换用的 `cad_dxf.find_libredwg()` 会查 | 改为复用解析链定位器 `find_libredwg()`（点号绝对导入，共享模块实例）；保留 `which()` 仅作降级兜底。ODA 仍用本模块**有界**扫描（不复用 `biz_geometry_measure.find_oda()`，后者会 `os.walk("C:\\")` 全盘扫，放进请求路径会卡死） |
| 双击 `build_exe.bat` 满屏「`'xxx'` 不是内部或外部命令」／「`'锟斤拷...'`」／「`'schema.sql'` 不是...」 | **.bat 存成了 UTF-8 + 纯 LF**。cmd 在 936 代码页下把 UTF-8 中文字节按 GBK 解码 → 乱码里随机冒出 `&` `\|` `>`，整行被当作命令切断；纯 LF 还会让 `for /f`、多行括号、`!` 延迟展开全错位 | 本文件**必须以 GBK(cp936) + CRLF 保存**，开头加 `chcp 936 >nul`。核对：字节能被 GBK 解码 且 `CRLF 数 == 总行数` |
| `robocopy` 报 0x8 警告、反复重试 | `/COPYALL` 含 ACL/审计信息，需 `SeSecurityPrivilege`（管理员） | 用 `/E /COPY:DAT /R:1 /W:1` —— 只需文件内容，普通权限即可 |
| `%ROOT%.venv` 这类"尾斜杠粘连"路径 | `%~dp0` **结尾自带反斜杠**，`set "ROOT=%~dp0..\..\"` 会让 `%ROOT%` 带尾斜杠 | 用 `for %%a in ("%~dp0..\..") do set "ROOT=%%~fa"` 规范化成不带尾斜杠的绝对路径，后续统一 `%ROOT%\xxx` |

**关键验证结论**：单目录模式下冻结模块 `__file__` = `<exe目录>/<包>/<模块>.py`，
故 `dirname(abspath(__file__))` 反推的项目根 = exe 目录，与源码布局一致 ——
这就是本项目 30 处 `spec_from_file_location` 磁盘加载能零改动工作的根本原因。
`contents_directory="."` 是让这个前提成立的关键（否则根会偏到 `_internal/`）。

---

## 5. 已验证能力（2026-11-30 全量实机）

| 项 | 结果 |
|----|------|
| 启动 / 首页 / 静态资源 | ✅ `GET /` 200；`/api/overview` / `/api/app-config` / `/api/parse-modes` / `/api/selftest` 均 200 |
| 内置防呆自检 | ✅ **23/23 全部通过** |
| 数据库 | ✅ 连上 `FurnitureCADDB`；`total_drawings=12`、`total_parts=729`、`pending=4` |
| 版本 | ✅ `v1.3-20261125`，baseline `v1.2-20261101` |
| 配置 | ✅ `config_file_exists=true`，`result_root` 落在 exe 同级 `解析结果/` |
| 内置 Redis | ✅ `redis/app/redis-server.exe` + `redis/redis.conf` 已随包 |
| CadQuery / OCP / VTK / CasADi | ✅ 包内 `cadquery 2.8.0` 导入通过，`box` 体积 ≈1000 验证通过；`OCP.cp313-win_amd64.pyd` 94.2 MB |
| DWG→DXF（LibreDWG） | ✅ `libredwg-0.14.8599-win64` 65 文件已随包 |
| 密钥泄露 | ✅ 全包扫描无真实数据库密码；脱敏 `config_overlay` 的 api_key 为空 |

> 本次冒烟只覆盖 HTTP / 自检 / DB 配置；完整 3D B-Rep 任务未在本轮重跑，3D 冻结 runner
> 的代码分支已随包，CadQuery 依赖用包内物理路径单独验证。

产物：`dist/CAD_BOM_Server/`，**1,824.0 MB / 12,968 文件**（单目录，含 Redis、CadQuery/OCP/VTK/CasADi、Playwright）；发布压缩包 `dist/CAD_BOM_Server.zip` **613.0 MB**。


---

## 6. 已知边界

- 单目录（非单文件）：目录较大（约 1.8 GB，主要是 OCP/VTK/CadQuery、numpy/opencv/trimesh/Playwright）。若要单文件版，
  把 spec 改 `--onefile` 即可，但启动会慢（要解压到临时目录），且 `spec_from_file_location`
  的磁盘路径在临时目录，`libredwg`/静态资源需走 `sys._MEIPASS` 重定向 —— 需另写 runtime hook。
- `config_overlay.json` 是运行时可写文件（UI 配置页会改它），它位于 exe 同级，请确保该目录可写。

---

## 7. 升级老服务器（两种覆盖方式，别搞混）

代码在 exe 里是**冻了两份**的：`build_exe.spec` 对 `backend/business_logic/common/frontend/docs`
做了 `collect_submodules` → 普通 `import` 命中的是 **exe 内的冻结副本**；
盘上那批 `.py` 只在 `spec_from_file_location` 按路径加载时才生效。
所以「只覆盖 .py、不重打 exe」在这套部署下**大部分改动不生效**，还可能弄出半新半旧。

| 方式 | 怎么做 | 什么时候用 |
|------|--------|------------|
| 整目录替换 | 把新构建的 `dist_B*/CAD_BOM_Server/` 整个覆盖过去，**保留**对面已有的 `config_app.json` / `config_overlay.json` | 本次构建**新增/升级了第三方二进制**（.dll/.pyd/模型）时 —— 只有这条路能把二进制带过去 |
| exe 增量包 | `python deploy/make_incremental_zip.py --exe <新exe> --out dist_incremental/xxx.zip [--bin ...]` | 只改了代码/前端：包里是「新 exe + 全套 139 个 .py + web/ + docs/」，几 MB |

`make_incremental_zip.py`（exe 模式专用，与源码模式的 `pack_incremental.py` 分工不同）做了几件防呆：
- **随包代码整批发**，不再用「源 mtime > dist 副本 mtime」猜差集 —— 本机没留 `dist/CAD_BOM_Server`
  时那个猜法会退化成「全都要」，留了旧副本又可能退化成「一个都不发」，两种都无声；
- **exe 比源码旧就直接拒绝出包**（除非 `--allow-stale`）：这是「代码改了但忘了重打包」的现场，
  发出去等于白改；
- `部署说明.txt` 的改动说明**从 CHANGELOG 当前版本小节自动取**，不再手写死在脚本里
  （以前那份把上一版的 IM002 修复和「355 个 .pyd/.dll 内容一致」一直带着，误导运维）；
- 说明里明确写了 exe 模式怎么落地源码那三步：`pip install` 不用做、`build_exe` 已做完、
  **`python -m common.db_seed` 服务启动时不会自动跑，得在开发机对着服务器那个库执行**。

★ `--bin` 是给「新功能自带二进制」用的。本次加的图纸 OCR
  （`onnxruntime` + `rapidocr_onnxruntime` 的 .dll 和 .onnx 模型）就是这种：
  只发 exe + .py 的话，新 exe 里 `import rapidocr_onnxruntime` 找不到依赖会抛
  `PdfFactsUnavailable`，调用方**自动回退整页 VLM** —— 不报错、不崩，但 OCR 没生效，
  这种「静默降级」只能靠 `--bin` 或整目录替换来避免。

---

## 8. spec 里第三方栈的收集（改依赖前必读）

```python
for _m in ("numpy", "cv2", "trimesh", "shapely", "ezdxf", "PIL", "scipy"): collect_all(_m)
for _m in ("onnxruntime", "rapidocr_onnxruntime"):                          collect_all(_m)
```

`collect_all` = 模块 + `.pyd/.dll` + 数据文件一起收。**只加 `hiddenimports` 是不够的**：
`onnxruntime` 的推理 DLL、`rapidocr` 的默认 `.onnx` 模型和 `config.yaml` 都是数据文件，
漏了会「import 得到、一跑推理就炸」，比不带还难查。

新加依赖时按这个顺序自查：① 它是纯 Python 还是带二进制/模型？带就必须 `collect_all`；
② 它是模块级导入还是函数里惰性导入？惰性的在 exe 里坏了**不影响启动**，属于静默降级，
   只能靠构建目录里有没有那批文件来确认；③ 冒烟见 `deploy/exe/smoke_test_exe.py`
   （`EXE_DIST=dist` 跑，固定 8011，跑前停掉源码服务），
   版本核对只看 `/api/app-config` 的 `version.app_version` —— **首页不显示版本号**。


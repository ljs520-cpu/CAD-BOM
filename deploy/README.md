# CAD→BOM 家具算价系统 · 服务器部署包

> 只部署 **CAD 转 BOM** 这一条业务线（DXF/DWG 图纸 → 部件清单 → 算价报价）。
> 不含项目里的 `grzsk/` 知识库应用、3D 建模旁支与全部调试件。

本目录由 `deploy/tools/build_dist.py` 自动生成，随包附带：

| 内容 | 位置 | 说明 |
|---|---|---|
| 部署说明（本文） | `deploy/README.md` | 环境清单 / 安装 / 建库 / 启动 / 排障 |
| 最小依赖清单 | `deploy/requirements-deploy.txt` | 17 个必需包 + 版本锁定 |
| 建表脚本 | `deploy/sql/01_create_tables.sql` | SQL Server T-SQL，25 张表，**已实测幂等** |
| 配置模板 | `deploy/config/*.example.json` | 部署级 / 运行级，**不含任何真实密钥** |
| 自检脚本 | `deploy/tools/check_deploy.py` | 39 项检查，一条命令确认环境就绪 |
| 打包脚本 | `deploy/tools/build_dist.py` | 可复现打包 + 密钥扫描 |
| 种子说明 | `deploy/sql/02_seed_masterdata.sql` | 主数据灌数说明 + 各表期望行数基线 |

---

## 0. 五分钟速览

```bat
:: ① 解压
:: ② 装依赖（先建 venv）
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r deploy\requirements-deploy.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

:: ③ 装 ODBC 驱动（非 pip，见 §2）
:: ④ 配数据库 + 配置文件（按域分三份）
copy deploy\config\config_db.example.json      config_db.json
copy deploy\config\config_storage.example.json config_storage.json
copy deploy\config\config_erp.example.json     config_erp.json
copy deploy\config\config_overlay.example.json config_overlay.json
::    编辑这些文件（§4）

:: ⑤ 建库建表
sqlcmd -S <服务器> -d FurnitureCADDB -E -i deploy\sql\01_create_tables.sql

:: ⑥ 灌主数据
.venv\Scripts\python.exe -m common.db_seed

:: ⑦ 自检（应为全 PASS）
.venv\Scripts\python.exe deploy\tools\check_deploy.py

:: ⑧ 启动
start_server.bat
```

浏览器打开 `http://<服务器IP>:8010/`。

---

## 1. 部署包文件清单（范围界定）

### ✅ 包含

| 路径 | 内容 |
|---|---|
| `backend/` | 24 个模块：Web API、CAD 解析、算价引擎、DAL 持久化 |
| `business_logic/` | 34 个模块：业务规则、AI 读图调度、BOM 生成、算价 |
| `common/` | 15 个模块：配置中心、DB 公共层、JSON 容错、几何工具、VLM 客户端 |
| `frontend/` | 4 个模块：图框渲染、3D 重建、VLM 抽取 |
| `docs/` | 含 `解析模式说明.py`（**`backend/web_api.py` 直接 import 它**，不能漏） |
| `web/` | 前端页面 `index.html`（269KB）+ `vendor/` + logo |
| `web_gui.py` `run_server.py` `start_server.bat` | 入口 + 看门狗 + 启动脚本 |
| `libredwg-0.14.8599-win64/` | **DWG→DXF 转换器**（36MB，纯绿色免安装） |
| `deploy/` | 本说明 + SQL + 模板 + 工具 |

### ❌ 排除（及原因）

| 排除项 | 原因 |
|---|---|
| `grzsk/` | **另一个独立应用**（自带 `kb.db` 知识库），与 CAD→BOM 无关 |
| `debug/` | 一次性调试/性能剖析散件（含 `prof/` `tests/` `dumps/`） |
| `导出/` `logs/` `.cache/` `_ai_cache/` | 本机运行时产物（服务器上会自动重建） |
| `_bak_20261020_1713_*/` | 改名前的目录备份 |
| `tests/` | 开发用测试集（可选，见 §7） |
| `.venv/` | 目标机自建，不进包 |
| `config_app.json` `config_overlay.json`（原件） | **含真实密钥与本机绝对路径** → 只放 `.example` 模板 |

---

## 2. 环境清单

### 2.1 硬件与操作系统

| 项 | 最低 | 推荐 | 说明 |
|---|---|---|---|
| 操作系统 | Windows Server 2019 | Windows Server 2022 | 见 §8 的 Linux 说明 |
| CPU | 4 核 | 8 核 | DXF 解析是 CPU 密集型 |
| 内存 | 8 GB | 16 GB | VLM 调用时会批量载图 |
| 磁盘 | 50 GB | 200 GB SSD | 解析产物按图纸分目录落盘，增长快 |
| 显卡 | — | — | 不需要（无 GPU 推理，VLM 走远程 API） |

### 2.2 软件

| 项 | 版本 | 安装方式 | 必需 |
|---|---|---|---|
| Python | 3.13.x（≥3.10） | [python.org](https://www.python.org/downloads/windows/) 安装时勾选 **Add to PATH** | ✅ |
| Microsoft ODBC Driver 18 for SQL Server | 18.x | 微软官网下载 msi（**非 pip 包**） | ✅ |
| SQL Server | 2019+ / Express | 已有则跳过 | ✅ |
| LibreDWG | 0.14.8599 | 已随包（`libredwg-0.14.8599-win64/`） | ✅ |
| 字体 | 思源黑体 / 微软雅黑 | 系统自带即可 | 建议 |

**ODBC 驱动安装验证**（PowerShell）：
```powershell
Get-OdbcDriver | Where-Object { $_.Name -like "*SQL Server*" }
# 应看到 "ODBC Driver 18 for SQL Server"
```

### 2.3 Python 依赖

见 `deploy/requirements-deploy.txt`（17 个必需包，版本已锁定到实测可用值）。

分层说明：
- **Web 层**：fastapi / uvicorn / starlette / pydantic / python-multipart
- **数据层**：SQLAlchemy / pyodbc
- **CAD 层**：ezdxf / shapely / numpy
- **图像层**：pillow / pymupdf / opencv-python
- **输出层**：openpyxl / matplotlib / fonttools
- **AI 层**：openai（对接 OpenAI 兼容私有 MaaS）
- **可选**：trimesh + networkx（仅 3D 重建 tab 需要，已注释在 requirements 里）

> `python-multipart` 容易被忽略 —— 缺它则**上传 DWG/PDF 的接口直接 422**。

---

## 3. 数据库部署

### 3.1 建库

```sql
-- 在 master 库执行
CREATE DATABASE FurnitureCADDB;
GO
```

### 3.2 建表（25 张表）

```bat
sqlcmd -S <服务器名> -d FurnitureCADDB -E -i deploy\sql\01_create_tables.sql
```

或 SSMS 打开该文件整份执行。

**脚本特性**：
- 幂等：每张表前带 `IF OBJECT_ID(N'dbo.xxx', N'U') IS NULL`，**可重复执行**
- 已实测：空库执行 → 24 表全建成；再执行一遍 → 无报错、表集合不变
- 脚本头部注释里列出了**每张表由哪段代码维护**，便于日后排查

**表清单**：

| 分组 | 表 |
|---|---|
| 主数据（9） | `material_master` `unit_conversion` `routing_master` `routing_detail` `material_density` `unit_alias` `cad_parse_result` `cad_parse_parts` `drawing_master` |
| 解析/图框（4） | `drawing_content_index` `drawing_frame_meta` `model3d_result` `app_cache` |
| 状态与费率（3） | `drawing_status` `overhead_rate` `material_waste_rate` |
| 报价（2） | `quote_result` `quote_result_part` |
| ERP 映射/审计（3） | `erp_bom_link` `erp_sync_batch` `erp_sync_log` |
| 其它（3） | `bom_tree` `vlm_model_config` `drawing_spec` |

> ⚠️ **权威来源说明**：本脚本由 `deploy/tools/export_schema_from_db.py` 从**生产运行库的实际结构**导出，
> 而非手写 —— 因为项目 DDL 有多个来源且实测存在漂移（详见 §9）。
> 生产库变更表结构后，重跑该导出脚本即可同步部署包。

### 3.3 灌主数据

```bat
.venv\Scripts\python.exe -m common.db_seed
```

- 内嵌种子（物料 260 条 / 单位换算 62 条 / 工艺路线 12 条 / 工序 73 条等），幂等 upsert
- 同时负责**老库迁移**（补列、列加宽、部件表拆分迁移）
- 需要重跑时直接再跑一次，不会重复插入
- ⚠ **执行顺序**：先 `01_create_tables.sql` 再 `db_seed`。反过来虽然也能跑通，
  但 `cad_parse_parts` / `drawing_master` 会走 `db_seed` 的列定义，与生产库存在漂移（见 §9.1）
- 详细说明见 `deploy/sql/02_seed_masterdata.sql`（含各表期望行数基线）

### 3.4 连接与权限

`config_app.json` 的 `db` 段：

```jsonc
{
  "driver": "ODBC Driver 18 for SQL Server",
  "server": "[SERVER_IP]",          // 服务器名或 IP
  "database": "FurnitureCADDB",
  "trusted_connection": true,        // Windows 集成登录
  "encrypt": true,
  "trust_server_certificate": true   // 自签证书时必须 true
}
```

两种认证方式：

| 方式 | 配置 | 适用 |
|---|---|---|
| **Windows 集成登录** | `trusted_connection: true` | 服务以域账号/本地账号运行，且该账号在 SQL Server 里已授权（`sp_addrolemember 'db_datareader','db_datawriter'`） |
| **SQL 账号** | `trusted_connection: false` + `sa_user` / `sa_password_env` | 跨机器 / 服务以 LocalSystem 跑 / 无域环境 |

用 SQL 账号时，密码**只走环境变量**，不写进文件：
```bat
setx CAD_BOM_SA_PWD "你的密码"     # 永久生效，需重开终端/重启服务
```

---

## 4. 配置文件

### 4.1 部署级配置（按域分三份）

部署级配置按域拆成三份，各管一块；旧版单文件 `config_app.json` 仍作兼容回退读取。

| 文件 | 模板 | 管什么 |
|---|---|---|
| `config_db.json` | `deploy/config/config_db.example.json` | 数据库连接 |
| `config_storage.json` | `deploy/config/config_storage.example.json` | 日志目录/文件名、解析结果/导出/缓存/上传目录 |
| `config_erp.json` | `deploy/config/config_erp.example.json` | ERP 源 SQL 视图 + 数夫 sfapi 各接口 |

**`config_db.json`（数据库）**

| 字段 | 说明 |
|---|---|
| `db.server` / `db.database` | 服务器与库名 |
| `db.trusted_connection` | `true`=Windows 集成登录；`false`=SQL 账号 |
| `db.sa_password_env` | 密码环境变量名（默认 `CAD_BOM_SA_PWD`） |

**`config_storage.json`（目录）**

| 字段 | 说明 |
|---|---|
| `logs.dir` | 日志目录（相对路径**锚定项目根**，不是启动目录） |
| `storage.result_root` | **解析产物根目录**。写相对路径（如 `"解析结果"`）→ 挂在项目根下；写绝对路径 → 固定存放位置（如 `D:/CAD_BOM_Results`）。留空 → 自动回落 `<项目根>/解析结果`。**服务器部署建议写绝对路径**，避免 exe 重启后 cwd 漂移 |
| `storage.cache_dir` | 缓存目录。**写相对路径时挂在调用方 root 之下**；要全局生效请写绝对路径 |
| `storage.export_dir` | 导出目录，留空则用项目根 `导出/` |

**`config_erp.json`（ERP）**：`erp` 段为 ERP 主数据 SQL 视图；`erp_api` 及 `erp_api_*` 各段为数夫 sfapi 取数/写接口，子段账号默认继承 `erp_api`。

### 4.2 `config_overlay.json`（运行级）

复制 `deploy/config/config_overlay.example.json` → 项目根 `config_overlay.json`。

```jsonc
{
  "vlm": {
    "base_url": "http://<VLM服务器>:5056/v1",   // OpenAI 兼容接口
    "model": "qwen38-27b-fp8",
    "api_key": "",                              // 留空 → 走 api_key_env
    "api_key_env": "CAD_BOM_VLM_KEY",           // 推荐
    "enable_thinking": false
  }
}
```

密钥注入（推荐）：
```bat
setx CAD_BOM_VLM_KEY "sk-xxxxxxxxxxxxxxxx"
```

> **配置优先级：环境变量 > 配置文件 > 代码内置默认。**
> 改了配置不生效 → 先查环境变量是不是压住了（最常见原因）。

---

## 5. 启动

### 5.1 方式一：看门狗（推荐）

```bat
start_server.bat
```
- `run_server.py` 托管 `web_gui.py`，子进程崩溃 2 秒后自动重启
- 启动前自动释放 8010 端口（杀掉残留监听进程）
- 单实例锁 `logs/web_server.lock`，重复双击不会拉起多个看门狗
- 日志：`logs/web_backend.log`

### 5.2 方式二：直接起（容器 / 计划任务用这个）

```bat
.venv\Scripts\python.exe web_gui.py
```

### 5.3 方式三：作为 Windows 服务

用 NSSM 或 WinSW 包装 `run_server.py`：
```
nssm install CADBOM "C:\CAD_BOM\.venv\Scripts\python.exe" "C:\CAD_BOM\run_server.py"
nssm set CADBOM AppDirectory C:\CAD_BOM
nssm set CADBOM Start SERVICE_AUTO_START
```

### 5.4 停服

```powershell
# 按端口杀（reloader 父进程 + worker 子进程都要杀，否则会被自动拉起）
Get-NetTCPConnection -LocalPort 8010 -State Listen | Select-Object -ExpandProperty OwningProcess | ForEach-Object { Stop-Process -Id $_ -Force }
```

### 5.5 访问

- 本机：`http://127.0.0.1:8010/`
- 局域网：`http://<服务器IP>:8010/`（服务监听 `0.0.0.0`）
- 端口由 `common.config_overlay.WEB_PORT` 决定，可用环境变量 `WEB_PORT` 覆盖

---

## 6. 部署自检

```bat
.venv\Scripts\python.exe deploy\tools\check_deploy.py
```

覆盖 9 组共 39 项：

| 组 | 检查内容 |
|---|---|
| A | Python 版本与解释器路径 |
| B | 17 个必需包真实 import + 版本 |
| C | 两个配置文件存在性与关键字段（密钥脱敏显示） |
| D | 数据库连通性（库名 + 版本） |
| E | 表齐全度（对照建表脚本声明） |
| F | 主数据种子行数抽查 |
| G | LibreDWG 转换器可用性 |
| H | 存储目录可写性（result_root / cache_dir / logs） |
| I | 端口占用状态 |

- 退出码 `0` = 全部关键项通过；`1` = 有 FAIL（会逐条列出修复方式）
- `--skip-db` 跳过数据库检查（离线环境）
- `--json out.json` 导出结构化结果

---

## 7. 可选：测试集

需要回归验证时，把 `tests/` 目录一并拷到项目根，然后：
```bat
.venv\Scripts\python.exe -m pytest tests -q
```

---

## 8. Linux 部署说明

项目代码本身跨平台（FastAPI + SQLAlchemy），但有 3 处 Windows 绑定：

| 项 | 情况 | 处理 |
|---|---|---|
| LibreDWG | 包内是 `.exe` | Linux 需自行编译或装系统包（`apt install libredwg-tools`），并确保 `dwg2dxf` 在 PATH |
| 看门狗 `run_server.py` | `netstat -ano` / `os.kill` 是 Windows 写法 | Linux 改用 `start_server.sh` 或直接 `uvicorn backend.web_api:app` |
| `start_server.bat` | Windows 批处理 | 同上 |

Linux 启动示例：
```bash
python3 -m venv .venv
.venv/bin/pip install -r deploy/requirements-deploy.txt
cp deploy/config/config_db.example.json      config_db.json
cp deploy/config/config_storage.example.json config_storage.json
cp deploy/config/config_erp.example.json     config_erp.json
cp deploy/config/config_overlay.example.json config_overlay.json
.venv/bin/python -m common.db_seed
.venv/bin/python -m uvicorn backend.web_api:app --host 0.0.0.0 --port 8010
```

ODBC 驱动（Linux）：
```bash
curl https://packages.microsoft.com/keys/microsoft.asc | sudo tee /etc/apt/trusted.gpg.d/microsoft.asc
echo "deb [arch=amd64] https://packages.microsoft.com/ubuntu/22.04/prod jammy main" | sudo tee /etc/apt/sources.list.d/mssql-release.list
sudo apt-get update && sudo apt-get install -y msodbcsql18 unixodbc-dev
```

---

## 9. 已知事项与注意事项

### 9.1 ⚠️ DDL 多来源漂移（重要）

项目里建表 DDL 有 **7 个来源**（`common/db_seed.py` 的 `schema_sql("mssql")`、`backend/engine_bom.py`、`backend/dal/biz_parse_persist.py`、`business_logic/biz_drawing_status.py`、`biz_cost_quote.py`、`biz_bom_sheet_export.py`、`backend/web_api.py`），实测存在漂移：

| 表 | 漂移表现 |
|---|---|
| `cad_parse_parts` | `db_seed` 写 `NVARCHAR(8)`，运行库实际是 `VARCHAR(8)`；`name/spec/material` 运行库为 `NVARCHAR(MAX)` |
| `drawing_master` | `db_seed` 缺 `revision` 列，运行库有 |

另外 **`drawing_spec` 这张表在整个代码里没有 CREATE TABLE**，只存在于运行库。

→ **因此部署包里的建表脚本以「生产运行库实际结构」为准**，由 `deploy/tools/export_schema_from_db.py` 导出。
生产库改结构后，重跑：

```bat
.venv\Scripts\python.exe deploy\tools\export_schema_from_db.py
```

### 9.2 其它

| 事项 | 说明 |
|---|---|
| `schema.sql`（项目根） | **是 MySQL 风格、仅 10 表的说明文档，不是生产 DDL**。部署请用 `deploy/sql/01_create_tables.sql` |
| 端口占用 | 服务监听 `0.0.0.0`，注意防火墙与安全组放行 8010 |
| 磁盘增长 | 解析产物按 CAD 文件名分目录落 `result_root`，PDF 图片与动画占空间较大，建议定期清理 |
| 缓存目录 | `.cache/AI读图` 文件数过多会触发 GC 拖慢性能，建议定期清理 |
| 时区 | 日志与 `updated_at` 用服务器本地时间，跨时区部署请统一系统时区 |

---

## 10. 排障速查

| 现象 | 排查 |
|---|---|
| 启动报「未配置 VLM base_url」 | `config_overlay.json` 的 `vlm.base_url` 未填，或环境变量把配置压住了 |
| 上传接口 422 | 缺 `python-multipart` |
| 连库报「对象名无效」 | 建表脚本没跑 → 执行 `01_create_tables.sql` |
| 连库报驱动找不到 | ODBC Driver 18 没装 |
| DWG 解析失败 | LibreDWG 目录没随包或不在项目根；跑 `check_deploy.py` 看 G 组 |
| 端口 8010 被占 | 上一实例没退干净 → 按 §5.4 杀进程（含 worker 子进程） |
| 改了配置不生效 | 环境变量优先级高于配置文件；改完要重启服务 |
| 报价全 0 / 材料费缺失 | 主数据没灌 → 跑 `python -m common.db_seed`；或物料换算关系缺失 |
| 页面空白 | 看 `logs/web_backend.log` 与 `logs/parse_worker_traceback.log` |

---

## 11. 增量发布（老服务器升级到新版本）

全量包（`deploy/tools/build_dist.py`）只给**首次部署**用。日常升级走增量包，产物落 `dist_incremental/`。
**先用一条命令确认对面是哪种部署**，两种包不能混用：对面安装目录里有
`CAD_BOM_Server.exe` → exe 模式；只有 `.py` + `.venv` → 源码模式。

| 对面是什么 | 用哪个脚本 | 关键差别 |
|---|---|---|
| 装了 Python，跑盘上源码 | `deploy/pack_incremental.py` | 只发**变更的 .py**（按上次发布的包做内容基线） |
| PyInstaller 单目录 exe | `deploy/make_incremental_zip.py --exe <新exe>` | **必须重打 exe**：`build_exe.spec` 把 5 个业务包全 `collect_submodules` 冻进了 exe，普通 import 命中冻结副本，只覆盖盘上 `.py` 大部分改动不生效；包里发的是**新 exe + 全套代码**（不猜差集） |

### 11.1 源码模式

```bat
:: 开发机：打增量（默认自动以上一次发布的包为内容基线）
.venv\Scripts\python.exe deploy\pack_incremental.py

:: 目标机：把 zip 和 deploy_incremental.bat 放同一目录，双击 bat
```

**基线怎么定的（重要）**：仓库里**没有任何 git tag**，`VERSION` 的 `BASELINE_TAG`
只是版本谱系标记。脚本发现 tag 不存在时，会自动改用 `dist_incremental/` 里**日期最新的
那个已发布包**做逐文件内容比对 —— 内容一样不入包、不一样入包、包里从来没有的新文件入包。
所以每次发布**不要把上一次的包删掉**，删了就退化成全量源码。
要强制全量：`--full`；要指定基线包：`--reference-zip <路径>`（可多次传，合并多个基线）。

### 11.2 exe 模式

```bat
:: ① 重打 exe（构建目录用全新时间戳，规避 safe-delete 钩子；见 deploy/exe/README_exe.md）
.venv\Scripts\pyinstaller.exe deploy\exe\build_exe.spec --noconfirm --workpath build_B --distpath dist_B

:: ② 冒烟：新 exe 起得来、接口通、版本号是本次的
set EXE_DIST=dist_B && .venv\Scripts\python.exe deploy\exe\smoke_test_exe.py

:: ③ 打增量包（新 exe + 全套 .py/web/docs）
.venv\Scripts\python.exe deploy\make_incremental_zip.py --exe dist_B\CAD_BOM_Server\CAD_BOM_Server.exe --out dist_incremental\exe_vX.Y.zip

:: ④ 目标机：先双击【停止服务.bat】（exe 在跑会锁文件），再解压覆盖，再【启动服务.bat】
```

三道防呆（都是这轮踩出来的，`make_incremental_zip.py` 里已固化）：
- **exe 比源码旧 → 直接拒绝出包**（`--allow-stale` 才放行）。这是「代码改了忘重打包」的现场，
  发上去等于白改，而且线上看不出来；
- **代码整批发**，不再按 `源 mtime > dist/CAD_BOM_Server 副本 mtime` 猜差集 —— 本机没留那份副本时
  猜法退化成「全都要」，留了旧副本又可能退化成「一个都不发」，两种都静默无声；
- `部署说明.txt` 的改动说明**从 CHANGELOG 当前版本小节自动生成**，不再手写死在脚本里
  （旧版一直带着上一条发布的 IM002 说明和「355 个 .pyd/.dll 内容一致」，会误导运维）。

★ **新功能自带二进制只能走 `--bin` 或整目录替换**。例：本次图纸 OCR 依赖
`onnxruntime` 的 DLL 和 `rapidocr` 的 `.onnx` 模型；只发 exe + `.py` 时新 exe 找不到它们，
`pdf_vector_facts` 抛 `PdfFactsUnavailable` 后**自动回退整页 VLM**——不崩不报错，功能却没了。
判断自己有没有踩到这个：构建目录里搜 `onnxruntime` / `*.onnx`，有就得带过去。

**故意不进包的东西**（都是踩过坑定的规矩）：

| 排除项 | 为什么 |
|---|---|
| `config_app.json` `config_overlay.json` `.env` | 服务器的库配置与真 api_key，覆盖上去就是线上事故 |
| `skills/` | 技能方法论落盘文件，运行期「磁盘权威、缺了才由代码种子补写」；<br>服务器侧可能被人工改过提示词，覆盖 = 丢客户的改动 |
| 根 `requirements.txt` | 开发全量依赖（含 gradio/3D）。装依赖只认 `requirements-deploy.txt` |
| 根 `schema.sql` | MySQL 风格的说明文档、只有 10 表，**不是生产 DDL**。建表只认 `deploy/sql/01_create_tables.sql` |
| `tests/` `debug/` `_scratch/` `解析结果/` `导出/` `logs/` `uploads/` `dist_incremental/` | 开发件与运行期产物 |

**发布前自检**（三条都得过，脚本都在 `_scratch/`，只读不落库）：

```bat
.venv\Scripts\python.exe _scratch\probe_pack_preview.py        :: 会装进去什么、多大、有没有混进二进制
.venv\Scripts\python.exe _scratch\probe_pack_overlay_smoke.py  :: 旧包+新增量叠加后：语法/本地引用/密钥形态
.venv\Scripts\python.exe _scratch\probe_pack_import_run.py --with-tar  :: 解压后真 import backend.web_api
```

> ⚠ 别用 Git Bash 的 `unzip` 判断包好坏 —— 它把 `common/generic_decorator.py` 这类中文名解成乱码，
> 会把「解压工具的锅」报成「包有问题」。真实部署用的 Windows 自带 `tar` 中文名还原正常
> （已由 `probe_pack_import_run.py --with-tar` 实测）。

---

## 12. 目录速览

```
cad_bom_server_1.0.0/
├── web_gui.py              # 入口（FastAPI app）
├── run_server.py           # 看门狗
├── start_server.bat        # 启动脚本
├── backend/  business_logic/  common/  frontend/  docs/  web/
├── libredwg-0.14.8599-win64/     # DWG→DXF 转换器
└── deploy/
    ├── README.md                    # 本文件
    ├── requirements-deploy.txt      # 依赖清单
    ├── config/
    │   ├── config_db.example.json
    │   ├── config_storage.example.json
    │   ├── config_erp.example.json
    │   └── config_overlay.example.json
    ├── sql/
    │   ├── 01_create_tables.sql     # 25 表建表（幂等，已实测）
    │   └── 02_seed_masterdata.sql    # 种子灌数说明 + 期望行数基线
    └── tools/
        ├── check_deploy.py          # 部署自检（39 项）
        ├── export_schema_from_db.py # 从运行库导出 DDL
        ├── verify_sql_script.py     # 空库验证建表脚本
        ├── smoke_test_dist.py       # 部署包解压冒烟验证
        ├── import_closure.py        # 入口导入闭包（依赖分析）
        ├── probe_deps.py            # 依赖真实 import 探测
        └── build_dist.py            # 打包脚本
```

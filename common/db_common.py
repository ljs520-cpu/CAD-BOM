# -*- coding: utf-8 -*-
"""数据库连接相关共享常量与函数。

**单一事实来源**：所有 py 共享同一份 DB 连接配置。
之前 `master_data_crud.py` 和 `backend/engine_bom.py` 各自重复了 CONN_TRUSTED / CONN_SA / CONN_SQLITE / DEFAULT_BACKEND / _odbc_url / db_url，且 CONN_SA 账号两边不一致
（一边 sa、一边 ljs，是维护噩梦）。2026-09-27 抽出统一到本文件。

2026-10-04 改造：引入 pydantic.BaseModel + SecretStr 做配置/密钥集中管理。
  · SecretStr 保证密码在 print / 日志里显示为 **********，防手滑泄露。
  ★ 2026-11-07 架构审计 G5：本类曾把备用 SQL 账号的兜底口令明文写死在源码里
    （环境变量缺失时直接给 SecretStr 一个字面量默认值），但全项目
    **没有任何消费方**读 DBSettings.sa_password —— 真正拼连接串的是
    `common/app_config.py::db_odbc_sa()`，它自己按「环境变量 → 配置文件 →
    兜底」取密码。这个重复副本既泄漏凭据又与单一事实来源冲突，已移除：
    这里只保留一个空 SecretStr 占位，凭据一律由 app_config 提供。

2026-10-06 改造：**移除 SQLite 离线后端**。
  · 原因：本系统的主数据（物料单价 / 单位换算 / 工艺路线 / 密度）全部落在 SQL Server，
    「离线跑」实际上拿不到任何单价，算出来的价不可信，属于误导性能力。
  · 现在后端只有两条路：mssql（默认，本机集成登录）与 raw（运维用 CAD_BOM_DB_URL 注入）。
  · 若仍设置 CAD_BOM_BACKEND=sqlite，会**直接抛错并给出人话提示**，不再静默回退到文件库，
    避免「看着能跑其实算的是空价」。

使用：
    from common.db_common import CONN_TRUSTED, CONN_SA, DEFAULT_BACKEND, db_url, _odbc_url, engine
"""
import os
import threading
from urllib.parse import quote_plus
from pydantic import BaseModel, SecretStr, ConfigDict


# 2026-10-16：本文件从项目根迁入 common/。HERE 保留**旧语义 = 项目根**
#（历史调用方一直按项目根使用）；本文件自身目录请用 os.path.dirname(os.path.abspath(__file__))。
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DBSettings(BaseModel):
    """集中管理连接配置；SecretStr 防止密码在日志 / print 里明文出现。

    ★ 2026-10-20：连接串（服务器/库名/驱动/账号/超时）改为读 **config_app.json**
      （见 common/app_config.py，部署级配置单一事实来源）。
      本类只保留「环境变量 → 配置文件 → 内置默认」的优先级拼装与 SecretStr 包装。
      修掉的历史问题：db_seed.py 曾抄了一份连接串且 **UID 与本文件不一致**
      （一边 ljs 一边 sa），属真实事故隐患 —— 现已全网统一到 app_config。"""
    model_config = ConfigDict(frozen=True)

    backend: str = os.environ.get("CAD_BOM_BACKEND", "mssql").strip().lower()
    # 不在源码里放任何真实/兜底密码：连接串的密码统一由 common.app_config 解析。
    # 本字段仅为兼容旧导入保留（已确认无消费方），SecretStr 防止误打印。
    sa_password: SecretStr = SecretStr(os.environ.get("CAD_BOM_SA_PWD", ""))

    @property
    def trusted_conn(self) -> str:
        # ① Windows 集成登录（本机登录首选）；串的具体构成在 app_config 里
        from common.app_config import db_odbc_trusted
        return db_odbc_trusted()

    @property
    def sa_conn(self) -> str:
        # ② SQL 账号登录（备用；密码走 SecretStr，日志里不会明文出现）
        from common.app_config import db_odbc_sa
        return db_odbc_sa()

_settings = DBSettings()

# ============ 连接字符串（SQL Server / ODBC） ============
CONN_TRUSTED = _settings.trusted_conn

# 2026-11-18：CONN_SA 是「备用 SQL 账号」连接串，全仓库**没有消费方**（只在 re-export），
# 但 db_odbc_sa() 在无密码时会抛 RuntimeError，且本行在 import 阶段无条件执行 ——
# 结果：配置 trusted_connection=true（Windows 集成登录）的部署也起不来，
# exe 打包后表现就是「启动即退出」。改为「有密码才拼、无密码留空」，
# 失败原因存 SA_CONN_ERROR，需要 SA 登录时调 db_odbc_sa() 仍会明确报错。
try:
    CONN_SA = _settings.sa_conn
    SA_CONN_ERROR = None
except RuntimeError as _sa_err:          # 仅缺密码这一种情况；其余异常照常抛出
    CONN_SA = ""
    SA_CONN_ERROR = str(_sa_err)


# ============ 后端选择 ============
# mssql（默认，本机集成登录）| raw（直接用环境变量 CAD_BOM_DB_URL 注入的连接串）
# 注：SQLite 离线后端已于 2026-10-06 移除，见本文件顶部说明。
DEFAULT_BACKEND = _settings.backend

_SQLITE_REMOVED_MSG = (
    "SQLite 已从本项目彻底移除（2026-10-20）：主数据全在 SQL Server，离线库拿不到单价、算出来的价不可信。\n"
    "请改用以下任一方式：\n"
    "  1) 直接连本机 SQL Server（默认）：不要设置 CAD_BOM_BACKEND；\n"
    "  2) 指定其它实例：set CAD_BOM_ODBC=DRIVER={ODBC Driver 18 for SQL Server};SERVER=...;DATABASE=...\n"
    "  3) 运维注入完整连接串：set CAD_BOM_BACKEND=raw 且 set CAD_BOM_DB_URL=mssql+pyodbc://..."
)


# ============ 函数 ============
def _odbc_url(conn_str):
    """ODBC 连接串 → SQLAlchemy URL（用 odbc_connect 原样透传，官方推荐写法）。"""
    return "mssql+pyodbc://?odbc_connect=" + quote_plus(conn_str)


def db_url():
    """返回当前连接串（所有 py 同源于此）。

    优先级：env CAD_BOM_DB_URL(仅 raw 模式) > env CAD_BOM_ODBC > 本机集成登录连接串。
    """
    if DEFAULT_BACKEND == "sqlite":
        raise RuntimeError(_SQLITE_REMOVED_MSG)
    if DEFAULT_BACKEND == "raw":
        return os.environ.get("CAD_BOM_DB_URL") or _odbc_url(CONN_TRUSTED)
    cs = os.environ.get("CAD_BOM_ODBC") or CONN_TRUSTED
    return _odbc_url(cs)


_ENGINE_CACHE = {}
# ★ 2026-11-07 架构审计：FastAPI 的同步路由跑在线程池里，多个请求并发首次调用
#   engine() 时，`_ENGINE_CACHE.get(url) is None` 会同时成立 → 各建一个 create_engine
#   （各带独立连接池、各登录一次 SQL Server）。冷启动瞬间可能开出 N 个池，浪费连接数，
#   与「进程级单例」的设计意图相悖。用双检锁保证同一连接串只建一次。
_ENGINE_LOCK = threading.Lock()


def engine():
    """SQLAlchemy engine 工厂（惰性导入 create_engine，避免本模块 import 阶段就拉 SQLAlchemy）。

    ★★ 2026-11-07 改为**进程级单例**（原来是每次调用都 create_engine）。
      实测：`create_engine` 建的是**新连接池**，`engine().connect()` 必须重新登录 SQL Server
      一次（本机集成登录约 95ms）。列表页一个请求串行调用 3~4 次本函数 → 3~4 次重复登录，
      实测 cProfile 里 `pool._create_connection` 占 /api/history 全部耗时的 55%+，
      SQL 本身只需几 ms。复用同一 engine 后连接走池内 checkout，快到 1ms 级。
      缓存键用连接串本身，env 切换（CAD_BOM_ODBC / CAD_BOM_DB_URL）会自然拿到新 engine，
      不会串库。`pool_pre_ping` 让被服务器断掉的空闲连接自动重连（长驻服务必需）。
    """
    from sqlalchemy import create_engine
    url = db_url()
    eng = _ENGINE_CACHE.get(url)
    if eng is not None:
        return eng
    with _ENGINE_LOCK:
        eng = _ENGINE_CACHE.get(url)          # 双检：等锁期间可能已被别的线程建好
        if eng is None:
            # ★ 2026-11-24（用户实报「为啥超时了」）：默认池是 5 + 溢出 10 = 15 个连接。
            #   页面同时跑 BOM 全量重算 / 32 张图估价 / 物料索引重建时会把 15 个占满，
            #   同一时刻的「产品资料」「物料库」同步拿不到连接，只能排队（等池 30s 抛错
            #   或干脆排到客户端 300s 超时之后）。放宽到 10 + 20，并给排队 60s 上限，
            #   让重同步在页面忙时也能拿到连接，而不是被饿死。
            eng = create_engine(url, pool_pre_ping=True, pool_recycle=3600,
                                pool_size=10, max_overflow=20, pool_timeout=60)
            _ENGINE_CACHE[url] = eng
        return eng


# 对外暴露配置对象（如需在别处读 backend / sa_password 等）
db_settings = _settings


__all__ = [
    "CONN_TRUSTED", "CONN_SA", "DEFAULT_BACKEND",
    "_odbc_url", "db_url", "engine", "HERE", "DBSettings", "db_settings",
]

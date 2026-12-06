# -*- coding: utf-8 -*-
"""file_master —— 文件身份（2026-12-04 用户口径）。

口径：**文件名只是显示，底层一律 file_id**。
  · 前端/接口只出现文件名（`pdf_name`），任何接口都不返回 file_id；
  · 后端内部按 `file_id` 匹配、按 `file_id` 改名 —— 改名不再等于换了一条记录；
  · 旧表继续保留 `pdf_name`（显示 + 兼容老 SQL），另加 `file_id` 列做真正的身份。

为什么不是「文件名当主键」：文件名会重名（`BTT1174大貨圖紙(1)` / `test`）、
会被改名，一旦改名，`bor_structure` / `cad_parse_parts` / `quote_result` 里的
历史行就全部对不上。file_id 在文件第一次进系统时分配，之后只跟着内容走。

用法（唯一入口，别自己写 SQL 认名字）：
    from common import file_key
    fid = file_key.ensure(pdf_name)      # 名字 → id（不存在就登记，幂等）
    rows = ... WHERE file_id=:fid        # 内部匹配一律用它
    file_key.rename(old, new)            # 改名：登记表 + 所有带 file_id 的表一起改
"""
import threading

from sqlalchemy import text

from common.db_common import engine

TABLE = "file_master"
_DDL = """
CREATE TABLE file_master (
    file_id BIGINT IDENTITY(1,1) NOT NULL,
    pdf_name NVARCHAR(255) NOT NULL,
    ext NVARCHAR(16) NULL,
    source NVARCHAR(16) NULL,
    created_at DATETIME2 NOT NULL DEFAULT SYSDATETIME(),
    updated_at DATETIME2 NOT NULL DEFAULT SYSDATETIME(),
    CONSTRAINT pk_file_master PRIMARY KEY (file_id)
)
"""

_LOCK = threading.RLock()
_BY_NAME = {}                 # 名字 → id（进程内缓存；rename 时同步改）
_BY_ID = {}                   # id → 名字
_BOOTED = False


def _n(v):
    return str(v or "").strip()


def _key(v):
    """缓存的键：大小写 + 首尾空白归一。

    库的排序规则是 CI（Chinese_PRC_CI_AS），`BTT1174` 与 `btt1174` 在库里是同一条，
    缓存键也必须归一，否则同一个 id 会挂在两个键上。
    """
    return _n(v).casefold()


def _select_id(n):
    """按名字取 id。永远取最小 id —— 万一历史上有同名多行，也恒定认同一个。"""
    with engine().connect() as c:
        row = c.execute(text(
            "SELECT TOP 1 file_id FROM " + TABLE + " WHERE pdf_name=:n ORDER BY file_id"),
            {"n": n}).first()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------- 建表
def ensure_table():
    try:
        with engine().begin() as c:
            if not c.execute(text(
                    "SELECT 1 FROM sys.tables WHERE name=:t"), {"t": TABLE}).first():
                c.execute(text(_DDL))
            if not c.execute(text(
                    "SELECT 1 FROM sys.indexes WHERE name='uq_file_master_name' "
                    "AND object_id=OBJECT_ID(:t)"), {"t": TABLE}).first():
                c.execute(text(
                    "CREATE UNIQUE INDEX uq_file_master_name ON " + TABLE + "(pdf_name)"))
        return True
    except Exception as e:                                       # noqa: BLE001
        print("[file_key] ensure_table 失败：%r" % (e,))
        return False


def _pdf_tables():
    """所有「带 pdf_name 列」的业务表（file_master 自己除外）。"""
    try:
        with engine().connect() as c:
            return [str(r[0]) for r in c.execute(text(
                "SELECT o.name FROM sys.columns c JOIN sys.objects o "
                "ON o.object_id=c.object_id "
                "WHERE c.name='pdf_name' AND o.type='U' AND o.name<>:self "
                "ORDER BY o.name"), {"self": TABLE}).fetchall()]
    except Exception:                                            # noqa: BLE001
        return []


def _columns(c, table):
    return {str(r[0]) for r in c.execute(text(
        "SELECT c.name FROM sys.columns c WHERE c.object_id=OBJECT_ID(:t)"),
        {"t": table}).fetchall()}


def _attach(table):
    """给一张表补 file_id 列并回填（幂等；只加列，不改任何老列/老 SQL）。"""
    try:
        with engine().begin() as c:
            if table == TABLE:
                return
            if "file_id" not in _columns(c, table):
                c.execute(text("ALTER TABLE " + table + " ADD file_id BIGINT NULL"))
            c.execute(text(
                "UPDATE t SET t.file_id = m.file_id FROM " + table + " t "
                "JOIN " + TABLE + " m ON m.pdf_name = t.pdf_name "
                "WHERE t.file_id IS NULL"))
            if not c.execute(text(
                    "SELECT 1 FROM sys.indexes WHERE name=:i AND object_id=OBJECT_ID(:t)"),
                    {"i": "ix_%s_fileid" % table, "t": table}).first():
                c.execute(text("CREATE INDEX ix_%s_fileid ON %s(file_id)" % (table, table)))
    except Exception as e:                                       # noqa: BLE001
        print("[file_key] attach %s 失败：%r" % (table, e))


def _register_missing():
    """把老数据里出现的文件名全部登记进 file_master（只在首次启动做）。"""
    for t in _pdf_tables():
        try:
            with engine().begin() as c:
                c.execute(text(
                    "INSERT INTO " + TABLE + " (pdf_name) "
                    "SELECT DISTINCT t.pdf_name FROM " + t + " t "
                    "WHERE LTRIM(RTRIM(ISNULL(t.pdf_name,'')))<>'' "
                    "AND NOT EXISTS (SELECT 1 FROM " + TABLE + " m "
                    " WHERE m.pdf_name = t.pdf_name)"))
        except Exception as e:                                   # noqa: BLE001
            print("[file_key] 登记 %s 失败：%r" % (t, e))


def bootstrap():
    """首启一次：登记历史名字 + 给所有带 pdf_name 的表补 file_id 并回填。

    幂等：列已存在就只补空值；表结构小（各表千行级），一次跑完后续只读缓存。
    """
    global _BOOTED
    if _BOOTED:
        return True
    with _LOCK:
        if _BOOTED:
            return True
        if not ensure_table():
            return False
        try:
            with engine().connect() as c:
                n = int(c.execute(text("SELECT COUNT(*) FROM " + TABLE)).scalar() or 0)
            for t in _pdf_tables():
                _attach(t)
            # 每次启动都补登记（幂等）：新模块/新表带来的名字也立刻有 id，
            # 不让任何一个文件名只存在业务表里、在登记表里查不到。
            _register_missing()
            if n == 0:
                print("[file_key] file_master 首次建立")
        except Exception as e:                                   # noqa: BLE001
            print("[file_key] bootstrap 失败：%r" % (e,))
            return False
        _BOOTED = True
        return True


# ---------------------------------------------------------------- 名字 ↔ id
def ensure(name):
    """名字 → file_id。**同名永远同一个 id**（幂等；跨进程/并发靠唯一索引兜底）。"""
    n = _n(name)
    if not n:
        return 0
    k = _key(n)
    fid = _BY_NAME.get(k)
    if fid:
        return fid
    bootstrap()
    with _LOCK:
        fid = _BY_NAME.get(k) or 0
        if fid:
            return fid
        try:
            fid = _select_id(n)
            if not fid:
                try:
                    with engine().begin() as c:
                        c.execute(text("INSERT INTO " + TABLE + " (pdf_name) VALUES (:n)"),
                                  {"n": n})
                except Exception:                                # noqa: BLE001
                    pass                                         # 撞唯一键 = 别人刚建好，重查即可
                fid = _select_id(n) or _select_id(n)             # 读写分离/脏读兜底，重查一次
        except Exception as e:                                   # noqa: BLE001
            print("[file_key] ensure(%r) 失败：%r" % (n, e))
            return 0
        if fid:
            _BY_NAME[k] = fid
            _BY_ID[fid] = n
        return fid


def id_of(name):
    """只查不建：名字已登记才有 id，没有返回 0。"""
    n = _n(name)
    if not n:
        return 0
    k = _key(n)
    if k in _BY_NAME:
        return _BY_NAME[k]
    bootstrap()
    try:
        fid = _select_id(n)
    except Exception:                                            # noqa: BLE001
        return 0
    if not fid:
        return 0
    _BY_NAME[k] = fid
    _BY_ID[fid] = n
    return fid


def name_of(file_id):
    """id → 名字（前端只认名字，id 不出接口）。"""
    try:
        fid = int(file_id or 0)
    except (TypeError, ValueError):
        return ""
    if fid <= 0:
        return ""
    if fid in _BY_ID:
        return _BY_ID[fid]
    bootstrap()
    try:
        with engine().connect() as c:
            row = c.execute(text("SELECT pdf_name FROM " + TABLE + " WHERE file_id=:i"),
                            {"i": fid}).first()
    except Exception:                                            # noqa: BLE001
        return ""
    if not row:
        return ""
    nm = str(row[0] or "")
    _BY_ID[fid] = nm
    _BY_NAME[_key(nm)] = fid
    return nm


def rename(old, new):
    """改名：登记表 + 所有带 file_id 的表按 id 一起改 → 历史行一条不丢。

    返回 True/False（新名字已被别的文件占用时拒绝，避免两条记录并成一条）。
    """
    o, nw = _n(old), _n(new)
    if not o or not nw or _key(o) == _key(nw):
        return False
    fid = ensure(o)
    if not fid:
        return False
    if id_of(nw):
        return False                                             # 新名字已存在
    try:
        with engine().begin() as c:
            c.execute(text("UPDATE " + TABLE + " SET pdf_name=:n, updated_at=SYSDATETIME() "
                           "WHERE file_id=:f"), {"n": nw, "f": fid})
        for t in _pdf_tables():
            if t == TABLE:
                continue
            try:
                with engine().begin() as c:
                    has_fid = "file_id" in _columns(c, t)
                    if has_fid:
                        c.execute(text("UPDATE " + t + " SET pdf_name=:n "
                                       "WHERE file_id=:f"), {"n": nw, "f": fid})
                    c.execute(text("UPDATE " + t + " SET pdf_name=:n "
                                   "WHERE pdf_name=:o"), {"n": nw, "o": o})
            except Exception as e:                               # noqa: BLE001
                print("[file_key] rename %s 失败：%r" % (t, e))
    except Exception as e:                                       # noqa: BLE001
        print("[file_key] rename 失败：%r" % (e,))
        return False
    _BY_NAME.pop(_key(o), None)
    _BY_NAME[_key(nw)] = fid
    _BY_ID[fid] = nw
    return True


def merge(src, dst):
    """同一个文件被登记成两个名字时，把 src 并进 dst（保留 dst 的 id）。

    用途：`xx.dwg` 与 `xx`、`xx(1)` 与 `xx` 这种「一份图纸两个名字」的收敛。
    src 的所有业务行按 id 改到 dst、名字统一成 dst，然后 src 的登记行删除。
    返回并入的行数（0 表示没做：名字相同 / 有一方不存在）。不可逆，调用方负责确认。
    """
    s, d = _n(src), _n(dst)
    if not s or not d or _key(s) == _key(d):
        return 0
    fs, fd = id_of(s), ensure(d)
    if not fs or not fd or fs == fd:
        return 0
    moved = 0
    try:
        for t in _pdf_tables():
            if t == TABLE:
                continue
            try:
                with engine().begin() as c:
                    if "file_id" in _columns(c, t):
                        moved += int(c.execute(text(
                            "UPDATE " + t + " SET file_id=:d, pdf_name=:dn WHERE file_id=:s"),
                            {"s": fs, "d": fd, "dn": d}).rowcount or 0)
                    moved += int(c.execute(text(
                        "UPDATE " + t + " SET pdf_name=:dn, file_id=:d WHERE pdf_name=:sn"),
                        {"sn": s, "d": fd, "dn": d}).rowcount or 0)
            except Exception as e:                               # noqa: BLE001
                print("[file_key] merge %s 失败：%r" % (t, e))
        with engine().begin() as c:
            c.execute(text("DELETE FROM " + TABLE + " WHERE file_id=:f"), {"f": fs})
    except Exception as e:                                       # noqa: BLE001
        print("[file_key] merge 失败：%r" % (e,))
        return 0
    _BY_NAME.pop(_key(s), None)
    _BY_ID.pop(fs, None)
    _BY_NAME[_key(d)] = fd
    _BY_ID[fd] = d
    return moved


def reset_cache():
    """测试/换库用：清进程内缓存并允许再次 bootstrap。"""
    global _BOOTED
    with _LOCK:
        _BY_NAME.clear()
        _BY_ID.clear()
        _BOOTED = False


__all__ = ["TABLE", "ensure_table", "bootstrap", "ensure", "id_of", "name_of",
           "rename", "merge", "reset_cache"]

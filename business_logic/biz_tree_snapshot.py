# -*- coding: utf-8 -*-
"""biz_tree_snapshot —— 树接口响应的库内快照（2026-12-02）。

背景：`/api/cad_parse_parts/tree` 的响应只有两种归宿 —— 命中进程内/Redis 缓存，
或者整棵树重算（本机 1.5~3s，数据库跨机后十几秒），直接撞穿前端 30s 超时。
而缓存是易失的：服务一重启、Redis 一清空，就又回到重算。

用户口径：「树形 BOM 就是已有数据在数据库」—— 那就把已经算出来的响应本身也落库。
签名（行数 + MAX(updated_at) + 记录版本 + 图片清单 + 订单号 + 规则文件 mtime）
不变就直接回这一份，永远不再重算；数据一变签名跟着变，自然回落到重算，
重算完再覆盖快照。

与 `biz_cache` 同一序列化口径（`json.dumps(..., default=str)`），
所以读回来的结构与原来缓存命中时完全一致，前端零改动。
"""
import json

from sqlalchemy import text

_TABLE = "bom_tree_snapshot"
_ready = False


def _ensure(c):
    """惰性建表：一张图纸一行，签名 + 响应体。"""
    global _ready
    if _ready:
        return
    c.execute(text(
        "IF OBJECT_ID('" + _TABLE + "') IS NULL "
        "CREATE TABLE " + _TABLE + " ("
        " pdf_name NVARCHAR(255) NOT NULL PRIMARY KEY,"
        " sig NVARCHAR(200) NOT NULL,"
        " payload NVARCHAR(MAX) NOT NULL,"
        " updated_at DATETIME NOT NULL DEFAULT GETDATE())"))
    _ready = True


def load(pdf_name, sig):
    """签名一致就返回持久化的响应 dict；否则 None（调用方回落重算）。"""
    from common import master_crud as _mc
    if not pdf_name or not sig:
        return None
    try:
        with _mc.engine().begin() as c:
            _ensure(c)
            row = c.execute(text(
                "SELECT TOP 1 sig, payload FROM " + _TABLE + " WHERE pdf_name=:k"),
                {"k": pdf_name}).mappings().first()
        if not row or str(row["sig"] or "") != str(sig):
            return None
        return json.loads(row["payload"])
    except Exception as e:                                        # noqa: BLE001
        print("[树快照] 读取失败（回落重算）：%r" % (e,))
        return None


def save(pdf_name, sig, payload):
    """把刚算好的响应落库（覆盖）。失败只打日志，不影响本次响应。"""
    from common import master_crud as _mc
    if not pdf_name or not sig or not isinstance(payload, (dict, list)):
        return False
    try:
        raw = json.dumps(payload, ensure_ascii=False, default=str)
        with _mc.engine().begin() as c:
            _ensure(c)
            cur = c.execute(text(
                "UPDATE " + _TABLE + " SET sig=:s, payload=:p, updated_at=GETDATE() "
                "WHERE pdf_name=:k"), {"k": pdf_name, "s": str(sig), "p": raw})
            if not cur.rowcount:
                c.execute(text(
                    "INSERT INTO " + _TABLE + " (pdf_name, sig, payload, updated_at) "
                    "VALUES (:k, :s, :p, GETDATE())"),
                    {"k": pdf_name, "s": str(sig), "p": raw})
        return True
    except Exception as e:                                        # noqa: BLE001
        print("[树快照] 写入失败（不影响本次响应）：%r" % (e,))
        return False


def drop(pdf_name=""):
    """显式清除快照。签名机制已能自然失效，这里只给「强制重算」用。"""
    from common import master_crud as _mc
    try:
        with _mc.engine().begin() as c:
            _ensure(c)
            if pdf_name:
                c.execute(text("DELETE FROM " + _TABLE + " WHERE pdf_name=:k"),
                          {"k": pdf_name})
            else:
                c.execute(text("DELETE FROM " + _TABLE))
        return True
    except Exception as e:                                        # noqa: BLE001
        print("[树快照] 清除失败：%r" % (e,))
        return False

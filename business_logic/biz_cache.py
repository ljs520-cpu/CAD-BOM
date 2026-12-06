# -*- coding: utf-8 -*-
"""biz_cache —— 缓存封装（2026-11-07）。

小型业务部署：Redis 优先，连不上自动降级到内存字典。
接口和原来的内存缓存一致，业务代码不用大改。
"""
import json

try:
    import redis
    _REDIS_AVAILABLE = True
except ImportError:
    _REDIS_AVAILABLE = False


# 内存降级用
_memory_cache = {}
_redis_client = None
_redis_down = False  # 断路器：本进程内 Redis 不可用期间不再建连，避免坏对象复用重复阻塞

# P0 T0.4/T0.5：把 record 缓存登记到统一门面的元信息表（只登记，不改读写路径）。
#   方案 1.5 要求五级缓存都能查到「键 / 命名空间 / TTL / 失效触发 / 是否跨进程」。
from common.cache_registry import register_meta as _register_meta

_register_meta(
    "rec", layer="record", owner="business_logic.biz_cache",
    ttl=300, max_size=None, cross_process=True,
    invalidate_on=("图纸内容哈希变更", "force 强制重跑", "手动清除标准 BOM"),
    implementation="Redis(RESP2, 本地 6379) 优先 + 进程内存降级；断路器 _redis_down",
    note="键 rec:{key}；TTL 300s 由写入侧控制，读侧不续期",
)


def _get_redis():
    """懒加载 Redis 连接，连不上就返回 None。"""
    global _redis_client, _redis_down
    if not _REDIS_AVAILABLE or _redis_down:
        return None
    if _redis_client is not None:
        return _redis_client
    try:
        # 小型业务：默认本地 6379，无密码
        _redis_client = redis.Redis(
            host="127.0.0.1",
            port=6379,
            db=0,
            decode_responses=True,
            protocol=2,  # 本地 Redis 5.x 不支持 RESP3 HELLO 握手，固定 RESP2
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        _redis_client.ping()
        return _redis_client
    except Exception:
        # 关键：清掉坏对象并标记不可用，下次不再复用坏连接重复阻塞
        _redis_client = None
        _redis_down = True
        return None


def cache_get(key: str):
    """读缓存，返回 (sig, ts, payload) 或 None。"""
    r = _get_redis()
    if r:
        try:
            raw = r.get(f"rec:{key}")
            if raw:
                return json.loads(raw)
        except Exception:
            pass
    # 降级到内存
    return _memory_cache.get(key)


def cache_set(key: str, sig: str, ts: float, payload, ttl: int = 300):
    """写缓存，带 TTL。"""
    data = [sig, ts, payload]
    r = _get_redis()
    if r:
        try:
            r.setex(f"rec:{key}", ttl, json.dumps(data, ensure_ascii=False, default=str))
            return
        except Exception:
            pass
    # 降级到内存
    _memory_cache[key] = tuple(data)


def cache_delete(key: str):
    """删缓存。"""
    r = _get_redis()
    if r:
        try:
            r.delete(f"rec:{key}")
        except Exception:
            pass
    # 降级到内存
    _memory_cache.pop(key, None)


def cache_stats():
    """看缓存状态（调试用）。"""
    r = _get_redis()
    return {
        "backend": "redis" if r else "memory",
        "redis_available": _REDIS_AVAILABLE,
        "memory_keys": len(_memory_cache),
    }

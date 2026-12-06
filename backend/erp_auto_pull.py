# -*- coding: utf-8 -*-
"""ERP 主数据自动拉取（后台定时任务，2026-11-21 用户口径）。

用户口径：「做个定时任务，在后台五分钟自动拉取，然后页面显示最新数据时间」。

口径与约束（照抄前端「📥 拉取ERP」弹窗的顺序，不另立一套）：
  单位 → 分类 → 颜色 → 产品 → 部件资料 → 部件分类库 → 工序 → 物料 → 模板，逐张串行；每张的结果都留痕，
  页面能看到「上次拉取时间 + 成功几项 / 共几项」。

设计要点：
  · 跑的是**服务自己的 HTTP 接口**（127.0.0.1:端口），与用户手点按钮完全同一条链路
    —— 不复制业务代码、不改同步逻辑，谁改接口这里自动跟上；
  · 状态落 `data/erp_auto_pull.json`（原子写）：页面/接口都从这里读，进程重启不清零；
  · 单线程 + 运行中互斥：上一轮没跑完不会叠加第二轮（ERP 侧不被打爆）；
  · 失败只记录不退出：某一次 ERP 连不上不影响下一轮；
  · 每次运行写一行日志（[ERP自动] 起止/耗时/逐项结果），排查有据。
"""
import json
import os
import threading
import time
import traceback

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(HERE, "data")
STATE_PATH = os.path.join(STATE_DIR, "erp_auto_pull.json")

DEFAULT_INTERVAL = 300          # 5 分钟
MIN_INTERVAL = 60               # 最短 1 分钟，防止手滑改成 0 把 ERP 打爆

# ★ 2026-11-24：跨进程互斥文件锁（见 _cross_proc_acquire 的说明）
RUN_LOCK = os.path.join(STATE_DIR, "erp_auto_pull.run")
RUN_LOCK_STALE = 900            # 锁文件超过 15 分钟未更新，视为上一个实例已死，可回收
STEP_TIMEOUT = 600              # 单步 HTTP 超时：产品/物料要并发打几十个 ERP 分片，300s 不够

# 拉取顺序与前端 ES_META 一致（改前端顺序要同步这里）
PULLS = [
    {"key": "unit", "name": "单位", "steps": [
        {"label": "单位别名表", "method": "POST", "path": "/api/unit/sync", "body": {"force": False}},
        {"label": "ERP 单位字典", "method": "GET", "path": "/api/erp/sync_units"},
    ]},
    {"key": "sort", "name": "分类", "steps": [
        {"label": "产品类别", "method": "POST", "path": "/api/goods-sort/sync", "body": {"force": False}},
    ]},
    # ★ 2026-11-25：颜色字典（COP011_FrmClr / COPM_ClrMst）—— 产品/物料/部件都带颜色列，
    #   放在它们之前拉，落库后界面选色直接用本地 erp_dict_color。
    {"key": "color", "name": "颜色", "steps": [
        {"label": "ERP 颜色字典", "method": "GET", "path": "/api/erp/sync_colors"},
    ]},
    {"key": "goods", "name": "产品", "steps": [
        {"label": "产品资料", "method": "GET", "path": "/api/erp/sync_goods?goods_type=1"},
    ]},
    # ★ 2026-12-03（用户实报「少同步了部件资料的」）：部件资料单列一步。
    #   旧版「产品」一步默认带 1/2/3，状态全记在「产品」名下；部件有没有拉、
    #   拉了多少都看不见。现在产品 1 / 部件 3 / 部件分类库 A 分开，各自留痕。
    {"key": "part", "name": "部件资料", "steps": [
        {"label": "部件资料 3", "method": "GET", "path": "/api/erp/sync_goods?goods_type=3"},
    ]},
    # ★ 2026-11-27：部件分类库（fGoodsType=A）默认不在 sync_goods 的 1/2/3 里，
    #   单独一步显式拉；前端「部件分类库」同步按钮走同一条接口。
    {"key": "partlib", "name": "部件分类库", "steps": [
        {"label": "部件分类库 A", "method": "GET", "path": "/api/erp/sync_goods?goods_type=A"},
    ]},
    {"key": "proc", "name": "工序", "steps": [
        {"label": "工序库", "method": "POST", "path": "/api/process/sync", "body": {"force": False}},
        {"label": "ERP 制程", "method": "POST", "path": "/api/routing/sync", "body": {"force": False}},
    ]},
    {"key": "material", "name": "物料", "steps": [
        {"label": "物料库", "method": "POST", "path": "/api/material/sync", "body": {"force": False}},
    ]},
    # ★ 2026-11-23：BOM 模板（ERP BOM091_FrmBOMTemplateMng / Mst）。
    #   体量小、变动少，放在整轮末尾；与前端「📥 拉取ERP」的「模板」组同一条接口。
    {"key": "template", "name": "模板", "steps": [
        {"label": "BOM模板", "method": "POST", "path": "/api/bom-template/sync", "body": {"force": False}},
    ]},
]

_lock = threading.RLock()
_running = threading.Event()     # 一轮正在跑
_stop = threading.Event()
_thread = None
_state_cache = None


# ----------------------------- 状态读写 -----------------------------
def _now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _base_state():
    return {
        "enabled": True,
        "interval_sec": DEFAULT_INTERVAL,
        "last_run": "",              # 上次拉取完成时间
        "last_start": "",
        "last_ok": None,             # True/False/None(还没跑过)
        "last_seconds": 0,
        "last_items": [],            # [{key,name,ok,seconds,steps:[{label,ok,msg,count}]}]
        "last_error": "",
        "next_run": "",
        "runs": 0,
    }


def _load_state():
    global _state_cache
    with _lock:
        if _state_cache is None:
            st = _base_state()
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    disk = json.load(f) or {}
                if isinstance(disk, dict):
                    for k, v in disk.items():
                        if k in st:
                            st[k] = v
            except FileNotFoundError:
                pass
            except Exception as e:                     # noqa: BLE001 状态文件坏了按默认起步，不阻断服务
                print("[ERP自动] 状态文件读取失败，按默认起步：%s: %s" % (type(e).__name__, e), flush=True)
            _state_cache = st
        return dict(_state_cache)


def _save_state(**kw):
    """原子写：tmp + os.replace，半个文件永远不会被读到。"""
    global _state_cache
    with _lock:
        st = _load_state()
        st.update(kw or {})
        _state_cache = dict(st)
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            tmp = STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False, indent=1)
            os.replace(tmp, STATE_PATH)
        except Exception as e:                         # noqa: BLE001 写不了盘不影响下次运行
            print("[ERP自动] 状态写盘失败：%s: %s" % (type(e).__name__, e), flush=True)
    return st


# ----------------------------- 拉取 -----------------------------
def _port():
    try:
        from common.config_overlay import WEB_PORT
        return int(WEB_PORT)
    except Exception:                                  # noqa: BLE001
        try:
            return int(os.getenv("WEB_PORT", "") or 8011)
        except Exception:                              # noqa: BLE001
            return 8011


def _msg_of(r):
    """与前端 esMsg 同口径：取一条人能看懂的结论。"""
    if not isinstance(r, dict):
        return "无返回" if r is None else str(r)[:80]
    t = r.get("message") or r.get("msg") or r.get("hint") or r.get("error") or ""
    if r.get("throttled") and not t:
        t = "操作太频繁，请稍后重试"
    if not t:
        t = "完成"
    if r.get("count") is not None:
        t += " · %s 条" % r.get("count")
    elif r.get("inserted") is not None:
        t += " · 新增 %s" % r.get("inserted")
        if r.get("updated") is not None:
            t += " / 更新 %s" % r.get("updated")
    # 2026-11-23：页面「日志」要能看到完整失败原因（ERP 断连时常带排查步骤），
    # 原来截到 200 字会在关键处断掉；这里放宽到 1200，仍保留现状文件不会无限膨胀。
    return str(t)[:1200]


def _ok_of(r):
    return isinstance(r, dict) and bool(r) and r.get("ok") is not False \
        and not r.get("error") and not r.get("throttled")


def _cross_proc_acquire():
    """跨进程互斥：同一时刻只允许一个后端实例跑自动拉取。

    为什么加（2026-11-24 实测）：Windows 下 run_server 的 pid_alive 用的是
    os.kill(pid, 0) —— CPython 在 Windows 上会走 TerminateProcess，既判断不准也
    有副作用，结果同一台机器上并存了两份看门狗 + 两份 web_gui。两份都起了
    5 分钟定时器，同时打同一批表和 ERP：一轮里「产品」「物料」两步各卡满 300s
    客户端超时（`完成 612.0s · 失败 2/6`），连轻量的模板同步都从 0.11s 慢到 10.24s。
    这里用独占文件当锁，拿不到就跳过本轮（并按 skipped 记录，不乱报失败）。
    """
    try:
        if os.path.exists(RUN_LOCK):
            if time.time() - os.path.getmtime(RUN_LOCK) < RUN_LOCK_STALE:
                return False
            os.remove(RUN_LOCK)                     # 残留锁，上一个实例已经不在了
        with open(RUN_LOCK, "x", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except FileExistsError:
        return False
    except Exception as e:                          # noqa: BLE001 锁本身出错不阻断拉取
        print("[ERP自动] 跨进程锁不可用（继续执行）：%s: %s" % (type(e).__name__, e), flush=True)
        return True


def _cross_proc_release():
    """只删自己写的锁，别把别的实例的锁删了。"""
    try:
        if os.path.exists(RUN_LOCK):
            with open(RUN_LOCK, encoding="utf-8") as f:
                if (f.read() or "").strip() == str(os.getpid()):
                    os.remove(RUN_LOCK)
    except Exception:                               # noqa: BLE001
        pass


def _run_once(reason="timer"):
    """跑一轮全量拉取。返回 state。运行中重复调用直接跳过（不叠加）。"""
    if not _running.is_set():
        _running.set()
    else:
        st = _load_state()
        st["skipped"] = True
        return st
    if not _cross_proc_acquire():
        _running.clear()
        print("[ERP自动] 另一个后端实例正在拉取，本轮跳过（%s）" % reason, flush=True)
        st = _load_state()
        st["skipped"] = True
        return st

    import requests                                    # 项目既有依赖；放函数内避免启动期 import 抖动

    base = "http://127.0.0.1:%d" % _port()
    t0 = time.time()
    _save_state(last_start=_now_str(), running=True)
    print("[ERP自动] 开始拉取（%s）" % reason, flush=True)
    items, err = [], ""
    try:
        with requests.Session() as s:
            for grp in PULLS:
                g0 = time.time()
                steps, ok_all = [], True
                for stp in grp["steps"]:
                    t1 = time.time()
                    try:
                        # ★ 2026-11-24（用户实报「为啥超时了」）：原来固定 300s。
                        #   产品/物料这两步要并发打几十个 ERP 分片，ERP 变慢时段会被
                        #   拖过 300s（服务端还在跑，客户端先断 → 误判失败）。放宽到 600s。
                        if stp["method"] == "GET":
                            r = s.get(base + stp["path"], timeout=STEP_TIMEOUT)
                        else:
                            r = s.post(base + stp["path"], json=stp.get("body") or {}, timeout=STEP_TIMEOUT)
                        try:
                            data = r.json()
                        except Exception:                # noqa: BLE001 非 JSON 响应按文本截断留痕
                            data = {"ok": False, "error": (r.text or "")[:120]}
                        if r.status_code >= 400 and isinstance(data, dict) and not data.get("error"):
                            data["error"] = "HTTP %d" % r.status_code
                        ok = _ok_of(data)
                        steps.append({"label": stp["label"], "ok": ok, "msg": _msg_of(data),
                                      "count": (data or {}).get("count") if isinstance(data, dict) else None,
                                      "seconds": round(time.time() - t1, 2)})
                    except Exception as e:               # noqa: BLE001 单步失败不拖垮整轮
                        steps.append({"label": stp["label"], "ok": False,
                                      "msg": "%s: %s" % (type(e).__name__, e),
                                      "count": None, "seconds": round(time.time() - t1, 2)})
                        ok = False
                    ok_all = ok_all and ok
                items.append({"key": grp["key"], "name": grp["name"], "ok": ok_all,
                              "seconds": round(time.time() - g0, 2), "steps": steps})
    except Exception as e:                               # noqa: BLE001
        err = "%s: %s" % (type(e).__name__, e)
        traceback.print_exc()
    finally:
        secs = round(time.time() - t0, 2)
        if not items and not err:
            err = "未取到任何结果"
        if not items:
            items = [{"key": g["key"], "name": g["name"], "ok": False, "seconds": 0,
                      "steps": [{"label": "未执行", "ok": False, "msg": err or "未执行",
                                 "count": None, "seconds": 0}]} for g in PULLS]
        ok_all = all(i.get("ok") for i in items) and not err
        st = _save_state(last_run=_now_str(), last_ok=ok_all, last_seconds=secs,
                         last_items=items, last_error=err,
                         runs=int(_load_state().get("runs") or 0) + 1,
                         next_run=_fmt(_time_next(_load_state().get("interval_sec"))),
                         running=False)
        bad = [i["name"] for i in items if not i.get("ok")]
        print("[ERP自动] 完成 %.1fs · %s%s" % (secs,
              "全部成功(%d/%d)" % (len(items), len(items)) if ok_all
              else "失败 %d/%d：%s" % (len(bad), len(items), "、".join(bad)),
              ("；异常：" + err) if err else ""), flush=True)
        for i in items:
            for sp in i["steps"]:
                print("   %s %s · %s · %s（%ss）" % ("✅" if sp["ok"] else "⚠",
                      i["name"], sp["label"], sp["msg"], sp["seconds"]), flush=True)
        _cross_proc_release()
        _running.clear()
    return st


def _time_next(interval_sec):
    try:
        iv = int(interval_sec or DEFAULT_INTERVAL)
    except Exception:                                    # noqa: BLE001
        iv = DEFAULT_INTERVAL
    return time.time() + max(MIN_INTERVAL, iv)


def _int_iv(st):
    try:
        return max(MIN_INTERVAL, int(st.get("interval_sec") or DEFAULT_INTERVAL))
    except Exception:                                    # noqa: BLE001
        return DEFAULT_INTERVAL


def _ts(s):
    """'2026-11-21 08:24:51' → epoch；解析不了给 0（当没有）。"""
    try:
        return time.mktime(time.strptime(str(s), "%Y-%m-%d %H:%M:%S"))
    except Exception:                                    # noqa: BLE001
        return 0


def _sleep_until(target, iv):
    """分片睡到 target；期间改间隔立刻按新间隔重算，停用/退出返回 False。"""
    while not _stop.is_set() and time.time() < target:
        _stop.wait(5)
        if _stop.is_set():
            return False
        st = _load_state()
        if not st.get("enabled", True):
            return False
        iv2 = _int_iv(st)
        if iv2 != iv:
            iv = iv2
            target = time.time() + iv
            _save_state(next_run=_fmt(target))
    return not _stop.is_set()


def _fmt(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:                                    # noqa: BLE001
        return ""


# ----------------------------- 线程 -----------------------------
def _loop():
    print("[ERP自动] 定时任务已启动：每 %d 秒拉取一次（改间隔/停用走 /api/erp/auto_pull/config）"
          % DEFAULT_INTERVAL, flush=True)
    while not _stop.is_set():
        try:
            st = _load_state()
            if not st.get("enabled", True):
                _save_state(next_run="")
                _stop.wait(30)
                continue
            iv = _int_iv(st)
            # ★ 服务重启不该把「5 分钟一轮」变成「一启动就跑一轮」：
            #   有历史就按 上次时间 + 间隔 / 磁盘里的 next_run 对齐，到点才跑；
            #   只有从来没跑过（新装/清过状态）才立刻跑一轮。
            if st.get("last_run"):
                target = _ts(st.get("next_run") or "") or (_ts(st.get("last_run")) + iv)
                if target > time.time() + 1:
                    _save_state(next_run=_fmt(target))
                    _sleep_until(target, iv)
                    continue                     # 回到循环顶重新判（停用/改间隔都在那判）
            _run_once("timer")
            nxt = _time_next(_int_iv(_load_state()))
            _save_state(next_run=_fmt(nxt))
            _sleep_until(nxt, _int_iv(_load_state()))
        except Exception as e:                       # noqa: BLE001 线程绝不能死
            print("[ERP自动] 轮询异常（继续下一轮）：%s: %s" % (type(e).__name__, e), flush=True)
            traceback.print_exc()
            _stop.wait(15)


def start():
    """幂等启动（重复调用只会有 1 个线程）。"""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return _thread
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="erp-auto-pull", daemon=True)
        _thread.start()
        return _thread


def stop():
    _stop.set()


def trigger_now():
    """手动触发一次（异步，不阻塞请求）。"""
    t = threading.Thread(target=lambda: _run_once("manual"), name="erp-auto-pull-now", daemon=True)
    t.start()
    return t


# ----------------------------- 对外状态 -----------------------------
def status():
    st = _load_state()
    st["running"] = _running.is_set()
    st["thread_alive"] = bool(_thread and _thread.is_alive())
    st["ok_count"] = sum(1 for i in (st.get("last_items") or []) if i.get("ok"))
    st["total_count"] = len(st.get("last_items") or [])
    st["interval_human"] = "%d 分钟" % (int((st.get("interval_sec") or DEFAULT_INTERVAL) // 60)) \
        if (st.get("interval_sec") or DEFAULT_INTERVAL) >= 60 else "%d 秒" % int(st.get("interval_sec") or 0)
    return st


def set_config(enabled=None, interval_sec=None):
    kw = {}
    if enabled is not None:
        kw["enabled"] = bool(enabled)
    if interval_sec is not None:
        try:
            iv = int(interval_sec)
        except Exception:                            # noqa: BLE001
            raise ValueError("interval_sec 必须是整数秒")
        kw["interval_sec"] = max(MIN_INTERVAL, iv)
    st = _save_state(**kw) if kw else _load_state()
    start()                                          # 幂等：停用后子线程靠 enabled 自己退出本轮循环
    print("[ERP自动] 配置已更新：%s" % json.dumps({k: st.get(k) for k in ("enabled", "interval_sec")},
                                                   ensure_ascii=False), flush=True)
    return status()


def clear_log():
    """清空页面「运行日志」展示的上一轮结果（保留启用状态/间隔/下次时间）。

    不清 ERP 主数据、不改配置；运行中的新一轮结果会重新写回 last_items。
    """
    with _lock:
        _save_state(
            last_run="",
            last_start="",
            last_ok=None,
            last_seconds=0,
            last_items=[],
            last_error="",
            runs=0,
        )
    print("[ERP自动] 运行日志已手工清空", flush=True)
    return status()

"""解析/重建任务的取消上下文（2026-10-21）。

背景：旧实现里 `cancel_event` 只传到了「阶段边界」，VLM 识图（单批可达数分钟）、
LibreDWG 转换子进程、语义层调用等耗时节点根本不检查取消 → 用户点「取消解析」
后要等整段跑完才有反应。

这里用 ContextVar 把当前任务的 threading.Event 带到任意深度（web_api 的 worker
线程里 set，vlm 批并发池线程经 copy_context 继承），内层函数按需
`check_cancelled()`，无需层层改签名。
"""

import contextvars as _cv

_CANCEL_EVENT = _cv.ContextVar("wb_cancel_event", default=None)

CANCEL_MESSAGE = "用户取消了解析"


class CancelSignal(BaseException):
    """取消信号。

    继承 BaseException（不是 Exception）是为了穿透 @retry 的 `except Exception`
    —— 否则取消会被当成普通失败重试 3 次（退避 1s+2s），白白拖慢取消。
    外层（_call_vlm_once / vlm_parse_pages）负责把它转回 InterruptedError。
    """


def set_cancel_event(event):
    """绑定当前上下文的取消事件，返回 token（供 reset）。"""
    return _CANCEL_EVENT.set(event)


def reset_cancel_event(token):
    try:
        _CANCEL_EVENT.reset(token)
    except Exception:                                       # noqa: BLE001
        pass


def current_cancel_event():
    return _CANCEL_EVENT.get()


def is_cancelled():
    ev = _CANCEL_EVENT.get()
    return bool(ev is not None and ev.is_set())


def check_cancelled(message=CANCEL_MESSAGE):
    """已取消 → 抛 InterruptedError（与现有引擎/worker 的取消语义一致）。"""
    if is_cancelled():
        raise InterruptedError(message)


class LinkedEvent:
    """把多个「中止源」合成一个 is_set() 判定（鸭子类型，接口与 threading.Event 一致）。

    ★ 2026-11-09（算法体检 D2）：逐帧 VLM 的 `_call_beat` 有两类中止源——
      ① 用户在界面上点「取消」（任务级 event，由 ContextVar 携带）；
      ② 本帧自己的硬超时 / 放弃等待（帧级 event，只在这次调用内有意义）。
    下层 `vlm_client.chat` 只会看到**一个** cancel_event，所以在这里合成：
    任一为真即「该中止」。合成对象通过 ContextVar 注入工作线程（见
    biz_cad_recognize._call_beat），从而真正让**在途 HTTP 请求**被打断，
    而不是只让主线程「不再等待」、请求本身仍在后台跑成僵尸（旧缺陷）。
    """

    __slots__ = ("_events",)

    def __init__(self, *events):
        self._events = [e for e in events if e is not None]

    def is_set(self):
        return any(e.is_set() for e in self._events)

    def wait(self, timeout=None):
        """与 threading.Event.wait 同义：返回 True 表示已中止。"""
        import time as _t
        _end = None if not timeout else _t.time() + float(timeout)
        while True:
            if self.is_set():
                return True
            if _end is not None and _t.time() >= _end:
                return self.is_set()
            _t.sleep(0.2)

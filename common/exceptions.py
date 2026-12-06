# -*- coding: utf-8 -*-
"""exceptions —— 异常分级基类（P1 T1.5）。

方案 2.4 的三级判定：
  · ``Fatal``    数据不可信 / 落库会污染 / 缺关键输入无法继续 → 中止本轮并上抛
  · ``Degraded`` 单工具 / 单帧失败，有替代路径或可占位继续 → 记录原因，走兜底
  · ``External`` ERP / VLM 等服务不可用 → 按断路器降级，分类上报

本条只提供**分级载体与结构**，不改任何存量 ``except``（T1.6 需按方案 2.5
「先埋点观察一周期再收紧」执行）。使用方式：

    try:
        ...
    except BizFatal:
        raise
    except Exception as e:
        raise BizDegraded("E_DEGR_FRAME", stage="vlm.frame", artifact=img,
                          detail=str(e)) from e

错误码约定 ``E_<级别>_<语义>``，级别段与类一一对应，便于日志按码聚合统计。
"""
from __future__ import annotations

#: 级别 → 错误码前缀
LEVEL_PREFIX = {"fatal": "E_FATAL", "degraded": "E_DEGR", "external": "E_EXT"}

#: 外部依赖失败的分类（方案 2.4「区分网络 / 鉴权 / 服务端错误」）
EXTERNAL_KINDS = ("network", "auth", "server", "timeout", "unknown")


class BizError(Exception):
    """业务异常基类：携带错误码、环节、工件标识与可回溯上下文。

    参数
    ----
    code: 错误码，``E_<级别>_<语义>``，不传则按级别生成缺省码。
    stage: 失败环节（如 ``parse.vlm`` / ``persist.save``），用于日志聚合。
    artifact: 工件标识（图纸名 / 文件路径 / key），便于定位到具体输入。
    detail: 原始错误简述；不要塞完整 traceback。
    extra: 附加结构化上下文（如框号、页码），进 ``as_dict()``。
    """

    level = "fatal"
    default_code = "E_FATAL_UNKNOWN"

    def __init__(self, code: str = "", stage: str = "", artifact: str = "",
                 detail: str = "", extra: dict | None = None):
        self.code = str(code or self.default_code)
        self.stage = str(stage or "")
        self.artifact = str(artifact or "")
        self.detail = str(detail or "")
        self.extra = dict(extra or {})
        super().__init__(self._line())

    def _line(self) -> str:
        bits = [self.code]
        if self.stage:
            bits.append(f"@{self.stage}")
        if self.artifact:
            bits.append(f"[{self.artifact}]")
        if self.detail:
            bits.append(self.detail)
        return " ".join(bits)

    def as_dict(self) -> dict:
        return {
            "level": self.level,
            "code": self.code,
            "stage": self.stage,
            "artifact": self.artifact,
            "detail": self.detail,
            "extra": self.extra,
        }

    def __str__(self) -> str:
        return self._line()


class BizFatal(BizError):
    """致命：数据不可信 / 落库会污染 / 缺关键输入，必须中止本轮。"""

    level = "fatal"
    default_code = "E_FATAL_UNKNOWN"


class BizDegraded(BizError):
    """可降级：单工具 / 单帧失败但可占位继续，产物需标低置信并进缺口清单。"""

    level = "degraded"
    default_code = "E_DEGR_UNKNOWN"


class BizExternal(BizError):
    """外部依赖失败（ERP / VLM 等服务）：按类型降级并分类上报。"""

    level = "external"
    default_code = "E_EXT_UNKNOWN"

    def __init__(self, code: str = "", stage: str = "", artifact: str = "",
                 detail: str = "", extra: dict | None = None, kind: str = "unknown"):
        self.kind = kind if kind in EXTERNAL_KINDS else "unknown"
        super().__init__(code=code or self.default_code, stage=stage,
                         artifact=artifact, detail=detail, extra=extra)
        self.extra.setdefault("kind", self.kind)


def classify(exc: BaseException) -> str:
    """把任意异常归到 ``fatal`` / ``degraded`` / ``external`` 三档。

    只有显式分级过的异常才带级别；未分级一律按 ``fatal`` 处理 ——
    宁可让未知错误显性失败，也不默认当成"可降级"继续跑。
    """
    if isinstance(exc, BizExternal):
        return "external"
    if isinstance(exc, BizDegraded):
        return "degraded"
    if isinstance(exc, BizFatal):
        return "fatal"
    return "fatal"


def report(exc: BaseException, stage: str = "", artifact: str = "",
           sink=print) -> dict:
    """结构化上报一行（不抛）：返回 as_dict()，便于顺手落缺口 / 指标。

    统一格式 ``[错误] <code> <level> @stage [artifact] detail``，
    让日志可按 ``code``/``stage`` 直接聚合，而不是一堆自由文本。
    """
    if isinstance(exc, BizError):
        payload = exc.as_dict()
        payload["stage"] = payload["stage"] or str(stage or "")
        payload["artifact"] = payload["artifact"] or str(artifact or "")
    else:
        payload = {
            "level": classify(exc),
            "code": "E_FATAL_UNCLASSIFIED",
            "stage": str(stage or ""),
            "artifact": str(artifact or ""),
            "detail": f"{type(exc).__name__}: {exc}",
            "extra": {},
        }
    try:
        sink("[错误] %s %s @%s [%s] %s" % (
            payload["code"], payload["level"], payload["stage"] or "-",
            payload["artifact"] or "-", payload["detail"] or "-"))
    except Exception:                        # noqa: BLE001
        # silent-by-design: 上报通道本身失败不得影响主流程
        pass
    return payload

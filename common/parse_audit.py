# -*- coding: utf-8 -*-
"""parse_audit —— 解析结果的**审计容器**（只装、不改数据）。

为什么存在（2026-11-16）
------------------------
`biz_vlm_parse._audit_vlm_vs_bom`（识别结果 vs 明细表原文核对）与 `_sk_validate`
（按技能方法论机检）过去都只 `print`：核对跑了、日志有了，但**结果没有任何出口** ——
不入库、不进 API 响应、前端看不到，于是「结果验证通过率」这类指标根本无法计算，
也无法判断某次解析该不该放行。

本模块只做一件事：把各校验器的输出装成可序列化对象，由编排层（process_one_pdf）
取走挂到 product["audit"] 上。**不做任何数据改写、不落库、不调模型**，
因此它可以被任意调用方复用而不会污染主链。

用法
----
    rep = AuditReport(source="pdf", parse_key="xxx", pages=12, batches=4)
    rep.attach_cross_check(_audit_st)      # _audit_vlm_vs_bom 的返回
    rep.attach_skill_check(sk_res)         # _sk_validate 的返回
    rep.attach_calls(vlm_trace)            # per-call trace（P1-1）
    rep.recompute_verdict()                # pass / warn / fail
    payload = rep.to_dict()
"""

from dataclasses import asdict, dataclass, field


@dataclass
class AuditReport:
    """一次解析的审计快照。字段全部可 JSON 序列化。"""

    source: str = ""                      # pdf / img / cad / xlsx / text
    parse_key: str = ""
    pages: int = 0
    batches: int = 0
    declined_batches: int = 0             # 首轮失败、走了降级的批数
    # {"table_rows":N, "qty":n, "material":n, "missing":n, "total_warn":n}
    cross_check: dict = field(default_factory=dict)
    # {"rows":N, "errors":n, "warns":n, "issues":[...]}
    skill_check: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)   # [{model, thinking, ms, out_chars, path}]
    verdict: str = "pass"                 # pass / warn / fail

    # ---------------------------------------------------------------- 装配
    def attach_cross_check(self, st):
        if isinstance(st, dict) and st:
            self.cross_check = dict(st)
        return self

    def attach_skill_check(self, res):
        """res = biz_skills.validate_output() 的返回（含 stats / issues）。"""
        if not isinstance(res, dict):
            return self
        st = res.get("stats") or {}
        self.skill_check = {
            "rows": int(st.get("rows") or 0),
            "errors": int(st.get("errors") or 0),
            "warns": int(st.get("warns") or 0),
            "issues": (res.get("issues") or [])[:20],
        }
        return self

    def attach_calls(self, trace):
        if trace:
            self.calls = list(trace)[-40:]
        return self

    # ---------------------------------------------------------------- 判定
    def recompute_verdict(self, fail_ratio=0.25, warn_ratio=0.05):
        """通过率判定（阈值可按图纸类型调）。

        · 技能机检有 error（结构性问题，如该外购的编了工序）→ 直接 fail；
        · 与明细表原文的告警占比 ≥ fail_ratio → fail，≥ warn_ratio → warn；
        · 无明细表可核（table_rows=0）→ 不据此判负，只看技能机检。
        """
        rows = max(1, int(self.cross_check.get("table_rows") or 0))
        warn = int(self.cross_check.get("total_warn") or 0)
        err = int(self.skill_check.get("errors") or 0)
        if err:
            self.verdict = "fail"
        elif self.cross_check.get("table_rows"):
            ratio = warn / rows
            self.verdict = ("fail" if ratio >= fail_ratio
                            else "warn" if ratio >= warn_ratio else "pass")
        else:
            self.verdict = "warn" if int(self.skill_check.get("warns") or 0) else "pass"
        return self.verdict

    # ---------------------------------------------------------------- 输出
    def to_dict(self):
        d = asdict(self)
        tb = int((self.cross_check or {}).get("table_rows") or 0)
        d["pass_rate"] = (round(1.0 - int(self.cross_check.get("total_warn") or 0)
                                / max(1, tb), 4) if tb else None)
        d["call_count"] = len(self.calls)
        d["total_ms"] = sum(int(c.get("ms") or 0) for c in self.calls)
        return d


__all__ = ["AuditReport"]

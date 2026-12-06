# -*- coding: utf-8 -*-
"""bom_trace_report —— 运行日志 → 业务追踪报告（2026-11-19）。

用法（项目根下，venv 里跑）：
    python scripts/bom_trace_report.py --latest
    python scripts/bom_trace_report.py logs/run/20261119_153000_parse_亚振.jsonl
    python scripts/bom_trace_report.py --latest --out 自定义路径.md

产物（与 jsonl 同目录）：
    <同名>_报告.md       阶段耗时 / 数据规模 / 变更统计 / 变更明细 / 异常 / 业务正确性检查
    <同名>_变更清单.csv  逐条变更（阶段、对象、变化类型、字段、变更前、变更后），可直接用 Excel 打开核对

判定口径（便于人工判断业务正确性，不做自动改数据）：
    ① 最终部件行数为 0                      → 严重（解析结果为空）
    ② 数量缺失或 <=0 的行数                  → 需核对（算价会按 0 计）
    ③ 单价 <=0 的行数（外购件缺口）           → 需补价
    ④ 单位 / 材料缺失行数                    → 需补主数据
    ⑤ 某一阶段行数骤减（减少 > 20% 且 > 5 行） → 需核对（可能误删/去重过头）
    ⑥ 同阶段同一对象被改多次（>3 次）          → 需核对（规则互相覆盖）
"""

import argparse
import csv
import glob
import json
import os
import sys


def _read(path):
    events, changes = [], []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:                              # noqa: BLE001
                continue
            if rec.get("kind") == "change":
                changes.append(rec)
            else:
                events.append(rec)
    return events, changes


def _fmt(v):
    if v is None:
        return "-"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)[:120]
    return str(v)[:120]


def _brief(d):
    if not isinstance(d, dict):
        return "-"
    return "，".join("%s=%s" % (k, _fmt(v)) for k, v in list(d.items())[:8])


def build_report(jsonl_path):
    events, changes = _read(jsonl_path)
    stem = os.path.splitext(os.path.basename(jsonl_path))[0]
    header = next((e for e in events if e.get("kind") == "header"), {})
    final = next((e for e in events if e.get("kind") == "final"), {})
    stages = [e for e in events if e.get("kind") == "event" and e.get("phase") != "run.finish"]

    lines = []
    lines.append("# 解析追踪报告 · %s" % stem)
    lines.append("")
    lines.append("## 一、总览")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    lines.append("| 运行 ID | %s |" % (header.get("run_id") or "-"))
    lines.append("| 源文件 | %s |" % _fmt((header.get("in_scale") or {}).get("source")))
    lines.append("| 模式 / 参数 | %s |" % _brief(header.get("extra")))
    lines.append("| 开始时间 | %s |" % (header.get("ts") or "-"))
    lines.append("| 结束时间 / 结果 | %s / %s |" % (final.get("ts") or "-", final.get("status") or "-"))
    lines.append("| 总耗时 | %s s |" % (final.get("duration_s") if final.get("duration_s") is not None else "-"))
    lines.append("| 事件数 / 变更数 | %d / %d |" % (len(events), len(changes)))
    if final.get("error"):
        lines.append("| 失败原因 | %s |" % _fmt(final.get("error")))
    lines.append("")

    lines.append("## 二、阶段耗时与数据规模（按发生顺序）")
    lines.append("")
    lines.append("| # | 时间 | 阶段 | 状态 | 耗时(s) | 输入规模 | 输出规模 | 备注 / 异常 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for i, e in enumerate(stages, 1):
        note = _brief(e.get("extra"))
        if e.get("error"):
            note = "**异常**：" + _fmt(e.get("error"))
        lines.append("| %d | %s | %s | %s | %s | %s | %s | %s |" % (
            i, str(e.get("ts") or "")[11:23], e.get("phase") or "-", e.get("status") or "-",
            e.get("duration_s") if e.get("duration_s") is not None else "-",
            _brief(e.get("in_scale")), _brief(e.get("out_scale")), note))
    lines.append("")

    # 变更统计
    by_phase, by_kind = {}, {"added": 0, "removed": 0, "modified": 0}
    fields = {}
    for c in changes:
        p = c.get("phase") or "-"
        d = by_phase.setdefault(p, {"added": 0, "removed": 0, "modified": 0})
        k = c.get("change") or "modified"
        d[k] = d.get(k, 0) + 1
        by_kind[k] = by_kind.get(k, 0) + 1
        if k == "modified":
            f = c.get("field") or "-"
            fields[f] = fields.get(f, 0) + 1
    lines.append("## 三、数据流转变更统计")
    lines.append("")
    lines.append("合计：新增 %d，删除 %d，字段修改 %d" % (
        by_kind.get("added", 0), by_kind.get("removed", 0), by_kind.get("modified", 0)))
    lines.append("")
    if by_phase:
        lines.append("| 阶段 | 新增 | 删除 | 修改 |")
        lines.append("| --- | --- | --- | --- |")
        for p, d in by_phase.items():
            lines.append("| %s | %d | %d | %d |" % (p, d.get("added", 0),
                                                     d.get("removed", 0), d.get("modified", 0)))
        lines.append("")
    if fields:
        lines.append("被改字段分布：" + "，".join("%s×%d" % (k, v) for k, v in
                                               sorted(fields.items(), key=lambda x: -x[1])[:12]))
        lines.append("")

    # 关键变更明细（每阶段最多 30 条，完整见 CSV）
    lines.append("## 四、变更明细（每阶段最多 30 条，完整清单见同名 _变更清单.csv）")
    lines.append("")
    shown = {}
    for c in changes:
        p = c.get("phase") or "-"
        shown.setdefault(p, 0)
        if shown[p] >= 30:
            continue
        shown[p] += 1
        lines.append("- `%s` · **%s** · %s%s → 前 `%s` / 后 `%s`" % (
            p, c.get("change"), c.get("entity"),
            (" · " + c.get("field")) if c.get("field") else "",
            _fmt(c.get("before")), _fmt(c.get("after"))))
    if not changes:
        lines.append("本运行没有记录到数据变更（或变更数为 0）。")
    lines.append("")

    # 异常
    errs = [e for e in events if e.get("status") == "error"]
    lines.append("## 五、异常清单")
    lines.append("")
    if errs:
        for e in errs:
            lines.append("- `%s` · %s · %s" % (e.get("phase"), str(e.get("ts"))[11:23],
                                              _fmt(e.get("error"))))
    else:
        lines.append("无（本运行没有 error 级事件）。")
    lines.append("")

    # 业务正确性检查
    lines.append("## 六、业务正确性检查（人工核对口径）")
    lines.append("")
    checks = []
    final_out = {}
    for e in events:
        if e.get("phase") in ("cad.final", "engine.finish", "parse.persisted"):
            final_out.update(e.get("out_scale") or {})
    rows = final_out.get("rows") or final_out.get("parts") or 0
    if not rows:
        checks.append(("严重", "最终产出部件行数为 0（解析结果为空，界面会显示未识别出部件）"))
    for name, label, level in (("qty_bad", "数量缺失或<=0", "需核对"),
                               ("price_zero", "单价<=0（含外购缺口）", "需补价"),
                               ("unit_missing", "单位缺失", "需补主数据"),
                               ("material_missing", "材料缺失", "需补主数据"),
                               ("no_part_no", "缺件号", "需核对")):
        if final_out.get(name):
            checks.append((level, "%s 的行数：%s" % (label, final_out.get(name))))
    # 阶段行数骤减：只看「前后对比」事件（diff 自带 before/after），
    # 不拿「AI 产出 0 行」这类源计数当阶段规模，避免误报。
    last = None
    for e in stages:
        out = e.get("out_scale") or {}
        if not isinstance(out.get("after"), int) or not isinstance(out.get("before"), int):
            continue
        n = out["after"]
        if last is not None and n < last and (last - n) > max(5, last * 0.2):
            checks.append(("需核对", "%s 后行数从 %d 减到 %d（骤减）" % (e.get("phase"), last, n)))
        last = n
    # 同对象重复修改
    dup = {}
    for c in changes:
        if c.get("change") == "modified":
            k = (c.get("phase"), c.get("entity"))
            dup[k] = dup.get(k, 0) + 1
    over = [(k, v) for k, v in dup.items() if v > 3]
    if over:
        checks.append(("需核对", "同一阶段同一对象被改 >3 次：%s" %
                       "，".join("%s/%s×%d" % (k[0], k[1], v) for k, v in over[:5])))

    if checks:
        lines.append("| 等级 | 结论 |")
        lines.append("| --- | --- |")
        for lv, msg in checks:
            lines.append("| %s | %s |" % (lv, msg))
    else:
        lines.append("全部检查通过：有部件产出、数量/单价/单位/材料无缺失、无阶段骤减、无重复覆盖。")
    lines.append("")
    lines.append("> 说明：本报告只做事实记录与提示，不修改任何业务数据；判定依据见脚本头部注释。")
    return "\n".join(lines) + "\n"


def export_csv(jsonl_path, changes, out_path):
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["输出时间", "阶段", "对象", "变化类型", "变化字段", "变更前", "变更后"])
        for c in changes:
            w.writerow([c.get("ts") or "", c.get("phase") or "", c.get("entity") or "",
                        c.get("change") or "", c.get("field") or "",
                        _fmt(c.get("before")), _fmt(c.get("after"))])


def main(argv=None):
    ap = argparse.ArgumentParser(description="把 logs/run 的 jsonl 生成业务追踪报告")
    ap.add_argument("jsonl", nargs="?", help="jsonl 路径；省略配合 --latest 用最新一份")
    ap.add_argument("--latest", action="store_true", help="取 logs/run 下最新一份 jsonl")
    ap.add_argument("--out", help="报告输出路径（默认 <同名>_报告.md）")
    args = ap.parse_args(argv)

    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "logs", "run")
    path = args.jsonl
    if args.latest or not path:
        files = sorted(glob.glob(os.path.join(root, "*.jsonl")))
        if not files:
            print("logs/run 下没有 jsonl，先跑一次解析再生成报告")
            return 2
        path = files[-1]
    if not os.path.exists(path):
        print("找不到 jsonl：%s" % path)
        return 2

    md = build_report(path)
    out = args.out or (os.path.splitext(path)[0] + "_报告.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write(md)
    _, changes = _read(path)
    csv_path = os.path.splitext(path)[0] + "_变更清单.csv"
    export_csv(path, changes, csv_path)
    print("报告：%s" % out)
    print("变更清单：%s（%d 条）" % (csv_path, len(changes)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

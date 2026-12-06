# -*- coding: utf-8 -*-
"""技能文件化存储（2026-10-26）：把「提示词即技能」升级为标准 Skill 目录结构。

参照 WorkBuddy「构建技能」的规范（SKILL.md + scripts/ + references/ + assets/），
每个技能落成一个目录，解析触发技能时**从磁盘读文件内容注入大模型**——
方法论不再只活在 Python 字符串里，改文件即改技能（重启后生效/缓存按 mtime 即时生效）。

目录布局（项目根/skills/<skill_id>/）：
    SKILL.md                    # frontmatter(name/description/applies/target/expert) + 使用指南
    references/prompt.md        # 完整提示词（触发即注入的正文契约）
    references/method.md        # 方法论正文（_render_method 渲染产物；品类专家）
    scripts/checks.json         # 机检规则（validate_output 运行时按此兜底）
    assets/output_examples.md   # 正例样例（照此风格输出）

单一事实来源的双向约定：
    内存结构（_BUILTIN_SKILLS/_METHODS）是种子 → ensure_skill_files() 生成文件；
    运行期磁盘文件是权威 → apply_file_overrides() 读回覆盖内存副本；
    文件缺失/损坏 → 自动回落内存值并补写文件（自愈，永不因文件问题崩解析）。
"""
import json
import os

__all__ = ["skills_root", "ensure_skill_files", "apply_file_overrides",
           "read_skill_file", "skill_file_paths"]

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 进程内缓存：{abs_path: (mtime, content)} —— 改文件无需重启进程（解析时按 mtime 重读）
_CACHE = {}


def skills_root():
    """技能库根目录：<项目根>/skills/。"""
    return os.path.join(_ROOT, "skills")


def _write(path, text, force=False):
    """幂等写：默认**文件已存在则不动**（磁盘是运行期权威）；force=True 强制以内存重写
    （内容没变仍跳过，保留 mtime）。"""
    try:
        if os.path.exists(path) and not force:
            return
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                if f.read() == text:
                    return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    except Exception:                                        # noqa: BLE001
        pass                                                 # 写失败不阻塞解析（回落内存）


def _frontmatter(s):
    """技能元数据 → SKILL.md frontmatter（简易 key: value，不引 yaml 依赖）。"""
    def esc(v):
        return str(v or "").replace("\n", " ").strip()
    L = ["---",
         "name: %s" % esc(s.get("name")),
         "id: %s" % esc(s.get("id")),
         "applies: %s" % esc(s.get("applies")),
         "target: %s" % esc(s.get("target")),
         "expert: %s" % esc(s.get("expert")),
         "category: %s" % esc(s.get("category"))]
    tags = s.get("tags") or []
    if tags:
        L.append("tags: %s" % ", ".join(str(t) for t in tags))
    L.append("---")
    return "\n".join(L)


def _skill_md(s):
    """SKILL.md：元信息 + 使用指南（对齐 WorkBuddy 构建技能的编辑页结构）。"""
    sid = s.get("id") or ""
    m = s.get("method") or {}
    trigs = s.get("triggers") or []
    req = s.get("required") or []
    L = [_frontmatter(s), "",
         "# %s" % (s.get("name") or sid), "",
         "> %s" % (s.get("description") or ""), "",
         "## 使用指南", ""]
    if trigs:
        L.append("- **何时用**：%s" % "、".join(str(t) for t in trigs))
    if req:
        L.append("- **必须搭配**：%s（缺了会漏成本/漏结构，后端会自动补齐）" % "、".join(req))
    L += ["- **解析目标**：`%s`" % (s.get("target") or "vlm_pages"),
          "- **领域角色**：%s" % (s.get("expert") or s.get("name") or ""), ""]
    if m.get("goal"):
        L += ["## 核心职责", "", m["goal"], ""]
    if m.get("steps"):
        L += ["## 工作流程（按顺序执行）", ""]
        L += ["%d. %s" % (i + 1, x) for i, x in enumerate(m["steps"])]
        L.append("")
    L += ["## 文件说明", "",
          "- `references/prompt.md` —— 完整提示词（触发技能时注入大模型的正文契约）",
          "- `references/method.md` —— 方法论正文（主要原则/决策表/红线/词表，展示与下发同源）",
          "- `scripts/checks.json` —— 输出机检规则（抽完按此程序兜底，违规触发定点复问）",
          "- `assets/output_examples.md` —— 正例样例（照此风格输出）", ""]
    return "\n".join(L)


def write_skill_files(s, render_method, force=False):
    """把一个技能写成本目录（s 含 method dict；render_method=渲染函数）。
    默认只补缺失文件（磁盘权威）；force=True 以内存全量重写（技能编辑保存后同步用）。"""
    sid = str(s.get("id") or "").strip()
    if not sid:
        return []
    base = os.path.join(skills_root(), sid)
    m = s.get("method") or {}
    prompt = s.get("prompt") or ""
    method_md = render_method(m) if (m.get("goal") or m.get("steps") or m.get("sections")) else ""
    checks = m.get("checks") or []
    exs = m.get("examples") or []
    out = []
    _write(os.path.join(base, "SKILL.md"), _skill_md(s), force)
    if prompt:
        _write(os.path.join(base, "references", "prompt.md"),
               prompt if prompt.endswith("\n") else prompt + "\n", force)
        out.append(os.path.join(base, "references", "prompt.md"))
    if method_md:
        _write(os.path.join(base, "references", "method.md"),
               method_md if method_md.endswith("\n") else method_md + "\n", force)
        out.append(os.path.join(base, "references", "method.md"))
    _write(os.path.join(base, "scripts", "checks.json"),
           json.dumps(checks, ensure_ascii=False, indent=2) + "\n", force)
    out.append(os.path.join(base, "scripts", "checks.json"))
    ex_md = ("# 正例样例（照此风格输出）\n\n" +
             ("\n".join("- %s" % x for x in exs) if exs else "（本技能暂无样例）")) + "\n"
    _write(os.path.join(base, "assets", "output_examples.md"), ex_md, force)
    out.append(os.path.join(base, "assets", "output_examples.md"))
    out.append(os.path.join(base, "SKILL.md"))
    return out


def ensure_skill_files(skills, render_method, force=False):
    """补齐技能目录里缺失的文件（幂等；force=True 以内存全量重写）。

    ★ 磁盘权威语义：文件存在 → **绝不覆盖**（用户改的文件就是生效的技能）；
      文件缺失/被删 → 下次 _skills() 自动补写（自愈）。
      将来「技能编辑保存」接口以内存为新版本时传 force=True。
    """
    try:
        for s in skills:
            write_skill_files(s, render_method, force)
    except Exception:                                        # noqa: BLE001
        pass                                                 # 文件化失败不影响解析（回落内存）


def read_skill_file(skill_id, relpath):
    """读技能文件（带 mtime 缓存：运行中改文件即时生效）。读不到返回 None。"""
    sid = str(skill_id or "").strip()
    if not sid:
        return None
    path = os.path.join(skills_root(), sid, *relpath.split("/"))
    try:
        mt = os.path.getmtime(path)
        hit = _CACHE.get(path)
        if hit and hit[0] == mt:
            return hit[1]
        with open(path, "r", encoding="utf-8") as f:
            txt = f.read()
        _CACHE[path] = (mt, txt)
        return txt
    except Exception:                                        # noqa: BLE001
        return None


def skill_file_paths(skill_id):
    """技能的 4 类标准文件相对路径（存在性由 read_skill_file 自行判断）。"""
    return ["SKILL.md", "references/prompt.md", "references/method.md",
            "scripts/checks.json", "assets/output_examples.md"]


def apply_file_overrides(skill):
    """磁盘文件 → 覆盖内存技能副本（原地改 dict）。

    - references/prompt.md   → skill["prompt"]（文本一对一）
    - references/method.md   → skill["_method_md"]（渲染文本，_domain_parts 优先用它）
    - scripts/checks.json    → skill["method"]["checks"]（validate_output 机检同源）
    任何一步读不到/解析失败 → 保留内存值（回落），绝不抛错。"""
    if not isinstance(skill, dict) or not skill.get("id"):
        return skill
    sid = skill["id"]
    p = read_skill_file(sid, "references/prompt.md")
    if p and p.strip():
        skill["prompt"] = p.rstrip("\n")
    md = read_skill_file(sid, "references/method.md")
    if md and md.strip():
        skill["_method_md"] = md.rstrip("\n")
    cj = read_skill_file(sid, "scripts/checks.json")
    if cj:
        try:
            checks = json.loads(cj)
            if isinstance(checks, list) and isinstance(skill.get("method"), dict):
                skill["method"]["checks"] = checks
        except Exception:                                    # noqa: BLE001
            pass
    return skill

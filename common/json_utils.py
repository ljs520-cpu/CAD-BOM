# -*- coding: utf-8 -*-
"""⑤ 通用区 · JSON 容错抽取工具（json_utils）。

模型/VLM 输出 → JSON 的完整容错链。2026-10-20 自 business_logic/biz_vlm_parse.py
拆出为通用区单一事实来源（原 `_extract_json` 及其下游 `_extract_json_strict` /
`_rescue_json_array` / `_salvage_malformed` / `_normalize_zh_punct` / `_loads_loose`
整体迁入本模块，业务侧按「薄包装」委托，**零行为变更**）。

为什么值得单独成模块
==================
模型（尤其思考型）吐 JSON 时高频写坏：全角逗号、缺最外层 `{`、被 max_tokens
截断、数组元素把对象的 `{}` 吞了。严格 `json.loads` 直接拒 → 上层只能整份丢弃
（AI读图「返回非JSON 跳过该组」事故的根因）。本链路按
「严格 → 平衡括号截取 → 截断抢救 → 强力抢救」逐级兜底，宁少几页不整份丢。

历史（2026-10-20，AI读图 17/32 组「返回非JSON」实报）
------------------------------------------------------
病态样本：`{"part_enrich":[{...}]}` 被吐成
`"part_enrich":[ "name":"x"，...`（缺最外层 `{`、全角逗号、在 "processe 处被
截断、数组内裸 kv）。回归见 tests/test_vlm_extract_salvage.py。
"""
import json
import re

# 强力抢救：全角 → 半角结构标点映射（只动 JSON 结构符，业务字符不动）
ZH_TO_ASCII_PUNCT = str.maketrans({
    "，": ",", "：": ":", "；": ";",
    "（": "(", "）": ")", "【": "[", "】": "]",
    "“": '"', "”": '"',
})


def normalize_zh_punct(s):
    """把模型高频混用的**全角 JSON 结构标点**归一为半角（只动结构符，业务字符不动）。
    开思考 / 长输出时模型常把 , : 写成中文全角，json.loads 直接拒。"""
    s = str(s or "")
    return s.translate(ZH_TO_ASCII_PUNCT) if s else s


def loads_loose(s):
    """宽松 json.loads：严格试；失败则去掉 ]/} 前的尾随逗号再试。返回 (list|dict) 或 None。"""
    try:
        d = json.loads(s)
        if isinstance(d, (list, dict)) and d:
            return d
    except Exception:
        pass
    try:
        d = json.loads(re.sub(r",\s*([}\]])", r"\1", s))
        if isinstance(d, (list, dict)) and d:
            return d
    except Exception:
        pass
    return None


def rescue_json_array(text):
    """整段 JSON 解析失败时的「抢救」：把**被截断**的数组补回来。

    多页一次性解析时模型常把输出写到 max_tokens 上限：少了收尾的 `]`、
    甚至最后一个元素只写了一半，此时 json.loads 必然失败 → 上层只能整份丢弃。
    这里按括号平衡扫出**已经写完整的顶层元素**，拼回一个数组返回（宁可少几页也不整份丢）。
    返回 list 表示抢救成功；None 表示实在没救。"""
    if not text:
        return None
    t = re.sub(r"^```(?:json)?", "", text.strip()).strip()
    t = re.sub(r"```$", "", t).strip()
    start = t.find("[")
    if start < 0:
        return None
    depth = 0
    esc = False
    instr = False
    elem = None                       # 当前顶层元素的起始下标
    done = []                         # 已完整闭合的顶层元素
    for i in range(start, len(t)):
        ch = t[i]
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch in "{[":
            if ch == "{" and depth == 1 and elem is None:
                elem = i              # 顶层对象元素开始
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0 and ch == "]":
                break                 # 数组正常闭合（理论上不会走到这步）
            if depth == 1 and ch == "}" and elem is not None:
                done.append(t[elem:i + 1])
                elem = None
    if not done:
        return None
    try:
        arr = json.loads("[" + ",".join(done) + "]")
    except Exception:
        return None
    return arr if isinstance(arr, list) else None


def extract_json_strict(t):
    """严格路径（旧 _extract_json 主体）：整段解析 → 平衡括号截取 → 数组截断抢救。"""
    try:
        return json.loads(t)
    except Exception:
        pass
    start = None; opener = None
    for i, ch in enumerate(t):
        if ch in "{[":
            start, opener = i, ch
            break
    if start is None:
        return None
    closer = "}" if opener == "{" else "]"
    depth = 0
    for i in range(start, len(t)):
        if t[i] == opener:
            depth += 1
        elif t[i] == closer:
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(t[start:i + 1])
                except Exception:
                    # 多半是「输出被 max_tokens 截断」：抢救已写完整的元素，
                    # 宁可少解析几页也不要整份丢（原来这里直接 None → 全量降级重调）
                    return rescue_json_array(t[start:i + 1]) if opener == "[" else None
    return None


def salvage_malformed(s):
    """强力抢救写坏的 JSON → (list|dict) 或 None。治四种病：
      ① 全角 , : 分隔符；② 缺最外层 {（只吐 "key":[...] 片段）；
      ③ 被 max_tokens 截断（括号不闭合）；④ 数组元素把对象的 {} 吞了（裸 "k":"v" 串）。
    作为 extract_json 的最后兜底，尽量捞回已写完整的元素。"""
    s = normalize_zh_punct(str(s or "").strip())
    if not s:
        return None
    # ② 缺最外层 {：文本以 "key": 开头 → 补对象括号（如 "part_enrich":[... ）
    if s[0] not in "[{" and re.match(r'^\s*"[^"]*"\s*:', s):
        s = "{" + s
    if not s or s[0] not in "[{":
        return None
    # 归一后可能已合法
    _d = loads_loose(s)
    if _d is not None:
        return _d
    # ③ 截断：截到最后一个完整顶层结构再补闭锁（数组补 ]；对象补 } / ]}）
    _cands = []
    for _ch in ("}", "]"):
        _i = s.rfind(_ch)
        if _i > 0:
            _head = s[:_i + 1]
            _cands.append(_head + ("]" if s[0] == "[" else "]}"))
            _cands.append(_head + ("]" if s[0] == "[" else "}"))
    _t = s.rstrip().rstrip(",")
    if _t and _t != s and _t[0] in "[{":
        _cands.append(_t + ("]" if _t[0] == "[" else "}"))
    for _c in _cands:
        _d = loads_loose(_c)
        if _d is not None:
            return _d
    # ④ 数组元素丢对象括号：捞出完整 "k":"v" 对，同名 key 再现 = 新元素边界，收拢成对象
    _pairs = re.findall(r'"([^"\\]*)"\s*:\s*"([^"\\]*)"', s)
    if _pairs:
        _objs, _cur, _seen = [], {}, set()
        for _k, _v in _pairs:
            if _k in _seen:                     # 同名 key 再现 = 上一对象收尾、开新对象
                if _cur:
                    _objs.append(_cur)
                _cur, _seen = {}, set()
            _cur[_k] = _v
            _seen.add(_k)
        if _cur:
            _objs.append(_cur)
        if _objs:
            _m = re.match(r'^\s*\{?\s*"([^"]*)"\s*:\s*\[', s)
            if _m:
                return {_m.group(1): _objs}     # 包回 {"key":[...]} 壳
            if s[0] == "[" and len(_pairs) >= 2:
                return _objs                    # 顶层就是裸数组
    return None


def extract_json(text):
    """容错抽取 JSON：先整段解析，失败再按平衡括号截取首个 {...}/[...]，
    仍败则走强力抢救（salvage_malformed：全角标点 / 缺最外层 { / 截断 / 数组丢对象括号）。
    兼容思考模型把推理放 reasoning_content、只在 content 给最终 JSON 的情况。

    ★ 2026-10-20：修 AI读图「返回非JSON 跳过该组」——模型会把
      {"part_enrich":[{...}]} 吐成 `"part_enrich":[ "name":"x"，...` 这类片段
      （缺最外层 {、全角逗号、被 max_tokens 截断、数组元素连对象的 {} 都吞了），
      旧逻辑走到 `return None` 直接判死。现先走严格路径（正常样本零回归），
      失败再交 salvage_malformed 尽量捞回已写完整的元素，宁少几页不整份丢。

    ★★ 2026-11-02 修「合法 JSON 被抢救拆坏 → 整份图纸 0 部件」（用户实报
       M25x25-框架图(250)（加密）.pdf）：上面那段只把 `dict` 当严格路径成功，
       **合法的裸数组**（多页解析的正常形态 `[{...page1...}, {...page2...}]`）
       会被判成「没成功」，继续丢给 salvage_malformed。而 salvage 第一步就是
       normalize_zh_punct —— 它会把**字符串值里面**的中文引号/全角逗号也换成
       半角 `"`，于是 `"evidence":"…标有“总图”，…"` 变成非法 JSON，只能退到
       「裸 kv 收拢」那条兜底路，把嵌套结构压平：
         [{"type":"assembly","data":{"product":…,"assemblies":[…]}}]
           → [{"type":"assembly","evidence":"…标有","product":…}]   ← data 整个没了
       上层 `el.get("data")` 拿到 None → 0 部件 → 「已识别但未覆盖」，
       而且**模型答得越对、中文标点用得越多，越容易被拆坏**（隐蔽性极高）。
       现改成：整段本来就是合法 JSON（dict 或 list）→ 原样返回，绝不进抢救。
       抢救只用于严格路径**解析失败**的畸形输出，行为口径与原设计一致。"""
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"^```(?:json)?", "", t).strip()
    t = re.sub(r"```$", "", t).strip()
    # ① 整段合法（含合法裸数组；loads_loose 还多容忍一处尾随逗号）→ 直接返回，不进抢救
    _whole = loads_loose(t)
    if _whole is not None:
        return _whole
    _d = extract_json_strict(t)
    if isinstance(_d, dict):
        return _d
    # ② 严格路径只拿到**内层数组**（形如 "part_enrich":[{...}] 缺最外层 { 时，
    # 平衡扫描从第一个 [ 起算，把 "part_enrich": 这个键丢了 → 返回 list）
    # 或 None —— 都交强力抢救：缺 { 的补壳回 {"key":[...]}，None 的尽力捞。
    # （走到这里说明整段 json.loads 已失败，确实是畸形输出，不是上面那种误伤。）
    return salvage_malformed(t)

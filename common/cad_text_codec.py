# -*- coding: utf-8 -*-
"""cad_text_codec —— CAD 文字里「非 ASCII 字符」的还原（纯函数，无副作用，零依赖）。

背景（2026-11-16 亚振无锡项目图纸实测）
--------------------------------------
这套图纸的中文**不存汉字**，存的是 AutoCAD 的 Unicode 转义：
    \\A1;\\U+677F\\U+6728\\U+7ED3\\U+5408     → 板木结合
    \\U+5168 \\U+5B9E \\U+6728                → 全 实 木
整份 DXF 里 1146 处这种串。中文图纸大量由「字体不支持 → AutoCAD 自动转义」产生，
设计院交付的 DWG 尤其常见。

不解码的后果（本次实测到的三条）
· 解析层：ezdxf plain_text() 能解大部分，仍有 15/532 条 MTEXT 漏出转义串
  → 图注/材质说明进 BOM 是「\\U+677F\\U+6728」这种垃圾，ERP 匹配全废；
· 渲染层：ezdxf drawing 前端把转义串**当字面字符**画出来 → PNG 上就是
  「01A\\U+7ACB\\U+7762」，视觉模型读到的也是转义串 → 图号/名称全错；
· AI 载荷：提示词里塞的同样是转义串，模型只能猜。

口径
----
只做「还原」，不改语义：除 \\U+XXXX / \\u+XXXX 之外一个字符都不动。
解不出的码位（非法/代理区）留空串而不是抛错 —— 一张图纸可能上万条，不能因此中断。
"""

import re

# \U+XXXX（AutoCAD 标准写法，4~6 位十六进制，大小写都见过）
_UESC = re.compile(r"\\[Uu]\+([0-9A-Fa-f]{4,6})")

# AutoCAD MIF（Multibyte Character Set）写法：\M+2XXXX。
# 台湾/繁体图纸最常见：\M+2A4E9 → Big5 0xA4E9 → 「日」；
# ezdxf plain_text() 会把 \M 前缀吃掉，只剩「+2A4E9」，
# 所以同时兼容裸串。只认「+2 + 4 位十六进制」，不碰普通料号。
_MIF = re.compile(r"(?:\\(?:M|m)\+2|\+2)([0-9A-Fa-f]{4})")

# 孤立代理码位（D800-DFFF）→ 直接删。DWG 里偶见（编码截断/字体替换），
# 一旦漏进文本：hash/JSON/数据库/日志写盘全部抛 UnicodeEncodeError（餐边柜实测）。
_SURROGATES = {i: None for i in range(0xD800, 0xE000)}


def strip_surrogates(s):
    """删除孤立代理码位（保留正常字符，含 emoji 等合法代理对）。"""
    if s is None:
        return ""
    t = str(s)
    if not any(0xD800 <= ord(ch) <= 0xDFFF for ch in t):
        return t
    return t.translate(_SURROGATES)


def has_unicode_escape(s):
    """是否含 CAD 的 \\U+XXXX 转义（供调用方走零开销快路）。"""
    t = str(s or "")
    return "\\U+" in t or "\\u+" in t


def decode_unicode_escapes(s):
    """把 \\U+XXXX（Unicode 码位的转义写法）还原成真字符。

    >>> decode_unicode_escapes(r"\\A1;\\U+677F\\U+6728")   # 格式码 \\A1; 由上层再洗
    '\\A1;板木'
    """
    if s is None:
        return ""
    t = str(s)
    if not has_unicode_escape(t):
        return strip_surrogates(t)

    def _rep(m):
        try:
            _cp = int(m.group(1), 16)
        except Exception:                              # noqa: BLE001
            return m.group(0)
        # 代理区码位（D800-DFFF）单独 chr 出来是半个代理对，写文件/进 JSON 会炸
        if 0xD800 <= _cp <= 0xDFFF:
            return ""
        try:
            return chr(_cp)
        except (ValueError, OverflowError):
            return ""

    return strip_surrogates(_UESC.sub(_rep, t))


def has_mif_escape(s):
    """是否含 AutoCAD MIF 多字节转义（\\M+2XXXX 或裸 +2XXXX）。"""
    return bool(s and _MIF.search(str(s)))


def decode_mif_escapes(s):
    """把 AutoCAD MIF 多字节转义还原成真字符（Big5/CP950 优先，GBK 兜底）。

    繁体图纸实测（BTT1174）：
      \\M+2A4E9\\M+2B4C1 → 「日期」
      \\M+2A9D4\\M+2B455 → 「拉帽」
      \\M+2A9D4\\M+2B455 → 「拉帽」
    未解码时这些串会以「+2A9D4+2B455」进入 BOM，被当成乱码/转义残串整行丢掉，
    明细表行数永远少一截。解不出的码位原样保留，绝不抛错。
    """
    if s is None:
        return ""
    t = str(s)
    if not has_mif_escape(t):
        return strip_surrogates(t)

    def _rep(m):
        code = m.group(1)
        try:
            raw = bytes([int(code[:2], 16), int(code[2:], 16)])
        except (ValueError, IndexError):
            return m.group(0)
        for enc in ("big5", "cp950", "gbk"):
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
        return m.group(0)

    return strip_surrogates(_MIF.sub(_rep, t))


def decode_cad_text(s):
    """CAD 文本还原总入口（Unicode 转义 + MIF 多字节，后续新增编码在此汇总）。"""
    return decode_unicode_escapes(decode_mif_escapes(s))

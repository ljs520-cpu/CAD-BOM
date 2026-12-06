# -*- coding: utf-8 -*-
"""以图搜同款 / 比价找货源（Playwright 驱动 + 平台登录态持久化）。

为什么要这个模块
----------------
BOM 里一行「多层板 / 镜门(右) / 铰链」到底市场上多少钱、有没有更便宜的替代件，
过去只能人工复制尺寸去各平台搜。这里把「一张图 → 各平台同款结果」做成一次调用。

设计取舍（2026-11-27 实测结论）
------------------------------
· **搜索一律 headless=True**：淘宝/京东的图搜页是 JS 动态页，必须跑浏览器；
  但 headless 下 `input[type=file]` + 浮层按钮（`#image-search-upload-button`）
  已实测能完整出结果，因此搜索不再开可见窗口。只有「登录」动作才 headless=False。
· **Scrapling 的分层思路**：能用快速 HTTP 的静态页走 HTTP；需要 JS/上传的页面才走
  headless 动态会话；登录态独立持久化。不是每个请求都拉一个可见浏览器。
· **复用系统 Edge**：本机 `channel="msedge"` 可用（155.x），不额外下载 Chromium。
· **登录态持久化**：每个平台一个独立 user_data_dir（`.cache/sourcing_profiles/<平台>`），
  用户登录一次后长期复用；profile 在、cookie 在，搜索就不必再登。
· **解析宽松化**：三家平台的 DOM 每月都在改，写死选择器必然三天两头坏。
  这里统一用「通用卡片抓取」：抓 a[href] + 邻近文本 + 价格正则 + img，
  抓不到就如实返回 `未解析到结果`，绝不编造价格。
· **不猜**：任何一步失败都带 stage（打开页/上传图/等结果/解析），前端能显示卡在哪。

对外接口（供 web_api 路由复用）
------------------------------
    PLATFORMS                       平台清单（label/home/search/login_url）
    profile_dir(platform)           登录态目录
    is_logged_in(platform)          粗判：profile 里有 Cookies 文件
    open_login(platform, timeout)   有头打开平台首页，等用户登录后关窗（阻塞）
    search(platform, image_path, limit, timeout)  单平台以图搜图 → 结果列表
"""
import json
import os
import re
import sqlite3
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILE_ROOT = os.path.join(HERE, ".cache", "sourcing_profiles")
SHOT_DIR = os.path.join(HERE, ".cache", "sourcing_shots")

# 平台清单：search 是"能上传图片"的入口页；login 是首次登录落地页；
# hosts / img_hosts 决定「用已登录窗口打开原页」与商品图代取的域名白名单。
# ★ 不再写死平台：同一份结构也可以用 config/sourcing_platforms.json 追加（见 _load_platforms）。
_DEFAULT_PLATFORMS = {
    "taobao": {
        "label": "淘宝",
        "home": "https://www.taobao.com/",
        "search": "https://s.taobao.com/search",
        "login": "https://login.taobao.com/member/login.jhtml",
        "note": "拍立淘：上传图后在搜索结果页取同款",
        "hosts": ["taobao.com", "tmall.com"],
        "img_hosts": ["alicdn.com", "taobao.com", "tmall.com", "tbcdn.cn"],
    },
    "jd": {
        "label": "京东",
        "home": "https://www.jd.com/",
        "search": "https://s.jd.com/",
        "login": "https://passport.jd.com/new/login.aspx",
        "note": "京东图搜入口随版本变动，失败会如实回报 stage",
        "hosts": ["jd.com", "3.cn"],
        "img_hosts": ["jd.com", "360buyimg.com"],
    },
    "1688": {
        "label": "1688",
        "home": "https://www.1688.com/",
        "search": "https://s.1688.com/youyuan/index.htm?tab=imageSearch",
        "login": "https://login.1688.com/member/signin.htm",
        "note": "B2B 采购主力；登录后走后台无头搜索，触发验证码会如实回报",
        "hosts": ["1688.com"],
        "img_hosts": ["1688.com", "alicdn.com"],
    },
    "amazon": {
        "label": "亚马逊",
        "home": "https://www.amazon.com/",
        "search": "https://lens.amazon.com/",
        "login": "https://www.amazon.com/ap/signin",
        "note": "国内网络环境下可能不可达，失败会如实回报",
        "hosts": ["amazon.com", "amazon.co.jp"],
        "img_hosts": ["amazon.com", "media-amazon.com", "ssl-images-amazon.com"],
    },
}

# 追加/自定义平台（不改代码）：项目根 config/sourcing_platforms.json
# {"platforms": {"pdd": {"label": "拼多多", "home": "...", "search": "...", "login": "...",
#                        "hosts": ["yangkeduo.com", "pinduoduo.com"], "img_hosts": ["pddpic.com"]}}}
_CFG_PLAT_FILE = os.path.join(HERE, "config", "sourcing_platforms.json")


def _load_platforms():
    base = {k: dict(v) for k, v in _DEFAULT_PLATFORMS.items()}
    try:
        with open(_CFG_PLAT_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
        for k, v in (cfg.get("platforms") or {}).items():
            key = str(k or "").strip()
            if not key or not isinstance(v, dict):
                continue
            merged = dict(base.get(key) or {})
            merged.update(v)
            base[key] = merged
    except FileNotFoundError:
        pass
    except Exception:                                        # noqa: BLE001
        pass
    return base


PLATFORMS = _load_platforms()

_PRICE_RE = re.compile(r"[¥￥]\s*(\d[\d,]{0,5}(?:\.\d{1,2})?)(?![.\d])")
# 导航/营销文案黑名单：淘宝把「购物车 84」这类角标也能被当商品抓，必须先剔掉
_NOISE_WORDS = ("购物车", "登录", "注册", "首页", "收藏", "消息", "客服", "帮助",
                "卖家", "开店", "我的淘宝", "我的订单", "账号", "结算", "优惠券",
                "关注店铺", "全部", "筛选", "排序", "发货地", "品牌", "券后", "领券")
_TITLE_MIN = 6
# 淘宝图搜结果页会混入酒店/机票/旅游广告；只有标题里同时出现家具类词时才保留，
# 避免把「酒店沙发」这种真商品误杀。
_TRAVEL_NOISE = ("酒店", "民宿", "宾馆", "客栈", "门票", "机票", "火车票",
                 "旅游", "度假", "景区")
_PRODUCT_WORDS = ("家具", "沙发", "床", "柜", "桌", "椅", "茶几", "电视柜", "床垫")


def profile_dir(platform):
    d = os.path.join(PROFILE_ROOT, str(platform))
    os.makedirs(d, exist_ok=True)
    return d


# Chromium/Edge 的 cookie 库固定落在这些位置（新版在 Default/Network/ 下）
_COOKIE_REL = ("Default/Network/Cookies", "Default/Cookies", "Network/Cookies", "Cookies")

# 各平台真正代表"已登录"的 cookie 名（离线判据，不启动浏览器）
_SIGN_COOKIES = {
    "taobao": ("cookie2", "_tb_token_", "sgcookie", "_m_h5_tk"),
    "jd": ("thor", "pin", "unick", "pt_key"),
    "1688": ("cookie2", "_tb_token_", "__cn_logon__", "__cn_logon_id__"),
    "amazon": ("session-id", "at-main", "x-main", "sess-at-main"),
}


def _cookie_db(platform):
    """找到 cookie SQLite 文件；找不到返回 None。

    注意：不能用 `os.walk + 深度 break` 去找——`break` 会中断**整个**遍历，
    一旦先钻进 Default/Cache 的第 3 层就再也走不到 Default/Network
    （2026-11-26 用户实报「登录了还显示未登录」根因就是这条）。
    """
    d = profile_dir(platform)
    for rel in _COOKIE_REL:
        p = os.path.join(d, *rel.split("/"))
        if os.path.isfile(p) and os.path.getsize(p) > 0:
            return p
    for root, _dirs, files in os.walk(d):
        for f in files:
            if f.lower() == "cookies":
                p = os.path.join(root, f)
                if os.path.getsize(p) > 0:
                    return p
    return None


def is_logged_in(platform):
    """离线判登录态：读 cookie 库，看该平台"登录特征 cookie"是否已落盘。

    比"profile 目录里有文件"可靠得多，也不启动浏览器。库被浏览器占用读不了时
    退化成"文件存在即可能已登录"，避免误报未登录；判不出来宁可让用户重新登录。
    """
    db = _cookie_db(platform)
    if not db:
        return False
    signs = _SIGN_COOKIES.get(platform) or ()
    try:
        con = sqlite3.connect(db, timeout=3)
        try:
            if not signs:
                n = con.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
                return int(n) >= 3
            q = "SELECT name FROM cookies WHERE name IN (%s)" % ",".join("?" * len(signs))
            names = {str(r[0]) for r in con.execute(q, list(signs)).fetchall()}
            return len(names) >= 2
        finally:
            con.close()
    except Exception:                                        # noqa: BLE001
        return True


def _move_offscreen(ctx, page):
    """把已经打开的窗口强制挪到可视区外。

    为什么不能只靠 `--window-position`：persistent profile 里存了上次窗口位置
    （Preferences 的 window_placement），Edge 启动后会把它恢复回屏幕内，
    命令行参数被覆盖 —— 2026-11-26 用户实报「又弹窗了」就是这个。
    CDP 的 Browser.setWindowBounds 是启动后生效的，能压过 profile 恢复。
    """
    try:
        cdp = ctx.new_cdp_session(page)
        wid = cdp.send("Browser.getWindowForTarget").get("windowId")
        if wid:
            # -2000 已足够移出 1920 宽屏；用 -32000 会被 Windows 裁成 -16000 并把窗口
            # 压成 157×25 的小条（实测），viewport 虽不受影响，但看着很怪也难排查。
            cdp.send("Browser.setWindowBounds", {
                "windowId": wid,
                "bounds": {"left": -2000, "top": 0,
                           "width": 1440, "height": 900, "windowState": "normal"},
            })
        cdp.detach()
        return True
    except Exception:                                        # noqa: BLE001
        return False


def _launch(pw, platform, headless, offscreen=True):
    """持久化上下文：复用系统 Edge + 关掉 automation 特征。

    ★ 2026-11-27 实测：淘宝图搜在 headless=True 下可完整跑通（关键是
      `div#image-search-upload-button` 不是 button，且要等上传完成再点）。
      因此搜索默认 headless，不再用「有头 + 移出屏幕」的折中；后者仍会在
      Windows 任务栏闪一个 Edge 图标，用户实报「又弹窗了」。登录动作才走
      headless=False（`open_login`）。
    """
    args = ["--disable-blink-features=AutomationControlled",
            "--no-first-run", "--no-default-browser-check"]
    if not headless and offscreen:
        args += ["--window-position=-32000,-32000", "--window-size=1440,900"]
    return pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir(platform),
        channel="msedge",
        headless=headless,
        args=args,
        viewport={"width": 1440, "height": 900},
        locale="zh-CN",
    )


def open_login(platform, timeout=600):
    """有头打开平台首页/登录页，等用户登录完成后手动关窗（阻塞调用，建议走线程）。"""
    from playwright.sync_api import sync_playwright

    meta = PLATFORMS.get(platform)
    if not meta:
        return {"ok": False, "error": "不支持的平台：%s" % platform}
    t0 = time.time()
    with sync_playwright() as pw:
        ctx = _launch(pw, platform, headless=False, offscreen=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(meta["login"], timeout=30000, wait_until="domcontentloaded")
        except Exception:                                    # noqa: BLE001
            try:
                page.goto(meta["home"], timeout=30000)
            except Exception:                                # noqa: BLE001
                pass
        # 等窗口被用户关闭，或超时（超时后也把 profile 落盘）
        try:
            page.wait_for_event("close", timeout=int(timeout) * 1000)
        except Exception:                                    # noqa: BLE001
            pass
        try:
            ctx.close()
        except Exception:                                    # noqa: BLE001
            pass
    return {"ok": True, "platform": platform, "secs": round(time.time() - t0, 1),
            "logged_in": is_logged_in(platform)}


# ── 通用卡片抓取（不写死平台选择器）────────────────────────────────
_JS_COLLECT = r"""
() => {
  const out = [];
  const seen = new Set();
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const pick = (box, sels) => {
    if (!box || !box.querySelector) return '';
    for (const s of sels) {
      const el = box.querySelector(s);
      if (!el) continue;
      const t = clean(el.innerText || el.textContent);
      if (t) return t.slice(0, 40);
    }
    return '';
  };
  const SHOP_SEL = ['[class*="shop" i]','[class*="store" i]','[class*="nick" i]','[class*="seller" i]'];
  const SOLD_SEL = ['[class*="sold" i]','[class*="deal" i]','[class*="sales" i]','[class*="volume" i]'];
  const LOC_SEL  = ['[class*="loc" i]','[class*="addr" i]','[class*="ship" i]','[class*="place" i]'];
  const push = (href, title, img, ctx, box) => {
    const key = ((href || '').split('#')[0]) + '|' + (title || '').slice(0, 24);
    if (seen.has(key)) return;
    seen.add(key);
    out.push({title: (title || '').slice(0, 90), href: href || '', img: img || '',
              ctx: (ctx || '').slice(0, 260),
              shop: pick(box, SHOP_SEL), sold: pick(box, SOLD_SEL), loc: pick(box, LOC_SEL)});
  };
  // 1) 真商品链接（淘宝 / 天猫 / 京东 / 1688；其它平台走下面容器兜底）
  const aSel = 'a[href*="item.taobao"],a[href*="detail.tmall"],a[href*="item.tmall"],'
    + 'a[href*="item.jd"],a[href*="click.simba"],a[href*="detail.1688"],a[href*="offer/"],'
    + 'a[href*="yangkeduo"],a[href*="pinduoduo"],a[href*="xiaohongshu"],a[href*="goods_detail"]';
  for (const a of Array.from(document.querySelectorAll(aSel))) {
    const box = a.closest('div,li,section') || a;
    const img = (box.querySelector && box.querySelector('img')) || a.querySelector('img');
    const txt = clean(box.innerText || a.innerText);
    const own = clean(a.innerText);
    push(a.href, own || txt, img ? (img.currentSrc || img.src) : '', txt, box);
    if (out.length >= 120) break;
  }
  // 2) 卡片容器兜底：各平台 class 命名不同，只能按语义猜，解析端再过滤
  const cSel = '[class*="Card"],[class*="card"],[class*="product"],'
    + '[class*="Product"],[class*="item-"]';
  for (const c of Array.from(document.querySelectorAll(cSel))) {
    const txt = clean(c.innerText);
    if (txt.length < 12 || txt.length > 400) continue;
    const a = c.querySelector('a[href]');
    const img = c.querySelector('img');
    push(a ? a.href : '', txt.slice(0, 90), img ? (img.currentSrc || img.src) : '', txt, c);
    if (out.length >= 240) break;
  }
  return out;
}
"""


# 销量：淘宝「已售 200+」、京东「已售 1万+」、拼多多「已拼 10万+」、通用「N人付款」
_SOLD_RES = (
    re.compile(r"(?:已售|月销|销量|成交)\s*([\d.]+)\s*(万)?\+?(?:件|笔|单)?"),
    re.compile(r"([\d.]+)\s*(万)?\+?\s*人(?:付款|已购|想要|收货|拼单)"),
    re.compile(r"已拼\s*([\d.]+)\s*(万)?\+?"),
)


def _sold_of(it, text):
    """（数字, 原文）—— 优先用 DOM 里销量节点，取不到再扫整卡文本。"""
    raw = str(it.get("sold") or "").strip()
    for s in (raw, text):
        for rx in _SOLD_RES:
            m = rx.search(s or "")
            if not m:
                continue
            try:
                n = float(m.group(1))
            except ValueError:
                continue
            if m.lastindex and m.lastindex >= 2 and m.group(2):
                n *= 10000
            return int(n), m.group(0).strip()
    return None, raw


# 店铺节点常把"店龄/回头客/粉丝"一起抓进来（淘宝卡片：`8年老店 森爵艺创家具`），
# 这些是统计语，不是店名，逐段整段匹配后丢弃。
_SHOP_NOISE_RE = re.compile(
    r"(?:\d+年老店|回头客\s*[\d.]+[万+]?|粉丝\s*[\d.]+[万+]?|[\d.]+[万+]?\s*人关注"
    r"|\d+[万+]?\s*人付款|已售.*|\d+年)")
_WHITESPACE_RE = re.compile(r"\s+")


def _clean_shop(raw):
    s = str(raw or "").strip()
    if not s:
        return ""
    parts = [p for p in _WHITESPACE_RE.split(s) if p]
    keep = [p for p in parts if not _SHOP_NOISE_RE.fullmatch(p)]
    return " ".join(keep or parts)[:24]


def _parse_items(raw, limit):
    """把抓取结果收敛成「标题 / 价格 / 销量 / 店铺 / 发货地 / 链接 / 图」。

    淘宝结果页的商品卡不一定挂在 `a[href*=item]` 上，所以走"真商品链接优先 +
    卡片容器兜底"，再用三条硬规则收敛：必须有 http 链接、必须有 ¥ 价格、
    标题命中导航/营销黑名单的直接丢弃（否则「购物车 84」会被当成 ¥84 的商品）。
    """
    items, seen = [], set()
    for it in raw or []:
        href = str(it.get("href") or "").strip()
        if not href.startswith("http"):
            continue
        title = str(it.get("title") or "").strip()
        # 商品卡的内层文本常把价格/销量一起抓进来，卡片只保留商品名。
        title = re.split(r"[¥￥]", title, maxsplit=1)[0].strip()
        if len(title) < _TITLE_MIN:
            continue
        if any(w in title for w in _NOISE_WORDS):
            continue
        if (any(w in title for w in _TRAVEL_NOISE)
                and not any(w in title for w in _PRODUCT_WORDS)):
            continue
        # 淘宝把价格拆成「¥ 7 .92」渲染，先把"点号前的空格"并回去；
        # 但**不能压缩所有空格**——「¥ 40 45 6.0」压成 ¥40456.0 会造出天价。
        text = re.sub(r"\.\s+", ".", title + " " + str(it.get("ctx") or ""))
        vals = []
        for v in _PRICE_RE.findall(text):
            try:
                vals.append(float(v.replace(",", "")))
            except ValueError:
                continue
        vals = [v for v in vals if 0.5 <= v <= 100000]
        if not vals:
            continue
        key = (href.split("?")[0], title[:24])
        if key in seen:
            continue
        seen.add(key)
        sold_num, sold_txt = _sold_of(it, text)
        items.append({"title": title, "price": min(vals),
                      "price_max": max(vals), "link": href,
                      "img": str(it.get("img") or ""),
                      "sold": sold_txt, "sold_num": sold_num,
                      "shop": _clean_shop(it.get("shop")),
                      "loc": str(it.get("loc") or "")[:16]})
        if len(items) >= int(limit or 20):
            break
    return items


def profile_busy(platform):
    """profile 是否被另一个浏览器实例独占（登录窗口还开着时必然为真）。

    Chromium 对 Cookies 库加独占锁，被占用时 `open(...,'rb')` 抛 PermissionError；
    这一点比"能不能复制 profile"更直接可靠，也用它替代容易误杀的 PID 探活。
    """
    db = _cookie_db(platform)
    if not db:
        return False
    try:
        with open(db, "rb") as f:
            f.read(512)
        return False
    except PermissionError:
        return True
    except Exception:                                        # noqa: BLE001
        return False


# 同平台冷却：实测同一账号 1 分钟内连续图搜会被淘宝静默限流（上传成功但结果页不加载），
# 与其让用户反复点着看"0 条"，不如直接告诉他等一会儿。
_COOLDOWN_SECS = 60
_LAST_SEARCH = {}
_LAST_LOCK = threading.Lock()

# 是否在上传后显式点浮层的「搜索」按钮。2026-11-27 实测：必须点。
_CLICK_SEARCH_BTN = True

# 平台拦截的「强信号」判据（2026-11-27 修）。
# 旧逻辑拿「登录」这个词扫正文前 300 字，但淘宝搜索页在未登录模板下第一屏就是
# 「亲，请登录 免费注册」，于是每一次正常搜索都被判成「需要登录或被风控拦截」——
# 实测同一 profile 在 www.taobao.com 已显示昵称、图搜 9s 出 135 条，纯属假阳性。
# 现在只认三类真信号：跳登录 URL / 真的登录表单 / 验证码类文案。
_BLOCK_URL_MARKERS = ("login.taobao.com", "login.tmall.com", "passport.jd.com",
                      "login.1688.com", "passport.amazon", "signin")
_BLOCK_TEXT_MARKERS = ("验证码", "安全验证", "滑动验证", "拖动滑块", "异常流量",
                       "访问过于频繁", "unusual traffic", "captcha",
                       "账号存在安全风险", "请完成验证")


def _cooldown_left(platform):
    with _LAST_LOCK:
        last = _LAST_SEARCH.get(platform) or 0
    left = int(_COOLDOWN_SECS - (time.time() - last))
    return max(0, left)


def _mark_search(platform):
    with _LAST_LOCK:
        _LAST_SEARCH[platform] = time.time()


def _click_panel_search(page, _log):
    """上传图只是把图塞进「按图片搜索」浮层，淘宝还要再点浮层里的按钮才真跑图搜。

    2026-11-27 实测：按钮不是 `<button>`，而是
    `div#image-search-upload-button.upload-button-active`；旧选择器只找 button，
    所以 headless 模式下一直停在「请输入搜索关键词」。
    先等浮层把图片上传完（按钮出现且为 active），再点，避免 1.2s 时把浮层点没。
    """
    # 1) 淘宝当前版本的真实按钮
    try:
        btn = page.locator("#image-search-upload-button")
        btn.wait_for(state="visible", timeout=12000)
        page.wait_for_timeout(1200)  # 等图片真正上传完，过早点击会清空预览
        if btn.count():
            btn.last.click(timeout=8000)
            _log("已点击浮层「搜索」（#image-search-upload-button）")
            return True
    except Exception:                                        # noqa: BLE001
        pass
    # 2) 兼容旧版/其它平台：语义定位
    cands = (
        'div:has-text("按图片搜索") .upload-button',
        'div:has-text("按图片搜索") [data-spm="image_search_button"]',
        '[class*=imageSearch] button:has-text("搜索")',
        '[class*=imgSearch] button:has-text("搜索")',
        '[class*=upload] button:has-text("搜索")',
    )
    for sel in cands:
        try:
            loc = page.locator(sel)
            if loc.count():
                loc.last.click(timeout=8000)
                _log("已点击浮层「搜索」（%s）" % sel.split(" button")[0])
                return True
        except Exception:                                    # noqa: BLE001
            continue
    try:
        btns = page.locator('button:has-text("搜索")')
        if btns.count():
            btns.nth(btns.count() - 1).click(timeout=8000)
            _log("已点击兜底「搜索」按钮")
            return True
    except Exception:                                        # noqa: BLE001
        pass
    _log("没找到「搜索」按钮，按已上传状态继续等")
    return False


def search(platform, image_path, limit=20, timeout=90, headless=True):
    """单平台以图搜同款。返回 {ok, platform, stage, items, page_url, log, error}。

    stage 取值：launch → open → upload → wait → parse，前端据此显示卡在哪一步。
    """
    from playwright.sync_api import sync_playwright

    meta = PLATFORMS.get(platform)
    out = {"ok": False, "platform": platform, "label": (meta or {}).get("label") or platform,
           "stage": "launch", "items": [], "page_url": "", "error": "", "log": []}
    if not meta:
        out["error"] = "不支持的平台：%s" % platform
        return out
    if not image_path or not os.path.isfile(str(image_path)):
        out["error"] = "图片不存在：%s" % image_path
        return out
    # profile 独占：登录窗口没关时启动必然 TargetClosedError，提前给可执行的话
    if profile_busy(platform):
        out["stage"] = "lock"
        out["error"] = "「%s」登录窗口还开着，profile 被独占。请先关掉弹出的 Edge 窗口再搜" % out["label"]
        return out
    left = _cooldown_left(platform)
    if left > 0:
        out["stage"] = "cooldown"
        out["error"] = ("「%s」刚搜过（%d 秒内），平台会限流；请 %d 秒后再试，或先换其他平台"
                        % (out["label"], _COOLDOWN_SECS, left))
        return out
    _mark_search(platform)

    def _log(msg):
        out["log"].append("%.1fs %s" % (time.time() - t0, msg))

    t0 = time.time()
    try:
        with sync_playwright() as pw:
            ctx = _launch(pw, platform, headless=headless)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if not headless:
                # 命令行 --window-position 会被 profile 恢复的窗口位置覆盖，这里再压一次
                _move_offscreen(ctx, page)
                _log("窗口已移到屏幕外")
            out["stage"] = "open"
            page.goto(meta["search"], timeout=30000, wait_until="domcontentloaded")
            _log("打开 %s" % meta["search"])
            # 登录/风控识别：只认强信号（详见 _BLOCK_* 常量注释）。
            def _blocked_reason():
                u = (page.url or "").lower()
                for m in _BLOCK_URL_MARKERS:
                    if m in u:
                        return "跳转登录页 %s" % m
                try:
                    head = (page.inner_text("body") or "")[:600]
                except Exception:                            # noqa: BLE001
                    head = ""
                for m in _BLOCK_TEXT_MARKERS:
                    if m in head:
                        return m
                try:
                    if page.locator(
                            "input[name=fm-login-id], input[name=loginId], "
                            "input[name=loginname], #login-form, .login-blocks"
                    ).count():
                        return "登录表单"
                except Exception:                            # noqa: BLE001
                    pass
                return ""

            reason = _blocked_reason()
            if not reason:
                # 未登录模板会先渲染「亲，请登录」（服务端首屏快照），但同一 profile
                # 其实带着有效 cookie，reload 一次通常就切成登录态，别急着报错。
                try:
                    if "亲，请登录" in (page.inner_text("body") or "")[:600]:
                        page.reload(timeout=30000, wait_until="domcontentloaded")
                        page.wait_for_timeout(1500)
                        reason = _blocked_reason()
                except Exception:                            # noqa: BLE001
                    pass
            if reason:
                out["error"] = ("被平台拦截（%s）—— 先点「登录该平台」完成登录/验证再试"
                                % reason)
                out["stage"] = "open"
            if not out["error"]:
                out["stage"] = "upload"
                # ★ 关键时序：domcontentloaded 时页面 JS 还没把 change 事件挂到 file input，
                #   立刻 set_input_files 会"提交了但没反应"（实测 2026-11-26）。先等页面稳定。
                page.wait_for_timeout(2500)
                n = page.locator("input[type=file]").count()
                if n == 0:
                    # 有些平台要先点相机图标才出现 file input
                    for sel in ("[class*=camera]", "[class*=photo]", "[class*=camera-icon]",
                                "button[aria-label*=图片]", "button[aria-label*=image]",
                                "[class*=imageSearch]", "[class*=img-search]"):
                        try:
                            if page.locator(sel).count():
                                page.locator(sel).first.click(timeout=5000)
                                page.wait_for_timeout(1500)
                                break
                        except Exception:                    # noqa: BLE001
                            continue
                    n = page.locator("input[type=file]").count()
                _log("找到 %d 个 file input" % n)
                if n == 0:
                    out["error"] = "该平台当前页面没有上传入口（可能改版或需登录）"
                    out["stage"] = "upload"
                else:
                    # ★ 2026-11-26 实测：淘宝搜索页有多个 file input，第 1 个不一定是
                    #   拍立淘入口，逐个试直到 URL 出现 localImgKey / imgid（真进了图搜结果页）。
                    src = os.path.abspath(str(image_path))
                    triggered = False
                    for i in range(min(n, 4)):
                        try:
                            page.locator("input[type=file]").nth(i).set_input_files(src, timeout=12000)
                        except Exception as e:               # noqa: BLE001
                            _log("input#%d 提交失败 %s" % (i, type(e).__name__))
                            continue
                        _log("input#%d 已提交图片" % i)
                        # ★ 2026-11-26 结论：淘宝上传后会自己跳结果页（实测首次 9s 完成），
                        #   抢在 1.2s 点浮层「搜索」反而会把自动流程打断（浮层关闭、页面不跳）。
                        #   所以默认不点，只等；个别平台若确实需要显式提交，再把它打开。
                        page.wait_for_timeout(1200)
                        if _CLICK_SEARCH_BTN:
                            _click_panel_search(page, _log)
                        for _ in range(12):
                            page.wait_for_timeout(1500)
                            # 上传后才被要求登录（未登录 profile 常见）→ 如实回报，
                            # 不要硬等到超时再报「没解析到商品卡」误导排查方向。
                            if any(k in (page.url or "").lower() for k in _BLOCK_URL_MARKERS):
                                out["error"] = ("上传后跳转到登录页 —— 先点「登录该平台」"
                                                "完成登录再搜")
                                out["stage"] = "upload"
                                break
                            if any(k in page.url for k in ("localImgKey", "imgid",
                                                           "imageSearch", "image_search")):
                                triggered = True
                                break
                        if triggered:
                            _log("已进入以图搜图页：%s" % page.url[:100])
                            break
                    if not triggered:
                        _log("未检测到图搜页跳转，按当前页继续解析")
                    if not out["error"]:
                        out["stage"] = "wait"
                        # 等结果：轮询抓取条数，够了就停；超时按 timeout 收
                        deadline = t0 + float(timeout)
                        raw = []
                        while time.time() < deadline:
                            page.wait_for_timeout(2500)
                            try:
                                raw = page.evaluate(_JS_COLLECT) or []
                            except Exception:            # noqa: BLE001
                                raw = []
                            items = _parse_items(raw, limit)
                            if len(items) >= min(6, int(limit or 20)):
                                break
                        out["stage"] = "parse"
                        out["page_url"] = page.url
                        # 搜索在 headless 下进行，用户看不到过程 → 截一张结果页给前端内嵌展示
                        try:
                            os.makedirs(SHOT_DIR, exist_ok=True)
                            shot_name = "%s_%d.png" % (platform, int(time.time() * 1000))
                            page.screenshot(path=os.path.join(SHOT_DIR, shot_name), full_page=False)
                            out["shot"] = shot_name
                            _log("已截结果页 %s" % shot_name)
                        except Exception as _e:              # noqa: BLE001
                            _log("截图失败 %s" % type(_e).__name__)
                        out["items"] = _parse_items(raw, limit)
                        out["ok"] = bool(out["items"])
                        _log("解析到 %d 条" % len(out["items"]))
                        if not out["items"]:
                            out["error"] = "页面打开了，但没解析到带价格的商品卡（可能需登录/结果未加载）"
            ctx.close()
    except Exception as e:                                   # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:150])
    out["secs"] = round(time.time() - t0, 1)
    return out


def search_many(platforms, image_path, limit=20, timeout=90, headless=True,
                max_workers=2):
    """多平台串行/并行跑（同一 profile 不能并发，按平台各起一个线程即可）。"""
    result = {"ok": False, "image": str(image_path), "results": {}, "log": []}
    lock = threading.Lock()

    def _one(pf):
        try:
            r = search(pf, image_path, limit=limit, timeout=timeout, headless=headless)
        except Exception as e:                               # noqa: BLE001
            r = {"ok": False, "platform": pf, "error": "%s: %s" % (type(e).__name__, str(e)[:120]),
                 "items": []}
        with lock:
            result["results"][pf] = r

    threads = []
    for pf in [p for p in (platforms or []) if p in PLATFORMS][:max_workers]:
        t = threading.Thread(target=_one, args=(pf,), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    result["ok"] = any((v or {}).get("ok") for v in (result["results"] or {}).values())
    return result


def open_page(platform, url, timeout=600):
    """用该平台「已登录」的持久化 profile 起有头窗口打开指定页面。

    为什么不让用户直接点外链：外链在用户自己的浏览器里是全新会话（没有 profile），
    淘宝/京东一律要求重新登录。用同一 profile 打开，看到的就是已登录态。
    """
    from playwright.sync_api import sync_playwright

    meta = PLATFORMS.get(platform)
    if not meta:
        return {"ok": False, "platform": platform, "error": "不支持的平台：%s" % platform}
    if profile_busy(platform):
        return {"ok": False, "platform": platform,
                "error": "「%s」窗口占用中（正在搜索或登录），稍等再打开" % meta["label"]}
    t0 = time.time()
    with sync_playwright() as pw:
        ctx = _launch(pw, platform, headless=False, offscreen=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(url, timeout=30000, wait_until="domcontentloaded")
        except Exception:                                    # noqa: BLE001
            pass
        try:
            page.wait_for_event("close", timeout=int(timeout) * 1000)
        except Exception:                                    # noqa: BLE001
            pass
        try:
            ctx.close()
        except Exception:                                    # noqa: BLE001
            pass
    return {"ok": True, "platform": platform, "secs": round(time.time() - t0, 1)}


if __name__ == "__main__":
    import sys
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "probe").lower()
    if cmd == "login":
        print(json.dumps(open_login(sys.argv[2]), ensure_ascii=False))
    elif cmd == "search":
        print(json.dumps(search(sys.argv[2], sys.argv[3], limit=10),
                         ensure_ascii=False, indent=2))
    else:
        for k, v in PLATFORMS.items():
            print(k, v["label"], "logged_in=", is_logged_in(k))

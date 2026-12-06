# -*- coding: utf-8 -*-
"""生成 CAD→BOM 智能体的两份使用文档（口语化、面向使用者）。

  ① 用户操作手册（给使用者）：能做什么 / 准备 / 七步流程 / 页面说明 / 异常处置
  ② 产品说明（给业务与评审）：解决什么问题 / 谁在用 / 能力 / 规则 / 边界
技术团队排障内容不再进入本页面（原「技术开发文档」已下线）。

对齐的当前架构：FastAPI 后端 backend/web_api.py（根 web_gui.py 为 36 行兼容壳/启动入口，端口 8011）+ 引擎 backend/engine_bom.py。
旧的 Gradio 版（防呆检查.py 等）已废弃删除，本文档不再引用。

用法：
    python docs/doc_generator.py        # 一次性生成三份并落盘
    from docs.文档生成 import build_doc
    build_doc("guide" | "product" | "dev")   # 返回对应文档的 markdown 文本
（web 界面「说明文档」页的 /api/doc/{kind} 即调用本模块的 build_doc）
"""
import os
import io
import shutil
import datetime as dt

# 七区归类后本文件位于 docs/，项目根 = 上两级目录（L331 的 HERE/name.md 兜底需要它）
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 文档落盘目录：读配置（config_app.json → storage.docs_dir），未配置时跟随解析结果根目录，
# 再兜底项目目录。★ 2026-10-20：此前写死本机目录，换机器即失效。
try:
    from common.app_config import docs_dir as _cfg_docs_dir
    DOCS = _cfg_docs_dir()
except Exception:                                            # noqa: BLE001 —— 配置异常回落
    DOCS = os.path.join(HERE, "docs")

KINDS = {
    "guide": "①用户操作手册",
    "product": "②产品说明",
}


# =====================================================================
# ① 用户操作手册 —— 给使用者：入口 / 准备 / 流程 / 页面 / 异常
# 写作口径：少术语、短句、表格化；不写实现细节
# =====================================================================
def _guide():
    return r"""# CAD→BOM 智能体 · 使用说明

> 这份说明告诉你三件事：这个系统能做什么、一份图纸怎么走完、遇到问题怎么办。

## 1 这个系统能做什么

1. **认图**：把 CAD 图纸（DWG / DXF / PDF / 图片）识别成产品→部件→部件的清单。
2. **算价**：按材料单价、工序工时与费用率自动算出成本估价。
3. **核对**：对着图纸大图逐行核对、修改清单，改完保存。
4. **对接 ERP**：核对清单里的物料是否已有 ERP 编码，缺的可以一键取号并建档。
5. **出表**：一键导出 Excel，交给采购、生产或客户。

## 2 打开与登录

- 本机打开：`http://127.0.0.1:8011`
- 局域网打开：`http://<服务器IP>:8011`

右上角点「登录」，选自己的用户名即可（免密码）。用户清单来自 ERP，列表为空时点「⟳ 拉取 ERP 用户」。

## 3 第一次使用前，先做四件事（只做一次）

| 顺序 | 做什么 | 在哪里 |
|---|---|---|
| 1 | 配好识别模型（填地址、模型名、密钥，点「全部测试」通过后保存） | ⚙ 设置 › 🧠 模型 |
| 2 | 配好 ERP 接口（填地址与账号，点「🔌 测试连接」通过后保存） | 基础数据 › 数据表 ▾ › 维护 › ERP 配置 |
| 3 | 拉取主数据：单位 → 分类 → 产品 → 部件资料 → 部件分类库 → 工序 → 物料 → 模板 | ⚙ 设置 › 📥 拉取 ERP › 拉取全部 |
| 4 | 确认费用比例和损耗率（销售率、管理率、财务率、加工损耗率） | 基础数据 › 数据表 ▾ › 维护 › 费用比例 |

> 主数据不全时，估价会出现「缺物料」或金额为 0。补齐材料单价、单位换算后，回首页点「💰 重新算价并落库」即可。

## 4 一份图纸，七步走完

```
上传图纸 → 选解析模式 → 开始解析 → 看估价 → 核对 BOM → 补基础数据 → ERP 复核 / 导出
```

### 第 1 步　上传图纸

把 DWG / DXF / PDF / 图片拖进首页上方「导入 CAD 图纸」区域，或点击选择文件。单个文件不超过 50 MB。

> 文件就是这份图纸的"身份证"，全系统按文件名认图纸。改版时请用新文件名（如加日期或版本号），避免覆盖旧结果。

### 第 2 步　选解析模式

系统会按文件类型自动推荐，一般不用改。只有**渲染图、效果图**必须手动选「渲染效果图→推测BOM」。

### 第 3 步　开始解析

点「开始解析」，进度条跑完即完成，过程中可随时点「取消解析」。

- 想让系统忽略缓存、重新识图：勾「是否强制识别图纸」。
- 想连三维和示意图一起重做：勾「🧹 重新解析（清缓存）」。
- 一张大图纸只想解析某几个分区：先点「🖼 检测图框」，再勾选分区。
- 不确定该用哪种专家口径：点「🤖 自动推荐」。

### 第 4 步　看估价

解析完成后，首页「📊 当前估价信息」会列出五项金额：材料费（含损耗）、人工费、综合损耗材料费、期间经营费用、总成本。

### 第 5 步　核对 BOM

进「BOM 确认」页：左边是产品→部件→部件树，中间表格可直接改用量、材质、规格、工序、自制或外购，右边「🖼 图纸大图」可以翻页对照。改完点「💾 保存修改」。

> 不点保存，改动不会入库，也不会出现在导出和 ERP 复核里。

### 第 6 步　补基础数据

看到红色行或「缺物料」提示，去「基础数据」补材料单价、单位换算、工序资料；回到首页点「💰 重新算价并落库」，金额会刷新。

### 第 7 步　ERP 复核与导出

1. BOM 确认页点「🧾 ERP复核（当前文件）」，系统逐行告诉你哪些已对应 ERP、哪些没有。
2. 没编号的行可以先点「🔍 校验 ERP」看是缺类别还是缺编码；缺类别的请选一个分类编号。
3. 点「➕ 新增产品/部件」，系统按分类自动取号并在 ERP 建档；建档后编码自动回填为「已对应」。
4. 核对无误后点「📤 导出 Excel」，得到分层 BOM、按部件汇总、工序汇总、数据缺口四张表。

## 5 每个页面是干什么的

| 页面 | 用途 |
|---|---|
| 首页 | 上传图纸、开始解析、看估价、查历史、跑图纸体检 |
| BOM 确认 | 核对和修改清单、看图纸大图与形状图、导出、ERP 复核 |
| 基础数据 | 补材料单价与单位换算、维护类别、看 BOM 模板与 ERP 货品资料、改费用比例与规则 |
| 🧊 3D 建模 | 把清单生成轴测图、爆炸图、三视图和可旋转的模型 |
| ⚙ 设置 | 标注规则、解析规则、专家技能、模型配置，以及「📥 拉取 ERP」 |
| ❔ 使用提示 | 就是当前这个页面 |

## 6 四种解析模式，怎么选

| 你手上有什么 | 选这个 |
|---|---|
| DWG / DXF / 能用 CAD 打开的矢量文件 | 🗂 图纸模式识别（`cad`）— 结果最稳，优先用它 |
| 多页工程 PDF | 🤖 VLM 模型解析（`vlm`） |
| 照片、截图、扫描件 | 🖼 以图识别 BOM 结构（`img`） |
| 只有产品外观渲染图、效果图 | ✨ 渲染效果图→推测 BOM（`genbom`） |

> `genbom` 出来的尺寸、材质、数量都是**估算值**，只能用于前期报价参考，**不能直接投产或下单**，必须在 BOM 确认页逐行复核。

## 7 估价是怎么算出来的

| 金额 | 怎么来的 |
|---|---|
| 材料费（含损耗） | 用量 ×（1 + 损耗率）× 单价 |
| 人工费 | 工序次数 × 工序单价 |
| 期间经营费用 | （销售率 + 管理率 + 财务率）×（材料费 + 人工费） |
| 总成本 | 材料费 + 人工费 + 期间经营费用 |

> 「综合损耗材料费」只是把材料费里的损耗部分单独显示出来，方便核对，不重复计入总成本。

## 8 常遇到的问题

| 现象 | 怎么处理 |
|---|---|
| 改了代码或页面，重跑还是老样子 | 关掉服务窗口，重新双击 `start_server.bat` 启动，再刷新页面 |
| 估价提示「缺物料」或金额为 0 | 补材料单价与单位换算，再点「💰 重新算价并落库」 |
| 解析出来 0 个部件 | 检查解析模式选得对不对；DWG 建议先装 LibreDWG 或 ODA；先跑一次「🔍 图纸体检」 |
| 出的图是一块块局部大样 | 该图纸没有图框，系统按整张图纸块拆产品；必要时用分区过滤 |
| 旧版本图纸也被算进去了 | 图纸没按"矩形加对角斜线"标作废区域，标好后重新解析 |
| 提示密钥失效、被限流或超时 | 到 ⚙ 设置 › 🧠 模型 点测试；限流时错峰重试或换一套模型 |
| ERP 复核提示没配自动编号接口 | 到 维护 › ERP 配置 填地址账号并测试连接 |
| 类别表是 0 条 | 到 ⚙ 设置 › 📥 拉取 ERP 同步一次分类 |
| 同一张图两次解析行数有点差别 | 部件名和订单叫法不一致时会这样，以人工核对为准，缺的可以手工「➕ 新增材料」 |

## 9 几条要注意

1. 系统必须连着本机数据库，没有离线模式；断库时算不出可信价格。
2. 解析结果一律当作**草稿**，投产、下单前必须人工复核。
3. 「已取号·待建档」表示编码还没在 ERP 建档，不能据此直接下单。
4. 删除记录不可恢复，删之前先导出留存。
5. 想随时查阅本说明：点顶部「❔ 使用提示」。
"""


# =====================================================================
# ② 产品说明 —— 给业务/评审：做什么 / 给谁用 / 规则 / 边界（不写实现细节）
# =====================================================================
def _product():
    return r"""# CAD→BOM 智能体 · 产品说明

> 一句话：把一张家具图纸，变成一份能核对、能算钱、能对接 ERP 的部件清单。

## 1 解决什么问题

过去：看图纸、抄明细、查单价、算材料、对编码，全靠人做，慢且容易漏。
现在：系统先把清单和金额做出来，人只做核对与修正。

## 2 谁在用

| 角色 | 用来做什么 |
|---|---|
| 报价员 | 新品、改款快速出成本价 |
| 工艺员 | 拆单前逐行核对部件、材质、规格、工序 |
| 拆单员 | 导出生产用的分层清单与工序汇总 |
| 主数据管理员 | 维护材料单价、单位换算、类别 |
| 实施与运维 | 配置模型与 ERP 接口、处理异常 |

## 3 能做什么

| 模块 | 能力 |
|---|---|
| 认图 | 四种模式：CAD 矢量、工程 PDF、图片、渲染效果图；解析前可做图纸体检；支持分区解析、作废区域自动跳过、一张图多个产品自动拆开 |
| 清单 | 产品→部件→部件分层展示，可直接改用量、材质、规格、工序；系统会自动补出部件下的材料行 |
| 算价 | 材料费、人工费、期间费用、总成本，界面与导出同一个口径 |
| 基础数据 | 材料单价、单位换算、工序、类别、BOM 模板、ERP 货品资料、费用比例与损耗率 |
| ERP | 逐行复核编码状态、按分类自动取号建档、回写标准 BOM 与工艺路线、推送订单 BOM |
| 出表 | Excel：分层清单、按部件汇总、工序汇总、数据缺口 |
| 图示 | 轴测图、爆炸图、三视图、可交互三维模型 |

## 4 规则要点

1. **金额口径唯一**：材料费 = 用量 ×（1 + 损耗率）× 单价；人工费 = 工序次数 × 工序单价；期间费用 =（销售率 + 管理率 + 财务率）×（材料费 + 人工费）；总成本 = 三者之和。
2. **自制与外购分开**：有图纸的自制件算加工费；外购件、借用件、标准件只算采购成本。
3. **用量单位和采购单位分开**：两者靠换算表换算；查不到换算时材料费记 0 并列入缺口，不按 1:1 糊过去。
4. **缺口必须显性**：缺单价、缺换算、缺工序都会红行提示并进缺口清单，系统不猜价格、不造数据。
5. **一张图纸一份记录**：数据按文件名归集，重解析覆盖原记录，不产生重复；每次保存留修订记录。
6. **编码不猜**：判不出物料类别的行会被拦下并说明原因，不会随便发一个类别给 ERP；同一批同一类别只会拿到同一个流水号，需等 ERP 建档。
7. **推测型结果要标清楚**：渲染图推出来的清单全部标记为估算，只能用于前期报价。

## 5 输入与输出

| 类型 | 内容 |
|---|---|
| 输入 | 图纸（PDF / DWG / DXF / 图片，单个 ≤ 50 MB）、模型与专家选择、基础数据 |
| 输出 | 分层部件清单、成本估价、数据缺口清单、Excel 报表、ERP 编码与建档结果、三维与示意图 |

## 6 边界与限制

1. 不替代 ERP 的订单、采购、库存与财务。
2. 不做自动排产、设备排版。
3. 没有图纸时不能凭空设计产品结构。
4. 纯手绘草图、无标注的非标准图纸需要先补标注或人工录入。
5. 必须有数据库与 ERP 网络；离线无法出可信价格。
"""


BUILDERS = {"guide": _guide, "product": _product}



def build_doc(kind):
    """返回某类文档的 markdown 文本。kind ∈ {guide, product}。"""
    if kind not in BUILDERS:
        raise ValueError("kind 仅支持 guide/product")
    return BUILDERS[kind]()


# =====================================================================
# 使用提示页 —— 「文到 AI」阅读风格单文件 HTML
# 2026-10-16：原「❔ 使用提示」是页面内的一个窄弹窗 + 极简 markdown 渲染，
#   三类文档挤在 620px 弹窗里、没有目录/搜索，看起来像「随便堆的文档」。
#   现改为与 `文到AI-HTML` 同款的单文件阅读页：左侧固定导航（三文档 + 全部小节）、
#   搜索过滤、顶部 sticky 工具栏、正文 78ch 阅读区 + 右侧目录、暖纸色主题。
#   内容仍由上面三个 BUILDERS 现场生成（单一事实来源），不复制一份静态副本。
# =====================================================================
_HELP_HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>使用提示 · CAD 识别</title>
<style>
:root{color-scheme:light;--bg:#ffffff;--paper:#ffffff;--text:#111111;--muted:#555555;--line:#dddddd;--gold:#6b4a14}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--paper);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;font-size:16px;line-height:1.85}
::selection{background:#e9d6b2;color:#25231f}
a{color:var(--gold);text-underline-offset:4px}a:hover{color:#5d3e0d}
button,input{font:inherit}a:focus-visible,button:focus-visible,input:focus-visible{outline:2px solid var(--gold);outline-offset:3px}
button{cursor:pointer}
aside{position:fixed;inset:0 auto 0 0;width:292px;border-right:1px solid var(--line);background:var(--bg);display:flex;flex-direction:column}
.brand{padding:26px 24px 16px}
.brand>b{display:block;font-size:22px;line-height:1.3;font-weight:700;color:var(--text)}
.brand p{margin:6px 0 16px;font-size:12px;color:var(--muted)}
.search-wrap{position:relative}
.search-wrap input{width:100%;border:1px solid #b5aa97;border-radius:5px;background:var(--paper);padding:8px 34px 8px 12px;font-size:13px;color:var(--text)}
.search-wrap input:focus{outline:none;border-color:var(--gold)}
#clear{position:absolute;right:6px;top:4px;border:0;background:none;color:var(--muted);padding:4px;font-size:12px}
nav{overflow:auto;padding:0 14px 24px;flex:1}
.nav-group{margin:18px 0 0}
.nav-group>h2{font-size:12px;letter-spacing:.05em;font-weight:600;margin:0 10px 6px;color:var(--muted);cursor:pointer}
.nav-group>h2:hover{color:var(--gold)}
.nav-link{display:flex;gap:8px;align-items:baseline;justify-content:space-between;text-decoration:none;color:#4e493f;font-size:13px;line-height:1.55;padding:7px 10px;margin:1px 0;border-radius:4px}
.nav-link span{overflow-wrap:anywhere}
.nav-link:hover{background:#ebe6dc;color:var(--text)}
.nav-link[aria-current=page]{background:#e9dfcb;color:#65420e;font-weight:600}
.nav-link.hide{display:none}
.sidebar-foot{padding:10px 24px;border-top:1px solid var(--line);font-size:11px;color:var(--muted)}
main{margin-left:292px}
.toolbar{position:sticky;top:0;z-index:3;display:flex;justify-content:space-between;align-items:center;gap:16px;padding:12px 36px;border-bottom:1px solid var(--line);background:var(--paper);font-size:12px;color:var(--muted)}
.toolbar b{color:var(--text);font-size:13px}
.actions{display:flex;gap:16px;flex:none;align-items:center}
.actions button{border:0;background:none;padding:0;font-size:12px;color:var(--muted)}
.actions button:hover{color:var(--gold)}
.reading-grid{display:grid;grid-template-columns:minmax(0,1fr) 190px;gap:36px;max-width:1400px;margin:0 auto;padding:40px 36px 90px}
article{min-width:0;max-width:78ch;margin:0 auto;overflow-wrap:anywhere}
article h1{font-family:"Songti SC","STSong",serif;font-size:32px;font-weight:700;line-height:1.5;margin:0 0 8px;letter-spacing:.01em}
article h2{font-family:"Songti SC","STSong",serif;font-size:22px;font-weight:700;line-height:1.5;margin:30px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--line)}
article h3{font-size:17px;font-weight:700;line-height:1.5;margin:22px 0 6px;color:#3b362c}
article p{margin:8px 0}
article ul,article ol{margin:6px 0 12px;padding-left:22px}
article li{margin:3px 0}
article blockquote{margin:10px 0;padding:8px 14px;border-left:3px solid var(--gold);background:#faf7f0;color:var(--muted);border-radius:0 6px 6px 0}
article blockquote p{margin:2px 0}
article .lead blockquote{background:#f4f1ea;border-left-color:#b8b0a0}
article figure{margin:18px 0;border-radius:10px;overflow:hidden;border:1px solid var(--line);background:#fff;box-shadow:0 4px 14px rgba(0,0,0,.06)}
article figure img{display:block;width:100%;height:auto}
article figcaption{padding:8px 12px;font-size:12.5px;color:var(--muted);background:#faf8f3;border-top:1px solid var(--line)}
article blockquote.callout{margin:12px 0;padding:12px 14px 12px 46px;border-radius:8px;border-left-width:4px;position:relative;background:#fff;box-shadow:0 2px 8px rgba(0,0,0,.04);color:var(--text)}
article blockquote.callout::before{position:absolute;left:14px;top:12px;font-size:20px;line-height:1}
article blockquote.callout.warn{border-left-color:#e0602a;background:#fff5f0}
article blockquote.callout.warn::before{content:'⚠️'}
article blockquote.callout.tip{border-left-color:#2f6bff;background:#f4f8ff}
article blockquote.callout.tip::before{content:'💡'}
article blockquote.callout p{margin:4px 0}
article code{background:#f2eee5;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:13px;font-family:ui-monospace,Menlo,Consolas,monospace}
article pre{background:#f7f4ec;border:1px solid var(--line);border-radius:8px;padding:12px 14px;overflow:auto;font-size:12.5px;line-height:1.7;margin:10px 0}
article pre code{background:none;border:0;padding:0}
article table{border-collapse:collapse;width:100%;margin:12px 0;font-size:13.5px}
article th,article td{border:1px solid var(--line);padding:7px 10px;text-align:left;vertical-align:top}
article th{background:#f2eee5;font-weight:700}
article hr{border:0;border-top:1px solid var(--line);margin:26px 0}
article .lead{color:var(--muted);font-size:14px;margin:0 0 22px}
.toc{position:sticky;top:74px;align-self:start;font-size:12px;color:var(--muted);max-height:calc(100vh - 110px);overflow:auto}
.toc b{display:block;margin:0 0 8px;font-size:11px;letter-spacing:.06em;color:#8a8478}
.toc a{display:block;text-decoration:none;color:var(--muted);padding:3px 0;line-height:1.5;overflow-wrap:anywhere}
.toc a:hover{color:var(--gold)}
.toc a.on{color:#65420e;font-weight:600}
.toc a.lv3{padding-left:12px}
@media(max-width:1080px){.reading-grid{grid-template-columns:minmax(0,1fr)}.toc{display:none}}
@media(max-width:820px){aside{position:static;width:auto;border-right:0;border-bottom:1px solid var(--line)}main{margin-left:0}.reading-grid{padding:24px 18px 60px}}
@media print{aside,.toolbar,.toc{display:none}main{margin:0}body{background:#fff}}
</style></head><body>
<aside>
  <div class="brand"><b>使用提示</b><p>操作手册 · 产品说明</p>
    <div class="search-wrap"><input id="q" placeholder="搜索章节…" autocomplete="off"><button id="clear" title="清空">✕</button></div>
  </div>
  <nav id="nav"></nav>
  <div class="sidebar-foot">内容由 <code>docs/doc_generator.py</code> 现场生成</div>
</aside>
<main>
  <div class="toolbar">
    <span>当前：<b id="cur">—</b></span>
    <div class="actions">
      <button onclick="window.print()">🖨 打印</button>
      <button onclick="downloadMd()">⬇ 下载 Markdown</button>
      <button onclick="backToApp()">↩ 返回系统</button>
    </div>
  </div>
  <div class="reading-grid">
    <article id="art"></article>
    <div class="toc" id="toc"></div>
  </div>
</main>
<script>
const DOCS = __DOCS_JSON__;
let cur = 0;
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function inline(s){
  return esc(s)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
}
function slug(t){ return t.replace(/[^\w一-龥]+/g,'-').replace(/^-+|-+$/g,'').slice(0,60) || 's'; }
/* ---- markdown → html；同时收集章节标题 ---- */
function parse(md){
  const lines = md.split(/\r?\n/);
  let html = '', secs = [], i = 0;
  let inUl = false, inOl = false, inPre = false, inTbl = false, lead = false;
  const closeList = () => { if(inUl){html+='</ul>';inUl=false;} if(inOl){html+='</ol>';inOl=false;} };
  const closeTbl = () => { if(inTbl){html+='</tbody></table>';inTbl=false;} };
  for(; i < lines.length; i++){
    let line = lines[i], m;
    if(inPre){ if(/^\s*```/.test(line)){ html+='</code></pre>'; inPre=false; } else html += esc(line)+'\n'; continue; }
    if(/^\s*```/.test(line)){ closeList(); closeTbl(); html+='<pre><code>'; inPre=true; continue; }
    if(/^\s*\|/.test(line)){
      closeList();
      const cells = line.split('|').slice(1,-1).map(x=>x.trim());
      if(!inTbl){ html+='<table><thead><tr>'+cells.map(c=>`<th>${inline(c)}</th>`).join('')+'</tr></thead><tbody>'; inTbl=true;
        if(/^\s*\|[\s:|-]+\|\s*$/.test(line)){ html=html.replace(/<thead>[\s\S]*?<\/thead>/,''); inTbl=false; }
      } else if(/^\s*\|[\s:|-]+\|\s*$/.test(line)){ continue; }
      else html += '<tr>'+cells.map(c=>`<td>${inline(c)}</td>`).join('')+'</tr>';
      continue;
    }
    closeTbl();
    if((m = line.match(/^!\[([^\]]*)\]\(([^)]+)\)$/))){
      closeList();
      html += `<figure><img src="${esc(m[2])}" alt="${esc(m[1])}"><figcaption>${esc(m[1])}</figcaption></figure>`;
      continue;
    }
    if((m = line.match(/^(#{1,4})\s+(.*)$/))){
      closeList();
      const lv = m[1].length, t = m[2].trim();
      if(lv === 1){ html += `<h1>${inline(t)}</h1>`; continue; }
      const id = 's'+secs.length+'-'+slug(t);
      secs.push({lv, t, id});
      html += `<h${lv} id="${id}">${inline(t)}</h${lv}>`;
      continue;
    }
    if(/^\s*(-{3,}|\*{3,})\s*$/.test(line)){ closeList(); html+='<hr>'; continue; }
    if((m = line.match(/^\s*[-*]\s+(.*)$/))){
      if(!inUl){ closeList(); html+='<ul>'; inUl=true; }
      html += `<li>${inline(m[1])}</li>`; continue;
    }
    if((m = line.match(/^\s*\d+[.)]\s+(.*)$/))){
      if(!inOl){ closeList(); html+='<ol>'; inOl=true; }
      html += `<li>${inline(m[1])}</li>`; continue;
    }
    if((m = line.match(/^>\s?(.*)$/))){
      closeList();
      const bodyLines = [m[1]];
      while((lines[i+1]||'').match(/^>\s?(.*)$/)){
        i++;
        bodyLines.push(lines[i].match(/^>\s?(.*)$/)[1]);
      }
      const first = bodyLines[0] || '';
      const warnRe = /^[⚠️🔴❌]/;
      const tipRe = /^[💡✅🟢🎯]/;
      if(warnRe.test(first) || tipRe.test(first)){
        const cls = warnRe.test(first) ? 'warn' : 'tip';
        const body = bodyLines.map(inline).join('</p><p>');
        html += `<blockquote class="callout ${cls}"><p>${body}</p></blockquote>`;
      } else {
        if(!lead){ html += `<div class="lead">`; lead=true; }
        html += `<blockquote><p>${bodyLines.map(inline).join('</p></blockquote><blockquote><p>')}</p></blockquote>`;
        if(!/^>\s?/.test(lines[i+1]||'')){ html += '</div>'; lead=false; }
      }
      continue;
    }
    if(!line.trim()){ closeList(); continue; }
    closeList();
    html += `<p>${inline(line)}</p>`;
  }
  closeList(); closeTbl();
  return {html, secs};
}
/* ---- 侧栏导航 ---- */
function renderNav(){
  const nav = document.getElementById('nav');
  nav.innerHTML = DOCS.map((d, di) => {
    const links = d.secs.map(s =>
      `<a class="nav-link" href="#" data-doc="${di}" data-id="${s.id}" data-t="${esc(s.t.toLowerCase())}"><span>${esc(s.t)}</span></a>`
    ).join('');
    return `<div class="nav-group"><h2 data-doc="${di}" data-t="${esc(d.title.toLowerCase())}">${esc(d.title)}</h2>${links}</div>`;
  }).join('');
  nav.querySelectorAll('.nav-link').forEach(a => a.onclick = e => { e.preventDefault(); go(+a.dataset.doc, a.dataset.id); });
  nav.querySelectorAll('.nav-group>h2').forEach(h => h.onclick = () => go(+h.dataset.doc, null));
}
function renderToc(){
  const t = document.getElementById('toc');
  t.innerHTML = '<b>本页目录</b>' + DOCS[cur].secs.map(s =>
    `<a class="lv${s.lv}" href="#${s.id}" data-id="${s.id}">${esc(s.t)}</a>`).join('');
  t.querySelectorAll('a').forEach(a => a.onclick = e => { e.preventDefault(); scrollTo(a.dataset.id); });
}
function go(di, id){
  if(di !== cur){ cur = di; renderDoc(); renderToc(); }
  document.getElementById('cur').textContent = DOCS[cur].title;
  markNav();
  if(id) setTimeout(() => scrollTo(id), 30); else window.scrollTo({top:0});
}
function scrollTo(id){
  const el = document.getElementById(id);
  if(el) el.scrollIntoView({behavior:'smooth', block:'start'});
  markNav(id);
}
function markNav(activeId){
  document.querySelectorAll('.nav-link').forEach(a => {
    a.removeAttribute('aria-current');
    if(+a.dataset.doc === cur && (!activeId || a.dataset.id === activeId)) {
      if(!activeId && a === document.querySelector(`.nav-link[data-doc="${cur}"]`)) a.setAttribute('aria-current','page');
      if(activeId && a.dataset.id === activeId) a.setAttribute('aria-current','page');
    }
  });
  document.querySelectorAll('.toc a').forEach(a => {
    a.classList.toggle('on', !!activeId && a.dataset.id === activeId);
  });
}
function renderDoc(){
  document.getElementById('art').innerHTML = DOCS[cur].html;
}
/* ---- 搜索 ---- */
const q = document.getElementById('q');
q.oninput = () => {
  const k = q.value.trim().toLowerCase();
  document.querySelectorAll('.nav-link').forEach(a => {
    a.classList.toggle('hide', !!k && !(a.dataset.t || '').includes(k));
  });
  document.querySelectorAll('.nav-group').forEach(g => {
    const vis = [...g.querySelectorAll('.nav-link')].filter(a => !a.classList.contains('hide'));
    g.style.display = (k && !vis.length && !(g.querySelector('h2').dataset.t||'').includes(k)) ? 'none' : '';
  });
};
document.getElementById('clear').onclick = () => { q.value=''; q.oninput(); q.focus(); };
/* ---- 工具栏动作 ---- */
function downloadMd(){
  const d = DOCS[cur];
  const blob = new Blob([d.md], {type:'text/markdown;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob); a.download = d.title + '.md'; a.click();
  URL.revokeObjectURL(a.href);
}
function backToApp(){
  if(window.opener && !window.opener.closed){ window.close(); }
  else { location.href = '/'; }
}
/* ---- 滚动高亮 ---- */
window.addEventListener('scroll', () => {
  const ids = DOCS[cur].secs.map(s => s.id);
  let hit = null;
  for(const id of ids){ const el = document.getElementById(id); if(el && el.getBoundingClientRect().top <= 120) hit = id; }
  markNav(hit || (ids[0] || null));
}, {passive:true});
/* ---- 启动 ---- */
DOCS.forEach(d => { const r = parse(d.md); d.html = r.html; d.secs = r.secs; });
renderNav(); renderDoc(); renderToc();
document.getElementById('cur').textContent = DOCS[0].title;
markNav();
</script></body></html>"""


def build_help_html():
    """生成「使用提示」单文件 HTML（文到 AI 阅读风格），内嵌操作手册与产品说明。

    内容取自 BUILDERS（guide/product/dev），与代码同源、每次请求现场生成，
    不会出现「改了代码、文档还是旧的」。供 `GET /help` 返回。
    """
    import json
    docs = [{"key": k, "title": KINDS[k], "md": BUILDERS[k]()}
            for k in ("guide", "product")]
    return _HELP_HTML.replace("__DOCS_JSON__",
                              json.dumps(docs, ensure_ascii=False))


def doc_path(kind):
    return os.path.join(DOCS, KINDS[kind] + ".md")


def ensure_doc(kind):
    return build_doc(kind)


def build_all():
    """生成三份文档并落盘；目录不可写时回退到项目目录。返回 {kind: 路径}。

    额外产出 `使用提示.html`（文到 AI 阅读风格的单文件页，与 `GET /help` 同源），
    方便不启服务时直接双击打开预览。
    """
    out = {}
    for k, name in KINDS.items():
        text = build_doc(k)
        try:
            os.makedirs(DOCS, exist_ok=True)
            p = doc_path(k)
            io.open(p, "w", encoding="utf-8").write(text)
            out[k] = p
        except OSError:
            fb = os.path.join(HERE, name + ".md")
            io.open(fb, "w", encoding="utf-8").write(text)
            out[k] = fb + "（回退到项目目录）"
    try:
        hp = os.path.join(DOCS, "使用提示.html")
        io.open(hp, "w", encoding="utf-8").write(build_help_html())
        # 同步复制配图目录，让双击本地 HTML 也能看到图
        img_src = os.path.join(HERE, "docs", "help_img")
        img_dst = os.path.join(DOCS, "help_img")
        if os.path.isdir(img_src):
            if os.path.exists(img_dst):
                shutil.rmtree(img_dst)
            shutil.copytree(img_src, img_dst)
        out["help_html"] = hp
    except OSError:
        fb = os.path.join(HERE, "使用提示.html")
        io.open(fb, "w", encoding="utf-8").write(build_help_html())
        img_src = os.path.join(HERE, "docs", "help_img")
        img_dst = os.path.join(HERE, "help_img")
        if os.path.isdir(img_src):
            if os.path.exists(img_dst):
                shutil.rmtree(img_dst)
            shutil.copytree(img_src, img_dst)
        out["help_html"] = fb + "（回退到项目目录）"
    return out


if __name__ == "__main__":
    print(f"生成时间：{dt.datetime.now():%Y-%m-%d %H:%M:%S}")
    for k, p in build_all().items():
        print(f"  {KINDS.get(k, k)} -> {p}")

"""数夫 Soonfor ERP 对接客户端 —— 产品/部件资料一键推送

接口文档：
  部件资料 POST http://api.soonfor.com/sfapi/action?code=PtData_Inter
  产品资料 POST http://api.soonfor.com/sfapi/action?code=FGData_Inter
  Header: Authorization: Basic base64(user:pass)
  Body:   {"DataId":"uuid","Datas":{"TbMst":[{...}]}}

用法：
  cli: soonfor_push.py --key <装配体key> --push products|parts|all
  api: POST /api/erp/push_all  {key, auth, base_url}
"""
from __future__ import annotations
import base64, json, uuid, urllib.request, urllib.error, time
from dataclasses import dataclass
from typing import List, Dict, Any

# ──────────────────────────────────────────────────────────────────────
# 1. 认证配置
#    2026-11-11（审计 P0-3）：不再把内网地址与账号密码写死在源码里。
#    取值优先级：config_app.json 的 erp_api_goods 段 > 环境变量 > 空（调用时明确报错）。
#    config_app.json 已在 .gitignore 中，不会随源码/打包产物分发。
# ──────────────────────────────────────────────────────────────────────
import os

DEFAULT_BASE_URL = os.environ.get("CAD_BOM_ERP_BASE_URL", "").strip()
DEFAULT_USERNAME = os.environ.get("CAD_BOM_ERP_API_GOODS_USER", "").strip()
DEFAULT_PASSWORD = os.environ.get("CAD_BOM_ERP_API_GOODS_PWD", "").strip()


def _action_url(cfg):
    """config_app.json 的 erp_api_goods 段 → 完整 action 地址。"""
    host = str(cfg.get("base_url") or "").strip().rstrip("/")
    if not host:
        if DEFAULT_BASE_URL:
            return DEFAULT_BASE_URL                # 环境变量兜底（兼容旧部署）
        raise RuntimeError(
            "ERP 地址未配置：请在 config_app.json 的 erp_api_goods.base_url 填写，"
            "或设置环境变量 CAD_BOM_ERP_BASE_URL")
    path = str(cfg.get("path") or "/sfapi/action").strip().split("?")[0]
    if not path.startswith("/"):
        path = "/" + path
    return host + path                              # code 由调用方按 part/product 拼上去


def auth_from_config(cfg=None):
    """界面可维护的推送凭据（2026-11-04）。

    用户口径「ERP 配置要能维护对应按钮的 ip 和请求」：这两个按钮以前只会用本文件里
    硬编码的 DEFAULT_*，界面改了也不生效。

    ★ 2026-11-16（用户「那得加到配置文件，然后代码得读取配置文件」）：
      材料推送原先固定借用 erp_api_goods 段的地址+账号，面板上「材料推送（写）」那行
      对应的 erp_api_push_material 段无人读取、永远空白。现在优先读独立段
      erp_api_push_material；该段 path 留空时仍回退 erp_api_goods，旧部署行为不变。

    返回 SoonforAuth（base_url = host + path，code 由 _post 按 part/product 拼）。
    """
    try:
        from common import master_crud as _mc
        if isinstance(cfg, dict):
            c = cfg
        else:
            # ★ 判据必须看**原始段**：api_cfg() 会把 erp_api 的 path 合并进来，
            #   用它判断「本段是否配了 path」永远为真，清空后就不会回退到货品资料段。
            from common import app_config as _ac
            raw = {}
            try:
                raw = dict(_ac.erp_api_push_material_settings_dict() or {})
            except Exception:                                    # noqa: BLE001
                raw = {}
            if str(raw.get("path") or "").strip():
                c = _mc.api_cfg("push_material", extra_inherit=("username", "code"))
            else:
                c = _mc.api_cfg("goods", extra_inherit=("username",))
    except Exception:                                             # noqa: BLE001
        c = cfg if isinstance(cfg, dict) else {}
    if isinstance(c, dict) and c.get("__api_disabled__"):
        raise RuntimeError(str(c.get("__api_disabled__")))
    _u = str(c.get("username") or "").strip()
    if not _u:
        _u = os.environ.get(str(c.get("username_env") or "CAD_BOM_ERP_API_GOODS_USER"), "").strip() \
             or DEFAULT_USERNAME
    _p = str(c.get("password") or "").strip()
    if not _p:
        _p = os.environ.get(str(c.get("password_env") or "CAD_BOM_ERP_API_GOODS_PWD"), "").strip() \
             or DEFAULT_PASSWORD
    return SoonforAuth(
        base_url=_action_url(c),
        username=_u,
        password=_p,
        timeout=int(c.get("timeout") or 15),
    )

# ──────────────────────────────────────────────────────────────────────
# ★ ERP 企业字典配置 —— 2026-11-05 实测 PtData_Inter 能通的值
# ──────────────────────────────────────────────────────────────────────
ERP_DICT = {
    # ★ PtData_Inter / FGData_Inter 都能通过的值（实推 Succeed=True 验证）
    "std_unit":        "SET",         # ★ funitcode=SET，唯一在 ERP 换算表配了比率的单位
    "goods_o_unit":    "SET",         # 辅助单位同主单位（1:1 换算已配）
    # ★ 2026-11-05 用户口径「来源类型得默认自制0」：接口字典 0-自制 1-外购 2-客户提供，
    #   旧注释写反了（以为 1=自制，实际 1=外购），旧推送把货品标成了外购。默认一律 0 自制；
    #   真外购的行由调用方显式传 fSrcType="1" 覆盖。
    "src_type_part":   "0",           # 0=自制（doc: 0-自制 1-外购 2-客户提供）
    "src_type_prod":   "0",           # 0=自制
    "cost_method":     "1",           # 1=移动平均（ERP Pt 表 529/643 用 1）
    "business_unit":   "SET",         # Pt 表 476/643 用 SET
    "business_unit_name": "",
    "pur_flag":        "P",           # 采购策略 订单别需求分析
    "std_to_bus_unit": 1,             # 换算比率 1:1

    # 以下实施方没在 ADM100_BaseDataBatchImp 配字典 → 空串让 _post 过滤
    "color_code":      "",
    "rmqlt_code":      "",            # 材质字典未配
    "fg_type":         "",
    "dev_property":    "",
    # ★ 2026-11-05 用户口径「生产策略得默认 O-按本订单生产」：接口字典
    #   F-按预测计划生产,O-按本订单生产,P-采购,N-不生产（fProFlag 必传字段）。
    #   旧值空串被 _post 过滤 → 产品资料里根本没发生产策略。默认 "O"。
    "pro_flag":        "O",
    "grp_code":        "",
    "design_type":     "",
    "qcmode":          "",
}

# ──────────────────────────────────────────────────────────────────────
# 分类编号 SortCode（fSortCode）—— goods_sort 表动态查 + 兜底映射
# ──────────────────────────────────────────────────────────────────────
# resolve_sort_code 太保守：多命中不猜、完全没命中就返回空。我们在它外面包两层：
#   ① 多命中时「部件名精确包含」优先 —— material 参与的匹配降权；
#   ② 返回空时兜底 —— 按 part_type + material + 部件名关键词映射默认分类。
# 全部映射基于 goods_sort 里已有的 219 条分类编号，不硬编码新编号。

# 2026-11-16 用户口径：「判断类型的规则，得取我 goods_sort 的类别编号 fsortcode 来入库」。
# 旧实现这里挂了三张（关键词 → 三位码）的硬编码表（001/002/096/RWD02…），注释还写着
# 「映射基于 goods_sort 里真实存在的分类编号」——实测全错：goods_sort.fsortcode 是
# `1.01.01` / `Pt Sort` 这种形态，而 cad_parse_parts 里 689 行有值的 sort_code
# 命中类别表 **0 行**，推 ERP 必然报「无取号规则」。三张表（含未使用的
# _PLATE_FAMILY_FALLBACK）已整段删除：编号只允许 resolve_sort_code 从 goods_sort 现查，
# 查不到就留空，由复核页列成「缺分类编号」交人工点选，绝不自造号。


_SORT_INDEX_CACHE = None            # goods_sort 索引懒加载 + 缓存
def _get_sort_index():
    """懒加载 goods_sort 索引（biz_erp_autocode.sort_index）。
    索引不可用/数据库连不上时返回 None —— 上层收到后回落为空 SortCode。"""
    global _SORT_INDEX_CACHE
    if _SORT_INDEX_CACHE is not None:
        return _SORT_INDEX_CACHE if _SORT_INDEX_CACHE.get("ok") else None
    try:
        from business_logic.biz_erp_autocode import sort_index as _si
        idx = _si()
        _SORT_INDEX_CACHE = idx
        if idx.get("ok") and idx.get("rows"):
            return idx
    except Exception:                                             # noqa: BLE001
        pass
    _SORT_INDEX_CACHE = {"ok": False, "rows": []}
    return None


def _resolve_with_name_priority(idx, name: str, material: str = "",
                                part_type: str = "") -> str:
    """多命中时部件名优先 —— 只拿 name 单独匹配的候选，material 参与的降权。

    resolve_sort_code 同时把 name + material 一起丢进去模糊匹配，导致
    「内六角沉头螺钉 + material=316」同时命中 053/052/067/070 四个（052/067/070 是
    316L 材料类）。我们只让部件名命中的才算数。

    ★ 2026-11-16：part_type 一起传进去 —— 类别表兜底要按「板 / 封边 / 五金」等关键词
      落到对应大类的「其它」类，只给 name 会漏掉「抽屉箱体(part_type=板材)」这类行。
    """
    try:
        from business_logic.biz_erp_autocode import resolve_sort_code
        code, src, note = resolve_sort_code(
            {"name": name, "material": "", "sort_code": "", "part_type": part_type}, idx)
        if code:
            return code
        # 部件名单独没命中，再试 material 单独
        if material:
            code2, src2, note2 = resolve_sort_code(
                {"name": "", "material": material, "sort_code": "",
                 "part_type": part_type}, idx)
            if code2:
                return code2
    except Exception:                                             # noqa: BLE001
        pass
    return ""


def _sort_code(name: str, material: str = "", part_type: str = "") -> str:
    """部件名+材质 → goods_sort 里的真实分类编号 fSortCode。

    2026-11-16 按用户口径重写：**编号只能来自 goods_sort，查不到就留空**。
      ① 部件名**单独**走 resolve_sort_code（material 不参与，避免多命中）
      ② material 单独走 resolve_sort_code（兜底）
      ③ 都不中 → ""（复核页列成「缺分类编号」，由人工在弹窗里选）
    旧实现的三张关键词表（名→096/001/RWD02…、材质→052/066…）已删除 ——
    那些编号在 goods_sort.fsortcode 里 0 命中，是自造号。
    """
    idx = _get_sort_index()
    if idx is None:
        return ""                       # 类别表不可用时不编造编号
    return _resolve_with_name_priority(idx, name, material, part_type)


def _product_sort_code(name: str) -> str:
    """产品行的 fSortCode —— 用户口径「得把产品类别传过去」：产品必带类别，不许空着发。

    只认**产品类别树**（fgoodstype=1）里的精确/模糊命中，判不出就兜底「其它」
    产品类别（ensure_other_category，判不出绑其它 的既定口径）。
    空串仅在类别库彻底不可用时出现（此时 _post 会滤掉该字段，不硬造号）。
    """
    try:
        from business_logic.biz_erp_sort_save import resolve_product_sort_code
        return resolve_product_sort_code(name) or ""
    except Exception:                                             # noqa: BLE001
        return ""

# 材质字典 —— 实施方未配，硬编码值（FG25/GB01/JG01/AL01/SS01/RB01）在 ERP 里无效
# 留空让 _post() 过滤掉 fRmQltCode / fRmQltName，ERP 才接受
def _rmq_code(material: str) -> str:
    return ""


# ──────────────────────────────────────────────────────────────────────
# 2. SoonforERP 客户端
# ──────────────────────────────────────────────────────────────────────
@dataclass
class SoonforAuth:
    base_url: str = DEFAULT_BASE_URL
    username: str = ""
    password: str = ""
    timeout: int = 15

    @property
    def header(self) -> Dict[str, str]:
        token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        return {"Authorization": f"Basic {token}", "Content-Type": "application/json"}


class SoonforERP:
    """数夫 ERP 接口调用器（Soonfor C/S 版本 HTTP 网关）"""

    CODE_PART = "PtData_Inter"       # 部件资料
    CODE_PRODUCT = "FGData_Inter"    # 产品资料
    CODE_MATERIAL = "RmData_Inter"   # 原料/材料资料（新增 2026-11-05）

    @staticmethod
    def code_material():
        """材料推送的业务码：优先 config_app.json 的 erp_api_push_material.code。

        ★ 2026-11-16：原先只认类常量 CODE_MATERIAL，ERP 配置页改了也不生效。
        段不存在 / code 留空 → 仍用 RmData_Inter（旧部署行为不变）。
        """
        try:
            from common import app_config as _ac
            v = str((_ac.erp_api_push_material_settings_dict() or {}).get("code") or "").strip()
            return v or SoonforERP.CODE_MATERIAL
        except Exception:                                        # noqa: BLE001
            return SoonforERP.CODE_MATERIAL

    def __init__(self, auth: SoonforAuth):
        self.auth = auth

    # ── 通用请求 ──
    def _post(self, code: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        # 安全过滤：把空串（实施方没配字典）删掉不传
        # 数值 0 和字符串 "0" 保留 —— 它们可能是有效业务值
        cleaned = []
        for item in items:
            c = {k: v for k, v in item.items() if not (isinstance(v, str) and v == "")}
            cleaned.append(c)
        url = f"{self.auth.base_url}?code={code}"
        payload = {"DataId": uuid.uuid4().hex, "Datas": {"TbMst": cleaned}}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self.auth.header, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.auth.timeout) as resp:
                body = resp.read().decode("utf-8")
                # 数夫返回可能是 JSON 或纯文本 JSON
                return json.loads(body) if body else {"Succeed": False, "ErrorMessage": "empty response"}
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace") if e.fp else ""
            return {"Succeed": False, "Status": str(e.code), "ErrorMessage": f"HTTP {e.code}: {body[:300]}"}
        except urllib.error.URLError as e:
            return {"Succeed": False, "Status": "URLError", "ErrorMessage": str(e.reason)}
        except Exception as e:
            return {"Succeed": False, "Status": type(e).__name__, "ErrorMessage": str(e)}

    # ── 业务方法 ──
    def push_parts(self, items: List[Dict]) -> Dict:
        return self._post(self.CODE_PART, items)

    def push_products(self, items: List[Dict]) -> Dict:
        return self._post(self.CODE_PRODUCT, items)

    # ★ 2026-11-05：材料/原料推送（RmData_Inter；2026-11-16 起业务码可由配置覆盖）
    def push_materials(self, items: List[Dict]) -> Dict:
        return self._post(self.code_material(), items)


# ──────────────────────────────────────────────────────────────────────
# 3. BOM → Soonfor TbMst 字段映射（核心转换）
# ──────────────────────────────────────────────────────────────────────
def _ascii_only(s: str) -> str:
    """把任意字符串转 ASCII-only（数夫 fGoodsCode 不允许中文）。
    策略：直接去掉非 ASCII 字符，保留字母数字 - _ x X"""
    return "".join(c for c in s if ord(c) < 128)


def _is_erp_code(s: str) -> bool:
    """material_code 是否已是 ERP 真实编码（纯 ASCII、≥5 字符）。

    与 `backend/web_api._is_erp_code` 同口径：那边是入口判定，这里是落报文前的
    最后一道，不跨层 import（web_api 会 import 本模块，反向 import 会成环）。
    """
    import re as _re
    if not s or len(s) < 5:
        return False
    return not _re.search(r'[^\x00-\x7F×\s*/\\*]', s)


def _goods_code(prefix: str, name: str, spec: str) -> str:
    """生成唯一料号：全 ASCII，最长 35 字符（数夫 fGoodsCode 限制）"""
    prefix = _ascii_only(prefix) or "CADBOM"
    name_ascii = _ascii_only(name) or "PART"
    # spec 里的 × 换成 x，其他非 ASCII 去掉
    spec_clean = _ascii_only(spec.replace("×", "x"))[:14]
    base = f"{prefix}-{name_ascii}-{spec_clean}"
    safe = "".join(c for c in base if c.isalnum() or c in "-_xX")
    return (safe or uuid.uuid4().hex[:12].upper())[:35] or uuid.uuid4().hex[:12].upper()


# （2026-11-11 删除 _sort_code_OLD / _rmq_code_OLD：二者引用了从未定义的
#  PART_TYPE_TO_SORTCODE / MATERIAL_TO_RMQCODE，是潜在 NameError 的死代码；
#  线上字段映射由上方 _sort_code(273) / _rmq_code(320) 承担。）

def parts_to_tbms(parts: List[Dict], product_prefix: str) -> List[Dict]:
    """assembly meta['parts'] → Soonfor TbMst[部件] 数组（ERP_DICT 驱动）"""
    D = ERP_DICT
    tbms = []
    seen = set()
    _code_counts = {}  # fGoodsCode → 已用次数（处理重复编码）
    for p in parts:
        name = p.get("name", "(未命名)")
        spec = p.get("spec", "")
        mat = p.get("material", "")
        key = (name, spec, mat)
        if key in seen: continue
        seen.add(key)
        code = _goods_code(product_prefix, name, spec)
        # ★ 防 fGoodsCode 重复（ERP 有唯一索引）：重复时加 -1/-2 后缀
        if code in _code_counts:
            _code_counts[code] += 1
            base = code[:33]  # 留 2 字符给后缀
            code = f"{base}-{_code_counts[code]}"
        else:
            _code_counts[code] = 0
        # 材质/分类字典 —— 空串时 Code/Name 一起空（否则 ERP 报"材质[xxx]无效"）
        rmq_code = _rmq_code(mat)
        sort_code = _sort_code(name, material=mat, part_type=p.get("part_type") or "")
        tbms.append({
            "fGoodsCode":     code,
            "fGoodsName":     name,
            "fAlias":         f"{product_prefix}-{name}",
            "fEName":         "",
            "fSizeDesc":      spec,
            "fQuickQuery":    name[:4],
            "fSortCode":      sort_code,
            "fClrCode":       D["color_code"],
            "fClrName":       "",
            "fRmQltCode":     rmq_code,
            "fRmQltName":     mat if rmq_code else "",
            "fSrcType":       D["src_type_part"],
            "fIfCategory":    "0",
            "fStdUnit":       D["std_unit"],
            "fGoodsOUnit":    D["goods_o_unit"],
            "fNetWeight":     0,
            "fGrossWeight":   0,
            "fBarType":       "",
            "fBarCodeScheme": "",
            "fPicNo":         "",
            "fIfUse":         "1",
            "fIfPublicPt":    "0",
            "fIfCutPt":       "0",
            "fIfReserve":     "0",
            "fIfStkByMO":     "0",
            "fIfStkByOrd":    "0",
            "fIfVirtual":     "0",
            "fOutMultiple":   0,
            "fCuft":          0,
            "fCuM3":          0,
            "fBusinessUnit":  D["business_unit"],
            "fBusinessUnitName": D["business_unit_name"],
            "fPurFlag":       D["pur_flag"],
            "fStdToBusUnit":  D["std_to_bus_unit"],
            "fEconomicQty":   0,
            "fQCMode":        D["qcmode"],
            "fRemark":        f"来自 CAD→BOM 自动化 | 数量×{p.get('qty',1)} | AI补={'是' if p.get('ai') else '否'}",
        })
    return tbms


def products_to_tbms(products: List[Dict]) -> List[Dict]:
    """assembly meta['products'] → Soonfor TbMst[产品] 数组（ERP_DICT 驱动）"""
    D = ERP_DICT
    tbms = []
    for prod in products:
        name = prod.get("product_name") or prod.get("name") or "(未命名)"
        prefix = prod.get("product_prefix") or prod.get("prefix") or name[:12]
        spec = prod.get("spec", {}) or {}
        W = spec.get("W", ""); D_ = spec.get("D", ""); H = spec.get("H", "")
        size_desc = f"{W}×{D_}×{H}".replace("×None","").strip("×")
        code = _goods_code(prefix, name.replace("框架图", ""), "")[:35] or uuid.uuid4().hex[:12].upper()
        # 材质名空串时一起空（同 parts）
        rmq_code = D["rmqlt_code"]
        tbms.append({
            "fGoodsCode":     code,
            "fGoodsName":     name,
            "fSrcType":       D["src_type_prod"],
            "fEdition":       time.strftime("%Y.%m"),
            "fAlias":         name,
            "fEName":         "",
            "fSizeDesc":      size_desc,
            "fQuickQuery":    prefix[:6],
            # ★ 2026-11-05 用户口径「得把产品类别传过去」：产品必带类别，
            #   判不出兜底「其它」产品类别，绝不发无类别产品资料。
            "fSortCode":      _product_sort_code(name),
            "fClrCode":       D["color_code"],
            "fClrName":       "",
            "fRmQltCode":     rmq_code,
            "fRmQltName":     "" if not rmq_code else "",     # 产品资料暂无材质
            "fFgType":        D["fg_type"],
            "fDevProperty":   D["dev_property"],
            # ★ 2026-11-05 用户口径「生产策略得默认 O-按本订单生产」（fProFlag 必传）。
            "fProFlag":       D["pro_flag"],
            "fPurFlag":       D["pur_flag"],       # ★ 采购策略（字段名 fPurFlag 不是 fPudProd）
            "fStdToBusUnit":  D["std_to_bus_unit"], # ★ 单位换算比率（否则 t_BOMM_UnitExchange.fToQty NULL）
            "fCFlag":         "0",
            "fIfCategory":    "0",
            "fIfUse":         "1",
            "fStdUnit":       D["std_unit"],
            "fGoodsOUnit":    D["goods_o_unit"],
            "fNetWeight":     0,
            "fGrossWeight":   0,
            "fCtnL":          0,
            "fCtnW":          0,
            "fCtnH":          0,
            "fPackCtn":       1,
            "fPackPcs":       1,
            "fCostMethod":    D["cost_method"],
            "fLT":            0,
            "fGrpCode":       D["grp_code"],
            "fBarType":       "",
            "fBarCodeScheme": "",
            "fPicNo":         "",
            "fBarCodeScheme2":"",
            "fDesignType":    D["design_type"],
            "fEconomicQty":   0,
            "fOutMultiple":   0,
            "fBusinessUnit":  D["business_unit"],
            "fBusinessUnitName": D["business_unit_name"],
            "fRemark":        "CAD→BOM 自动化产出",
        })
    return tbms


def materials_to_tbmst(materials: List[Dict]) -> List[Dict]:
    """material_master 行 → Soonfor TbMst[原料 RmData_Inter] 数组

    原料推送和部件/产品的差别：
      - fSrcType 用 "2"（ERP 原料字典：1=自制 2=外购/原料）
      - fSortCode 按 category 反查 goods_sort 分类编号
      - fStdUnit 用 price_unit / purchase_unit（有则用，没有回落 ERP_DICT.std_unit）
      - fWeight / fNetWeight 用 density × 1（给个占位，让 ERP 有数值）
      - 推完 ERP 自动返回的 erp_id / goods_code 我们会存回 material_master
    """
    D = ERP_DICT
    tbms = []
    seen_codes = set()
    for m in materials:
        mk = (m.get("match_key") or m.get("material_code") or "").strip()
        name = (m.get("name") or mk or "(未命名)").strip()
        category = (m.get("category") or "").strip()
        # fGoodsCode：★ 2026-11-23 优先用 material_code —— 数夫 GetAutoCodeValue 取到的真号
        #   （推送时先取号再建档，用的必须是刚取到的那个号，不能另造 M- 号，否则 ERP 里
        #   出现一条取过号却不存在的料）。只有没有真号时才回落本地 ASCII 化料号。
        mc = (m.get("material_code") or "").strip()
        if _is_erp_code(mc):
            code = _ascii_only(mc)[:35]
        else:
            raw_code = _ascii_only(mk or name) or "MAT"
            code = f"M-{raw_code[:30]}" if raw_code else f"M-{uuid.uuid4().hex[:10]}"
        # 防重复
        if code in seen_codes:
            code = f"{code}-{uuid.uuid4().hex[:4]}"
        seen_codes.add(code)

        # fSortCode：优先用 material_master 行里已填的 sort_code（用户在前端下拉选的）；
        #   为空时才走自动匹配（goods_sort 反查，查不到留空由人工选号）
        existing_sc = (m.get("sort_code") or "").strip()
        if existing_sc:
            sort_code = existing_sc
        else:
            # ★ 2026-11-16 修复：这里原先调用 _fallback_sort_by_name / _fallback_sort_by_material，
            #   而那两个函数已在内层重写时删除（F821 未定义名，走到该分支会 NameError）。
            #   按当前口径：分类编号只能来自 goods_sort，_sort_code 内部已做「名优先、材质兜底」，
            #   查不到就留空由人工选号，不再自造关键词编号。
            sort_code = _sort_code(name, material=mk)

        # fStdUnit：优先用本地 price_unit / purchase_unit，都没有回落到 ERP_DICT.std_unit
        # ★ 2026-11-05 修复：如果 _unit_code_from_label 返回空（ERP 字典里没这个中文单位），
        #   强制回落 SET —— ERP RmData_Inter 不接受空的 fStdUnit，空会报 ZD1145e 非法值
        local_unit = (m.get("price_unit") or m.get("purchase_unit") or "").strip()
        std_unit = ""
        if local_unit:
            std_unit = _unit_code_from_label(local_unit)
        if not std_unit:
            std_unit = D["std_unit"]        # 最终保底 SET —— ERP 一定有这个单位

        # fNetWeight / fGrossWeight：density（g/cm³）→ kg/m³ 换算 1000
        density = float(m.get("density") or 0)
        net_wt = round(density * 1000, 3) if density else 0

        # 价格
        price = float(m.get("price") or 0)
        currency = (m.get("currency") or "").strip() or "RMB"

        tbms.append({
            "fGoodsCode":       code,
            "fGoodsName":       name,
            "fAlias":           mk or name,
            "fEName":           "",
            "fSizeDesc":        (m.get("spec_note") or "").strip()[:255],
            "fQuickQuery":      name[:4],
            "fSortCode":        sort_code,
            "fClrCode":         D["color_code"],
            "fClrName":         "",
            "fRmQltCode":       D["rmqlt_code"],
            "fRmQltName":       "",
            "fSrcType":         "2",          # ★ 原料/外购 = "2"（1=自制 同部件/产品）
            "fIfCategory":      "0",
            "fStdUnit":         std_unit,
            "fBusinessUnit":    D["business_unit"],
            "fBusinessUnitName": D["business_unit_name"],
            "fStdToBusUnit":    D["std_to_bus_unit"],
            "fGoodsOUnit":      std_unit,
            "fStdToGoodsOUnit": D["std_to_bus_unit"],
            "fStkUnit":         std_unit,
            "fStdToStkUnit":    D["std_to_bus_unit"],
            "fPrice":           price,
            "fCurrency":        currency,
            "fWeightUnitCode":  std_unit,
            "fNetWeight":       net_wt,
            "fGrossWeight":     net_wt,
            "fQCMode":          D["qcmode"],
            "fPurFlag":         D["pur_flag"],
            "fPicNo":           "",
            "fIfUse":           "1",
            "fRemark":          f"本地材料同步 | category={category} | price_basis={m.get('price_basis','')}",
            "__local_match_key": mk,          # ★ 不推 ERP —— 仅本地用：推成功后把 ERP 返回的 erp_id 写回 material_master
            "__local_goods_code": code,
        })
    return tbms


def _unit_code_from_label(label: str) -> str:
    """中文/英文单位 → ERP funitcode（SET/PCS/S024/S99 等）"""
    if not label:
        return ""
    try:
        from common.db_common import engine
        from sqlalchemy import text
        eng = engine()
        with eng.connect() as c:
            # funitcode=PCS 的 funitname 是 "个"，funitcode=S024 funitname "块"，SET funitname "套"
            # 也可能在 unit_alias 表有别名
            row = c.execute(text(
                "SELECT TOP 1 funitcode FROM erp_dict_unit "
                "WHERE funitname=:n OR funitname LIKE :like OR funitcode=:uc "
                "ORDER BY CASE WHEN funitname=:n THEN 0 ELSE 1 END"
            ), {"n": label.strip(), "like": f"%{label.strip()}%", "uc": label.strip()}).scalar()
            if row:
                return row
    except Exception:
        pass
    # 硬编码兜底（常用几个）
    LABEL_TO_CODE = {
        "个": "PCS", "piece": "PCS",
        "套": "SET",
        "张": "S024", "块": "S024",
        "公斤": "S99", "kg": "S99",
        "米": "S025", "m": "S025",
        "平方米": "S026", "m2": "S026",
    }
    return LABEL_TO_CODE.get(label.strip().lower(), "")


# ──────────────────────────────────────────────────────────────────────
# 4. 一键推送（同时生成 + 推 ERP + 返回报告）
# ──────────────────────────────────────────────────────────────────────
def push_all_to_erp(parts: List[Dict], products: List[Dict],
                    auth: SoonforAuth,
                    push_parts_flag: bool = True,
                    push_products_flag: bool = True) -> Dict[str, Any]:
    """完整推送流程：转换 → 调用数夫 → 汇总报告"""
    prefix = (products[0].get("product_prefix") if products else "") or "CADBOM"
    # 快速探活：ERP 不可达时数秒内失败，避免产品/部件两次调用各等满 timeout。
    import socket as _socket, urllib.parse as _up
    _u = _up.urlsplit(auth.base_url)
    _host, _port = _u.hostname, (_u.port or (443 if _u.scheme == "https" else 80))
    if _host:
        try:
            with _socket.create_connection((_host, _port), timeout=3.0):
                pass
        except OSError as e:
            return {"success": False, "products": 0, "parts": 0,
                    "errors": ["ERP 连接失败（%s:%s，%s）：请确认 ERP 已启动、网络可达"
                               % (_host, _port, type(e).__name__)],
                    "details": []}
    erp = SoonforERP(auth)
    report = {"products": 0, "parts": 0, "errors": [], "details": []}

    # 4a. 产品资料
    if push_products_flag and products:
        tbms = products_to_tbms(products)
        resp = erp.push_products(tbms)
        report["products"] = len(tbms)
        report["details"].append({"type": "product", "count": len(tbms), "response": resp})
        if not resp.get("Succeed"):
            report["errors"].append(f"产品资料推送失败: {resp.get('ErrorMessage','?')}")

    # 4b. 部件资料
    if push_parts_flag and parts:
        tbms = parts_to_tbms(parts, prefix)
        resp = erp.push_parts(tbms)
        report["parts"] = len(tbms)
        report["details"].append({"type": "part", "count": len(tbms), "response": resp})
        if not resp.get("Succeed"):
            report["errors"].append(f"部件资料推送失败: {resp.get('ErrorMessage','?')}")

    report["success"] = len(report["errors"]) == 0
    return report


# ──────────────────────────────────────────────────────────────────────
# 5. CLI（给 _scratch 脚本调用 + 独立测试）
# ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse, pathlib, sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta", help="assembly meta JSON 路径（可选，不传则读最新 iso）")
    ap.add_argument("--base-url", default=None, help="默认取 config_app.json / 环境变量")
    ap.add_argument("--user", default=None, help="默认取 config_app.json / 环境变量")
    ap.add_argument("--passwd", default=None, help="默认取 config_app.json / 环境变量")
    ap.add_argument("--push", choices=["products","parts","all"], default="all")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不推 ERP")
    args = ap.parse_args()

    # 读 meta
    if args.meta:
        meta = json.load(open(args.meta, encoding="utf-8"))
    else:
        out = pathlib.Path("导出/装配示意图")
        latest = sorted(out.glob("*_iso.json"), key=lambda p: p.stat().st_mtime)[-1]
        meta = json.load(open(latest, encoding="utf-8"))
        print(f"📂 读取 {latest}")

    parts = meta.get("parts") or []
    products = meta.get("products") or meta.get("distinct_products") or []
    prefix = (products[0].get("product_prefix") if products else "") or "CADBOM"

    print(f"📦 产品: {len(products)} 套，部件样件: {len(parts)} 种")

    # 预览
    prod_tbms = products_to_tbms(products)
    part_tbms = parts_to_tbms(parts, prefix)
    print(f"\n📋 产品资料 TbMst ({len(prod_tbms)} 条):")
    for t in prod_tbms: print(f"  {t['fGoodsCode']:25s} {t['fGoodsName']}")
    print(f"\n📋 部件资料 TbMst ({len(part_tbms)} 条):")
    for t in part_tbms: print(f"  {t['fGoodsCode']:30s} {t['fGoodsName']:12s} mat={t['fRmQltCode']} sort={t['fSortCode']}")

    if args.dry_run:
        print("\n✅ DRY RUN — 未推送 ERP")
        sys.exit(0)

    # 推送（凭据：config_app.json > 环境变量，命令行参数仅作覆盖）
    auth = auth_from_config()
    if args.base_url:
        auth.base_url = args.base_url
    if args.user:
        auth.username = args.user
    if args.passwd:
        auth.password = args.passwd
    report = push_all_to_erp(parts, products, auth,
                             push_products_flag=args.push in ("products","all"),
                             push_parts_flag=args.push in ("parts","all"))

    print(f"\n{'✅ 成功' if report['success'] else '❌ 失败'} — 产品 {report['products']} 条, 部件 {report['parts']} 条")
    for e in report["errors"]: print(f"  ❌ {e}")
    for d in report["details"]:
        resp = d.get("response", {})
        print(f"  [{d['type']}] Succeed={resp.get('Succeed')}  Status={resp.get('Status')}  Msg={resp.get('ErrorMessage','')[:80]}")

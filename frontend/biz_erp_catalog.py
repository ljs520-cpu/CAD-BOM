"""ERP 通用接口数据拉取"""
import os
import urllib.request, json, base64, time
from typing import Dict, List, Optional

# 2026-11-11（审计 P0-3）：地址与凭据不再写死在源码。
#   地址：CAD_BOM_ERP_CATALOG_URL > config_app.json 的 erp_api_goods.base_url 派生
#   凭据：环境变量（username_env / password_env）> config_app.json 明文段
_CATALOG_URL = os.environ.get("CAD_BOM_ERP_CATALOG_URL", "").strip()


def _cfg_goods():
    try:
        from common import master_crud as _mc
        return _mc.api_cfg("goods") or {}
    except Exception:                                            # noqa: BLE001
        return {}


def _resolve_url() -> str:
    if _CATALOG_URL:
        return _CATALOG_URL
    host = str(_cfg_goods().get("base_url") or "").strip().rstrip("/")
    if host:
        return host + "/sfapi/BaseFormInter/GetData"
    return ""


def _resolve_auth():
    c = _cfg_goods()
    u = os.environ.get(str(c.get("username_env") or "CAD_BOM_ERP_API_GOODS_USER"), "").strip()
    p = os.environ.get(str(c.get("password_env") or "CAD_BOM_ERP_API_GOODS_PWD"), "").strip()
    return (u or str(c.get("username") or "").strip(),
            p or str(c.get("password") or "").strip())


class SoonforCatalog:
    """从 Soonfor ERP BaseFormInter/GetData 拉取基础资料"""

    def __init__(self, base_url: str = "", username: str = "", password: str = ""):
        base_url = base_url or _resolve_url()
        if not base_url:
            raise RuntimeError(
                "ERP 基础资料地址未配置：请设置环境变量 CAD_BOM_ERP_CATALOG_URL，"
                "或在 config_app.json 的 erp_api_goods.base_url 填写主机地址")
        _u, _p = _resolve_auth()
        username = username or _u
        password = password or _p
        self.base_url = base_url
        self.auth = f"Basic {base64.b64encode(f'{username}:{password}'.encode()).decode()}"

    def _get(self, form_code: str, inter_code: str, fields: str = "*",
             where: str = "1=1", order: str = "") -> Optional[List[Dict]]:
        body = json.dumps({
            "fFormCode": form_code,
            "InterInfoList": [{
                "fInterCode": inter_code,
                "fReturnFields": fields,
                "fOthWhere": where,
                "fOrder": order,
                "fIfOpenCustomFld": False
            }],
            "fUserCode": "Administrator",
            "fUserName": "System Manager"
        }).encode()
        req = urllib.request.Request(self.base_url, data=body,
                                     headers={"Authorization": self.auth, "Content-Type": "application/json"})
        try:
            d = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace"))
            if d.get("Succeed"):
                data = d.get("Data") or {}
                inter_list = data.get("InterDataList") or []
                if inter_list:
                    return inter_list[0].get("Data") or []
            return None
        except Exception:
            return None

    def list_parts(self) -> List[Dict]:
        """拉 ERP 现有部件清单"""
        return self._get("ADM100_BaseDataBatchImp", "Pt",
                         "fGoodsCode,fGoodsID,fGoodsName,fGoodsType,fnh,fnl,fnw,fQuickQuery,fSizeDesc,fStdUnit") or []

    def list_products(self) -> List[Dict]:
        """拉 ERP 现有产品清单（FG form）"""
        return self._get("ADM100_BaseDataBatchImp", "FG",
                         "fGoodsCode,fGoodsID,fGoodsName,fGoodsType,fQuickQuery,fSortCode,fStdUnit") or []

    def list_any(self, inter_code: str, fields: str = "*") -> List[Dict]:
        """通用拉取（试任意 InterCode）"""
        return self._get("ADM100_BaseDataBatchImp", inter_code, fields) or []

    def list_units(self) -> List[Dict]:
        """从 ERP ADM009_FrmUnit 拉单位字典（funitcode/funitname）"""
        body = {
            "fFormCode": "ADM009_FrmUnit",
            "InterInfoList": [{"fInterCode": "ADM009_FrmUnit_QUERY",
                               "fReturnFields": "fUnitCode,fUnitName",
                               "fOthWhere": "1=1", "fOrder": "",
                               "fIfOpenCustomFld": False}],
            "fUserCode": "Administrator", "fUserName": "System Manager"
        }
        import urllib.request, json
        req = urllib.request.Request(self.base_url.replace("/sfapi/action", "/sfapi/BaseFormInter/GetData"),
                                     data=json.dumps(body).encode(),
                                     headers={"Authorization": self.auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                d = json.loads(resp.read().decode("utf-8", "replace"))
            inter = (d.get("Data") or {}).get("InterDataList") or []
            self.last_error = ""
            return inter[0].get("Data", []) if inter else []
        except Exception as e:                                   # noqa: BLE001
            # ★ 2026-11-16（同步 ERP 主数据报错排查）：原来这里 `except: return []`
            #   把「ERP 连不上」伪装成「ERP 返回空列表 · 0 条」，用户以为 ERP 真没单位数据。
            #   改为记住失败原因（可直出的中文诊断），由 sync_units_to_db 区分两种情况。
            from common.sfapi_client import describe_net_error
            self.last_error = describe_net_error(e, req.full_url)
            return []

    def sync_units_to_db(self, db_path: str = None) -> Dict:
        """拉 ERP 单位字典 → 写本地库（★ 2026-11-06：SQL Server，不再用 SQLite）。

        ★ db_path 参数保留仅为向后兼容（老调用方还传 data/erp_dict.db），
          **已完全忽略** —— 数据统一落 SQL Server 的 erp_dict_unit 表，
          由 business_logic/biz_erp_dict.py 统一读写。
        """
        from business_logic import biz_erp_dict as _dict
        rows = self.list_units()
        if not rows:
            err = getattr(self, "last_error", "")
            if err:
                # ERP 连不上 ≠ ERP 没有数据：必须分开报，否则用户会去查「ERP 单位表是不是空的」
                return {"ok": False, "error": "拉取 ERP 单位字典失败：%s" % err, "count": 0}
            return {"ok": False, "error": "ERP 返回空列表（接口已通，但单位表没有返回任何行）",
                    "count": 0}
        res = _dict.upsert_units(rows)
        return {"ok": bool(res.get("ok")),
                "count": len(rows),
                "added": res.get("added", 0),
                "updated": res.get("updated", 0),
                "unchanged": res.get("unchanged", 0),
                "storage": "SQLServer:erp_dict_unit",
                "message": res.get("message", ""),
                "synced_at": time.strftime("%Y-%m-%d %H:%M:%S")}

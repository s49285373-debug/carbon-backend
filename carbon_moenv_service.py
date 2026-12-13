import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import get_current_user
from db import try_get_db_connection

router = APIRouter(prefix="/api/carbon", tags=["Carbon MOENV Service"])

BASE_DIR = Path(__file__).resolve().parent
SEED_JSON_PATH = BASE_DIR / "moenv_cfp_seed_data.json"
# 文獻推估補充係數（EXT- 開頭，由 build_extra_factors.py 產生）：環境部查無的速食、便當、手搖飲、零食、非食品等
EXTRA_JSON_PATH = BASE_DIR / "extra_emission_factors.json"
CONFIG_JSON_PATH = BASE_DIR / "carbon_estimation_config.json"

DEFAULT_CATEGORY_AVERAGES: Dict[str, Dict[str, Any]] = {
    "utility": {"label": "水電瓦斯", "avg_kg_co2e": 0.474, "unit": "度"},
    "food": {"label": "餐飲食物", "avg_kg_co2e": 1.45, "unit": "份"},
    "beverage": {"label": "樂活飲品", "avg_kg_co2e": 0.32, "unit": "瓶/杯"},
    "living": {"label": "生活民生", "avg_kg_co2e": 0.78, "unit": "件"},
    "transport": {"label": "運輸交通", "avg_kg_co2e": 0.12, "unit": "公里"},
    "electronics": {"label": "電子產品", "avg_kg_co2e": 18.5, "unit": "件"},
    "packaging": {"label": "包裝耗材", "avg_kg_co2e": 0.1, "unit": "件"},
}

DEFAULT_DISPLAY_CATEGORIES: Dict[str, str] = {
    "food": "食品飲料",
    "beverage": "食品飲料",
    "packaging": "包裝耗材",
}
PACKAGING_NAME_HINTS = ("袋", "吸管", "紙杯", "塑膠杯", "餐盒", "便當盒", "紙箱", "保鮮膜", "包材")

_FACTOR_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
_FACTOR_CACHE_TTL = 30.0
_FACTOR_LOCK = threading.Lock()


def load_estimation_config() -> Dict[str, Any]:
    default_cfg: Dict[str, Any] = {
        "confidence_threshold": 0.75,
        "fallback_category_key": "food",
        "electricity_factor": {"kg_co2e_per_kwh": 0.471, "basis": "民生住宅電力排碳係數"},
        "high_carbon_item_kg": 0.5,
        "alert": {"pending_threshold": 15, "cooldown_hours": 6},
        "weekly_alert": {"threshold_kg": 15},
        "carbon_split": {
            "direct_ratio": 0.70,
            "hidden_ratio": 0.30,
            "basis": "依系統碳排拆算規則區分為直接碳足跡與隱形碳成本",
        },
        "display_categories": {},
        "category_averages": {},
        "advice_groups": [],
    }
    if CONFIG_JSON_PATH.exists():
        try:
            with CONFIG_JSON_PATH.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    merged = {**default_cfg, **loaded}
                    for key in ("carbon_split", "electricity_factor", "alert", "weekly_alert"):
                        merged[key] = {**default_cfg[key], **(loaded.get(key) or {})}
                    return merged
        except Exception:
            pass
    return default_cfg


def get_electricity_factor() -> float:
    cfg = load_estimation_config()
    try:
        val = float((cfg.get("electricity_factor") or {}).get("kg_co2e_per_kwh", 0.471))
        return val if val > 0 else 0.471
    except (TypeError, ValueError):
        return 0.471


def to_display_category(category_key: str, item_name: str = "") -> str:
    """將細分類別對應至碳帳本三大類：食品飲料／日用品／包裝耗材（表 4-1-1-2-1-2-1-1）。"""
    if any(h in (item_name or "") for h in PACKAGING_NAME_HINTS):
        return "包裝耗材"
    cfg_map = load_estimation_config().get("display_categories") or {}
    mapping = {**DEFAULT_DISPLAY_CATEGORIES, **cfg_map}
    return mapping.get(category_key or "", "日用品")


def get_carbon_split() -> Dict[str, Any]:
    cfg = load_estimation_config()
    split = cfg.get("carbon_split") or {}
    direct_ratio = float(split.get("direct_ratio", 0.70))
    hidden_ratio = float(split.get("hidden_ratio", 0.30))
    if direct_ratio + hidden_ratio <= 0:
        direct_ratio, hidden_ratio = 0.70, 0.30
    return {
        "direct_ratio": direct_ratio,
        "hidden_ratio": hidden_ratio,
        "basis": str(split.get("basis") or "系統預設碳排拆算比例"),
    }


def load_extra_factors() -> List[Dict[str, Any]]:
    """讀取文獻推估補充係數；檔案不存在或格式錯誤時回傳空清單。"""
    if not EXTRA_JSON_PATH.exists():
        return []
    try:
        with EXTRA_JSON_PATH.open("r", encoding="utf-8") as f:
            return list(json.load(f).get("emission_factors") or [])
    except Exception:
        return []


def load_seed_data() -> Dict[str, Any]:
    """環境部種子係數 + 文獻推估補充係數（環境部優先，代碼不重複）。"""
    if SEED_JSON_PATH.exists():
        with SEED_JSON_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        codes = {f.get("factor_code") for f in data.get("emission_factors", [])}
        data["emission_factors"] = list(data.get("emission_factors", [])) + [
            f for f in load_extra_factors() if f.get("factor_code") not in codes
        ]
        return data
    cfg = load_estimation_config()
    return {
        "source": {
            "name": "環境部產品碳足跡資訊網",
            "url": "https://cfp.moenv.gov.tw/WebPage/Index.aspx",
            "announce_year": "115年",
            "confidence_threshold": float(cfg.get("confidence_threshold", 0.75)),
        },
        "category_averages": DEFAULT_CATEGORY_AVERAGES,
        "emission_factors": [],
    }


def _normalize_factor_row(r: Dict[str, Any]) -> Dict[str, Any]:
    split = get_carbon_split()
    direct_ratio = split["direct_ratio"]
    hidden_ratio = split["hidden_ratio"]

    kw_raw = r.get("keywords") or ""
    if isinstance(kw_raw, str):
        kw_list = [k.strip() for k in kw_raw.split(",") if k.strip()]
    elif isinstance(kw_raw, list):
        kw_list = [str(k).strip() for k in kw_raw if str(k).strip()]
    else:
        kw_list = []

    total_kg = float(r.get("kg_co2e") or 0.0)
    direct_kg = (
        float(r.get("direct_kg_co2e"))
        if r.get("direct_kg_co2e") is not None
        else round(total_kg * direct_ratio, 6)
    )
    hidden_kg = (
        float(r.get("hidden_supply_kg_co2e"))
        if r.get("hidden_supply_kg_co2e") is not None
        else round(total_kg * hidden_ratio, 6)
    )

    return {
        **r,
        "factor_code": str(r.get("factor_code") or "").strip(),
        "factor_name": str(r.get("factor_name") or "").strip(),
        "category_key": str(r.get("category_key") or "food").strip(),
        "category_label": str(r.get("category_label") or "餐飲食物").strip(),
        "declared_unit": str(r.get("declared_unit") or "件").strip(),
        "unit_to_base_gram": float(r.get("unit_to_base_gram") or 1.0),
        "is_weight_unit": int(r.get("is_weight_unit") or 0),
        "kg_co2e": total_kg,
        "direct_kg_co2e": direct_kg,
        "hidden_supply_kg_co2e": hidden_kg,
        "keywords": kw_list,
    }


def invalidate_factor_cache() -> None:
    with _FACTOR_LOCK:
        _FACTOR_CACHE["at"] = 0.0
        _FACTOR_CACHE["data"] = None


def _load_factors_uncached() -> List[Dict[str, Any]]:
    seed = load_seed_data()
    seed_factors = [_normalize_factor_row(f) for f in seed.get("emission_factors", [])]
    seed_by_code = {f["factor_code"]: f for f in seed_factors if f.get("factor_code")}

    conn = try_get_db_connection()
    if conn is not None:
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT * FROM emission_factors ORDER BY factor_code ASC")
                rows = cursor.fetchall()
            if rows:
                # 資料庫為主（管理者維護後的最新值），種子檔僅補足缺漏欄位
                merged: Dict[str, Dict[str, Any]] = {}
                for r in rows:
                    norm = _normalize_factor_row(r)
                    code = norm["factor_code"]
                    base = seed_by_code.get(code)
                    if base:
                        if not norm["keywords"] and base.get("keywords"):
                            norm["keywords"] = base["keywords"]
                        if not norm.get("source") and base.get("source"):
                            norm["source"] = base["source"]
                    if not norm.get("source"):
                        norm["source"] = str(r.get("source_name") or "環境部產品碳足跡係數庫（MOENV CFP_P_02）")
                    merged[code] = norm
                return sorted(merged.values(), key=lambda x: x["factor_code"])
        except Exception:
            pass
        finally:
            conn.close()

    return seed_factors


def get_all_emission_factors() -> List[Dict[str, Any]]:
    """標準碳排放係數（含 30 秒快取，管理者維護後會主動清除）。"""
    with _FACTOR_LOCK:
        cached = _FACTOR_CACHE["data"]
        if cached is not None and time.time() - _FACTOR_CACHE["at"] < _FACTOR_CACHE_TTL:
            return cached
    data = _load_factors_uncached()
    with _FACTOR_LOCK:
        _FACTOR_CACHE["data"] = data
        _FACTOR_CACHE["at"] = time.time()
    return data


def get_factor_by_code(code: Optional[str]) -> Optional[Dict[str, Any]]:
    if not code:
        return None
    for f in get_all_emission_factors():
        if f.get("factor_code") == code:
            return f
    return None


def get_category_averages() -> Dict[str, Dict[str, Any]]:
    cfg = load_estimation_config()
    seed = load_seed_data()

    merged: Dict[str, Dict[str, Any]] = {
        k: dict(v) for k, v in DEFAULT_CATEGORY_AVERAGES.items()
    }

    seed_avgs = seed.get("category_averages")
    if isinstance(seed_avgs, dict):
        for k, v in seed_avgs.items():
            if isinstance(v, dict):
                merged[k] = {**merged.get(k, {}), **v}

    cfg_avgs = cfg.get("category_averages")
    if isinstance(cfg_avgs, dict):
        for k, v in cfg_avgs.items():
            if isinstance(v, dict):
                val = v.get("avg_kg_co2e")
                if val is None:
                    val = v.get("kg_co2e")
                if val is not None:
                    merged[k] = {
                        **merged.get(k, {}),
                        **v,
                        "avg_kg_co2e": float(val),
                    }

    return merged


class EstimateRequest(BaseModel):
    item_name: str = Field(..., min_length=1, description="品項名稱")
    category_key: str = Field(default="food", description="類別鍵值")
    quantity: float = Field(default=1.0, gt=0, description="數量")
    amount_ml_or_g: Optional[float] = Field(
        default=None, gt=0, description="若為容量(ml)或重量(g)，可傳入單件數值"
    )
    factor_code: Optional[str] = Field(default=None, description="指定排放係數代碼")


@router.get("/factors")
def list_factors(
    category_key: Optional[str] = Query(default=None),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    seed = load_seed_data()
    cfg = load_estimation_config()
    factors = get_all_emission_factors()
    if category_key:
        factors = [f for f in factors if f.get("category_key") == category_key]

    source_info = dict(seed.get("source") or {})
    source_info["confidence_threshold"] = float(cfg.get("confidence_threshold", 0.75))

    return {
        "source": source_info,
        "electricity_factor": get_electricity_factor(),
        "carbon_split": get_carbon_split(),
        "category_averages": get_category_averages(),
        "total": len(factors),
        "factors": factors,
    }


@router.post("/estimate")
def estimate_item_carbon(
    req: EstimateRequest, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    factors = get_all_emission_factors()
    averages = get_category_averages()
    cfg = load_estimation_config()
    split = get_carbon_split()
    seed = load_seed_data()
    source_name = (seed.get("source") or {}).get("name") or "環境部產品碳足跡資訊網"

    selected_factor = None
    if req.factor_code:
        for f in factors:
            if f.get("factor_code") == req.factor_code:
                selected_factor = f
                break
        if selected_factor is None:
            raise HTTPException(status_code=404, detail=f"找不到係數代碼：{req.factor_code}")

    if selected_factor is not None:
        base_kg = float(selected_factor["kg_co2e"])
        direct_unit = float(
            selected_factor.get("direct_kg_co2e")
            if selected_factor.get("direct_kg_co2e") is not None
            else round(base_kg * split["direct_ratio"], 6)
        )
        hidden_unit = float(
            selected_factor.get("hidden_supply_kg_co2e")
            if selected_factor.get("hidden_supply_kg_co2e") is not None
            else round(base_kg * split["hidden_ratio"], 6)
        )
        is_weight = int(selected_factor.get("is_weight_unit") or 0)
        unit_to_base = float(selected_factor.get("unit_to_base_gram") or 1.0)
        declared_unit = str(selected_factor.get("declared_unit") or "").strip().lower()

        if req.amount_ml_or_g and unit_to_base > 0:
            if "公升" in declared_unit or declared_unit in ("l", "(l)") or declared_unit.endswith("(l)"):
                effective_units = (float(req.amount_ml_or_g) / 1000.0) * float(req.quantity)
            elif is_weight == 1:
                effective_units = (float(req.amount_ml_or_g) / unit_to_base) * float(req.quantity)
            else:
                effective_units = float(req.quantity)
        else:
            effective_units = float(req.quantity)

        total_kg_co2e = round(base_kg * effective_units, 4)
        return {
            "item_name": req.item_name,
            "factor_code": selected_factor["factor_code"],
            "factor_name": selected_factor["factor_name"],
            "category_key": selected_factor["category_key"],
            "category_label": selected_factor["category_label"],
            "effective_units": round(effective_units, 4),
            "unit_kg_co2e": base_kg,
            "total_kg_co2e": total_kg_co2e,
            "direct_kg_co2e": round(direct_unit * effective_units, 4),
            "hidden_carbon_cost_kg": round(hidden_unit * effective_units, 4),
            "is_estimated": False,
            "label": "已對齊碳係數",
            "source": selected_factor.get("source") or source_name,
            "basis": f"依指定標準係數 {selected_factor['factor_name']}（{base_kg} kg CO2e/{selected_factor['declared_unit']}）計算",
        }

    fallback_key = str(cfg.get("fallback_category_key") or "food")
    resolved_key = (
        req.category_key
        if req.category_key in averages
        else (fallback_key if fallback_key in averages else "food")
    )
    if resolved_key not in averages:
        raise HTTPException(status_code=500, detail="尚未設定類別平均係數")
    cat_info = averages[resolved_key]
    avg_kg = float(cat_info.get("avg_kg_co2e") or cat_info.get("kg_co2e") or 0.0)
    total_kg_co2e = round(avg_kg * float(req.quantity), 4)

    return {
        "item_name": req.item_name,
        "factor_code": None,
        "factor_name": f"{cat_info.get('label', resolved_key)}類別平均係數",
        "category_key": resolved_key,
        "category_label": cat_info.get("label", resolved_key),
        "effective_units": float(req.quantity),
        "unit_kg_co2e": avg_kg,
        "total_kg_co2e": total_kg_co2e,
        "direct_kg_co2e": round(total_kg_co2e * split["direct_ratio"], 4),
        "hidden_carbon_cost_kg": round(total_kg_co2e * split["hidden_ratio"], 4),
        "is_estimated": True,
        "label": "估算品項",
        "source": "系統估算設定檔（carbon_estimation_config.json）",
        "basis": cat_info.get("basis") or f"{cat_info.get('label', resolved_key)}類別平均係數估算",
    }
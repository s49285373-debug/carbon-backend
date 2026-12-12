import json
import re
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "app" / "data"
ALIASES_PATH = DATA_DIR / "product_aliases.json"
DISHES_PATH = DATA_DIR / "dish_recipes.json"


def _load_json_safe(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.exists():
        return default
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
        if not raw:
            return default
        data = json.loads(raw)
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def load_product_aliases() -> Dict[str, Any]:
    return _load_json_safe(
        ALIASES_PATH,
        {
            "strip_prefixes": [],
            "strip_suffixes": [],
            "strip_keywords": [],
            "unit_conversions": {},
            "aliases": [],
        },
    )


def load_dish_recipes() -> Dict[str, Any]:
    return _load_json_safe(DISHES_PATH, {"dishes": []})


def clean_raw_item_name(raw_name: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    cfg = cfg or load_product_aliases()
    text = (raw_name or "").strip()
    if not text:
        return ""

    for pat in cfg.get("strip_prefixes") or []:
        try:
            text = re.sub(pat, "", text).strip()
        except re.error:
            pass

    for kw in cfg.get("strip_keywords") or []:
        if kw:
            text = text.replace(str(kw), " ")

    for pat in cfg.get("strip_suffixes") or []:
        try:
            text = re.sub(pat, "", text).strip()
        except re.error:
            pass

    text = re.sub(r"\s+", " ", text).strip()
    return text or raw_name.strip()


def extract_measure_from_text(text: str) -> Tuple[Optional[float], Optional[str]]:
    """從品名中抽取出公克/公斤/毫升/公升，並統一回傳 (數值, 'g' 或 'ml')。

    註：中文字在 Python 的 Unicode 正規表示式中屬於 \\w，因此不能用 \\b 判斷單位結尾
    （例如「鮮乳936ml裝」的 ml 後面接中文時 \\b 會失效），改用 (?![A-Za-z])。
    """
    if not text:
        return None, None

    end = r"(?![A-Za-z])"

    m_kg = re.search(r"(\d+(?:\.\d+)?)\s*(公斤|kg|KG|Kg)" + end, text)
    if m_kg:
        return float(m_kg.group(1)) * 1000.0, "g"

    m_ml = re.search(r"(\d+(?:\.\d+)?)\s*(毫升|ml|mL|ML|cc|CC)" + end, text)
    if m_ml:
        return float(m_ml.group(1)), "ml"

    m_g = re.search(r"(\d+(?:\.\d+)?)\s*(公克|克|g|G)" + end, text)
    if m_g:
        return float(m_g.group(1)), "g"

    m_l = re.search(r"(\d+(?:\.\d+)?)\s*(公升|l|L)" + end, text)
    if m_l:
        return float(m_l.group(1)) * 1000.0, "ml"

    # 例：蘋果紅茶TR600、鮮奶茶 600 → 視為飲品容量 (ml)
    tail_match = re.search(r"(?:^|[\s\-_A-Za-z])(\d{3,4})$", text.strip())
    if tail_match:
        val = float(tail_match.group(1))
        if 100.0 <= val <= 2000.0:
            return val, "ml"

    return None, None


def _extract_unit_token(unit: str) -> str:
    """「公克 (g)」→「g」；「公斤（kg）」→「kg」；其餘回傳去除空白後原字串。"""
    u = (unit or "").strip()
    m = re.search(r"[（(]\s*([^()（）]+?)\s*[)）]", u)
    if m:
        return m.group(1).strip()
    return u


def convert_unit_to_factor(quantity: float, unit: str, cfg: Optional[Dict[str, Any]] = None) -> float:
    """將份量換算為「公斤或公升」。例：150 公克 (g) → 0.15；1 公斤 (kg) → 1.0。

    舊版以子字串比對 unit_conversions（"g" in "公斤 (kg)" 為真），
    導致「公斤」被誤當成「公克」而縮小 1000 倍；空字串單位也會誤配第一個鍵。
    """
    cfg = cfg or load_product_aliases()
    conv_map: Dict[str, Any] = cfg.get("unit_conversions") or {}
    token = _extract_unit_token(unit)
    candidates = [token, token.lower(), (unit or "").strip()]

    factor: Optional[float] = None
    for cand in candidates:
        if cand and cand in conv_map:
            factor = float(conv_map[cand])
            break

    if factor is None:
        low = token.lower()
        if "公斤" in low or low in ("kg",):
            factor = 1.0
        elif "公克" in low or low in ("g", "克"):
            factor = 0.001
        elif "毫升" in low or low in ("ml", "cc"):
            factor = 0.001
        elif "公升" in low or low == "l":
            factor = 1.0
        elif "台斤" in low or low == "斤":
            factor = 0.6
        elif "兩" in low:
            factor = 0.0375
        else:
            factor = 1.0  # 份、杯、顆等計數單位維持原數量

    return float(quantity) * factor


def normalize_item_query(raw_name: str, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = cfg or load_product_aliases()
    cleaned_name = clean_raw_item_name(raw_name, cfg)
    lower_target = f"{raw_name} {cleaned_name}".lower()

    best_alias: Optional[Dict[str, Any]] = None
    best_hits = 0

    for entry in cfg.get("aliases") or []:
        keywords = entry.get("keywords") or []
        hits = sum(1 for kw in keywords if kw and str(kw).lower() in lower_target)
        if hits > best_hits:
            best_hits = hits
            best_alias = entry

    if best_alias is not None:
        canonical_name = str(best_alias.get("canonical_name") or cleaned_name)
        search_query = str(best_alias.get("search_query") or f"{canonical_name} {cleaned_name}").strip()
        unit_scale = float(best_alias.get("unit_to_kg_or_l") or 1.0)
        return {
            "raw_name": raw_name,
            "cleaned_name": cleaned_name,
            "canonical_name": canonical_name,
            "search_query": search_query,
            "unit_scale": unit_scale,
            "alias_matched": True,
        }

    return {
        "raw_name": raw_name,
        "cleaned_name": cleaned_name,
        "canonical_name": cleaned_name,
        "search_query": cleaned_name,
        "unit_scale": 1.0,
        "alias_matched": False,
    }


def lookup_dish_recipe(meal_name: str) -> Optional[Dict[str, Any]]:
    data = load_dish_recipes()
    dishes = data.get("dishes") or []
    target = (meal_name or "").strip().lower()
    if not target:
        return None

    for dish in dishes:
        d_name = str(dish.get("dish_name") or "").strip()
        if not d_name:
            continue
        variants = [part.strip().lower() for part in re.split(r"[／/]", d_name) if part.strip()]
        if target == d_name.lower() or target in variants or any(v in target for v in variants):
            return dish

    return None
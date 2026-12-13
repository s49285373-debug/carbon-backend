import gc
import hashlib
import json
import logging
import math
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import get_current_user, require_admin
from carbon_moenv_service import (
    get_all_emission_factors,
    get_carbon_split,
    get_category_averages,
    invalidate_factor_cache,
    load_estimation_config,
)
from carbon_normalization import extract_measure_from_text, normalize_item_query
from db import try_get_db_connection

# chromadb / openai 為選用套件：未安裝或關閉時退回關鍵字比對，不讓整個服務啟動失敗。
# ENABLE_VECTOR_ALIGN=0 時完全不載入 chromadb，節省記憶體（免費主機只有 512MB）。
chromadb = None
if str(os.getenv("ENABLE_VECTOR_ALIGN", "1")).strip().lower() not in ("0", "false", "no", "off"):
    try:
        import chromadb  # type: ignore
    except Exception:  # pragma: no cover
        chromadb = None
try:
    from openai import OpenAI
except Exception:  # pragma: no cover
    OpenAI = None

logger = logging.getLogger("carbon.aligner")

router = APIRouter(prefix="/api/carbon/ai", tags=["AI Carbon Aligner"])

BASE_DIR = Path(__file__).resolve().parent
CHROMA_DIR = BASE_DIR / "chroma_store"
FEEDBACK_FILE = BASE_DIR / "manual_corrections.json"
BATCH_SIZE = 32
SINGLE_EGG_GRAMS = 50.0
FALLBACK_PORTION_GRAMS = 250.0
EGG_KEYWORDS = ("雞蛋", "紅殼雞蛋", "鮮蛋", "蛋")
OPENAI_TIMEOUT_SECONDS = float(os.getenv("OPENAI_TIMEOUT_SECONDS", "8.0"))

FOOD_HINTS = (
    "麵",
    "杯麵",
    "泡麵",
    "來一客",
    "飯",
    "御飯糰",
    "便當",
    "蛋",
    "餃",
    "鍋貼",
    "漢堡",
    "麵包",
    "餅乾",
    "吐司",
    "三明治",
    "魚板",
    "鮮蝦",
    "雞腿",
    "排骨",
    "肉",
    "菜",
    "菇",
)
BEVERAGE_HINTS = (
    "茶",
    "紅茶",
    "綠茶",
    "烏龍",
    "奶茶",
    "茉莉茶園",
    "蘋果紅茶",
    "咖啡",
    "拿鐵",
    "美式",
    "鮮奶",
    "鮮乳",
    "豆漿",
    "綠豆沙",
    "可可",
    "飲料",
    "飲品",
    "汽水",
    "果汁",
    "ml",
    "毫升",
)

_CACHED_COLLECTION: Any = None
_CACHED_SIGNATURE: Optional[str] = None
_BUILD_LOCK = threading.Lock()


def _is_vector_align_enabled() -> bool:
    if chromadb is None:
        return False
    val = str(os.getenv("ENABLE_VECTOR_ALIGN", "1")).strip().lower()
    return val not in ("0", "false", "no", "off")


def _get_confidence_threshold() -> float:
    cfg = load_estimation_config()
    try:
        return float(cfg.get("confidence_threshold", 0.75))
    except (TypeError, ValueError):
        return 0.75


def _load_feedback_map() -> Dict[str, Dict[str, Any]]:
    """人工校正記憶：資料庫 alignment_corrections 為主，manual_corrections.json 為種子／備援。

    舊版只寫入 JSON 檔，部署在 Railway 等平台時每次重新部署檔案就會被還原，校正紀錄會遺失。
    """
    data: Dict[str, Dict[str, Any]] = {}
    if FEEDBACK_FILE.exists():
        try:
            with FEEDBACK_FILE.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data.update(loaded)
        except Exception:
            pass

    conn = try_get_db_connection()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT raw_name, record_json FROM alignment_corrections")
                for row in cur.fetchall():
                    try:
                        data[row["raw_name"]] = json.loads(row["record_json"])
                    except (TypeError, ValueError):
                        continue
        except Exception:
            pass
        finally:
            conn.close()
    return data


def _save_feedback(raw_name: str, record: Dict[str, Any], corrected_by: Optional[str]) -> None:
    conn = try_get_db_connection()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO alignment_corrections (raw_name, factor_code, record_json, corrected_by)
                    VALUES (%s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE factor_code = VALUES(factor_code),
                        record_json = VALUES(record_json), corrected_by = VALUES(corrected_by)
                    """,
                    (raw_name[:120], str(record.get("factor_code") or "")[:30],
                     json.dumps(record, ensure_ascii=False), corrected_by),
                )
            conn.commit()
            return
        except Exception as exc:
            logger.warning("寫入人工校正至資料庫失敗，改寫入 JSON：%s", exc)
        finally:
            conn.close()
    data = {}
    if FEEDBACK_FILE.exists():
        try:
            data = json.loads(FEEDBACK_FILE.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
    data[raw_name] = record
    FEEDBACK_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _get_openai_client():
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key or OpenAI is None:
        return None
    return OpenAI(api_key=api_key, timeout=OPENAI_TIMEOUT_SECONDS)


def _compute_data_signature(
    factors: List[Dict[str, Any]], feedback: Dict[str, Any], cfg: Dict[str, Any]
) -> str:
    payload = json.dumps(
        {"factors": factors, "feedback": feedback, "config": cfg},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _split_carbon_units(raw: Dict[str, Any]) -> Tuple[float, float, float]:
    split = get_carbon_split()
    direct_ratio = split["direct_ratio"]
    hidden_ratio = split["hidden_ratio"]

    total_kg = float(raw.get("kg_co2e") or 0.0)
    direct_kg = (
        float(raw.get("direct_kg_co2e"))
        if raw.get("direct_kg_co2e") is not None
        else round(total_kg * direct_ratio, 6)
    )
    hidden_kg = (
        float(raw.get("hidden_supply_kg_co2e"))
        if raw.get("hidden_supply_kg_co2e") is not None
        else round(total_kg * hidden_ratio, 6)
    )
    return total_kg, direct_kg, hidden_kg


def _upsert_in_batches(
    collection: Any,
    items: List[Tuple[str, str, Dict[str, Any]]],
    batch_size: int = BATCH_SIZE,
) -> None:
    for start in range(0, len(items), batch_size):
        chunk = items[start : start + batch_size]
        ids = [x[0] for x in chunk]
        docs = [x[1] for x in chunk]
        metas = [x[2] for x in chunk]
        collection.upsert(ids=ids, documents=docs, metadatas=metas)
        del ids, docs, metas, chunk
        gc.collect()


def _build_chroma_collection(force_rebuild: bool = False) -> Any:
    with _BUILD_LOCK:
        return _build_chroma_collection_locked(force_rebuild)


def _build_chroma_collection_locked(force_rebuild: bool = False) -> Any:
    global _CACHED_COLLECTION, _CACHED_SIGNATURE
    if chromadb is None:
        raise RuntimeError("chromadb 未安裝")

    factors = get_all_emission_factors()
    feedback = _load_feedback_map()
    cfg = load_estimation_config()
    sig = _compute_data_signature(factors, feedback, cfg)

    if not force_rebuild and _CACHED_COLLECTION is not None and _CACHED_SIGNATURE == sig:
        return _CACHED_COLLECTION

    CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(CHROMA_DIR))
    collection_name = "moenv_emission_factors"

    # 係數或校正有變動時重建整個集合，避免已刪除的舊係數殘留在向量庫中被檢索到
    if force_rebuild or _CACHED_SIGNATURE != sig:
        try:
            client.delete_collection(name=collection_name)
        except Exception:
            pass
        gc.collect()

    collection = client.get_or_create_collection(name=collection_name)

    records_to_index: List[Tuple[str, str, Dict[str, Any]]] = []

    for f in factors:
        code = str(f["factor_code"])
        kw_list = f.get("keywords") or []
        kw_text = "、".join(kw_list) if isinstance(kw_list, list) else str(kw_list)
        total_kg, direct_kg, hidden_kg = _split_carbon_units(f)

        doc_text = (
            f"係數代碼:{code} | 品項:{f['factor_name']} | "
            f"類別:{f['category_label']}({f['category_key']}) | "
            f"單位:{f.get('declared_unit') or '件'} | 關鍵字:{kw_text}"
        )
        meta = {
            "factor_code": code,
            "factor_name": str(f["factor_name"]),
            "category_key": str(f["category_key"]),
            "category_label": str(f["category_label"]),
            "kg_co2e": total_kg,
            "direct_kg_co2e": direct_kg,
            "hidden_supply_kg_co2e": hidden_kg,
            "declared_unit": str(f.get("declared_unit") or "件"),
            "unit_to_base_gram": float(f.get("unit_to_base_gram") or 1.0),
            "is_weight_unit": int(f.get("is_weight_unit") or 0),
            "source": str(f.get("source") or "環境部產品碳足跡係數庫（MOENV CFP_P_02）"),
            "is_user_feedback": False,
        }
        records_to_index.append((f"factor::{code}", doc_text, meta))

    for raw_name, fb in feedback.items():
        fb_id = f"feedback::{raw_name}"
        total_kg, direct_kg, hidden_kg = _split_carbon_units(fb)

        doc_text = (
            f"人工校正品名:{raw_name} -> 係數:{fb.get('factor_name')} "
            f"({fb.get('factor_code')}) | 類別:{fb.get('category_label')}"
        )
        meta = {
            "factor_code": str(fb.get("factor_code") or ""),
            "factor_name": str(fb.get("factor_name") or ""),
            "category_key": str(fb.get("category_key") or "food"),
            "category_label": str(fb.get("category_label") or "餐飲食物"),
            "kg_co2e": total_kg,
            "direct_kg_co2e": direct_kg,
            "hidden_supply_kg_co2e": hidden_kg,
            "declared_unit": str(fb.get("declared_unit") or "份"),
            "unit_to_base_gram": float(fb.get("unit_to_base_gram") or 1.0),
            "is_weight_unit": int(fb.get("is_weight_unit") or 0),
            "source": str(fb.get("source") or "人工校正記憶（manual_corrections.json）"),
            "is_user_feedback": True,
        }
        records_to_index.append((fb_id, doc_text, meta))

    if records_to_index:
        _upsert_in_batches(collection, records_to_index, batch_size=BATCH_SIZE)

    del records_to_index
    gc.collect()

    _CACHED_COLLECTION = collection
    _CACHED_SIGNATURE = sig
    return collection


def _is_egg_item(text: str) -> bool:
    return any(k in text for k in EGG_KEYWORDS)


def _has_egg_mismatch(query_text: str, candidate: Dict[str, Any]) -> bool:
    """若查詢為蛋類品項，但候選係數名稱與關鍵字都不含『蛋』字，視為品項誤配。"""
    if not _is_egg_item(query_text):
        return False
    cand_name = str(candidate.get("factor_name") or "")
    kw_list = candidate.get("keywords") or []
    kw_text = "、".join(kw_list) if isinstance(kw_list, list) else str(kw_list)
    return not _is_egg_item(f"{cand_name} {kw_text}")


def _pack_grams(factor_name: str) -> Optional[float]:
    """從係數名稱抓出包裝重量，例如「大捲筒衛生紙（1公斤）」→ 1000。"""
    m = re.search(r"(\d+(?:\.\d+)?)\s*(公斤|kg|公克|g)(?![A-Za-z])", factor_name or "")
    if not m:
        return None
    val = float(m.group(1))
    return val * 1000.0 if m.group(2) in ("公斤", "kg") else val


def _is_unit_mismatch(item_name: str, candidate: Dict[str, Any]) -> bool:
    """品項有重量（g）但係數是「包、盒」等計數單位且無法得知每包重量時，無法正確換算。

    例：「白飯 200g」配到「良質米（每包）6.5 kg CO2e」會把 200 g 當成 1 包。
    """
    amount, unit = extract_measure_from_text(item_name)
    if unit != "g" or not amount:
        return False
    if int(candidate.get("is_weight_unit") or 0) == 1:
        return False
    declared = str(candidate.get("declared_unit") or "").lower()
    if "公升" in declared or declared.endswith("(l)"):
        return False
    name = str(candidate.get("factor_name") or "")
    if declared in ("顆", "個") and _is_egg_item(f"{item_name} {name}"):
        return False
    return _pack_grams(name) is None


def _compute_effective_units(
    meta: Dict[str, Any],
    quantity: float,
    amount_val: Optional[float],
    amount_unit: Optional[str],
    unit_scale: float = 1.0,
    item_name: str = "",
) -> float:
    is_weight = int(meta.get("is_weight_unit") or 0)
    unit_to_base = float(meta.get("unit_to_base_gram") or 1.0)
    declared_unit = str(meta.get("declared_unit") or "").strip().lower()
    factor_name = str(meta.get("factor_name") or "")
    combined_name = f"{item_name} {factor_name}"

    is_litre = "公升" in declared_unit or declared_unit in ("l",) or declared_unit.endswith("(l)")
    is_millilitre = "毫升" in declared_unit or declared_unit.endswith("(ml)") or declared_unit == "ml"
    is_cubic_metre = "立方公尺" in declared_unit or declared_unit.endswith("(m3)")

    if amount_val is not None and amount_val > 0 and unit_to_base > 0:
        # 舊版僅比對 declared_unit == "公升"，環境部資料實際為「公升(L)」而永遠比對失敗
        if is_litre and amount_unit in ("ml", "g"):
            return (amount_val / 1000.0) * float(quantity)
        if is_millilitre and amount_unit in ("ml", "g"):
            return amount_val * float(quantity)
        if is_cubic_metre and amount_unit == "ml":
            return (amount_val / 1_000_000.0) * float(quantity)
        if is_weight == 1 and amount_unit in ("g", "ml"):
            return (amount_val / unit_to_base) * float(quantity)
        if (
            is_weight == 0
            and declared_unit in ("顆", "個")
            and amount_unit == "g"
            and _is_egg_item(combined_name)
        ):
            return (amount_val / SINGLE_EGG_GRAMS) * float(quantity)
        if is_weight == 0 and not is_litre and amount_unit == "g":
            pack_g = _pack_grams(factor_name)
            if pack_g:
                return (amount_val / pack_g) * float(quantity)
        # 每包／瓶裝係數（如「紅茶(300ml，鋁箔包裝)」）：依品項容量與係數容量比例換算
        pack = re.search(r"(\d+(?:\.\d+)?)\s*(ml|mL|毫升)", factor_name)
        if is_weight == 0 and not is_litre and pack and amount_unit == "ml":
            pack_ml = float(pack.group(1))
            if pack_ml > 0:
                return (amount_val / pack_ml) * float(quantity)

    # 品名直接寫明件數（例：「鮮蛋 10顆」「衛生紙 x10包」），且係數本身以該計數單位計時，乘上件數
    unit_core = re.sub(r"\(.*?\)", "", declared_unit).strip()
    if is_weight == 0 and unit_core in ("顆", "個", "包"):
        m = re.search(r"[xX×*]?\s*(\d{1,3})\s*" + re.escape(unit_core) + r"(?!\S*\d)", item_name or "")
        if m and (unit_core == "包" or _is_egg_item(combined_name)):
            count = int(m.group(1))
            if 1 < count <= 100:
                return float(count) * float(quantity)

    # unit_scale（別名表的每份公斤／公升數）只適用於以公斤、公升為單位的係數；
    # 舊版連「顆」「包」等計數單位也乘上，導致 1 顆雞蛋被縮成 0.06 顆
    if is_weight == 1 or is_litre:
        return float(quantity) * (float(unit_scale) if unit_scale > 0 else 1.0)
    return float(quantity)


def _compute_fallback_units(
    quantity: float,
    amount_val: Optional[float],
    amount_unit: Optional[str],
    cat_key: str,
    item_name: str = "",
) -> float:
    """低信心退回類別平均時，避免把公克/毫升數值直接當份數放大。"""
    q = float(quantity)
    if amount_val is not None and amount_val > 0:
        if amount_unit == "g":
            if _is_egg_item(item_name):
                egg_count = amount_val / SINGLE_EGG_GRAMS
                return round(egg_count / 2.0, 4) * q
            # 類別平均係數以「每份」計，一份餐點約 250 g（舊版以 100 g 為一份，200 g 白飯會被算成 2 份餐點）
            return round(amount_val / FALLBACK_PORTION_GRAMS, 4) * q
        if amount_unit == "ml":
            base_ml = 500.0 if cat_key == "beverage" else 250.0
            return round(amount_val / base_ml, 4) * q

    if q >= 50.0 and cat_key in ("food", "beverage"):
        return round(q / 100.0, 4)

    return q


_WEAK_BEVERAGE_HINTS = ("ml", "毫升")


# 含食物字但不是食物的詞（「飯店」「茶樹精油」），判斷類別前先移除
_NON_FOOD_WORDS = re.compile(r"飯店|茶樹|菜瓜布|菜單|奶瓶|肉桂精油")


def _infer_category_from_name(item_name: str, default_cat: str) -> str:
    item_name = _NON_FOOD_WORDS.sub(" ", item_name or "")
    lower = item_name.lower()
    # 只有「ml」不足以判定為飲品（醬油、洗髮精、洗碗精也以 ml 標示）
    has_bev = any(
        h in item_name or h in lower for h in BEVERAGE_HINTS if h not in _WEAK_BEVERAGE_HINTS
    )
    has_food = any(h in item_name or h in lower for h in FOOD_HINTS)
    if has_bev and not has_food:
        return "beverage"
    if has_food and not has_bev:
        return "food"
    if has_bev and has_food and _is_egg_item(item_name):
        return "food"  # 茶葉蛋、蛋蜜汁以外的蛋類
    if "紅茶" in item_name or "綠茶" in item_name or "茶" in item_name:
        return "beverage"
    return default_cat


EDIBLE_CATEGORIES = ("food", "beverage")


def _is_category_conflict(inferred_cat: str, matched_cat: str) -> bool:
    """食品與飲品互配，或食品／飲品配到非食用類別（如「鮮乳」配到「洗髮精」）都視為衝突。"""
    if inferred_cat == "food" and matched_cat == "beverage":
        return True
    if inferred_cat == "beverage" and matched_cat == "food":
        return True
    if inferred_cat in EDIBLE_CATEGORIES and matched_cat and matched_cat not in EDIBLE_CATEGORIES:
        return True
    return False


# 只描述包裝方式、不代表商品本身的關鍵字（例：「瓶裝」會讓「瓶裝水」誤配到「啤酒(瓶裝)」）
_PACKAGING_WORD = re.compile(
    r"^(?:瓶裝|罐裝|盒裝|袋裝|桶裝|箱裝|紙箱|收縮膜|鋁箔包裝|鋁箔包|寶特瓶裝|寶特瓶|軟管包裝|瓶裝包裝|PET包裝|包裝|散裝|冷凍|冷藏|生鮮|台灣|臺灣|國產|進口|原味)$",
    re.I,
)
EXT_FACTOR_CONFIDENCE = 0.78

# 發票常見異體字統一（「鷄腿堡」→「雞腿堡」、「卸粧」→「卸妝」）
_VARIANT_CHARS = str.maketrans({"鷄": "雞", "粧": "妝", "臺": "台", "麪": "麵", "裏": "裡"})


def _unify_variants(text: str) -> str:
    return (text or "").translate(_VARIANT_CHARS)


_UNIT_TOKEN = re.compile(r"^(?:ml|g|kg|l|cc|pcs|公克|公斤|公升|毫升|克|包|瓶|罐|盒|顆|個|片|袋|入|抽)$", re.I)


def _usable_keyword(kw: str) -> bool:
    """排除「ml」「公克」等單位或過短的關鍵字，避免任何含容量的品名都誤配。"""
    k = (kw or "").strip()
    if len(k) < 2 or _UNIT_TOKEN.fullmatch(k):
        return False
    if re.fullmatch(r"[A-Za-z0-9\-+.]{1,3}", k):
        return False
    if _PACKAGING_WORD.fullmatch(k):
        return False
    return True


def _llm_rerank_and_score(
    item_name: str, candidates: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    client = _get_openai_client()
    if client is None or not candidates:
        return None

    model_name = os.getenv("OPENAI_RERANK_MODEL", "gpt-4o-mini")
    prompt_payload = {
        "item_name": item_name,
        "candidates": [
            {
                "factor_code": c["factor_code"],
                "factor_name": c["factor_name"],
                "category_key": c["category_key"],
                "category_label": c["category_label"],
                "vector_similarity": c["similarity"],
            }
            for c in candidates
        ],
    }

    try:
        resp = client.chat.completions.create(
            model=model_name,
            temperature=0,
            timeout=OPENAI_TIMEOUT_SECONDS,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": (
                        "你是台灣環境部產品碳足跡語意對齊助手。請根據輸入的發票或消費品項名稱，"
                        "從候選排放係數中選出最貼切且同類別的一筆，並給出 0.0 到 1.0 的信心分數 confidence。"
                        "若候選皆不貼切、跨大類錯誤或品項屬性不符（例如輸入蛋類但候選不是蛋類），請給較低信心分數（< 0.50）。"
                        '僅回傳 JSON：{"factor_code": "...", "confidence": 0.0, "reason": "..."}'
                    ),
                },
                {"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)},
            ],
        )
        content = resp.choices[0].message.content or "{}"
        parsed = json.loads(content)
        chosen_code = str(parsed.get("factor_code") or "")
        conf = float(parsed.get("confidence") or 0.0)
        reason = str(parsed.get("reason") or "")

        for c in candidates:
            if c["factor_code"] == chosen_code:
                if _has_egg_mismatch(item_name, c):
                    conf = min(conf, 0.35)
                return {
                    **c,
                    "confidence": max(0.0, min(1.0, conf)),
                    "reason": reason or "LLM 語意重排判定",
                }
    except Exception:
        return None

    return None


def _keyword_fallback_candidates(
    query_text: str, factors_all: List[Dict[str, Any]], raw_name: str = ""
) -> List[Dict[str, Any]]:
    """未啟用向量庫時的關鍵字比對。

    舊版只要任一關鍵字出現在查詢字串就給相同分數，且只比對別名展開後的查詢字串
    （例如「包裝茶飲料 茶 紅茶 綠茶…」），使「蘋果紅茶」可能配到「綠茶」。
    現在優先比對原始品名，並以命中關鍵字長度排序。
    """
    lower_query = _unify_variants(query_text.lower())
    lower_raw = _unify_variants((raw_name or "").lower())
    # 類別推斷只看原始品名，不看別名展開的查詢字串（「蛋類食品 … 茶葉蛋」含「茶」會讓雞蛋被誤判為飲品）
    inferred_cat = _infer_category_from_name(raw_name or query_text, "")
    item_amount, item_unit = extract_measure_from_text(raw_name or query_text)
    matched: List[Dict[str, Any]] = []

    for f in factors_all:
        kw_list = [_unify_variants(str(k).lower()) for k in (f.get("keywords") or []) if _usable_keyword(str(k))]
        name_l = _unify_variants(str(f.get("factor_name") or "").lower())
        base_name = re.sub(r"[（(].*?[)）]", "", name_l).strip()
        raw_hits = [k for k in kw_list + [base_name] if k and lower_raw and k in lower_raw]
        query_hits = [k for k in kw_list + [base_name] if k and k in lower_query]
        # 品名較短、被係數名稱包含（例：「衛生紙」→「抽取式衛生紙」）也視為命中，但略低於直接命中
        raw_core = lower_raw.strip()
        reverse_lens = [
            len(k) for k in kw_list + [base_name]
            if k and not raw_hits and len(raw_core) >= 2 and _usable_keyword(raw_core) and raw_core in k
        ]
        reverse_hit = bool(reverse_lens)
        if not raw_hits and not query_hits and not reverse_hit:
            continue
        best_len = max((len(k) for k in raw_hits), default=0)
        # 原始品名命中優先於只命中別名查詢字串（避免「林鳳營鮮乳」與「豆漿」同分而配錯）
        if raw_hits:
            sim = 0.80 + min(best_len, 6) * 0.025
        elif reverse_hit:
            # 包含品名的係數名稱越接近品名越優先（「抽取式衛生紙」優於「不鏽鋼衛生紙架」）
            sim = 0.78 + min(len(raw_core), 6) * 0.025 - 0.01 * min(min(reverse_lens) - len(raw_core), 5)
        else:
            sim = 0.76
        if (
            inferred_cat == "beverage" and not item_unit
            and int(f.get("is_weight_unit") or 0) == 1 and str(f.get("category_key")) == "beverage"
        ):
            # 沒寫容量的飲品優先配「每瓶／每包」係數，避免「蘋果紅茶」配到每公斤紅茶葉
            sim -= 0.03
        if str(f.get("factor_code") or "").startswith("EXT-"):
            # 文獻推估係數：與環境部係數同分時讓環境部優先
            sim -= 0.02
        if _is_category_conflict(inferred_cat, str(f.get("category_key") or "")):
            sim -= 0.35
        # 只看原始品名判斷是否為蛋類（別名展開字串可能含「蛋糕」，會讓「咔啦雞」被誤判為蛋類）
        if _has_egg_mismatch(raw_name or query_text, f):
            sim -= 0.55
        if _is_unit_mismatch(raw_name or query_text, f):
            sim -= 0.3
        if item_unit == "ml" and item_amount and (raw_hits or reverse_hit):
            # 容量加分只給品名本身命中的係數（避免「鮮乳 250ml」因別名展開配到「奶茶(250ml)」）
            # 有容量的飲品：優先選「每瓶／每包 xxx ml」係數，且容量越接近越好；避開以公斤計的茶葉原料
            pack = re.search(r"(\d+(?:\.\d+)?)\s*(?:ml|毫升)", name_l)
            declared_l = str(f.get("declared_unit") or "").lower()
            if "毫升" in declared_l or declared_l.endswith("(ml)"):
                sim += 0.05  # 每毫升係數可直接依容量換算，比小包裝等比放大更準確
            elif pack:
                sim += 0.04
                if abs(float(pack.group(1)) - item_amount) <= item_amount * 0.25:
                    sim += 0.02
            elif int(f.get("is_weight_unit") or 0) == 1:
                sim -= 0.03 if raw_hits else 0.08
        total_kg, direct_kg, hidden_kg = _split_carbon_units(f)
        matched.append(
            {
                "factor_code": str(f.get("factor_code") or ""),
                "factor_name": str(f.get("factor_name") or ""),
                "category_key": str(f.get("category_key") or "food"),
                "category_label": str(f.get("category_label") or "餐飲食物"),
                "kg_co2e": total_kg,
                "direct_kg_co2e": direct_kg,
                "hidden_supply_kg_co2e": hidden_kg,
                "declared_unit": str(f.get("declared_unit") or "件"),
                "unit_to_base_gram": float(f.get("unit_to_base_gram") or 1.0),
                "is_weight_unit": int(f.get("is_weight_unit") or 0),
                "source": str(f.get("source") or "環境部產品碳足跡係數庫（MOENV CFP_P_02）"),
                "keywords": f.get("keywords") or [],
                "similarity": round(max(0.0, min(1.0, sim)), 4),
            }
        )

    matched.sort(key=lambda x: x["similarity"], reverse=True)
    return matched[:3]


_OVERLAP_STOP = set("的之與和及份個顆包盒瓶杯碗片條入組套餐小中大特")


def _char_overlap_candidates(raw_name: str, factors_all: List[Dict[str, Any]], limit: int = 3) -> List[Dict[str, Any]]:
    """關鍵字查無候選時，以共同中文字數找出「可能相關」的係數，只供管理者審核參考，不會自動採用。

    例：「麻油雞」→ 炸雞、芝麻油；「紅豆餅」→ 蛋餅、豆花。相似度刻意壓低（< 0.6）。
    """
    raw = _unify_variants(re.sub(r"[\d\sA-Za-z.()（）/×xX*+\-:：]", "", raw_name or ""))
    chars = {c for c in raw if c not in _OVERLAP_STOP}
    if not chars:
        return []
    scored = []
    for f in factors_all:
        pool = [_unify_variants(str(k)) for k in (f.get("keywords") or [])]
        pool.append(_unify_variants(re.sub(r"[（(].*?[)）]", "", str(f.get("factor_name") or ""))))
        best = 0.0
        for k in pool:
            kc = set(k)
            common = len(chars & kc)
            if common:
                best = max(best, (common / len(chars) * common / len(kc)) ** 0.5)
        if best >= 0.4:
            scored.append((best, f))
    scored.sort(key=lambda x: (-x[0], str(x[1].get("factor_code"))))
    out = []
    seen = set()
    for score, f in scored:
        base = re.sub(r"[（(].*?[)）]", "", str(f.get("factor_name") or "")).strip()
        if base in seen:  # 同一品項不同包裝（芝麻油 543ml／217ml）只列一次
            continue
        seen.add(base)
        if len(out) >= limit:
            break
        total_kg, direct_kg, hidden_kg = _split_carbon_units(f)
        out.append({
            "factor_code": str(f.get("factor_code") or ""),
            "factor_name": str(f.get("factor_name") or ""),
            "category_key": str(f.get("category_key") or "food"),
            "kg_co2e": total_kg,
            "declared_unit": str(f.get("declared_unit") or "件"),
            "similarity": round(score * 0.6, 4),
        })
    return out


class AlignItemRequest(BaseModel):
    item_name: str = Field(..., min_length=1, description="發票或消費品項名稱")
    quantity: float = Field(default=1.0, gt=0, description="數量")
    fallback_category_key: str = Field(
        default="food", description="低信心退回大類平均時的預設類別鍵值"
    )


class ManualCorrectionRequest(BaseModel):
    item_name: str = Field(..., min_length=1, description="原始發票／品項名稱")
    factor_code: Optional[str] = Field(default=None, description="校正後的係數代碼")
    category_key: str = Field(default="food", description="校正後的類別鍵值")
    custom_kg_co2e: Optional[float] = Field(
        default=None, gt=0, description="若無固定係數代碼，可指定單位碳排(kg CO2e)"
    )


def rebuild_vector_index() -> int:
    """同步向量資料庫（第四章 表 4-2-1-3-4-3 向量同步控制器：更新向量資料庫()）。"""
    invalidate_factor_cache()
    if not _is_vector_align_enabled():
        return 0
    col = _build_chroma_collection(force_rebuild=True)
    return int(col.count())


@router.post("/rebuild-index")
def rebuild_index(_admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    try:
        count = rebuild_vector_index()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"向量庫重建失敗：{exc}")
    return {"status": "ok", "count": count}


@router.post("/align-item")
def align_item_endpoint(
    req: AlignItemRequest, _user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    return align_item(req)


def align_item(req: AlignItemRequest) -> Dict[str, Any]:
    """AI 語意對齊（表 4-1-2-1-1-4-1 對齊控制物件：語意對齊品名()、產生信心分數()）。"""
    threshold = _get_confidence_threshold()
    split = get_carbon_split()
    cfg = load_estimation_config()
    cfg_fallback = str(cfg.get("fallback_category_key") or "food")

    norm_info = normalize_item_query(req.item_name)
    query_text = norm_info["search_query"]
    unit_scale = float(norm_info.get("unit_scale") or 1.0)

    feedback = _load_feedback_map()
    averages = get_category_averages()
    factors_all = get_all_emission_factors()
    factor_by_code = {str(f.get("factor_code") or ""): f for f in factors_all}
    amount_val, amount_unit = extract_measure_from_text(req.item_name)
    default_cat = req.fallback_category_key if req.fallback_category_key in averages else cfg_fallback
    inferred_cat = _infer_category_from_name(
        f"{req.item_name} {norm_info['cleaned_name']} {norm_info['canonical_name']}",
        default_cat,
    )
    # 衝突判斷只依品名本身的線索；退回類別（如便利商店→食品）只用於估算，
    # 否則在便利商店買的衛生紙會因「預設為食品」而被判為類別衝突
    hinted_cat = _infer_category_from_name(
        f"{req.item_name} {norm_info['cleaned_name']} {norm_info['canonical_name']}", ""
    )
    # 只用品名本身判斷蛋類；別名展開（如「麵包烘焙食品 … 蛋糕」）不算
    egg_query_context = f"{req.item_name} {norm_info['cleaned_name']}"

    fb_key = (
        req.item_name
        if req.item_name in feedback
        else (norm_info["cleaned_name"] if norm_info["cleaned_name"] in feedback else None)
    )
    if fb_key is not None:
        fb = feedback[fb_key]
        base_kg, direct_unit, hidden_unit = _split_carbon_units(fb)
        effective_units = _compute_effective_units(
            fb,
            float(req.quantity),
            amount_val,
            amount_unit,
            unit_scale=1.0,
            item_name=req.item_name,
        )
        total_kg = round(base_kg * effective_units, 4)
        fb_source = str(fb.get("source") or "人工校正記憶（manual_corrections.json）")
        return {
            "item_name": req.item_name,
            "canonical_name": norm_info["canonical_name"],
            "matched": True,
            "match_mode": "manual_correction",
            "is_estimated": False,
            "label": "已對齊碳係數（人工校正記憶）",
            "confidence": 0.99,
            "threshold": threshold,
            "factor_code": fb["factor_code"],
            "factor_name": fb["factor_name"],
            "category_key": fb["category_key"],
            "category_label": fb["category_label"],
            "unit_kg_co2e": base_kg,
            "declared_unit": str(fb.get("declared_unit") or "件"),
            "effective_units": round(effective_units, 4),
            "total_kg_co2e": total_kg,
            "direct_kg_co2e": round(direct_unit * effective_units, 4),
            "hidden_carbon_cost_kg": round(hidden_unit * effective_units, 4),
            "source": fb_source,
            "factor_source": fb_source,
            "basis": f"依先前人工校正紀錄對齊 {fb['factor_name']}（{base_kg} kg CO2e/{fb.get('declared_unit', '件')}）",
            "top3_candidates": [],
        }

    top3: List[Dict[str, Any]] = []
    chroma_ok = False
    if _is_vector_align_enabled():
        try:
            collection = _build_chroma_collection(force_rebuild=False)
            query_res = collection.query(query_texts=[query_text], n_results=3)

            metadatas_list = (query_res.get("metadatas") or [[]])[0]
            distances_list = (query_res.get("distances") or [[]])[0]

            for meta, dist in zip(metadatas_list, distances_list):
                if not meta:
                    continue
                d = max(0.0, float(dist))
                similarity = round(max(0.0, min(1.0, math.exp(-d * 0.65))), 4)
                cat_k = str(meta.get("category_key") or "food")
                code_str = str(meta.get("factor_code") or "")
                raw_factor = factor_by_code.get(code_str, {})
                cand_info = {
                    "factor_name": str(meta.get("factor_name") or ""),
                    "keywords": raw_factor.get("keywords") or [],
                }
                if _is_category_conflict(hinted_cat, cat_k):
                    similarity = round(max(0.0, similarity - 0.35), 4)
                if _has_egg_mismatch(egg_query_context, cand_info):
                    similarity = round(max(0.0, similarity - 0.55), 4)
                if _is_unit_mismatch(req.item_name, meta):
                    similarity = round(max(0.0, similarity - 0.3), 4)

                total_kg, direct_kg, hidden_kg = _split_carbon_units(meta)
                top3.append(
                    {
                        "factor_code": code_str,
                        "factor_name": str(meta.get("factor_name") or ""),
                        "category_key": cat_k,
                        "category_label": str(meta.get("category_label") or "餐飲食物"),
                        "kg_co2e": total_kg,
                        "direct_kg_co2e": direct_kg,
                        "hidden_supply_kg_co2e": hidden_kg,
                        "declared_unit": str(meta.get("declared_unit") or "件"),
                        "unit_to_base_gram": float(meta.get("unit_to_base_gram") or 1.0),
                        "is_weight_unit": int(meta.get("is_weight_unit") or 0),
                        "source": str(meta.get("source") or "環境部產品碳足跡係數庫（MOENV CFP_P_02）"),
                        "similarity": similarity,
                    }
                )
            top3.sort(key=lambda x: x["similarity"], reverse=True)
            chroma_ok = True
        except Exception as exc:
            logger.warning("向量檢索失敗，改用關鍵字比對：%s", exc)
            top3 = _keyword_fallback_candidates(query_text, factors_all, req.item_name)
    else:
        top3 = _keyword_fallback_candidates(query_text, factors_all, req.item_name)

    reranked = _llm_rerank_and_score(f"{norm_info['canonical_name']} ({req.item_name})", top3)
    if reranked is not None:
        best = reranked
        confidence = float(reranked["confidence"])
    elif top3:
        best = dict(top3[0])
        kw_hit = False
        for f in factors_all:
            if f.get("factor_code") == best["factor_code"]:
                for kw in f.get("keywords") or []:
                    if _usable_keyword(str(kw)) and str(kw).lower() in query_text.lower():
                        kw_hit = True
                        break
        base_conf = best["similarity"] if chroma_ok else max(best["similarity"], 0.82)
        confidence = round(min(0.95, max(base_conf, 0.86 if kw_hit else base_conf)), 4)
        best["confidence"] = confidence
    else:
        best = None
        confidence = 0.0

    if best and str(best.get("factor_code") or "").startswith("EXT-"):
        # 文獻推估係數仍可自動計入，但信心分數低於環境部係數，以便區分
        confidence = min(confidence, EXT_FACTOR_CONFIDENCE)
        best["confidence"] = confidence

    best_raw = factor_by_code.get(str((best or {}).get("factor_code") or ""), {})
    egg_mismatch = bool(
        best and _has_egg_mismatch(egg_query_context, {**best_raw, **best})
    )
    if egg_mismatch:
        confidence = min(confidence, 0.35)

    category_conflict = bool(
        best and _is_category_conflict(hinted_cat, str(best.get("category_key") or ""))
    )
    if best and _is_unit_mismatch(req.item_name, best):
        confidence = min(confidence, 0.5)

    if best is None or confidence < threshold or category_conflict or egg_mismatch:
        cat_key = (
            inferred_cat
            if inferred_cat in averages
            else (
                best["category_key"]
                if (best and best.get("category_key") in averages and not category_conflict)
                else default_cat
            )
        )
        if cat_key not in averages:
            if not averages:
                raise HTTPException(status_code=500, detail="尚未設定類別平均係數")
            cat_key = next(iter(averages.keys()))

        cat_info = averages[cat_key]
        avg_kg = float(cat_info.get("avg_kg_co2e") or cat_info.get("kg_co2e") or 0.0)
        eff_units = _compute_fallback_units(
            float(req.quantity),
            amount_val,
            amount_unit,
            cat_key,
            item_name=req.item_name,
        )
        est_total = round(avg_kg * eff_units, 4)
        est_source = "系統估算設定檔（carbon_estimation_config.json）"

        if egg_mismatch and best:
            conflict_reason = (
                f"輸入含蛋類品項但候選係數（{best.get('factor_name')}）非蛋類，改走 {cat_info.get('label', cat_key)} 類別平均估算"
            )
        elif category_conflict and best:
            conflict_reason = (
                f"候選係數類別（{best.get('category_label')}）與推斷類別（{cat_info.get('label', cat_key)}）不符，改走類別平均估算"
            )
        else:
            conflict_reason = (
                cat_info.get("basis")
                or f"信心分數 {confidence} 低於門檻 {threshold}，依 {cat_info.get('label', cat_key)} 類別平均係數（{avg_kg} kg CO2e）× 有效單位 {eff_units} 估算"
            )

        return {
            "item_name": req.item_name,
            "canonical_name": norm_info["canonical_name"],
            "matched": False,
            "match_mode": "category_average",
            "is_estimated": True,
            "label": "估算品項",
            "confidence": confidence,
            "threshold": threshold,
            "factor_code": None,
            "factor_name": f"{cat_info.get('label', cat_key)}大類平均係數",
            "category_key": cat_key,
            "category_label": cat_info.get("label", cat_key),
            "unit_kg_co2e": avg_kg,
            "declared_unit": str(cat_info.get("unit") or "份"),
            "effective_units": eff_units,
            "total_kg_co2e": est_total,
            "direct_kg_co2e": round(est_total * split["direct_ratio"], 4),
            "hidden_carbon_cost_kg": round(est_total * split["hidden_ratio"], 4),
            "source": est_source,
            "factor_source": est_source,
            "basis": conflict_reason,
            # 關鍵字完全查不到時，仍以「字元相近」列出參考候選，方便管理者在審核頁直接挑選
            "top3_candidates": top3 or _char_overlap_candidates(req.item_name, factors_all),
        }

    base_kg, direct_unit, hidden_unit = _split_carbon_units(best)
    effective_units = _compute_effective_units(
        best,
        float(req.quantity),
        amount_val,
        amount_unit,
        unit_scale=unit_scale if amount_val is None else 1.0,
        item_name=req.item_name,
    )
    total_kg_co2e = round(base_kg * effective_units, 4)
    matched_source = str(best.get("source") or "環境部產品碳足跡係數庫（MOENV CFP_P_02）")

    return {
        "item_name": req.item_name,
        "canonical_name": norm_info["canonical_name"],
        "matched": True,
        "match_mode": "matched",
        "is_estimated": False,
        "label": "已對齊碳係數",
        "confidence": confidence,
        "threshold": threshold,
        "factor_code": best["factor_code"],
        "factor_name": best["factor_name"],
        "category_key": best["category_key"],
        "category_label": best["category_label"],
        "unit_kg_co2e": base_kg,
        "declared_unit": str(best.get("declared_unit") or "件"),
        "effective_units": round(effective_units, 4),
        "total_kg_co2e": total_kg_co2e,
        "direct_kg_co2e": round(direct_unit * effective_units, 4),
        "hidden_carbon_cost_kg": round(hidden_unit * effective_units, 4),
        "source": matched_source,
        "factor_source": matched_source,
        "basis": f"信心分數 {confidence} ≥ 門檻 {threshold}，對齊係數 {best['factor_name']}（{base_kg} kg CO2e/{best['declared_unit']}）× 有效單位 {round(effective_units, 4)}",
        "top3_candidates": top3,
    }


def compute_with_factor(item_name: str, quantity: float, factor: Dict[str, Any]) -> Dict[str, Any]:
    """以指定標準係數重新計算碳排（表 4-2-1-1-4-3 審核與重算控制器：重新計算碳排()）。"""
    amount_val, amount_unit = extract_measure_from_text(item_name)
    norm_info = normalize_item_query(item_name)
    unit_scale = float(norm_info.get("unit_scale") or 1.0)
    base_kg, direct_unit, hidden_unit = _split_carbon_units(factor)
    effective_units = _compute_effective_units(
        factor,
        float(quantity),
        amount_val,
        amount_unit,
        unit_scale=unit_scale if amount_val is None else 1.0,
        item_name=item_name,
    )
    total = round(base_kg * effective_units, 4)
    source = str(factor.get("source") or "環境部產品碳足跡係數庫（MOENV CFP_P_02）")
    return {
        "factor_code": factor.get("factor_code"),
        "factor_name": factor.get("factor_name"),
        "category_key": factor.get("category_key"),
        "category_label": factor.get("category_label"),
        "unit_kg_co2e": base_kg,
        "declared_unit": str(factor.get("declared_unit") or "件"),
        "effective_units": round(effective_units, 4),
        "total_kg_co2e": total,
        "direct_kg_co2e": round(direct_unit * effective_units, 4),
        "hidden_carbon_cost_kg": round(hidden_unit * effective_units, 4),
        "source": source,
        "factor_source": source,
        "basis": f"指定係數 {factor.get('factor_name')}（{base_kg} kg CO2e/{factor.get('declared_unit') or '件'}）× 有效單位 {round(effective_units, 4)}",
    }


def build_correction_record(
    factor: Optional[Dict[str, Any]], category_key: str, custom_kg_co2e: Optional[float]
) -> Dict[str, Any]:
    split = get_carbon_split()
    averages = get_category_averages()
    if factor is not None:
        if custom_kg_co2e:
            # 舊版在指定自訂係數時仍沿用原係數的直接／隱形碳數值，造成三者加總不一致
            total_kg = float(custom_kg_co2e)
            direct_kg = round(total_kg * split["direct_ratio"], 6)
            hidden_kg = round(total_kg * split["hidden_ratio"], 6)
        else:
            total_kg, direct_kg, hidden_kg = _split_carbon_units(factor)
        return {
            "factor_code": factor["factor_code"],
            "factor_name": factor["factor_name"],
            "category_key": factor["category_key"],
            "category_label": factor["category_label"],
            "kg_co2e": total_kg,
            "direct_kg_co2e": direct_kg,
            "hidden_supply_kg_co2e": hidden_kg,
            "declared_unit": factor.get("declared_unit", "件"),
            "unit_to_base_gram": float(factor.get("unit_to_base_gram", 1.0)),
            "is_weight_unit": int(factor.get("is_weight_unit", 0)),
            "source": str(factor.get("source") or "環境部產品碳足跡係數庫（MOENV CFP_P_02）"),
        }

    cat_key = category_key if category_key in averages else "food"
    cat_info = averages.get(cat_key) or {"label": cat_key, "avg_kg_co2e": 1.0, "unit": "份"}
    total_kg = float(custom_kg_co2e or cat_info.get("avg_kg_co2e") or cat_info.get("kg_co2e") or 0.0)
    return {
        "factor_code": "MANUAL-CUSTOM",
        "factor_name": f"{cat_info.get('label', cat_key)}手動校正係數",
        "category_key": cat_key,
        "category_label": cat_info.get("label", cat_key),
        "kg_co2e": total_kg,
        "direct_kg_co2e": round(total_kg * split["direct_ratio"], 6),
        "hidden_supply_kg_co2e": round(total_kg * split["hidden_ratio"], 6),
        "declared_unit": cat_info.get("unit", "份"),
        "unit_to_base_gram": 1.0,
        "is_weight_unit": 0,
        "source": "管理者手動校正",
    }


def remember_correction(raw_name: str, record: Dict[str, Any], corrected_by: Optional[str]) -> None:
    """寫入人工校正記憶並同步向量庫，之後相同品名會直接套用校正結果。"""
    _save_feedback(raw_name, record, corrected_by)
    try:
        rebuild_vector_index()
    except Exception as exc:
        logger.warning("校正後重建向量庫失敗：%s", exc)


@router.post("/correct")
def save_manual_correction(
    req: ManualCorrectionRequest, admin: Dict[str, Any] = Depends(require_admin)
) -> Dict[str, Any]:
    """全域人工校正（僅限系統管理者；一般民眾的校正只影響自己的單筆紀錄）。"""
    factor = None
    if req.factor_code:
        factor = next(
            (f for f in get_all_emission_factors() if f.get("factor_code") == req.factor_code),
            None,
        )
        if factor is None:
            raise HTTPException(status_code=404, detail=f"找不到係數代碼：{req.factor_code}")

    record = build_correction_record(factor, req.category_key, req.custom_kg_co2e)
    remember_correction(req.item_name, record, admin.get("phone"))
    return {
        "status": "ok",
        "message": "已儲存人工校正並更新向量庫",
        "item_name": req.item_name,
        "correction": record,
    }

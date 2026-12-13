"""日常發票載具之個人碳足跡與隱形碳成本智慧盤查推估系統 — 後端 API 進入點。

模組與第四章功能對照：
  user_service       會員功能（註冊、登入、個人資料、載具條碼、推播設定）
  invoice_service    數據收集：掃描電子發票、手動輸入消費明細
  meal_service       新增餐點記錄
  ledger_service     數據呈現：時間區段、碳帳本、碳排明細、低碳替代建議
  notification_service 推播：一般民眾每週高碳排提醒
  admin_service      分析：審核語意對齊結果、維護標準碳排放係數、全站統計、異常示警
  ai_carbon_aligner  AI 語意對齊模組（向量檢索 + LLM 重排 + 信心分數）
  carbon_moenv_service 標準碳排放係數（環境部 CFP 係數庫）
"""
try:  # 本機開發時讀取 .env；雲端平台直接用環境變數
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass

import hashlib
import json
import logging
import os
import threading

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from admin_service import router as admin_router
from ai_carbon_aligner import router as ai_carbon_router
from carbon_moenv_service import EXTRA_JSON_PATH, SEED_JSON_PATH, load_seed_data
from carbon_moenv_service import router as carbon_router
from db import ensure_schema, try_get_db_connection
from invoice_service import router as invoice_router
from ledger_service import router as ledger_router
from meal_service import router as meal_router
from notification_service import router as notification_router
from user_service import router as user_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("carbon.main")

app = FastAPI(title="日常發票載具之個人碳足跡與隱形碳成本智慧盤查推估系統")

# 使用 Bearer Token 驗證，不需要 cookie，因此不開啟 allow_credentials。
# 正式環境請以 CORS_ORIGINS 指定前端網址（逗號分隔），例如 https://carbon-app.vercel.app
_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

for r in (user_router, invoice_router, meal_router, ledger_router, notification_router, admin_router,
          carbon_router, ai_carbon_router):
    app.include_router(r)


def _realign_existing_records() -> None:
    try:
        from backfill_carbon_records import realign_all

        logger.info("係數庫已更新，重新推估既有紀錄：%s", realign_all())
    except Exception as exc:
        logger.warning("重新推估既有紀錄失敗：%s", exc)


def sync_seed_factors() -> None:
    """種子檔（moenv_cfp_seed_data.json）有變動時同步至資料庫：
    - 新增／更新種子內的 MOENV 係數（含重新分類後的類別）
    - 刪除已不在種子內的 MOENV 係數（舊版誤收的柴油、交通工具、化學品等）
    - 管理者自行新增的 CF 開頭係數不受影響
    以檔案雜湊記錄於 app_meta，種子未變動時不會覆蓋管理者對係數的修改。
    """
    conn = try_get_db_connection()
    if conn is None:
        return
    try:
        raw = SEED_JSON_PATH.read_bytes()
        if EXTRA_JSON_PATH.exists():  # 補充係數檔變動時也要重新同步
            raw += EXTRA_JSON_PATH.read_bytes()
        version = hashlib.sha1(raw).hexdigest()
        with conn.cursor() as cur:
            cur.execute("SELECT meta_value FROM app_meta WHERE meta_key='seed_version'")
            row = cur.fetchone()
            if row and row["meta_value"] == version:
                return
            seed = load_seed_data()
            src = seed.get("source") or {}
            rows = []
            for f in seed.get("emission_factors", []):
                kws = f.get("keywords") or []
                rows.append((
                    f["factor_code"], f["factor_name"], f.get("category_key", "food"),
                    f.get("category_label", "餐飲食物"), f.get("declared_unit", "件"),
                    float(f.get("unit_to_base_gram") or 1), int(f.get("is_weight_unit") or 0),
                    float(f.get("kg_co2e") or 0), f.get("direct_kg_co2e"), f.get("hidden_supply_kg_co2e"),
                    ",".join(kws) if isinstance(kws, list) else str(kws),
                    f.get("source") or src.get("name"), src.get("url"), f.get("announce_year"),
                ))
            cur.executemany(
                """
                INSERT INTO emission_factors (factor_code, factor_name, category_key, category_label,
                    declared_unit, unit_to_base_gram, is_weight_unit, kg_co2e, direct_kg_co2e,
                    hidden_supply_kg_co2e, keywords, source_name, source_url, announce_year)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE factor_name=VALUES(factor_name), category_key=VALUES(category_key),
                    category_label=VALUES(category_label), declared_unit=VALUES(declared_unit),
                    unit_to_base_gram=VALUES(unit_to_base_gram), is_weight_unit=VALUES(is_weight_unit),
                    kg_co2e=VALUES(kg_co2e), direct_kg_co2e=VALUES(direct_kg_co2e),
                    hidden_supply_kg_co2e=VALUES(hidden_supply_kg_co2e), keywords=VALUES(keywords),
                    source_name=VALUES(source_name), source_url=VALUES(source_url),
                    announce_year=VALUES(announce_year)
                """,
                rows,
            )
            removed = 0
            for prefix in ("MOENV-", "EXT-"):
                keep = [r[0] for r in rows if r[0].startswith(prefix)]
                if not keep:
                    continue
                ph = ",".join(["%s"] * len(keep))
                cur.execute(
                    f"DELETE FROM emission_factors WHERE factor_code LIKE %s AND factor_code NOT IN ({ph})",
                    [prefix + "%", *keep],
                )
                removed += cur.rowcount
            cur.execute(
                "INSERT INTO app_meta (meta_key, meta_value) VALUES ('seed_version', %s) "
                "ON DUPLICATE KEY UPDATE meta_value=VALUES(meta_value)",
                (version,),
            )
        conn.commit()
        logger.info("已同步 %d 筆種子係數，移除 %d 筆過時係數", len(rows), removed)
        if row:  # 係數庫有更新（非第一次建立）：背景重新推估既有紀錄，不擋住啟動
            threading.Thread(target=_realign_existing_records, daemon=True).start()
    except Exception as exc:
        logger.warning("同步種子係數失敗：%s", exc)
    finally:
        conn.close()


@app.on_event("startup")
def on_startup() -> None:
    if ensure_schema():
        sync_seed_factors()
    else:
        logger.warning("資料庫尚未就緒，略過資料表初始化")


@app.get("/api/health")
def health() -> dict:
    conn = try_get_db_connection()
    ok = conn is not None
    if conn is not None:
        conn.close()
    return {"status": "ok", "database": "connected" if ok else "unavailable"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", 8000)), reload=False)

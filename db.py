"""資料庫連線與資料表初始化（對應第四章 4.3 類別圖之實體類別）。

統一所有模組的 MySQL 連線設定，支援下列環境變數（擇一即可）：
  - DB_HOST / DB_PORT / DB_USER / DB_PASSWORD / DB_NAME
  - MYSQLHOST / MYSQLPORT / MYSQLUSER / MYSQLPASSWORD / MYSQLDATABASE（Railway 預設）
  - MYSQL_URL / MYSQL_PUBLIC_URL / DATABASE_URL（mysql://user:pass@host:port/db）

加密連線（TiDB Cloud 等雲端資料庫必須使用）：
  - DB_SSL=true 開啟；主機名稱含 tidbcloud.com 時自動開啟
  - DB_SSL_CA 可指定 CA 憑證路徑，未指定時使用 certifi 或系統憑證
"""
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import unquote, urlparse

import pymysql

logger = logging.getLogger("carbon.db")

BASE_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = BASE_DIR / "schema.sql"


def _first_env(*names: str) -> Optional[str]:
    for n in names:
        val = os.getenv(n)
        if val not in (None, ""):
            return val
    return None


def _resolve_settings() -> dict:
    host = _first_env("DB_HOST", "MYSQLHOST", "MYSQL_HOST")
    port = _first_env("DB_PORT", "MYSQLPORT", "MYSQL_PORT")
    user = _first_env("DB_USER", "MYSQLUSER", "MYSQL_USER")
    password = _first_env("DB_PASSWORD", "MYSQLPASSWORD", "MYSQL_PASSWORD")
    database = _first_env("DB_NAME", "MYSQLDATABASE", "MYSQL_DATABASE")

    db_url = _first_env("MYSQL_URL", "MYSQL_PUBLIC_URL", "DATABASE_URL")
    if db_url and (not host or not user or not database):
        parsed = urlparse(db_url)
        host = host or parsed.hostname
        port = port or (str(parsed.port) if parsed.port else None)
        user = user or (unquote(parsed.username) if parsed.username else None)
        if password is None and parsed.password:
            password = unquote(parsed.password)
        database = database or parsed.path.lstrip("/")

    host = host or "localhost"
    ssl_flag = str(_first_env("DB_SSL") or "").strip().lower()
    use_ssl = ssl_flag in ("1", "true", "yes", "on") or (ssl_flag == "" and "tidbcloud.com" in host)
    return {
        "host": host,
        "port": int(port or 3306),
        "user": user or "root",
        "password": password or "",
        "database": database or "carbon_db",
        "ssl": _ssl_options() if use_ssl else None,
    }


def _ssl_options() -> dict:
    """回傳 PyMySQL 的 ssl 參數：驗證伺服器憑證，避免明文傳送密碼。"""
    ca = _first_env("DB_SSL_CA")
    if not ca:
        try:
            import certifi

            ca = certifi.where()
        except Exception:
            for path in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem"):
                if os.path.exists(path):
                    ca = path
                    break
    return {"ca": ca} if ca else {}


def get_db_connection() -> pymysql.connections.Connection:
    """取得一條新的 DictCursor 連線；呼叫端負責 close()。"""
    s = _resolve_settings()
    return pymysql.connect(
        host=s["host"],
        port=s["port"],
        user=s["user"],
        password=s["password"],
        database=s["database"],
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        ssl=s["ssl"],
    )


@contextmanager
def db_cursor(commit: bool = False) -> Iterator[pymysql.cursors.DictCursor]:
    """with db_cursor(commit=True) as cur: ...  失敗自動 rollback 並關閉連線。"""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            yield cur
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def try_get_db_connection() -> Optional[pymysql.connections.Connection]:
    try:
        return get_db_connection()
    except Exception as exc:  # 資料庫未設定或暫時無法連線
        logger.warning("無法連線資料庫：%s", exc)
        return None


# 舊版資料表若缺少欄位，於啟動時自動補上（不會刪除既有資料）
_COLUMN_PATCHES = {
    "users": {
        "id": "INT NOT NULL AUTO_INCREMENT UNIQUE FIRST",
        "role": "VARCHAR(20) NOT NULL DEFAULT 'general'",
        "carrier_barcode": "VARCHAR(8) NULL",
        "fcm_token": "VARCHAR(255) NULL",
        "notify_enabled": "TINYINT(1) NOT NULL DEFAULT 1",
        "created_at": "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP",
    },
    "invoices": {
        "random_code": "VARCHAR(4) NULL",
        "seller_tax_id": "VARCHAR(8) NULL",
        "store_name": "VARCHAR(100) NULL",
        "calc_label": "VARCHAR(100) NULL",
        "source_type": "VARCHAR(20) NOT NULL DEFAULT 'qr'",
        "hidden_carbon_kg": "DECIMAL(12,4) NOT NULL DEFAULT 0",
        "created_at": "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP",
    },
    "meal_records": {
        "hidden_carbon_kg": "DECIMAL(12,4) NOT NULL DEFAULT 0",
        "created_at": "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP",
    },
    "emission_factors": {
        "direct_kg_co2e": "DECIMAL(14,6) NULL",
        "hidden_supply_kg_co2e": "DECIMAL(14,6) NULL",
        "source_name": "VARCHAR(120) NULL",
        "source_url": "VARCHAR(255) NULL",
        "announce_year": "VARCHAR(20) NULL",
        "updated_at": "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP",
    },
}


def _split_sql(text: str) -> list:
    stmts, buf = [], []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmts.append("\n".join(buf).rstrip(";"))
            buf = []
    if buf:
        stmts.append("\n".join(buf))
    return stmts


def ensure_schema() -> bool:
    """建立缺少的資料表並補齊舊表欄位。成功回傳 True。"""
    conn = try_get_db_connection()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            for stmt in _split_sql(SCHEMA_PATH.read_text(encoding="utf-8")):
                cur.execute(stmt)
            for table, cols in _COLUMN_PATCHES.items():
                cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                    (table,),
                )
                existing = {r["COLUMN_NAME"] for r in cur.fetchall()}
                for col, ddl in cols.items():
                    if col not in existing:
                        try:
                            cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{col}` {ddl}")
                        except Exception as exc:
                            logger.warning("補欄位 %s.%s 失敗：%s", table, col, exc)
        conn.commit()
        return True
    except Exception as exc:
        logger.error("初始化資料表失敗：%s", exc)
        return False
    finally:
        conn.close()

-- 日常發票載具之個人碳足跡與隱形碳成本智慧盤查推估系統
-- 資料表定義（對應第四章 4.3 類別圖）
--   會員資料 User            -> users
--   發票主檔 Invoice         -> invoices
--   發票明細 InvoiceDetail   -> invoice_items
--   餐點記錄                 -> meal_records / meal_items
--   標準碳排放係數 CarbonFactor -> emission_factors
--   碳排推估紀錄 CarbonRecord -> carbon_records
--   人工校正記憶             -> alignment_corrections
--   異常示警紀錄 AlertLog    -> alert_logs
-- 全部使用 CREATE TABLE IF NOT EXISTS，可重複執行。

CREATE TABLE IF NOT EXISTS users (
  id INT NOT NULL AUTO_INCREMENT,
  phone VARCHAR(10) NOT NULL,
  password VARCHAR(100) NOT NULL COMMENT 'bcrypt 密碼雜湊',
  nickname VARCHAR(20) NOT NULL,
  role VARCHAR(20) NOT NULL DEFAULT 'general' COMMENT 'general=一般民眾, admin=系統管理者',
  carrier_barcode VARCHAR(8) NULL COMMENT '手機條碼載具，/ + 7 碼',
  fcm_token VARCHAR(255) NULL COMMENT '推播裝置憑證',
  notify_enabled TINYINT(1) NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_users_phone (phone),
  UNIQUE KEY uk_users_carrier (carrier_barcode)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS invoices (
  id INT NOT NULL AUTO_INCREMENT,
  phone VARCHAR(10) NOT NULL,
  invoice_number VARCHAR(10) NOT NULL,
  purchase_date VARCHAR(10) NOT NULL COMMENT 'YYYY/MM/DD',
  random_code VARCHAR(4) NULL,
  seller_tax_id VARCHAR(8) NULL,
  merchant_name VARCHAR(150) NOT NULL,
  store_name VARCHAR(100) NULL,
  category_name VARCHAR(30) NOT NULL DEFAULT '一般消費',
  total_amount DECIMAL(12,2) NOT NULL DEFAULT 0,
  carbon_kg DECIMAL(12,4) NOT NULL DEFAULT 0 COMMENT '總碳排（直接 + 隱形）',
  hidden_carbon_kg DECIMAL(12,4) NOT NULL DEFAULT 0 COMMENT '隱形碳成本 kg CO2e',
  hidden_carbon_cost DECIMAL(12,2) NOT NULL DEFAULT 0 COMMENT '舊版欄位（元），已停用',
  calc_label VARCHAR(100) NULL,
  source_type VARCHAR(20) NOT NULL DEFAULT 'qr' COMMENT 'qr / electronic / traditional',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_invoices_phone_no (phone, invoice_number),
  KEY idx_invoices_phone_date (phone, purchase_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS invoice_items (
  id INT NOT NULL AUTO_INCREMENT,
  invoice_id INT NOT NULL,
  item_name VARCHAR(120) NOT NULL,
  quantity DECIMAL(10,2) NOT NULL DEFAULT 1,
  unit_price DECIMAL(12,2) NOT NULL DEFAULT 0,
  amount DECIMAL(12,2) NOT NULL DEFAULT 0,
  carbon_kg DECIMAL(12,4) NOT NULL DEFAULT 0,
  PRIMARY KEY (id),
  KEY idx_items_invoice (invoice_id),
  CONSTRAINT fk_items_invoice FOREIGN KEY (invoice_id) REFERENCES invoices (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS meal_records (
  id INT NOT NULL AUTO_INCREMENT,
  phone VARCHAR(10) NOT NULL,
  meal_name VARCHAR(20) NOT NULL,
  meal_date VARCHAR(10) NOT NULL COMMENT 'YYYY/MM/DD',
  meal_time_slot VARCHAR(10) NOT NULL DEFAULT '正餐',
  amount DECIMAL(10,2) NOT NULL DEFAULT 0,
  category_key VARCHAR(20) NOT NULL DEFAULT 'food',
  category_label VARCHAR(20) NOT NULL DEFAULT '餐飲食物',
  confidence DECIMAL(4,3) NOT NULL DEFAULT 0,
  is_estimated TINYINT(1) NOT NULL DEFAULT 0,
  carbon_kg DECIMAL(12,4) NOT NULL DEFAULT 0,
  hidden_carbon_kg DECIMAL(12,4) NOT NULL DEFAULT 0,
  hidden_carbon_cost DECIMAL(12,2) NOT NULL DEFAULT 0 COMMENT '舊版欄位（元），已停用',
  note VARCHAR(255) NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_meals_phone_date (phone, meal_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS meal_items (
  id INT NOT NULL AUTO_INCREMENT,
  meal_id INT NOT NULL,
  ingredient_name VARCHAR(30) NOT NULL,
  quantity DECIMAL(7,2) NOT NULL DEFAULT 1,
  unit VARCHAR(20) NOT NULL DEFAULT '公克 (g)',
  factor_code VARCHAR(30) NULL,
  factor_name VARCHAR(120) NULL,
  confidence DECIMAL(4,3) NOT NULL DEFAULT 0,
  is_estimated TINYINT(1) NOT NULL DEFAULT 0,
  carbon_kg DECIMAL(12,4) NOT NULL DEFAULT 0,
  PRIMARY KEY (id),
  KEY idx_meal_items_meal (meal_id),
  CONSTRAINT fk_meal_items_meal FOREIGN KEY (meal_id) REFERENCES meal_records (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS emission_factors (
  factor_code VARCHAR(30) NOT NULL,
  factor_name VARCHAR(120) NOT NULL,
  category_key VARCHAR(20) NOT NULL DEFAULT 'food',
  category_label VARCHAR(20) NOT NULL DEFAULT '餐飲食物',
  declared_unit VARCHAR(30) NOT NULL DEFAULT '件',
  unit_to_base_gram DECIMAL(14,4) NOT NULL DEFAULT 1,
  is_weight_unit TINYINT(1) NOT NULL DEFAULT 0,
  kg_co2e DECIMAL(14,6) NOT NULL DEFAULT 0 COMMENT '單位碳係數（直接 + 隱形）',
  direct_kg_co2e DECIMAL(14,6) NULL,
  hidden_supply_kg_co2e DECIMAL(14,6) NULL COMMENT '隱形碳成本係數',
  keywords VARCHAR(500) NULL,
  source_name VARCHAR(120) NULL,
  source_url VARCHAR(255) NULL,
  announce_year VARCHAR(20) NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (factor_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS carbon_records (
  id INT NOT NULL AUTO_INCREMENT,
  phone VARCHAR(10) NOT NULL,
  source_kind VARCHAR(10) NOT NULL COMMENT 'invoice / meal',
  parent_id INT NOT NULL COMMENT 'invoices.id 或 meal_records.id',
  detail_id INT NULL COMMENT 'invoice_items.id 或 meal_items.id',
  record_date DATE NOT NULL,
  raw_item_name VARCHAR(120) NOT NULL,
  quantity DECIMAL(10,2) NOT NULL DEFAULT 1,
  unit_label VARCHAR(20) NULL,
  amount DECIMAL(12,2) NOT NULL DEFAULT 0,
  factor_code VARCHAR(30) NULL,
  standard_name VARCHAR(120) NULL,
  category_key VARCHAR(20) NOT NULL DEFAULT 'living',
  category_label VARCHAR(20) NULL,
  display_category VARCHAR(10) NOT NULL DEFAULT '日用品' COMMENT '食品飲料 / 日用品 / 包裝耗材',
  unit_factor DECIMAL(14,6) NOT NULL DEFAULT 0,
  declared_unit VARCHAR(30) NULL,
  effective_units DECIMAL(14,6) NOT NULL DEFAULT 0,
  confidence DECIMAL(4,3) NOT NULL DEFAULT 0,
  is_estimated TINYINT(1) NOT NULL DEFAULT 0,
  direct_carbon DECIMAL(12,4) NOT NULL DEFAULT 0,
  hidden_carbon DECIMAL(12,4) NOT NULL DEFAULT 0,
  total_carbon DECIMAL(12,4) NOT NULL DEFAULT 0,
  audit_status VARCHAR(12) NOT NULL DEFAULT 'auto' COMMENT 'auto / pending / confirmed / corrected',
  factor_source VARCHAR(150) NULL,
  basis VARCHAR(400) NULL,
  candidates_json TEXT NULL COMMENT '向量檢索前三筆候選係數',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_cr_phone_date (phone, record_date),
  KEY idx_cr_parent (source_kind, parent_id),
  KEY idx_cr_audit (audit_status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS alignment_corrections (
  raw_name VARCHAR(120) NOT NULL,
  factor_code VARCHAR(30) NOT NULL,
  record_json TEXT NOT NULL,
  corrected_by VARCHAR(10) NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (raw_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS merchant_categories (
  seller_tax_id VARCHAR(8) NOT NULL,
  merchant_name VARCHAR(100) NOT NULL,
  category_name VARCHAR(30) NOT NULL,
  PRIMARY KEY (seller_tax_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS alert_logs (
  alert_id INT NOT NULL AUTO_INCREMENT,
  alert_type VARCHAR(30) NOT NULL,
  message VARCHAR(255) NOT NULL,
  pending_count INT NOT NULL DEFAULT 0,
  push_status VARCHAR(20) NOT NULL DEFAULT 'logged' COMMENT 'logged / sent / failed',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (alert_id),
  KEY idx_alert_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS app_meta (
  meta_key VARCHAR(50) NOT NULL,
  meta_value VARCHAR(255) NOT NULL,
  PRIMARY KEY (meta_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS user_notifications (
  id INT NOT NULL AUTO_INCREMENT,
  phone VARCHAR(10) NOT NULL,
  notify_type VARCHAR(30) NOT NULL COMMENT 'weekly_high_carbon',
  title VARCHAR(100) NOT NULL,
  message VARCHAR(255) NOT NULL,
  link VARCHAR(100) NULL COMMENT '點選後開啟的頁面，例如 /advice',
  period_key VARCHAR(20) NOT NULL COMMENT '同一週只提醒一次，例如 2026-12-07',
  carbon_kg DECIMAL(12,4) NOT NULL DEFAULT 0,
  threshold_kg DECIMAL(12,4) NOT NULL DEFAULT 0,
  push_status VARCHAR(20) NOT NULL DEFAULT 'in_app' COMMENT 'in_app / sent / failed',
  is_read TINYINT(1) NOT NULL DEFAULT 0,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_notify_once (phone, notify_type, period_key),
  KEY idx_notify_phone (phone, is_read)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS eco_suggestions (
  suggestion_id INT NOT NULL AUTO_INCREMENT,
  phone VARCHAR(10) NOT NULL,
  record_id INT NOT NULL COMMENT '對應的碳排推估紀錄（高碳排品項）',
  high_carbon_item VARCHAR(120) NOT NULL,
  original_factor_code VARCHAR(30) NULL,
  alternative_item VARCHAR(120) NOT NULL,
  alternative_factor_code VARCHAR(30) NOT NULL,
  original_carbon DECIMAL(12,4) NOT NULL DEFAULT 0,
  saved_carbon DECIMAL(12,4) NOT NULL DEFAULT 0 COMMENT '預估減碳量 kg CO2e',
  saved_money DECIMAL(8,0) NOT NULL DEFAULT 0 COMMENT '預估省下金額（元）',
  basis VARCHAR(300) NULL,
  in_shopping_list TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否已加入低碳購物清單',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (suggestion_id),
  UNIQUE KEY uk_eco_record (phone, record_id),
  KEY idx_eco_list (phone, in_shopping_list),
  CONSTRAINT fk_eco_record FOREIGN KEY (record_id) REFERENCES carbon_records (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Maseru Pulse schema v1.0 (SQLite)
-- Money is stored as integer lisente (1 LSL = 100 lisente). Timestamps are stored in UTC (ISO-8601, +00:00)
-- with a derived SAST (+02:00) shadow column for reporting convenience.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
  id             TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  client         TEXT,
  venue          TEXT,
  region         TEXT NOT NULL DEFAULT 'Maseru',
  starts_at_sast TEXT,
  ends_at_sast   TEXT,
  currency       TEXT NOT NULL DEFAULT 'LSL',
  vat_rate_pct   REAL NOT NULL DEFAULT 0,
  vat_inclusive  INTEGER NOT NULL DEFAULT 1,
  status         TEXT NOT NULL DEFAULT 'draft'
                 CHECK (status IN ('draft','open','closed','archived')),
  created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS registers (
  event_id      TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  register_code TEXT NOT NULL,
  name          TEXT,
  PRIMARY KEY (event_id, register_code)
);

CREATE TABLE IF NOT EXISTS event_items (
  event_id       TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  sku            TEXT NOT NULL,
  name           TEXT NOT NULL,
  category       TEXT,
  menu_price_ls  INTEGER NOT NULL DEFAULT 0,
  cost_ls        INTEGER NOT NULL DEFAULT 0,
  active         INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (event_id, sku)
);

CREATE TABLE IF NOT EXISTS tenders (
  event_id               TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  tender                 TEXT NOT NULL,
  kind                   TEXT NOT NULL
                         CHECK (kind IN ('CASH','CARD','MOBILE','PREPAID','OTHER')),
  collected_at_till      INTEGER NOT NULL DEFAULT 1,
  requires_reconciliation INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (event_id, tender)
);

CREATE TABLE IF NOT EXISTS receipts (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id         TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  register_code    TEXT NOT NULL,
  receipt_number   TEXT NOT NULL,
  seq              INTEGER NOT NULL,
  type             TEXT NOT NULL CHECK (type IN ('SALE','REFUND')),
  occurred_at_utc  TEXT NOT NULL,
  occurred_at_sast TEXT NOT NULL,
  gross_ls         INTEGER NOT NULL CHECK (gross_ls >= 0),  -- magnitude; sign is implied by type
  vat_ls           INTEGER NOT NULL DEFAULT 0,
  lines_count      INTEGER,
  units            INTEGER,
  staff_ref        TEXT,
  order_ref        TEXT,          -- free-text label (guest/table). Treated as personal data if present.
  customer_id      TEXT,          -- NULL when no customer was captured
  refund_of        TEXT,          -- receipt_number of the original SALE (refunds only)
  source           TEXT NOT NULL DEFAULT 'loyverse',
  external_ref     TEXT,          -- idempotency key supplied by the source; NULL allowed
  created_at       TEXT NOT NULL,
  UNIQUE (event_id, receipt_number),
  UNIQUE (event_id, external_ref)
);
CREATE INDEX IF NOT EXISTS idx_receipts_event   ON receipts(event_id);
CREATE INDEX IF NOT EXISTS idx_receipts_reg     ON receipts(event_id, register_code, seq);
CREATE INDEX IF NOT EXISTS idx_receipts_time    ON receipts(event_id, occurred_at_utc);

CREATE TABLE IF NOT EXISTS receipt_lines (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  receipt_id    INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
  sku           TEXT NOT NULL,
  qty           INTEGER NOT NULL CHECK (qty > 0),
  unit_price_ls INTEGER NOT NULL CHECK (unit_price_ls >= 0),
  line_total_ls INTEGER NOT NULL CHECK (line_total_ls >= 0),
  cost_ls       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_lines_receipt ON receipt_lines(receipt_id);

CREATE TABLE IF NOT EXISTS payments (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  receipt_id INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
  tender     TEXT NOT NULL,
  amount_ls  INTEGER NOT NULL CHECK (amount_ls >= 0),  -- always a positive magnitude
  note       TEXT
);
CREATE INDEX IF NOT EXISTS idx_payments_receipt ON payments(receipt_id);

CREATE TABLE IF NOT EXISTS tender_reconciliations (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id      TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  tender        TEXT NOT NULL,
  collected_ls  INTEGER NOT NULL,
  reconciled_by TEXT,
  reconciled_at TEXT NOT NULL,
  note          TEXT
);

CREATE TABLE IF NOT EXISTS shifts (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id        TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  register_code   TEXT NOT NULL,
  opened_at_utc   TEXT NOT NULL,
  opened_by       TEXT,
  opening_float_ls INTEGER NOT NULL DEFAULT 0,
  closed_at_utc   TEXT,
  closed_by       TEXT,
  counted_cash_ls INTEGER,
  expected_cash_ls INTEGER,
  variance_ls     INTEGER,
  status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed'))
);
CREATE INDEX IF NOT EXISTS idx_shifts_event ON shifts(event_id, register_code);

CREATE TABLE IF NOT EXISTS item_sales_summary (
  event_id   TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  sku        TEXT NOT NULL,
  units_sold INTEGER NOT NULL DEFAULT 0,
  revenue_ls INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (event_id, sku)
);

CREATE TABLE IF NOT EXISTS stock_positions (
  event_id      TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  sku           TEXT NOT NULL,
  closing_units INTEGER,
  opening_units INTEGER,
  flag          TEXT,          -- stock flag, e.g. ok | negative_stock | unpriced
  PRIMARY KEY (event_id, sku)
);

CREATE TABLE IF NOT EXISTS source_checks (
  event_id    TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  check_name  TEXT NOT NULL,
  value_ls    INTEGER NOT NULL,
  note        TEXT,
  PRIMARY KEY (event_id, check_name)
);

CREATE TABLE IF NOT EXISTS ingest_runs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id      TEXT,
  kind          TEXT NOT NULL,
  source_ref    TEXT,
  started_at    TEXT NOT NULL,
  finished_at   TEXT,
  rows_in       INTEGER NOT NULL DEFAULT 0,
  rows_loaded   INTEGER NOT NULL DEFAULT 0,
  rows_skipped  INTEGER NOT NULL DEFAULT 0,
  checksum      TEXT,
  archive_path  TEXT,
  status        TEXT NOT NULL DEFAULT 'running',
  detail_json   TEXT
);

CREATE TABLE IF NOT EXISTS integrity_runs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id     TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  ran_at       TEXT NOT NULL,
  score        REAL NOT NULL,
  grade        TEXT NOT NULL,
  passed       INTEGER NOT NULL DEFAULT 0,
  warned       INTEGER NOT NULL DEFAULT 0,
  failed       INTEGER NOT NULL DEFAULT 0,
  findings_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_snapshots (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  generated_at      TEXT NOT NULL,
  source_db         TEXT NOT NULL,
  source_checksum   TEXT,
  raw_rows          INTEGER NOT NULL,
  deduped_rows      INTEGER NOT NULL,
  latest_capture_at TEXT,
  freshness_days    REAL,
  parity_ok         INTEGER,
  cells_json        TEXT NOT NULL,
  summary_json      TEXT
);

CREATE TABLE IF NOT EXISTS mwep_outputs (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  period          TEXT NOT NULL,
  contract_version TEXT NOT NULL,
  generated_at    TEXT NOT NULL,
  k_threshold     INTEGER NOT NULL,
  suppressed_cells INTEGER NOT NULL DEFAULT 0,
  payload_json    TEXT NOT NULL,
  payload_sha256  TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'pilot'
);

CREATE TABLE IF NOT EXISTS report_runs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id      TEXT,
  kind          TEXT NOT NULL,
  generated_at  TEXT NOT NULL,
  formats       TEXT,
  outputs_json  TEXT
);

-- Append-only, hash-chained audit trail. Never UPDATE or DELETE rows here.
CREATE TABLE IF NOT EXISTS audit_log (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  at_utc     TEXT NOT NULL,
  actor      TEXT NOT NULL,
  action     TEXT NOT NULL,
  entity     TEXT,
  entity_id  TEXT,
  detail_json TEXT,
  prev_hash  TEXT,
  entry_hash TEXT NOT NULL
);

-- Provenance / lineage: every derived product records its inputs, pipeline and checksum.
CREATE TABLE IF NOT EXISTS lineage (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  output_type  TEXT NOT NULL,      -- report | mwep | indicator_snapshot | market_snapshot
  output_ref   TEXT NOT NULL,
  generated_at TEXT NOT NULL,
  pipeline     TEXT NOT NULL,      -- module.function@version
  inputs_json  TEXT NOT NULL,      -- [{type, ref, rows, checksum}]
  output_sha256 TEXT,
  git_commit   TEXT,
  environment  TEXT
);

-- Release approvals: external products carry a classification and explicit approval.
CREATE TABLE IF NOT EXISTS approvals (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  product_type   TEXT NOT NULL,    -- mwep | market_index | report | claim
  product_ref    TEXT NOT NULL,
  classification TEXT NOT NULL CHECK (classification IN ('INTERNAL','CLIENT','PUBLIC')),
  status         TEXT NOT NULL DEFAULT 'requested'
                 CHECK (status IN ('requested','approved','rejected','withdrawn')),
  requested_by   TEXT,
  requested_at   TEXT NOT NULL,
  decided_by     TEXT,
  decided_at     TEXT,
  note           TEXT
);

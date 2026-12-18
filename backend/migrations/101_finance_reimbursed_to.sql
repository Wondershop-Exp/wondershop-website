-- 2026-12-18, per Shruti: on + Other costs, "Reimbursed to" = who actually got
-- the money (e.g. Sidhant paid Amazon from his own pocket). Defaults to the
-- partner. Reports (P&L, payouts...) still group by partner.
-- Safe to run more than once (applied on startup by db_ensure.py).
ALTER TABLE finance_costs ADD COLUMN IF NOT EXISTS reimbursed_to VARCHAR(200);

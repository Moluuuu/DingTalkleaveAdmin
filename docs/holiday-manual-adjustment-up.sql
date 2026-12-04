-- Additive: manual holiday-comp adjustments and the admin audit trail.
-- Applied to the production ledger only after an approved backup; the tables are
-- additive so the previous release keeps reading and writing the ledger.
CREATE TABLE IF NOT EXISTS holiday_manual_adjustments (
    adjustment_id TEXT PRIMARY KEY NOT NULL,
    operation_id TEXT NOT NULL,
    userid TEXT NOT NULL,
    period TEXT NOT NULL,
    holiday_id TEXT NOT NULL REFERENCES holiday_rules(holiday_id),
    half_days INTEGER NOT NULL CHECK (half_days <> 0),
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS holiday_manual_adjustments_pool
    ON holiday_manual_adjustments(userid, period);
CREATE INDEX IF NOT EXISTS holiday_manual_adjustments_operation
    ON holiday_manual_adjustments(operation_id);
CREATE TABLE IF NOT EXISTS holiday_admin_audit (
    audit_id TEXT PRIMARY KEY NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    payload TEXT NOT NULL,
    actor TEXT NOT NULL,
    auth_type TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL
);

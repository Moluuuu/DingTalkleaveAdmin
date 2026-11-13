-- LA multi-kind, phase 1 ROLLBACK REVIEW DRAFT. NOT EXECUTED.
-- Hybrid reversal: rebuild balances/rules WITHOUT kind; DROP COLUMN on the three history tables.
-- Only before reopening writes; external baselines MUST prove no new business writes.
-- Empty annual rows/batches alone DO NOT prove rollback safety. After live writes prefer forward repair.
-- Requires SQLite >=3.35.0, verified exact schema, no unhandled indexes/triggers/views/inbound FKs.
-- ONE fresh connection; execute individually, any error => ROLLBACK and nonzero exit; never executescript.
-- Before COMMIT require exactly 16 guard rows, fixed DOWN_PHASES names and ok=1 for every row.
-- Save foreign_keys and restore its actual original value in finally; no writes or DROP executed this phase.
PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;
CREATE TEMP TABLE _mk_down_guard (phase TEXT NOT NULL, ok INTEGER NOT NULL CHECK (ok = 1));
INSERT INTO _mk_down_guard SELECT 'leave_balances public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM leave_balances WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'quota_rules public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM quota_rules WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'balance_transactions public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM balance_transactions WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'quota_logs public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM quota_logs WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'balance_snapshots public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM balance_snapshots WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'no import batches', CASE WHEN
    NOT EXISTS (SELECT 1 FROM annual_import_batches) THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'no new transaction period', CASE WHEN
    NOT EXISTS (SELECT 1 FROM balance_transactions WHERE period IS NOT NULL) THEN 1 ELSE 0 END;
CREATE TEMP TABLE _mk_down_before_leave_balances AS SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances;
CREATE TEMP TABLE _mk_down_before_quota_rules AS SELECT month_type,category,days,updated_at FROM quota_rules;
CREATE TEMP TABLE _mk_down_before_balance_transactions AS SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM balance_transactions;
CREATE TEMP TABLE _mk_down_before_quota_logs AS SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM quota_logs;
CREATE TEMP TABLE _mk_down_before_balance_snapshots AS SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM balance_snapshots;
CREATE TEMP TABLE _mk_down_before_sequence AS SELECT name,seq FROM sqlite_sequence
WHERE name IN ('balance_transactions','quota_logs','balance_snapshots');
CREATE TABLE leave_balances_old_new (
    userid TEXT, name TEXT, balance REAL DEFAULT 0, period TEXT,
    month_type TEXT, updated_at TEXT, created_at TEXT,
    PRIMARY KEY (userid,period)
);
INSERT INTO leave_balances_old_new (userid,name,balance,period,month_type,updated_at,created_at)
SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances;
CREATE TABLE quota_rules_old_new (
    month_type TEXT, category TEXT, days INTEGER, updated_at TEXT,
    PRIMARY KEY (month_type,category)
);
INSERT OR IGNORE INTO quota_rules_old_new (month_type,category,days,updated_at)
SELECT month_type,category,days,updated_at FROM quota_rules;
INSERT INTO _mk_down_guard SELECT 'balance reverse copy', CASE WHEN
    (SELECT COUNT(*) FROM _mk_down_before_leave_balances)=(SELECT COUNT(*) FROM leave_balances_old_new)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_down_before_leave_balances EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances_old_new)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances_old_new EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_down_before_leave_balances)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'rules reverse copy', CASE WHEN
    (SELECT COUNT(*) FROM _mk_down_before_quota_rules)=(SELECT COUNT(*) FROM quota_rules_old_new)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM _mk_down_before_quota_rules EXCEPT SELECT month_type,category,days,updated_at FROM quota_rules_old_new)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM quota_rules_old_new EXCEPT SELECT month_type,category,days,updated_at FROM _mk_down_before_quota_rules)
    THEN 1 ELSE 0 END;

DROP TABLE leave_balances;
ALTER TABLE leave_balances_old_new RENAME TO leave_balances;
DROP TABLE quota_rules;
ALTER TABLE quota_rules_old_new RENAME TO quota_rules;
DROP INDEX idx_balance_transactions_kind_user_period_id;
DROP INDEX idx_quota_logs_kind_id;
DROP INDEX idx_balance_snapshots_kind_batch_id;
ALTER TABLE balance_transactions DROP COLUMN kind;
ALTER TABLE balance_transactions DROP COLUMN period;
ALTER TABLE quota_logs DROP COLUMN kind;
ALTER TABLE balance_snapshots DROP COLUMN kind;
-- Guard above proves empty; do NOT drop this table if any batch has ever been committed.
DROP TABLE annual_import_batches;

INSERT INTO _mk_down_guard SELECT 'leave_balances restored', CASE WHEN
    (SELECT COUNT(*) FROM _mk_down_before_leave_balances)=(SELECT COUNT(*) FROM leave_balances)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_down_before_leave_balances EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_down_before_leave_balances)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'quota_rules restored', CASE WHEN
    (SELECT COUNT(*) FROM _mk_down_before_quota_rules)=(SELECT COUNT(*) FROM quota_rules)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM _mk_down_before_quota_rules EXCEPT SELECT month_type,category,days,updated_at FROM quota_rules)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM quota_rules EXCEPT SELECT month_type,category,days,updated_at FROM _mk_down_before_quota_rules)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'balance_transactions restored', CASE WHEN
    (SELECT COUNT(*) FROM _mk_down_before_balance_transactions)=(SELECT COUNT(*) FROM balance_transactions)
    AND NOT EXISTS (SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM _mk_down_before_balance_transactions EXCEPT SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM balance_transactions)
    AND NOT EXISTS (SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM balance_transactions EXCEPT SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM _mk_down_before_balance_transactions)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'quota_logs restored', CASE WHEN
    (SELECT COUNT(*) FROM _mk_down_before_quota_logs)=(SELECT COUNT(*) FROM quota_logs)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM _mk_down_before_quota_logs EXCEPT SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM quota_logs)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM quota_logs EXCEPT SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM _mk_down_before_quota_logs)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'balance_snapshots restored', CASE WHEN
    (SELECT COUNT(*) FROM _mk_down_before_balance_snapshots)=(SELECT COUNT(*) FROM balance_snapshots)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM _mk_down_before_balance_snapshots EXCEPT SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM balance_snapshots)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM balance_snapshots EXCEPT SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM _mk_down_before_balance_snapshots)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'sequence unchanged', CASE WHEN
    NOT EXISTS (SELECT name,seq FROM _mk_down_before_sequence EXCEPT
        SELECT name,seq FROM sqlite_sequence WHERE name IN ('balance_transactions','quota_logs','balance_snapshots'))
    AND NOT EXISTS (SELECT name,seq FROM sqlite_sequence WHERE name IN ('balance_transactions','quota_logs','balance_snapshots')
        EXCEPT SELECT name,seq FROM _mk_down_before_sequence) THEN 1 ELSE 0 END;
INSERT INTO _mk_down_guard SELECT 'foreign keys', CASE WHEN
    NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check) THEN 1 ELSE 0 END;
-- Runner verifies original schema, untouched tables and integrity_check before allowing COMMIT.
COMMIT;
-- Runner restores original foreign_keys in finally, outside the transaction; never run on an already old schema.

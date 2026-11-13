-- LA multi-kind, phase 1 REVIEW DRAFT. NOT EXECUTED. No database path is embedded.
-- STOP ALL WRITERS, take a consistent backup and complete external schema preflight.
-- Requires current 5-table columns/PKs; no unhandled triggers, views, custom indexes or inbound FKs.
-- Runner: ONE fresh connection, execute statements individually; any error => ROLLBACK and nonzero exit.
-- A failed CHECK aborts only its statement. NEVER continue to COMMIT after any error.
-- Before COMMIT require exactly 18 guard rows, the fixed UP_PHASES names and ok=1 for every row.
-- Never use sqlite3.executescript. Save foreign_keys and restore its actual original value in finally.
PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;
CREATE TEMP TABLE _mk_guard (phase TEXT NOT NULL, ok INTEGER NOT NULL CHECK (ok = 1));
INSERT INTO _mk_guard VALUES ('balance keys', CASE WHEN
    NOT EXISTS (SELECT 1 FROM leave_balances WHERE userid IS NULL OR period IS NULL)
    AND NOT EXISTS (SELECT 1 FROM leave_balances GROUP BY userid,period HAVING COUNT(*) > 1)
    THEN 1 ELSE 0 END);
INSERT INTO _mk_guard VALUES ('rule keys', CASE WHEN
    NOT EXISTS (SELECT 1 FROM quota_rules GROUP BY month_type,category HAVING COUNT(*) > 1)
    THEN 1 ELSE 0 END);
CREATE TEMP TABLE _mk_before_leave_balances AS SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances;
CREATE TEMP TABLE _mk_before_quota_rules AS SELECT month_type,category,days,updated_at FROM quota_rules;
CREATE TEMP TABLE _mk_before_balance_transactions AS SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM balance_transactions;
CREATE TEMP TABLE _mk_before_quota_logs AS SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM quota_logs;
CREATE TEMP TABLE _mk_before_balance_snapshots AS SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM balance_snapshots;
CREATE TEMP TABLE _mk_before_sequence AS
SELECT name,seq FROM sqlite_sequence
WHERE name IN ('balance_transactions','quota_logs','balance_snapshots');

CREATE TABLE leave_balances_kind_new (
    userid TEXT NOT NULL,
    name TEXT,
    balance REAL DEFAULT 0,
    period TEXT NOT NULL,
    month_type TEXT,
    updated_at TEXT,
    created_at TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('public','annual')),
    PRIMARY KEY (userid,period,kind)
);
INSERT INTO leave_balances_kind_new
    (userid,name,balance,period,month_type,updated_at,created_at,kind)
SELECT userid,name,balance,period,month_type,updated_at,created_at,'public'
FROM leave_balances;

CREATE TABLE quota_rules_kind_new (
    month_type TEXT,
    category TEXT,
    days INTEGER,
    updated_at TEXT,
    kind TEXT NOT NULL DEFAULT 'public' CHECK (kind IN ('public','annual')),
    PRIMARY KEY (month_type,category,kind)
);
-- Copy ACTUAL rows. Never seed/update special values from source-code constants.
INSERT OR IGNORE INTO quota_rules_kind_new (month_type,category,days,updated_at,kind)
SELECT month_type,category,days,updated_at,'public' FROM quota_rules;
INSERT INTO _mk_guard SELECT 'balance copy before rename', CASE WHEN
    (SELECT COUNT(*) FROM _mk_before_leave_balances) = (SELECT COUNT(*) FROM leave_balances_kind_new)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_before_leave_balances EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances_kind_new)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances_kind_new EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_before_leave_balances)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'rules copy before rename', CASE WHEN
    (SELECT COUNT(*) FROM _mk_before_quota_rules) = (SELECT COUNT(*) FROM quota_rules_kind_new)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM _mk_before_quota_rules EXCEPT SELECT month_type,category,days,updated_at FROM quota_rules_kind_new)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM quota_rules_kind_new EXCEPT SELECT month_type,category,days,updated_at FROM _mk_before_quota_rules)
    THEN 1 ELSE 0 END;

-- Destructive DDL is inside this unexecuted draft only. Approved future runner executes it.
-- Safe rebuild order: create new, copy, verify, drop OLD, rename NEW (not rename-old-first).
DROP TABLE leave_balances;
ALTER TABLE leave_balances_kind_new RENAME TO leave_balances;
DROP TABLE quota_rules;
ALTER TABLE quota_rules_kind_new RENAME TO quota_rules;

ALTER TABLE balance_transactions ADD COLUMN kind TEXT NOT NULL DEFAULT 'public'
    CHECK (kind IN ('public','annual'));
ALTER TABLE balance_transactions ADD COLUMN period TEXT;
ALTER TABLE quota_logs ADD COLUMN kind TEXT NOT NULL DEFAULT 'public'
    CHECK (kind IN ('public','annual'));
ALTER TABLE balance_snapshots ADD COLUMN kind TEXT NOT NULL DEFAULT 'public'
    CHECK (kind IN ('public','annual'));

CREATE TABLE annual_import_batches (
    batch_id TEXT PRIMARY KEY NOT NULL,
    period TEXT NOT NULL,
    operator TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    affected_count INTEGER NOT NULL CHECK (affected_count >= 0)
);
CREATE INDEX idx_leave_balances_kind_period ON leave_balances(kind,period);
CREATE INDEX idx_balance_transactions_kind_user_period_id
    ON balance_transactions(kind,userid,period,id);
CREATE INDEX idx_quota_logs_kind_id ON quota_logs(kind,id);
CREATE INDEX idx_balance_snapshots_kind_batch_id
    ON balance_snapshots(kind,batch_id,id);
-- Existing transaction indexes remain in place (audit tables were ALTERed, not rebuilt).
-- Any extra schema objects require an amended, reviewed script; do not silently omit them.

INSERT INTO _mk_guard SELECT 'leave_balances preserved', CASE WHEN
    (SELECT COUNT(*) FROM _mk_before_leave_balances) = (SELECT COUNT(*) FROM leave_balances)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_before_leave_balances EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances)
    AND NOT EXISTS (SELECT userid,name,balance,period,month_type,updated_at,created_at FROM leave_balances EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM _mk_before_leave_balances)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'leave_balances public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM leave_balances WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'quota_rules preserved', CASE WHEN
    (SELECT COUNT(*) FROM _mk_before_quota_rules) = (SELECT COUNT(*) FROM quota_rules)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM _mk_before_quota_rules EXCEPT SELECT month_type,category,days,updated_at FROM quota_rules)
    AND NOT EXISTS (SELECT month_type,category,days,updated_at FROM quota_rules EXCEPT SELECT month_type,category,days,updated_at FROM _mk_before_quota_rules)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'quota_rules public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM quota_rules WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'balance_transactions preserved', CASE WHEN
    (SELECT COUNT(*) FROM _mk_before_balance_transactions) = (SELECT COUNT(*) FROM balance_transactions)
    AND NOT EXISTS (SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM _mk_before_balance_transactions EXCEPT SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM balance_transactions)
    AND NOT EXISTS (SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM balance_transactions EXCEPT SELECT id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at FROM _mk_before_balance_transactions)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'balance_transactions public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM balance_transactions WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'quota_logs preserved', CASE WHEN
    (SELECT COUNT(*) FROM _mk_before_quota_logs) = (SELECT COUNT(*) FROM quota_logs)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM _mk_before_quota_logs EXCEPT SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM quota_logs)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM quota_logs EXCEPT SELECT id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at FROM _mk_before_quota_logs)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'quota_logs public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM quota_logs WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'balance_snapshots preserved', CASE WHEN
    (SELECT COUNT(*) FROM _mk_before_balance_snapshots) = (SELECT COUNT(*) FROM balance_snapshots)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM _mk_before_balance_snapshots EXCEPT SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM balance_snapshots)
    AND NOT EXISTS (SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM balance_snapshots EXCEPT SELECT id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at FROM _mk_before_balance_snapshots)
    THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'balance_snapshots public only', CASE WHEN NOT EXISTS
    (SELECT 1 FROM balance_snapshots WHERE kind <> 'public' OR kind IS NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'historical transaction period stays NULL', CASE WHEN
    NOT EXISTS (SELECT 1 FROM balance_transactions WHERE period IS NOT NULL) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'no annual batches', CASE WHEN
    NOT EXISTS (SELECT 1 FROM annual_import_batches) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'sequence unchanged', CASE WHEN
    NOT EXISTS (SELECT name,seq FROM _mk_before_sequence EXCEPT
        SELECT name,seq FROM sqlite_sequence WHERE name IN ('balance_transactions','quota_logs','balance_snapshots'))
    AND NOT EXISTS (SELECT name,seq FROM sqlite_sequence WHERE name IN ('balance_transactions','quota_logs','balance_snapshots')
        EXCEPT SELECT name,seq FROM _mk_before_sequence) THEN 1 ELSE 0 END;
INSERT INTO _mk_guard SELECT 'foreign keys', CASE WHEN
    NOT EXISTS (SELECT 1 FROM pragma_foreign_key_check) THEN 1 ELSE 0 END;
-- Runner also verifies integrity_check, untouched-table baselines, PKs, indexes and schema contract.
-- COMMIT is permitted ONLY if every prior statement and external check succeeded.
COMMIT;
-- Runner restores original foreign_keys in finally, outside the transaction; TEMP baselines vanish on close.

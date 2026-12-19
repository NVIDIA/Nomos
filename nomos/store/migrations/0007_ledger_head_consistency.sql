-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
-- SPDX-License-Identifier: Apache-2.0

-- Repair only the materialized hash for an existing head sequence. Never
-- rewrite an entry or change how many entries the chain claims to contain.
-- The migration runner applies this as the schema owner in one transaction.
LOCK TABLE ledger_chains IN ACCESS EXCLUSIVE MODE;
ALTER TABLE ledger_chains DISABLE TRIGGER ledger_chains_head_monotonic;
UPDATE ledger_chains AS chain
   SET current_head_hash = entry.entry_hash
  FROM ledger_entries AS entry
 WHERE entry.chain_id = chain.chain_id
   AND entry.sequence = chain.current_head_sequence
   AND chain.current_head_hash IS DISTINCT FROM entry.entry_hash;
ALTER TABLE ledger_chains ENABLE TRIGGER ledger_chains_head_monotonic;

CREATE FUNCTION ledger_entries_require_committed_head() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    head_sequence bigint;
BEGIN
    SELECT current_head_sequence INTO head_sequence
      FROM ledger_chains WHERE chain_id = NEW.chain_id;
    IF head_sequence IS NULL OR head_sequence < NEW.sequence THEN
        RAISE EXCEPTION 'ledger_entries insert must advance the chain head before commit (%)',
            NEW.chain_id USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;

-- Bind relation lookups to the schema holding the ledger. The migration
-- runner's path determines that schema once; ordinary callers' paths do not.
DO $$
DECLARE
    ledger_schema name;
    guard name;
BEGIN
    SELECT n.nspname INTO STRICT ledger_schema
      FROM pg_catalog.pg_class c
      JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
     WHERE c.oid = 'ledger_chains'::regclass;
    FOREACH guard IN ARRAY ARRAY[
        'ledger_entries_next_only',
        'ledger_chains_head_monotonic',
        'ledger_entries_require_committed_head'
    ] LOOP
        EXECUTE pg_catalog.format(
            'ALTER FUNCTION %I.%I() SET search_path TO pg_catalog, %I, pg_temp',
            ledger_schema, guard, ledger_schema
        );
    END LOOP;
END;
$$;

CREATE CONSTRAINT TRIGGER ledger_entries_require_committed_head
    AFTER INSERT ON ledger_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_entries_require_committed_head();

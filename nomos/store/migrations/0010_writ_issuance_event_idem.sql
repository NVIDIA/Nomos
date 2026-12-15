-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
-- SPDX-License-Identifier: Apache-2.0
-- migrate: no-transaction

-- A retry after a lost COMMIT reply must not append the same mint observation.
-- Events written before this migration have no event ID and remain unchanged.
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ledger_entries_writ_event_idem_idx
    ON ledger_entries (chain_id, (payload_json ->> 'event_id'))
    WHERE entry_type = 'writ_issuance_recorded';

-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
-- SPDX-License-Identifier: Apache-2.0

-- A Council-generated decision ID is issued once. A successful claim removes
-- its request and records the host approval ID in the same transaction.
CREATE TABLE host_approval_requests (
    decision_id TEXT PRIMARY KEY,
    binding TEXT NOT NULL CHECK (binding ~ '^[0-9a-f]{64}$'),
    expires_at TIMESTAMPTZ NOT NULL CHECK (isfinite(expires_at))
);

CREATE INDEX host_approval_requests_expiry_idx
    ON host_approval_requests (expires_at, decision_id);

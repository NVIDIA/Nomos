-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
-- SPDX-License-Identifier: Apache-2.0

-- Claims deliberately have no expiry: a fresh assertion must not reuse an old
-- approval ID after a process restart or on another Council replica.
CREATE TABLE host_approval_claims (
    approval_key TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL,
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

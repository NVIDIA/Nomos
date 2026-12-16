# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test transcript discovery and preserve direct selection ordering."""

from nemo_relay_nomos import llm_request as lr


def test_recent_evidence_uses_last_mention_and_caps_distinct_ids():
    ids = [f"ev_{i:032x}" for i in range(lr.MAX_CITATIONS + 5)]
    messages = [{"content": ids}, {"content": [ids[0], ids[-1], ids[1]]}]
    assert lr.recent_evidence_ids(messages) == [ids[1], ids[-1], ids[0], *ids[-2:-19:-1]]
    assert lr.visible_evidence_ids(messages) == ids
    assert lr.recent_evidence_ids([]) == []

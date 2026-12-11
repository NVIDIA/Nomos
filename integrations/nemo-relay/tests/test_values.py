# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from nemo_relay_nomos.values import ExcludedToolOffer, checked_excluded_offers


def test_exact_offer_name_limit_counts_utf8_bytes():
    maximum = ExcludedToolOffer("openai_responses", "é" * 128, "01" * 32)
    assert checked_excluded_offers([maximum]) == (maximum,)

    too_long = ExcludedToolOffer("openai_responses", maximum.name + "a", maximum.definition_sha256)
    with pytest.raises(ValueError, match="invalid excluded offers"):
        checked_excluded_offers([too_long])


def test_distinct_offers_cannot_share_a_name_across_digests():
    first = ExcludedToolOffer("openai_responses", "edit", "ab" * 32)
    second = ExcludedToolOffer("openai_responses", "edit", "cd" * 32)
    with pytest.raises(ValueError, match="invalid excluded offers"):
        checked_excluded_offers([first, second])

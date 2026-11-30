# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from nomos.level_1.policy.shell import extract_shell_command_words


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n", ";\n"])
def test_parser_preserves_each_line_boundary(separator):
    command = f"/bin/echo first{separator}/bin/printf second"
    assert extract_shell_command_words(command) == ["/bin/echo", "/bin/printf"]

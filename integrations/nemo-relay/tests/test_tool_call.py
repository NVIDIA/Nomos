# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from nemo_relay_nomos.tool_call import StructuredToolCall


def test_council_runtime_facts_are_separate_from_held_business_arguments():
    arguments = {"path": "/host/sample.txt"}
    runtime = {"runtime": {"working_directory": "/host"}}
    call = StructuredToolCall.build("read_file", arguments, "subject")
    operation = call.operation.copy()

    request = call.authorization(runtime)
    assert request["runtime_context"] == runtime
    assert request["arguments"] == arguments
    assert "runtime_context" not in call.authorization()

    request["runtime_context"]["runtime"]["working_directory"] = "/other"
    request["arguments"]["path"] = "/other/sample.txt"
    assert call.authorization(runtime)["runtime_context"] == {"runtime": {"working_directory": "/host"}}
    assert call.authorization()["arguments"] == arguments
    assert call.operation == operation

<!-- SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# LangChain tool results with Relay 0.11.2

Relay’s `NemoRelayMiddleware()` routes the agent’s model and tool calls through direct mode. Hermes and
LangChain use the same Nomos configuration. The worker recognizes Relay’s versioned tool-result envelope
from an approved local callback. When Nomos returns before the tool runs, Relay supplies no result
codec identifier. The receipt carries both the ordinary JSON fields and a correlated message projection
so either host can consume the decision. [Relay 0.11.2 LangChain setup](https://docs.nvidia.com/nemo/relay/v0.11.2/supported-integrations/langchain)

On approval, a guarded local
tool retains its LangGraph updates and message artifacts. On denial the
graph receives a correlated error `ToolMessage`. The model can read the
Nomos decision and execution status in its JSON content.

## Preserving the provider's error flag

Relay 0.11.2 reconstructs tool messages when encoding the next model
request. Its stock LangChain encoder drops the original message status
during that step. For example, ChatAnthropic can send a denial with
`is_error: false` even though the graph received an error message and
the text correctly says `denied`. Applications that use the provider's
error flag can apply the [pinned SDK patch](../patches/relay-0.11.2-langchain-tool-status.patch)
when building the **LangChain application's Python environment**.
It carries the status of the matching original message into the next request.

From `integrations/nemo-relay`, using the Python interpreter for that environment:

```sh
patch_file="$PWD/patches/relay-0.11.2-langchain-tool-status.patch"
site=$(python -c 'import importlib.metadata as m; assert m.version("nemo-relay") == "0.11.2"; print(m.distribution("nemo-relay").locate_file(""))')
patch -d "$site" -p1 < "$patch_file"
```

The tested `nemo_relay/integrations/langchain/_serialization.py` has SHA-256
`f40d5bc9f8107d2fed80a0797146a13c18c3d83b414c0679a88449953a7ee923`
before the patch and
`596aef1acf12e3e05adc65d4def87e04cd47eda804616b7afc9f8f8b2d44407b`
afterwards. Verify with a guarded approval and denial through the application:
the next Anthropic request should carry the same tool-call ID and set
`is_error` on the denial. The approved call should retain its original
filesystem effect and the denied call should leave the file absent.

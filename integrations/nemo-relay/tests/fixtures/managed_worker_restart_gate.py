# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Start the real managed worker, holding replacement startup until the test releases it."""

import asyncio
import os
from pathlib import Path

from nemo_relay_nomos.worker import main as run_worker


async def main() -> None:
    state = Path(os.environ["NOMOS_TEST_RESTART_STATE"])
    try:
        with state.open("x") as first:
            first.write(str(os.getpid()))
    except FileExistsError:
        state.with_suffix(".waiting").touch()
        async with asyncio.timeout(30):
            while not state.with_suffix(".release").exists():
                await asyncio.sleep(0.05)
    await run_worker()

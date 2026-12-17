# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Prove the host process watching the original record paths still owns this case."""

import contextlib
import fcntl
import os
import threading


@contextlib.contextmanager
def hold_host_watch(inputs):
    # Python opens this new descriptor non-inheritable. Killing the launcher releases
    # the exclusive lock even if its Docker clients and both containers survive.
    with (inputs / "host-watch.lock").open("xb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _owner_present(path, observed, original):
    try:
        if not os.path.samestat(original, path.stat(follow_symlinks=False)):
            return False
        try:
            fcntl.flock(observed, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True  # The host still holds the exclusive lock.
        fcntl.flock(observed, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


@contextlib.contextmanager
def observe_host_watch(inputs):
    path = inputs / "host-watch.lock"
    with path.open("rb") as observed:
        original = os.fstat(observed.fileno())
        lock = threading.Lock()
        present = True

        def alive():
            nonlocal present
            with lock:
                if present:
                    present = _owner_present(path, observed, original)
                return present

        if not alive():
            raise RuntimeError("host admission watcher is unavailable")
        yield alive

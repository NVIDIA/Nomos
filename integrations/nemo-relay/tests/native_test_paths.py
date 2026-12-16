# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Short private directories for tests of protected manifests and Unix sockets."""

import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path


def _trusted_base(base: Path) -> bool:
    if not base.is_absolute() or ".." in base.parts:
        return False
    for directory in (*reversed(base.parents), base):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
            return False
    # The adapters allow 90 bytes for the runtime directory, plus 10 for a socket name.
    return len(os.fsencode(base)) + len("/nr-XXXXXXXX/work dir/r") <= 90


@contextmanager
def native_test_directory():
    override = os.environ.get("NOMOS_NATIVE_TEST_ROOT")
    if override is not None:
        candidates = [Path(override)]
    else:
        candidates = [Path(value) for value in (os.environ.get("XDG_RUNTIME_DIR"), Path.home()) if value]
    for base in candidates:
        if not _trusted_base(base):
            continue
        try:
            if override is not None:
                base.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not _trusted_base(base):
                    continue
            temporary = tempfile.TemporaryDirectory(prefix="nr-", dir=base)
        except OSError:
            continue
        with temporary as directory:
            yield Path(directory)
        return
    raise RuntimeError(
        "Set NOMOS_NATIVE_TEST_ROOT to a short writable absolute directory with trusted, "
        "non-group-writable ancestors for native Unix socket tests."
    )

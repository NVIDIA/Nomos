# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
ARG RUNTIME_ARTIFACTS=downloads
FROM python:3.12-slim-bookworm AS base

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1 \
    TMPDIR=/build-scratch TMP=/build-scratch TEMP=/build-scratch
RUN mkdir -p /build-scratch /opt/claude /kit /wheels && test "$(uname -m)" = x86_64

FROM base AS downloads
# Linux x64 checksum from Anthropic's versioned Claude Code 2.1.318 release manifest.
RUN python - <<'FETCH_CLAUDE'
import hashlib
from pathlib import Path
from shutil import copyfileobj
from urllib.request import urlopen

path = Path("/opt/claude/claude")
url = "https://downloads.claude.ai/claude-code-releases/2.1.318/linux-x64/claude"
with urlopen(url, timeout=180) as source, path.open("wb") as output:
    copyfileobj(source, output)
with path.open("rb") as binary:
    digest = hashlib.file_digest(binary, "sha256").hexdigest()
if digest != "708c77b204db30086ff6f1ed34577bda03e1be74ced80557cbf7b54249ebf0bd":
    raise SystemExit("Unexpected Claude Code executable checksum")
path.chmod(0o755)
FETCH_CLAUDE
COPY runtime-requirements.txt /opt/runtime-requirements.txt
RUN python -m pip download --only-binary=:all: --require-hashes -r /opt/runtime-requirements.txt --dest /wheels

# Air-gapped builds can reuse the exact executable and hash-locked wheels from a local image.
FROM ${RUNTIME_ARTIFACTS} AS artifacts
FROM base AS runtime
COPY --from=artifacts /opt/claude/claude /opt/claude/claude
COPY --from=artifacts /wheels /wheels
COPY runtime-requirements.txt /opt/runtime-requirements.txt
RUN echo '708c77b204db30086ff6f1ed34577bda03e1be74ced80557cbf7b54249ebf0bd  /opt/claude/claude' | sha256sum -c - \
    && /opt/claude/claude --version | grep -Fx '2.1.318 (Claude Code)' \
    && python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-index --find-links=/wheels --require-hashes -r /opt/runtime-requirements.txt

COPY plugin /kit/plugin
COPY runtime /kit/runtime
RUN cp -R /kit/plugin /build-scratch/plugin \
    && /opt/venv/bin/python -m pip install --no-build-isolation --no-deps /build-scratch/plugin \
    && /opt/venv/bin/nemo-relay --version | grep -Fx 'nemo-relay 0.11.2' \
    && /opt/venv/bin/python /kit/runtime/check_adapter.py \
    && chmod -R a+rX /kit
ENV HOME=/scratch TMPDIR=/scratch TMP=/scratch TEMP=/scratch PYTHONUNBUFFERED=1 \
    PIP_NO_INDEX=1 PIP_FIND_LINKS=/wheels NEMO_RELAY_PYTHON=/usr/local/bin/python \
    PATH=/opt/venv/bin:/opt/claude:$PATH
USER 1000:1000
WORKDIR /scratch
ENTRYPOINT ["/opt/venv/bin/python"]

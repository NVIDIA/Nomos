#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
umask 077
: "${RUN_DIR:?}" "${NOMOS_REPO:?}"
h=$(cd -- "$(dirname -- "$0")" && pwd -P)
b=$(mktemp -d "$RUN_DIR/tmp/image-XXXXXXXX")
export TMPDIR="$RUN_DIR/tmp" TMP="$RUN_DIR/tmp" TEMP="$RUN_DIR/tmp"
plugin="$NOMOS_REPO/integrations/nemo-relay"
mkdir "$b/plugin" "$b/runtime"
cp -a "$plugin"/{pyproject.toml,relay-plugin.toml,MANIFEST.in,LICENSE,NOTICE,README.md,nemo_relay_nomos} "$b/plugin/"
cp "$h/Dockerfile" "$h/runtime-requirements.txt" "$h/claude.sha256" "$b/"
cp "$h"/{native_session,stock_client,bridge,supervisor,provider,provider_metadata,first_offer,guard_scope,host_watch,check_adapter}.py "$b/runtime/"
# Keep context private on host while allowing the unprivileged runtime to read image files.
chmod -R a+rX "$b/plugin" "$b/runtime"
docker build --build-arg "RUNTIME_ARTIFACTS=${RUNTIME_ARTIFACTS:-downloads}" --platform linux/amd64 --iidfile "$b/image.id" "$b"
cp "$b/image.id" "$RUN_DIR/private/launcher-image.id"

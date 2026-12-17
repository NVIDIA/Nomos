# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Sourced by the bundled Redis and Sentinel entrypoints.
monitor_reader_rule() {
  : "${MONITOR_REDIS_PASSWORD:?Set a dedicated Monitor Redis password}"
  if [ "$MONITOR_REDIS_PASSWORD" = "${REDIS_PASSWORD:-}" ]; then
    echo "Monitor Redis password must differ from the Redis default-user password" >&2
    return 1
  fi
  digest="$(printf '%s' "$MONITOR_REDIS_PASSWORD" | sha256sum)"
  digest="${digest%% *}"
  case "$1" in
    stream)
      case "${MONITOR_STATS_STREAM:-}" in
        ''|*[!a-zA-Z0-9:._/-]*)
          # This optional reader must not make the Council's Redis unavailable.
          # Emit no ACL grant so Monitor fails closed.
          echo "Monitor telemetry disabled: MONITOR_STATS_STREAM must be a nonempty literal using A-Z, a-z, 0-9, :, ., _, / or -" >&2
          return 0
          ;;
      esac
      printf 'user nomos-monitor reset on #%s %%R~%s %%R~%s:preauth +xrevrange +ping\n' \
        "$digest" "$MONITOR_STATS_STREAM" "$MONITOR_STATS_STREAM"
      ;;
    sentinel)
      # redis-py discovers the primary with SENTINEL MASTERS.
      printf 'user nomos-monitor reset on #%s +sentinel|masters +ping\n' "$digest"
      ;;
    *) return 1 ;;
  esac
}

refresh_monitor_sentinel_rule() {
  # Sentinel can rewrite this file to persist failover state. Replace only
  # the managed ACL user on restart so password rotation preserves that state.
  rule="$(monitor_reader_rule sentinel)" || return 1
  next="$(mktemp "$1.XXXXXX")" || return 1
  awk '!($1 == "user" && $2 == "nomos-monitor")' "$1" > "$next" &&
    printf '%s\n' "$rule" >> "$next" &&
    mv "$next" "$1"
}

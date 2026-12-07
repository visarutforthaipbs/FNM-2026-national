# shellcheck shell=bash
# Shared DBD stop rule for this machine — sourced, not executed.
#
# Owner decision 2026-11-25: the first 403 / 429 / challenge page from
# datawarehouse.dbd.go.th stops ALL DBD traffic from here for 6 hours. No retry,
# no second route. dbd_client.py writes the marker at the moment of the refusal
# and refuses to send while it is fresh; these helpers let the shell side (the
# weekly run, the stall check, systemd restarts) honour the same marker without
# starting Python at all.
#
# A refused stage exits DBD_WAF_EXIT. dbd-collect.service lists it under
# RestartPreventExitStatus, so systemd does not retry into the block — the
# 5-minute restart loop is what turned one refusal into 24 on 2026-11-29 and
# again on 2026-12-06.
#
# The marker's mtime is the refusal time; its text says what was refused.
# To lift a cooldown early, delete the file (and say why in HANDOFF.md).

DBD_WAF_EXIT=75
export DBD_COOLDOWN_FILE=${DBD_COOLDOWN_FILE:-/home/visarut298/app/state/dbd-waf-cooldown}
export DBD_COOLDOWN_SECONDS=${DBD_COOLDOWN_SECONDS:-21600}

dbd_cooldown_active() {
    local started
    [ -f "$DBD_COOLDOWN_FILE" ] || return 1
    started=$(stat -c %Y "$DBD_COOLDOWN_FILE" 2>/dev/null) || return 1
    [ $(( $(date +%s) - started )) -lt "$DBD_COOLDOWN_SECONDS" ]
}

dbd_cooldown_until() {
    date -d "@$(( $(stat -c %Y "$DBD_COOLDOWN_FILE") + DBD_COOLDOWN_SECONDS ))" -Is
}

# Fallback only: dbd_client.py normally writes the marker itself, with the reason.
dbd_cooldown_start() {
    mkdir -p "$(dirname "$DBD_COOLDOWN_FILE")"
    [ -f "$DBD_COOLDOWN_FILE" ] && dbd_cooldown_active && return 0
    printf '%s %s\n' "$(date -Is)" "${1:-refused (stage exited $DBD_WAF_EXIT)}" > "$DBD_COOLDOWN_FILE"
}

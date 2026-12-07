#!/bin/bash
# End-to-end check of the DBD stop rule through the real shell scripts, with a
# stub python standing in for every stage. No DBD request, no database write.
#
#   bash test_dbd_stop_rule.sh /path/to/collector
#
# Scenarios:
#   A  stage 3 refused (exit 75)  -> run stops at once, exit 75, marker written,
#                                     stage 4/report/audit never run
#   B  next start inside cooldown  -> exit 0, no stage runs (not even stage 0)
#   C  stall-check inside cooldown -> exits 0, never restarts the unit
#   D  marker older than 6 h       -> full run, every stage, exit 0
#   E  ordinary failure (exit 1)   -> exit 1 (systemd still retries), no marker
set -u
SRC=$(cd "${1:?collector dir}" && pwd)
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/repo/server/collector" "$T/bin" "$T/state"
cp "$SRC"/dbd_run_all.sh "$SRC"/dbd_cooldown.sh "$SRC"/dbd_stall_check.sh "$T/repo/server/collector/"
touch "$T/repo/server/collector/operators.tsv"
CALLS="$T/calls"

# psql stub: 50,000 operator rows so stage 0's floor guard passes.
cat > "$T/bin/psql" <<'EOF'
#!/bin/bash
seq 1 50000 | sed 's/^/op\t/; s/$/\t1/'
EOF
# systemctl stub: records any restart the stall check would issue.
cat > "$T/bin/systemctl" <<EOF
#!/bin/bash
echo "systemctl \$*" >> "$CALLS"
EOF
# python stub: logs each stage; FAIL_STAGE/FAIL_RC choose who fails and how.
cat > "$T/bin/py" <<EOF
#!/bin/bash
echo "\$*" >> "$CALLS"
if [ "\$1" = "\${FAIL_STAGE:-none}" ]; then exit "\${FAIL_RC:-1}"; fi
exit 0
EOF
chmod +x "$T"/bin/*

export PATH="$T/bin:$PATH" DBD_REPO_ROOT="$T/repo" DBD_PYTHON="$T/bin/py" \
       DATABASE_URL=postgres://stub DBD_ARCHIVE_ROOT="$T/archive" \
       DBD_COOLDOWN_FILE="$T/state/dbd-waf-cooldown"
RUN="$T/repo/server/collector/dbd_run_all.sh"
pass=0; fail=0
check() { if eval "$2"; then echo "  PASS  $1"; pass=$((pass+1)); else echo "  FAIL  $1"; fail=$((fail+1)); fi; }

echo "A: stage 3 refused"
: > "$CALLS"; FAIL_STAGE=dbd_detail.py FAIL_RC=75 bash "$RUN" > "$T/out" 2>&1; rc=$?
check "exit is 75 (RestartPreventExitStatus)"   '[ $rc -eq 75 ]'
check "marker written"                           '[ -s "$DBD_COOLDOWN_FILE" ]'
check "WAF STOP line logged"                     'grep -q "WAF STOP: dbd_detail.py" "$T/out"'
check "stage 1 ran once with 1 worker @0.5/s"    '[ "$(grep -c "^dbd_resolve.py --input operators.tsv --rate 0.5 --workers 1$" "$CALLS")" -eq 1 ]'
check "dbd_detail ran exactly once"              '[ "$(grep -c "^dbd_detail.py" "$CALLS")" -eq 1 ]'
check "nothing ran after the refusal"            '[ "$(tail -1 "$CALLS")" = "dbd_detail.py --rate 0.5" ]'

echo "B: restart inside the cooldown"
: > "$CALLS"; bash "$RUN" > "$T/out" 2>&1; rc=$?
check "exit is 0 (no failure, no restart)"       '[ $rc -eq 0 ]'
check "no stage ran at all"                      '[ ! -s "$CALLS" ]'
check "COOLDOWN line names the expiry"           'grep -q "No DBD traffic until" "$T/out"'

echo "C: stall check inside the cooldown"
: > "$CALLS"; bash "$T/repo/server/collector/dbd_stall_check.sh" > "$T/out" 2>&1; rc=$?
check "stall check exits 0"                      '[ $rc -eq 0 ]'
check "stall check never touches systemctl"      '[ ! -s "$CALLS" ]'

echo "D: cooldown expired (marker 6 h 1 min old)"
touch -d "-361 minutes" "$DBD_COOLDOWN_FILE"
: > "$CALLS"; bash "$RUN" > "$T/out" 2>&1; rc=$?
check "exit is 0"                                '[ $rc -eq 0 ]'
check "all 6 python steps ran"                   '[ "$(wc -l < "$CALLS")" -eq 6 ]'
check "audit ran last"                           '[ "$(tail -1 "$CALLS")" = "dbd_audit.py --strict" ]'

echo "E: ordinary failure is not a refusal"
rm -f "$DBD_COOLDOWN_FILE"
: > "$CALLS"; FAIL_STAGE=dbd_detail.py FAIL_RC=1 bash "$RUN" > "$T/out" 2>&1; rc=$?
check "exit is 1 (systemd may retry)"            '[ $rc -eq 1 ]'
check "no marker written"                        '[ ! -e "$DBD_COOLDOWN_FILE" ]'

echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]

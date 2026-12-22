#!/bin/bash
# Refresh the subtitle index and push it to the VPS.
# Usage: nightly_sync.sh            (reads sync/sync.env)
# Safe to run while another build is in progress: it then skips the refresh and pushes what exists.
set -u
ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
source "$ROOT/sync/sync.env"          # SUBSYNC_DEST=user@host:/path/subs.db
LOG="$ROOT/sync.log"; DB="$ROOT/subs.db"; SNAP="$ROOT/.snap.db"
SSH="ssh -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=accept-new"
log(){ echo "$(date '+%F %T') $*" >> "$LOG"; }

exec 9>"$ROOT/.sync.lock"
flock -n 9 || { log "another sync is running, exiting"; exit 0; }

log "=== sync start"
if pgrep -f "build_index.py" >/dev/null; then
  log "a build is already running; skipping refresh"
else
  python3 "$ROOT/indexer/build_index.py" --embedded >> "$LOG" 2>&1 || log "WARN build exited $?"
fi

rm -f "$SNAP"
sqlite3 "$DB" ".backup '$SNAP'" || { log "ERROR snapshot failed"; exit 1; }
local_cues=$(sqlite3 "$SNAP" "select count(*) from cues")
[ "$(sqlite3 "$SNAP" 'pragma quick_check')" = "ok" ] && [ "$local_cues" -gt 1000000 ] \
  || { log "ERROR snapshot looks wrong (cues=$local_cues), not pushing"; rm -f "$SNAP"; exit 1; }

# rsync writes a temp file and renames it, so the VPS never sees a partial database
if rsync -z --timeout=120 -e "$SSH" "$SNAP" "$SUBSYNC_DEST" >> "$LOG" 2>&1; then
  host="${SUBSYNC_DEST%%:*}"; path="${SUBSYNC_DEST#*:}"
  remote_cues=$($SSH "$host" "sqlite3 'file:$path?mode=ro' 'select count(*) from cues'" 2>>"$LOG")
  if [ "$remote_cues" = "$local_cues" ]; then log "pushed OK: $local_cues cues, $(sqlite3 "$SNAP" "select count(*) from movies where cue_count>0") movies"
  else log "ERROR remote has '$remote_cues' cues, expected $local_cues"; rm -f "$SNAP"; exit 1; fi
else
  log "ERROR rsync failed"; rm -f "$SNAP"; exit 1
fi
rm -f "$SNAP"
log "=== sync end"

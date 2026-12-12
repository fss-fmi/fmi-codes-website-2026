#!/bin/sh
# The sentinel container's preStop. While redis-prestop.sh hands this pod's master role over
# through this sentinel, it keeps the sentinel running, and after the switch long enough for the
# other sentinels to hear of it. Without that they would see the old master stop and fail it
# over a second time. Both hooks start together when the pod stops; when only this container is
# being restarted, redis-prestop.sh never starts and this returns after a few seconds.
set -u
. /scripts/lib.sh

started=$(date +%s)
# redis-prestop.sh's wait plus its last pass, so a handed-over it writes at the very end is read.
deadline=$((started + HANDOVER_WAIT_S + 2 * LOCAL_TIMEOUT_S + 1))
missed=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  case "$(cat "$HANDOVER_STATE" 2>/dev/null)" in
    handed-over)
      sleep "$HELLO_WAIT_S"
      exit 0
      ;;
    done) exit 0 ;;
    started) ;;
    *) [ "$(date +%s)" -lt $((started + 2 * LOCAL_TIMEOUT_S)) ] || exit 0 ;;
  esac
  # Two missed pings in a row: the redis container stopped, not a slow answer. redis-prestop.sh
  # may have said how the handover went after the read above, just before Redis stopped.
  if [ "$(timeout "$LOCAL_TIMEOUT_S" redis-cli ping 2>/dev/null)" = PONG ]; then
    missed=0
  else
    missed=$((missed + 1))
    if [ "$missed" -ge 2 ]; then
      [ "$(cat "$HANDOVER_STATE" 2>/dev/null)" = handed-over ] && sleep "$HELLO_WAIT_S"
      exit 0
    fi
  fi
  sleep 1
done
exit 0

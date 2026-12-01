#!/bin/bash

# Makes sure the given NIC advertises 5000baseT/Full, and additionally checks the speed the link
# actually negotiated: a NIC can happily advertise 5G while the link partner only comes up at 1G
# (the old version of this script exited 0 in exactly that case because it only looked at the
# advertised modes, so a silently degraded link was never noticed). If the negotiated speed is
# below 5G we renegotiate - rate limited, because ethtool -r drops the link for a few seconds and
# thereby interrupts an ongoing capture, so it must never loop every timer tick.

NIC="$1"  # Change if needed
FIVE_GBIT_MASK_HEX="0x1000000000000"
MODE="5000baseT/Full"
LASTRUN_DIR="/run/visss-5gbit"  # not /run/visss: that one belongs to the health check (user visss)
LASTRUN_FILE="$LASTRUN_DIR/check_5gbit_$NIC.last"
RATELIMIT_SECONDS=600  # renegotiate at most once every 10 minutes

echo "$(date): running for $NIC"

# Check if NIC exists
if ! ip link show "$NIC" &>/dev/null; then
  echo "$(date): $NIC not found."
  exit 1
fi

ADVERTISED=$(ethtool "$NIC" | grep -A 20 "Advertised link modes:")

# Check if 5Gbit is already advertised
if echo "$ADVERTISED" | grep -q "$MODE"; then
  echo "$(date): $NIC already advertises $MODE."
else
  # Check if supported
  SUPPORTED=$(ethtool "$NIC" | grep -A 20 "Supported link modes:")
  if ! echo "$SUPPORTED" | grep -q "$MODE"; then
    echo "$(date): $NIC does not support $MODE."
    exit 1
  fi

  # Attempt to set 5Gbit
  echo ethtool -s "$NIC" advertise "$FIVE_GBIT_MASK_HEX"
  ethtool -s "$NIC" advertise "$FIVE_GBIT_MASK_HEX"
  if [ $? -eq 0 ]; then
    echo "$(date): Set $NIC to advertise $MODE."
  else
    echo "$(date): Failed to set $MODE on $NIC."
  fi
fi

# Check the speed the link actually negotiated (/sys speed is in Mb/s; unreadable or -1 when the
# link is down)
OPERSTATE=$(cat "/sys/class/net/$NIC/operstate" 2>/dev/null)
SPEED=$(cat "/sys/class/net/$NIC/speed" 2>/dev/null)

if [ "$OPERSTATE" != "up" ]; then
  echo "$(date): $NIC link is down (operstate ${OPERSTATE:-unknown})."
  exit 1
fi

if ! [[ "$SPEED" =~ ^[0-9]+$ ]]; then
  echo "$(date): $NIC link is up but its speed is unreadable (${SPEED:-no value})."
  exit 1
fi

if [ "$SPEED" -ge 5000 ]; then
  echo "$(date): $NIC link at ${SPEED} Mb/s"
  exit 0
fi

echo "$(date): $NIC link is at ${SPEED} Mb/s, expected 5000"

# Renegotiate, but at most once per RATELIMIT_SECONDS: ethtool -r bounces the link, which
# interrupts capture, so this must never fire on every one-minute timer run while the link is
# stuck low.
mkdir -p "$LASTRUN_DIR"
NOW=$(date +%s)
LAST=0
if [ -f "$LASTRUN_FILE" ]; then
  LAST=$(cat "$LASTRUN_FILE" 2>/dev/null)
  [[ "$LAST" =~ ^[0-9]+$ ]] || LAST=0
fi
if [ $((NOW - LAST)) -lt $RATELIMIT_SECONDS ]; then
  echo "$(date): $NIC renegotiation rate limited, last attempt $((NOW - LAST)) s ago."
  exit 2
fi
echo "$NOW" >"$LASTRUN_FILE"
echo "$(date): $NIC link is at ${SPEED} Mb/s, expected 5000, renegotiating"
ethtool -r "$NIC"
exit 2

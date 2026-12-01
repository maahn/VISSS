#!/bin/bash

# Makes sure the given NIC advertises 1000/2500/5000baseT Full. 5G is the operating
# rate; 2.5G and 1G are fallbacks so that a power- or PHY-marginal camera can still
# train a link instead of failing to link at all (a 5000-only advertise made a
# degraded camera look completely dead - Nov 30, follower).
#
# The script also reports the speed the link actually negotiated: a NIC can happily
# advertise 5G while the link partner only comes up lower. It NEVER bounces the link
# itself (ethtool -r drops the link for seconds, and a NIC bounce has preceded a
# camera no-carrier state - Nov 30 12:03), it only reports. Watchdogs act on the
# exit code: 0 = link at 5G, 2 = link up but degraded, 1 = link down / config error.

NIC="$1"  # Change if needed

# TEST OVERRIDE (Dec 1): if this file exists, its single-line hex mask is advertised
# instead of the normal one — used to force lower speeds while a camera is failing
# to sustain 5G (0x800000000020 = 1000+2500, 5G excluded). Delete the file to
# return to normal operation.
OVERRIDE_FILE="/home/visss/VISSS/scripts/advertise_override.txt"

# ethtool(8) advertise bits: 1000baseT/Full 0x20, 2500baseT/Full 0x800000000000,
# 5000baseT/Full 0x1000000000000
ADVERTISE_MASK_HEX="0x1800000000020"
MODE="5000baseT/Full"
FALLBACK_MODE="2500baseT/Full"
TEST_MODE=0

if [ -r "$OVERRIDE_FILE" ]; then
  OVR=$(tr -d '[:space:]' < "$OVERRIDE_FILE")
  case "$OVR" in
    0x[0-9a-fA-F]*) ADVERTISE_MASK_HEX="$OVR"; TEST_MODE=1 ;;
  esac
fi

echo "$(date): running for $NIC"

# Check if NIC exists
if ! ip link show "$NIC" &>/dev/null; then
  echo "$(date): $NIC not found."
  exit 1
fi

ADVERTISED=$(ethtool "$NIC" | grep -A 20 "Advertised link modes:")

if [ "$TEST_MODE" = 1 ]; then
  # Test mode: apply only if 5G is still advertised (identical settings are a
  # no-op, but avoid writing every timer tick regardless)
  if echo "$ADVERTISED" | grep -q "$MODE"; then
    echo ethtool -s "$NIC" advertise "$ADVERTISE_MASK_HEX"
    ethtool -s "$NIC" advertise "$ADVERTISE_MASK_HEX"
    echo "$(date): TEST MODE - $NIC forced to mask $ADVERTISE_MASK_HEX (5G excluded)"
  else
    echo "$(date): TEST MODE - $NIC test mask already in effect"
  fi
elif echo "$ADVERTISED" | grep -q "$MODE" && echo "$ADVERTISED" | grep -q "$FALLBACK_MODE"; then
  echo "$(date): $NIC already advertises $MODE (with 2500/1000 fallbacks)."
else
  # Check if supported
  SUPPORTED=$(ethtool "$NIC" | grep -A 20 "Supported link modes:")
  if ! echo "$SUPPORTED" | grep -q "$MODE"; then
    echo "$(date): $NIC does not support $MODE."
    exit 1
  fi

  # Attempt to set the full advertise set
  echo ethtool -s "$NIC" advertise "$ADVERTISE_MASK_HEX"
  ethtool -s "$NIC" advertise "$ADVERTISE_MASK_HEX"
  if [ $? -eq 0 ]; then
    echo "$(date): Set $NIC to advertise 1000/2500/5000 (mask $ADVERTISE_MASK_HEX)."
  else
    echo "$(date): Failed to set the advertise mask on $NIC."
  fi
fi

# Report the speed the link actually negotiated (/sys speed is in Mb/s; unreadable or
# -1 when the link is down)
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

if [ "$TEST_MODE" = 1 ]; then
  if [ "$SPEED" -ge 2500 ]; then
    echo "$(date): $NIC link at ${SPEED} Mb/s (test mode, 5G excluded)"
    exit 0
  fi
  echo "$(date): $NIC link is at ${SPEED} Mb/s in test mode (2500 target)"
  exit 2
fi

if [ "$SPEED" -ge 5000 ]; then
  echo "$(date): $NIC link at ${SPEED} Mb/s"
  exit 0
fi

echo "$(date): $NIC link is at ${SPEED} Mb/s, expected 5000 - degraded but left alone (renegotiating would bounce the link, which has preceded camera no-carrier states)"
exit 2

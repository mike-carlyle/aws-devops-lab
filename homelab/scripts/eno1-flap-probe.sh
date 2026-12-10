#!/usr/bin/env bash
# Overnight 1 Hz probe to work out WHAT drops first during the nightly eno1
# link-flap burst (see ~/eno1-link-fix/README.md). Started by cron at 01:45 UTC,
# exits at 06:30 UTC. One line per second:
#   time carrier carrier_changes node gw wan
# node = the TP-Link mesh node eno1 is cabled to (found by its LLDP MAC, since
# its DHCP address moves), gw = router, wan = 1.1.1.1. Each is ms or "-" (lost).
# Reading: node "-" BEFORE carrier 0 => the node itself is rebooting.
#          node answers while gw/wan "-" => wireless backhaul re-forming.
set -u
NODE_MAC=58:d9:d5:5e:40:e0
GW=192.168.1.1
WAN=1.1.1.1
DIR=$HOME/eno1-link-fix/probe
END=$(date -u -d 'today 06:30' +%s)
mkdir -p "$DIR"
LOG=$DIR/$(date -u +%F).log
find "$DIR" -name '*.log' -mtime +21 -delete

node_ip() { ip neigh show dev eno1 | awk -v m="$NODE_MAC" '$3==m {print $1; exit}'; }
NODE=$(node_ip)
[ -z "$NODE" ] && { ping -c1 -W1 -b 192.168.1.255 >/dev/null 2>&1; NODE=$(node_ip); }
echo "# start $(date -u +%FT%TZ) node=${NODE:-unknown} gw=$GW wan=$WAN" >>"$LOG"

rtt() { ping -n -c1 -W1 "$1" 2>/dev/null | sed -n 's/.*time=\([0-9.]*\).*/\1/p' | grep . || echo -; }

while [ "$(date -u +%s)" -lt "$END" ]; do
  t=$(date -u +%T.%3N)
  c=$(cat /sys/class/net/eno1/carrier 2>/dev/null || echo ?)
  cc=$(cat /sys/class/net/eno1/carrier_changes)
  { n=$(rtt "${NODE:-0.0.0.0}"); echo "n $n"; } >"$DIR/.n" &
  { g=$(rtt "$GW"); echo "g $g"; } >"$DIR/.g" &
  w=$(rtt "$WAN")
  wait
  echo "$t $c $cc $(cut -d' ' -f2 "$DIR/.n") $(cut -d' ' -f2 "$DIR/.g") $w" >>"$LOG"
  sleep 0.5
done
rm -f "$DIR/.n" "$DIR/.g"
echo "# end $(date -u +%FT%TZ)" >>"$LOG"

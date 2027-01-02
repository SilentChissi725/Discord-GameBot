#!/bin/bash
# What does this game contact, and does it know a setting for its public address?
root=/opt/gamebot-games/ci-test
echo "LOOK dns names:"; tcpdump -nr /tmp/dns.pcap 2>/dev/null | grep -oE ' (A|AAAA)\? [^ ]+' | awk '{print $2}' | sort | uniq -c | sort -rn | head -40 | sed 's/^/LOOK   /'
echo "LOOK connections:"; conntrack -L 2>/dev/null | grep "src=172.17" | grep -oE "(tcp|udp).* dport=[0-9]+" | grep -oE "^(tcp|udp)|dst=[0-9.]+|dport=[0-9]+" | paste - - - | sort | uniq -c | sort -rn | head -30 | sed 's/^/LOOK   /'
pat='(public|external|advertis|announce|wan|hostaddr|override|multihome|master|listed|unlisted|heartbeat|browser)'
case "$1" in
  conan-exiles) f=$(find $root/server -name 'ConanSandboxServer*' -size +20M | head -2);;
  dragonwilds) f=$(find $root/server -name 'RSDragonwilds*' -path '*Binaries*' -size +20M | head -2);;
  *) f=$(find $root/server -name 'VRage.Steam.dll' -o -name 'Sandbox.Game.dll' -o -name 'VRage.Dedicated.dll' -o -name 'SpaceEngineersDedicated.exe' -o -name 'VRage.EOS.dll' -o -name 'Sandbox.Graphics.dll' | head -12);;
esac
for b in $f; do
  echo "LOOK file $(basename $b)"
  { strings -n 5 "$b"; strings -n 5 -el "$b"; } | grep -iE "$pat" | grep -iE "ip|addr|server|session|host|list|heart" | awk 'length($0)<110' | sort -u > /tmp/found
  wc -l < /tmp/found | sed 's/^/LOOK   lines /'
  grep -iE "(public|external|advertis|announce|wan|override|hostaddr|multihome)[a-z_]*(ip|addr|host)|unlisted|heartbeat|advertiseserver|showinlist|hidefrom|masterserver|serverbrowser|registerserver" /tmp/found | head -110 | sed 's/^/LOOK   /'
done

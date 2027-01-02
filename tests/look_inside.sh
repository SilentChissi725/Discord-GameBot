#!/bin/bash
root=/opt/gamebot-games/ci-test
dump() { strings -n 4 -t d "$1" > /tmp/s8; strings -n 4 -el -t d "$1" > /tmp/s16; }
near() { for f in /tmp/s8 /tmp/s16; do grep -n -iE "$1" $f | head -${3:-4} | cut -d: -f1 | while read n; do echo "LOOK -- $(basename $f) near line $n"; sed -n "$((n-$2)),$((n+$2))p" $f | cut -c1-170 | sed 's/^/LOOK   /'; done; done; }
if [ "$1" = conan-exiles ]; then
  dump $(find $root/server -name 'ConanSandboxServer*' -size +20M | head -1)
  near 'EXTERNAL_IP' 22
  near 'exiles-fls|fls-live|azurewebsites' 25 6
  grep -iE "fls|funcomlive|registerserver|serverregist|publicip|externalip|external ip|serverlist|nosteam|hideserver|isprivate|nofls|-offline|multihome" /tmp/s16 | cut -c1-170 | sort -u -k2 | head -130 | sed 's/^/LOOK   /'
  grep -a -iE "fls|regist|external|server list|session" $root/world/Logs/ConanSandbox.log | head -40 | cut -c1-260 | sed 's/^/LOOK log /'
  find $root/server/ConanSandbox/Config $root/server/Engine/Config $root/world/Config -name '*.ini' 2>/dev/null | xargs grep -n -iE "fls|funcomlive|externalip|publicip|masterserver|registerserver" 2>/dev/null | head -40 | cut -c1-240 | sed 's/^/LOOK ini /'
else
  dump $(find $root/server -name 'RSDragonwildsServer*' -size +20M | head -1)
  near 'EOS_OVERRIDE_HOST_IP' 14
fi

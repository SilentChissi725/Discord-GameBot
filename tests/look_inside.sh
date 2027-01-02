#!/bin/bash
root=/opt/gamebot-games/ci-test
bin=$(find $root/server -name 'ConanSandboxServer*' -size +20M | head -1)
strings -n 5 -el "$bin" | grep -iE "kds|key distribution|keydistr" | sort -u | cut -c1-260 | sed 's/^/LOOK str /'
strings -n 5 "$bin" | grep -iE "kds|keydistr" | grep -v "^_Z" | sort -u | cut -c1-200 | head -30 | sed 's/^/LOOK asc /'
sleep 70
docker logs GameBot-ci-test > /tmp/c.log 2>&1; find $root/world/Logs -name '*.log' | xargs cat >> /tmp/c.log
me=$(curl -s https://api.ipify.org)
tr -d '\r' < /tmp/c.log | sort -u | sed "s/$me/MY-HOME-IP/g" > /tmp/d.log
grep -aiE "kds|key distr|203.0.113.77|MY-HOME|exiles-stats" /tmp/d.log | grep -v "VeryVerbose\|Received SSL\|Sent SSL" | cut -c1-420 | head -60 | sed 's/^/LOOK log /'

#!/bin/bash
root=/opt/gamebot-games/ci-test
me=$(curl -s https://api.ipify.org)
docker logs GameBot-ci-test > /tmp/c.log 2>&1
find $root/world/Logs -name '*.log' | xargs cat >> /tmp/c.log
tr -d '\r' < /tmp/c.log | sort -u | sed "s/$me/MY-HOME-IP/g" > /tmp/d.log
echo "LOOK lines $(wc -l < /tmp/d.log), my ip: $(grep -c MY-HOME-IP /tmp/d.log), the other ip: $(grep -c 203.0.113.77 /tmp/d.log)"
grep -a "MY-HOME-IP\|203.0.113.77\|OVERRIDE_HOST\|EXTERNAL_IP" /tmp/d.log | cut -c1-600 | head -30 | sed 's/^/LOOK ip  /'
grep -a -iE "HostAddress|host address|fls.*(Server|Session|Func|Login|Regis)|LogHttp.*(Verb|http)|CreateSession|UpdateSession|RegisterServer|LogEOS.*Sess|LogOnlineSession|AddressBound" /tmp/d.log | grep -v "DelayedAuto" | cut -c1-420 | head -70 | sed 's/^/LOOK log /'

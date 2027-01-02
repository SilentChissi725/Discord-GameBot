#!/bin/bash
root=/opt/gamebot-games/ci-test
me=$(curl -s https://api.ipify.org)
sleep 60
docker logs GameBot-ci-test > /tmp/c.log 2>&1
find $root/world/Logs -name '*.log' | xargs cat >> /tmp/c.log
tr -d '\r' < /tmp/c.log | sort -u | sed "s/$me/MY-HOME-IP/g" > /tmp/d.log
grep -aoE "URL='[^']+'|https?://[a-z0-9./_-]+|wss?://[a-zA-Z0-9.:/_-]+" /tmp/d.log | sort | uniq -c | sort -rn | head -40 | sed 's/^/LOOK url /'
grep -aiE "MY-HOME-IP|203.0.113.77" /tmp/d.log | cut -c1-300 | head | sed 's/^/LOOK ip /'
grep -aiE "fls|Network:|master|PlayFab|pubsub|steam.*(server|logged|public)|GameSession|regist|advert|Announc|report" /tmp/d.log | grep -vE "LogHttp|DelayedAuto|service actor|LogConfig|Spline|LogHAL" | cut -c1-330 | head -90 | sed 's/^/LOOK log /'
bin=$(find $root/server -name 'ConanSandboxServer*' -size +20M | head -1)
strings -n 5 -el "$bin" | grep -iE "api/|RegisterServer|ServerHeartbeat|UpdateServer|ReportServer|GetServer|PublishServer|DedicatedServer|ServerInfo|ServerStatus|ServerReg|IpAddress|ServerAddress|PublicAddr|PrivateServer|IsListed|HideServer|bHide.*Server|Unlist" | sort -u | cut -c1-170 | head -120 | sed 's/^/LOOK str /'

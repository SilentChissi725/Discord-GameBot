"""Starts one built-in game for real, the way the bot does. Too big for every change, so
GitHub runs it on request (.github/workflows/games.yml):  python boot_game.py valheim
"""

import io
import json
import os
import re
import socket
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

import docker

sys.path.insert(0, str(Path(__file__).parents[1]))
import servers as mod

ANSWERS = {
    "SERVER_PASS": "secret-12345",
    "PASSWORD": "secret-12345",
    "ADMINPASSWORD": "admin-12345",
    "ADMIN_PASSWORD": "admin-12345",
    "RSDW_ADMIN_PASSWORD": "admin-12345",
    "RSDW_PASSWORD": "secret-12345",
    "RSDW_OWNER_ID": "0002aabbccddeeff00112233445566ff",
    "ADMINLIST_IDS": "76561197960287930",
    "BEPINEX": "true",
    "SERVER_NAME": "Ci's Test & Server",
    "ADMIN_STEAMID": "76561197960287930",
}
LINKS = {  # real mods; only for looking at whether they arrive
    "conan-exiles": ("WS_CONTENT", "https://steamcommunity.com/sharedfiles/filedetails/?id=3725018456", "3725018456"),
    "project-zomboid": ("WORKSHOP_IDS", "https://steamcommunity.com/sharedfiles/filedetails/?id=3171167894&searchtext=", "damnlib"),
    "valheim": ("MODS", "https://thunderstore.io/c/valheim/p/ValheimModding/Jotunn/", "Loading [Jotunn"),
    "vintage-story": ("VS_MODS", "https://mods.vintagestory.at/carryon", "carryon"),
    "core-keeper": ("MODS", "https://steamcommunity.com/sharedfiles/filedetails/?id=3673534326", "PlacementPlus"),
    "space-engineers": ("MODS", "https://steamcommunity.com/sharedfiles/filedetails/?id=514062285", "514062285"),
}
MODINFO = """<?xml version="1.0" encoding="UTF-8"?>
<xml><Name value="CiTestMod"/><DisplayName value="Test"/><Version value="1.0.0"/><Description value="x"/><Author value="x"/></xml>"""
MINUTES = int(os.environ.get("MINUTES", "60"))


def say(*what) -> None:
    print(time.strftime("%H:%M:%S"), *what, flush=True)


UNUSED = {("7-days-to-die", 26901)}  # only with SteamNetworking, but players look for the port after it
NOISE = re.compile(r"shader|\[ALLOC_|Peak |Requested Block|Overflow Count|corefonts|^\s*$", re.I)


def lines(container, last: int) -> list[str]:
    text = container.logs(tail=20_000).decode("utf-8", "replace")
    found = [re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", x).strip()[:240] for x in re.split(r"[\r\n]+", text)]
    return [x for x in found if not NOISE.search(x)][-last:]


def listening(container) -> dict[str, set[int]]:
    pid = container.attrs["State"]["Pid"]
    found = {}
    for proto in ("tcp", "udp"):
        ports = set()
        for file in (proto, f"{proto}6"):
            for row in Path(f"/proc/{pid}/net/{file}").read_text().splitlines()[1:]:
                _, local, _, state = row.split()[:4]
                if proto == "udp" or state == "0A":
                    ports.add(int(local.rpartition(":")[2], 16))
        found[proto] = ports
    return found


def ask_steam(port: int) -> str:
    """The question that Steam asks a server to show it in a list."""
    question = b"\xff\xff\xff\xffTSource Engine Query\x00"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(3)
        try:
            s.sendto(question, ("127.0.0.1", port))
            answer = s.recv(1400)
            if answer[4:5] == b"A":
                s.sendto(question + answer[5:9], ("127.0.0.1", port))
                answer = s.recv(1400)
            return repr(answer[:120])
        except OSError as exc:
            return f"no answer ({exc})"


def zipped(files: dict[str, str]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return data.getvalue()


def fetch(url: str, data: bytes | None = None) -> bytes:
    asked = urllib.request.Request(url, data, {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) GameBot test"})
    with urllib.request.urlopen(asked, timeout=60) as page:
        return page.read()


def fresh_mod() -> str:
    """A small mod that was updated lately, because games refuse old ones."""
    ids = [3821222449, 3729620808, 3720763208, 3735756045, 3721246584, 3734199233, 3721764383, 3721054666, 3725018456]
    asked = "&".join([f"itemcount={len(ids)}", *(f"publishedfileids[{n}]={i}" for n, i in enumerate(ids))])
    found = json.loads(fetch("https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/", asked.encode()))
    details = [d for d in found["response"]["publishedfiledetails"] if d.get("result") == 1]
    details = [d for d in details if d.get("consumer_app_id") == 440900 and int(d["file_size"]) < 100_000_000]
    for d in details:
        say(d["publishedfileid"], d["title"], d["file_size"], time.strftime("%Y-%m-%d", time.gmtime(d["time_updated"])))
    best = max(details, key=lambda d: d["time_updated"])
    say("Mod to try:", best["publishedfileid"], best["title"], best["file_size"], "bytes, updated", time.ctime(best["time_updated"]))
    return best["publishedfileid"]


def upload(servers, key: str) -> str | None:
    """Sends a mod through the bot and returns what the game should say about it."""
    if key == "7-days-to-die":
        pack = zipped({"Some pack/CiTestMod/ModInfo.xml": MODINFO, "Some pack/CiTestMod/Config/items.xml": "<configs/>"})
        say("Uploaded:", servers.save_mod("ci-test", 1, True, "pack.zip", pack))
        return "Loaded Mod: CiTestMod"
    if key == "colony-survival":
        about = [{"name": "CiTestMod", "version": "1.0.0", "compatibleversions": ["0.9.0"], "isoptional": True}]
        say("Uploaded:", servers.save_mod("ci-test", 1, True, "pack.zip", zipped({"1929738051/modInfo.json": json.dumps(about)})))
        return "CiTestMod"
    if key == "dragonwilds":  # one of the game's own files under another name, because it has to be a real one
        real = servers.folder / "ci-test/server/RSDragonwilds/Content/Paks/RSDragonwilds-LinuxServer.pak"
        say("Uploaded:", servers.save_mod("ci-test", 1, True, "CiTestMod_P.pak", real.read_bytes()))
        return "CiTestMod"
    if key == "factorio":
        log = (servers.folder / "ci-test/factorio-current.log").read_text("utf-8", "replace")
        version = re.search(r"Factorio (\d+\.\d+)", log)[1]
        about = {"name": "citest", "version": "1.0.0", "title": "Test", "author": "x", "factorio_version": version}
        say("Uploaded:", servers.save_mod("ci-test", 1, True, "citest_1.0.0.zip", zipped({"citest_1.0.0/info.json": json.dumps(about)})))
        return "citest"
    return None


def wait(servers, client, minutes: int) -> bool:
    deadline, shown = time.time() + minutes * 60, 0.0
    while time.time() < deadline:
        server = servers.find("ci-test")
        container = client.containers.get("GameBot-ci-test")
        if server.status == "running":
            time.sleep(5)
            if servers.finish_first_start(server):
                say("Second start, now that there is a world")
                continue
            return True
        if container.attrs["RestartCount"] > 3 or not server.running:
            say("It keeps stopping:", server.status, container.attrs["State"])
            return False
        if time.time() - shown > 120:
            shown = time.time()
            say(server.status, "|", " | ".join(lines(container, 3)))
        time.sleep(5)
    return False


def show_files(servers, template) -> None:
    os.system(f"cd {servers.folder}/ci-test; cat world/Saves/serveradmin.xml Playerdata/playerdata.json; grep -i StartupC serverconfig.json; ls -la world/ci-test; find . -name 'permission*'")
    for path, text_of in template.files.items():
        path = path.replace("{{NAME}}", "ci-test")
        inside = max((d for d in template.data if path.startswith(d + "/")), key=len)
        file = servers.folder / "ci-test" / template.data[inside] / path[len(inside) + 1 :]
        text = file.read_text() if file.exists() else "MISSING"
        if len(text) > 3000:  # the game added its own settings; show only ours
            ours = [re.sub(r"\s", "", x).split("{{")[0] for x in text_of.split("\n") if "{{" in x]
            text = "\n".join(x for x in text.split("\n") if re.sub(r"\s", "", x).startswith(tuple(ours)))
        say(f"--- {path}\n{text}")


def steam_list(seconds: int = 240) -> str:
    """What Steam shows to the world for this machine's address."""
    ip = urllib.request.urlopen("https://api.ipify.org", timeout=10).read().decode()
    found = "nothing"
    for _ in range(seconds // 20):
        url = f"https://api.steampowered.com/ISteamApps/GetServersAtAddress/v1/?addr={ip}"
        servers = json.load(urllib.request.urlopen(url, timeout=10))["response"].get("servers") or []
        if servers:
            return str([{k: v for k, v in s.items() if k != "steamid"} for s in servers]).replace(ip, "HOME-IP")
        time.sleep(20)
    return found


def main() -> None:
    key = sys.argv[1]
    folder = Path(os.environ.get("GAMES", "/tmp/games"))
    folder.mkdir(parents=True, exist_ok=True)
    config = folder.parent / "config.yml"
    config.write_text("port_pools: {vintagestory: {1: test}}\n")
    client = docker.from_env()
    config_file = mod.ConfigFile(config)
    template = config_file.get().templates[key]
    public = os.environ.get("PUBLIC") or "test"  # what players type, such as play1.example.com:29928
    if public.startswith("play1.example.com"):  # a name that really leads somewhere: to this machine
        ip = urllib.request.urlopen("https://api.ipify.org", timeout=10).read().decode()
        public = public.replace("play1.example.com", f"{ip}.sslip.io")
    ports = os.environ.get("ADDRESS") or ",".join(str(p) for p, _ in template.ports)
    if template.ports:
        config.write_text(f'port_pools: {{all: {{"{ports}": "{public}"}}, vintagestory: {{"{ports}": "{public}"}}}}\n')
    servers = mod.Servers(client, mod.ConfigFile(config), folder, str(folder))
    raw = {o.key: ANSWERS[o.key] for o in template.options if o.key in ANSWERS}
    if key == "vintage-story":
        raw["ADMIN"] = "Tyron"
    expected = None
    if key in LINKS:
        raw[LINKS[key][0]], expected = LINKS[key][1:]
        if key == "conan-exiles" and not os.environ.get("OLD_MOD"):
            expected = raw["WS_CONTENT"] = fresh_mod()
    began = time.time()
    made = servers.create(key, "ci-test", 1, raw=raw)
    say(f"Created {made.name} at {made.address!r}, image {client.images.get(template.image).attrs['Size'] // 10**6} MB")
    ready = wait(servers, client, MINUTES)
    container = client.containers.get("GameBot-ci-test")
    if not ready:
        say("What the bot tells people:", servers.trouble(servers.find("ci-test")))
    say("READY after" if ready else "NOT READY after", int(time.time() - began), "seconds")
    print("\n".join(lines(container, 400)))
    problems = [] if ready else ["never ready"]
    if ready:
        time.sleep(20)
        container.reload()
        open_ports = listening(container)
        say("Listening:", {k: sorted(p for p in v if p < 32768 or p > 60999) for k, v in open_ports.items()})
        outside = mod.parse_ports(ports)[: len(template.ports)] if template.ports else ()
        inside = servers._inside_ports(template, outside) if template.ports else ()
        for port, here, (usual, protocols) in zip(inside, outside, template.ports, strict=True):
            for proto in protocols:
                if port not in open_ports[proto] and (key, usual) not in UNUSED:
                    problems.append(f"nothing listens on {port}/{proto}")
            say(f"Steam question on {here}, which is {port} in the game:", ask_steam(here))
        stats = container.stats(stream=False)["memory_stats"]
        rows = Path(f"/proc/{container.attrs['State']['Pid']}/net/tcp").read_text().splitlines()[1:]
        say("TCP on:", [x.split()[1] for x in rows if x.split()[3] == "0A"])
        cache = stats.get("stats", {}).get("inactive_file", 0)
        say("Memory in use:", (stats.get("usage", 0) - cache) // 10**6, "MB")
    show_files(servers, template)

    began = time.time()
    servers.stop("ci-test")
    container.reload()
    say(f"Stopped in {time.time() - began:.0f} seconds, exit code {container.attrs['State']['ExitCode']}")
    if time.time() - began > mod.STOP_SECONDS - 2:
        problems.append("had to be killed to stop")
    print("\n".join(lines(container, 25)))

    text = container.logs(tail=60).decode("utf-8", "replace")
    print("--- the very end\n" + text[-5000:])
    root = folder / "ci-test"
    os.system(f"du -sm {root}/* | sort -n; df -h {root}")
    for sub in template.data.values():
        if sub not in template.backup_skip:
            os.system(f"cd {root}/{sub} && echo '== kept in backups: {sub}' && find . -type f | grep -v /Logs/ | head -60; ls -ln . | head")

    os.system(f"echo Files with the password:; grep -rIl secret-12345 {root} | head")
    os.system(f"ls {root}/server/Content/CustomWorlds {root}/server/serverconfig.xml 2>/dev/null")

    for look in ("server/serverconfig.xml", "world/ci-test/worldconfig.json", "world/Server/gamebot.ini",
                 "world/Server/gamebot_SandboxVars.lua", "world/Saves/ci-test/Sandbox_config.sbc", "serverconfig.json",
                 "world/ServerConfig.json", "world/Config/LinuxServer/ServerSettings.ini"):
        if (root / look).is_file():
            print(f"=== {look}\n{(root / look).read_text('utf-8', 'replace')[:30000]}")
    if key == "project-zomboid" and ready:
        print(container.client.containers.run(template.image, ["-c", "ls /home/steam/pz-dedicated/media/lua/shared/Sandbox"], entrypoint="bash", remove=True).decode())

    if ready:
        changed = {"PASSWORD": "other-67890"} if "PASSWORD" in raw else {}
        changed |= {o.key: list(o.choices)[-1] for o in template.options if o.more and o.choices and o.key not in ("MOD_LOADER", "EPIC") and not (o.key == "LISTED" and template.list_hosts)}
        say("Changing:", changed)
        expected = upload(servers, key) or expected
        servers.configure("ci-test", 1, True, changed)
        show_files(servers, template)
        began = time.time()
        servers.start("ci-test")
        if wait(servers, client, 25):
            say(f"READY again after {time.time() - began:.0f} seconds")
            time.sleep(75)
            again = client.containers.get("GameBot-ci-test")
            log = again.logs().decode("utf-8", "replace")
            say("About the list:", [x.strip()[:200] for x in log.split("\n") if re.search("OVERRIDE_HOST_IP|exiles-stats|Successfully created session|websocket connected|unable to contact", x)][:12])
            say("Blocked:", again.attrs["HostConfig"]["ExtraHosts"], "- people read:", servers.how_to_join(servers.find("ci-test")))
            if key == "7-days-to-die":
                container = client.containers.get("GameBot-ci-test")
                log = container.logs().decode("utf-8", "replace")
                say("Listing:", [x.strip()[:200] for x in log.split("\n") if re.search("GamePref.Server(Visib|Disabled|IsPub|Name)|GameServer|NET:|Unknown|Command line|arguments", x)][:30])
                time.sleep(30)
                for here in outside:
                    say(f"Steam question on {here}:", ask_steam(here))
                say("Steam's list:", steam_list())
        else:
            problems.append("not ready after a change of settings")
        print("\n".join(lines(client.containers.get("GameBot-ci-test"), 60)))
        time.sleep(15)
        show_files(servers, template)
        if expected:
            text = client.containers.get("GameBot-ci-test").logs().decode("utf-8", "replace")
            for log in root.rglob("*.log"):  # some games only write there
                text += log.read_text("utf-8", "replace")
            seen = [x.strip()[:220] for x in text.splitlines() if expected in x]
            say(f"What the game says about the mod ({len(seen)} lines):\n" + "\n".join(seen[-12:]))
            if not seen:
                problems.append("the mod did not arrive")
            os.system(f"cat {root}/server/ConanSandbox/Mods/modlist.txt 2>/dev/null; cat {root}/world/ci-test/worldconfig.json 2>/dev/null; ls -la {root}/mods 2>/dev/null; grep -A8 '<Mods' -r {root}/world/Saves/ci-test/Sandbox_config.sbc 2>/dev/null; find {root} -path '*content*{expected}*' -maxdepth 9 | head -8")
            say("Mods:", servers.mods("ci-test") if template.mods else "on the form")
        servers.stop("ci-test")
    say("PROBLEMS:", problems or "none")
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()

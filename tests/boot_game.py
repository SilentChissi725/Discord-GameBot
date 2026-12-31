"""Starts one built-in game for real, the way the bot does. Too big for every change, so
GitHub runs it on request (.github/workflows/games.yml):  python boot_game.py valheim
"""

import json
import os
import re
import socket
import sys
import time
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
}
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


def wait(servers, client, minutes: int) -> bool:
    deadline, shown = time.time() + minutes * 60, 0.0
    while time.time() < deadline:
        server = servers.find("ci-test")
        container = client.containers.get("GameBot-ci-test")
        if server.status == "running":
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
    for path in template.files:
        inside = max((d for d in template.data if path.startswith(d + "/")), key=len)
        file = servers.folder / "ci-test" / template.data[inside] / path[len(inside) + 1 :]
        text = file.read_text() if file.exists() else "MISSING"
        if len(text) > 3000:  # the game added its own settings; show only ours
            ours = [re.sub(r"\s", "", x).split("{{")[0] for x in template.files[path].split("\n") if "{{" in x]
            text = "\n".join(x for x in text.split("\n") if re.sub(r"\s", "", x).startswith(tuple(ours)))
        say(f"--- {path}\n{text}")


def main() -> None:
    key = sys.argv[1]
    folder = Path(os.environ.get("GAMES", "/tmp/games"))
    folder.mkdir(parents=True, exist_ok=True)
    config = folder.parent / "config.yml"
    config.write_text("port_pools: {}\n")
    client = docker.from_env()
    config_file = mod.ConfigFile(config)
    template = config_file.get().templates[key]
    ports = ",".join(str(p) for p, _ in template.ports)
    if ports:
        config.write_text(f'port_pools: {{all: {{"{ports}": "test"}}}}\n')
    servers = mod.Servers(client, mod.ConfigFile(config), folder, str(folder))
    raw = {o.key: ANSWERS[o.key] for o in template.options if o.key in ANSWERS}
    began = time.time()
    made = servers.create(key, "ci-test", 1, raw=raw)
    say(f"Created {made.name} at {made.address!r}, image {client.images.get(template.image).attrs['Size'] // 10**6} MB")
    ready = wait(servers, client, MINUTES)
    container = client.containers.get("GameBot-ci-test")
    say("READY after" if ready else "NOT READY after", int(time.time() - began), "seconds")
    print("\n".join(lines(container, 400)))
    problems = [] if ready else ["never ready"]
    if ready:
        time.sleep(20)
        container.reload()
        open_ports = listening(container)
        say("Listening:", {k: sorted(p for p in v if p < 32768 or p > 60999) for k, v in open_ports.items()})
        for port, protocols in template.ports:
            for proto in protocols:
                if port not in open_ports[proto] and (key, port) not in UNUSED:
                    problems.append(f"nothing listens on {port}/{proto}")
            say(f"Steam question on {port}:", ask_steam(port))
        stats = container.stats(stream=False)["memory_stats"]
        rows = Path(f"/proc/{container.attrs['State']['Pid']}/net/tcp").read_text().splitlines()[1:]
        say("TCP on:", [x.split()[1] for x in rows if x.split()[3] == "0A"])
        cache = stats.get("stats", {}).get("inactive_file", 0)
        say("Memory in use:", (stats.get("usage", 0) - cache) // 10**6, "MB")
    show_files(servers, template)

    if os.environ.get("LOOK"):
        for command in template.before_stop:
            say("before_stop:", container.exec_run(command))
        for _ in range(6):
            with_threads = "for p in /proc/[0-9]*; do echo $p $(tr '\\0' ' ' < $p/cmdline | cut -c1-90) $(grep -E '^(State|PPid|Threads)' $p/status | tr '\\n' ' '); done; echo; pidof 7DaysToDieServer.x86_64"
            try:
                say(container.exec_run(["bash", "-c", with_threads]).output.decode())
            except docker.errors.APIError as exc:
                say(exc)
            time.sleep(4)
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

    if ready:
        changed = {**json.loads(servers.find("ci-test").values), **({"PASSWORD": "other-67890"} if "PASSWORD" in raw else {})}
        servers.configure("ci-test", 1, False, changed)
        show_files(servers, template)
        began = time.time()
        servers.start("ci-test")
        if wait(servers, client, 25):
            say(f"READY again after {time.time() - began:.0f} seconds")
        else:
            problems.append("not ready after a change of settings")
        print("\n".join(lines(client.containers.get("GameBot-ci-test"), 60)))
        time.sleep(15)
        show_files(servers, template)
        servers.stop("ci-test")
    say("PROBLEMS:", problems or "none")
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()

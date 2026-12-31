"""Runs against a real Docker engine, with busybox standing in for a game."""

import os
import sys
import time
from pathlib import Path

import docker
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import servers as mod
from servers import BotError, ConfigFile, PortBusy, Servers, parse_config

CONFIG = r"""
existing:
  - {container: gbtest-allowed, address: old.example:1}
port_pools:
  small: {39570: a.example:1, 39571: ""}
templates:
  fake:
    label: Fake game
    image: busybox:1
    data: /data
    port: 25565
    protocols: [tcp, udp]
    port_pool: small
    memory: 64m
    cpus: 0.5
    needs_minecraft_eula: true
    env: {TYPE: PAPER, FLAG: true}
    secrets: [CF_API_KEY]
    mods: {folder: mods, files: [.jar], missing_list: NEED.txt, missing_folder: downloads}
    options:
      OPS: {label: Your name, match: '[A-Za-z0-9_]{3,16}'}
      MODE: {label: Mode, choices: {survival: Survival, creative: Creative}}
      VERSION: {label: Version, default: LATEST, match: 'LATEST|[\d.]+', images: {'1\.8.*': 'busybox:old'}}
  slow:
    label: Slow game
    image: busybox:1
    data: /data
    port: 42420
    port_pool: small
    memory: 64m
    ready_log: game is ready
"""
ALICE, BOB = 111, 222


@pytest.fixture(scope="session")
def client():
    c = docker.from_env()
    try:
        c.images.pull("busybox", tag="1")
    except docker.errors.APIError:
        c.images.get("busybox:1")
    return c


def wipe(client):
    for c in client.containers.list(all=True):
        if c.name.startswith("gbtest-") or c.labels.get("gamebot.managed"):
            c.remove(force=True)


@pytest.fixture
def world(client, tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "STOP_SECONDS", 1)
    wipe(client)
    for name in ("gbtest-allowed", "gbtest-private"):
        client.containers.run("busybox:1", name=name, detach=True, tty=True, stdin_open=True)
    path = tmp_path / "config.yml"
    path.write_text(CONFIG)
    games = tmp_path / "games"
    games.mkdir()

    def make(**kw):
        opts = {"max_running": 10, "per_person": 5, "minecraft_eula": True, **kw}
        return Servers(client, ConfigFile(path), games, str(games), **opts)

    make.path, make.games = path, games
    yield make
    wipe(client)


def test_created_container_is_locked_down(world, client):
    s = world()
    made = s.create("fake", "My World", ALICE, raw={"OPS": "Steve_1", "MODE": "creative"})
    assert (made.name, made.address, made.status) == ("my-world", "a.example:1", "running")
    c = client.containers.get("GameBot-my-world")
    host = c.attrs["HostConfig"]
    assert [(m["Source"], m["Destination"]) for m in c.attrs["Mounts"]] == [
        (str(world.games / "my-world"), "/data")
    ]
    assert host["Memory"] == host["MemorySwap"] == 64 * 1024 * 1024
    assert host["NanoCpus"] == 500_000_000 and host["PidsLimit"] == 2048
    assert not host["Privileged"] and "no-new-privileges:true" in host["SecurityOpt"]
    assert {k: v[0]["HostPort"] for k, v in host["PortBindings"].items()} == {
        "25565/tcp": "39570",
        "25565/udp": "39570",
    }
    env = c.attrs["Config"]["Env"]
    assert {"EULA=TRUE", "OPS=Steve_1", "MODE=creative", "VERSION=LATEST", "TYPE=PAPER", "FLAG=true"} <= set(env)
    stat = (world.games / "my-world").stat()
    assert (stat.st_uid, stat.st_gid) == (99, 100)


def test_unlisted_containers_cannot_be_seen_or_touched(world, client):
    s = world()
    assert [x.name for x in s.list()] == ["gbtest-allowed"]
    private = client.containers.get("gbtest-private")
    for target in ("gbtest-private", private.id, private.id[:12], "/gbtest-private"):
        for action in (s.start, s.stop, s.restart, lambda n: s.delete(n, ALICE, True)):
            with pytest.raises(BotError, match="no server with that name"):
                action(target)
    private.reload()
    assert private.status == "running"


def test_existing_container_start_stop_but_never_delete(world, client):
    s = world()
    s.stop("GBTEST-Allowed")
    assert s.find("gbtest-allowed").status == "stopped"
    with pytest.raises(BotError, match="already stopped"):
        s.stop("gbtest-allowed")
    s.start("gbtest-allowed")
    assert s.find("gbtest-allowed").running
    with pytest.raises(BotError, match="did not make that server"):
        s.delete("gbtest-allowed", ALICE, True)
    assert client.containers.get("gbtest-allowed")


@pytest.mark.parametrize("name", ["../etc", "a", "a/b", "x" * 25, "-rf", "a.b", "a\nb", "é1", "", "_deleted"])
def test_bad_names(world, name):
    with pytest.raises(BotError, match="Names can use"):
        world().create("fake", name, ALICE)
    assert list(world.games.iterdir()) == []


def test_bad_form_and_template(world):
    s = world()
    for raw, text in (
        ({"OPS": "a,b"}, "Your name.*look right"),
        ({"MODE": "hacker"}, "Mode.*one of the choices"),
        ({"VERSION": "1.8\nX=1"}, "Version"),
    ):
        with pytest.raises(BotError, match=text):
            s.create("fake", "ok", ALICE, raw=raw)
    with pytest.raises(BotError, match="template"):
        s.create("nope", "ok", ALICE)
    assert list(world.games.iterdir()) == []


def test_eula_hides_minecraft(world):
    s = world(minecraft_eula=False)
    assert [t.key for t in s.templates()] == ["slow"]
    with pytest.raises(BotError):
        s.create("fake", "ok", ALICE)


def test_limits_and_slot_reuse(world):
    s = world()
    s.create("fake", "one", ALICE)
    with pytest.raises(BotError, match="taken"):
        s.create("fake", "one", BOB)
    s.stop("one")  # a stopped server keeps its port
    assert s.create("fake", "two", ALICE).address == ""
    with pytest.raises(BotError, match="slots are in use"):
        s.create("fake", "three", BOB)
    with pytest.raises(BotError, match="Only the person"):
        s.delete("one", BOB, False)
    s.delete("one", BOB, True)
    assert s.create("fake", "three", BOB).address == "a.example:1"
    with pytest.raises(BotError, match="already have"):
        world(per_person=1).create("fake", "four", BOB)


def test_running_limit(world):
    s = world(max_running=2)
    s.create("fake", "one", ALICE)
    with pytest.raises(BotError, match="limit"):
        s.create("fake", "two", ALICE)
    s.stop("gbtest-allowed")
    s.create("fake", "two", ALICE)
    with pytest.raises(BotError, match="limit"):
        s.start("gbtest-allowed")


def test_delete_keeps_world(world):
    s = world()
    s.create("fake", "one", ALICE)
    (world.games / "one" / "level.dat").write_text("precious")
    s.delete("one", ALICE, False)
    kept = list((world.games / "_deleted").glob("one-*/level.dat"))
    assert [p.read_text() for p in kept] == ["precious"]
    assert not any(x.name == "one" for x in s.list())
    s.create("fake", "one", ALICE)
    assert not (world.games / "one" / "level.dat").exists()


def test_port_taken_outside_docker_cleans_up(world):
    import socket

    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 39570))
        sock.listen()
        with pytest.raises(BotError, match="port is being used"):
            world().create("fake", "one", ALICE)
    assert list(world.games.iterdir()) == []
    world().create("fake", "one", ALICE)


def test_never_runs_without_its_port(world, client):
    """Some Docker versions start a container without its ports when the first try failed."""
    import socket

    s = world()
    s.create("fake", "one", ALICE)
    s.stop("one")
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", 39570))
        sock.listen()
        for _ in range(3):
            with pytest.raises(BotError, match="port is being used"):
                s.start("one")
            assert not s.find("one").running
    assert s.start("one") and s.find("one").running
    ports = client.containers.get("GameBot-one").attrs["NetworkSettings"]["Ports"]
    assert ports["25565/tcp"][0]["HostPort"] == "39570"
    assert [c.name for c in client.containers.list(all=True) if "GameBot-one" in c.name] == ["GameBot-one"]


def test_ready_log(world, client):
    s = world()
    made = s.create("slow", "one", ALICE)
    assert made.status == "starting"
    client.containers.get("GameBot-one").exec_run(["sh", "-c", "echo game is ready > /proc/1/fd/1"])
    time.sleep(0.5)
    assert s.status_of(made) == "running"
    time.sleep(1.1)
    s.restart("one")
    assert s.status_of(made) == "starting"


@pytest.fixture
def sick(client):
    """An image whose health check fails, like a big modpack that is still loading."""
    import io

    dockerfile = b"FROM busybox:1\nHEALTHCHECK --interval=1s --retries=1 CMD test -f /tmp/ok\n"
    client.images.build(fileobj=io.BytesIO(dockerfile), tag="gbtest-sick:1")


def wait_for_health(client, name, wanted):
    for _ in range(40):
        if client.containers.get(name).attrs["State"]["Health"]["Status"] == wanted:
            return
        time.sleep(0.25)
    raise AssertionError(f"never became {wanted}")


def test_unhealthy_while_loading_is_not_ready(world, client, sick):
    world.path.write_text(CONFIG.replace("busybox:1\n    data: /data\n    port: 42420", "gbtest-sick:1\n    data: /data\n    port: 42420"))
    s = world()
    made = s.create("slow", "one", ALICE)
    wait_for_health(client, "GameBot-one", "unhealthy")
    assert s.status_of(made) == "starting" and s.find("one").running
    box = client.containers.get("GameBot-one")
    box.exec_run("touch /tmp/ok")
    wait_for_health(client, "GameBot-one", "healthy")
    assert s.status_of(made) == "starting"  # answers, but the game has not said it is ready
    box.exec_run(["sh", "-c", "echo game is ready > /proc/1/fd/1"])
    time.sleep(0.5)
    assert s.status_of(made) == "running"
    box.exec_run("busybox rm /tmp/ok")
    wait_for_health(client, "GameBot-one", "unhealthy")
    assert s.status_of(made) == "not responding" and s.find("one").running


def test_ready_line_is_found_again_after_a_bot_restart(world, client):
    s = world()
    made = s.create("slow", "one", ALICE)
    client.containers.get("GameBot-one").exec_run(["sh", "-c", "echo game is ready > /proc/1/fd/1"])
    time.sleep(3)
    assert world().status_of(made) == "running"


def test_parallel_creates_never_share_a_port(world, client):
    from concurrent.futures import ThreadPoolExecutor

    s = world()

    def go(i):
        try:
            return s.create("fake", f"srv{i}", 1000 + i).name
        except BotError:
            return None

    with ThreadPoolExecutor(5) as pool:
        made = [n for n in pool.map(go, range(5)) if n]
    assert len(made) == 2


def test_config_reload_and_broken_edit(world):
    s = world()
    world.path.write_text(CONFIG.replace("a.example:1", "b.example:2"))
    s.create("fake", "one", ALICE)
    assert s.find("one").address == "b.example:2"
    world.path.write_text("templates: [oops")
    assert s.find("one").address == "b.example:2"


SHARED = """
share_ports: true
existing:
  - {container: gbtest-shared, address: old.example:1}
port_pools:
  tcp-game: {39580: tcp.example}
  udp-game: {39580: udp.example:7}
templates:
  tcp: {label: T, image: "busybox:1", data: /data, port: 1000, port_pool: tcp-game, memory: 64m}
  udp: {label: U, image: "busybox:1", data: /data, port: 2000, protocols: [udp], port_pool: udp-game, memory: 64m}
"""


def running(s):
    return [x.name for x in s.list() if x.running]


def test_different_games_share_one_port(world):
    world.path.write_text(SHARED)
    s = world(max_running=1)
    assert s.create("tcp", "mine", ALICE).running
    space = s.create("udp", "space", BOB)
    assert not space.running and space.address == "udp.example:7"
    assert s.find("mine").address == "tcp.example"
    assert s.port_holder(space).name == "mine"
    # Even though TCP and UDP could technically run together, only one may.
    with pytest.raises(PortBusy) as busy:
        s.start("space")
    assert busy.value.holder.name == "mine" and running(s) == ["mine"]
    s.start("space", replace="mine")
    assert running(s) == ["space"]
    s.stop("space")
    s.start("mine")
    assert running(s) == ["mine"]


def test_switch_only_stops_what_was_agreed(world):
    world.path.write_text(SHARED)
    s = world()
    for name in ("one", "two", "three"):
        s.create("tcp", name, ALICE)
    s.start("two", replace="one")
    with pytest.raises(PortBusy) as busy:
        s.start("three", replace="one")  # an old button, after someone else switched
    assert busy.value.holder.name == "two" and running(s) == ["two"]


def test_existing_container_joins_sharing(world, client):
    world.path.write_text(SHARED)
    client.containers.create(
        "busybox:1", name="gbtest-shared", ports={"5/tcp": 39580}, tty=True, stdin_open=True
    )
    s = world()
    s.create("tcp", "one", ALICE)
    with pytest.raises(PortBusy):
        s.start("gbtest-shared")
    s.start("gbtest-shared", replace="one")
    assert running(s) == ["gbtest-shared"]


def test_private_container_is_never_stopped_or_named(world, client):
    world.path.write_text(SHARED)
    s = world()
    s.create("tcp", "one", ALICE)
    s.stop("one")
    client.containers.run(
        "busybox:1", name="gbtest-secret", ports={"5/tcp": 39580}, detach=True, tty=True, stdin_open=True
    )
    for replace in (None, "gbtest-secret"):
        with pytest.raises(BotError, match="port is being used") as error:
            s.start("one", replace)
        assert "secret" not in str(error.value)
    with pytest.raises(BotError, match="slots are in use"):
        s.create("tcp", "two", ALICE)
    assert client.containers.get("gbtest-secret").status == "running"


def test_sharing_spreads_over_the_pool(world):
    world.path.write_text("share_ports: true" + CONFIG)
    s = world()
    ports = [min(s.create("fake", f"srv{i}", ALICE).ports) for i in range(4)]
    assert ports == [39570, 39571, 39570, 39571]
    assert running(s) == ["gbtest-allowed", "srv0", "srv1"]


THREE = CONFIG.replace(
    '{39570: a.example:1, 39571: ""}', "&ports {39570: one.example, 39571: two.example, 39572: three.example}\n  other: *ports"
)


def test_picking_a_port(world, client):
    world.path.write_text("share_ports: true" + THREE)
    s = world()
    assert [(x.port, x.address) for x in s.slots("fake")] == [
        (39570, "one.example"),
        (39571, "two.example"),
        (39572, "three.example"),
    ]
    assert s.create("fake", "one", ALICE, port="39572").address == "three.example"
    two = s.create("fake", "two", ALICE, port="39572")
    assert not two.running and s.port_holder(two).name == "one"
    last = s.slots("fake")[2]
    assert (last.servers, last.running) == (("one", "two"), "one")
    assert s.create("fake", "three", ALICE).address == "one.example"  # empty means least used
    for bad in ("22", "39573", "39572; rm", "x"):
        with pytest.raises(BotError, match="Available: 39570, 39571, 39572"):
            s.create("fake", "four", ALICE, port=bad)
    client.containers.run("busybox:1", name="gbtest-secret", ports={"5/tcp": 39571}, detach=True, tty=True)
    assert [x.port for x in s.slots("fake")] == [39570, 39572]


def test_picking_a_taken_port_without_sharing(world):
    world.path.write_text(THREE)
    s = world()
    s.create("fake", "one", ALICE, port="39571")
    assert [x.port for x in s.slots("fake")] == [39570, 39572]
    with pytest.raises(BotError, match="Available: 39570, 39572"):
        s.create("fake", "two", ALICE, port="39571")


def test_share_ports_must_be_a_switch():
    with pytest.raises(ValueError, match="share_ports"):
        parse_config("share_ports: maybe")


def env_of(client, name):
    return dict(e.split("=", 1) for e in client.containers.get(name).attrs["Config"]["Env"])


def test_changing_settings_keeps_everything_else(world, client):
    client.images.get("busybox:1").tag("busybox", "old")
    s = world()
    before = s.create("fake", "one", ALICE, raw={"OPS": "Steve_1"})
    (world.games / "one" / "level.dat").write_text("precious")
    with pytest.raises(BotError, match="Only the person"):
        s.configure("one", BOB, False, {})
    assert s.current_settings("one", ALICE, False)[2]["OPS"] == "Steve_1"

    after = s.configure("one", ALICE, False, {"MODE": "creative", "VERSION": "1.8.9", "OPS": ""})
    assert after.running and after.container_id != before.container_id
    assert (after.ports, after.owner_id, after.address) == (before.ports, ALICE, before.address)
    env = env_of(client, "GameBot-one")
    assert env["MODE"] == "creative" and "OPS" not in env
    assert client.containers.get("GameBot-one").attrs["Config"]["Image"] == "busybox:old"
    assert (world.games / "one" / "level.dat").read_text() == "precious"
    assert [c.name for c in client.containers.list(all=True) if "GameBot-one" in c.name] == ["GameBot-one"]

    s.stop("one")
    assert not s.configure("one", BOB, True, {}).running  # a stopped server stays stopped


def test_old_container_names_are_updated(world, client):
    s = world()
    s.create("fake", "one", ALICE)
    client.containers.get("GameBot-one").rename("game-one")
    s.rename_containers()
    s.rename_containers()
    assert client.containers.get("GameBot-one").status == "running"
    assert client.containers.get("gbtest-private") and client.containers.get("gbtest-allowed")


def test_failed_change_puts_the_old_server_back(world, monkeypatch):
    s = world()
    before = s.create("fake", "one", ALICE)

    def broken(*_):
        raise docker.errors.APIError("no")

    monkeypatch.setattr(s, "_new_container", broken)
    with pytest.raises(BotError, match="nothing was changed"):
        s.configure("one", ALICE, False, {"MODE": "creative"})
    now = s.find("one")
    assert now.running and now.container_id == before.container_id


def test_curseforge_key_is_passed_only_where_asked(world, client, monkeypatch):
    monkeypatch.setenv("CF_API_KEY", "$2a$10$abc")
    monkeypatch.setenv("DISCORD_TOKEN", "top-secret")
    s = world()
    s.create("fake", "one", ALICE)
    s.create("slow", "two", ALICE)
    assert env_of(client, "GameBot-one")["CF_API_KEY"] == "$2a$10$abc"
    assert "CF_API_KEY" not in env_of(client, "GameBot-two")
    assert "top-secret" not in str(client.containers.get("GameBot-one").attrs)
    with pytest.raises(ValueError, match="Discord token"):
        parse_config(CONFIG.replace("[CF_API_KEY]", "[DISCORD_TOKEN]"))


JAR = b"PK\x03\x04 pretend"


def test_mod_upload_rights(world):
    s = world()
    s.create("fake", "one", ALICE)
    with pytest.raises(BotError, match="Only an admin"):  # the default
        s.save_mod("one", ALICE, False, "a.jar", JAR)
    s.save_mod("one", BOB, True, "a.jar", JAR)
    world.path.write_text("mod_uploads: owners" + CONFIG)
    s.save_mod("one", ALICE, False, "b.jar", JAR)
    with pytest.raises(BotError, match="Only the person"):
        s.save_mod("one", BOB, False, "c.jar", JAR)
    world.path.write_text("mod_uploads: nobody" + CONFIG)
    with pytest.raises(BotError, match="turned off"):
        s.save_mod("one", BOB, True, "c.jar", JAR)
    assert s.mods("one") == ["a.jar", "b.jar"]
    with pytest.raises(BotError, match="does not manage mods"):
        s.mods("gbtest-allowed")


def test_mod_files_are_checked(world):
    s = world()
    s.create("fake", "one", ALICE)
    for name, content in (("a.sh", JAR), ("a.jar", b"#!/bin/sh"), ("a.jar.exe", JAR), ("jar", JAR), ("", JAR)):
        with pytest.raises(BotError, match="not a mod file"):
            s.save_mod("one", ALICE, True, name, content)
    assert "/" not in s.save_mod("one", ALICE, True, "../../evil.jar", JAR)
    s.save_mod("one", ALICE, True, "Cool Mod [1.2]+x.jar", JAR)
    file = world.games / "one" / "mods" / "Cool Mod [1.2]+x.jar"
    assert file.read_bytes() == JAR and (file.stat().st_uid, file.stat().st_gid) == (99, 100)
    s.save_mod("one", ALICE, True, "Cool Mod [1.2]+x.jar", JAR + b"2")  # an update
    assert file.read_bytes() == JAR + b"2"
    assert not list(world.games.glob("*.jar")) and not list(world.games.parent.glob("*.jar"))
    for bad in ("../../config.yml", "nope.jar"):
        with pytest.raises(BotError, match="not on the server"):
            s.remove_mod("one", ALICE, True, bad)
    s.remove_mod("one", ALICE, True, "Cool Mod [1.2]+x.jar")
    assert len(s.mods("one")) == 1


def test_a_game_cannot_trick_the_bot_with_links(world, tmp_path):
    s = world()
    s.create("fake", "one", ALICE)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.jar").write_text("private")
    (world.games / "one" / "mods").symlink_to(outside)
    for action in (lambda: s.mods("one"), lambda: s.save_mod("one", ALICE, True, "y.jar", JAR)):
        with pytest.raises(BotError, match="not usable"):
            action()
    (world.games / "one" / "mods").unlink()
    (world.games / "one" / "mods").mkdir()
    (world.games / "one" / "mods" / "x.jar").symlink_to(outside / "x.jar")
    s.save_mod("one", ALICE, True, "x.jar", JAR)
    assert (outside / "x.jar").read_text() == "private"
    server = s.find("one")
    (world.games / "one" / "NEED.txt").symlink_to(outside / "x.jar")
    assert s.missing_mods(server) == []
    (world.games / "one" / "NEED.txt").unlink()
    os.mkfifo(world.games / "one" / "NEED.txt")
    assert s.missing_mods(server) == []


def test_mods_that_need_a_manual_download(world):
    s = world()
    s.create("fake", "one", ALICE)
    page = "https://www.curseforge.com/minecraft/mc-mods/cool/download/123"
    (world.games / "one" / "NEED.txt").write_text(
        "Mod          Version Name       Filename              Download page\n"
        "===========  =================  ====================  =============\n"
        f"Cool Mod     Cool Mod (1.2)     Cool Mod (1.2)+b.jar  {page}\n"
    )
    assert s.missing_mods(s.find("one")) == [("Cool Mod (1.2)+b.jar", page)]
    # Discord turned the name into something else; it still ends up where the installer looks.
    assert s.save_mod("one", ALICE, True, "Cool_Mod_1.2b.jar", JAR) == "Cool Mod (1.2)+b.jar"
    assert (world.games / "one" / "downloads" / "Cool Mod (1.2)+b.jar").exists()
    assert s.mods("one") == []


def test_several_data_folders(world, client):
    world.path.write_text(CONFIG.replace("data: /data\n    port: 42420", "data: [/srv/game, /srv/steam]\n    port: 42420"))
    s = world()
    s.create("slow", "one", ALICE)
    mounts = {m["Destination"]: m["Source"] for m in client.containers.get("GameBot-one").attrs["Mounts"]}
    assert mounts == {
        "/srv/game": str(world.games / "one" / "game"),
        "/srv/steam": str(world.games / "one" / "steam"),
    }


POOLS = "port_pools: {minecraft: {1: a}, vintagestory: {2: b}}\n"


def test_built_in_games_can_be_changed_and_hidden():
    cfg = parse_config(POOLS + "templates: {vintage-story: false, minecraft: {memory: 9g, env: {MEMORY: 8G}}}")
    assert "vintage-story" not in cfg.templates
    t = cfg.templates["minecraft"]
    assert (t.memory, t.env["MEMORY"], t.env["UID"], len(t.options)) == ("9g", "8G", "99", 5)
    assert set(parse_config("port_pools: {vintagestory: {2: b}}").templates) == {"vintage-story"}


def test_a_complete_game_does_not_mix_with_a_built_in_one():
    cfg = parse_config(
        POOLS + "templates: {vintage-story: {image: x, data: /d, port: 1, port_pool: vintagestory, memory: 1g}}"
    )
    assert cfg.templates["vintage-story"].options == () and cfg.templates["vintage-story"].env == {}


def test_config_from_the_first_version_still_works():
    cfg = parse_config(
        POOLS + "templates: {old: {image: x, data: /data, port: 1, port_pool: minecraft, memory: 1g, player_env: OPS}}"
    )
    assert [o.key for o in cfg.templates["old"].options] == ["OPS"]


@pytest.mark.parametrize(
    "version,tag",
    [("1.7.10", "java8"), ("1.12.2", "java8"), ("1.16.5", "java8"), ("1.17", "java17"), ("1.20.1", "java17")]
    + [("1.20.4", "java17"), ("1.20.6", "java21"), ("1.21", "java21"), ("1.21.11", "java21")]
    + [("26.1", "itzg/minecraft-server"), ("LATEST", "itzg/minecraft-server")],
)
def test_minecraft_version_picks_java(version, tag):
    t = parse_config(POOLS).templates["minecraft-mods"]
    assert t.image_for(t.clean({"VERSION": version})).split(":")[-1] == tag


def test_mod_links_go_to_the_right_place():
    t = parse_config(POOLS).templates["minecraft-mods"]
    text = (
        "https://modrinth.com/mod/sodium?x=1, lithium\n"
        "https://www.curseforge.com/minecraft/mc-mods/jei/files/4593548\n"
        "https://modrinth.com/mod/iris/version/1.8.1+mc1.21\n"
        "https://www.curseforge.com/minecraft/mc-mods/create/screenshots\nlithium"
    )
    values = t.clean({"MODS": text})
    mods = next(o for o in t.options if o.key == "MODS")
    assert mods.env(values["MODS"]) == {
        "MODRINTH_PROJECTS": "sodium,lithium,iris:1.8.1+mc1.21",
        "CURSEFORGE_FILES": "jei:4593548,create",
    }
    assert t.clean(values) == values  # opening the form again changes nothing
    assert mods.env("") == {"MODRINTH_PROJECTS": "", "CURSEFORGE_FILES": ""}
    for bad in ("http://evil.com/x.jar", "@/etc/passwd", "../x", "https://modrinth.com.evil.com/mod/x"):
        with pytest.raises(BotError, match="recognise"):
            t.clean({"MODS": bad})


def test_shipped_config_is_valid():
    text = (Path(__file__).parents[1] / "config.default.yml").read_text()
    cfg = parse_config(text)
    assert set(cfg.templates) == {
        "minecraft",
        "minecraft-mods",
        "minecraft-curseforge",
        "minecraft-modrinth",
        "vintage-story",
    }
    assert sum(len(p) for p in cfg.pools.values()) == 4
    assert cfg.share_ports is False and cfg.mod_uploads == "admins"
    for t in cfg.templates.values():
        assert len(t.options) <= 5
        for o in t.options:
            assert len(o.label) <= 45 and len(o.hint) <= 100, o

"""Runs against a real Docker engine, with busybox standing in for a game."""

import base64
import hashlib
import io
import json
import os
import re
import socket
import sys
import time
import urllib.error
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from xml.etree import ElementTree

import docker
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import game_files
import servers as mod
import steam
from backups import Backups
from servers import BotError, ConfigFile, PortBusy, Servers, parse_config
from settings import Settings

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
    backup: {before: [touch /data/paused], after: [busybox rm -f /data/paused], skip: [logs]}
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
    backup: {skip: [logs]}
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


@pytest.fixture
def store(world):
    def make(servers):
        folder = world.games / "_backups"
        return Backups(servers, "busybox:1", folder, str(folder))

    return make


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
    keys = {t.key for t in s.templates()}
    assert "slow" in keys and "fake" not in keys and "minecraft" not in keys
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
    assert [(x.text, x.address) for x in s.slots("fake")] == [
        ("39570", "one.example"),
        ("39571", "two.example"),
        ("39572", "three.example"),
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
    assert [x.text for x in s.slots("fake")] == ["39570", "39572"]


def test_picking_a_taken_port_without_sharing(world):
    world.path.write_text(THREE)
    s = world()
    s.create("fake", "one", ALICE, port="39571")
    assert [x.text for x in s.slots("fake")] == ["39570", "39572"]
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
    assert (t.memory, t.env["MEMORY"], t.env["UID"], len(t.options)) == ("9g", "8G", "99", 9)
    assert "minecraft" not in parse_config("port_pools: {vintagestory: {2: b}}").templates


def test_a_complete_game_does_not_mix_with_a_built_in_one():
    cfg = parse_config(
        POOLS + "templates: {vintage-story: {image: x, data: /d, port: 1, port_pool: vintagestory, memory: 1g}}"
    )
    assert cfg.templates["vintage-story"].options == () and cfg.templates["vintage-story"].env == {}


GAME = "label: Mine\nimage: x\ndata: /d\nport: 1\nmemory: 1g\n"


def test_games_from_files():
    files = {"my-game.yml": GAME, "minecraft.yml": "memory: 9g\nenv: {MEMORY: 8G}", "vintage-story.yaml": "enabled: false"}
    cfg = parse_config(POOLS, None, files)
    assert cfg.problems == {} and "vintage-story" not in cfg.templates
    assert cfg.pools[cfg.templates["my-game"].port_pool] == {(1,): "a", (2,): "b"}  # every port
    m = cfg.templates["minecraft"]
    assert (m.memory, m.env["MEMORY"], m.port_pool, len(m.options)) == ("9g", "8G", "minecraft", 9)
    cfg = parse_config(POOLS, {"ports": {"7": "z"}}, files)
    assert cfg.pools[cfg.templates["my-game"].port_pool] == {(7,): "z"}
    # A pool with the name of the game is used by itself.
    cfg = parse_config("port_pools: {my-game: {5: e}, minecraft: {1: a}}", None, files)
    assert cfg.pools[cfg.templates["my-game"].port_pool] == {(5,): "e"}
    # config.yml still has the last word, as before there were files.
    cfg = parse_config(POOLS + "templates: {minecraft: {memory: 10g}, my-game: false}", None, files)
    assert cfg.templates["minecraft"].memory == "10g" and cfg.templates["minecraft"].env["MEMORY"] == "8G"
    assert "my-game" not in cfg.templates


@pytest.mark.parametrize(
    "name,text,why",
    [
        ("g.yml", "label: [", "line 1"),
        ("g.yml", "- a", "not a list of settings"),
        ("g.yml", "just text", "not a list of settings"),
        ("g.yml", GAME + "prot: 1", "'prot' is not a setting"),
        ("g.yml", GAME.replace("image: x\n", ""), "image is missing"),
        ("g.yml", GAME.replace("port: 1", "port: 0"), "not ports"),
        ("g.yml", GAME.replace("port: 1", "port: 1/icmp"), "only be tcp and udp"),
        ("g.yml", GAME.replace("port: 1", "ports: 1-900"), "very long row"),
        ("g.yml", GAME + "port_pool: nope", "no port_pool 'nope'"),
        ("g.yml", GAME + "options: {A: {defualt: 1}}", "option A: 'defualt'"),
        ("my game.yml", GAME, "file name"),
        ("minecraft.yml", "memory: lots", "memory"),
    ],
)
def test_a_mistake_only_affects_its_own_file(name, text, why):
    good = parse_config(POOLS, None, {"other.yml": GAME, "g.yml": GAME})
    cfg = parse_config(POOLS, None, {"other.yml": GAME, name: text}, good.templates)
    assert list(cfg.problems) == [name] and why in cfg.problems[name], cfg.problems
    assert "other" in cfg.templates and "vintage-story" in cfg.templates
    if name != "my game.yml":
        assert cfg.templates[name[:-4]] == good.templates[name[:-4]]  # keeps the last good version


def test_game_files_are_picked_up_while_running(world, client):
    s = world()
    folder = world.path.with_name("templates")
    mod.write_built_in(folder)
    assert (folder / "built-in" / "_example.yml").exists() and (folder / "built-in" / "minecraft.yml").exists()
    assert "my-game" not in s.config.get().templates  # copies are only for reading
    file = folder / "my-game.yml"
    file.write_text(GAME.replace("image: x", "image: busybox:1").replace("1g", "64m") + "env: {A: 1}")
    assert s.create("my-game", "one", ALICE).address == "a.example:1"
    assert env_of(client, "GameBot-one")["A"] == "1"
    file.write_text("label: [")
    assert s.config.get().templates["my-game"].env == {"A": "1"} and s.config.get().problems
    file.unlink()
    assert "my-game" not in s.config.get().templates and s.find("one").running
    mod.write_built_in(folder)  # at the next start; own files stay
    assert (folder / "built-in").is_dir()


def test_example_file_is_a_working_game():
    text = (mod.BUILTIN / "_example.yml").read_text()
    cfg = parse_config(POOLS, None, {"example.yml": text})
    assert cfg.problems == {} and len(cfg.templates["example"].options) == 3
    commented = re.sub(r"(?m)^# (ready_log|mods|backup|no_new_privileges|port_pool|owner)", r"\1", text)
    commented = re.sub(r"(?m)^# (files:|  /data/server.ini|    ServerName|    Difficulty)", r"\1", commented)
    commented = re.sub(r"(?m)^#(   (?:skip|before|after): )", r"\1", commented).replace("mygame ", "minecraft ")
    cfg = parse_config(POOLS, None, {"example.yml": commented})
    t = cfg.templates["example"]
    assert cfg.problems == {} and t.owner == (1000, 1000) and "{{NAME}}" in t.files["/data/server.ini"]
    assert t.ready_log and t.mods and t.backup_skip and t.backup_before and t.port_pool == "minecraft"


# ---------------------------------------------------------------- several ports


def test_writing_ports():
    assert mod.parse_ports(25570) == (25570,)
    assert mod.parse_ports("7777 - 7779") == (7777, 7778, 7779)
    assert mod.parse_ports("7777-7778, 27015") == (7777, 7778, 27015)
    for text in ("25570", "7777-7779", "7777-7778,27015", "7780,7777"):
        assert mod.ports_text(mod.parse_ports(text)) == text
    for bad in ("", "x", "7779-7777", "70000", "7777,7777", "7777-7779,7778", "1-5000", "-5", "7777--7779"):
        with pytest.raises(ValueError):
            mod.parse_ports(bad)


@pytest.mark.parametrize(
    "written,ports",
    [
        ("port: 5", ((5, ("tcp",)),)),
        ("port: 5\nprotocols: [tcp, udp]", ((5, ("tcp", "udp")),)),
        ("ports: 5-7\nprotocols: [udp]", ((5, ("udp",)), (6, ("udp",)), (7, ("udp",)))),
        ("ports: [5/udp, 9/tcp, 5/tcp]", ((5, ("udp", "tcp")), (9, ("tcp",)))),
        ("ports: 5, 9", ((5, ("tcp",)), (9, ("tcp",)))),
    ],
)
def test_ports_of_a_game(written, ports):
    cfg = parse_config(POOLS, None, {"g.yml": GAME.replace("port: 1", written)})
    assert cfg.problems == {} and cfg.templates["g"].ports == ports


ROWS = """
share_ports: true
port_pools:
  all:
    39590: single.example
    39591-39593: row.example
    39595,39597,39599: list.example
templates:
  three: {label: Three, image: "busybox:1", data: /data, ports: [2456-2457/udp, 27015/tcp], port_pool: all, memory: 64m}
  one: {label: One, image: "busybox:1", data: /data, port: 1000, port_pool: all, memory: 64m}
  four: {label: Four, image: "busybox:1", data: /data, ports: 1-4, port_pool: all, memory: 64m}
"""


def published(client, name):
    ports = client.containers.get(name).attrs["NetworkSettings"]["Ports"]
    return {k: v[0]["HostPort"] for k, v in ports.items() if v}


def test_rows_and_lists_of_ports(world, client):
    world.path.write_text(ROWS)
    s = world()
    assert [x.text for x in s.slots("three")] == ["39591-39593", "39595,39597,39599"]
    row = s.create("three", "row", ALICE)
    assert row.address == "row.example"
    assert published(client, "GameBot-row") == {"2456/udp": "39591", "2457/udp": "39592", "27015/tcp": "39593"}
    listed = s.create("three", "listed", ALICE, port="39595,39597,39599")
    assert listed.address == "list.example"
    assert published(client, "GameBot-listed") == {"2456/udp": "39595", "2457/udp": "39597", "27015/tcp": "39599"}
    # A small game takes the short address, but may be put on a row. It shares that with the big one.
    assert s.create("one", "small", ALICE).address == "single.example"
    guest = s.create("one", "guest", ALICE, port="39591")
    assert not guest.running and guest.address == "row.example" and s.port_holder(guest).name == "row"
    with pytest.raises(BotError, match="Four needs 4 ports, and no address has that many"):
        s.create("four", "big", ALICE)
    # The ports survive a change of settings or of the game file.
    world.path.write_text(ROWS.replace("templates:\n", "templates:\n").replace("27015/tcp]", "27016/tcp]"))
    s._rebuild(s.find("guest"), s.config.get().templates["one"], {})
    assert s.find("guest").ports == {39591}
    s.stop("row")
    s._rebuild(s.find("row"), s.config.get().templates["three"], {})
    s.start("row")
    assert published(client, "GameBot-row") == {"2456/udp": "39591", "2457/udp": "39592", "27016/tcp": "39593"}


def test_rows_without_sharing_do_not_overlap(world):
    world.path.write_text(ROWS.replace("share_ports: true", "").replace("    39590: single.example\n", "    39592: single.example\n"))
    s = world()
    s.create("one", "small", ALICE)  # takes 39592, in the middle of the row
    assert [x.text for x in s.slots("three")] == ["39595,39597,39599"]
    assert [x.text for x in s.slots("one")] == ["39591", "39595"]


def test_server_from_before_rows_can_grow(world, client):
    world.path.write_text(ROWS)
    s = world()
    s.create("one", "old", ALICE, port="39591")
    s.stop("old")
    assert s._ports_again(client.containers.get("GameBot-old"), s.config.get().templates["three"]) == (39591, 39592, 39593)
    with pytest.raises(BotError, match="needs 4 ports now"):
        s._ports_again(client.containers.get("GameBot-old"), s.config.get().templates["four"])


# ---------------------------------------------------------------- Unraid's own templates

APP = """<?xml version="1.0"?>
<Container version="2">
  <Name>Some Game</Name><Repository>someone/game</Repository><Privileged>false</Privileged>
  <WebUI>http://[IP]:[PORT:8080]/</WebUI><ExtraParams>--restart=unless-stopped --memory=4G</ExtraParams><PostArgs/>
  <Config Name="Query" Target="27015" Default="" Mode="udp" Type="Port">27015</Config>
  <Config Name="Game" Target="7777-7778" Default="" Mode="udp" Type="Port">7777-7778</Config>
  <Config Name="Game" Target="7777" Default="" Mode="tcp" Type="Port">7777</Config>
  <Config Name="Page" Target="8080" Default="" Mode="tcp" Type="Port">8080</Config>
  <Config Name="RCON" Target="25575" Default="" Mode="tcp" Type="Port">25575</Config>
  <Config Name="Docker" Target="/var/run/docker.sock" Default="" Mode="rw" Type="Path">/var/run/docker.sock</Config>
  <Config Name="Files" Target="/srv/files" Default="" Mode="rw" Type="Path">/mnt/user/appdata/game</Config>
  <Config Name="Steam" Target="/srv/steam/" Default="" Mode="rw" Type="Path">/mnt/user/appdata/steam</Config>
  <Config Name="Server Name" Target="SRV_NAME" Default="" Description="Shown in the list. (More text)" Type="Variable">Hi</Config>
  <Config Name="Server Password" Target="PWD" Default="" Description="" Type="Variable" Mask="true">pw</Config>
  <Config Name="Admin Password" Target="SRV_ADMIN_PASSWORD" Default="" Description="" Type="Variable">adminDocker</Config>
  <Config Name="Mode" Target="MODE" Default="easy|hard" Description="" Type="Variable"/>
</Container>"""


def test_unraid_template_becomes_a_game():
    cfg = parse_config(POOLS, None, {"my-Some Game.xml": APP})
    assert cfg.problems == {}
    t = cfg.templates["Some-Game"]
    assert (t.label, t.image, t.memory) == ("Some Game", "someone/game", "4g")
    assert t.ports == ((7777, ("udp", "tcp")), (7778, ("udp",)), (27015, ("udp",)))  # no admin pages
    assert t.data == {"/srv/files": "files", "/srv/steam": "steam"}  # and never the Docker socket
    assert t.env == {"SRV_NAME": "Hi", "PWD": "pw", "SRV_ADMIN_PASSWORD": "adminDocker", "MODE": "easy"}
    assert [(o.key, o.default, o.hint) for o in t.options] == [("SRV_NAME", "Hi", "Shown in the list."), ("PWD", "pw", "")]


def test_a_file_can_change_an_unraid_template():
    files = {"Some-Game.yml": "memory: 9g\nport: 5\nenv: {MODE: hard}", "my-Some-Game.xml": APP}
    cfg = parse_config(POOLS, None, files)
    t = cfg.templates["Some-Game"]
    assert cfg.problems == {} and (t.memory, t.env["MODE"], t.env["SRV_NAME"]) == ("9g", "hard", "Hi")
    assert t.ports == ((5, ("tcp",)),)


@pytest.mark.parametrize(
    "change,why",
    [
        (("<Privileged>false", "<Privileged>true"), "full access"),
        (("<PostArgs/>", "<PostArgs>--x</PostArgs>"), "Post Arguments"),
        (("</Container>", ""), "not a readable"),
        (("someone/game", ""), "not an Unraid app template"),
        (('Type="Port"', 'Type="Label"'), "no ports"),
        (('Type="Path"', 'Type="Label"'), "no folders"),
    ],
)
def test_unraid_templates_that_cannot_work(change, why):
    cfg = parse_config(POOLS, None, {"app.xml": APP.replace(*change)})
    assert why in cfg.problems["app.xml"] and "app" not in cfg.templates and "minecraft" in cfg.templates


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
        "valheim",
        "space-engineers",
        "dragonwilds",
        "core-keeper",
        "conan-exiles",
        "7-days-to-die",
        "colony-survival",
        "project-zomboid",
        "factorio",
    }
    assert cfg.pools["minecraft"] == cfg.pools["vintagestory"] == {(25570,): "", (25571,): "", (25572,): ""}
    assert cfg.share_ports is True and cfg.mod_uploads == "admins"
    assert (cfg.backup_hours, cfg.backup_keep) == (24, 3)
    for t in cfg.templates.values():
        assert sum(not o.more for o in t.options) <= 5 and sum(o.more for o in t.options) <= 10
        assert all(len(k) <= 100 and len(v) <= 100 for o in t.options for k, v in o.choices.items())
        for o in t.options:
            assert len(o.label) <= 45 and len(o.hint) <= 100, o


@pytest.mark.parametrize("key", sorted(parse_config("port_pools: {minecraft: {1: a}, vintagestory: {2: b}}").templates))
def test_built_in_settings_files_are_valid(key):
    t = parse_config(POOLS).templates[key]
    for password in ("", "a-Password_1"):
        values = {o.key: (o.default if o.default != "-" else "-") or ("123456" if o.links and password else password) for o in t.options}
        answers = Servers._answers(t, "my-world", values, tuple(p for p, _ in t.ports))
        for _, _, put, late in t.edits:
            made = game_files.new_text("a.xml", put, answers)
            assert "{{" not in made
            if late and made:
                ElementTree.fromstring(made)
        for path, text in t.files.items():
            made = game_files.new_text(path, text, answers)
            assert "{{" not in made and "[[" not in made
            if path.endswith(".json"):
                json.loads(made)
            elif made.startswith("<"):
                ElementTree.fromstring(made)
        for value in t.env.values():
            assert "{{" not in game_files.fill_env(value.replace(mod.PUBLIC_IP, "1.2.3.4"), answers)
    assert not t.ports or t.join_code is None
    if "public list" in str(t):  # strangers see these, so nobody may forget the password
        assert next(o for o in t.options if "PASSWORD" in o.key).required


# ---------------------------------------------------------------- settings files, codes and owners


FILES = CONFIG + r"""
  configured:
    label: Game with files
    image: busybox:1
    owner: 1000:1001
    data: {/data: server, /data/deep/saved: world}
    port: 7777
    port_pool: small
    memory: 64m
    before_stop: ["busybox sh -c 'echo saved >> /data/deep/saved/log'", no-such-command]
    env: {ARGS: "+name {{NAME}}[[ +password {{PASSWORD}}]]", ODD: "{{OTHER}} [[x]]"}
    backup: {skip: [server]}
    files:
      /data/deep/saved/cfg/Game.ini: |
        [Server]
        Name={{NAME}}
        Password={{PASSWORD}}
        Players={{PLAYERS}}
      /data/admins.xml: |
        <a>
          [[<id>{{ADMIN}}</id>]]
        </a>
      /data/s.json: |
        {"motd": "{{ADMIN}}"}
    options:
      PASSWORD: {label: Password}
      PLAYERS: {label: Players, default: 8}
      ADMIN: {label: Admin}
  coded:
    label: Game with a code
    image: busybox:1
    data: /data
    memory: 64m
    join_code: GAME_ID
    options: {MODE: {label: Mode, choices: [a, b]}}
"""


def test_settings_files_follow_the_form(world, client):
    world.path.write_text(FILES)
    s = world()
    s.create("configured", "one", ALICE, raw={"PASSWORD": "a&b", "ADMIN": 'x<"y'})
    top = world.games / "one"
    ini, xml = top / "world/cfg/Game.ini", top / "server/admins.xml"
    assert ini.read_text() == "[Server]\nName=one\nPassword=a&b\nPlayers=8\n"
    assert ElementTree.fromstring(xml.read_text()).findtext("id") == 'x<"y'
    assert json.loads((top / "server/s.json").read_text()) == {"motd": 'x<"y'}
    # Also the place where Docker puts one folder inside the other belongs to the game.
    for path in (top, top / "server", top / "server/deep", top / "server/deep/saved", top / "world/cfg", ini, xml):
        assert (path.stat().st_uid, path.stat().st_gid) == (1000, 1001), path
    env = env_of(client, "GameBot-one")
    assert env["ARGS"] == "+name one +password a&b" and env["ODD"] == "{{OTHER}} [[x]]"

    # The game and the admin write in it too. Only what was answered differently may change.
    ini.write_text("[Server]\r\nPassword = a&b\r\nExtra=1\r\nPlayers=12\r\n[Rates]\r\nXP=3\r\n")
    s.configure("one", ALICE, False, {"PASSWORD": "new", "PLAYERS": "8", "ADMIN": ""})
    assert ini.read_text() == "[Server]\nPassword=new\nExtra=1\nPlayers=12\n[Rates]\nXP=3\n"
    assert "<id>" not in xml.read_text()
    assert ini.stat().st_uid == 1000 and s.find("one").running
    s.configure("one", ALICE, False, {"PASSWORD": "", "PLAYERS": "9", "ADMIN": "z"})
    assert "Password=\n" in ini.read_text() and "Players=9\n" in ini.read_text() and "<id>z</id>" in xml.read_text()
    assert env_of(client, "GameBot-one")["ARGS"] == "+name one"

    ini.write_bytes(b"Password=\nMotto=caf\xe9\n[Server]\n")  # not every game writes UTF-8
    s.configure("one", ALICE, False, {"PASSWORD": "last", "PLAYERS": "9", "ADMIN": "z"})
    assert ini.read_bytes() == b"Password=last\nMotto=caf\xe9\n[Server]\n"

    before = ini.read_bytes()
    s.stop("one")
    s.start("one")
    assert ini.read_bytes() == before
    # The game itself is not kept after /delete; the world is.
    s.delete("one", ALICE, False)
    kept = next((world.games / "_deleted").iterdir())
    assert (kept / "world/cfg/Game.ini").exists() and not (kept / "server").exists()


MODDED = FILES + r"""
  modded:
    label: Game with mods
    image: busybox:1
    data: {/data: data}
    ports: 7777-7778,27015
    same_ports: true
    memory: 64m
    env: {ARGS: "-port {{PORT}} -query {{PORT3}}", IDS: ""}
    mods: {folder: data/sub/Mods, files: [.zip, .dll], unzip: Info.xml}
    files:
      /data/cfg.xml: |
        <c>
          <Port>{{PORT}}</Port>
          <Mods>{{#IDS}}<id>{{.}}</id>{{/IDS}}</Mods>
        </c>
    edits:
      /data/worlds/{{NAME}}.sbc:
        - find: '<Mods\s*/>|<Mods>.*?</Mods>'
          put: '<Mods>{{#IDS}}<Mod>{{.}}</Mod>{{/IDS}}</Mods>'
          late: true
        - {find: '<Size>[^<]*<', put: '<Size>{{SIZE}}<'}
    troubles: {'mod (\d+) is too old': 'These are too old: {1}.'}
    options:
      SIZE: {label: Size, choices: {'-': Whatever, 3: Three, 5: Five}, default: 3, more: true}
      IDS:
        label: Mods
        links: {'(?:https://steam\.example/\?(?:.*&)?id=)?(\d{6,12})(?:[&#].*)?': IDS}
        join: ;
"""


def test_games_run_on_the_ports_of_their_address(world, client):
    world.path.write_text(MODDED.replace('39571: ""', '39571: "", "39580-39582": row, "39590-39591,39599": mixed, "39600,39602,39604": loose'))
    s = world()

    def seen(name):
        c = client.containers.get(f"GameBot-{name}")
        inside = sorted((k.split("/")[0] for k in c.attrs["HostConfig"]["PortBindings"]), key=int)
        return inside, env_of(client, f"GameBot-{name}")["ARGS"]

    assert s.create("modded", "one", ALICE, port="39580").address == "row"
    assert seen("one") == (["39580", "39581", "39582"], "-port 39580 -query 39582")
    assert "<Port>39580</Port>" in (world.games / "one/data/cfg.xml").read_text()
    s.create("modded", "two", ALICE, port="39590")
    assert seen("two") == (["39590", "39591", "39599"], "-port 39590 -query 39599")
    # The game uses "the next port", which this address does not have. So it keeps its own.
    s.create("modded", "three", ALICE, port="39600")
    assert seen("three") == (["7777", "7778", "27015"], "-port 7777 -query 27015")


def test_a_server_from_before_moves_to_the_ports_of_its_address(world, client):
    world.path.write_text(MODDED.replace("same_ports: true", "same_ports: false").replace('39571: ""', '"39580-39582": row'))
    s = world()
    s.create("modded", "one", ALICE, port="39580")
    cfg = world.games / "one/data/cfg.xml"
    assert "<Port>7777</Port>" in cfg.read_text()
    world.path.write_text(MODDED.replace('39571: ""', '"39580-39582": row') + "\n")
    s.configure("one", ALICE, False, {"IDS": ""})
    assert "<Port>39580</Port>" in cfg.read_text()


def test_a_tunnel_with_other_ports(world, client):
    tunnel = MODDED.replace('39571: ""', '"39580-39582": "play1.example.com:29928", "39590-39592": plain, "39600,39602,39603": "loose:29928"')
    world.path.write_text(tunnel)
    s = world()

    def seen(name):
        c = client.containers.get(f"GameBot-{name}")
        links = {int(b[0]["HostPort"]): int(k.split("/")[0]) for k, b in c.attrs["HostConfig"]["PortBindings"].items()}
        return links, env_of(client, f"GameBot-{name}")["ARGS"]

    assert s.create("modded", "one", ALICE, port="39580").address == "play1.example.com:29928"
    assert seen("one") == ({39580: 29928, 39581: 29929, 39582: 29930}, "-port 29928 -query 29930")
    s.create("modded", "two", ALICE, port="39590")
    assert seen("two")[0] == {39590: 39590, 39591: 39591, 39592: 39592}
    s.stop("two")

    world.path.write_text(tunnel.replace(":29928", ":40112").replace("plain", "play2.example.com:31200") + "\n")
    s.restart("one")
    assert seen("one") == ({39580: 40112, 39581: 40113, 39582: 40114}, "-port 40112 -query 40114")
    assert "<Port>40112</Port>" in (world.games / "one/data/cfg.xml").read_text()
    assert s.find("one").address == "play1.example.com:40112"
    s.start("two")
    assert seen("two")[1] == "-port 31200 -query 31202"
    same = client.containers.get("GameBot-two").id
    s.restart("two")
    assert client.containers.get("GameBot-two").id == same
    world.path.write_text(tunnel.replace("play1.example.com:29928", "x:99999") + "\n\n")
    s.restart("one")
    assert seen("one")[1] == "-port 39580 -query 39582"  # that is not a port


def test_admins_in_a_list_of_the_game(world, client):
    """The real pattern of 7 Days to Die: our line changes, those of the game stay."""
    t = mod.ConfigFile(world.path).get().templates["7-days-to-die"]
    (path, find, put, late), = t.edits
    assert late and path.endswith("serveradmin.xml")

    def change(text, who):
        new = game_files.new_text(path, put, {"ADMIN_STEAMID": who})
        return re.sub(find, lambda _: new, text, count=1, flags=re.DOTALL)

    empty = "<adminTools>\n<users>\n<!-- <user platform='Steam' name='x' /> -->\n</users>\n<whitelist></whitelist></adminTools>"
    other = '<user platform="Steam" userid="7" name="Bob" permission_level="0" />'
    line = '<user platform="Steam" userid="{}" name="GameBot" permission_level="0" />'
    one = change(empty, "1" * 17)
    assert one == empty.replace("<users>", "<users>" + line.format("1" * 17))
    later = one.replace("<users>", "<users>\n" + other)
    assert change(later, "2" * 17) == later.replace("1" * 17, "2" * 17)
    assert change(later, "") == empty.replace("<users>", "<users>\n" + other)


def test_files_in_the_folder_of_the_world(world, client):
    world.path.write_text(MODDED.replace("      /data/cfg.xml: |", '      "/data/{{NAME}}/admins.json": |\n        {[["{{IDS}}": 1]]}\n      /data/cfg.xml: |').replace('39571: ""', '"39580-39582": row'))
    s = world()
    s.create("modded", "one", ALICE, raw={"IDS": "111111"})
    assert json.loads((world.games / "one/data/one/admins.json").read_text()) == {"111111": 1}
    s.configure("one", ALICE, False, {"IDS": ""})
    assert json.loads((world.games / "one/data/one/admins.json").read_text()) == {}


def test_options_only_for_admins(world, client):
    world.path.write_text(MODDED.replace("SIZE: {label: Size,", "SIZE: {label: Size, admin_only: true,").replace('39571: ""', '"39580-39582": row'))
    s = world()
    s.create("modded", "one", ALICE)
    args = lambda: json.loads(s.find("one").values)["SIZE"]  # noqa: E731
    s.configure("one", ALICE, False, {"SIZE": "5"})
    assert args() == "3"  # someone without the button cannot change it either
    s.configure("one", 999, True, {"SIZE": "5"})
    s.configure("one", ALICE, False, {"IDS": "111111"})
    assert args() == "5"  # and it stays when they change something else
    wrong = "options: {A: {admin_only: true}}"
    assert "needs 'more: true'" in parse_config(POOLS, None, {"g.yml": GAME + wrong}).problems["g.yml"]


def test_public_list_is_off_and_for_admins():
    t = parse_config(POOLS).templates["7-days-to-die"]
    listed = next(o for o in t.options if o.key == "LISTED")
    assert listed.admin_only and listed.default == "-"
    (path, text), = t.files.items()

    def answers(**values):
        return Servers._answers(t, "one", t.clean(values), (1, 2, 3))

    def found(made):
        root = {p.get("name"): p.get("value") for p in ElementTree.fromstring(made)}
        return int(root["ServerVisibility"]), root["ServerDisabledNetworkProtocols"]

    hidden, public = answers(), answers(LISTED="2")
    assert found(game_files.new_text(path, text, hidden)) == (0, "SteamNetworking")
    assert found(game_files.new_text(path, text, public)) == (2, "SteamNetworking2")
    old = game_files.new_text(path, text, hidden)  # a server from before the question
    before = {**hidden, "LISTED": "\0"}
    assert found(game_files.changed_text(path, text, public, before, old)) == (2, "SteamNetworking2")
    assert game_files.changed_text(path, text, hidden, public, game_files.new_text(path, text, public)) == old


LISTED = CONFIG + r"""
  always:
    label: Game in a public list
    image: busybox:1
    data: /data
    port: 7777
    port_pool: small
    memory: 64m
    listed: true
  sometimes:
    label: Game that can be in a list
    image: busybox:1
    data: /data
    port: 7778
    port_pool: small
    memory: 64m
    listed: SHOW
    options: {SHOW: {label: Show, choices: {'-': 'No', 2: 'Yes'}}}
"""


def test_listed_games_go_through_the_vpn(world, client):
    with_vpn = LISTED + "\nvpn: {network: gamebot-test-vpn, dns: 9.9.9.9}\n"

    def network(name):
        c = client.containers.get(f"GameBot-{name}")
        return c.attrs["HostConfig"]["NetworkMode"], c.attrs["HostConfig"]["Dns"] or [], list(c.attrs["NetworkSettings"]["Networks"])

    vpn = ("gamebot-test-vpn", ["9.9.9.9"], ["gamebot-test-vpn"])
    world.path.write_text(LISTED)
    s = world()
    s.create("always", "one", ALICE)
    assert network("one")[1:] == ([], ["bridge"])
    (world.games / "one/save").write_text("world")

    world.path.write_text(with_vpn)
    s = world()
    was = client.containers.get("GameBot-one").id
    with pytest.raises(BotError, match="VPN for this game is off"):  # never over our own connection
        s.restart("one")
    assert client.containers.get("GameBot-one").id == was and not s.find("one").running
    with pytest.raises(BotError, match="VPN for this game is off"):
        s.start("one")
    with pytest.raises(BotError, match="VPN for this game is off"):
        s.create("always", "two", ALICE)
    assert not (world.games / "two").exists()
    assert "no Docker network `gamebot-test-vpn`" in s.vpn_problem()

    net = client.networks.create("gamebot-test-vpn")
    try:
        s.start("one")
        assert network("one") == vpn and (world.games / "one/save").read_text() == "world"
        assert set(client.containers.get("GameBot-one").ports) and s.find("one").running
        same = client.containers.get("GameBot-one").id
        s.restart("one")
        assert client.containers.get("GameBot-one").id == same
        s.stop("one")

        s.create("sometimes", "three", ALICE)
        assert network("three")[2] == ["bridge"]  # not in the list, so nothing to hide
        s.configure("three", ALICE, True, {"SHOW": "2"})
        assert network("three") == vpn
        s.configure("three", ALICE, True, {"SHOW": "-"})
        assert network("three")[1:] == ([], ["bridge"])

        world.path.write_text(LISTED + "\n\n")  # the admin no longer wants the VPN
        s = world()
        s.stop("three")
        s.start("one")
        assert network("one")[1:] == ([], ["bridge"])
    finally:
        for c in client.containers.list(all=True, filters={"network": "gamebot-test-vpn"}):
            c.remove(force=True)
        net.remove()


def test_vpn_is_compared_with_our_own_address(world, client, monkeypatch):
    world.path.write_text(LISTED + "\nvpn: {network: gamebot-test-vpn2}\n")
    s = world()
    net = client.networks.create("gamebot-test-vpn2")
    try:
        monkeypatch.setattr("servers.urllib.request.urlopen", lambda url, timeout: io.BytesIO(b"198.51.100.7"))
        monkeypatch.setattr("servers.find_own_container", lambda c: SimpleNamespace(image=SimpleNamespace(id="me")))
        for there, why in (
            ("198.51.100.7\n", "is not a VPN"),
            ("203.0.113.9\n", None),
            ("Traceback ...\nURLError: timed out\n", "does not reach the internet"),
        ):
            def helper(image, command, volumes, network, dns, there=there):
                assert (image, network, dns) == ("me", "gamebot-test-vpn2", ["8.8.8.8"])
                return there

            monkeypatch.setattr(s, "_helper", helper)
            found = s.vpn_problem()
            assert found is None if why is None else why in found
    finally:
        net.remove()


TUNNEL = CONFIG.replace('39571: ""', '"39580-39582": "play1.example.com:29928"') + r"""
  told:
    label: Game that is told its address
    image: busybox:1
    data: /data
    ports: 7777,7779
    port_pool: small
    memory: 64m
    same_ports: true
    env: {HOST_IP: '{{PUBLIC_IP}}'}
    how_to_join: 'Type `{{PUBLIC_IP}}`.'
  hidden:
    label: Game with a list of its own
    image: busybox:1
    data: /data
    port: 7777
    port_pool: small
    memory: 64m
    listed: SHOW
    list_hosts: [list.example.com]
    options: {SHOW: {label: Show, choices: {'-': 'No', 1: 'Yes'}}}
"""


def test_games_are_told_the_address_of_the_tunnel(world, client, monkeypatch):
    known = {"play1.example.com": ["192.168.1.5", "8.8.4.4"]}

    def look_up(host, *_):
        if host not in known:
            raise socket.gaierror("unknown")
        return [(2, 1, 6, "", (ip, 0)) for ip in known[host]]

    monkeypatch.setattr("servers.socket.getaddrinfo", look_up)
    world.path.write_text(TUNNEL)
    s = world()
    one = s.create("told", "one", ALICE)
    assert env_of(client, "GameBot-one")["HOST_IP"] == "8.8.4.4"  # never one of the home network
    assert s.how_to_join(one) == "Type `8.8.4.4:29928`."
    same = one.container_id
    s.restart("one")
    assert s.find("one").container_id == same
    known.clear()
    s.restart("one")  # no answer now, so what it has stays
    assert s.find("one").container_id == same and s.how_to_join(one) == "Type `play1.example.com:29928`."
    known["play1.example.com"] = ["1.0.0.1"]
    s.restart("one")
    assert env_of(client, "GameBot-one")["HOST_IP"] == "1.0.0.1"
    s.delete("one", ALICE, True)
    known.clear()
    s.create("told", "two", ALICE)
    assert "HOST_IP" not in env_of(client, "GameBot-two")  # the game then looks for its own


def test_hidden_games_cannot_reach_their_list(world, client):
    world.path.write_text(TUNNEL.replace("    list_hosts: [list.example.com]\n", ""))
    s = world()
    s.create("hidden", "one", ALICE)

    def hosts():
        return client.containers.get("GameBot-one").attrs["HostConfig"]["ExtraHosts"] or []

    assert hosts() == []
    world.path.write_text(TUNNEL)
    s = world()
    s.restart("one")  # from before the bot knew about the list
    assert hosts() == ["list.example.com:127.0.0.1"]
    assert b"127.0.0.1" in client.containers.get("GameBot-one").exec_run("cat /etc/hosts | grep list.example.com").output
    same = s.find("one").container_id
    s.restart("one")
    assert s.find("one").container_id == same
    s.configure("one", ALICE, True, {"SHOW": "1"})
    assert hosts() == []
    wrong = parse_config(POOLS, None, {"g.yml": GAME + "list_hosts: ['a b']"}).problems["g.yml"]
    assert "not the name of a server" in wrong


def test_conan_is_hidden_and_dragonwilds_shows_the_tunnel():
    found = parse_config(POOLS).templates
    conan, wilds = found["conan-exiles"], found["dragonwilds"]
    assert Servers._is_listed(conan, conan.clean({"PASSWORD": "abcd", "ADMIN_PASSWORD": "abcde"})) is False
    assert next(o for o in conan.options if o.key == "LISTED").admin_only and conan.list_hosts
    assert wilds.env["EOS_OVERRIDE_HOST_IP"] == mod.PUBLIC_IP


def test_vpn_settings():
    assert parse_config(POOLS).vpn is None
    assert parse_config(POOLS + "\nvpn: {network: wg0}\n").vpn == mod.Vpn("wg0", "8.8.8.8")
    for wrong in ("wg0", "{network: host}", "{network: bridge}", "{dns: 8.8.8.8}", "{network: 'container:x'}", "{network: wg0, dns: here}", "{net: wg0}"):
        with pytest.raises(ValueError):
            parse_config(POOLS + f"\nvpn: {wrong}\n")
    always = {k for k, t in parse_config(POOLS).templates.items() if t.listed is True}
    assert always == {"space-engineers", "dragonwilds", "colony-survival"}
    assert "listed must be" in parse_config(POOLS, None, {"g.yml": GAME + "listed: NOPE"}).problems["g.yml"]


def test_mod_lists_from_the_workshop(world, client):
    world.path.write_text(MODDED.replace('39571: ""', '"39580-39582": row'))
    s = world()
    links = "https://steam.example/?id=111111&searchtext=a b".replace(" b", "") + "\nhttps://steam.example/?x=1&id=222222 333333"
    s.create("modded", "one", ALICE, raw={"IDS": links})
    assert env_of(client, "GameBot-one")["IDS"] == "111111;222222;333333"
    cfg, sbc = world.games / "one/data/cfg.xml", world.games / "one/data/worlds/one.sbc"
    assert "<Mods><id>111111</id><id>222222</id><id>333333</id></Mods>" in cfg.read_text()
    assert not sbc.exists()  # the game makes it when it stops for the first time
    began = client.containers.get("GameBot-one").attrs["State"]["StartedAt"]
    assert s.finish_first_start(s.find("one"))
    assert client.containers.get("GameBot-one").attrs["State"]["StartedAt"] != began
    sbc.parent.mkdir()
    sbc.write_text("<w>\n<Mods />\n<Name>x</Name><Size>9</Size></w>")
    assert s.finish_first_start(s.find("one"))  # the world is there now, so it starts once more
    assert "<Mods><Mod>111111</Mod><Mod>222222</Mod><Mod>333333</Mod></Mods>\n<Name>x" in sbc.read_text()
    assert "<Size>9<" in sbc.read_text()  # nobody changed that answer
    sbc.write_text(sbc.read_text().replace("<Mod>1", "<Mod a='b'>1"))  # the game has its own way to write it
    assert not s.finish_first_start(s.find("one")) and s.find("one").running
    s.configure("one", ALICE, False, {"SIZE": "5"})
    assert "<Size>5<" in sbc.read_text() and "<Mod a='b'>1" in sbc.read_text()
    s.configure("one", ALICE, False, {"IDS": ""})
    assert "<Mods></Mods>" in sbc.read_text() and "<Mods></Mods>" in cfg.read_text()
    sbc.write_text("<w><Mods>\n<Mod>by hand</Mod>\n</Mods></w>")
    s.restart("one")
    assert "by hand" in sbc.read_text()  # nothing on the form, so the admin's own list stays
    sbc.unlink()
    sbc.symlink_to("/etc/hostname")
    s.configure("one", ALICE, False, {"IDS": "444444"})
    assert sbc.is_symlink() and s.find("one").running
    with pytest.raises(BotError, match="recognise"):
        s.configure("one", ALICE, False, {"IDS": "https://evil.example/?id=111111"})


def test_what_the_log_says_about_a_failed_start(world, client):
    world.path.write_text(MODDED.replace('39571: ""', '"39580-39582": row'))
    s = world()
    one = s.create("modded", "one", ALICE)
    assert s.trouble(one) is None
    client.containers.get("GameBot-one").exec_run(["sh", "-c", "echo mod 12 is too old > /proc/1/fd/1; echo mod 7 is too old > /proc/1/fd/1"])
    time.sleep(1)
    assert s.trouble(one) == "These are too old: 12, 7."


def test_new_questions_do_not_undo_what_the_admin_did(world, client):
    """A game file can get more options in an update of the bot."""
    old = FILES.replace("        Players={{PLAYERS}}\n", "").replace("      PLAYERS: {label: Players, default: 8}\n", "")
    world.path.write_text(old)
    s = world()
    s.create("configured", "one", ALICE)
    ini = world.games / "one/world/cfg/Game.ini"
    ini.write_text(ini.read_text() + "Players=40\n")
    world.path.write_text(FILES)
    s.configure("one", ALICE, False, {"PASSWORD": "x"})
    assert "Players=40\n" in ini.read_text() and "PLAYERS" not in json.loads(s.find("one").values)
    s.configure("one", ALICE, False, {"PLAYERS": "9"})
    assert "Players=9\n" in ini.read_text()


def test_more_pages_of_the_form():
    options = "options: {" + ", ".join(f"A{n}: {{more: {str(n > 5).lower()}}}" for n in range(1, 16)) + "}"
    cfg = parse_config(POOLS, None, {"g.yml": GAME + options})
    assert [o.more for o in cfg.templates["g"].options] == [False] * 5 + [True] * 10
    for wrong, why in (
        (options.replace("A5: {more: false}", "A5: {more: true}"), "5 options at most"),
        (options.replace("A6: {more: true}", "A6: {more: false}"), "5 options at most"),
        ("options: {" + ", ".join(f"A{n}: {{}}" for n in range(6)) + "}", "5 options at most"),
        ("options: {A: {more: true, required: true}}", "cannot be required"),
    ):
        assert why in parse_config(POOLS, None, {"g.yml": GAME + wrong}).problems["g.yml"]


def test_choice_that_stands_for_nothing():
    t = parse_config(POOLS).templates["valheim"]
    values = t.clean({"SERVER_PASS": "secret", "RAIDS": "none"})
    args = game_files.fill_env(t.env["SERVER_ARGS"], Servers._answers(t, "one", values, (2456, 2457)))
    assert args == "-preset normal -modifier raids none"
    core = parse_config(POOLS).templates["core-keeper"]
    season = next(o for o in core.options if o.key == "SEASON")
    assert season.env("-") == {} and season.env("3") == {"SEASON": "3"}


def test_settings_in_a_token():
    t = parse_config(POOLS).templates["vintage-story"]
    for seed, world in (("", {}), ("42", {"Seed": "42"})):
        values = t.clean({"SEED": seed, "PVP": "false"})
        token = game_files.fill_env(t.env["VS_CONFIG_TOKEN"], Servers._answers(t, "one", values, (1,)))
        found = json.loads(base64.urlsafe_b64decode(token.removeprefix("v2.") + "=="))
        assert found["world"] == world and found["server"] == {"AllowPvP": False}
    token = game_files.fill_env(t.env["VS_CONFIG_TOKEN"], Servers._answers(t, "one", t.clean({"ADMIN": "Some_One"}), (1,)))
    found = json.loads(base64.urlsafe_b64decode(token.removeprefix("v2.") + "=="))
    assert found["server"] == {"AllowPvP": True, "StartupCommands": "/op Some_One"}


WORKSHOP = CONFIG + r"""
  shop:
    label: Game with a workshop
    image: busybox:1
    data: {/data: world, /data/inner/Mods: 'mods:ro'}
    port: 7777
    port_pool: small
    memory: 64m
    mods: {folder: mods, files: [.zip], unzip: Manifest.json, workshop: {from: MODS, app: 77, steamcmd: /bin/steam}}
    options:
      MODS: {label: Mods, links: {'(?:https://steam\.example/\?id=)?(\d{6})': MODS}, with_required: true}
"""


def test_mods_from_the_workshop(world, client, monkeypatch):
    needs = {"111111": ["222222"], "222222": ["333333", "111111"]}
    times = {"111111": 1, "222222": 1, "333333": 1, "444444": 1}
    monkeypatch.setattr("steam._needs", lambda item: needs.get(item, []))
    monkeypatch.setattr(
        "steam._details",
        lambda items: [{"publishedfileid": i, "result": 1, "title": f"Mod: {i[0]}!", "time_updated": times[i]} for i in items if i in times],
    )
    world.path.write_text(WORKSHOP)
    s = world()
    runs = []

    def steamcmd(image, command, volumes):
        (host, _), = volumes.items()
        assert image == "busybox:1" and Path(host).parent == world.games / "_downloads"
        wanted = [command[n + 2] for n, x in enumerate(command) if x == "+workshop_download_item"]
        assert all(command[n + 1] == "77" for n, x in enumerate(command) if x == "+workshop_download_item")
        runs.append(wanted)
        for item in wanted:
            if item != "444444":  # Steam refuses that one
                folder = Path(host) / "steamapps/workshop/content/77" / item
                folder.mkdir(parents=True)
                (folder / "Manifest.json").write_text(str(times[item]))
        return "log"

    monkeypatch.setattr(s, "_helper", steamcmd)
    made = s.create("shop", "one", ALICE, raw={"MODS": "https://steam.example/?id=111111"})
    assert json.loads(made.values)["MODS"] == "333333\n222222\n111111"  # with what it needs, in order
    assert s.mods("one") == ["Mod_1-111111", "Mod_2-222222", "Mod_3-333333"] and runs == [["333333", "222222", "111111"]]
    path = world.games / "one/mods/Mod_1-111111/Manifest.json"
    assert (path.stat().st_uid, path.stat().st_gid) == (99, 100) and not any((world.games / "_downloads").iterdir())
    c = client.containers.get("GameBot-one")
    assert c.exec_run("busybox rm -rf /data/inner/Mods").exit_code and len(s.mods("one")) == 3  # the image cannot empty it
    assert c.exec_run("cat /data/inner/Mods/Mod_1-111111/Manifest.json").output == b"1"

    times["222222"] = 2
    changed = s.configure("one", ALICE, False, {"MODS": "222222\n111111"})  # 3 was taken off on purpose
    assert json.loads(changed.values)["MODS"] == "222222\n111111" and runs[1:] == [["222222"]]
    assert s.mods("one") == ["Mod_1-111111", "Mod_2-222222"]
    for bad, why in (("444444", "did not give the mod Mod_4"), ("555555", "does not know")):
        with pytest.raises(BotError, match=why):
            s.configure("one", ALICE, False, {"MODS": f"111111\n{bad}"})
    assert s.mods("one") == ["Mod_1-111111", "Mod_2-222222"] and s.find("one").running
    assert not any((world.games / "_downloads").iterdir())


def test_workshop_downloads_run_in_a_helper(world, client):
    s = world()
    folder = world.games / "_downloads/x"
    folder.mkdir(parents=True)
    output = s._helper("busybox:1", ["busybox", "touch", "/work/done"], {str(folder): {"bind": "/work", "mode": "rw"}})
    assert output == "" and (folder / "done").exists() and helpers(client) == []


def test_required_items_from_the_page(monkeypatch):
    page = """<div class="requiredItemsContainer" id="RequiredItems">
      <a href="https://steamcommunity.com/workshop/filedetails/?id=222222" target="_blank"><div class="requiredItem">B</div></a>
      </div></div>  <!-- created by --> <a href="https://steamcommunity.com/sharedfiles/filedetails/?id=999999">more by this author</a>"""
    pages = {"111111": page, "222222": "nothing"}
    monkeypatch.setattr("steam.urllib.request.urlopen", lambda r, timeout: Page(pages[r.full_url[-6:]].encode()))
    assert steam.required(["111111", "222222"]) == ["222222", "111111"]


SWITCHED = CONFIG + r"""
  switched:
    label: Game that wants mods switched on
    image: busybox:1
    data: /data
    port: 7777
    port_pool: small
    memory: 64m
    mods: {folder: mods, files: [.zip], unzip: modInfo.json, names_in: {file: '/data/{{NAME}}/world.json', list: Entries}}
  flat:
    label: Game that wants files
    image: busybox:1
    data: {/data: server, /data/Paks/~mods: mods}
    port: 7778
    port_pool: small
    memory: 64m
    mods: {folder: mods, files: [.pak, .zip], flat: true}
"""


def test_uploaded_mods_are_switched_on(world):
    world.path.write_text(SWITCHED)
    s = world()
    s.create("switched", "one", ALICE)
    s.save_mod("one", ALICE, True, "a.zip", zipped({"123/modInfo.json": '\ufeff[{"name": "First Mod"}]'}))
    s.save_mod("one", ALICE, True, "b.zip", zipped({"modinfo.JSON": '{"Name": "Second"}'}))
    s.restart("one")  # there is no world yet
    file = world.games / "one/one/world.json"
    file.parent.mkdir()
    file.write_text('{"DisplayName": "é", "Entries": [{"ModName": "Second", "Enabled": false, "WorkshopID": 5}, {"ModName": "Gone"}]}')
    s.restart("one")
    first = {"ModName": "First Mod", "ModVersionLastKnown": "---", "Enabled": True}
    second = {"ModName": "Second", "Enabled": False, "WorkshopID": 5}  # switched off by hand, so it stays off
    assert json.loads(file.read_text()) == {"DisplayName": "é", "Entries": [second, first]}
    s.remove_mod("one", ALICE, True, "123")
    s.restart("one")
    assert json.loads(file.read_text())["Entries"] == [second]


def test_mods_without_folders(world):
    world.path.write_text(SWITCHED)
    s = world()
    s.create("flat", "two", ALICE)
    assert s.save_mod("two", ALICE, True, "m.zip", zipped({"a/b/x_P.pak": "1", "a/readme.txt": ""})) == "x_P.pak"
    assert s.save_mod("two", ALICE, True, "y.pak", b"any") == "y.pak"
    assert s.mods("two") == ["x_P.pak", "y.pak"] and (world.games / "two/mods/x_P.pak").read_text() == "1"
    with pytest.raises(BotError, match="no .pak files"):
        s.save_mod("two", ALICE, True, "m.zip", zipped({"dll/main.dll": ""}))


def test_older_servers_get_the_mods_folder(world, client):
    before = SWITCHED.replace("data: {/data: server, /data/Paks/~mods: mods}", "data: {/data: server}")
    before = before.replace("    mods: {folder: mods, files: [.pak, .zip], flat: true}\n", "")
    assert "Paks" not in before and "flat: true" not in before
    world.path.write_text(before)
    s = world()
    s.create("flat", "one", ALICE)
    (world.games / "one/server/save").write_text("world")
    world.path.write_text(SWITCHED)
    s = world()
    s.save_mod("one", ALICE, True, "y.pak", b"any")
    s.restart("one")
    c = client.containers.get("GameBot-one")
    assert c.exec_run("cat /data/Paks/~mods/y.pak /data/save").output == b"anyworld"
    s.restart("one")
    assert client.containers.get("GameBot-one").id == c.id  # only once
    assert len(client.containers.list(all=True, filters={"name": "GameBot-one"})) == 1


class Page(io.BytesIO):
    status = 200


def test_zomboid_mod_names_are_looked_up(monkeypatch):
    about = {
        "111111": "[h1]Cool[/h1]\r\nWorkshop ID: 111111\r\nMod ID: cool\r\nMod ID: cool_extra",
        "222222": "[b]Mod ID:[/b] Other Mod",
        "333333": "no name here",
    }

    def answer(url, data, timeout):
        items = [v for k, (v,) in parse_qs(data.decode()).items() if k.startswith("publishedfileids")]
        found = [{"publishedfileid": i, "description": about[i]} for i in items]
        return Page(json.dumps({"response": {"publishedfiledetails": found}}).encode())

    monkeypatch.setattr("steam.urllib.request.urlopen", answer)
    monkeypatch.setattr("steam._needs", lambda item: [])
    t = parse_config(POOLS).templates["project-zomboid"]
    first = t.clean({"ADMINPASSWORD": "secret", "WORKSHOP_IDS": "111111\n333333"})
    first = Servers._with_mod_names(t, first, {})
    assert first["MOD_IDS"] == r"\cool;\cool_extra"
    first["MOD_IDS"] = r"\cool;\by_hand"  # somebody corrects it
    second = Servers._with_mod_names(t, {**first, "WORKSHOP_IDS": "111111\n222222"}, first)
    assert second["MOD_IDS"] == r"\cool;\by_hand;\Other Mod"
    third = Servers._with_mod_names(t, {**second, "WORKSHOP_IDS": "222222"}, second)
    assert third["MOD_IDS"] == r"\by_hand;\Other Mod"

    def silent(*_, **__):
        raise OSError("offline")

    monkeypatch.setattr("steam.urllib.request.urlopen", silent)
    assert Servers._with_mod_names(t, {**third, "WORKSHOP_IDS": "111111"}, third)["MOD_IDS"] == third["MOD_IDS"]


THUNDER = CONFIG + r"""
  linked:
    label: Game with links
    image: busybox:1
    data: /data
    port: 7777
    port_pool: small
    memory: 64m
    mods: {folder: plugins, files: [.dll, .zip], unzip: true, thunderstore: MODS, leave_out: [base-Loader]}
    options:
      MODS: {label: Mods, links: {'https://thunderstore\.io/p/(\w+/\w+)(?:/(\d+\.\d+\.\d+))?/?': MODS}}
"""


def test_mods_from_thunderstore(world, monkeypatch):
    shop = {"a/One": ("1.0.0", ["base-Loader-5.0.0", "b-Two-0.9.0"]), "b/Two": ("2.0.0", ["a-One-1.0.0"]), "c/Big": ("1.0.0", [])}
    downloads = []

    def answer(request, timeout):
        assert request.full_url.startswith("https://thunderstore.io/")
        path = request.full_url.split("/package/")[1].strip("/").split("/")
        if path[0] == "download":
            downloads.append("-".join(path[1:]))
            return Page(zipped({"manifest.json": "{}", f"plugins/{path[2]}.dll": path[3]}))
        if "/".join(path[:2]) not in shop:
            raise urllib.error.HTTPError(request.full_url, 404, "", {}, None)
        version, needs = shop["/".join(path[:2])]
        version = path[2] if len(path) > 2 else version
        link = f"https://thunderstore.io/package/download/{path[0]}/{path[1]}/{version}/"
        found = {"version_number": version, "download_url": link, "dependencies": needs}
        return Page(json.dumps(found if len(path) > 2 else {"latest": found}).encode())

    monkeypatch.setattr("thunderstore.urllib.request.urlopen", answer)
    world.path.write_text(THUNDER)
    s = world()
    s.create("linked", "one", ALICE, raw={"MODS": "https://thunderstore.io/p/a/One/"})
    top = world.games / "one/plugins"
    assert s.mods("one") == ["a-One", "b-Two"] and (top / "b-Two/plugins/Two.dll").read_text() == "2.0.0"
    s.save_mod("one", ALICE, True, "mine.dll", b"MZ")
    s.configure("one", ALICE, False, {"MODS": "https://thunderstore.io/p/c/Big/\nhttps://thunderstore.io/p/b/Two/2.0.0"})
    assert s.mods("one") == ["a-One", "b-Two", "c-Big", "mine.dll"]
    assert downloads == ["a-One-1.0.0", "b-Two-2.0.0", "c-Big-1.0.0"]  # only what was missing
    s.configure("one", ALICE, False, {"MODS": "https://thunderstore.io/p/c/Big/1.2.3"})
    assert s.mods("one") == ["c-Big", "mine.dll"] and (top / "c-Big/plugins/Big.dll").read_text() == "1.2.3"
    with pytest.raises(BotError, match="not on Thunderstore"):
        s.configure("one", ALICE, False, {"MODS": "https://thunderstore.io/p/x/Gone/"})
    assert s.mods("one") == ["c-Big", "mine.dll"] and s.find("one").running
    s.configure("one", ALICE, False, {"MODS": ""})
    assert s.mods("one") == ["mine.dll"]
    with pytest.raises(BotError, match="not on Thunderstore"):
        s.create("linked", "two", ALICE, raw={"MODS": "https://thunderstore.io/p/x/Gone/"})
    assert not (world.games / "two").exists()


def zipped(files, link=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
        if link:
            info = zipfile.ZipInfo(link)
            info.external_attr = 0o120777 << 16
            z.writestr(info, "/etc/passwd")
    return data.getvalue()


def test_zipped_mods_are_unpacked(world):
    world.path.write_text(MODDED.replace('39571: ""', '"39580-39582": row'))
    s = world()
    s.create("modded", "one", ALICE)
    top = world.games / "one/data/sub/Mods"
    pack = {"Pack 1.2/A/Info.xml": "a", "Pack 1.2/A/Config/x.xml": "x", "Pack 1.2/A/deep/Info.xml": "", "Pack 1.2/B/info.XML": "b", "Pack 1.2/readme.txt": ""}
    assert s.save_mod("one", ALICE, True, "pack.zip", zipped(pack)) == "A, B"
    assert (top / "A/Config/x.xml").read_text() == "x" and (top / "A/deep/Info.xml").exists()
    assert not list(top.rglob("readme.txt")) and (top / "A/Config/x.xml").stat().st_uid == 99
    assert s.save_mod("one", ALICE, True, "Solo.zip", zipped({"Info.xml": "1", "old.txt": ""})) == "Solo"
    assert s.save_mod("one", ALICE, True, "Solo.zip", zipped({"Info.xml": "2"})) == "Solo"  # a new version
    assert not (top / "Solo/old.txt").exists() and (top / "Solo/Info.xml").read_text() == "2"
    assert s.save_mod("one", ALICE, True, "code.dll", b"MZ..") == "code.dll"
    assert s.mods("one") == ["A", "B", "code.dll", "Solo"]
    s.remove_mod("one", ALICE, True, "A")
    s.remove_mod("one", ALICE, True, "code.dll")
    assert s.mods("one") == ["B", "Solo"] and not (top / "A").exists()


@pytest.mark.parametrize(
    "content,why",
    [
        (zipped({"x.txt": ""}), "no `Info.xml`"),
        (zipped({"../Info.xml": ""}), "not allowed"),
        (zipped({"/etc/Info.xml": ""}), "not allowed"),
        (zipped({"a/..\\..\\Info.xml": ""}), "not allowed"),
        (zipped({"a/Info.xml": ""}, link="a/link"), "not allowed"),
        (b"PK but not really", "damaged"),
        (b"MZ", "not a mod file"),
    ],
)
def test_bad_zips_change_nothing(world, content, why):
    world.path.write_text(MODDED.replace('39571: ""', '"39580-39582": row'))
    s = world()
    s.create("modded", "one", ALICE)
    with pytest.raises(BotError, match=why):
        s.save_mod("one", ALICE, True, "m.zip", content)
    assert s.mods("one") == []


def test_zips_never_leave_the_server(world, tmp_path):
    world.path.write_text(MODDED.replace('39571: ""', '"39580-39582": row'))
    s = world()
    s.create("modded", "one", ALICE)
    outside = tmp_path / "outside"
    (outside / "Mods").mkdir(parents=True)
    (world.games / "one/data/sub").symlink_to(outside)
    with pytest.raises(BotError, match="not usable"):
        s.save_mod("one", ALICE, True, "m.zip", zipped({"Info.xml": ""}))
    assert not list((outside / "Mods").iterdir())


def test_games_are_told_to_save_before_every_stop(world, store):
    world.path.write_text(FILES)
    s = world()
    s.create("configured", "one", ALICE)
    saved = world.games / "one/world/log"
    s.restart("one")
    assert saved.read_text() == "saved\n" and s.find("one").running
    s.configure("one", ALICE, False, {"PLAYERS": "3"})
    store(s).make_for("one", ALICE, False)
    s.stop("one")
    assert saved.read_text() == "saved\n" * 4 and not s.find("one").running


def test_a_game_that_ends_by_itself_is_not_started_again(world, client):
    world.path.write_text(FILES.replace("before_stop: [", 'before_stop: ["busybox kill -9 -1", "busybox kill -TERM 1", '))
    s = world()
    s.create("configured", "one", ALICE)

    def policy():
        return client.containers.get("GameBot-one").attrs["HostConfig"]["RestartPolicy"]["Name"]

    assert policy() == "unless-stopped"
    s.stop("one")
    time.sleep(2)
    assert not s.find("one").running and policy() == "no"
    s.start("one")
    assert s.find("one").running and policy() == "unless-stopped"


def test_a_line_that_the_game_left_out_comes_back_in_its_place():
    text = "[A]\nName={{NAME}}\nPassword={{P}}\n[B]\nX={{X}}\n"
    now = "[Z]\nq=1\n[A]\nName=one\n[B]\nX=1\n"
    old, new = {"NAME": "one", "P": "", "X": "1"}, {"NAME": "one", "P": "s", "X": "1"}
    assert game_files.changed_text("a.ini", text, new, old, now) == "[Z]\nq=1\n[A]\nName=one\nPassword=s\n[B]\nX=1\n"
    assert game_files.changed_text("a.ini", text, new, old, "") == "[A]\nName=one\nPassword=s\n[B]\nX=1\n"
    assert game_files.changed_text("a.ini", text, new, new, now) == now


def test_space_engineers_password():
    text = "{{P:hash}}\n{{P:salt}}"
    made, salt = game_files.new_text("a.cfg", text, {"P": "geheim"}).split("\n")
    wanted = hashlib.pbkdf2_hmac("sha1", b"geheim", base64.b64decode(salt), 10_000, 20)
    assert base64.b64decode(made) == wanted and len(base64.b64decode(salt)) == 16
    assert game_files.new_text("a.cfg", text, {"P": ""}) == "\n"


def test_settings_files_never_follow_links(world, tmp_path):
    world.path.write_text(FILES)
    s = world()
    s.create("configured", "one", ALICE)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "Game.ini").write_text("Password=\n")
    cfg = world.games / "one/world/cfg"
    change = {"PASSWORD": "new"}
    (cfg / "Game.ini").unlink()
    (cfg / "Game.ini").symlink_to(secret / "Game.ini")
    with pytest.raises(BotError, match="nothing was changed"):
        s.configure("one", ALICE, False, change)
    (cfg / "Game.ini").unlink()
    cfg.rmdir()
    cfg.symlink_to(secret)
    with pytest.raises(BotError, match="nothing was changed"):
        s.configure("one", ALICE, False, change)
    assert (secret / "Game.ini").read_text() == "Password=\n"
    assert s.find("one").running and json.loads(s.find("one").values)["PASSWORD"] == ""


def test_game_with_a_code_needs_no_port(world, client):
    world.path.write_text(FILES)
    s = world()
    one, two = s.create("coded", "one", ALICE), s.create("coded", "two", ALICE, port="39570")
    assert one.running and two.running and one.by_code and one.address != two.address
    assert re.fullmatch(r"[A-Za-z2-9]{20}", one.address) and not set("YyxO0") & set(one.address)
    assert env_of(client, "GameBot-one")["GAME_ID"] == one.address and one.ports == frozenset()
    after = s.configure("one", ALICE, False, {"MODE": "b"})
    assert after.address == one.address and after.running
    s.stop("one")
    s.start("one")
    assert s.find("one").address == one.address


@pytest.mark.parametrize(
    "text,why",
    [
        ("files: {/etc/passwd: a}", "not inside a data folder"),
        ("files: {/d/../x: a}", "not inside a data folder"),
        ("files: {/d/a: '{{NOPE}}'}", "uses NOPE"),
        ("owner: root", "owner has to be numbers"),
        ("mods: {folder: a/../b, files: [.x]}", "is not a folder"),
    ],
)
def test_mistakes_in_the_new_settings(text, why):
    cfg = parse_config(POOLS, None, {"g.yml": GAME + text})
    assert why in cfg.problems["g.yml"]


def test_broken_docker_version_is_reported(world, monkeypatch):
    s = world()
    monkeypatch.setattr(s.client, "version", lambda: {"Version": "29.4.2"})
    assert "Update" in s.docker_problem()
    monkeypatch.setattr(s.client, "version", lambda: {"Version": "29.4.3"})
    assert s.docker_problem() is None


def test_a_game_gets_its_usual_port_if_it_is_free(world):
    world.path.write_text(FILES.replace("39571: \"\"", "39571: \"\", 39572-39573: \"\", 7777: \"usual\""))
    s = world(max_running=20)
    assert s.create("configured", "one", ALICE).address == "usual"


# ---------------------------------------------------------------- /setup


def test_setup_wins_over_the_config_file(world, tmp_path):
    world.path.write_text(CONFIG)
    settings = Settings(tmp_path / "settings.json", {"player_role": 5, "max_running": 3})
    config = ConfigFile(world.path, settings.overlay)
    assert config.get().pools["small"] == {(39570,): "a.example:1", (39571,): ""}
    settings.save(ports={"40001": "x.example"}, share_ports=True, existing={"my-box": "y"}, player_role=7)
    cfg = config.get()
    assert cfg.pools["small"] == cfg.pools["minecraft"] == {(40001,): "x.example"}
    assert cfg.share_ports and cfg.existing == {"my-box": "y"} and "vintage-story" in cfg.templates
    again = Settings(tmp_path / "settings.json", {"player_role": 5, "max_running": 3})
    assert (again.get("player_role"), again.get("max_running")) == (7, 3)
    assert (tmp_path / "settings.json").stat().st_mode & 0o777 == 0o600
    settings.save(ports=None, share_ports=None, existing=None)  # cleared: the file counts again
    assert config.get().pools["small"] == {(39570,): "a.example:1", (39571,): ""}
    assert not config.get().share_ports and list(config.get().existing) == ["gbtest-allowed"]


def test_the_bot_itself_can_never_be_listed(world, client):
    me = client.containers.run(
        "busybox:1", name="gbtest-me", labels={"gamebot.self": "true"}, detach=True, tty=True, stdin_open=True
    )
    world.path.write_text(CONFIG.replace("gbtest-allowed", "gbtest-me"))
    s = world()
    assert s.list() == []
    with pytest.raises(BotError):
        s.stop("gbtest-me")
    me.remove(force=True)


# ---------------------------------------------------------------- backups


def put(world, name, text, file="level.dat"):
    path = world.games / name / file
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    os.chown(path, 99, 100)
    return path


def helpers(client):
    return client.containers.list(all=True, filters={"label": "gamebot.helper=true"})


def test_backup_and_restore_while_running(world, client, store):
    s = world()
    b = store(s)
    before = s.create("fake", "one", ALICE)
    put(world, "one", "good")
    put(world, "one", "noise", "logs/latest.log")
    server, made, remark = b.make_for("one", ALICE, False)
    assert server.name == "one" and made.size > 0 and remark == ""
    now = s.find("one")
    assert now.running and now.container_id == before.container_id  # it was never stopped
    assert not (world.games / "one" / "paused").exists()  # saving is on again

    put(world, "one", "ruined")
    put(world, "one", "new", "later.txt")
    server, remark = b.restore("one", ALICE, False, made.file)
    assert remark == "" and s.find("one").running
    world_file = world.games / "one" / "level.dat"
    assert world_file.read_text() == "good" and (world_file.stat().st_uid, world_file.stat().st_gid) == (99, 100)
    assert not (world.games / "one" / "later.txt").exists()
    assert (world.games / "one" / "logs" / "latest.log").exists()  # not in the backup, so left alone
    kept = list((world.games / "_deleted").glob("one-before-restore-*/level.dat"))
    assert [k.read_text() for k in kept] == ["ruined"]
    seen = client.containers.get("GameBot-one").exec_run("cat /data/level.dat").output
    assert seen == b"good"  # the game sees the restored files
    assert helpers(client) == []


def test_game_that_cannot_pause_is_stopped_for_the_backup(world, client, store):
    s = world()
    b = store(s)
    s.create("slow", "one", ALICE)
    client.containers.get("GameBot-one").exec_run(["sh", "-c", "echo game is ready > /proc/1/fd/1"])
    time.sleep(1.5)
    first = client.containers.get("GameBot-one").attrs["State"]["StartedAt"]
    b.make_for("one", ALICE, False)
    after = client.containers.get("GameBot-one").attrs["State"]
    assert after["Running"] and after["StartedAt"] != first


def test_backup_rights_and_names(world, store):
    s = world()
    b = store(s)
    s.create("fake", "one", ALICE)
    _, made, _ = b.make_for("one", BOB, True)
    for call in (
        lambda: b.make_for("one", BOB, False),
        lambda: b.list_for("one", BOB, False),
        lambda: b.restore("one", BOB, False, made.file),
    ):
        with pytest.raises(BotError, match="Only the person"):
            call()
    with pytest.raises(BotError, match="did not make"):
        b.make_for("gbtest-allowed", ALICE, True)
    for bad in ("../../config.yml", "nope.tar.gz", ""):
        with pytest.raises(BotError, match="does not exist"):
            b.restore("one", ALICE, False, bad)


def test_only_the_newest_backups_are_kept(world, store):
    world.path.write_text("backups: {keep: 2}" + CONFIG)
    s = world()
    b = store(s)
    s.create("fake", "one", ALICE)
    files = []
    for _ in range(3):
        files.append(b.make("one")[1].file)
        time.sleep(1.1)
    assert [x.file for x in b.list("one")] == files[:0:-1]


def test_nobody_can_interfere_with_a_backup(world, store):
    s = world()
    s.create("fake", "one", ALICE)
    with s.working("one", "backed up"):
        for call in (
            lambda: s.stop("one"),
            lambda: s.start("one"),
            lambda: s.restart("one"),
            lambda: s.delete("one", ALICE, True),
            lambda: s.configure("one", ALICE, True, {}),
            lambda: s.save_mod("one", ALICE, True, "a.jar", JAR),
            lambda: store(s).make("one"),
        ):
            with pytest.raises(BotError, match="is being backed up"):
                call()
    s.stop("one")


def test_failed_restore_puts_the_files_back(world, client, store):
    s = world()
    b = store(s)
    s.create("fake", "one", ALICE)
    put(world, "one", "current")
    _, made, _ = b.make("one")
    (world.games / "_backups" / "one" / made.file).write_bytes(b"not an archive")
    with pytest.raises(BotError):
        b.restore("one", ALICE, False, made.file)
    assert (world.games / "one" / "level.dat").read_text() == "current" and s.find("one").running
    assert helpers(client) == [] and s.busy == {}


def test_backup_does_not_follow_links_out_of_the_server(world, client, store, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    s = world()
    b = store(s)
    s.create("fake", "one", ALICE)
    (world.games / "one" / "link").symlink_to(secret)
    _, made, _ = b.make("one")
    import tarfile

    with tarfile.open(world.games / "_backups" / "one" / made.file) as tar:
        link = next(m for m in tar.getmembers() if m.name.endswith("link"))
        assert link.issym() and link.size == 0


def test_no_backup_without_disk_space(world, store, monkeypatch):
    import backups

    s = world()
    s.create("fake", "one", ALICE)
    monkeypatch.setattr(backups, "SPARE_BYTES", 10**18)
    with pytest.raises(BotError, match="disk space"):
        store(s).make("one")
    assert s.busy == {}


def test_automatic_backups(world, client, store):
    s = world()
    b = store(s)
    s.create("fake", "hot", ALICE)
    s.create("slow", "cold", ALICE)
    client.containers.get("GameBot-cold").exec_run(["sh", "-c", "echo game is ready > /proc/1/fd/1"])
    time.sleep(0.5)
    b.run_due()
    assert len(b.list("hot")) == 1 and b.list("cold") == []  # not stopped under people who play
    s.stop("cold")
    b.run_due()
    b.run_due()
    assert len(b.list("hot")) == 1 and len(b.list("cold")) == 1
    old = time.time() - 25 * 3600
    for name in ("hot", "cold"):
        os.utime(world.games / "_backups" / name / b.list(name)[0].file, (old, old))
    time.sleep(1.1)
    world.path.write_text("backups: {every_hours: 0}" + CONFIG)
    b.run_due()
    assert len(b.list("hot")) == 1  # turned off
    world.path.write_text(CONFIG)
    b.run_due()
    assert len(b.list("hot")) == 2


def test_clean_up_after_an_interrupted_backup(world, client, store):
    s = world()
    b = store(s)
    s.create("fake", "one", ALICE)
    put(world, "one", "x", "paused")
    (world.games / "_backups" / "one").mkdir(parents=True)
    (world.games / "_backups" / "one" / "unfinished").write_text("half")
    client.containers.create("busybox:1", labels={"gamebot.helper": "true"})
    b.clean_up()
    assert helpers(client) == [] and not (world.games / "_backups" / "one" / "unfinished").exists()
    assert not (world.games / "one" / "paused").exists()  # the game saves again


def test_new_server_does_not_see_backups_of_a_deleted_one(world, store):
    s = world()
    b = store(s)
    s.create("fake", "one", ALICE)
    b.make("one")
    s.delete("one", ALICE, False)
    b.forget("one")
    s.create("fake", "one", BOB)
    assert b.list("one") == [] and list((world.games / "_backups").glob("_deleted-one-*/*.tar.gz"))

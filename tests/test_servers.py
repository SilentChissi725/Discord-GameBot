"""Runs against a real Docker engine, with busybox standing in for a game."""

import os
import sys
import time
from pathlib import Path

import docker
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import servers as mod
from servers import BotError, ConfigFile, Servers, parse_config

CONFIG = """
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
    player_env: OPS
    env: {TYPE: PAPER, FLAG: true}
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
    made = s.create("fake", "My World", ALICE, "Steve_1")
    assert (made.name, made.address, made.status) == ("my-world", "a.example:1", "running")
    c = client.containers.get("game-my-world")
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
    assert {"EULA=TRUE", "OPS=Steve_1", "TYPE=PAPER", "FLAG=true"} <= set(env)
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
    with pytest.raises(BotError, match="not made by the bot"):
        s.delete("gbtest-allowed", ALICE, True)
    assert client.containers.get("gbtest-allowed")


@pytest.mark.parametrize("name", ["../etc", "a", "a/b", "x" * 25, "-rf", "a.b", "a\nb", "é1", "", "_deleted"])
def test_bad_names(world, name):
    with pytest.raises(BotError, match="Names can use"):
        world().create("fake", name, ALICE)
    assert list(world.games.iterdir()) == []


def test_bad_player_and_template(world):
    s = world()
    with pytest.raises(BotError, match="username"):
        s.create("fake", "ok", ALICE, "a,b")
    with pytest.raises(BotError, match="does not support"):
        s.create("slow", "ok", ALICE, "Steve")
    with pytest.raises(BotError, match="template"):
        s.create("nope", "ok", ALICE)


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


def test_ready_log(world, client):
    s = world()
    made = s.create("slow", "one", ALICE)
    assert made.status == "starting"
    client.containers.get("game-one").exec_run(["sh", "-c", "echo game is ready > /proc/1/fd/1"])
    time.sleep(0.5)
    assert s.status_of(made) == "running"
    time.sleep(1.1)
    s.restart("one")
    assert s.status_of(made) == "starting"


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


def test_shipped_config_is_valid():
    text = (Path(__file__).parents[1] / "config.default.yml").read_text()
    cfg = parse_config(text)
    assert set(cfg.templates) == {"minecraft-paper", "minecraft-vanilla", "vintage-story"}
    assert sum(len(p) for p in cfg.pools.values()) == 4

"""Everything that touches Docker or the disk. Knows nothing about Discord.

Safety rules enforced here, whatever Discord sends:
  * Only containers this bot created (label) or that config.yml lists can be touched.
  * New servers only come from templates in config.yml.
  * A new server only ever gets one folder mounted: its own.
"""

from __future__ import annotations

import logging
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import docker
import yaml
from docker.errors import APIError, DockerException, ImageNotFound, NotFound

log = logging.getLogger("gamebot")

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,23}")
PLAYER_RE = re.compile(r"[A-Za-z0-9_]{3,16}")
PREFIX = "game-"
LABEL = "gamebot."
STOP_SECONDS = 90
READY_LOG_SECONDS = 30 * 60  # after this, stop reading logs and assume it is up
UNRAID_UID, UNRAID_GID = 99, 100  # nobody:users


class BotError(Exception):
    """A problem whose text is safe to show in Discord."""


class PortBusy(BotError):
    """Another listed server is running on the same shared port. Discord can offer to switch."""

    def __init__(self, server: Server, holder: Server):
        super().__init__(f"**{holder.name}** is running on the port that **{server.name}** shares with it.")
        self.server, self.holder = server, holder


# ---------------------------------------------------------------- config


@dataclass(frozen=True)
class Template:
    key: str
    label: str
    image: str
    data: str
    port: int
    protocols: tuple[str, ...]
    port_pool: str
    memory: str
    cpus: float
    env: dict[str, str]
    player_env: str | None
    needs_minecraft_eula: bool
    no_new_privileges: bool
    ready_log: str | None


@dataclass(frozen=True)
class Config:
    templates: dict[str, Template]
    pools: dict[str, dict[int, str]]
    existing: dict[str, str]  # container name -> address
    share_ports: bool


def _env_value(value) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def parse_config(text: str) -> Config:
    try:
        raw = yaml.safe_load(text) or {}
        pools = {
            str(name): {int(port): str(addr or "") for port, addr in (ports or {}).items()}
            for name, ports in (raw.get("port_pools") or {}).items()
        }
        existing = {
            str(item["container"]): str(item.get("address") or "")
            for item in raw.get("existing") or []
        }
        share_ports = raw.get("share_ports", False)
        if not isinstance(share_ports, bool):
            raise ValueError("share_ports must be true or false")
        templates = {}
        for key, t in (raw.get("templates") or {}).items():
            template = Template(
                key=str(key),
                label=str(t.get("label", key)),
                image=str(t["image"]),
                data=str(t["data"]),
                port=int(t["port"]),
                protocols=tuple(t.get("protocols") or ["tcp"]),
                port_pool=str(t["port_pool"]),
                memory=str(t["memory"]),
                cpus=float(t.get("cpus", 2)),
                env={str(k): _env_value(v) for k, v in (t.get("env") or {}).items()},
                player_env=t.get("player_env"),
                needs_minecraft_eula=bool(t.get("needs_minecraft_eula", False)),
                no_new_privileges=bool(t.get("no_new_privileges", True)),
                ready_log=t.get("ready_log"),
            )
            if template.port_pool not in pools:
                raise ValueError(f"template {key}: port_pool '{template.port_pool}' does not exist")
            if not template.data.startswith("/") or template.data == "/":
                raise ValueError(f"template {key}: data must be a folder inside the container")
            if not set(template.protocols) <= {"tcp", "udp"}:
                raise ValueError(f"template {key}: protocols can only be tcp and udp")
            docker.utils.parse_bytes(template.memory)
            templates[template.key] = template
    except KeyError as exc:
        raise ValueError(f"missing setting: {exc}") from exc
    except (yaml.YAMLError, AttributeError, TypeError, DockerException) as exc:
        raise ValueError(f"not a valid config: {exc}") from exc
    return Config(templates, pools, existing, share_ports)


class ConfigFile:
    """Reads config.yml again whenever it changes. A broken edit keeps the last good version."""

    def __init__(self, path: Path):
        self.path = path
        self._mtime = path.stat().st_mtime_ns
        self._config = parse_config(path.read_text("utf-8"))

    def get(self) -> Config:
        try:
            mtime = self.path.stat().st_mtime_ns
            if mtime != self._mtime:
                self._mtime = mtime
                self._config = parse_config(self.path.read_text("utf-8"))
                log.info("Loaded the changed config.yml")
        except (OSError, ValueError) as exc:
            log.error("config.yml was not loaded, still using the previous version: %s", exc)
        return self._config


# ---------------------------------------------------------------- servers


@dataclass(frozen=True)
class Server:
    name: str
    status: str
    address: str
    owner_id: int | None  # None for containers that existed before the bot
    template: str | None
    container_id: str
    ports: frozenset[int] = frozenset()  # on the Unraid side

    @property
    def running(self) -> bool:
        return self.status in ("running", "starting", "restarting", "paused")


@dataclass(frozen=True)
class Slot:
    """One port that a template may use."""

    port: int
    address: str
    servers: tuple[str, ...]  # who already lives on it
    running: str | None


def host_ports(container) -> frozenset[int]:
    """The ports a container claims on Unraid, also while it is stopped."""
    bindings = (container.attrs["HostConfig"].get("PortBindings") or {}).values()
    ports = (b.get("HostPort") or "" for group in bindings for b in group or [])
    return frozenset(int(p) for p in ports if p.isdigit())


def find_host_folder(client: docker.DockerClient, inside: str) -> str:
    """Docker needs the path as Unraid sees it, so look up our own folder mapping."""
    found = client.containers.list(filters={"label": f"{LABEL}self=true"})
    mine = [c for c in found if c.id.startswith(socket.gethostname())] or found
    if len(mine) != 1:
        raise RuntimeError("Could not identify the bot's own container. Is a second copy running?")
    for mount in mine[0].attrs["Mounts"]:
        if mount["Destination"] == inside and mount["Type"] == "bind":
            return mount["Source"]
    raise RuntimeError(f"The '{inside}' folder is not mapped in the container settings.")


class Servers:
    def __init__(
        self,
        client: docker.DockerClient,
        config: ConfigFile,
        folder: Path,
        host_folder: str,
        max_running: int = 3,
        per_person: int = 2,
        minecraft_eula: bool = False,
        timezone: str = "Etc/UTC",
    ):
        self.client = client
        self.config = config
        self.folder = folder
        self.host_folder = host_folder.rstrip("/")
        self.max_running = max_running
        self.per_person = per_person
        self.minecraft_eula = minecraft_eula
        self.timezone = timezone
        self._lock = threading.Lock()
        self._ready: set[tuple[str, str]] = set()

    # ---- reading

    def templates(self) -> list[Template]:
        return [
            t
            for t in self.config.get().templates.values()
            if self.minecraft_eula or not t.needs_minecraft_eula
        ]

    def list(self) -> list[Server]:
        cfg = self.config.get()
        result = []
        for c in self.client.containers.list(all=True, ignore_removed=True):
            if c.labels.get(f"{LABEL}managed") == "true":
                result.append(
                    Server(
                        name=c.labels[f"{LABEL}name"],
                        status=self._status(c),
                        address=self._address(cfg, c),
                        owner_id=int(c.labels[f"{LABEL}owner"]),
                        template=c.labels.get(f"{LABEL}template"),
                        container_id=c.id,
                        ports=host_ports(c),
                    )
                )
            elif c.name in cfg.existing:
                result.append(
                    Server(
                        c.name, self._status(c), cfg.existing[c.name], None, None, c.id, host_ports(c)
                    )
                )
        return sorted(result, key=lambda s: s.name.lower())

    @staticmethod
    def _address(cfg: Config, container) -> str:
        """Pools can hold the same port with a different address, so use the template's own pool."""
        port = int(container.labels.get(f"{LABEL}port", 0))
        template = cfg.templates.get(container.labels.get(f"{LABEL}template"))
        pools = [cfg.pools[template.port_pool]] if template else cfg.pools.values()
        return next((pool[port] for pool in pools if port in pool), "")

    def _status(self, container) -> str:
        state = container.attrs["State"]
        if state["Status"] == "running":
            health = (state.get("Health") or {}).get("Status")
            if health == "starting" or (health is None and not self._is_ready(container)):
                return "starting"
            return "running"
        return {"exited": "stopped", "created": "stopped", "dead": "stopped"}.get(
            state["Status"], state["Status"]
        )

    def _is_ready(self, container) -> bool:
        """For images without a health check: has the game printed its 'ready' line yet?"""
        template = self.config.get().templates.get(container.labels.get(f"{LABEL}template"))
        if template is None or not template.ready_log:
            return True
        started = container.attrs["State"]["StartedAt"]
        run = (container.id, started)
        if run in self._ready:
            return True
        began = datetime.fromisoformat(started[:19]).replace(tzinfo=timezone.utc)
        old = (datetime.now(timezone.utc) - began).total_seconds() > READY_LOG_SECONDS
        if old or template.ready_log.encode() in container.logs(since=int(began.timestamp())):
            self._ready.add(run)
            return True
        return False

    def find(self, name: str) -> Server:
        """The only way from a typed name to a container."""
        wanted = name.strip().lower()
        for server in self.list():
            if server.name.lower() == wanted:
                return server
        raise BotError("There is no server with that name. `/servers` shows them all.")

    def status_of(self, server: Server) -> str:
        try:
            return self._status(self.client.containers.get(server.container_id))
        except NotFound:
            return "removed"

    def port_holder(self, server: Server) -> Server | None:
        """With share_ports on: the listed server that is running on this server's port."""
        if not self.config.get().share_ports:
            return None
        return next(
            (
                s
                for s in self.list()
                if s.running and s.container_id != server.container_id and s.ports & server.ports
            ),
            None,
        )

    # ---- power

    def start(self, name: str, replace: str | None = None) -> Server:
        """`replace` names the server that the user agreed to stop for this one."""
        with self._lock:
            server = self.find(name)
            if server.running:
                raise BotError(f"**{server.name}** is already running.")
            holder = self.port_holder(server)
            if holder and holder.name != replace:
                raise PortBusy(server, holder)
            self._check_running_limit(leaving=holder)
            if holder:
                self.client.containers.get(holder.container_id).stop(timeout=STOP_SECONDS)
            try:
                self._start(server.container_id)
            except BotError as exc:
                if holder:
                    raise BotError(f"{exc} **{holder.name}** is stopped. `/start` brings it back.") from exc
                raise
            return server

    def stop(self, name: str) -> Server:
        server = self.find(name)
        if not server.running:
            raise BotError(f"**{server.name}** is already stopped.")
        self.client.containers.get(server.container_id).stop(timeout=STOP_SECONDS)
        return server

    def restart(self, name: str) -> Server:
        server = self.find(name)
        if not server.running:
            raise BotError(f"**{server.name}** is stopped. Use `/start` instead.")
        self.client.containers.get(server.container_id).restart(timeout=STOP_SECONDS)
        return server

    def _start(self, container_id: str) -> None:
        try:
            self.client.containers.get(container_id).start()
        except APIError as exc:
            log.error("Docker could not start %s: %s", container_id[:12], exc)
            if "port is already allocated" in str(exc) or "address already in use" in str(exc):
                raise BotError("Its port is being used by something else. Ask the admin.") from exc
            raise BotError("Docker could not start it. The admin can see why in the bot log.") from exc

    def _check_running_limit(self, leaving: Server | None = None) -> None:
        running = [s.name for s in self.list() if s.running and s != leaving]
        if len(running) >= self.max_running:
            raise BotError(
                f"{len(running)} servers are already running, which is the limit. "
                f"Stop one first: {', '.join(running)}"
            )

    # ---- create and delete

    def slots(self, template_key: str) -> list[Slot]:
        """The ports a new server can go on right now."""
        template = self._template(template_key)
        cfg, servers = self.config.get(), self.list()
        # When sharing, only containers that friends cannot control block a port.
        shareable = {s.container_id for s in servers} if cfg.share_ports else set()
        blocked = set()
        for c in self.client.containers.list(all=True, ignore_removed=True):
            if c.id not in shareable:
                blocked |= host_ports(c)
        return [
            Slot(
                port,
                address,
                tuple(s.name for s in servers if port in s.ports),
                next((s.name for s in servers if s.running and port in s.ports), None),
            )
            for port, address in cfg.pools[template.port_pool].items()
            if port not in blocked
        ]

    def _template(self, key: str) -> Template:
        template = next((t for t in self.templates() if t.key == key), None)
        if template is None:
            raise BotError("That template does not exist. Pick one from the list.")
        return template

    def create(
        self,
        template_key: str,
        name: str,
        owner_id: int,
        player: str | None = None,
        port: str | None = None,
    ) -> Server:
        """Without a port, the one with the fewest servers is used."""
        template = self._template(template_key)
        name = name.strip().lower().replace(" ", "-")
        if not NAME_RE.fullmatch(name):
            raise BotError("Names can use letters, numbers and dashes, 2 to 24 characters.")
        if player and not template.player_env:
            raise BotError(f"{template.label} does not support setting an admin player here.")
        if player and not PLAYER_RE.fullmatch(player):
            raise BotError("That does not look like a Minecraft username.")

        # Check first so nobody waits for a download that ends in "no", then again under the lock.
        self._check_can_create(template, name, owner_id, port)
        self._pull(template.image)
        with self._lock:
            slot = self._check_can_create(template, name, owner_id, port)
            return self._create(template, name, owner_id, player, slot.port, start=not slot.running)

    def _check_can_create(self, template: Template, name: str, owner_id: int, port: str | None) -> Slot:
        servers = self.list()
        if any(s.name.lower() == name for s in servers) or (self.folder / name).exists():
            raise BotError("That name is taken. Pick another one.")
        owned = [s.name for s in servers if s.owner_id == owner_id]
        if len(owned) >= self.per_person:
            raise BotError(
                f"You already have {len(owned)} servers, which is the limit: {', '.join(owned)}"
            )
        slots = self.slots(template.key)
        if not slots:
            hint = "Ask the admin." if self.config.get().share_ports else "Someone has to `/delete` one first."
            raise BotError(f"All {template.label} slots are in use. {hint}")
        if port:
            slot = next((s for s in slots if str(s.port) == port.strip()), None)
            if slot is None:
                options = ", ".join(str(s.port) for s in slots)
                raise BotError(f"{template.label} cannot use that port now. Available: {options}")
        else:
            slot = min(slots, key=lambda s: len(s.servers))
        if not slot.running:
            self._check_running_limit()
        return slot

    def _pull(self, image: str) -> None:
        repo, _, tag = image.rpartition(":")
        if not repo or "/" in tag:
            repo, tag = image, "latest"
        try:
            self.client.images.pull(repo, tag=tag)
        except (APIError, DockerException) as exc:
            try:
                self.client.images.get(image)
                log.warning("Could not update %s, using the copy already here: %s", image, exc)
            except ImageNotFound:
                log.error("Could not download %s: %s", image, exc)
                raise BotError("The game image could not be downloaded. Try again later.") from exc

    def _create(
        self, t: Template, name: str, owner_id: int, player: str | None, port: int, start: bool
    ) -> Server:
        env = {"TZ": self.timezone, **t.env}
        if t.needs_minecraft_eula:
            env["EULA"] = "TRUE"
        if player:
            env[t.player_env] = player

        path = self.folder / name
        path.mkdir()
        container = None
        try:
            os.chown(path, UNRAID_UID, UNRAID_GID)
            container = self.client.containers.create(
                t.image,
                name=PREFIX + name,
                environment=env,
                ports={f"{t.port}/{proto}": port for proto in t.protocols},
                volumes={f"{self.host_folder}/{name}": {"bind": t.data, "mode": "rw"}},
                mem_limit=t.memory,
                memswap_limit=t.memory,
                nano_cpus=int(t.cpus * 1_000_000_000),
                pids_limit=2048,
                cap_drop=["NET_RAW"],
                security_opt=["no-new-privileges:true"] if t.no_new_privileges else [],
                restart_policy={"Name": "unless-stopped"},
                tty=True,
                stdin_open=True,
                labels={
                    f"{LABEL}managed": "true",
                    f"{LABEL}name": name,
                    f"{LABEL}owner": str(owner_id),
                    f"{LABEL}template": t.key,
                    f"{LABEL}port": str(port),
                },
            )
            if start:
                self._start(container.id)
        except Exception as exc:
            if container is not None:
                container.remove(force=True)
            try:
                path.rmdir()  # only works while empty, so it can never remove a world
            except OSError:
                log.warning("Left the folder %s in place because it is not empty", path)
            if isinstance(exc, APIError):
                log.error("Docker could not create %s: %s", name, exc)
                raise BotError("Docker could not create it. The admin can see why in the bot log.") from exc
            raise
        return self.find(name)

    def check_can_delete(self, name: str, user_id: int, is_admin: bool) -> Server:
        server = self.find(name)
        if server.owner_id is None:
            raise BotError("That server was not made by the bot, so only the admin can remove it in Unraid.")
        if server.owner_id != user_id and not is_admin:
            raise BotError("Only the person who created it, or an admin, can delete it.")
        return server

    def delete(self, name: str, user_id: int, is_admin: bool) -> str:
        """Removes the container. The world is moved to _deleted, never erased."""
        with self._lock:
            server = self.check_can_delete(name, user_id, is_admin)
            container = self.client.containers.get(server.container_id)
            if server.running:
                container.stop(timeout=STOP_SECONDS)
            container.remove()
            source = self.folder / server.name
            target = self.folder / "_deleted" / f"{server.name}-{time.strftime('%Y%m%d-%H%M%S')}"
            if source.exists():
                target.parent.mkdir(exist_ok=True)
                source.rename(target)
            return server.name

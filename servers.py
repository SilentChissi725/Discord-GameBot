"""Everything that touches Docker or the disk. Knows nothing about Discord.

Safety rules enforced here, whatever Discord sends:
  * Only containers this bot created (label) or that config.yml lists can be touched.
  * New servers only come from templates in config.yml.
  * A new server only ever gets one folder mounted: its own.
"""

from __future__ import annotations

import contextlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets as randomness
import shutil
import socket
import stat
import tempfile
import threading
import time
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Callable

import docker
import yaml
from docker.errors import APIError, DockerException, ImageNotFound, NotFound

import game_files
import steam
import thunderstore
import unraid_templates

log = logging.getLogger("gamebot")

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,23}")
PREFIX = "GameBot-"
BUILTIN = Path(__file__).with_name("templates")
BUILT_IN_NOTE = """These games come with the bot. This folder is written again at every start, so changes
here are lost.

To add a game: copy _example.yml to the folder above this one, name it after the game and
fill it in.

To change a built-in game: make a file with the same name in the folder above, holding only
what should be different, for example "memory: 9g". The rest stays up to date by itself.
"""
NOTHING = "-"  # a choice in a menu that leaves the setting out
MOST_PORTS = 50
MOST_FIELDS = 5  # in one Discord form
ALL_PORTS = "*"  # the port pool of games that do not name one
TEMPLATE_KEYS = {
    *("label", "image", "data", "port", "ports", "protocols", "port_pool", "memory", "cpus", "env", "options", "enabled"),
    *("needs_minecraft_eula", "no_new_privileges", "ready_log", "mods", "secrets", "backup", "player_env"),
    *("files", "owner", "join_code", "before_stop", "same_ports", "edits", "troubles", "mod_names", "how_to_join", "listed", "list_hosts"),
}
OPTION_KEYS = {"label", "hint", "default", "choices", "match", "required", "images", "links", "join", "more", "with_required", "admin_only"}
LABEL = "gamebot."
STOP_SECONDS = 90
DOWNLOAD_SECONDS = 20 * 60
WHAT_IS_MY_IP = "https://api.ipify.org"
PUBLIC_IP = "{{PUBLIC_IP}}"
RESTART = {"Name": "unless-stopped"}
LONG_AGO_SECONDS = 30 * 60
UNRAID_UID, UNRAID_GID = 99, 100  # nobody:users
CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWZabcdefghijkmnpqrstuvwz23456789"  # hard to misread
BIGGEST_FILE = 5_000_000  # of the settings files that the bot changes
FETCHED = ".from-thunderstore"  # which mods came from the form, in the mods folder
MOST_MOD_FILES, MOST_MOD_BYTES = 20_000, 2 * 1024**3  # in one .zip


class BotError(Exception):
    """A problem whose text is safe to show in Discord."""


class NoSuchPool(ValueError):
    pass


class PortTaken(BotError):
    """Something that friends cannot control is using the port."""

    def __init__(self):
        super().__init__("Its port is being used by something else. Ask the admin.")


class PortBusy(BotError):
    """Another listed server is running on the same shared port. Discord can offer to switch."""

    def __init__(self, server: Server, holder: Server):
        super().__init__(f"**{holder.name}** is running on the port that **{server.name}** shares with it.")
        self.server, self.holder = server, holder


# ---------------------------------------------------------------- config


@dataclass(frozen=True)
class Option:
    """One field in the form friends fill in. The key is the container variable it sets."""

    key: str
    label: str
    hint: str
    default: str
    choices: dict[str, str]  # value -> text in the menu; empty means a text field
    match: str
    required: bool
    images: dict[str, str]  # pattern for the value -> image to use instead
    links: dict[str, str]  # for lists: pattern for one line -> variable it goes into
    join: str = ","  # what the game wants between the items of a list
    with_required: bool = False  # add what the Steam Workshop says that a mod needs
    more: bool = False  # on the second page of /settings, and not in /create
    admin_only: bool = False  # only admins of the bot see it and can change it

    def clean(self, value: str) -> str:
        value = value.strip()
        if not value:
            if self.required:
                raise BotError(f"**{self.label}** cannot be empty.")
            return ""
        if self.choices:
            if value == NOTHING:
                return value
            if value not in self.choices:
                raise BotError(f"**{self.label}** has to be one of the choices.")
            return value
        if self.links:
            items = [i if self._link(i) else re.split(r"[?#]", i)[0] for i in re.split(r"[\s,;]+", value)]
            for item in filter(None, items):
                if not self._link(item):
                    raise BotError(f"I don't recognise `{item[:100]}` under **{self.label}**. {self.hint}")
            return "\n".join(dict.fromkeys(filter(None, items)))
        value = re.split(r"[?#]", value)[0] if value.startswith("https://") else value
        if not re.fullmatch(self.match, value):
            raise BotError(f"**{self.label}** does not look right. {self.hint}".strip())
        return value

    def items(self, value: str) -> list[str]:
        """The names or numbers in a list of links."""
        return [x for text in self.env(value).values() for x in text.split(self.join) if x]

    def _link(self, item: str) -> tuple[str, str] | None:
        """Turns a pasted link into (variable, "name" or "name:version")."""
        for pattern, variable in self.links.items():
            if found := re.fullmatch(pattern, item):
                return variable, ":".join(filter(None, found.groups()))
        return None

    def env(self, value: str) -> dict[str, str]:
        if not self.links:
            return {self.key: value} if value and value != NOTHING else {}
        lists = {variable: [] for variable in self.links.values()}  # an empty list removes old mods
        for variable, name in filter(None, map(self._link, value.split())):
            lists[variable].append(name)
        return {variable: self.join.join(names) for variable, names in lists.items()}


@dataclass(frozen=True)
class ModFolder:
    folder: str
    files: tuple[str, ...]  # allowed endings
    unzip: str | None  # put the inside of a .zip in a folder: any, or only folders with this file
    flat: bool  # the game wants the files themselves, without folders
    missing_list: str | None  # file in which the game lists mods to download by hand
    missing_folder: str | None
    thunderstore: str | None  # option with a list of mods to download from there
    leave_out: tuple[str, ...]  # packages that the image already has
    workshop: tuple[str, str, str] | None  # option with Steam Workshop items, the game's number, steamcmd in the image
    names_in: tuple[str, str] | None  # file of the game that lists the mods to load, and the list in it


@dataclass(frozen=True)
class Template:
    key: str
    label: str
    image: str
    data: dict[str, str]  # folder in the container -> subfolder of the server's folder
    read_only: tuple[str, ...]  # folders in "data" that the image must not clear out
    ports: tuple[tuple[int, tuple[str, ...]], ...]  # inside the container: (port, protocols)
    port_pool: str
    memory: str
    cpus: float
    env: dict[str, str]
    options: tuple[Option, ...]
    needs_minecraft_eula: bool
    no_new_privileges: bool
    ready_log: str | None
    mods: ModFolder | None
    secrets: tuple[str, ...]  # settings of the bot's own container to pass on
    backup_before: tuple[str, ...]  # commands that pause saving; without them the server is stopped
    backup_after: tuple[str, ...]
    backup_skip: tuple[str, ...]  # folders that the game makes again by itself
    files: dict[str, str]  # settings file, as a path in the container -> its text
    owner: tuple[int, int]  # who the folders belong to, for images that cannot change it
    before_stop: tuple[str, ...]  # commands for games that do not save when Docker stops them
    same_ports: bool  # can run on the same port numbers as the address, using {{PORT}}
    edits: tuple[tuple[str, str, str, bool], ...]  # file that the game makes, pattern, what to put
    # there, and whether the game only takes it after its first start
    mod_names: tuple[str, str, str] | None  # option with Workshop items, option for their mod IDs, how to write one
    troubles: dict[str, str]  # pattern for the log of a game that does not start -> what to tell people
    join_code: str | None  # variable for a code that players join with instead of an address
    how_to_join: str  # where to fill in the address in the game
    listed: bool | str  # tells a public list about itself: always, or only with an answer to this option
    list_hosts: tuple[str, ...]  # what it only contacts for that list, so this is blocked while it is not listed

    def clean(self, raw: dict[str, str], stored: dict[str, str] | None = None) -> dict[str, str]:
        """`stored` are the answers of an existing server. A question that is new since then stays
        open, so that something the admin set by hand is not replaced by our default."""
        given = {**(stored or {}), **raw}
        return {o.key: o.clean(given.get(o.key, o.default)) for o in self.options if stored is None or o.key in given}

    def image_for(self, values: dict[str, str]) -> str:
        for option in self.options:
            for pattern, image in option.images.items():
                if re.fullmatch(pattern, values.get(option.key, "")):
                    return image
        return self.image


@dataclass(frozen=True)
class Vpn:
    """A Docker network that sends what comes out of a container through a VPN, such as Unraid's wg0."""

    network: str
    dns: str


def _parse_vpn(raw) -> Vpn | None:
    if not raw:
        return None
    if not isinstance(raw, dict) or set(raw) - {"network", "dns"}:
        raise ValueError("vpn must look like {network: wg0, dns: 8.8.8.8}")
    network = str(raw.get("network") or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", network) or network in ("bridge", "host", "none", "default"):
        raise ValueError("vpn: network must be the name of the VPN's own Docker network, such as wg0")
    return Vpn(network, str(ipaddress.ip_address(str(raw.get("dns") or "8.8.8.8"))))


@dataclass(frozen=True)
class Config:
    templates: dict[str, Template]
    pools: dict[str, dict[Ports, str]]  # each entry is one address with one or more ports
    existing: dict[str, str]  # container name -> address
    share_ports: bool
    mod_uploads: str  # admins, owners or nobody
    backup_hours: float  # 0 = only by hand
    backup_keep: int
    problems: dict[str, str]  # game file -> what is wrong with it
    vpn: Vpn | None = None  # for games that tell a public list about themselves


def _text(value) -> str:
    if value is None:
        return ""
    return str(value).lower() if isinstance(value, bool) else str(value)


def _merge(base: dict, changes: dict) -> dict:
    """config.yml only has to name what differs from a built-in game."""
    merged = {**base, **changes}
    if "ports" in changes:
        merged.pop("port", None)
    elif "port" in changes:
        merged.pop("ports", None)
    for part in ("env", "options"):
        both = {**(base.get(part) or {}), **(changes.get(part) or {})}
        merged[part] = {k: v for k, v in both.items() if v is not None}
    return merged


Ports = tuple[int, ...]


def parse_ports(text) -> Ports:
    """25570, or a row such as 7777-7779, or a list such as 7777,7780,27015."""
    ports = []
    for part in re.split(r"[,\s]+", re.sub(r"\s*-\s*", "-", str(text).strip())):
        found = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", part)
        first, last = (int(found[1]), int(found[2] or found[1])) if found else (0, 0)
        if not 1 <= first <= last <= 65535:
            raise ValueError(f"'{str(text)[:60]}' are not ports. Write 25570, 7777-7779 or 7777,7780,27015")
        if last - first >= MOST_PORTS:
            raise ValueError(f"{part} is a very long row. {MOST_PORTS} ports is the most")
        ports += range(first, last + 1)
    if len(set(ports)) != len(ports) or len(ports) > MOST_PORTS:
        raise ValueError(f"'{str(text)[:60]}' has a port twice, or more than {MOST_PORTS} ports")
    return tuple(ports)


def ports_text(ports: Ports) -> str:
    """The short way to write them: (7777, 7778, 27015) is 7777-7778,27015."""
    rows: list[list[int]] = []
    for port in ports:
        if rows and port == rows[-1][-1] + 1:
            rows[-1].append(port)
        else:
            rows.append([port])
    return ",".join(str(r[0]) if len(r) == 1 else f"{r[0]}-{r[-1]}" for r in rows)


def _parse_game_ports(t: dict) -> tuple[tuple[int, tuple[str, ...]], ...]:
    """`port: 7777`, `ports: 7777-7779` or `ports: [7777/udp, 27015/tcp]`."""
    if t.get("join_code") and "ports" not in t and "port" not in t:
        return ()
    given = t["ports"] if "ports" in t else t["port"]
    usual = t.get("protocols") or ["tcp"]
    items = given if isinstance(given, list) else str(given).split(",")
    found: dict[int, list[str]] = {}
    for item in items:
        numbers, _, protocol = str(item).strip().partition("/")
        for port in parse_ports(numbers):
            for proto in [protocol.lower()] if protocol else usual:
                if proto not in ("tcp", "udp"):
                    raise ValueError("protocols can only be tcp and udp")
                if proto not in found.setdefault(port, []):
                    found[port].append(proto)
    if not found or len(found) > MOST_PORTS:
        raise ValueError(f"a game needs 1 to {MOST_PORTS} ports")
    return tuple((port, tuple(protocols)) for port, protocols in found.items())


def _check_keys(where: str, given: dict, known: set[str]) -> None:
    if unknown := [k for k in given if k not in known]:
        raise ValueError(f"{where}'{unknown[0]}' is not a setting. Is it spelled right?")


def _parse_option(key: str, o: dict) -> Option:
    _check_keys(f"option {key}: ", o, OPTION_KEYS)
    choices = o.get("choices") or {}
    if isinstance(choices, list):
        choices = {c: c for c in choices}
    choices = {_text(k): _text(v) for k, v in choices.items()}
    if len(choices) > 25:
        raise ValueError(f"option {key}: Discord allows 25 choices at most")
    default = _text(o.get("default")) or next(iter(choices), "")
    if choices and default not in choices:
        raise ValueError(f"option {key}: default '{default}' is not one of the choices")
    option = Option(
        key=str(key),
        label=str(o.get("label", key)),
        hint=str(o.get("hint") or ""),
        default=default,
        choices=choices,
        match=str(o.get("match") or r"[^\x00-\x1f\x7f]{1,100}"),
        required=bool(o.get("required", False)),
        images={str(k): str(v) for k, v in (o.get("images") or {}).items()},
        links={str(k): str(v) for k, v in (o.get("links") or {}).items()},
        join=str(o.get("join") or ","),
        more=bool(o.get("more", False)),
        with_required=bool(o.get("with_required", False)),
        admin_only=bool(o.get("admin_only", False)),
    )
    for pattern in (option.match, *option.images, *option.links):
        re.compile(pattern)
    return option


def _parse_template(key: str, t: dict) -> Template:
    _check_keys("", t, TEMPLATE_KEYS)
    options = dict(t.get("options") or {})
    listed = t.get("listed", False)
    if not isinstance(listed, bool) and listed not in options:
        raise ValueError("listed must be true, false or the name of an option")
    list_hosts = tuple(str(h) for h in t.get("list_hosts") or [])
    if wrong := [h for h in list_hosts if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", h)]:
        raise ValueError(f"list_hosts: {wrong[0]} is not the name of a server on the internet")
    if t.get("player_env"):  # from the first version of the bot
        options.setdefault(
            t["player_env"], {"label": "Your Minecraft username", "match": "[A-Za-z0-9_]{3,16}"}
        )
    if len(options) > MOST_FIELDS and not any((o or {}).get("more") for o in options.values()):
        raise ValueError("Discord forms hold 5 options at most. Put 'more: true' in the ones for the second page")
    for more, most in ((False, MOST_FIELDS), (True, 2 * MOST_FIELDS)):
        if sum(bool((o or {}).get("more")) is more for o in options.values()) > most:
            raise ValueError("Discord forms hold 5 options at most, so 5 and another 10 with 'more: true'")
    if wrong := [k for k, o in options.items() if (o or {}).get("more") and o.get("required")]:
        raise ValueError(f"option {wrong[0]}: /create does not ask for it, so it cannot be required")
    if wrong := [k for k, o in options.items() if (o or {}).get("admin_only") and not o.get("more")]:
        raise ValueError(f"option {wrong[0]}: 'admin_only' needs 'more: true', because /create is for everyone")
    data = t["data"]
    read_only: tuple[str, ...] = ()
    if isinstance(data, dict):
        folders = {str(d): str(name).removesuffix(":ro") for d, name in data.items()}
        read_only = tuple(str(d) for d, name in data.items() if str(name).endswith(":ro"))
        if any(not re.fullmatch(r"\w[\w.-]*", name) for name in folders.values()):
            raise ValueError("data folders need a plain name, without slashes")
    elif isinstance(data, list):  # several folders: each gets a subfolder with its own name
        folders = {str(d): str(d).rstrip("/").rpartition("/")[2] for d in data}
    else:
        folders = {str(data): ""}
    if any(not d.startswith("/") or not d.strip("/") or ".." in d for d in folders):
        raise ValueError("data must be a folder inside the container")
    if len(set(folders.values())) != len(folders):
        raise ValueError("the data folders need different names")
    ports = _parse_game_ports(t)
    docker.utils.parse_bytes(str(t["memory"]))
    mods = None
    if t.get("mods"):
        m = t["mods"]
        mods = ModFolder(
            folder=str(m["folder"]),
            files=tuple(str(f).lower() for f in m["files"]),
            unzip="" if m.get("unzip") is True else str(m["unzip"]) if m.get("unzip") else None,
            flat=bool(m.get("flat", False)),
            missing_list=m.get("missing_list"),
            missing_folder=m.get("missing_folder"),
            thunderstore=str(m["thunderstore"]) if m.get("thunderstore") else None,
            leave_out=tuple(str(x) for x in m.get("leave_out") or []),
            workshop=(str(w["from"]), str(int(w["app"])), str(w["steamcmd"])) if (w := m.get("workshop")) else None,
            names_in=(str(n["file"]), str(n["list"])) if (n := m.get("names_in")) else None,
        )
        if mods.names_in and not mods.unzip:
            raise ValueError("mods: names_in needs unzip with the file that holds the mod's name")
        for part in (*mods.folder.split("/"), *filter(None, (mods.missing_list, mods.missing_folder))):
            if not re.fullmatch(r"[\w~-][\w.-]*", part):
                raise ValueError(f"mods: '{part}' is not a folder. Write it like this: config/mods")
    secrets = tuple(str(name) for name in t.get("secrets") or [])
    if "DISCORD_TOKEN" in secrets:
        raise ValueError("the Discord token never goes into a game server")
    backup = t.get("backup") or {}
    skip = tuple(str(f) for f in backup.get("skip") or [])
    if any("/" in f for f in skip):
        raise ValueError("folders to skip in backups are names without slashes")
    files = {str(path): str(text) for path, text in (t.get("files") or {}).items()}
    edits = tuple(
        (str(path), str(e["find"]), str(e["put"]), bool(e.get("late", False)))
        for path, given in (t.get("edits") or {}).items()
        for e in (given if isinstance(given, list) else [given])
    )
    troubles = {str(pattern): str(text) for pattern, text in (t.get("troubles") or {}).items()}
    for pattern in troubles:
        re.compile(pattern)
    known = {"NAME", *map(str, options)}
    known |= {str(name) for o in options.values() for name in ((o or {}).get("links") or {}).values()}
    for path, find, put, _ in edits:
        re.compile(find)
        if wrong := game_files.unknown_names(path + put, known):
            raise ValueError(f"edits: {path} uses {wrong[0]}, which is not an option")
    known |= {"PORT" + (str(n) if n > 1 else "") for n in range(1, len(ports) + 1)}
    for path, text in [*files.items(), *((path, "") for path, *_ in edits)]:
        if ".." in path.split("/") or path.endswith("/") or not any(path.startswith(f"{d.rstrip('/')}/") for d in folders):
            raise ValueError(f"files: {path} is not inside a data folder")
        if wrong := game_files.unknown_names(text, known):
            raise ValueError(f"files: {path} uses {wrong[0]}, which is not an option")
    owner = re.fullmatch(r"(\d{1,9})(?::(\d{1,9}))?", _text(t.get("owner", f"{UNRAID_UID}:{UNRAID_GID}")))
    if not owner:
        raise ValueError("owner has to be numbers, such as 1000:1000")
    return Template(
        key=key,
        label=str(t.get("label", key)),
        image=str(t["image"]),
        data=folders,
        read_only=read_only,
        ports=ports,
        port_pool=str(t.get("port_pool") or ""),
        memory=str(t["memory"]),
        cpus=float(t.get("cpus", 2)),
        env={str(k): _text(v) for k, v in (t.get("env") or {}).items()},
        options=tuple(_parse_option(k, o or {}) for k, o in options.items()),
        needs_minecraft_eula=bool(t.get("needs_minecraft_eula", False)),
        no_new_privileges=bool(t.get("no_new_privileges", True)),
        ready_log=t.get("ready_log"),
        mods=mods,
        secrets=secrets,
        backup_before=tuple(str(c) for c in backup.get("before") or []),
        backup_after=tuple(str(c) for c in backup.get("after") or []),
        backup_skip=skip,
        files=files,
        same_ports=bool(t.get("same_ports", False)),
        edits=edits,
        troubles=troubles,
        mod_names=(str(names["from"]), str(names["to"]), str(names.get("as", "{}"))) if (names := t.get("mod_names")) else None,
        before_stop=tuple(str(c) for c in t.get("before_stop") or []),
        owner=(int(owner[1]), int(owner[2] or owner[1])),
        join_code=str(t["join_code"]) if t.get("join_code") else None,
        how_to_join=_text(t.get("how_to_join")).strip(),
        listed=listed,
        list_hosts=list_hosts,
    )


def _why(exc: Exception) -> str:
    """A mistake in a file, in words that help to find it."""
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark:
        return f"line {exc.problem_mark.line + 1}: {exc.problem}"
    if isinstance(exc, KeyError):
        return f"{exc.args[0]} is missing"
    return str(exc)


MISTAKES = (KeyError, yaml.YAMLError, AttributeError, TypeError, ValueError, re.error, DockerException)


def _layer(base: dict, t: dict) -> dict:
    """With an image it is a complete game of its own. Without, it changes the one below."""
    return t if "image" in t else _merge(base, t)


def read_games(folder: Path) -> dict[str, str]:
    """One game per file, named after the file. Those starting with _ or . are left out."""
    if not folder.is_dir():
        return {}
    files = (f for f in folder.iterdir() if f.suffix in (".yml", ".yaml", ".xml") and f.name[0] not in "_." and f.is_file())
    return {f.name: f.read_text("utf-8", "replace") for f in sorted(files)}


def parse_config(
    text: str,
    chosen: dict | None = None,
    files: dict[str, str] | None = None,
    previous: dict[str, Template] | None = None,
) -> Config:
    """`chosen` is what /setup saved. It replaces those parts of config.yml.

    `files` are the owner's game files. A mistake in one of them only affects that game:
    it keeps working as in `previous`, and the mistake ends up in Config.problems.
    """
    chosen, previous = chosen or {}, previous or {}
    try:
        raw = yaml.safe_load(text) or {}
        pools = {
            str(name): {parse_ports(port): _text(addr) for port, addr in (ports or {}).items()}
            for name, ports in (raw.get("port_pools") or {}).items()
        }
        existing = {
            str(item["container"]): _text(item.get("address")) for item in raw.get("existing") or []
        }
        if "existing" in chosen:
            existing = dict(chosen["existing"])
        share_ports = chosen.get("share_ports", raw.get("share_ports", False))
        if not isinstance(share_ports, bool):
            raise ValueError("share_ports must be true or false")
        mod_uploads = str(raw.get("mod_uploads", "admins"))
        if mod_uploads not in ("admins", "owners", "nobody"):
            raise ValueError("mod_uploads must be admins, owners or nobody")
        vpn = _parse_vpn(raw.get("vpn"))
        backups = raw.get("backups") or {}
        backup_hours, backup_keep = float(backups.get("every_hours", 24)), int(backups.get("keep", 3))
        if backup_hours < 0 or backup_keep < 1:
            raise ValueError("backups: every_hours must be 0 or more, and keep 1 or more")

        if "ports" in chosen:  # the same ports for every game
            all_ports = {parse_ports(p): a for p, a in chosen["ports"].items()}
            pools = dict.fromkeys(pools, all_ports)
        else:
            all_ports = {}
            for pool in pools.values():
                for port, address in pool.items():
                    all_ports[port] = all_ports.get(port) or address

        def finish(key: str, t: dict) -> Template | None:
            if t.get("enabled", True) is False:
                return None
            template = _parse_template(key, t)
            pool = template.port_pool
            if "ports" in chosen or not pool:
                pool = pool or (key if key in pools else ALL_PORTS)
                pools.setdefault(pool, all_ports)
            if pool not in pools:
                raise NoSuchPool(f"there is no port_pool '{pool}' in config.yml. Leave port_pool out to use every port")
            return replace(template, port_pool=pool)

        problems: dict[str, str] = {}
        built_in = {name.rpartition(".")[0]: yaml.safe_load(t) for name, t in read_games(BUILTIN).items()}
        layers = dict(built_in)
        broken: dict[str, str] = {}
        from_file: dict[str, str] = {}
        from_unraid: dict[str, str] = {}
        # Unraid's templates first, so that a .yml file with the same name can change them.
        for name, content in sorted((files or {}).items(), key=lambda f: not f[0].endswith(".xml")):
            is_unraid = name.endswith(".xml")
            key = name.rpartition(".")[0]
            if is_unraid:
                key = unraid_templates.file_key(key)
            elsewhere = from_unraid if is_unraid else from_file
            try:
                if not re.fullmatch(r"[A-Za-z0-9][\w-]{0,60}", key):
                    raise ValueError("use only letters, numbers, - and _ in the file name")
                if key in elsewhere:
                    raise ValueError(f"{elsewhere[key]} has the same name")
                t = unraid_templates.convert(content) if is_unraid else yaml.safe_load(content) or {}
                if not isinstance(t, dict):
                    raise ValueError("this is not a list of settings")
                layers[key] = _layer(layers.get(key, {}), t)
                elsewhere[key] = name
            except MISTAKES as exc:
                problems[name] = _why(exc)
                broken[key] = name
        own = {str(k): v for k, v in (raw.get("templates") or {}).items()}

        templates = {}
        for key in dict.fromkeys([*layers, *broken, *own]):
            if own.get(key) is False:
                continue
            if key in broken and (key in previous or key not in layers):
                if key in previous:
                    templates[key] = previous[key]
                continue
            file = from_file.get(key) or from_unraid.get(key)
            t = _layer(layers.get(key, {}), own.get(key) or {})
            try:
                template = finish(key, t)
            except MISTAKES as exc:
                if isinstance(exc, NoSuchPool) and file is None and key not in own:
                    continue  # a built-in game without a port list is simply not offered
                if file is None or key in own:
                    raise ValueError(f"template {key}: {_why(exc)}") from exc
                problems[file] = _why(exc)
                template = previous.get(key)
            if template:
                templates[key] = template
    except MISTAKES as exc:
        raise ValueError(_why(exc)) from exc
    return Config(templates, pools, existing, share_ports, mod_uploads, backup_hours, backup_keep, problems, vpn)


class ConfigFile:
    """Reads config.yml and the game files again whenever they change.

    A broken edit keeps the last good version.
    """

    def __init__(self, path: Path, chosen: Callable[[], dict] = dict):
        self.path = path
        self.games = path.with_name("templates")
        self.chosen = chosen
        self._seen = self._look()
        self._config = parse_config(path.read_text("utf-8"), self._seen[1], read_games(self.games))
        self._report()

    def _look(self) -> tuple:
        games = []
        if self.games.is_dir():
            games = sorted((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in self.games.iterdir() if f.is_file())
        return self.path.stat().st_mtime_ns, self.chosen(), games

    def _report(self) -> None:
        for name, problem in self._config.problems.items():
            log.error("templates/%s has a mistake: %s", name, problem)

    def get(self) -> Config:
        try:
            now = self._look()
            if now != self._seen:
                self._seen = now
                self._config = parse_config(
                    self.path.read_text("utf-8"), now[1], read_games(self.games), self._config.templates
                )
                log.info("Loaded the changed settings")
                self._report()
        except (OSError, ValueError) as exc:
            log.error("config.yml was not loaded, still using the previous version: %s", exc)
        return self._config


def write_built_in(folder: Path) -> None:
    """Puts copies of the built-in games next to the owner's files, to look at and to copy."""
    target = folder / "built-in"
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    for file in BUILTIN.glob("*.yml"):
        shutil.copyfile(file, target / file.name)
    (target / "READ ME.txt").write_text(BUILT_IN_NOTE, "utf-8")
    for path in (folder, target, *target.iterdir()):
        os.chown(path, UNRAID_UID, UNRAID_GID)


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
    values: str = "{}"  # what was filled in on the form, as JSON
    by_code: bool = False  # the address is a code to type in the game

    @property
    def running(self) -> bool:
        return self.status in ("running", "starting", "not responding", "restarting", "paused")


@dataclass(frozen=True)
class Slot:
    """One address that a template may use."""

    ports: Ports  # only as many as the game needs
    address: str
    servers: tuple[str, ...]  # who already lives on it
    running: str | None
    size: int = 1  # how many ports the address has

    @property
    def text(self) -> str:
        return ports_text(self.ports)


def _bindings(ports: dict | None) -> list[tuple[int, str]]:
    """(port on Unraid, tcp or udp) from Docker's list of ports."""
    return [
        (int(b["HostPort"]), inside.partition("/")[2])
        for inside, group in (ports or {}).items()
        for b in group or []
        if (b.get("HostPort") or "").isdigit()
    ]


def host_ports(container) -> frozenset[int]:
    """The ports a container claims on Unraid, also while it is stopped."""
    return frozenset(port for port, _ in _bindings(container.attrs["HostConfig"].get("PortBindings")))


def _is_folder(name: str, dir_fd: int) -> bool:
    return stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)


def find_own_container(client: docker.DockerClient):
    found = client.containers.list(filters={"label": f"{LABEL}self=true"})
    mine = [c for c in found if c.id.startswith(socket.gethostname())] or found
    if len(mine) != 1:
        raise RuntimeError("Could not identify the bot's own container. Is a second copy running?")
    return mine[0]


def find_host_folder(container, inside: str) -> str | None:
    """Docker needs paths as Unraid sees them, so look up the bot's own folder mapping."""
    for mount in container.attrs["Mounts"]:
        if mount["Destination"] == inside and mount["Type"] == "bind":
            return mount["Source"]
    return None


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
        self.busy: dict[str, str] = {}  # server name -> what is happening to it
        # Per start of a container: the ones that finished loading, and how far logs were read.
        self._ready: set[tuple[str, str]] = set()
        self._log_read: dict[tuple[str, str], float] = {}

    def rename_containers(self) -> None:
        """Gives servers from before a change of PREFIX the current container name."""
        for c in self.client.containers.list(all=True, filters={"label": f"{LABEL}managed=true"}):
            name = PREFIX + c.labels[f"{LABEL}name"]
            if c.name != name:
                try:
                    c.rename(name)
                    log.info("Renamed the container %s to %s", c.name, name)
                except APIError as exc:
                    log.warning("Could not rename %s to %s: %s", c.name, name, exc)

    # ---- reading

    def templates(self) -> list[Template]:
        found = self.config.get().templates.values()
        offered = [t for t in found if self.minecraft_eula or not t.needs_minecraft_eula]
        return sorted(offered, key=lambda t: t.label.lower())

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
                        values=c.labels.get(f"{LABEL}options", "{}"),
                        by_code=f"{LABEL}code" in c.labels,
                    )
                )
            elif c.name in cfg.existing and c.labels.get(f"{LABEL}self") != "true":
                result.append(
                    Server(
                        c.name, self._status(c), cfg.existing[c.name], None, None, c.id, host_ports(c)
                    )
                )
        return sorted(result, key=lambda s: s.name.lower())

    @staticmethod
    def _address(cfg: Config, container) -> str:
        """Pools can hold the same port with a different address, so use the template's own pool."""
        if code := container.labels.get(f"{LABEL}code"):
            return code
        first = int(container.labels.get(f"{LABEL}port", 0))
        template = cfg.templates.get(container.labels.get(f"{LABEL}template"))
        pools = [cfg.pools[template.port_pool]] if template else cfg.pools.values()
        mine = host_ports(container)
        fitting = [(ports, a) for pool in pools for ports, a in pool.items() if ports[0] == first]
        return next((a for ports, a in fitting if mine <= set(ports)), fitting[0][1] if fitting else "")

    def _status(self, container) -> str:
        state = container.attrs["State"]
        if state["Status"] == "running":
            health = (state.get("Health") or {}).get("Status")
            if not self._is_ready(container, health):
                return "starting"
            return "not responding" if health == "unhealthy" else "running"
        return {"exited": "stopped", "created": "stopped", "dead": "stopped"}.get(
            state["Status"], state["Status"]
        )

    def _is_ready(self, container, health: str | None) -> bool:
        """Has the game finished loading since this start?

        The game's own 'ready' line decides. A health check alone is not enough: big modpacks
        take longer than it allows, so it reports "unhealthy" while they are still loading.
        """
        started = container.attrs["State"]["StartedAt"]
        run = (container.id, started)
        if run in self._ready:
            return True
        template = self.config.get().templates.get(container.labels.get(f"{LABEL}template"))
        line = template.ready_log if template else None
        began = datetime.fromisoformat(started).timestamp()
        now = time.time()
        long_ago = now - began > LONG_AGO_SECONDS

        if line and line.encode() in container.logs(since=max(began, self._log_read.get(run, 0) - 2)):
            ready = True
        elif line:  # the line can be gone from the log of a server that has been up for days
            ready = long_ago and health in (None, "healthy")
        else:
            ready = long_ago or health in (None, "healthy")
        if ready:
            self._ready.add(run)
            self._log_read.pop(run, None)
        else:
            self._log_read[run] = now
        return ready

    def docker_problem(self) -> str | None:
        """Docker 29.4.2 by mistake cut off 32-bit programs, and Steam's downloader is one."""
        if self.client.version()["Version"].startswith("29.4.2"):
            return "Docker 29.4.2 has a fault that keeps Steam games from downloading. Update Unraid, or Docker."
        return None

    def trouble(self, server: Server) -> str | None:
        """What the game's log says about why it does not start, in words for its owner."""
        template = self.config.get().templates.get(server.template)
        if not template or not template.troubles:
            return None
        container = self.client.containers.get(server.container_id)
        text = container.logs(tail=2000).decode("utf-8", "replace")
        for pattern, explanation in template.troubles.items():
            if found := list(re.finditer(pattern, text)):
                last = [m.group(1) for m in found if m.groups()]
                return explanation.replace("{1}", ", ".join(dict.fromkeys(last))[:200])
        return None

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

    def started_at(self, server: Server) -> str:
        try:
            return self.client.containers.get(server.container_id).attrs["State"]["StartedAt"]
        except NotFound:
            return ""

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

    def _check_not_busy(self, server: Server | None) -> None:
        if server and server.name in self.busy:
            raise BotError(f"**{server.name}** is being {self.busy[server.name]}. Try again in a few minutes.")

    @contextlib.contextmanager
    def working(self, name: str, what: str):
        """Keeps everyone else away from a server for as long as it takes."""
        with self._lock:
            server = self.find(name)
            self._check_not_busy(server)
            self.busy[server.name] = what
        try:
            yield server
        finally:
            del self.busy[server.name]

    def start_unlocked(self, server: Server) -> None:
        """For whoever is `working` on the server."""
        with self._lock:
            if self.port_holder(server):
                raise PortTaken()
            self._start_or_rebuild(server)

    def start(self, name: str, replace: str | None = None) -> Server:
        """`replace` names the server that the user agreed to stop for this one."""
        with self._lock:
            server = self.find(name)
            self._check_not_busy(server)
            if server.running:
                raise BotError(f"**{server.name}** is already running.")
            holder = self.port_holder(server)
            self._check_not_busy(holder)
            if holder and holder.name != replace:
                raise PortBusy(server, holder)
            self._check_running_limit(leaving=holder)
            if holder:
                self.shut_down(holder)
            try:
                self._start_or_rebuild(server)
            except BotError as exc:
                if holder:
                    raise BotError(f"{exc} **{holder.name}** is stopped. `/start` brings it back.") from exc
                raise
            return server

    def stop(self, name: str) -> Server:
        server = self.find(name)
        self._check_not_busy(server)
        if not server.running:
            raise BotError(f"**{server.name}** is already stopped.")
        self.shut_down(server)
        return server

    def shut_down(self, server: Server) -> None:
        container = self.client.containers.get(server.container_id)
        template = self.config.get().templates.get(server.template)
        commands = template.before_stop if template else ()
        if commands:  # the game may end by itself now, which must not look like a crash
            container.update(restart_policy={"Name": "no"})
        for command in commands:
            try:
                code, output = container.exec_run(command)
                if code:  # usually because the game is still loading
                    log.info("%s: '%s' did not work: %s", server.name, command, output[:300])
            except APIError as exc:
                log.warning("%s: '%s' did not work: %s", server.name, command, exc)
        container.stop(timeout=STOP_SECONDS)

    def restart(self, name: str) -> Server:
        server = self.find(name)
        self._check_not_busy(server)
        if not server.running:
            raise BotError(f"**{server.name}** is stopped. Use `/start` instead.")
        self.shut_down(server)
        self._start(self._up_to_date(server))
        return server

    def _start(self, container_id: str) -> None:
        container = self.client.containers.get(container_id)
        wanted = set(_bindings(container.attrs["HostConfig"].get("PortBindings")))
        for other in self.client.containers.list(ignore_removed=True):
            if wanted & set(_bindings(other.attrs["NetworkSettings"].get("Ports"))):
                log.error("%s cannot start: %s is using its port", container.name, other.name)
                raise PortTaken()
        try:
            if container.labels.get(f"{LABEL}managed") == "true":
                container.update(restart_policy=RESTART)  # shut_down can have turned it off
                self._edit_files(container)
                self._list_mods(container)
            container.start()
            container.reload()
            # After a failed start, some Docker versions start the container without its ports,
            # and keep doing so. _start_or_rebuild repairs that.
            on_bridge = container.attrs["HostConfig"]["NetworkMode"] in ("default", "bridge") or f"{LABEL}vpn" in container.labels
            if wanted and on_bridge and container.attrs["State"]["Running"]:
                if not set(_bindings(container.attrs["NetworkSettings"].get("Ports"))):
                    container.stop(timeout=10)
                    log.error("%s started without its port, so it was stopped again", container.name)
                    raise PortTaken()
        except APIError as exc:
            log.error("Docker could not start %s: %s", container_id[:12], exc)
            if "port is already allocated" in str(exc) or "address already in use" in str(exc):
                raise PortTaken() from exc
            raise BotError("Docker could not start it. The admin can see why in the bot log.") from exc

    def _start_or_rebuild(self, server: Server) -> None:
        """A container that failed on its port is made again, so that the next start is a clean one."""
        container_id = self._up_to_date(server)
        try:
            self._start(container_id)
        except PortTaken:
            server = self.find(server.name)
            template = self.config.get().templates.get(server.template)
            if template:
                self._rebuild(server, template, json.loads(server.values))
            else:
                log.error("If %s stays unreachable later, open it in Unraid and press Apply", server.name)
            raise

    def _up_to_date(self, server: Server) -> str:
        """Makes a server again if its address got another port, or its game takes mods since then."""
        template = self.config.get().templates.get(server.template)
        if server.owner_id is None or not template:
            return server.container_id
        container = self.client.containers.get(server.container_id)
        network = self._network(template, json.loads(server.values)).get("network", "")
        if network != container.labels.get(f"{LABEL}vpn", ""):
            self._rebuild(server, template, json.loads(server.values))  # no other way: it could show the home IP
            return self.find(server.name).container_id
        wanted = {inside for inside, folder in template.data.items() if template.mods and folder == template.mods.folder}
        old = bool(wanted - {m["Destination"] for m in container.attrs["Mounts"]})
        blocked = self._blocked(template, json.loads(server.values))
        old |= set(container.attrs["HostConfig"]["ExtraHosts"] or []) != {f"{host}:{ip}" for host, ip in blocked.items()}
        try:
            env = self._public_env(template, self._ports_again(container, template))
            old |= not env.items() <= dict(x.split("=", 1) for x in container.attrs["Config"]["Env"] if "=" in x).items()
            if template.same_ports:
                inside = {int(x.split("/")[0]) for x in container.attrs["HostConfig"]["PortBindings"] or {}}
                old |= inside != set(self._inside_ports(template, self._ports_again(container, template)))
            if old:
                self._rebuild(server, template, json.loads(server.values))
        except BotError as exc:
            log.warning("%s starts the way it was: %s", server.name, exc)
        return self.find(server.name).container_id

    @staticmethod
    def _is_listed(t: Template, values: dict[str, str]) -> bool:
        return t.listed if isinstance(t.listed, bool) else values.get(t.listed, "") not in ("", NOTHING)

    def _blocked(self, t: Template, values: dict[str, str]) -> dict[str, str]:
        return {} if self._is_listed(t, values) else dict.fromkeys(t.list_hosts, "127.0.0.1")

    def _public_ip(self, t: Template, ports: Ports) -> str:
        """The IP address that players use. For a tunnel that is the tunnel's, not our own."""
        pool = self.config.get().pools[t.port_pool]
        address = next((a for found, a in pool.items() if ports and found[: len(ports)] == ports), "")
        try:
            found = socket.getaddrinfo(address.rsplit(":", 1)[0], None, socket.AF_INET, socket.SOCK_STREAM) if address else []
        except (OSError, UnicodeError):
            log.warning("Could not look up the IP address of %s", address)
            found = []
        ips = sorted({entry[4][0] for entry in found})
        return next((ip for ip in ips if ipaddress.ip_address(ip).is_global), "")

    def _public_env(self, t: Template, ports: Ports) -> dict[str, str]:
        """Settings with the IP address of the tunnel. Without one the game has to find its own."""
        texts = {key: text for key, text in t.env.items() if PUBLIC_IP in text}
        ip = self._public_ip(t, ports) if texts else ""
        return {key: text.replace(PUBLIC_IP, ip) for key, text in texts.items() if ip}

    def how_to_join(self, server: Server) -> str:
        """Some games only take an IP address, and not the name that belongs to it."""
        template = self.config.get().templates.get(server.template)
        if not template or PUBLIC_IP not in template.how_to_join:
            return template.how_to_join if template else ""
        container = self.client.containers.get(server.container_id)
        ip, port = self._public_ip(template, self._ports_again(container, template)), server.address.rpartition(":")[2]
        typed = f"{ip}:{port}" if ip and port.isdigit() else server.address
        return template.how_to_join.replace(PUBLIC_IP, typed)

    def _network(self, t: Template, values: dict[str, str]) -> dict:
        """Public lists show the address that a server calls from. With a VPN, that is the VPN's.
        Without its network the server must not run, because then it would be the home address."""
        vpn = self.config.get().vpn
        if not vpn or not self._is_listed(t, values):
            return {}
        try:
            self.client.networks.get(vpn.network)
        except NotFound as exc:
            raise BotError("The VPN for this game is off, so it cannot run now. Ask an admin to turn it on.") from exc
        return {"network": vpn.network, "dns": [vpn.dns]}

    def vpn_problem(self) -> str | None:
        """Compares the address that a container gets on the VPN's network with our own."""
        vpn = self.config.get().vpn
        if not vpn:
            return None
        try:
            self.client.networks.get(vpn.network)
        except NotFound:
            return f"There is no Docker network `{vpn.network}` for the VPN. Games in a public list cannot start."
        ask = f"import urllib.request as r; print(r.urlopen('{WHAT_IS_MY_IP}', timeout=10).read().decode())"
        try:
            with urllib.request.urlopen(WHAT_IS_MY_IP, timeout=10) as answer:
                home = answer.read().decode().strip()
            there = self._helper(
                find_own_container(self.client).image.id, ["python", "-c", ask], {}, network=vpn.network, dns=[vpn.dns]
            )
        except (OSError, DockerException, BotError) as exc:
            log.warning("Could not test the VPN: %s", exc)
            return "Could not test the VPN. Try again later."
        if home in there.split():
            return f"`{vpn.network}` is not a VPN: it has the same public IP as this machine. Public lists would show it."
        if not re.search(r"^[0-9a-f.:]{7,45}\s*$", there.strip()):
            return f"The VPN on `{vpn.network}` does not reach the internet."
        return None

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
        template = self.template(template_key)
        if not template.ports:
            return [Slot((), "", (), None, 0)]
        cfg, servers = self.config.get(), self.list()
        # When sharing, only containers that friends cannot control block a port.
        shareable = {s.container_id for s in servers} if cfg.share_ports else set()
        blocked = set()
        for c in self.client.containers.list(all=True, ignore_removed=True):
            if c.id not in shareable:
                blocked |= host_ports(c)
        found = []
        for everything, address in cfg.pools[template.port_pool].items():
            ports = everything[: len(template.ports)]
            if len(ports) < len(template.ports) or blocked & set(ports):
                continue
            there = [s for s in servers if s.ports & set(ports)]
            running = next((s.name for s in there if s.running), None)
            found.append(Slot(ports, address, tuple(s.name for s in there), running, len(everything)))
        return found

    def template(self, key: str) -> Template:
        template = next((t for t in self.templates() if t.key == key), None)
        if template is None:
            raise BotError("That template does not exist. Pick one from the list.")
        return template

    def create(
        self,
        template_key: str,
        name: str,
        owner_id: int,
        port: str | None = None,
        raw: dict[str, str] | None = None,
    ) -> Server:
        """`raw` is the filled-in form. Without a port, the one with the fewest servers is used."""
        template = self.template(template_key)
        values = self._looked_up(template, template.clean(raw or {}), {})
        name = name.strip().lower().replace(" ", "-")
        if not NAME_RE.fullmatch(name):
            raise BotError("Names can use letters, numbers and dashes, 2 to 24 characters.")

        # Check first so nobody waits for a download that ends in "no", then again under the lock.
        self._check_can_create(template, name, owner_id, port)
        self._network(template, values)
        self._pull(template.image_for(values))
        with self._downloaded(template, values) as mods, self._lock:
            slot = self._check_can_create(template, name, owner_id, port)
            return self._create(template, name, owner_id, slot.ports, values, not slot.running, mods)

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
        needs = len(template.ports)
        if not slots and all(len(ports) < needs for ports in self.config.get().pools[template.port_pool]):
            raise BotError(
                f"{template.label} needs {needs} ports, and no address has that many. "
                "The admin can add one with `/setup ports`."
            )
        if not slots:
            hint = "Ask the admin." if self.config.get().share_ports else "Someone has to `/delete` one first."
            raise BotError(f"All {template.label} slots are in use. {hint}")
        if port and template.ports:
            slot = next((s for s in slots if port.strip() in (s.text, str(s.ports[0]))), None)
            if slot is None:
                options = ", ".join(s.text for s in slots)
                raise BotError(f"{template.label} cannot use that port now. Available: {options}")
        else:
            # Some games only show up in lists when their usual port is the same on the outside.
            # Otherwise, leave the long rows for the games that need them.
            usual = tuple(port for port, _ in template.ports)
            slot = min(slots, key=lambda s: (len(s.servers), s.ports != usual, s.size))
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
        self, t: Template, name: str, owner_id: int, ports: Ports, values: dict[str, str], start: bool, mods: dict | None
    ) -> Server:
        path = self.folder / name
        path.mkdir()
        container = None
        try:
            os.chown(path, *t.owner)
            container = self._new_container(t, name, owner_id, ports, values)
            self._write_files(t, name, self._answers(t, name, values, self._inside_ports(t, ports)))
            self._install_mods(t, name, mods)
            if start:
                self._start(container.id)
        except Exception as exc:
            if container is not None:
                container.remove(force=True)
            shutil.rmtree(path, ignore_errors=True)  # made above, so there is no older world in it
            if isinstance(exc, APIError):
                log.error("Docker could not create %s: %s", name, exc)
                raise BotError("Docker could not create it. The admin can see why in the bot log.") from exc
            raise
        return self.find(name)

    def _new_container(
        self, t: Template, name: str, owner_id: int, ports: Ports, values: dict[str, str], code: str | None = None
    ):
        inside_ports = self._inside_ports(t, ports)
        answers = self._answers(t, name, values, inside_ports)
        env = {"TZ": self.timezone, **{key: game_files.fill_env(text, answers) for key, text in t.env.items() if PUBLIC_IP not in text}}
        env |= self._public_env(t, ports)
        env |= {name: os.environ[name] for name in t.secrets if os.environ.get(name)}
        for option in t.options:
            env |= option.env(values.get(option.key, ""))
        if t.needs_minecraft_eula:
            env["EULA"] = "TRUE"
        network = self._network(t, values)
        labels = {f"{LABEL}vpn": network["network"]} if network else {}
        if t.join_code:
            code = code or "".join(randomness.choice(CODE_LETTERS) for _ in range(20))
            env[t.join_code] = labels[f"{LABEL}code"] = code
        if ports:
            labels |= {f"{LABEL}port": str(ports[0]), f"{LABEL}ports": ports_text(ports)}
        volumes = {}
        for inside, sub in t.data.items():
            folder = self.folder / name / sub
            if not folder.exists():
                folder.mkdir()
                os.chown(folder, *t.owner)
            volumes["/".join(filter(None, (self.host_folder, name, sub)))] = {
                "bind": inside,
                "mode": "ro" if inside in t.read_only else "rw",
            }
            above = [d for d in t.data if inside.startswith(f"{d.rstrip('/')}/")]
            if above:  # otherwise Docker makes the place for it as root, which the game cannot use
                outer = max(above, key=len)
                parts = [*filter(None, [t.data[outer], *inside[len(outer) :].split("/")])]
                with self._open_path(name, parts, t.owner):
                    pass
        return self.client.containers.create(
            t.image_for(values),
            name=PREFIX + name,
            environment=env,
            ports={
                f"{inside}/{p}": port
                for inside, (_, protos), port in zip(inside_ports, t.ports, ports, strict=True)
                for p in protos
            },
            volumes=volumes,
            **network,
            extra_hosts=self._blocked(t, values),
            mem_limit=t.memory,
            memswap_limit=t.memory,
            nano_cpus=int(t.cpus * 1_000_000_000),
            pids_limit=2048,
            cap_drop=["NET_RAW"],
            security_opt=["no-new-privileges:true"] if t.no_new_privileges else [],
            restart_policy=RESTART,
            tty=True,
            stdin_open=True,
            labels={
                f"{LABEL}managed": "true",
                f"{LABEL}name": name,
                f"{LABEL}owner": str(owner_id),
                f"{LABEL}template": t.key,
                f"{LABEL}options": json.dumps(values),
                **labels,
            },
        )

    def _inside_ports(self, t: Template, ports: Ports) -> Ports:
        """Many games tell players which port to use, so it is best if that is the real one."""
        usual = tuple(port for port, _ in t.ports)
        if not t.same_ports:
            return usual
        for n in range(1, len(usual)):  # a game that uses "the next port" cannot do without a row
            if usual[n] == usual[n - 1] + 1 and ports[n] != ports[n - 1] + 1:
                return usual
        return self._public_ports(t, ports)

    def _public_ports(self, t: Template, ports: Ports) -> Ports:
        """What players use: "12010-12012 play1.example.com:29928" is a tunnel from 29928-29930."""
        row = tuple(range(ports[0], ports[0] + len(ports)))
        for found, address in self.config.get().pools[t.port_pool].items():
            public = re.search(r":(\d{4,5})$", address)
            if ports == row == found[: len(ports)] and public:
                first = int(public[1])
                if 1024 <= first <= 65536 - len(ports):
                    return tuple(range(first, first + len(ports)))
        return ports

    @staticmethod
    def _answers(t: Template, name: str, values: dict[str, str], ports: Ports) -> dict[str, str]:
        """What the {{names}} in a game file stand for."""
        found = {"NAME": name}
        found |= {"PORT" + (str(n) if n > 1 else ""): str(port) for n, port in enumerate(ports, 1)}
        for option in t.options:
            value = values.get(option.key, option.default)
            found[option.key] = "" if value == NOTHING and option.choices else value
            if option.links:
                found |= option.env(found[option.key])
        return found

    @staticmethod
    def _place(t: Template, path: str) -> list[str]:
        """A path in the container, as steps from the server's folder."""
        inside = max((d for d in t.data if path.startswith(f"{d.rstrip('/')}/")), key=len)
        return [*filter(None, [t.data[inside], *path[len(inside) :].split("/")])]

    def _edits(self, container, before: dict[str, str] | None = None, missing: list | None = None):
        """Files of the game in which something has to change: (folders, file, new text, owner).

        Normally that is what was answered differently from `before`. Without it, only what the
        game could not take at its first start, such as the mods of a world that did not exist.
        """
        t = self.config.get().templates.get(container.labels.get(f"{LABEL}template"))
        if not t or not t.edits:
            return
        name = container.labels[f"{LABEL}name"]
        answers = self._answers(t, name, json.loads(container.labels[f"{LABEL}options"]), ())
        texts: dict[tuple[str, ...], tuple[str, str]] = {}
        for path, find, put, late in t.edits:
            used = game_files.names_in(put)
            if before is None and not (late and any(answers[n] for n in used)):
                continue  # an empty list: the admin may have filled in something by hand
            if before is not None and all(before.get(n) in (None, answers[n]) for n in used):
                continue
            parts = tuple(self._place(t, game_files.new_text(path, path, answers)))
            if parts not in texts:
                if not (self.folder / name).joinpath(*parts).is_file():
                    if missing is not None:
                        missing.append(path)
                    continue
                with self._open_path(name, list(parts[:-1]), t.owner) as fd:
                    texts[parts] = (self._read_file(fd, parts[-1]) or "",) * 2
            was, now = texts[parts]
            if before is None:  # the game writes the list in its own way, so look at what is in it
                wanted = [x for n in used for x in re.split(r"[\s,;]+", answers[n]) if x]
                if all(x in now for x in wanted):
                    continue
            new = game_files.new_text("a.xml" if put.lstrip().startswith("<") else path, put, answers)
            texts[parts] = was, re.sub(find, lambda _, new=new: new, now, count=1, flags=re.DOTALL)
        for parts, (was, now) in texts.items():
            if now != was:
                yield name, list(parts[:-1]), parts[-1], now, t.owner

    def _list_mods(self, container) -> None:
        """For games that only load the mods that are switched on in a .json of the world."""
        t = self.config.get().templates.get(container.labels.get(f"{LABEL}template"))
        if not t or not t.mods or not t.mods.names_in:
            return
        name = container.labels[f"{LABEL}name"]
        path, key = t.mods.names_in
        parts = self._place(t, game_files.new_text(path, path, self._answers(t, name, json.loads(container.labels[f"{LABEL}options"]), ())))
        try:
            if not (self.folder / name).joinpath(*parts).is_file():
                return
            names = []
            for folder in self._mod_folders(name, t):
                with self._open_path(name, [*t.mods.folder.split("/"), folder], t.owner) as fd:
                    file = next(f for f in os.listdir(fd) if f.lower() == t.mods.unzip.lower())
                    about = json.loads((self._read_file(fd, file) or "{}").lstrip("\ufeff"))
                about = about[0] if isinstance(about, list) and about else about
                names.append(next(str(v) for k, v in about.items() if k.lower() == "name"))
            with self._open_path(name, parts[:-1], t.owner) as fd:
                now = json.loads((self._read_file(fd, parts[-1]) or "{}").lstrip("\ufeff"))
                was = now.get(key) or []
                listed = [e for e in was if e.get("ModName") in names]
                have = {e.get("ModName") for e in listed}
                listed += [{"ModName": n, "ModVersionLastKnown": "---", "Enabled": True} for n in names if n not in have]
                if listed != was:
                    text = json.dumps({**now, key: listed}, ensure_ascii=False)
                    self._replace_file(fd, parts[-1], text.encode(), t.owner)
        except (OSError, ValueError, AttributeError, StopIteration, BotError) as exc:
            log.error("%s: could not switch on its mods: %s", container.name, exc)

    def _mod_folders(self, name: str, t: Template) -> list[str]:
        """Folders with a mod in them. The game can have others next to them, which are not listed."""
        found = []
        with self._open_path(name, t.mods.folder.split("/"), t.owner) as fd:
            for folder in sorted(os.listdir(fd)):
                if folder.startswith(".") or not _is_folder(folder, fd):
                    continue
                inside = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if not t.mods.unzip or t.mods.unzip.lower() in map(str.lower, os.listdir(inside)):
                        found.append(folder)
                finally:
                    os.close(inside)
        return found

    def _edit_files(self, container, before: dict[str, str] | None = None) -> None:
        try:
            for name, folders, file, text, owner in self._edits(container, before):
                with self._open_path(name, folders, owner) as fd:
                    self._replace_file(fd, file, text.encode("utf-8", "surrogateescape"), owner)
        except (OSError, BotError) as exc:
            log.error("%s: could not change its settings files: %s", container.name, exc)

    def finish_first_start(self, server: Server) -> bool:
        """Some games only take their mods once the world exists. Then a second start is needed."""
        try:
            container = self.client.containers.get(server.container_id)
            missing: list[str] = []  # some games only write the world when they stop
            if not any(self._edits(container, missing=missing)) and not missing:
                return False
        except (OSError, BotError, NotFound):
            return False
        with self._lock:
            self.shut_down(server)
            self._start(server.container_id)
        return True

    def _write_files(
        self, t: Template, name: str, answers: dict[str, str], before: dict[str, str] | None = None
    ) -> None:
        """The game's settings files. With `before`, only what was answered differently changes."""
        for path, text in t.files.items():
            parts = self._place(t, game_files.new_text(path, path, answers))
            with self._open_path(name, parts[:-1], t.owner) as fd:
                now = self._read_file(fd, parts[-1])
                if now is None:
                    content = game_files.new_text(path, text, answers)
                elif before is None:
                    continue
                else:
                    content = game_files.changed_text(path, text, answers, before, now)
                if content != now:
                    self._replace_file(fd, parts[-1], content.encode("utf-8", "surrogateescape"), t.owner)

    @staticmethod
    def _read_file(folder: int, name: str) -> str | None:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except FileNotFoundError:
            return None
        with open(fd, "rb") as file:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > BIGGEST_FILE:
                raise OSError(f"{name} is not a normal settings file")
            return file.read().decode("utf-8", "surrogateescape")

    @staticmethod
    def _replace_file(folder: int, name: str, content: bytes, owner: tuple[int, int]) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(".upload", dir_fd=folder)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with open(os.open(".upload", flags, 0o664, dir_fd=folder), "wb") as file:
            file.write(content)
            os.fchown(file.fileno(), *owner)
        os.rename(".upload", name, src_dir_fd=folder, dst_dir_fd=folder)

    # ---- change and delete

    def find_owned(self, name: str, user_id: int, is_admin: bool, action: str) -> Server:
        server = self.find(name)
        if server.owner_id is None:
            raise BotError(f"The bot did not make that server, so only the admin can {action} it in Unraid.")
        if server.owner_id != user_id and not is_admin:
            raise BotError(f"Only the person who created it, or an admin, can {action} it.")
        self._check_not_busy(server)
        return server

    def current_settings(self, name: str, user_id: int, is_admin: bool) -> tuple[Server, Template, dict]:
        server = self.find_owned(name, user_id, is_admin, "change")
        template = self.config.get().templates.get(server.template)
        if template is None:
            raise BotError("The template for that server is gone. Ask the admin.")
        if not template.options:
            raise BotError(f"{template.label} has no settings to change here.")
        return server, template, json.loads(server.values)

    def configure(self, name: str, user_id: int, is_admin: bool, raw: dict[str, str]) -> Server:
        """Builds the container again with new settings. The world, port and owner stay."""
        server, template, stored = self.current_settings(name, user_id, is_admin)
        if not is_admin:
            raw = {k: v for k, v in raw.items() if k not in {o.key for o in template.options if o.admin_only}}
        values = self._looked_up(template, template.clean(raw, stored), stored)
        self._pull(template.image_for(values))
        with self._downloaded(template, values, server.name) as mods, self._lock:
            server, template, _ = self.current_settings(name, user_id, is_admin)
            if server.running:
                self.shut_down(server)
            try:
                self._rebuild(server, template, values)
                self._install_mods(template, server.name, mods)
            except BotError:
                if server.running:
                    self._start(self.find(server.name).container_id)
                raise
            if server.running:
                self._start_or_rebuild(self.find(server.name))
            return self.find(server.name)

    def _ports_again(self, old, template: Template) -> Ports:
        """The same ports as before, also if the game file asks for more of them now."""
        needs = len(template.ports)
        if not needs:
            return ()
        had = parse_ports(old.labels.get(f"{LABEL}ports") or old.labels.get(f"{LABEL}port") or "?")
        if len(had) >= needs:
            return had[:needs]
        for ports in self.config.get().pools[template.port_pool]:
            if ports[0] == had[0] and len(ports) >= needs:
                return ports[:needs]
        raise BotError(f"{template.label} needs {needs} ports now, and this server's address has fewer. Ask the admin.")

    def _rebuild(self, server: Server, template: Template, values: dict[str, str]) -> None:
        """Swaps a stopped container for a new one. If that fails, the old one is put back."""
        old = self.client.containers.get(server.container_id)
        ports = self._ports_again(old, template)
        self._network(template, values)  # says what is wrong before anything changes
        old.rename(f"{PREFIX}{server.name}-old")
        new = None
        try:
            new = self._new_container(
                template, server.name, server.owner_id, ports, values, old.labels.get(f"{LABEL}code")
            )
            old_ports = {int(b["HostPort"]): int(inside.split("/")[0]) for inside, found in (old.attrs["HostConfig"]["PortBindings"] or {}).items() for b in found}
            stored = json.loads(server.values)
            before = self._answers(template, server.name, stored, tuple(old_ports.get(p, 0) for p in ports))
            # A question that is new since the last time: None if it was not answered now either.
            before |= {o.key: "\0" if o.key in values else None for o in template.options if o.key not in stored}
            now = self._answers(template, server.name, values, self._inside_ports(template, ports))
            self._write_files(template, server.name, now, before)
            self._edit_files(new, before)
        except Exception as exc:
            if new is not None:
                new.remove(force=True)
            old.rename(PREFIX + server.name)
            log.error("Could not rebuild %s: %s", server.name, exc)
            raise BotError("That did not work, so nothing was changed.") from exc
        old.remove()

    # ---- mods

    def _mods_of(self, name: str, user_id: int | None = None, is_admin: bool = False) -> tuple[Server, ModFolder]:
        """With a user: only if they may change the mods. Without: for looking."""
        server = self.find(name)
        if user_id is not None:
            server = self.find_owned(name, user_id, is_admin, "change the mods of")
            allowed = self.config.get().mod_uploads
            if allowed == "nobody" or (allowed == "admins" and not is_admin):
                raise BotError("Only an admin can do that here." if allowed == "admins" else "This is turned off.")
        template = self.config.get().templates.get(server.template)
        if template and template.mods is None and any(o.links for o in template.options):
            raise BotError(f"The mods of **{server.name}** are in `/settings`.")
        if template is None or template.mods is None:
            raise BotError(f"The bot does not manage mods for **{server.name}**.")
        return server, template.mods

    @contextlib.contextmanager
    def _open_path(self, name: str, parts: list[str], owner: tuple[int, int]):
        """Opens, and makes, a folder of a server. Games can write to their folder, so never
        follow a link they may have put there."""
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self.folder / name, flags)
        try:
            for part in parts:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
                    os.chown(part, *owner, dir_fd=fd, follow_symlinks=False)
                try:
                    deeper = os.open(part, flags, dir_fd=fd)
                except OSError as exc:
                    raise BotError(f"The {part} folder of that server is not usable. Ask the admin.") from exc
                os.close(fd)
                fd = deeper
            yield fd
        finally:
            os.close(fd)

    def _open_folder(self, server: Server, sub: str = ""):
        template = self.config.get().templates.get(server.template)
        owner = template.owner if template else (UNRAID_UID, UNRAID_GID)
        return self._open_path(server.name, sub.split("/") if sub else [], owner)

    def mods(self, name: str) -> list[str]:
        server, mods = self._mods_of(name)
        with self._open_folder(server, mods.folder) as fd:
            found = [f for f in os.listdir(fd) if f.lower().endswith(mods.files) and not f.startswith(".")]
        if mods.unzip is not None:
            found += self._mod_folders(server.name, self.config.get().templates[server.template])
        return sorted(set(found), key=str.lower)

    def missing_mods(self, server: Server) -> list[tuple[str, str]]:
        """(file, download page) of the mods that the game says it cannot download itself."""
        template = self.config.get().templates.get(server.template)
        if template is None or template.mods is None or not template.mods.missing_list:
            return []
        try:
            with self._open_folder(server) as base:
                fd = os.open(template.mods.missing_list, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=base)
                with open(fd, "rb") as file:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        return []
                    text = file.read(200_000).decode("utf-8", "replace")
        except OSError:
            return []
        rows = [re.split(r"\s{2,}", line.strip()) for line in text.splitlines()]
        return [(r[-2], r[-1]) for r in rows if len(r) >= 2 and r[-1].startswith("https://www.curseforge.com/")]

    def check_upload(self, name: str, user_id: int, is_admin: bool) -> Server:
        return self._mods_of(name, user_id, is_admin)[0]

    def save_mod(self, name: str, user_id: int, is_admin: bool, filename: str, content: bytes) -> str:
        server, mods = self._mods_of(name, user_id, is_admin)
        filename = re.sub(r"[^\w .+()\[\]'!&,-]", "_", filename).strip(" .")[-120:]
        magic = {".zip": b"PK", ".jar": b"PK", ".dll": b"MZ"}.get(Path(filename).suffix.lower(), b"")
        if not filename.lower().endswith(mods.files) or not content.startswith(magic):
            raise BotError(f"`{filename}` is not a mod file. This game uses {' or '.join(mods.files)}.")
        folder = mods.folder
        if (mods.unzip is not None or mods.flat) and filename.lower().endswith(".zip"):
            return self._unzip(server.name, self.config.get().templates[server.template], filename, io.BytesIO(content))

        def plain(text: str) -> str:  # Discord changes some characters in file names
            return re.sub(r"[^a-z0-9]", "", text.lower())

        for wanted, _ in self.missing_mods(server):
            if plain(wanted) == plain(filename) and "/" not in wanted:
                filename, folder = wanted, mods.missing_folder or folder
        with self._open_folder(server, folder) as fd:
            self._replace_file(fd, filename, content, self.config.get().templates[server.template].owner)
        return filename

    def _fetched(self, t: Template, name: str) -> dict[str, str]:
        """Mods that came from the list on the form, and their versions."""
        try:
            with self._open_path(name, t.mods.folder.split("/"), t.owner) as fd:
                found = json.loads(self._read_file(fd, FETCHED) or "{}")
                return {k: v for k, v in found.items() if re.fullmatch(r"\w+-\w+", k, re.ASCII) and _is_folder(k, fd)}
        except (OSError, ValueError, AttributeError):
            return {}

    def _looked_up(self, t: Template, values: dict[str, str], stored: dict[str, str]) -> dict[str, str]:
        return self._with_mod_names(t, self._with_required(t, values, stored), stored)

    @staticmethod
    def _with_required(t: Template, values: dict[str, str], stored: dict[str, str]) -> dict[str, str]:
        """Puts the mods that new Workshop items need on the form too, before the ones that need them."""
        for option in t.options:
            if not option.with_required or not values.get(option.key):
                continue
            now, had = option.items(values[option.key]), option.items(stored.get(option.key, ""))
            ordered = []
            for item in now:
                ordered += [x for x in ([item] if item in had else steam.required([item])) if x not in ordered]
            if ordered != now:
                values = {**values, option.key: "\n".join(ordered)}
        return values

    @staticmethod
    def _with_mod_names(t: Template, values: dict[str, str], stored: dict[str, str]) -> dict[str, str]:
        """Project Zomboid wants the Workshop item and the mod's own ID. Looks up the second one
        for items that are new on the form, and drops those of items that are gone."""
        if not t.mod_names:
            return values
        source, target, form = t.mod_names
        option = next(o for o in t.options if o.key == source)

        now, had = option.items(values.get(source, "")), option.items(stored.get(source, ""))
        changed = [x for x in dict.fromkeys(now + had) if (x in now) != (x in had)]
        found = steam.mod_ids(changed)
        names = [x.strip() for x in values.get(target, "").split(";") if x.strip()]
        for item in changed:
            for name in (form.replace("{}", x) for x in found.get(item, [])):
                if item in now and name not in names:
                    names.append(name)
                elif item not in now and name in names:
                    names.remove(name)
        return {**values, target: ";".join(names)}

    @contextlib.contextmanager
    def _downloaded(self, t: Template, values: dict[str, str], name: str | None = None):
        """Downloads the mods on the form that the server does not have yet. This can take a
        while, so it is done before anyone else has to wait. Gives title -> (version, .zip or folder)."""
        if t.mods and t.mods.workshop:
            option = next(o for o in t.options if o.key == t.mods.workshop[0])
            with self._from_workshop(t, option.items(values.get(option.key, "")), self._fetched(t, name) if name else {}) as ready:
                yield ready
            return
        option = next((o for o in t.options if t.mods and o.key == t.mods.thunderstore), None)
        if option is None:
            yield None
            return
        wanted = option.items(values.get(option.key, ""))
        had = self._fetched(t, name) if name else {}
        with contextlib.ExitStack() as files:
            ready = {}
            try:
                for title, (version, url) in thunderstore.resolve(wanted, t.mods.leave_out).items():
                    file = None
                    if had.get(title) != version:
                        file = files.enter_context(tempfile.TemporaryFile(dir=self.folder))
                        thunderstore.download(url, file)
                    ready[title] = (version, file)
            except thunderstore.ModError as exc:
                raise BotError(str(exc)) from exc
            yield ready

    @contextlib.contextmanager
    def _from_workshop(self, t: Template, items: list[str], had: dict[str, str]):
        """For games that cannot do this themselves. Runs steamcmd from the game's own image."""
        _, app, steamcmd = t.mods.workshop
        about = steam.about(items)
        if gone := [x for x in items if x not in about]:
            raise BotError(f"Steam does not know the Workshop item {', '.join(gone)}, or does not answer. Try again later.")
        needed = [x for x in items if had.get(about[x][0]) != about[x][1]]
        work = self.folder / "_downloads" / randomness.token_hex(8)
        try:
            if needed:
                work.mkdir(parents=True)
                orders = [a for x in needed for a in ("+workshop_download_item", app, x)]
                output = self._helper(
                    t.image,
                    [steamcmd, "+force_install_dir", "/work", "+login", "anonymous", *orders, "+quit"],
                    {f"{self.host_folder}/_downloads/{work.name}": {"bind": "/work", "mode": "rw"}},
                )
            ready = {}
            for item in items:
                title, version = about[item]
                folder = work / "steamapps" / "workshop" / "content" / app / item if item in needed else None
                if folder and not folder.is_dir():
                    log.error("Steam did not give Workshop item %s: %s", item, output[-1500:])
                    raise BotError(f"Steam did not give the mod {title.rpartition('-')[0]} ({item}). Is it a mod for this game?")
                ready[title] = (version, folder)
            yield ready
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _helper(self, image: str, command: list[str], volumes: dict, **network) -> str:
        container = self.client.containers.run(
            image,
            command[1:],
            entrypoint=command[0],
            detach=True,
            user="0:0",
            environment={"HOME": "/tmp"},
            volumes=volumes,
            cap_drop=["NET_RAW"],
            security_opt=["no-new-privileges:true"],
            nano_cpus=2_000_000_000,
            mem_limit="1g",
            pids_limit=512,
            labels={f"{LABEL}helper": "true", f"{LABEL}self": "false"},
            **network,
        )
        try:
            deadline = time.monotonic() + DOWNLOAD_SECONDS
            while container.status != "exited":
                if time.monotonic() > deadline:
                    raise BotError("Steam took too long. Try again later.")
                time.sleep(0.5)
                container.reload()
            return container.logs(tail=200).decode("utf-8", "replace")
        finally:
            container.remove(force=True)

    def _put_folder(self, name: str, t: Template, title: str, folder: Path) -> None:
        """Moves a downloaded mod to its place."""
        for path in [folder, *folder.rglob("*")]:
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise BotError(f"The mod {title} holds something that is not allowed in a mod.")
            os.chown(path, *t.owner, follow_symlinks=False)
            path.chmod(0o775 if path.is_dir() else 0o664)
        with self._open_path(name, t.mods.folder.split("/"), t.owner) as fd:
            shutil.rmtree(title, ignore_errors=True, dir_fd=fd)
            os.rename(folder, title, dst_dir_fd=fd)

    def _install_mods(self, t: Template, name: str, ready: dict | None) -> None:
        """Mods that people uploaded by hand are left alone."""
        had = self._fetched(t, name) if ready is not None else {}
        if not ready and not had:
            return
        for title, (_, file) in ready.items():
            if isinstance(file, Path):
                self._put_folder(name, t, title, file)
            elif file:
                self._unzip(name, t, f"{title}.zip", file)
        with self._open_path(name, t.mods.folder.split("/"), t.owner) as fd:
            for title in had.keys() - ready.keys():
                shutil.rmtree(title, ignore_errors=True, dir_fd=fd)
            self._replace_file(fd, FETCHED, json.dumps({k: v for k, (v, _) in ready.items()}).encode(), t.owner)

    def _unzip(self, name: str, t: Template, filename: str, content: BinaryIO) -> str:
        """Unpacks the mods in a .zip, each into a folder of its own. An older version is replaced."""
        owner, mods = t.owner, t.mods
        try:
            pack = zipfile.ZipFile(content)
            files = {tuple(i.filename.replace("\\", "/").split("/")): i for i in pack.infolist() if not i.is_dir()}
        except (zipfile.BadZipFile, ValueError) as exc:
            raise BotError(f"`{filename}` is damaged.") from exc
        for parts, info in files.items():
            link = stat.S_ISLNK(info.external_attr >> 16)
            if link or info.flag_bits & 1 or any(p in ("", ".", "..") or re.search(r"[\x00-\x1f:]", p) for p in parts):
                raise BotError(f"`{filename}` holds something that is not allowed in a mod.")
        if mods.flat:  # only the files that the game uses, next to each other
            files = {p[-1:]: i for p, i in files.items() if p[-1].lower().endswith(mods.files) and not p[-1].lower().endswith(".zip")}
            if not files:
                raise BotError(f"`{filename}` is not a mod for this game: there are no {', '.join(x for x in mods.files if x != '.zip')} files in it.")
        size = sum(i.file_size for i in files.values())
        if len(files) > MOST_MOD_FILES or size > MOST_MOD_BYTES or size > shutil.disk_usage(self.folder).free / 2:
            raise BotError(f"`{filename}` is too big when unpacked. Ask the admin to copy it into the server's folder.")
        roots = {(): filename[:-4]}
        if mods.unzip:
            found = sorted({p[:-1] for p in files if p[-1].lower() == mods.unzip.lower()}, key=lambda p: (len(p), p))
            roots = {}
            for root in found:
                if not any(root[: len(r)] == r for r in roots):
                    roots[root] = root[-1] if root else filename[:-4]
            if not roots:
                raise BotError(f"`{filename}` is not a mod for this game: there is no `{mods.unzip}` in it.")
        top = mods.folder.split("/")
        done = []
        if mods.flat:
            with self._open_path(name, top, owner) as fd:
                for (last,), info in files.items():
                    last = re.sub(r"[^\w .+()\[\]'!&,-]", "_", last)
                    self._unpack_file(filename, pack, info, fd, ".upload", owner)
                    os.rename(".upload", last, src_dir_fd=fd, dst_dir_fd=fd)
                    done.append(last)
            return ", ".join(done)
        for root, title in roots.items():
            title = re.sub(r"[^\w .+()\[\]'!&,-]", "_", title).strip(" .")[:80] or "mod"
            with self._open_path(name, top, owner) as fd:
                shutil.rmtree(".unzip", ignore_errors=True, dir_fd=fd)
            for parts, info in files.items():
                if parts[: len(root)] != root:
                    continue
                *folders, last = parts[len(root) :]
                with self._open_path(name, [*top, ".unzip", *folders], owner) as fd:
                    self._unpack_file(filename, pack, info, fd, last, owner)
            with self._open_path(name, top, owner) as fd:
                with contextlib.suppress(FileNotFoundError):
                    shutil.rmtree(title, dir_fd=fd)
                os.rename(".unzip", title, src_dir_fd=fd, dst_dir_fd=fd)
            done.append(title)
        return ", ".join(done)

    @staticmethod
    def _unpack_file(filename: str, pack: zipfile.ZipFile, info: zipfile.ZipInfo, fd: int, name: str, owner: tuple[int, int]) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=fd)
        try:
            with pack.open(info) as source, open(os.open(name, flags, 0o664, dir_fd=fd), "wb") as target:
                os.fchown(target.fileno(), *owner)
                shutil.copyfileobj(source, target)
        except (zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error) as exc:
            raise BotError(f"`{filename}` is damaged.") from exc

    def remove_mod(self, name: str, user_id: int, is_admin: bool, filename: str) -> str:
        server, mods = self._mods_of(name, user_id, is_admin)
        if filename not in self.mods(name):
            raise BotError("That mod is not on the server. Pick one from the list.")
        with self._open_folder(server, mods.folder) as fd:
            if _is_folder(filename, fd):
                shutil.rmtree(filename, dir_fd=fd)
            else:
                os.unlink(filename, dir_fd=fd)
        return filename

    def delete(self, name: str, user_id: int, is_admin: bool) -> str:
        """Removes the container. The world is moved to _deleted, never erased."""
        with self._lock:
            server = self.find_owned(name, user_id, is_admin, "delete")
            container = self.client.containers.get(server.container_id)
            if server.running:
                self.shut_down(server)
            container.remove()
            source = self.folder / server.name
            target = self.folder / "_deleted" / f"{server.name}-{time.strftime('%Y%m%d-%H%M%S')}"
            if source.exists():
                target.parent.mkdir(exist_ok=True)
                source.rename(target)
                template = self.config.get().templates.get(server.template)
                for again in template.backup_skip if template else ():  # the game itself can be 20 GB
                    shutil.rmtree(target / again, ignore_errors=True)
            return server.name

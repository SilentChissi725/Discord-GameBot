"""Finds and downloads mods from thunderstore.io, with the mods that they need."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import BinaryIO, Iterable

API = "https://thunderstore.io/api/experimental/package/"
HOSTS = ("https://thunderstore.io/", "https://gcdn.thunderstore.io/")
HEADERS = {"User-Agent": "GameBot (self-hosted Discord bot)"}
MOST_PACKAGES = 100
MOST_BYTES = 500 * 1024 * 1024
NAME = re.compile(r"(\w+)[-:/](\w+)(?:[-:](\d+\.\d+\.\d+))?")


class ModError(Exception):
    """The text is safe to show in Discord."""


def _open(url: str):
    if not url.startswith(HOSTS):
        raise ModError("Thunderstore sent an unexpected link.")
    return urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=60)


def _look_up(owner: str, name: str, version: str | None) -> dict:
    try:
        with _open(f"{API}{owner}/{name}/{version + '/' if version else ''}") as page:
            found = json.loads(page.read(5_000_000))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ModError(f"`{owner}-{name}` is not on Thunderstore.") from exc
        raise ModError("Thunderstore does not answer. Try again later.") from exc
    except (OSError, ValueError) as exc:
        raise ModError("Thunderstore does not answer. Try again later.") from exc
    return found if version else found["latest"]


def resolve(wanted: Iterable[str], leave_out: Iterable[str] = ()) -> dict[str, tuple[str, str]]:
    """"owner-name" -> (version, link). The versions that were asked for win over what mods ask for."""
    waiting = [(item, True) for item in wanted]
    found: dict[str, tuple[str, str]] = {}
    skip = {x.lower() for x in leave_out}
    asked: set[str] = set()
    while waiting:
        item, by_hand = waiting.pop(0)
        match = NAME.fullmatch(item)
        if not match:
            raise ModError(f"`{item[:100]}` is not a Thunderstore mod.")
        owner, name, version = match.groups()
        key = f"{owner}-{name}"
        if key.lower() in skip or key.lower() in asked:
            continue
        asked.add(key.lower())
        # Mods name the version that was new when they were made; the newest one is the safer pick.
        details = _look_up(owner, name, version if by_hand else None)
        found[key] = (details["version_number"], details["download_url"])
        waiting += [(need, False) for need in details.get("dependencies") or []]
        if len(found) > MOST_PACKAGES:
            raise ModError(f"That is more than {MOST_PACKAGES} mods.")
    return found


def download(url: str, target: BinaryIO) -> None:
    size = 0
    try:
        with _open(url) as source:
            while block := source.read(1 << 20):
                size += len(block)
                if size > MOST_BYTES:
                    raise ModError("One of the mods is too big.")
                target.write(block)
    except OSError as exc:
        raise ModError("A mod could not be downloaded from Thunderstore. Try again later.") from exc
    target.seek(0)

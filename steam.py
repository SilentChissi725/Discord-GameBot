"""Asks Steam about Workshop items. Needs no key."""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request

log = logging.getLogger("gamebot")
PAGE = "https://steamcommunity.com/sharedfiles/filedetails/?id="
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) GameBot"}
MOST_ITEMS = 100
URL = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"


def _details(items: list[str]) -> list[dict]:
    if not items:
        return []
    form = {"itemcount": len(items)} | {f"publishedfileids[{n}]": item for n, item in enumerate(items)}
    try:
        with urllib.request.urlopen(URL, urllib.parse.urlencode(form).encode(), timeout=30) as page:
            return json.loads(page.read(20_000_000))["response"]["publishedfiledetails"]
    except (OSError, ValueError, KeyError) as exc:
        log.warning("Steam did not answer about Workshop items: %s", exc)
        return []


def mod_ids(items: list[str]) -> dict[str, list[str]]:
    """Workshop item -> the "Mod ID" lines in its description, as Project Zomboid mods have them."""
    found = {}
    for item in _details(items):
        text = re.sub(r"\[/?\w+[^\]]*\]", "", item.get("description") or "")
        names = re.findall(r"(?im)^\W*mod\s*id\s*:[ \t]*([^\r\n;,]{1,100})", text)
        found[item["publishedfileid"]] = list(dict.fromkeys(n.strip().lstrip("\\") for n in names if n.strip()))
    return found


def required(items: list[str]) -> list[str]:
    """The items with everything that their Workshop pages say they need, in the order to load."""
    ordered: list[str] = []
    seen: set[str] = set()

    def visit(item: str) -> None:
        if item in seen or len(seen) >= MOST_ITEMS:
            return
        seen.add(item)
        for need in _needs(item):
            visit(need)
        ordered.append(item)

    for item in items:
        visit(item)
    return ordered


def _needs(item: str) -> list[str]:
    try:
        asked = urllib.request.Request(PAGE + item, headers=HEADERS)
        with urllib.request.urlopen(asked, timeout=30) as page:
            text = page.read(5_000_000).decode("utf-8", "replace")
    except OSError as exc:
        log.warning("Steam did not show the page of Workshop item %s: %s", item, exc)
        return []
    found = re.search(r'id="RequiredItems">(.*?)<!-- created by -->', text, re.DOTALL)
    return re.findall(r"filedetails/\?id=(\d+)", found[1]) if found else []


def about(items: list[str]) -> dict[str, tuple[str, str]]:
    """Workshop item -> (name for a folder, version). The version changes with every update."""
    found = {}
    for item in _details(items):
        if item.get("result") == 1:
            name = re.sub(r"\W+", "_", item.get("title") or "", flags=re.ASCII).strip("_")[:40] or "mod"
            found[item["publishedfileid"]] = (f"{name}-{item['publishedfileid']}", str(item.get("time_updated")))
    return found

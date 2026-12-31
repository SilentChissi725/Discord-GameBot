"""Asks Steam about Workshop items. Needs no key."""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request

log = logging.getLogger("gamebot")
URL = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"


def mod_ids(items: list[str]) -> dict[str, list[str]]:
    """Workshop item -> the "Mod ID" lines in its description, as Project Zomboid mods have them."""
    if not items:
        return {}
    form = {"itemcount": len(items)} | {f"publishedfileids[{n}]": item for n, item in enumerate(items)}
    try:
        with urllib.request.urlopen(URL, urllib.parse.urlencode(form).encode(), timeout=30) as page:
            details = json.loads(page.read(20_000_000))["response"]["publishedfiledetails"]
    except (OSError, ValueError, KeyError) as exc:
        log.warning("Steam did not answer about Workshop items: %s", exc)
        return {}
    found = {}
    for item in details:
        text = re.sub(r"\[/?\w+[^\]]*\]", "", item.get("description") or "")
        names = re.findall(r"(?im)^\W*mod\s*id\s*:[ \t]*([^\r\n;,]{1,100})", text)
        found[item["publishedfileid"]] = list(dict.fromkeys(n.strip().lstrip("\\") for n in names if n.strip()))
    return found

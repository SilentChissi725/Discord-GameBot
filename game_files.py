"""Fills in a game's own settings files, for games that keep names and passwords there.

A game file can hold for example:

    files:
      /data/server.ini: |
        ServerName={{NAME}}
        ServerPassword={{PASSWORD}}

A part in [[double brackets]] is left out when a value in it is empty. For a list, the part
in {{#MODS}}<id>{{.}}</id>{{/MODS}} is repeated for every item. In "env", <<json {"a": "{{A}}"}>> becomes base64.

The file is written when the server is made. After that it belongs to the game and the
admin: /settings only changes the lines whose answers changed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from xml.sax.saxutils import escape

PLACE = re.compile(r"\{\{(\w+)(?:\|(\w+))?(?::(hash|salt))?\}\}")  # {{A|B}}: B if A is empty
EACH = re.compile(r"\{\{#(\w+)\}\}(.*?)\{\{/\1\}\}", re.DOTALL)
ENCODED = re.compile(r"<<json (.*?)>>", re.DOTALL)
NAMES = re.compile(r"\{\{#?(\w+)(?:\|(\w+))?(?::(?:hash|salt))?\}\}")
OPTIONAL = re.compile(r"\[\[(.*?)\]\]")


def _drop_empty(text: str, values: dict[str, str]) -> str:
    """Leaves out [[parts]] in which a value is empty."""

    def part(found: re.Match) -> str:
        names = [m[1] for m in PLACE.finditer(found[1])]
        if not names:
            return found[0]  # not meant for us
        return found[1] if all(values.get(n) for n in names) else ""

    return OPTIONAL.sub(part, text)


def fill_env(text: str, values: dict[str, str]) -> str:
    def encode(found: re.Match) -> str:  # for images that take their settings as one token
        filled = Filler("a.json", found[1], values).fill(found[1])
        return base64.urlsafe_b64encode(json.dumps(json.loads(filled)).encode()).decode().rstrip("=")

    text = ENCODED.sub(encode, text)
    return PLACE.sub(lambda m: values.get(m[1], m[0]) or values.get(m[2], ""), _drop_empty(text, values))


def unknown_names(text: str, known: set[str]) -> list[str]:
    return [name for name in names_in(text) if name not in known]


def names_in(text: str) -> list[str]:
    return [name for m in NAMES.finditer(text) for name in m.groups() if name]


class Filler:
    """Writes values in the way that the kind of file needs."""

    def __init__(self, path: str, text: str, values: dict[str, str]):
        self.values = values
        self.salt = os.urandom(16)
        if path.lower().endswith(".json"):
            self.quote = lambda v: json.dumps(v)[1:-1]
        elif text.lstrip().startswith("<"):
            self.quote = lambda v: escape(v, {'"': "&quot;"})
        else:
            self.quote = str

    def _value(self, found: re.Match) -> str:
        value, form = self.values[found[1]] or self.values.get(found[2], ""), found[3]
        if form and value:  # Space Engineers only accepts a password in this form
            made = hashlib.pbkdf2_hmac("sha1", value.encode(), self.salt, 10_000, 20)
            return base64.b64encode(made if form == "hash" else self.salt).decode()
        return self.quote(value)

    def fill(self, text: str) -> str:
        def each(found: re.Match) -> str:
            items = filter(None, re.split(r"[\s,;]+", self.values[found[1]]))
            return "".join(found[2].replace("{{.}}", self.quote(item)) for item in items)

        return PLACE.sub(self._value, _drop_empty(EACH.sub(each, text), self.values))


def new_text(path: str, text: str, values: dict[str, str]) -> str:
    return Filler(path, text, values).fill(text)


def _squeeze(line: str) -> str:
    return re.sub(r"\s", "", line)


def changed_text(path: str, text: str, values: dict[str, str], before: dict[str, str], now: str) -> str:
    """`now` is what is in the file. Lines that nobody answered differently stay as they are."""
    filler = Filler(path, text, values)
    template = text.split("\n")
    lines = now.replace("\r\n", "\n").split("\n")

    def find(line: str) -> int | None:
        start = _squeeze(line.split("{{")[0]).replace("[[", "")
        return next((i for i, have in enumerate(lines) if start and _squeeze(have).startswith(start)), None)

    for number, line in enumerate(template):
        names = names_in(line)
        at = find(line)
        if all(values[n] == before.get(n) or (at is not None and before.get(n) is None) for n in names):
            continue
        filled = filler.fill(line)
        if at is not None:
            indent = re.match(r"\s*", lines[at])[0]
            lines[at] = indent + filled.strip()
            continue
        # The game left the line out, so it goes below the one it was under.
        above = next((at for t in reversed(template[:number]) if (at := find(t)) is not None), None)
        if above is None:
            return filler.fill(text)
        lines.insert(above + 1, filled)
    return "\n".join(lines)

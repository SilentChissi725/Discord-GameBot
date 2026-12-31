"""Turns an Unraid app template (.xml) into the same settings that a game file holds."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

# Pages and consoles for the admin. Behind a public address they would invite break-ins.
ADMIN_PORT = re.compile(r"web|rcon|telnet|vnc|admin|console|api", re.I)
SYSTEM_PATHS = ("/var/run", "/run", "/dev", "/proc", "/sys", "/etc", "/boot")
# Worth asking friends about. Everything else keeps the value from the template.
ASK = re.compile(r"(server|world|session)[ _-]*name|(server|join|game)[ _-]*(password|pwd)|max[ _-]*players", re.I)
NEVER_ASK = re.compile(r"admin|rcon|steam|spectator|telnet", re.I)


def file_key(stem: str) -> str:
    """Unraid saves its templates as my-Name.xml."""
    return re.sub(r"[^\w-]+", "-", stem.removeprefix("my-")).strip("-")


def _hint(text: str) -> str:
    text = re.sub(r"<[^>]*>", " ", text.replace("&lt;", "<").replace("&gt;", ">"))
    first = re.split(r"(?<=[.!?])\s|\n|\(", text.strip())[0]
    first = re.sub(r"\s+", " ", first).strip()
    return first if len(first) <= 100 else first[:97] + "..."


def convert(text: str) -> dict:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"this is not a readable Unraid template: {exc}") from exc
    image = (root.findtext("Repository") or "").strip()
    configs = root.findall("Config")
    if root.tag != "Container" or not image:
        raise ValueError("this is not an Unraid app template")
    if not configs:
        raise ValueError("this template is too old. Open the app in Unraid, press Apply, and use the new file")
    if (root.findtext("Privileged") or "").strip().lower() == "true":
        raise ValueError("this app wants full access to the machine (Privileged), so friends cannot get it")
    if (root.findtext("PostArgs") or "").strip():
        raise ValueError("this app uses Post Arguments, which are not supported")

    web_ports = set(re.findall(r"\[PORT:(\d+)\]", root.findtext("WebUI") or ""))
    ports, folders, env, options = [], [], {}, {}
    for c in configs:
        kind, name, target = c.get("Type"), c.get("Name") or "", (c.get("Target") or "").strip()
        value = (c.text or "").strip() or (c.get("Default") or "").split("|")[0]
        if not target:
            continue
        if kind == "Port":
            if target[0].isdigit() and target not in web_ports and not ADMIN_PORT.search(name):
                protocol = "tcp" if (c.get("Mode") or "tcp").lower() == "tcp" else "udp"
                ports.append(f"{target}/{protocol}")
        elif kind == "Path":
            if not target.startswith(SYSTEM_PATHS) and target.strip("/"):
                folders.append(target.rstrip("/"))
        elif kind == "Variable" and target != "TZ":
            env[target] = value
            if len(options) < 5 and not NEVER_ASK.search(name + target) and (ASK.search(name) or ASK.search(target)):
                options[target] = {"label": name[:45] or target, "hint": _hint(c.get("Description") or ""), "default": value}
    if not ports:
        raise ValueError("this app lists no ports for players. Make a .yml file for it instead")
    if not folders:
        raise ValueError("this app lists no folders, so its worlds would be lost")

    ports.sort(key=lambda p: int(re.match(r"\d+", p)[0]))  # the main port is nearly always the lowest
    folders = list(dict.fromkeys(folders))
    names = [f.rpartition("/")[2] for f in folders]
    if len(folders) == 1:
        data = folders[0]
    elif len(set(names)) == len(names):
        data = folders
    else:
        data = {f: f.strip("/").replace("/", "-") for f in folders}
    limit = re.search(r"(?:--memory|-m)[= ]\s*['\"]?(\d+[bkmg])", root.findtext("ExtraParams") or "", re.I)
    return {
        "label": (root.findtext("Name") or "").strip() or image,
        "image": image,
        "data": data,
        "ports": ports,
        "memory": limit[1].lower() if limit else "8g",
        "cpus": 4,
        "no_new_privileges": False,  # many of these images switch users in a way that needs it off
        "env": env,
        "options": options,
    }

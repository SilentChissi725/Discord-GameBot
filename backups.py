"""Backups of the servers that the bot made.

Packing and unpacking runs in a throwaway container that sees one server's folder and has no
network. Game files are not trusted: a mod could plant links to files outside its folder, and
in there such a link leads nowhere.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from docker.errors import APIError

from servers import LABEL, STOP_SECONDS, UNRAID_GID, UNRAID_UID, BotError, PortTaken, Server, Servers, Template

log = logging.getLogger("gamebot")

FILE_RE = re.compile(r"(\d{8}-\d{6})\.tar\.gz")
SPARE_BYTES = 2 * 1024**3
PACK_SECONDS = 3 * 60 * 60


@dataclass(frozen=True)
class Backup:
    file: str
    made: float
    size: int

    @property
    def label(self) -> str:
        return f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(self.made))} · {size_text(self.size)}"


def size_text(size: float) -> str:
    return f"{size / 1024**3:.1f} GB" if size >= 1024**3 else f"{max(size / 1024**2, 0.1):.1f} MB"


class Backups:
    def __init__(self, servers: Servers, image: str, folder: Path, host_folder: str):
        self.servers = servers
        self.image = image  # any image with busybox; the bot uses its own
        self.folder = folder
        self.host_folder = host_folder.rstrip("/")

    def list(self, name: str) -> list[Backup]:
        """Newest first."""
        found = []
        for path in (self.folder / name).glob("*.tar.gz"):
            if FILE_RE.fullmatch(path.name):
                info = path.stat()
                found.append(Backup(path.name, info.st_mtime, info.st_size))
        return sorted(found, key=lambda b: b.file, reverse=True)

    def list_for(self, name: str, user_id: int, is_admin: bool) -> list[Backup]:
        return self.list(self.servers.find_owned(name, user_id, is_admin, "restore").name)

    def clean_up(self) -> None:
        """At startup: the bot may have been stopped in the middle of a backup."""
        client = self.servers.client
        for helper in client.containers.list(all=True, filters={"label": f"{LABEL}helper=true"}):
            helper.remove(force=True)
        for part in self.folder.glob("*/unfinished"):
            part.unlink()
        for server in self.servers.list():
            template = self.servers.config.get().templates.get(server.template)
            if template and server.status == "running":
                self._unpause(client.containers.get(server.container_id), template)

    def _unpause(self, container, template: Template) -> None:
        for command in template.backup_after:
            code, output = container.exec_run(command)
            if code:
                log.error("%s: '%s' failed: %s", container.name, command, output[:500])

    # ---- making

    def make_for(self, name: str, user_id: int, is_admin: bool) -> tuple[Server, Backup, str]:
        server = self.servers.find_owned(name, user_id, is_admin, "make backups of")
        return self.make(server.name)

    def make(self, name: str) -> tuple[Server, Backup, str]:
        """Returns the server, the backup and a remark for the user."""
        with self.servers.working(name, "backed up") as server:
            template = self._template(server)
            if server.status == "starting" and template.backup_before:
                raise BotError(f"**{server.name}** is still starting. Try again when it is up.")
            self._check_space(server)
            container = self.servers.client.containers.get(server.container_id)
            remark = ""
            if server.running and template.backup_before:
                try:
                    for command in template.backup_before:
                        code, output = container.exec_run(command)
                        if code:
                            log.error("%s: '%s' failed: %s", server.name, command, output[:500])
                            raise BotError("The game did not pause saving, so no backup was made.")
                    backup = self._pack(server, template)
                finally:
                    self._unpause(container, template)
            else:
                if server.running:
                    container.stop(timeout=STOP_SECONDS)
                try:
                    backup = self._pack(server, template)
                finally:
                    if server.running:
                        remark = self._start_again(server)
            self._remove_old(server.name)
            return server, backup, remark

    def _template(self, server: Server) -> Template:
        template = self.servers.config.get().templates.get(server.template)
        if template is None:
            raise BotError("The template for that server is gone. Ask the admin.")
        return template

    def _check_space(self, server: Server) -> None:
        size = 0
        top = self.servers.folder / server.name
        for folder, inside, files in os.walk(top):
            if Path(folder) == top:
                inside[:] = [f for f in inside if f not in self._template(server).backup_skip]
            for file in files:
                try:
                    size += os.lstat(os.path.join(folder, file)).st_size
                except OSError:
                    pass  # gone in the meantime
        self.folder.mkdir(exist_ok=True)
        if shutil.disk_usage(self.folder).free < size + SPARE_BYTES:
            raise BotError("There is not enough free disk space for a backup. Tell the admin.")

    def _pack(self, server: Server, template: Template) -> Backup:
        target = self.folder / server.name
        target.mkdir(exist_ok=True)
        part = target / "unfinished"
        final = target / f"{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
        inside = [f"./{f}" for f in os.listdir(self.servers.folder / server.name) if f not in template.backup_skip]
        try:
            self._run(
                ["busybox", "tar", "-czf", "/backup/unfinished", "-C", "/data", *(inside or ["."])],
                {
                    f"{self.servers.host_folder}/{server.name}": {"bind": "/data", "mode": "ro"},
                    f"{self.host_folder}/{server.name}": {"bind": "/backup", "mode": "rw"},
                },
            )
            os.chown(part, UNRAID_UID, UNRAID_GID)
            part.rename(final)
        finally:
            part.unlink(missing_ok=True)
        info = final.stat()
        log.info("Backed up %s (%s)", server.name, size_text(info.st_size))
        return Backup(final.name, info.st_mtime, info.st_size)

    def _run(self, command: list[str], volumes: dict) -> None:
        container = self.servers.client.containers.run(
            self.image,
            command,
            detach=True,
            user="0:0",
            volumes=volumes,
            network_mode="none",
            cap_drop=["ALL"],
            cap_add=["DAC_OVERRIDE", "CHOWN", "FOWNER"],
            security_opt=["no-new-privileges:true"],
            nano_cpus=2_000_000_000,
            mem_limit="256m",
            labels={f"{LABEL}helper": "true", f"{LABEL}self": "false"},
        )
        try:
            deadline = time.monotonic() + PACK_SECONDS
            while container.status != "exited":
                if time.monotonic() > deadline:
                    raise BotError("It took too long, so it was stopped.")
                time.sleep(0.5)
                container.reload()
            if container.attrs["State"]["ExitCode"]:
                log.error("Backup container failed: %s", container.logs(tail=20).decode("utf-8", "replace"))
                raise BotError("The backup files could not be written or read. The admin can see why in the bot log.")
        finally:
            container.remove(force=True)

    def _start_again(self, server: Server) -> str:
        try:
            self.servers.start_unlocked(server)
        except PortTaken:
            return f"**{server.name}** stays stopped, because its port is in use now."
        except (BotError, APIError) as exc:
            log.error("%s did not start again: %s", server.name, exc)
            return f"**{server.name}** did not start again. Use `/start`."
        return ""

    def _remove_old(self, name: str) -> None:
        for old in self.list(name)[self.servers.config.get().backup_keep :]:
            (self.folder / name / old.file).unlink()

    # ---- restoring

    def restore(self, name: str, user_id: int, is_admin: bool, file: str) -> tuple[Server, str]:
        """The current files are kept in _deleted, so a restore can be undone by hand."""
        owned = self.servers.find_owned(name, user_id, is_admin, "restore")
        if file not in {b.file for b in self.list(owned.name)}:
            raise BotError("That backup does not exist. Pick one from the list.")
        with self.servers.working(owned.name, "restored") as server:
            current = self.servers.folder / server.name
            stamp = time.strftime("%Y%m%d-%H%M%S")
            aside = self.servers.folder / "_deleted" / f"{server.name}-before-restore-{stamp}"
            aside.parent.mkdir(exist_ok=True)
            if server.running:
                self.servers.client.containers.get(server.container_id).stop(timeout=STOP_SECONDS)
            current.rename(aside)
            try:
                current.mkdir()
                template = self.servers.config.get().templates.get(server.template)
                os.chown(current, *(template.owner if template else (UNRAID_UID, UNRAID_GID)))
                self._run(
                    ["busybox", "tar", "-xzf", f"/backup/{file}", "-C", "/data"],
                    {
                        f"{self.servers.host_folder}/{server.name}": {"bind": "/data", "mode": "rw"},
                        f"{self.host_folder}/{server.name}": {"bind": "/backup", "mode": "ro"},
                    },
                )
            except Exception:
                current.rename(aside.with_name(f"{server.name}-failed-restore-{stamp}"))
                aside.rename(current)
                if server.running:
                    self._start_again(server)
                raise
            for kept in template.backup_skip if template else ():  # saves downloading the game again
                if (aside / kept).is_dir() and not (current / kept).exists():
                    (aside / kept).rename(current / kept)
            log.info("Restored %s from %s", server.name, file)
            return server, self._start_again(server) if server.running else ""

    def forget(self, name: str) -> None:
        """After a server is deleted: a new one with the same name must not see these."""
        if (self.folder / name).exists():
            (self.folder / name).rename(self.folder / f"_deleted-{name}-{time.strftime('%Y%m%d-%H%M%S')}")

    # ---- automatic

    def run_due(self) -> None:
        """Running servers are only backed up if the game can pause saving. Others wait until they are stopped."""
        cfg = self.servers.config.get()
        if not cfg.backup_hours:
            return
        for server in self.servers.list():
            template = cfg.templates.get(server.template)
            if server.owner_id is None or template is None or server.name in self.servers.busy:
                continue
            last = next((b.made for b in self.list(server.name)), 0)
            if time.time() - last < cfg.backup_hours * 3600:
                continue
            if server.running:
                due = server.status == "running" and bool(template.backup_before)
            else:
                due = self._stopped_at(server) > last  # nothing changed otherwise
            if due:
                try:
                    self.make(server.name)
                except BotError as exc:
                    log.warning("No automatic backup of %s: %s", server.name, exc)
                except Exception:
                    log.exception("The automatic backup of %s failed", server.name)

    def _stopped_at(self, server: Server) -> float:
        state = self.servers.client.containers.get(server.container_id).attrs["State"]
        if state["FinishedAt"].startswith("0001"):
            return 0
        return datetime.fromisoformat(state["FinishedAt"]).timestamp()

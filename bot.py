"""Discord side: slash commands, who may use them, and the replies."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable, Iterable

import discord
import docker
from discord import app_commands

from backups import Backups, size_text
from servers import (
    BotError,
    ConfigFile,
    Option,
    PortBusy,
    Server,
    Servers,
    Slot,
    find_host_folder,
    find_own_container,
    write_built_in,
)
from settings import Settings
from setup_commands import Setup
from version import VERSION

log = logging.getLogger("gamebot")

CONFIG = Path("/config/config.yml")
GAMES = Path("/games")
BACKUPS = Path("/backups")  # optional; otherwise a folder next to the games
BACKUP_CHECK_SECONDS = 10 * 60
MAX_MOD_BYTES = 100 * 1024 * 1024
WATCH_SECONDS = 2 * 60 * 60
REPLY_SECONDS = 14 * 60  # Discord allows replies to a command for 15 minutes
ICONS = {"running": "🟢", "starting": "🟡", "restarting": "🟠", "paused": "⏸️", "not responding": "🔴"}


def explain(error: Exception) -> str:
    """What Discord gets to see. Details of unexpected errors stay in the log."""
    if isinstance(error, BotError):
        return f"❌ {error}"
    log.error("Command failed", exc_info=error)
    return "❌ Something went wrong. The admin can see details in the bot log."


async def answer_error(interaction: discord.Interaction, error: Exception) -> None:
    text = explain(error)
    if interaction.type is discord.InteractionType.autocomplete:
        return
    try:
        if interaction.response.is_done():
            await interaction.edit_original_response(content=text, view=None)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException as exc:
        log.warning("Could not show the error in Discord: %s", exc)


class Tree(app_commands.CommandTree):
    """Runs before every command, button list and name suggestion."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        setup = (interaction.data or {}).get("name") == "setup"
        if self.client.is_owner(interaction) if setup else self.client.is_allowed(interaction):
            return True
        if interaction.type is discord.InteractionType.autocomplete:
            await interaction.response.autocomplete([])
        else:
            text = "Only the owner of this bot can do that." if setup else "You need the game server role for this."
            await interaction.response.send_message(text, ephemeral=True)
        return False

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await answer_error(interaction, getattr(error, "original", error))


class GameBot(discord.Client):
    def __init__(self, servers: Servers, backups: Backups, settings: Settings):
        super().__init__(
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        self.servers = servers
        self.backups = backups
        self.settings = settings
        self.owners: set[int] = set()
        self.watching: dict[str, object] = {}
        self.tree = Tree(self)
        self.registered = False
        self.apply_settings()

    def apply_settings(self) -> None:
        self.guild = discord.Object(self.settings.get("guild_id", 0))
        self.player_role = self.settings.get("player_role") or None
        self.admin_role = self.settings.get("admin_role") or None
        self.servers.max_running = self.settings.get("max_running", 3)
        self.servers.per_person = self.settings.get("per_person", 2)
        self.servers.minecraft_eula = self.settings.get("minecraft_eula", False)

    def is_owner(self, interaction: discord.Interaction) -> bool:
        """Whoever made the bot in Discord's Developer Portal. Nobody else can point it at a server."""
        return interaction.user.id in self.owners

    def load_commands(self, guild_id: int) -> None:
        """Every Discord server the bot is in gets /setup. The rest only goes to the chosen one."""
        guild = discord.Object(guild_id)
        self.tree.clear_commands(guild=guild)
        self.tree.add_command(Setup(self), guild=guild)
        if guild_id == self.guild.id:
            add_commands(self)

    async def register_commands(self, guilds: list[discord.Guild] | None = None) -> None:
        for guild in self.guilds if guilds is None else guilds:
            self.load_commands(guild.id)
            try:
                await self.tree.sync(guild=guild)
            except discord.HTTPException as exc:
                log.error("Could not add the commands in %s: %s", guild, exc)

    def _role_ids(self, interaction: discord.Interaction) -> set[int]:
        if interaction.guild_id != self.guild.id:
            return set()
        return {role.id for role in getattr(interaction.user, "roles", [])}

    def is_admin(self, interaction: discord.Interaction) -> bool:
        return self.admin_role is not None and self.admin_role in self._role_ids(interaction)

    def is_allowed(self, interaction: discord.Interaction) -> bool:
        is_player = self.player_role is not None and self.player_role in self._role_ids(interaction)
        return is_player or self.is_admin(interaction)

    async def setup_hook(self) -> None:
        app = await self.application_info()
        self.owners = {app.team.owner_id if app.team else app.owner.id}
        self.backup_task = asyncio.create_task(self.back_up_regularly())

    async def on_ready(self) -> None:
        log.info("Connected to Discord as %s", self.user)
        if not self.registered:  # also called after every lost connection
            self.registered = True
            await self.register_commands()
        if not self.guilds:
            log.warning("The bot is in no Discord server yet. Invite it with the link from the README.")
        elif self.guild.id == 0:
            log.warning("Almost done: run /setup general in Discord.")
        elif self.get_guild(self.guild.id) is None:
            log.error("The bot is not in the Discord server that was set. Invite it, or run /setup general in another one.")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.register_commands([guild])

    async def back_up_regularly(self) -> None:
        while True:
            await asyncio.sleep(BACKUP_CHECK_SECONDS)
            try:
                await asyncio.to_thread(self.backups.run_due)
            except Exception:
                log.exception("The check for due backups failed")

    async def start_server(
        self, interaction: discord.Interaction, name: str, replace: str | None = None
    ) -> None:
        """Used by /start and by the switch button. The interaction is already answered."""
        try:
            server = await asyncio.to_thread(self.servers.start, name, replace)
        except PortBusy as exc:
            await self.offer_switch(interaction, exc.server, exc.holder)
            return
        instead = f" instead of {replace}" if replace else ""
        log.info("%s (%s) started %s%s", interaction.user, interaction.user.id, server.name, instead)
        await interaction.edit_original_response(content=f"🟡 Starting **{server.name}**…", view=None)
        await self.announce_when_ready(interaction, server)

    async def offer_switch(
        self, interaction: discord.Interaction, server: Server, holder: Server, intro: str = ""
    ) -> None:
        await interaction.edit_original_response(
            content=f"{intro}**{holder.name}** is running on the port they share. Switch to "
            f"**{server.name}**? **{holder.name}** is saved and stopped, and anyone playing on it is disconnected.",
            view=Switch(self, interaction, server.name, holder.name),
        )

    async def announce_when_ready(self, interaction: discord.Interaction, server: Server) -> None:
        """Waits until the game has finished loading, then pings the person who asked."""
        me = self.watching[server.name] = object()
        began = time.monotonic()
        steady = restarting = 0
        starts: set[str] = set()
        second_start = False
        text = f"⚠️ **{server.name}** is still not up after {WATCH_SECONDS // 3600} hours. Ask the admin to check its log."
        while time.monotonic() - began < WATCH_SECONDS:
            await asyncio.sleep(5)
            if self.watching.get(server.name) is not me:
                return  # started again in the meantime, and that start has its own watcher
            status = await asyncio.to_thread(self.servers.status_of, server)
            steady = steady + 1 if status == "running" else 0
            if steady >= 2 and not second_start:
                second_start = True
                if await asyncio.to_thread(self.servers.finish_first_start, server):
                    steady = 0
                    continue
            if steady >= 2:
                template = self.servers.config.get().templates.get(server.template)
                tip = f"\n{template.how_to_join}" if template and template.how_to_join else ""
                text = f"🟢 **{server.name}** is up. {where(server)}{tip}"
                break
            if status in ("stopped", "removed"):
                text = f"⚫ **{server.name}** is no longer running."
                break
            if status != "running":  # many games start again so quickly that the status never shows it
                starts.add(await asyncio.to_thread(self.servers.started_at, server))
            if status == "restarting" or len(starts) > 2:
                trouble = await asyncio.to_thread(self.servers.trouble, server)
                if trouble:
                    await asyncio.to_thread(self.servers.shut_down, server)
                    text = f"⚠️ **{server.name}** cannot start, so I stopped it. {trouble}"
                    break
            if status == "restarting":
                restarting += 1
                missing = await asyncio.to_thread(self.servers.missing_mods, server)
                if missing:
                    text = missing_text(server, missing)
                    break
                if restarting >= 12:  # a minute in total
                    text = f"⚠️ **{server.name}** keeps restarting. Ask the admin to check its log."
                    break
        self.watching.pop(server.name, None)
        await self.tell(interaction, text, late=time.monotonic() - began > REPLY_SECONDS)

    async def finish(self, interaction: discord.Interaction, began: float, text: str) -> None:
        """Puts the result in the first reply, or in a message if that took too long for Discord."""
        if time.monotonic() - began > REPLY_SECONDS:
            await self.tell(interaction, text, late=True)
        else:
            await interaction.edit_original_response(content=text)

    async def tell(self, interaction: discord.Interaction, text: str, late: bool) -> None:
        """A reply under the command, or once Discord no longer allows that, a message."""
        text = f"{interaction.user.mention} {text}"
        ways = [interaction.channel, interaction.user] if late else [interaction.followup]
        for way in filter(None, ways):
            try:
                await way.send(text)
                return
            except discord.HTTPException as exc:
                log.info("Could not post an update: %s", exc)
        log.warning("Nobody could be told: %s", text)


def where(server: Server) -> str:
    if server.by_code:
        return f"Join with this code: `{server.address}`"
    return f"Join at `{server.address}`" if server.address else "Ask the admin for the address."


class OptionsForm(discord.ui.Modal):
    """The pop-up form. Its fields come from the template's options."""

    def __init__(
        self,
        title: str,
        options: Iterable[Option],
        values: dict[str, str],
        done: Callable[[discord.Interaction, dict[str, str]], Awaitable[None]],
    ):
        super().__init__(title=title[:45], timeout=15 * 60)
        self.done = done
        self.fields: dict[str, discord.ui.Select | discord.ui.TextInput] = {}
        for option in options:
            value = values.get(option.key, option.default)
            if option.choices:
                if value not in option.choices:
                    value = option.default
                field = discord.ui.Select(
                    options=[
                        discord.SelectOption(label=text[:100], value=key, default=key == value)
                        for key, text in option.choices.items()
                    ]
                )
            else:
                field = discord.ui.TextInput(
                    default=value or None,
                    required=option.required,
                    max_length=4000 if option.links else 200,
                    style=discord.TextStyle.paragraph if option.links else discord.TextStyle.short,
                )
            self.fields[option.key] = field
            self.add_item(
                discord.ui.Label(text=option.label[:45], description=option.hint[:100] or None, component=field)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.done(
            interaction,
            {
                key: field.values[0] if isinstance(field, discord.ui.Select) else field.value
                for key, field in self.fields.items()
            },
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await answer_error(interaction, error)


class Pages(discord.ui.View):
    """Discord forms are short, so the settings that matter less have a form of their own."""

    def __init__(self, title: str, options: tuple[Option, ...], values: dict[str, str], user_id: int, done):
        super().__init__(timeout=10 * 60)
        self.title, self.values, self.user_id, self.done = title, values, user_id, done
        more = [o for o in options if o.more]
        self.pages = [[o for o in options if not o.more], more[:5], more[5:]]
        if not self.pages[2]:
            self.remove_item(self.even_more)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    async def show(self, interaction: discord.Interaction, page: int) -> None:
        await interaction.response.send_modal(OptionsForm(self.title, self.pages[page], self.values, self.done))

    @discord.ui.button(label="Main settings", style=discord.ButtonStyle.primary)
    async def main(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.show(interaction, 0)

    @discord.ui.button(label="More settings", style=discord.ButtonStyle.secondary)
    async def more(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.show(interaction, 1)

    @discord.ui.button(label="Even more settings", style=discord.ButtonStyle.secondary)
    async def even_more(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.show(interaction, 2)

    async def on_error(self, interaction: discord.Interaction, error: Exception, _: discord.ui.Item) -> None:
        await answer_error(interaction, error)


class UploadForm(discord.ui.Modal, title="Upload mods"):
    files = discord.ui.Label(
        text="Mod files",
        description="Up to 10 at once. Uploading a file with the same name replaces it.",
        component=discord.ui.FileUpload(min_values=1, max_values=10),
    )

    def __init__(self, bot: GameBot, server: str, admin: bool):
        super().__init__(timeout=15 * 60)
        self.bot, self.server, self.admin = bot, server, admin

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        lines = []
        for file in self.files.component.values:
            # "title" keeps the real name when Discord had to change it
            name = f"{file.title}{Path(file.filename).suffix}" if file.title else file.filename
            try:
                if file.size > MAX_MOD_BYTES:
                    raise BotError(f"`{name}` is too big.")
                saved = await asyncio.to_thread(
                    self.bot.servers.save_mod,
                    self.server,
                    interaction.user.id,
                    self.admin,
                    name,
                    await file.read(),
                )
            except Exception as exc:
                lines.append(explain(exc))
            else:
                log.info("%s (%s) uploaded %s to %s", interaction.user, interaction.user.id, saved, self.server)
                lines.append(f"✅ `{saved}`")
        lines.append(f"Use `/restart` on **{self.server}** to load them.")
        await interaction.edit_original_response(content="\n".join(lines)[:2000])

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await answer_error(interaction, error)


def missing_text(server: Server, missing: list[tuple[str, str]]) -> str:
    lines = [
        f"📦 **{server.name}** needs {len(missing)} mod(s) that CurseForge only lets people download by hand.",
        "Download each one, add them with `/mod-upload`, then use `/restart`.",
    ]
    for file, page in missing:
        line = f"- [{file}](<{page}>)"
        if sum(len(x) + 1 for x in lines) + len(line) > 1800:
            lines.append("- …and more. They are listed again after the next restart.")
            break
        lines.append(line)
    return "\n".join(lines)


def slot_label(slot: Slot) -> str:
    if slot.running:
        state = f"{slot.running} is running"
    elif slot.servers:
        state = f"shared with {', '.join(slot.servers)}"
    else:
        state = "free"
    return " · ".join(part for part in (slot.text, slot.address, state) if part)[:100]


class Switch(discord.ui.View):
    """Everyone in the channel sees this button, so it checks the role itself."""

    def __init__(self, bot: GameBot, shown_by: discord.Interaction, name: str, holder: str):
        super().__init__(timeout=120)
        self.bot, self.shown_by, self.name, self.holder = bot, shown_by, name, holder

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.bot.is_allowed(interaction):
            return True
        await interaction.response.send_message("You need the game server role for this.", ephemeral=True)
        return False

    async def on_timeout(self) -> None:
        with contextlib.suppress(discord.HTTPException):
            await self.shown_by.edit_original_response(
                content=f"Nothing was switched. `/start` **{self.name}** whenever you want it.", view=None
            )

    @discord.ui.button(label="Switch", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=f"🟠 Saving and stopping **{self.holder}**, then starting **{self.name}**…", view=None
        )
        try:
            await self.bot.start_server(interaction, self.name, replace=self.holder)
        except Exception as exc:
            await interaction.edit_original_response(content=explain(exc), view=None)


class ConfirmDelete(discord.ui.View):
    def __init__(self, bot: GameBot, name: str, user_id: int, admin: bool):
        super().__init__(timeout=60)
        self.bot, self.name, self.user_id, self.admin = bot, name, user_id, admin

    @discord.ui.button(label="Delete it", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content=f"Deleting **{self.name}**…", view=None)
        try:
            await asyncio.to_thread(self.bot.servers.delete, self.name, self.user_id, self.admin)
            await asyncio.to_thread(self.bot.backups.forget, self.name)
        except Exception as exc:
            text = explain(exc)
        else:
            log.info("%s (%s) deleted %s", interaction.user, self.user_id, self.name)
            text = f"🗑️ **{self.name}** is deleted. The admin still has the world."
        await interaction.edit_original_response(content=text)


class ConfirmRestore(discord.ui.View):
    def __init__(self, bot: GameBot, server: Server, label: str, file: str, admin: bool):
        super().__init__(timeout=60)
        self.bot, self.server, self.label, self.file, self.admin = bot, server, label, file, admin

    @discord.ui.button(label="Restore it", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        name = self.server.name
        await interaction.response.edit_message(content=f"🟠 Restoring **{name}**…", view=None)
        began = time.monotonic()
        started = False
        try:
            server, remark = await asyncio.to_thread(
                self.bot.backups.restore, name, interaction.user.id, self.admin, self.file
            )
        except Exception as exc:
            text = explain(exc)
        else:
            log.info("%s (%s) restored %s from %s", interaction.user, interaction.user.id, name, self.file)
            text = f"✅ **{name}** is back to {self.label}. {remark}".strip()
            started = server.running and not remark
        await self.bot.finish(interaction, began, text)
        if started:
            await self.bot.announce_when_ready(interaction, server)


def add_commands(bot: GameBot) -> None:
    tree, servers = bot.tree, bot.servers

    async def names(_: discord.Interaction, typed: str) -> list[app_commands.Choice[str]]:
        found = await asyncio.to_thread(servers.list)
        return [
            app_commands.Choice(name=f"{s.name} ({s.status})"[:100], value=s.name)
            for s in found
            if typed.lower() in s.name.lower()
        ][:25]

    async def templates(_: discord.Interaction, typed: str) -> list[app_commands.Choice[str]]:
        found = await asyncio.to_thread(servers.templates)
        return [
            app_commands.Choice(name=t.label[:100], value=t.key)
            for t in found
            if typed.lower() in t.label.lower()
        ][:25]

    async def ports(interaction: discord.Interaction, typed: str) -> list[app_commands.Choice[str]]:
        template = getattr(interaction.namespace, "template", None)
        if not template:
            return []
        try:
            found = await asyncio.to_thread(servers.slots, template)
        except BotError:
            return []
        choices = [app_commands.Choice(name=slot_label(s), value=s.text[:100]) for s in found if s.ports]
        return [c for c in choices if typed.lower() in c.name.lower()][:25]

    def note(interaction: discord.Interaction, action: str) -> None:
        log.info("%s (%s) %s", interaction.user, interaction.user.id, action)

    @tree.command(name="servers", description="Show all game servers", guild=bot.guild)
    async def servers_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        found = await asyncio.to_thread(servers.list)
        lines = [
            f"{ICONS.get(s.status, '⚫')} **{s.name}** · {s.status}"
            + (f" · `{s.address}`" if s.address else "")
            for s in found
        ]
        text = "\n".join(lines) or "No servers yet. Make one with `/create`."
        await interaction.edit_original_response(content=text[:2000])

    @tree.command(name="start", description="Start a game server", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def start(interaction: discord.Interaction, server: str) -> None:
        await interaction.response.defer()
        await bot.start_server(interaction, server)

    @tree.command(name="stop", description="Save and stop a game server", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def stop(interaction: discord.Interaction, server: str) -> None:
        await interaction.response.defer()
        found = await asyncio.to_thread(servers.stop, server)
        note(interaction, f"stopped {found.name}")
        await interaction.edit_original_response(content=f"⚫ **{found.name}** is stopped.")

    @tree.command(name="restart", description="Restart a game server", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def restart(interaction: discord.Interaction, server: str) -> None:
        await interaction.response.defer()
        found = await asyncio.to_thread(servers.restart, server)
        note(interaction, f"restarted {found.name}")
        await interaction.edit_original_response(content=f"🟡 Restarting **{found.name}**…")
        await bot.announce_when_ready(interaction, found)

    @tree.command(name="create", description="Make a new game server", guild=bot.guild)
    @app_commands.describe(
        template="Which game",
        name="Letters, numbers and dashes",
        port="Which address to use. Leave empty to let the bot pick",
    )
    @app_commands.autocomplete(template=templates, port=ports)
    async def create(
        interaction: discord.Interaction, template: str, name: str, port: str | None = None
    ) -> None:
        async def make(answer: discord.Interaction, raw: dict[str, str]) -> None:
            chosen.clean(raw)  # a typing mistake is answered privately, before anything is posted
            await answer.response.defer(thinking=True)  # a form needs this to get a message to edit
            found = await asyncio.to_thread(servers.create, template, name, answer.user.id, port, raw)
            note(answer, f"created {found.name} from {template}")
            if found.running:
                await answer.edit_original_response(
                    content=f"🟡 Created **{found.name}**. The first start downloads the game, "
                    "and a big modpack can take 10 to 20 minutes. I will ping you when you can join."
                )
                await bot.announce_when_ready(answer, found)
                return
            holder = await asyncio.to_thread(servers.port_holder, found)
            if holder:
                await bot.offer_switch(answer, found, holder, f"✅ Created **{found.name}**. ")
            else:
                await answer.edit_original_response(
                    content=f"✅ Created **{found.name}**. Use `/start` to turn it on."
                )

        chosen = await asyncio.to_thread(servers.template, template)
        if chosen.options:
            first = [o for o in chosen.options if not o.more]
            await interaction.response.send_modal(OptionsForm(chosen.label, first, {}, make))
        else:
            await make(interaction, {})

    @tree.command(name="settings", description="Change a server you created", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def settings(interaction: discord.Interaction, server: str) -> None:
        admin = bot.is_admin(interaction)

        async def save(answer: discord.Interaction, raw: dict[str, str]) -> None:
            template.clean(raw, values)
            values.update(raw)
            await answer.response.defer(thinking=True)  # a form needs this to get a message to edit
            await answer.edit_original_response(content=f"🟠 Changing **{found.name}**…")
            changed = await asyncio.to_thread(servers.configure, found.name, answer.user.id, admin, raw)
            note(answer, f"changed the settings of {found.name}")
            if changed.running:
                await answer.edit_original_response(content=f"🟡 Restarting **{found.name}** with the new settings…")
                await bot.announce_when_ready(answer, changed)
            else:
                await answer.edit_original_response(content=f"✅ Saved. `/start` **{found.name}** to use it.")

        found, template, values = await asyncio.to_thread(
            servers.current_settings, server, interaction.user.id, admin
        )
        options = tuple(o for o in template.options if admin or not o.admin_only)
        if any(o.more for o in options):
            pages = Pages(found.name, options, values, interaction.user.id, save)
            await interaction.response.send_message(f"Settings of **{found.name}**", view=pages, ephemeral=True)
        else:
            await interaction.response.send_modal(OptionsForm(found.name, options, values, save))

    @tree.command(name="backup", description="Save a copy of a server", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def backup(interaction: discord.Interaction, server: str) -> None:
        await interaction.response.defer()
        began = time.monotonic()
        try:
            found, made, remark = await asyncio.to_thread(
                bot.backups.make_for, server, interaction.user.id, bot.is_admin(interaction)
            )
        except Exception as exc:
            text = explain(exc)
        else:
            note(interaction, f"backed up {found.name}")
            text = f"💾 **{found.name}** is backed up ({size_text(made.size)}). `/restore` brings it back. {remark}"
        await bot.finish(interaction, began, text)

    async def backup_files(interaction: discord.Interaction, typed: str) -> list[app_commands.Choice[str]]:
        try:
            found = await asyncio.to_thread(
                bot.backups.list_for,
                getattr(interaction.namespace, "server", None) or "",
                interaction.user.id,
                bot.is_admin(interaction),
            )
        except BotError:
            return []
        return [app_commands.Choice(name=b.label, value=b.file) for b in found if typed in b.label][:25]

    @tree.command(name="restore", description="Bring back a backup of a server", guild=bot.guild)
    @app_commands.describe(server="Which server", backup="Which backup")
    @app_commands.autocomplete(server=names, backup=backup_files)
    async def restore(interaction: discord.Interaction, server: str, backup: str) -> None:
        await interaction.response.defer(ephemeral=True)
        admin = bot.is_admin(interaction)
        found = await asyncio.to_thread(servers.find_owned, server, interaction.user.id, admin, "restore")
        chosen = next((b for b in await asyncio.to_thread(bot.backups.list, found.name) if b.file == backup), None)
        if chosen is None:
            raise BotError("That backup does not exist. Pick one from the list.")
        await interaction.edit_original_response(
            content=f"Put **{found.name}** back to {chosen.label}? Everything since then is undone, and "
            "players are disconnected. The admin can still get the current files back.",
            view=ConfirmRestore(bot, found, chosen.label, chosen.file, admin),
        )

    async def mod_names(interaction: discord.Interaction, typed: str) -> list[app_commands.Choice[str]]:
        try:
            found = await asyncio.to_thread(servers.mods, getattr(interaction.namespace, "server", None) or "")
        except BotError:
            return []
        fitting = [m for m in found if typed.lower() in m.lower() and len(m) <= 100]
        return [app_commands.Choice(name=m, value=m) for m in fitting][:25]

    @tree.command(name="mods", description="Show the mods on a server", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def mods(interaction: discord.Interaction, server: str) -> None:
        await interaction.response.defer(ephemeral=True)
        found = await asyncio.to_thread(servers.mods, server)
        text = f"**{len(found)} mods**\n" + "\n".join(f"- `{m}`" for m in found) if found else "No mods yet."
        await interaction.edit_original_response(content=text if len(text) <= 2000 else text[:1990] + "`…")

    @tree.command(name="mod-upload", description="Add mod files to a server", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def mod_upload(interaction: discord.Interaction, server: str) -> None:
        admin = bot.is_admin(interaction)
        found = await asyncio.to_thread(servers.check_upload, server, interaction.user.id, admin)
        await interaction.response.send_modal(UploadForm(bot, found.name, admin))

    @tree.command(name="mod-remove", description="Remove a mod file from a server", guild=bot.guild)
    @app_commands.describe(server="Which server", mod="Which mod")
    @app_commands.autocomplete(server=names, mod=mod_names)
    async def mod_remove(interaction: discord.Interaction, server: str, mod: str) -> None:
        await interaction.response.defer()
        gone = await asyncio.to_thread(
            servers.remove_mod, server, interaction.user.id, bot.is_admin(interaction), mod
        )
        note(interaction, f"removed {gone} from {server}")
        await interaction.edit_original_response(
            content=f"🗑️ Removed `{gone}`. Use `/restart` to apply it. Mods from the `/settings` list come back, so remove them there."
        )

    @tree.command(name="delete", description="Delete a server you created", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def delete(interaction: discord.Interaction, server: str) -> None:
        await interaction.response.defer(ephemeral=True)
        admin = bot.is_admin(interaction)
        found = await asyncio.to_thread(servers.find_owned, server, interaction.user.id, admin, "delete")
        await interaction.edit_original_response(
            content=f"Delete **{found.name}**? This frees its slot. The world is kept in a backup folder.",
            view=ConfirmDelete(bot, found.name, interaction.user.id, admin),
        )


# ---------------------------------------------------------------- startup


def setting(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "").strip() or default
    if value is None:
        sys.exit(f"{name} is empty. Edit the container in Unraid and fill it in.")
    return value


def number(name: str) -> int | None:
    value = os.environ.get(name, "").strip()
    if value and not value.isdigit():
        sys.exit(f"{name} must be a number, not '{value}'.")
    return int(value) if value else None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.client").addFilter(lambda r: "voice will NOT" not in r.getMessage())
    log.info("GameBot %s", VERSION)

    token = setting("DISCORD_TOKEN")
    from_container = {
        "guild_id": number("DISCORD_SERVER_ID"),
        "player_role": number("PLAYER_ROLE_ID"),
        "admin_role": number("ADMIN_ROLE_ID"),
        "max_running": number("MAX_RUNNING"),
        "per_person": number("SERVERS_PER_PERSON"),
        "minecraft_eula": setting("MINECRAFT_EULA", "false").lower() == "true",
    }
    if from_container["guild_id"] and from_container["guild_id"] in (
        from_container["player_role"],
        from_container["admin_role"],
    ):
        sys.exit("A role ID is the same as the server ID. That is the @everyone role, so use another one.")

    if not CONFIG.exists():
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).with_name("config.default.yml"), CONFIG)
        os.chown(CONFIG, 99, 100)
        log.info("Wrote a starter config.yml.")
    try:
        write_built_in(CONFIG.with_name("templates"))
    except OSError as exc:
        log.warning("Could not write the examples in the templates folder: %s", exc)
    try:
        settings = Settings(CONFIG.with_name("settings.json"), from_container)
        config = ConfigFile(CONFIG, settings.overlay)
    except ValueError as exc:
        sys.exit(f"config.yml or settings.json has a mistake: {exc}")

    try:
        client = docker.DockerClient(base_url="unix:///var/run/docker.sock", timeout=180)
        me = find_own_container(client)
        games = find_host_folder(me, str(GAMES))
        if games is None:
            sys.exit(f"The '{GAMES}' folder is not mapped in the container settings.")
        servers = Servers(client, config, GAMES, games, timezone=setting("TZ", "Etc/UTC"))
        own = find_host_folder(me, str(BACKUPS))
        backups = Backups(
            servers,
            me.attrs["Image"],
            BACKUPS if own else GAMES / "_backups",
            own or f"{servers.host_folder}/_backups",
        )
        bot = GameBot(servers, backups, settings)
        servers.rename_containers()
        backups.clean_up()
        found = servers.list()
    except (docker.errors.DockerException, RuntimeError) as exc:
        sys.exit(f"Docker is not available to the bot: {exc}")

    log.info("Servers: %s", ", ".join(s.name for s in found) or "none yet")
    log.info("Templates: %s", ", ".join(t.label for t in servers.templates()) or "none")
    for name in config.get().existing.keys() - {s.name for s in found}:
        log.warning("'%s' is listed as an existing server, but there is no container with that exact name.", name)

    try:
        bot.run(token, log_handler=None)
    except discord.LoginFailure:
        sys.exit("Discord rejected the bot token. Copy it again from the Developer Portal.")


if __name__ == "__main__":
    main()

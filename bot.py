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

import discord
import docker
from discord import app_commands

from servers import BotError, ConfigFile, PortBusy, Server, Servers, Slot, find_host_folder

log = logging.getLogger("gamebot")

CONFIG = Path("/config/config.yml")
GAMES = Path("/games")
WATCH_SECONDS = 12 * 60  # Discord allows follow-up messages for 15 minutes
ICONS = {"running": "🟢", "starting": "🟡", "restarting": "🟠", "paused": "⏸️"}


def explain(error: Exception) -> str:
    """What Discord gets to see. Details of unexpected errors stay in the log."""
    if isinstance(error, BotError):
        return f"❌ {error}"
    log.error("Command failed", exc_info=error)
    return "❌ Something went wrong. The admin can see details in the bot log."


class Tree(app_commands.CommandTree):
    """Runs before every command, button list and name suggestion."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.client.is_allowed(interaction):
            return True
        if interaction.type is discord.InteractionType.autocomplete:
            await interaction.response.autocomplete([])
        else:
            await interaction.response.send_message("You need the game server role for this.", ephemeral=True)
        return False

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        text = explain(getattr(error, "original", error))
        if interaction.type is discord.InteractionType.autocomplete:
            return
        if interaction.response.is_done():
            await interaction.edit_original_response(content=text, view=None)
        else:
            await interaction.response.send_message(text, ephemeral=True)


class GameBot(discord.Client):
    def __init__(self, servers: Servers, guild_id: int, player_role: int, admin_role: int | None):
        super().__init__(
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        self.servers = servers
        self.guild = discord.Object(guild_id)
        self.player_role = player_role
        self.admin_role = admin_role
        self.tree = Tree(self)
        add_commands(self)

    def _role_ids(self, interaction: discord.Interaction) -> set[int]:
        if interaction.guild_id != self.guild.id:
            return set()
        return {role.id for role in getattr(interaction.user, "roles", [])}

    def is_admin(self, interaction: discord.Interaction) -> bool:
        return self.admin_role is not None and self.admin_role in self._role_ids(interaction)

    def is_allowed(self, interaction: discord.Interaction) -> bool:
        return self.is_admin(interaction) or self.player_role in self._role_ids(interaction)

    async def setup_hook(self) -> None:
        await self.tree.sync(guild=self.guild)

    async def on_ready(self) -> None:
        log.info("Connected to Discord as %s", self.user)
        if self.get_guild(self.guild.id) is None:
            log.error("The bot is not in the Discord server you set. Invite it first.")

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
        """Waits for the game to come up, then pings the person who asked."""
        began = time.monotonic()
        steady = 0
        text = f"**{server.name}** is still starting. `/servers` shows when it is up."
        while time.monotonic() - began < WATCH_SECONDS:
            await asyncio.sleep(5)
            status = await asyncio.to_thread(self.servers.status_of, server)
            if status == "running":
                steady += 1
                if steady >= 4:  # up for 20 seconds, not crashing in a loop
                    text = f"🟢 **{server.name}** is up. {where(server)}"
                    break
            elif status == "starting":
                steady = 0
            elif status in ("stopped", "removed"):
                text = f"⚫ **{server.name}** is no longer running."
                break
            else:
                steady = 0
                if time.monotonic() - began > 120:
                    text = f"⚠️ **{server.name}** keeps restarting. Ask the admin to check its log."
                    break
        try:
            await interaction.followup.send(f"{interaction.user.mention} {text}")
        except discord.HTTPException as exc:
            log.warning("Could not post the update for %s: %s", server.name, exc)


def where(server: Server) -> str:
    return f"Join at `{server.address}`" if server.address else "Ask the admin for the address."


def slot_label(slot: Slot) -> str:
    if slot.running:
        state = f"{slot.running} is running"
    elif slot.servers:
        state = f"shared with {', '.join(slot.servers)}"
    else:
        state = "free"
    return " · ".join(part for part in (str(slot.port), slot.address, state) if part)[:100]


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
        except Exception as exc:
            text = explain(exc)
        else:
            log.info("%s (%s) deleted %s", interaction.user, self.user_id, self.name)
            text = f"🗑️ **{self.name}** is deleted. The admin still has the world."
        await interaction.edit_original_response(content=text)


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
        choices = [app_commands.Choice(name=slot_label(s), value=str(s.port)) for s in found]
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

    @tree.command(name="create", description="Make a new game server from a template", guild=bot.guild)
    @app_commands.describe(
        template="Which game",
        name="Letters, numbers and dashes",
        port="Which address to use. Leave empty to let the bot pick",
        minecraft_name="Minecraft only: your username, to make you operator",
    )
    @app_commands.autocomplete(template=templates, port=ports)
    async def create(
        interaction: discord.Interaction,
        template: str,
        name: str,
        port: str | None = None,
        minecraft_name: str | None = None,
    ) -> None:
        await interaction.response.defer()
        found = await asyncio.to_thread(
            servers.create, template, name, interaction.user.id, minecraft_name, port
        )
        note(interaction, f"created {found.name} from {template}")
        if not found.running:
            holder = await asyncio.to_thread(servers.port_holder, found)
            if holder:
                await bot.offer_switch(interaction, found, holder, f"✅ Created **{found.name}**. ")
            else:
                await interaction.edit_original_response(
                    content=f"✅ Created **{found.name}**. Use `/start` to turn it on."
                )
            return
        await interaction.edit_original_response(
            content=f"🟡 Created **{found.name}**. The first start downloads the game, so give it a few minutes."
        )
        await bot.announce_when_ready(interaction, found)

    @tree.command(name="delete", description="Delete a server you created", guild=bot.guild)
    @app_commands.describe(server="Which server")
    @app_commands.autocomplete(server=names)
    async def delete(interaction: discord.Interaction, server: str) -> None:
        await interaction.response.defer(ephemeral=True)
        admin = bot.is_admin(interaction)
        found = await asyncio.to_thread(servers.check_can_delete, server, interaction.user.id, admin)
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


def number(name: str, default: str | None = None) -> int:
    value = setting(name, default)
    if not value.isdigit():
        sys.exit(f"{name} must be a number, not '{value}'.")
    return int(value)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.client").addFilter(lambda r: "voice will NOT" not in r.getMessage())

    token = setting("DISCORD_TOKEN")
    guild_id = number("DISCORD_SERVER_ID")
    player_role = number("PLAYER_ROLE_ID")
    admin_role = number("ADMIN_ROLE_ID", "0") or None
    if guild_id in (player_role, admin_role):
        sys.exit("A role ID is the same as the server ID. That is the @everyone role, so use another one.")

    if not CONFIG.exists():
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).with_name("config.default.yml"), CONFIG)
        os.chown(CONFIG, 99, 100)
        log.info("Wrote a starter config.yml. Add your playit addresses there.")
    try:
        config = ConfigFile(CONFIG)
    except ValueError as exc:
        sys.exit(f"config.yml has a mistake: {exc}")

    try:
        client = docker.DockerClient(base_url="unix:///var/run/docker.sock", timeout=180)
        servers = Servers(
            client,
            config,
            GAMES,
            find_host_folder(client, str(GAMES)),
            max_running=number("MAX_RUNNING", "3"),
            per_person=number("SERVERS_PER_PERSON", "2"),
            minecraft_eula=setting("MINECRAFT_EULA", "false").lower() == "true",
            timezone=setting("TZ", "Etc/UTC"),
        )
        found = servers.list()
    except (docker.errors.DockerException, RuntimeError) as exc:
        sys.exit(f"Docker is not available to the bot: {exc}")

    log.info("Servers: %s", ", ".join(s.name for s in found) or "none yet")
    log.info("Templates: %s", ", ".join(t.label for t in servers.templates()) or "none")
    if not servers.minecraft_eula:
        log.info("Minecraft templates are hidden until MINECRAFT_EULA is set to true.")
    for name in config.get().existing.keys() - {s.name for s in found}:
        log.warning("config.yml lists '%s', but there is no container with that exact name.", name)

    try:
        GameBot(servers, guild_id, player_role, admin_role).run(token, log_handler=None)
    except discord.LoginFailure:
        sys.exit("Discord rejected the bot token. Copy it again from the Developer Portal.")


if __name__ == "__main__":
    main()

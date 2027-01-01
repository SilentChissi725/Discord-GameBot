"""/setup: everything that used to need IDs and config files. Only for the bot's owner."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from typing import TYPE_CHECKING, Awaitable, Callable

import discord
from discord import app_commands

from servers import BotError, parse_ports, ports_text
from version import VERSION

if TYPE_CHECKING:
    from bot import GameBot

log = logging.getLogger("gamebot")


def parse_lines(text: str) -> dict[str, str]:
    """"name address" on each line. The address may be missing."""
    lines = (line.split() for line in text.splitlines())
    found = {}
    for parts in filter(None, lines):
        if len(parts) > 2:
            raise BotError(f"`{' '.join(parts)[:100]}` has too many parts. Write one name and one address per line.")
        if parts[0] in found:
            raise BotError(f"`{parts[0][:100]}` is there twice.")
        found[parts[0]] = parts[1] if len(parts) > 1 else ""
    return found


def parse_addresses(text: str) -> dict[str, str]:
    """Lines such as "7777-7779 play1.example.com". Spaces between the ports are fine too."""
    text = re.sub(r"[ \t]*([,-])[ \t]*(?=\d)", r"\1", text)
    found: dict[str, str] = {}
    taken: set[int] = set()
    for written, address in parse_lines(text).items():
        try:
            ports = parse_ports(written)
        except ValueError as exc:
            raise BotError(f"{exc}.") from exc
        if min(ports) < 1024:
            raise BotError(f"`{written[:100]}`: use ports from 1024 up. The lower ones belong to the system.")
        if ports_text(ports) in found:
            raise BotError(f"`{written[:100]}` is there twice.")
        if twice := taken & set(ports):
            raise BotError(
                f"Port {min(twice)} is in two lines. Every line needs ports of its own, "
                "such as 12010-12012 and then 12013-12015."
            )
        taken |= set(ports)
        found[ports_text(ports)] = address
    if len(found) > 25:
        raise BotError("25 addresses is the most that Discord can show in a list.")
    return found


def parse_limit(text: str, what: str) -> int:
    if not re.fullmatch(r"[1-9]\d?", text.strip()):
        raise BotError(f"**{what}** has to be a number from 1 to 99.")
    return int(text)


def to_lines(found: dict) -> str:
    return "\n".join(f"{name} {address}".strip() for name, address in found.items())


class Form(discord.ui.Modal):
    def __init__(self, title: str, fields: list[discord.ui.Label], done: Callable[..., Awaitable[str]]):
        super().__init__(title=title, timeout=15 * 60)
        self.done = done
        for field in fields:
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        text = await self.done(interaction, *(label.component for label in self.children))
        await interaction.edit_original_response(content=text)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        from bot import answer_error

        await answer_error(interaction, error)


def role_field(label: str, hint: str, role_id: int | None, required: bool) -> discord.ui.Label:
    current = [discord.SelectDefaultValue(id=role_id, type=discord.SelectDefaultValueType.role)] if role_id else []
    return discord.ui.Label(
        text=label,
        description=hint,
        component=discord.ui.RoleSelect(
            min_values=1 if required else 0, max_values=1, required=required, default_values=current
        ),
    )


def text_field(label: str, hint: str, value: str, long: bool = False) -> discord.ui.Label:
    return discord.ui.Label(
        text=label,
        description=hint,
        component=discord.ui.TextInput(
            default=value or None,
            required=not long,
            max_length=2000 if long else 2,
            style=discord.TextStyle.paragraph if long else discord.TextStyle.short,
        ),
    )


def yes_no_field(label: str, hint: str, value: bool, yes: str, no: str) -> discord.ui.Label:
    return discord.ui.Label(
        text=label,
        description=hint,
        component=discord.ui.Select(
            options=[
                discord.SelectOption(label=yes, value="yes", default=value),
                discord.SelectOption(label=no, value="no", default=not value),
            ]
        ),
    )


class Setup(app_commands.Group):
    def __init__(self, bot: GameBot):
        super().__init__(
            name="setup",
            description="Set up the bot (only for its owner)",
            guild_only=True,
            default_permissions=discord.Permissions(administrator=True),
        )
        self.bot = bot

    @app_commands.command(name="general", description="Roles and limits. Start here")
    async def general(self, interaction: discord.Interaction) -> None:
        bot, settings = self.bot, self.bot.settings
        here = interaction.guild_id == settings.get("guild_id")

        async def save(answer: discord.Interaction, player, admin, running, person, eula) -> str:
            player_role, admin_role = player.values[0], next(iter(admin.values), None)
            if answer.guild_id in (player_role.id, getattr(admin_role, "id", None)):
                raise BotError("Everyone in your Discord server has that role. Pick or make another one.")
            changes = {
                "max_running": parse_limit(running.value, "Servers running at once"),
                "per_person": parse_limit(person.value, "Servers per person"),
                "minecraft_eula": eula.values[0] == "yes",
                "guild_id": answer.guild_id,
                "player_role": player_role.id,
                "admin_role": admin_role.id if admin_role else 0,
            }
            moved = settings.get("guild_id") != answer.guild_id
            await asyncio.to_thread(settings.save, **changes)
            bot.apply_settings()
            log.info("%s (%s) changed the general setup", answer.user, answer.user.id)
            if moved:
                await bot.register_commands()
            problems = await asyncio.to_thread(self._problems)
            done = f"✅ Saved. Everyone with {player_role.mention} can use the bot here now."
            return "\n".join([done, *(f"⚠️ {p}" for p in problems)])

        fields = [
            role_field(
                "Who can use the bot?",
                "People with this role can create, start and stop servers.",
                settings.get("player_role") if here else None,
                required=True,
            ),
            role_field(
                "Who is an admin? (optional)",
                "They can also change and delete servers that others made.",
                settings.get("admin_role") if here else None,
                required=False,
            ),
            text_field("Servers running at once", "Protects your memory. Modpacks need 8 GB each or more.", str(bot.servers.max_running)),
            text_field("Servers per person", "How many one person can own.", str(bot.servers.per_person)),
            yes_no_field(
                "Do you accept the Minecraft EULA?",
                "Read it at https://aka.ms/MinecraftEULA. Without it, Minecraft is not offered.",
                bot.servers.minecraft_eula,
                "Yes, I accept it",
                "No, do not offer Minecraft",
            ),
        ]
        await interaction.response.send_modal(Form("Setup", fields, save))

    @app_commands.command(name="ports", description="The addresses that new servers can use")
    async def ports(self, interaction: discord.Interaction) -> None:
        bot = self.bot
        cfg = bot.servers.config.get()
        merged: dict[str, str] = {}
        for pool in cfg.pools.values():
            for ports, address in pool.items():
                merged[ports_text(ports)] = merged.get(ports_text(ports)) or address

        async def save(answer: discord.Interaction, lines, share) -> str:
            ports = parse_addresses(lines.value)
            await asyncio.to_thread(
                bot.settings.save, ports=ports or None, share_ports=share.values[0] == "yes" if ports else None
            )
            log.info("%s (%s) changed the ports", answer.user, answer.user.id)
            if not ports:
                return "✅ Cleared. The ports from `config.yml` are used again."
            text = f"✅ Saved. Servers can use {len(ports)} address(es). In your tunnel or router, point them at these ports on this machine. Running servers get changes with `/restart`."
            bare = [a for row, a in ports.items() if a and "-" in row and not re.search(r":\d+$", a)]
            if bare:
                text += f"\n⚠️ Friends see the address exactly as you wrote it. Most games need the public port behind it, such as `{bare[0][:80]}:29928`."
            return text

        fields = [
            text_field(
                "Ports and addresses, one per line",
                "Such as 12010-12012 play1.example.com:29928. The last number is the port that friends type.",
                to_lines(merged),
                long=True,
            ),
            yes_no_field(
                "Can servers share a port?",
                "Then one of them runs at a time, and /start offers to switch.",
                cfg.share_ports or not merged,
                "Yes, share",
                "No, one server per port",
            ),
        ]
        await interaction.response.send_modal(Form("Ports", fields, save))

    @app_commands.command(name="existing", description="Containers you already have that friends may start and stop")
    async def existing(self, interaction: discord.Interaction) -> None:
        bot = self.bot

        async def save(answer: discord.Interaction, lines) -> str:
            wanted = parse_lines(lines.value)
            await asyncio.to_thread(bot.settings.save, existing=wanted or None)
            log.info("%s (%s) changed the existing servers", answer.user, answer.user.id)
            if not wanted:
                return "✅ Cleared. The list from `config.yml` is used again."
            found = {s.name for s in await asyncio.to_thread(bot.servers.list)}
            missing = [f"⚠️ There is no container called `{name[:100]}`." for name in wanted if name not in found]
            return "\n".join([f"✅ Saved. Friends can start and stop {len(wanted) - len(missing)} container(s).", *missing])[:2000]

        field = text_field(
            "Container names, one per line",
            "Exactly as in the Docker tab, then the address: MyServer play1.example.com",
            to_lines(bot.servers.config.get().existing),
            long=True,
        )
        await interaction.response.send_modal(Form("Existing servers", [field], save))

    @app_commands.command(name="status", description="Check that everything is set up")
    async def status(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        bot, settings = self.bot, self.bot.settings
        cfg = bot.servers.config.get()
        games = await asyncio.to_thread(bot.servers.templates)
        problems = await asyncio.to_thread(self._problems)
        free = shutil.disk_usage(bot.servers.folder).free / 1024**3
        short = [
            f"{t.label} ({len(t.ports)})"
            for t in games
            if all(len(p) < len(t.ports) for p in cfg.pools[t.port_pool]) and len(t.ports) > 1
        ]

        def role(name: str) -> str:
            return f"<@&{settings.get(name)}>" if settings.get(name) else "nobody"

        every = f"every {cfg.backup_hours:g} hours" if cfg.backup_hours else "only by hand"
        lines = [
            f"**GameBot {VERSION}**",
            f"Players: {role('player_role')} · Admins: {role('admin_role')}",
            f"Limits: {bot.servers.max_running} running at once, {bot.servers.per_person} per person",
            f"Addresses for new servers: {len({p for pool in cfg.pools.values() for p in pool})}, {'shared' if cfg.share_ports else 'one server each'}",
            f"Games: {', '.join(t.label for t in games) or 'none'}",
            *([f"Need an address with more ports first: {', '.join(short)}. Add one in `/setup ports`."] if short else []),
            f"Backups: {every}, {cfg.backup_keep} kept per server",
            f"CurseForge key: {'yes' if os.environ.get('CF_API_KEY') else 'no'} · Free disk space: {free:.0f} GB",
            *(f"⚠️ {p}" for p in problems),
        ]
        await interaction.edit_original_response(content="\n".join(lines if problems else [*lines, "✅ All good."])[:2000])

    def _problems(self) -> list[str]:
        servers, cfg = self.bot.servers, self.bot.servers.config.get()
        found = [f"`{file}` has a mistake: {why}" for file, why in cfg.problems.items()]
        if not self.bot.settings.get("player_role"):
            found.append("Nobody can use the bot yet. Run `/setup general`.")
        ports = {p for pool in cfg.pools.values() for p, a in pool.items() if not a}
        if not cfg.pools or not any(cfg.pools.values()):
            found.append("There are no ports for new servers. Run `/setup ports`.")
        elif ports:
            found.append(f"No address set for port {', '.join(map(ports_text, sorted(ports)))}. Run `/setup ports`.")
        if not servers.minecraft_eula:
            found.append("Minecraft is not offered until you accept its EULA in `/setup general`.")
        if trouble := servers.docker_problem():
            found.append(trouble)
        if trouble := servers.vpn_problem():
            found.append(trouble)
        there = {s.name for s in servers.list()}
        found += [f"There is no container called `{name[:100]}`." for name in cfg.existing if name not in there]
        if shutil.disk_usage(servers.folder).free < 10 * 1024**3:
            found.append("Less than 10 GB of disk space is free.")
        return found

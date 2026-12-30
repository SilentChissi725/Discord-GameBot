"""Who may do what, checked with stand-ins for Discord and Docker."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import bot as mod
from servers import BotError, PortBusy, Server, Slot

GUILD, PLAYER, ADMIN = 1, 10, 20
SRV = Server("one", "running", "a.example:1", 5, "fake", "abc")


def interaction(guild=GUILD, roles=(PLAYER,), kind=discord.InteractionType.application_command, done=False):
    i = MagicMock()
    i.guild_id, i.type = guild, kind
    i.user = NS(id=5, roles=[NS(id=r) for r in roles], mention="<@5>")
    i.response = MagicMock(
        defer=AsyncMock(),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        autocomplete=AsyncMock(),
        is_done=lambda: done,
    )
    i.edit_original_response = AsyncMock()
    i.followup.send = AsyncMock()
    return i


def make(admin=ADMIN):
    return mod.GameBot(MagicMock(), GUILD, PLAYER, admin)


def command(bot, name):
    return bot.tree.get_command(name, guild=bot.guild)


def test_commands_are_only_registered_in_your_server():
    async def go():
        b = make()
        names = {c.name for c in b.tree.get_commands(guild=b.guild)}
        assert names == {"servers", "start", "stop", "restart", "create", "delete"}
        assert b.tree.get_commands() == []
        for c in b.tree.get_commands(guild=b.guild):
            c.to_dict(b.tree)

    asyncio.run(go())


@pytest.mark.parametrize(
    "guild,roles,allowed",
    [(GUILD, [PLAYER], True), (GUILD, [ADMIN], True), (GUILD, [99], False), (GUILD, [], False), (2, [PLAYER], False), (None, [PLAYER], False)],
)
@pytest.mark.parametrize("kind", [discord.InteractionType.application_command, discord.InteractionType.autocomplete])
def test_role_check(guild, roles, allowed, kind):
    async def go():
        i = interaction(guild, roles, kind)
        assert await make().tree.interaction_check(i) is allowed
        if not allowed and kind is discord.InteractionType.autocomplete:
            i.response.autocomplete.assert_awaited_once_with([])

    asyncio.run(go())


def test_no_admin_role_means_nobody_is_admin():
    async def go():
        assert not make(admin=None).is_admin(interaction(roles=[PLAYER, 0]))

    asyncio.run(go())


def test_stop_and_delete_pass_the_real_user():
    async def go():
        b = make()
        b.servers.stop.return_value = SRV
        b.servers.check_can_delete.return_value = SRV
        i = interaction()
        await command(b, "stop").callback(i, "one")
        b.servers.stop.assert_called_once_with("one")
        await command(b, "delete").callback(i, "one")
        b.servers.check_can_delete.assert_called_once_with("one", 5, False)
        b.servers.delete.assert_not_called()  # only after the button
        view = i.edit_original_response.await_args.kwargs["view"]
        await view.children[0].callback(interaction())
        b.servers.delete.assert_called_once_with("one", 5, False)

    asyncio.run(go())


def test_create_announces_when_ready(monkeypatch):
    async def go():
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        b = make()
        b.servers.create.return_value = SRV
        b.servers.status_of.side_effect = ["starting", "starting", "running", "running", "running", "running"]
        i = interaction()
        await command(b, "create").callback(i, "fake", "one", "39570", "Steve")
        b.servers.create.assert_called_once_with("fake", "one", 5, "Steve", "39570")
        assert "a.example:1" in i.followup.send.await_args.args[0]

    asyncio.run(go())


OTHER = Server("two", "stopped", "", 6, "fake", "def")


def test_start_offers_a_switch(monkeypatch):
    async def go():
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        b = make()
        b.servers.status_of.return_value = "running"
        b.servers.start.side_effect = PortBusy(OTHER, SRV)
        i = interaction()
        await command(b, "start").callback(i, "two")
        view = i.edit_original_response.await_args.kwargs["view"]
        i.followup.send.assert_not_awaited()

        stranger = interaction(roles=[])
        assert not await view.interaction_check(stranger)
        stranger.response.send_message.assert_awaited_once()
        assert await view.interaction_check(interaction())

        b.servers.start.side_effect = None
        b.servers.start.return_value = OTHER
        press = interaction()
        await view.children[0].callback(press)
        b.servers.start.assert_called_with("two", "one")
        press.followup.send.assert_awaited_once()

        b.servers.start.side_effect = BotError("Its port is being used.")
        press = interaction()
        await mod.Switch(b, i, "two", "one").children[0].callback(press)
        assert "port is being used" in press.edit_original_response.await_args.kwargs["content"]

    asyncio.run(go())


def test_create_on_a_busy_shared_port_offers_a_switch():
    async def go():
        b = make()
        b.servers.create.return_value = OTHER
        b.servers.port_holder.return_value = SRV
        i = interaction()
        await command(b, "create").callback(i, "fake", "two", None)
        said = i.edit_original_response.await_args.kwargs
        assert "Created **two**" in said["content"] and isinstance(said["view"], mod.Switch)
        i.followup.send.assert_not_awaited()

    asyncio.run(go())


def test_port_suggestions():
    async def go():
        b = make()
        b.servers.slots.return_value = [
            Slot(1, "one.example", (), None),
            Slot(2, "", ("a", "b"), None),
            Slot(3, "x" * 200, ("a",), "a"),
        ]
        suggest = command(b, "create")._params["port"].autocomplete
        i = interaction(kind=discord.InteractionType.autocomplete)
        i.namespace = NS(template="fake")
        found = await suggest(i, "")
        assert [c.name for c in found[:2]] == ["1 · one.example · free", "2 · shared with a, b"]
        assert len(found[2].name) == 100 and [c.value for c in found] == ["1", "2", "3"]
        assert [c.value for c in await suggest(i, "ONE.")] == ["1"]
        i.namespace = NS()
        assert await suggest(i, "") == []

    asyncio.run(go())


def test_unexpected_errors_do_not_leak():
    async def go():
        tree = make().tree
        i = interaction(done=True)
        await tree.on_error(i, NS(original=RuntimeError("/mnt/user/secret")))
        assert "secret" not in i.edit_original_response.await_args.kwargs["content"]
        await tree.on_error(i, NS(original=BotError("That name is taken.")))
        assert "taken" in i.edit_original_response.await_args.kwargs["content"]

    asyncio.run(go())

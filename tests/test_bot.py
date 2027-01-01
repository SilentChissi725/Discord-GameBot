"""Who may do what, checked with stand-ins for Discord and Docker."""

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import bot as mod
from backups import Backup
from servers import BotError, PortBusy, Server, Slot, parse_config
from settings import Settings

GUILD, PLAYER, ADMIN, OWNER = 1, 10, 20, 77
SRV = Server("one", "running", "a.example:1", 5, "fake", "abc")


def interaction(guild=GUILD, roles=(PLAYER,), kind=discord.InteractionType.application_command, done=False):
    i = MagicMock()
    i.guild_id, i.type, i.data = guild, kind, {"name": "start"}
    i.user = NS(id=5, roles=[NS(id=r) for r in roles], mention="<@5>")
    i.response = MagicMock(
        defer=AsyncMock(),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        send_modal=AsyncMock(),
        autocomplete=AsyncMock(),
        is_done=lambda: done,
    )

    async def edit(**_):
        """Like Discord: a form that was answered without "thinking" has no message to edit."""
        if kind is discord.InteractionType.modal_submit:
            if not i.response.defer.await_args or not i.response.defer.await_args.kwargs.get("thinking"):
                raise discord.NotFound(MagicMock(status=404), "Unknown Message")

    i.edit_original_response = AsyncMock(side_effect=edit)
    i.followup.send = AsyncMock()
    return i


def make(admin=ADMIN):
    settings = Settings(Path(tempfile.mkdtemp()) / "settings.json", {"guild_id": GUILD, "player_role": PLAYER, "admin_role": admin})
    b = mod.GameBot(MagicMock(), MagicMock(), settings)
    b.owners = {OWNER}
    b.load_commands(GUILD)
    b.servers.template.return_value = NS(label="Fake", options=(), clean=lambda raw: raw)
    b.servers.missing_mods.return_value = []
    b.servers.trouble.return_value = None
    b.servers.finish_first_start.return_value = False
    b.servers.started_at.return_value = "today"
    return b


def command(bot, name):
    return bot.tree.get_command(name, guild=bot.guild)


def test_commands_are_only_registered_in_your_server():
    async def go():
        b = make()
        names = {c.name for c in b.tree.get_commands(guild=b.guild)}
        assert names == {
            *("servers", "start", "stop", "restart", "create", "settings", "delete"),
            *("mods", "mod-upload", "mod-remove", "backup", "restore", "setup"),
        }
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
        b.servers.find_owned.return_value = SRV
        i = interaction()
        await command(b, "stop").callback(i, "one")
        b.servers.stop.assert_called_once_with("one")
        await command(b, "delete").callback(i, "one")
        b.servers.find_owned.assert_called_once_with("one", 5, False, "delete")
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
        await command(b, "create").callback(i, "fake", "one", "39570")
        b.servers.create.assert_called_once_with("fake", "one", 5, "39570", {})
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
        await command(b, "create").callback(i, "fake", "two")
        said = i.edit_original_response.await_args.kwargs
        assert "Created **two**" in said["content"] and isinstance(said["view"], mod.Switch)
        i.followup.send.assert_not_awaited()

    asyncio.run(go())


def test_port_suggestions():
    async def go():
        b = make()
        b.servers.slots.return_value = [
            Slot((1,), "one.example", (), None),
            Slot((2, 3), "", ("a", "b"), None),
            Slot((3,), "x" * 200, ("a",), "a"),
        ]
        suggest = command(b, "create")._params["port"].autocomplete
        i = interaction(kind=discord.InteractionType.autocomplete)
        i.namespace = NS(template="fake")
        found = await suggest(i, "")
        assert [c.name for c in found[:2]] == ["1 · one.example · free", "2-3 · shared with a, b"]
        assert len(found[2].name) == 100 and [c.value for c in found] == ["1", "2-3", "3"]
        assert [c.value for c in await suggest(i, "ONE.")] == ["1"]
        i.namespace = NS()
        assert await suggest(i, "") == []

    asyncio.run(go())


GAMES = parse_config("port_pools: {minecraft: {1: a}, vintagestory: {2: b}}").templates


@pytest.mark.parametrize("game", GAMES)
def test_every_built_in_form_fits_discord(game):
    async def go():
        t = GAMES[game]
        b = make()
        b.servers.template.return_value = t
        i = interaction()
        await command(b, "create").callback(i, game, "one")
        b.servers.create.assert_not_called()  # only after the form
        i.response.defer.assert_not_awaited()
        form = i.response.send_modal.await_args.args[0]
        data = form.to_dict()
        assert len(data["title"]) <= 45 and 1 <= len(data["components"]) <= 5
        assert [c["type"] for c in data["components"]] == [18] * sum(not o.more for o in t.options)
        if any(o.more for o in t.options):
            view = mod.Pages(t.label, t.options, {}, ADMIN, None)
            assert sum(map(len, view.pages)) == len(t.options)
            assert len(view.children) == sum(map(bool, view.pages))  # a button for each page
            for page, button in enumerate(view.children):
                i = interaction()
                await button.callback(i)
                form = i.response.send_modal.await_args.args[0]
                assert list(form.fields) == [o.key for o in view.pages[page]] and 1 <= len(form.fields) <= 5

    asyncio.run(go())


def fill(form, **answers):
    for key, field in form.fields.items():
        if isinstance(field, discord.ui.Select):
            chosen = next(o.value for o in field.options if o.default)
            field._values = [answers.get(key, chosen)]
        else:
            field._value = answers.get(key, field.default or "")


def test_create_with_a_form(monkeypatch):
    async def go():
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        b = make()
        b.servers.template.return_value = GAMES["minecraft"]
        b.servers.create.return_value = SRV
        b.servers.status_of.return_value = "running"
        i = interaction()
        await command(b, "create").callback(i, "minecraft", "one", None)
        form = i.response.send_modal.await_args.args[0]

        fill(form, VERSION="banana")
        wrong = interaction(kind=discord.InteractionType.modal_submit)
        with pytest.raises(BotError) as error:
            await form.on_submit(wrong)
        await form.on_error(wrong, error.value)
        assert wrong.response.send_message.await_args.kwargs["ephemeral"]
        b.servers.create.assert_not_called()

        fill(form, VERSION="1.20.1", OPS="Steve", TYPE="VANILLA")
        answer = interaction(kind=discord.InteractionType.modal_submit)
        await form.on_submit(answer)
        raw = {"TYPE": "VANILLA", "VERSION": "1.20.1", "MODE": "survival", "DIFFICULTY": "normal", "OPS": "Steve"}
        b.servers.create.assert_called_once_with("minecraft", "one", 5, None, raw)
        assert "Created" in answer.edit_original_response.await_args.kwargs["content"]
        assert "is up" in answer.followup.send.await_args.args[0]

    asyncio.run(go())


def test_only_admins_see_some_settings():
    async def go():
        seen = {}
        for who, roles in (("friend", (PLAYER,)), ("admin", (ADMIN,))):
            b = make()
            b.servers.current_settings.return_value = (OTHER, GAMES["7-days-to-die"], {})
            i = interaction(roles=roles)
            await command(b, "settings").callback(i, "two")
            view = i.response.send_message.await_args.kwargs["view"]
            seen[who] = {o.key for page in view.pages for o in page}
        assert seen["admin"] - seen["friend"] == {"LISTED"}

    asyncio.run(go())


def test_settings_form_shows_current_values():
    async def go():
        b = make()
        values = {"DIFFICULTY": "hard", "OPS": "Steve", "TYPE": "GONE"}
        b.servers.current_settings.return_value = (OTHER, GAMES["minecraft"], values)
        b.servers.configure.return_value = OTHER
        i = interaction()
        await command(b, "settings").callback(i, "two")
        i.response.send_modal.assert_not_awaited()
        view = i.response.send_message.await_args.kwargs["view"]
        assert i.response.send_message.await_args.kwargs["ephemeral"]
        press = interaction()
        await view.children[0].callback(press)
        form = press.response.send_modal.await_args.args[0]
        fill(form)
        answer = interaction(kind=discord.InteractionType.modal_submit)
        await form.on_submit(answer)
        raw = b.servers.configure.call_args.args[3]
        assert (raw["DIFFICULTY"], raw["OPS"], raw["TYPE"]) == ("hard", "Steve", "PAPER")
        assert "MAX_PLAYERS" not in raw  # that one is on the other page

        press = interaction()
        await view.children[1].callback(press)
        form = press.response.send_modal.await_args.args[0]
        fill(form, MAX_PLAYERS="7")
        await form.on_submit(interaction(kind=discord.InteractionType.modal_submit))
        raw = b.servers.configure.call_args.args[3]
        assert raw["MAX_PLAYERS"] == "7" and "OPS" not in raw
        assert "Saved" in answer.edit_original_response.await_args.kwargs["content"]

    asyncio.run(go())


def test_mod_upload():
    async def go():
        b = make()
        b.servers.check_upload.return_value = SRV
        b.servers.save_mod.side_effect = ["Cool Mod.jar", BotError("not a mod file")]
        i = interaction()
        await command(b, "mod-upload").callback(i, "one")
        form = i.response.send_modal.await_args.args[0]
        form.to_dict()
        files = [
            NS(filename="Cool_Mod.jar", title="Cool Mod", size=5, read=AsyncMock(return_value=b"PK1")),
            NS(filename="x.sh", title=None, size=5, read=AsyncMock(return_value=b"no")),
            NS(filename="big.jar", title=None, size=10**9, read=AsyncMock()),
        ]
        form.files.component._values = files
        answer = interaction(kind=discord.InteractionType.modal_submit)
        await form.on_submit(answer)
        assert b.servers.save_mod.call_args_list[0].args == ("one", 5, False, "Cool Mod.jar", b"PK1")
        files[2].read.assert_not_awaited()
        text = answer.edit_original_response.await_args.kwargs["content"]
        assert "✅ `Cool Mod.jar`" in text and "not a mod file" in text and "too big" in text

    asyncio.run(go())


def test_ready_ping_waits_and_still_arrives_late(monkeypatch):
    async def go():
        clock = [0.0]

        async def sleep(seconds):
            clock[0] += seconds

        monkeypatch.setattr(mod.asyncio, "sleep", sleep)
        monkeypatch.setattr(mod, "time", NS(monotonic=lambda: clock[0]))
        b = make()
        b.servers.status_of.side_effect = lambda _: "running" if clock[0] > 40 * 60 else "starting"
        i = interaction()
        i.channel.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no access"))
        i.user.send = AsyncMock()
        await b.announce_when_ready(i, SRV)
        i.followup.send.assert_not_awaited()  # Discord would refuse it by now
        assert "is up" in i.user.send.await_args.args[0] and clock[0] > 40 * 60

    asyncio.run(go())


def test_only_the_newest_start_is_announced(monkeypatch):
    async def go():
        b = make()
        polls = []

        def status(_):
            polls.append(1)
            if len(polls) == 1:
                b.watching["one"] = object()
            return "running"

        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        b.servers.status_of.side_effect = status
        i = interaction()
        await b.announce_when_ready(i, SRV)
        i.followup.send.assert_not_awaited()

    asyncio.run(go())


def test_missing_mods_are_announced(monkeypatch):
    async def go():
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        b = make()
        b.servers.status_of.return_value = "restarting"
        page = "https://www.curseforge.com/minecraft/mc-mods/cool/download/"
        b.servers.missing_mods.return_value = [(f"cool-{n}.jar", f"{page}{n}") for n in range(100)]
        i = interaction()
        await b.announce_when_ready(i, SRV)
        text = i.followup.send.await_args.args[0]
        assert len(text) <= 2000 and "/mod-upload" in text and f"[cool-0.jar](<{page}0>)" in text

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


# ---------------------------------------------------------------- /setup


def test_only_the_owner_can_use_setup():
    async def go():
        b = make()
        i = interaction(roles=[ADMIN, PLAYER])
        i.data = {"name": "setup"}
        assert not await b.tree.interaction_check(i)
        assert "Only the owner" in i.response.send_message.await_args.args[0]
        i = interaction(guild=999, roles=[])  # the owner, in a Discord server that is not set up yet
        i.data, i.user.id = {"name": "setup"}, OWNER
        assert await b.tree.interaction_check(i)
        i.data = {"name": "start"}
        assert not await b.tree.interaction_check(i)  # being the owner does not open the rest

    asyncio.run(go())


def test_other_discord_servers_only_get_setup():
    async def go():
        b = make()
        b.load_commands(999)
        assert [c.name for c in b.tree.get_commands(guild=discord.Object(999))] == ["setup"]

    asyncio.run(go())


def setup_command(bot, name, guild=GUILD):
    group = bot.tree.get_command("setup", guild=discord.Object(guild))
    group.to_dict(bot.tree)
    return group.get_command(name), group


async def open_form(bot, name, guild=GUILD):
    cmd, group = setup_command(bot, name, guild)
    i = interaction(guild=guild)
    await cmd.callback(group, i)
    form = i.response.send_modal.await_args.args[0]
    data = form.to_dict()
    assert len(data["title"]) <= 45 and 1 <= len(data["components"]) <= 5
    for part in data["components"]:
        assert len(part["label"]) <= 45 and len(part.get("description", "")) <= 100, part
    return form


def answers(form, *values):
    for label, value in zip(form.children, values, strict=True):
        if isinstance(label.component, discord.ui.TextInput):
            label.component._value = value
        else:
            label.component._values = value
    return interaction(guild=form_guild(form), kind=discord.InteractionType.modal_submit)


def form_guild(form):
    return getattr(form, "guild", GUILD)


def fresh():
    """A new install: only the token is known."""
    settings = Settings(Path(tempfile.mkdtemp()) / "settings.json")
    b = mod.GameBot(MagicMock(), MagicMock(), settings)
    b.servers.config.get.return_value = parse_config("{}")
    b.servers.list.return_value = []
    b.servers.folder = Path("/")
    b.register_commands = AsyncMock()
    return b


def test_first_setup_from_nothing():
    async def go():
        b = fresh()
        assert not b.is_allowed(interaction()) and not b.is_admin(interaction(roles=[0]))
        b.load_commands(GUILD)
        form = await open_form(b, "general")
        role = NS(id=PLAYER, mention="<@&10>")

        everyone = answers(form, [NS(id=GUILD, mention="@everyone")], [], "2", "1", ["yes"])
        with pytest.raises(BotError, match="Everyone"):
            await form.on_submit(everyone)
        with pytest.raises(BotError, match="number from 1 to 99"):
            await form.on_submit(answers(form, [role], [], "0", "1", ["yes"]))
        assert b.settings.chosen == {}

        done = answers(form, [role], [], "2", "1", ["yes"])
        await form.on_submit(done)
        text = done.edit_original_response.await_args.kwargs["content"]
        assert "Saved" in text and "/setup ports" in text
        b.register_commands.assert_awaited_once()
        assert b.is_allowed(interaction()) and not b.is_allowed(interaction(guild=2))
        assert not b.is_admin(interaction(roles=[PLAYER, 0]))
        assert (b.servers.max_running, b.servers.per_person, b.servers.minecraft_eula) == (2, 1, True)

        await form.on_submit(answers(form, [role], [NS(id=ADMIN)], "2", "1", ["no"]))
        assert b.register_commands.await_count == 1  # same Discord server, nothing to register
        assert b.is_admin(interaction(roles=[ADMIN]))

    asyncio.run(go())


def test_setup_ports_and_existing():
    async def go():
        b = fresh()
        b.load_commands(GUILD)
        form = await open_form(b, "ports")
        for bad in ("abc x", "80 x", "25570 a b", "25570 a\n25570 b", "7779-7777 a", "7777-7779 a\n7777,7778,7779 b", "12010-12013 a\n12013-12015 b"):
            with pytest.raises(BotError):
                await form.on_submit(answers(form, bad, ["yes"]))
        await form.on_submit(answers(form, "25570 play1.example.com\n\n 25571", ["yes"]))
        assert b.settings.overlay() == {"ports": {"25570": "play1.example.com", "25571": ""}, "share_ports": True}
        await form.on_submit(answers(form, "7777 - 7779 a.example\n8000, 8005,27015 b.example", ["yes"]))
        ports = b.settings.overlay()["ports"]
        assert ports == {"7777-7779": "a.example", "8000,8005,27015": "b.example"}
        cfg = parse_config("{}", b.settings.overlay())
        assert cfg.pools["minecraft"] == {(7777, 7778, 7779): "a.example", (8000, 8005, 27015): "b.example"}
        await form.on_submit(answers(form, "", ["yes"]))
        assert b.settings.overlay() == {}

        form = await open_form(b, "existing")
        i = answers(form, "Vintage-Story play1.example.com")
        await form.on_submit(i)
        assert b.settings.overlay() == {"existing": {"Vintage-Story": "play1.example.com"}}
        assert "no container called `Vintage-Story`" in i.edit_original_response.await_args.kwargs["content"]

        cmd, group = setup_command(b, "status")
        i = interaction()
        await cmd.callback(group, i)
        text = i.edit_original_response.await_args.kwargs["content"]
        assert "GameBot" in text and "Nobody can use the bot yet" in text and "no ports" in text

    asyncio.run(go())


# ---------------------------------------------------------------- backups


def test_backup_and_restore_commands(monkeypatch):
    async def go():
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        b = make()
        saved = Backup("20270101-120000.tar.gz", 1_800_000_000, 5 * 1024**2)
        b.backups.make_for.return_value = (SRV, saved, "")
        i = interaction()
        await command(b, "backup").callback(i, "one")
        b.backups.make_for.assert_called_once_with("one", 5, False)
        assert "5.0 MB" in i.edit_original_response.await_args.kwargs["content"]

        b.servers.find_owned.return_value = SRV
        b.backups.list.return_value = [saved]
        with pytest.raises(BotError, match="does not exist"):
            await command(b, "restore").callback(interaction(), "one", "other")
        i = interaction()
        await command(b, "restore").callback(i, "one", saved.file)
        b.backups.restore.assert_not_called()  # only after the button
        view = i.edit_original_response.await_args.kwargs["view"]
        b.backups.restore.return_value = (SRV, "")
        b.servers.status_of.return_value = "running"
        press = interaction()
        await view.children[0].callback(press)
        b.backups.restore.assert_called_once_with("one", 5, False, saved.file)
        assert "is up" in press.followup.send.await_args.args[0]

    asyncio.run(go())


def watch(monkeypatch, b, statuses):
    async def go():
        monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
        b.servers.status_of.side_effect = [*statuses, *["running"] * 9]
        i = interaction()
        await b.announce_when_ready(i, SRV)
        return i.followup.send.await_args.args[0]

    return asyncio.run(go())


def test_people_hear_why_a_game_does_not_start(monkeypatch):
    b = make()
    b.servers.trouble.return_value = "This mod is too old: 12."
    b.servers.started_at.side_effect = [str(n) for n in range(20)]  # starts again and again
    text = watch(monkeypatch, b, ["starting"] * 9)
    assert "cannot start" in text and "too old: 12" in text
    b.servers.shut_down.assert_called_once_with(SRV)

    b = make()
    b.servers.trouble.return_value = "Something from an old log."
    assert "is up" in watch(monkeypatch, b, ["starting"] * 9)  # one long start is no trouble


def test_people_hear_where_to_fill_in_the_address(monkeypatch):
    b = make()
    b.servers.config.get.return_value.templates = {SRV.template: NS(how_to_join="Choose **Connect to IP**.")}
    assert watch(monkeypatch, b, ["running"] * 3).endswith("\nChoose **Connect to IP**.")
    b.servers.config.get.return_value.templates = {}
    assert "is up" in watch(monkeypatch, b, ["running"] * 3)


def test_mods_that_need_a_second_start(monkeypatch):
    b = make()
    b.servers.finish_first_start.side_effect = [True]
    text = watch(monkeypatch, b, ["starting", "running", "running", "starting", "starting"])
    assert "is up" in text and b.servers.status_of.call_count >= 7
    b.servers.finish_first_start.assert_called_once()

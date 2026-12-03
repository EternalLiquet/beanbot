from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from pymongo.errors import OperationFailure

from beanbot.features.role_menus.cog import RoleMenusCog
from beanbot.features.role_menus.models import RoleMenu, StoredRole
from beanbot.features.role_menus.repository import RoleMenuRepository
from beanbot.features.role_menus.views import RoleMenuEditView, SelfRoleMenuView, role_menu_embed


class EditorScenario:
    def __init__(self) -> None:
        self.guild = Mock(spec=discord.Guild)
        self.guild.id = 111111111111111111
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id = 222222222222222222
        self.channel.type = discord.ChannelType.text
        self.guild._resolve_channel.return_value = self.channel
        self.original = RoleMenu(
            self.guild.id,
            self.channel.id,
            333333333333333333,
            "Games",
            (StoredRole(10, "Raiders", 0),),
        )
        self.roles = {
            i: discord.Role(
                guild=self.guild, state=Mock(), data={"id": str(i), "name": name, "position": i}
            )
            for i, name in ((10, "Raiders"), (11, "Tabletop"), (20, "Moderator"), (30, "BeanBot"))
        }
        self.guild.get_role.side_effect = self.roles.get
        self.member = Mock(spec=discord.Member)
        self.member.id = 50
        self.member.guild_permissions = discord.Permissions(manage_roles=True)
        self.member.top_role = self.roles[20]
        self.guild.owner_id = 100
        self.guild.me = Mock(
            top_role=self.roles[30], guild_permissions=discord.Permissions(manage_roles=True)
        )
        self.bot = Mock(mongo_client=None)
        self.bot.user.id = 99
        self.bot.get_guild.return_value = self.guild
        self.cog = RoleMenusCog(self.bot)
        self.repository = Mock(spec=RoleMenuRepository)
        self.repository.get_select_menu.return_value = self.original
        self.repository.update_select_menu.return_value = True
        self.cog.repository = self.repository
        self.post = self.channel.fetch_message.return_value
        self.post.author.id = self.bot.user.id
        self.post.id = self.original.message_id
        self.ctx = SimpleNamespace(
            guild=self.guild,
            channel=self.channel,
            bot=self.bot,
            author=self.member,
            defer=AsyncMock(),
            send=AsyncMock(),
        )
        self.interaction = Mock(spec=discord.Interaction)
        self.interaction.guild = self.guild
        self.interaction.channel = self.channel
        self.interaction.user = self.member
        self.interaction.app_permissions = discord.Permissions(embed_links=True)
        self.interaction.response = Mock(spec=discord.InteractionResponse)
        self.interaction.followup = Mock(spec=discord.Webhook)

    async def open(self, message: str, label: str | None = None) -> None:
        await self.cog.role_menu_edit.callback(self.cog, self.ctx, message, label=label)


@pytest.mark.parametrize("use_link", [True, False])
def test_command_opens_prefilled_dropdown_and_saves_in_place(use_link: bool) -> None:
    async def exercise() -> None:
        case = EditorScenario()
        menu = case.original
        target = str(menu.message_id)
        if use_link:
            target = f"https://discord.com/channels/{menu.guild_id}/{menu.channel_id}/{target}"
        await case.open(target, "  New label  " if use_link else None)
        case.repository.get_select_menu.assert_awaited_once_with(
            menu.guild_id, menu.channel_id, menu.message_id
        )
        view = case.ctx.send.await_args.kwargs["view"]
        assert isinstance(view, RoleMenuEditView)
        assert [item.id for item in view.select_roles.default_values] == [10]
        assert await view.interaction_check(case.interaction)
        label = "New label" if use_link else menu.label
        if not use_link:
            # Replacing Raiders with Tabletop only changes the draft until Save.
            select = SimpleNamespace(values=[case.roles[11]], default_values=[])
            await RoleMenuEditView.select_roles(view, case.interaction, select)
            assert view.role_ids == (11,)
        case.repository.update_select_menu.assert_not_awaited()
        await view.save.callback(case.interaction)
        role = case.roles[10 if use_link else 11]
        updated = replace(menu, label=label, roles=(StoredRole(role.id, role.name, 0),), revision=1)
        case.repository.update_select_menu.assert_awaited_once_with(updated, expected_revision=0)
        case.channel.fetch_message.assert_awaited_once_with(menu.message_id)
        case.post.edit.assert_awaited_once()
        rendered = case.post.edit.await_args.kwargs
        assert rendered["embed"] == role_menu_embed(label, updated.roles)
        assert rendered["view"].menu == updated
        assert rendered["view"].is_persistent()
        assert rendered["view"].children[0].options[0].value == str(role.id)
        case.channel.send.assert_not_awaited()
        case.post.delete.assert_not_awaited()
        case.interaction.edit_original_response.assert_awaited_once_with(
            content="Self-role menu updated.", view=None
        )
        assert view.is_finished()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("target", "label"),
    [("invalid", None), ("333333333333333333", "   "), ("333333333333333333", "a" * 101)],
)
def test_invalid_editor_input_never_touches_storage(target: str, label: str | None) -> None:
    async def exercise() -> None:
        case = EditorScenario()
        await case.open(target, label)
        case.repository.get_select_menu.assert_not_awaited()
        assert "view" not in case.ctx.send.await_args.kwargs

    asyncio.run(exercise())


def test_reaction_or_untracked_message_cannot_open_editor() -> None:
    async def exercise() -> None:
        case = EditorScenario()
        case.repository.get_select_menu.return_value = None
        await case.open(str(case.original.message_id))
        assert "not a stored BeanBot self-role dropdown" in case.ctx.send.await_args.args[0]
        assert "view" not in case.ctx.send.await_args.kwargs
        case.repository.update_select_menu.assert_not_awaited()

    asyncio.run(exercise())


def test_only_invoker_can_edit_and_cancel_discards_draft() -> None:
    async def exercise() -> None:
        case = EditorScenario()
        await case.open(str(case.original.message_id))
        view = case.ctx.send.await_args.kwargs["view"]
        bystander = Mock(user=Mock(id=999), response=Mock(spec=discord.InteractionResponse))
        assert not await view.interaction_check(bystander)
        bystander.response.send_message.assert_awaited_once()
        await view.cancel.callback(case.interaction)
        assert view.is_finished()
        case.repository.update_select_menu.assert_not_awaited()
        case.post.edit.assert_not_awaited()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "reason",
    [
        "permission",
        "bot_permission",
        "embed_permission",
        "deleted",
        "member_hierarchy",
        "bot_hierarchy",
        "managed",
        "everyone",
        "empty",
        "channel",
        "guild",
        "wrong_author",
        "missing_message",
        "stale",
        "database",
    ],
)
def test_rejected_save_keeps_original_discord_post(reason: str) -> None:
    async def exercise() -> None:
        case = EditorScenario()
        original = case.original
        ids = (11,)
        if reason == "permission":
            case.member.guild_permissions = discord.Permissions.none()
        elif reason == "bot_permission":
            case.guild.me.guild_permissions = discord.Permissions.none()
        elif reason == "embed_permission":
            case.interaction.app_permissions = discord.Permissions.none()
        elif reason == "deleted":
            ids = (12,)
        elif reason == "member_hierarchy":
            ids = (20,)
        elif reason == "bot_hierarchy":
            ids = (30,)
        elif reason == "managed":
            case.roles[11].managed = True
        elif reason == "everyone":
            case.roles[case.guild.id] = discord.Role(
                guild=case.guild, state=Mock(), data={"id": str(case.guild.id), "name": "@everyone"}
            )
            ids = (case.guild.id,)
        elif reason == "empty":
            ids = ()
        elif reason == "channel":
            original = replace(original, channel_id=9)
        elif reason == "guild":
            original = replace(original, guild_id=9)
        elif reason == "wrong_author":
            case.post.author.id = 101
        elif reason == "missing_message":
            case.channel.fetch_message.side_effect = discord.NotFound(
                Mock(status=404, reason="Not Found"), "gone"
            )
        elif reason == "stale":
            case.repository.update_select_menu.return_value = False
        elif reason == "database":
            case.repository.update_select_menu.side_effect = OperationFailure("unavailable")
        assert not await case.cog.edit_role_menu(case.interaction, original, "New", ids)
        if reason not in ("stale", "database"):
            case.repository.update_select_menu.assert_not_awaited()
        case.interaction.followup.send.assert_awaited_once()
        case.post.edit.assert_not_awaited()
        case.post.delete.assert_not_awaited()

    asyncio.run(exercise())


def test_failed_discord_publish_keeps_durable_edit_and_rejects_stale_member_selection() -> None:
    async def exercise() -> None:
        case = EditorScenario()
        case.post.edit.side_effect = discord.Forbidden(
            Mock(status=403, reason="Forbidden"), "permission"
        )
        assert not await case.cog.edit_role_menu(case.interaction, case.original, "New", (11,))
        saved = case.repository.update_select_menu.await_args.args[0]
        assert saved.revision == 1
        assert "Saved the menu" in case.interaction.followup.send.await_args.args[0]
        case.bot.add_view.assert_called_once()
        case.repository.get_select_menu.return_value = saved
        stale_view = SelfRoleMenuView(case.repository, case.original)
        await stale_view.apply_selection(case.interaction, {10, 11})
        case.member.add_roles.assert_not_awaited()
        case.member.remove_roles.assert_not_awaited()
        assert "menu has changed" in case.interaction.followup.send.await_args.args[0]
        case.post.edit.side_effect = None
        assert await case.cog.edit_role_menu(case.interaction, saved, "New", (11,))
        case.post.delete.assert_not_awaited()

    asyncio.run(exercise())


def test_concurrent_save_does_not_publish_out_of_order() -> None:
    async def exercise() -> None:
        case = EditorScenario()
        publishing = asyncio.Event()
        resume = asyncio.Event()

        async def hold_publish(**kwargs: Any) -> None:
            publishing.set()
            await resume.wait()

        case.post.edit.side_effect = hold_publish
        first_save = asyncio.create_task(
            case.cog.edit_role_menu(case.interaction, case.original, "First", (11,))
        )
        await asyncio.wait_for(publishing.wait(), timeout=1)
        assert not await case.cog.edit_role_menu(case.interaction, case.original, "Second", (10,))
        resume.set()
        assert await first_save
        case.repository.update_select_menu.assert_awaited_once()
        case.post.edit.assert_awaited_once()

    asyncio.run(exercise())


def test_embed_fits_all_twenty_long_role_names() -> None:
    roles = tuple(StoredRole(i, "a" * 100, i) for i in range(20))
    embed = role_menu_embed("Roles", roles)
    assert all(len(field.value) <= 1024 for field in embed.fields)
    assert "\n".join(field.value for field in embed.fields).splitlines() == [
        f"• {role.role_name}" for role in roles
    ]

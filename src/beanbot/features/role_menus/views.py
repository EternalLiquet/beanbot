from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

import discord
from pymongo.errors import PyMongoError

from beanbot.features.role_menus.models import RoleMenu, StoredRole
from beanbot.features.role_menus.repository import RoleMenuRepository
from beanbot.features.role_menus.service import toggle_member_roles

if TYPE_CHECKING:
    from beanbot.features.role_menus.cog import RoleMenusCog

log = logging.getLogger(__name__)

SELF_ROLE_CUSTOM_ID_PREFIX = "beanbot:self-role-menu:"


def role_menu_embed(label: str, roles: Sequence[StoredRole]) -> discord.Embed:
    embed = discord.Embed(
        title=label,
        description="Choose one or more roles below. Selecting a role toggles it on or off.",
    )
    lines: list[str] = []
    for role in roles:
        line = f"• {role.role_name}"
        if len("\n".join([*lines, line])) > 1024:
            embed.add_field(name="Available roles", value="\n".join(lines), inline=False)
            lines.clear()
        lines.append(line)
    if lines:
        embed.add_field(name="Available roles", value="\n".join(lines), inline=False)
    return embed


def self_role_custom_id(message_id: int) -> str:
    return f"{SELF_ROLE_CUSTOM_ID_PREFIX}{message_id}"


def message_has_current_role_select(message: discord.Message, menu: RoleMenu) -> bool:
    expected_options = tuple((role.role_name[:100], str(role.role_id)) for role in menu.roles)
    expected_custom_id = self_role_custom_id(menu.message_id)

    for row in message.components:
        for component in getattr(row, "children", ()):
            if getattr(component, "custom_id", None) != expected_custom_id:
                continue
            actual_options = tuple(
                (option.label, option.value) for option in getattr(component, "options", ())
            )
            return (
                getattr(component, "type", None) is discord.ComponentType.string_select
                and getattr(component, "disabled", None) is False
                and actual_options == expected_options
                and getattr(component, "min_values", None) == 1
                and getattr(component, "max_values", None) == len(expected_options)
            )
    return False


class SelfRoleSelect(discord.ui.Select["SelfRoleMenuView"]):  # noqa: UP037
    def __init__(self, menu: RoleMenu) -> None:
        options = [
            discord.SelectOption(
                label=role.role_name[:100],
                value=str(role.role_id),
                description="Toggle this role",
            )
            for role in menu.roles
        ]
        super().__init__(
            custom_id=self_role_custom_id(menu.message_id),
            placeholder="Choose one or more roles to toggle",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        await view.apply_selection(interaction, {int(value) for value in self.values})


class SelfRoleMenuView(discord.ui.View):
    def __init__(
        self,
        repository: RoleMenuRepository,
        menu: RoleMenu,
    ) -> None:
        super().__init__(timeout=None)
        self.repository = repository
        self.menu = menu
        self.add_item(SelfRoleSelect(menu))

    async def apply_selection(
        self,
        interaction: discord.Interaction,
        selected_role_ids: set[int],
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "This menu only works in a server.",
                ephemeral=True,
            )
            return

        # Discord may still display old options after an interrupted admin edit.
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            current = await self.repository.get_select_menu(
                interaction.guild.id, self.menu.channel_id, self.menu.message_id
            )
        except PyMongoError:
            log.exception("Could not verify self-role menu %s", self.menu.message_id)
            await interaction.followup.send(
                "I couldn't verify the current menu. Please try again.", ephemeral=True
            )
            return
        if current is None or not selected_role_ids.issubset(
            role.role_id for role in current.roles
        ):
            await interaction.followup.send(
                "This menu has changed. Reopen it and choose your roles again.", ephemeral=True
            )
            return
        roles = [
            role
            for role_id in selected_role_ids
            if (role := interaction.guild.get_role(role_id)) is not None
        ]
        if not roles:
            await interaction.followup.send(
                "Those roles no longer exist.",
                ephemeral=True,
            )
            return

        try:
            result = await toggle_member_roles(interaction.user, roles)
        except (discord.Forbidden, discord.HTTPException):
            log.exception(
                "Could not toggle self roles: guild=%s user=%s menu=%s",
                interaction.guild.id,
                interaction.user.id,
                self.menu.message_id,
            )
            await interaction.followup.send(
                "I could not update those roles. Check my role hierarchy and permissions.",
                ephemeral=True,
            )
            return

        await self.repository.touch(self.menu.message_id)
        changes: list[str] = []
        if result.added:
            changes.append("Added: " + ", ".join(role.name for role in result.added))
        if result.removed:
            changes.append("Removed: " + ", ".join(role.name for role in result.removed))
        await interaction.followup.send("\n".join(changes), ephemeral=True)


class RoleMenuSetupView(discord.ui.View):
    def __init__(self, cog: RoleMenusCog, author_id: int, label: str) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id
        self.label = label

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message(
            "Only the administrator who started this setup can use it.",
            ephemeral=True,
        )
        return False


class RoleMenuBuilderView(RoleMenuSetupView):
    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Select all self-assignable roles",
        min_values=1,
        max_values=20,
    )
    async def select_roles(
        self,
        interaction: discord.Interaction,
        select: discord.ui.RoleSelect[RoleMenuBuilderView],
    ) -> None:
        roles = [value for value in select.values if isinstance(value, discord.Role)]
        await interaction.response.defer(ephemeral=True)
        created = await self.cog.create_role_menu(interaction, self.label, roles)
        if created:
            await interaction.edit_original_response(
                content="Self-role menu created.",
                view=None,
            )
            self.stop()


class RoleMenuEditView(RoleMenuSetupView):
    def __init__(
        self, cog: RoleMenusCog, author_id: int, label: str, menu: RoleMenu, guild: discord.Guild
    ) -> None:
        super().__init__(cog, author_id, label)
        self.menu = menu
        self.saving = False
        defaults = [role for stored in menu.roles if (role := guild.get_role(stored.role_id))]
        self.select_roles.default_values = defaults
        self.role_ids = tuple(role.id for role in defaults)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.saving or self.is_finished():
            await interaction.response.send_message(
                "This editor is already closing or saving.", ephemeral=True
            )
            return False
        return await super().interaction_check(interaction)

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Choose the roles this menu will offer",
        min_values=1,
        max_values=20,
    )
    async def select_roles(
        self, interaction: discord.Interaction, select: discord.ui.RoleSelect[RoleMenuEditView]
    ) -> None:
        selected = {role.id: role for role in select.values}
        # Keep surviving options in their published order and append new ones.
        kept = [role.role_id for role in self.menu.roles if role.role_id in selected]
        self.role_ids = tuple(dict.fromkeys([*kept, *selected]))
        select.default_values = [selected[role_id] for role_id in self.role_ids]
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Save", style=discord.ButtonStyle.success)
    async def save(
        self, interaction: discord.Interaction, button: discord.ui.Button[RoleMenuEditView]
    ) -> None:
        self.saving = True
        try:
            await interaction.response.defer()
            if await self.cog.edit_role_menu(interaction, self.menu, self.label, self.role_ids):
                self.stop()
                await interaction.edit_original_response(
                    content="Self-role menu updated.", view=None
                )
        finally:
            self.saving = False

    @discord.ui.button(label="Cancel")
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button[RoleMenuEditView]
    ) -> None:
        self.stop()
        await interaction.response.edit_message(content="Edit canceled.", view=None)

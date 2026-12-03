from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from pymongo.errors import PyMongoError

from beanbot.discord.bot import BeanBot
from beanbot.features.role_menus.models import RoleMenu, StoredRole
from beanbot.features.role_menus.repository import RoleMenuRepository
from beanbot.features.role_menus.service import LegacyReactionRoleService
from beanbot.features.role_menus.views import (
    RoleMenuBuilderView,
    RoleMenuEditView,
    SelfRoleMenuView,
    message_has_current_role_select,
    role_menu_embed,
)

log = logging.getLogger(__name__)


def _safe_allowed_mentions() -> discord.AllowedMentions:
    return discord.AllowedMentions(
        everyone=False,
        users=False,
        roles=False,
        replied_user=False,
    )


def _role_configuration_error(
    guild: discord.Guild, member: discord.Member, roles: Sequence[discord.Role]
) -> str | None:
    if not member.guild_permissions.manage_roles:
        return "You need Manage Roles to configure this menu."
    if not 1 <= len(roles) <= 20:
        return "Choose between 1 and 20 roles."
    if any(role.is_default() or role.managed for role in roles):
        return "Managed roles and the @everyone role cannot be self-assigned."
    if guild.me is None or not guild.me.guild_permissions.manage_roles:
        return "I need Manage Roles to configure this menu."
    if any(guild.me.top_role <= role for role in roles):
        return "My highest role must be above every selected role."
    if member.id != guild.owner_id and any(member.top_role <= role for role in roles):
        return "You can only configure roles below your highest role."
    return None


def _stored_roles(roles: Sequence[discord.Role]) -> tuple[StoredRole, ...]:
    return tuple(StoredRole(role.id, role.name, position) for position, role in enumerate(roles))


class RoleMenusCog(commands.Cog, name="Administrative Commands"):
    def __init__(self, bot: BeanBot) -> None:
        self.bot = bot
        self._editing_messages: set[int] = set()
        self.repository = (
            RoleMenuRepository(
                bot.mongo_client,
                bot.settings.mongo_database_name,
                bot.settings.mongo_role_menu_collection,
            )
            if bot.mongo_client is not None
            else None
        )
        self.legacy_reaction_service = (
            LegacyReactionRoleService(bot, self.repository) if self.repository is not None else None
        )

    async def cog_load(self) -> None:
        if self.repository is None:
            log.warning("MongoDB is not configured; self-role menus are disabled")
            return
        await self.repository.initialize()
        menus = await self.repository.get_select_menus()
        restored = 0
        for menu in menus:
            if not menu.roles:
                log.error(
                    "Cannot restore self-role menu with no roles: guild=%s channel=%s message=%s",
                    menu.guild_id,
                    menu.channel_id,
                    menu.message_id,
                )
                continue
            if await self._reconcile_select_menu(menu):
                restored += 1
        log.info("Restored %s/%s persistent self-role menus", restored, len(menus))

    async def _reconcile_select_menu(self, menu: RoleMenu) -> bool:
        repository = self.repository
        if repository is None:
            return False

        channel = self.bot.get_channel(menu.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(menu.channel_id)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                log.exception(
                    "Cannot access stored self-role menu channel: guild=%s channel=%s message=%s",
                    menu.guild_id,
                    menu.channel_id,
                    menu.message_id,
                )
                return False

        fetch_message = getattr(channel, "fetch_message", None)
        if fetch_message is None:
            log.error(
                "Stored self-role menu channel cannot fetch messages: guild=%s channel=%s message=%s",
                menu.guild_id,
                menu.channel_id,
                menu.message_id,
            )
            return False

        try:
            message = await fetch_message(menu.message_id)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            log.exception(
                "Cannot access stored self-role menu message: guild=%s channel=%s message=%s",
                menu.guild_id,
                menu.channel_id,
                menu.message_id,
            )
            return False

        view = SelfRoleMenuView(repository, menu)
        embed = role_menu_embed(menu.label, menu.roles)
        if not message_has_current_role_select(message, menu) or message.embeds != [embed]:
            try:
                await message.edit(
                    embed=embed, view=view, allowed_mentions=_safe_allowed_mentions()
                )
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                log.exception(
                    "Cannot repair stored self-role menu: guild=%s channel=%s message=%s",
                    menu.guild_id,
                    menu.channel_id,
                    menu.message_id,
                )
                return False
            log.info(
                "Repaired stored self-role menu component: guild=%s channel=%s message=%s",
                menu.guild_id,
                menu.channel_id,
                menu.message_id,
            )

        self.bot.add_view(view, message_id=menu.message_id)
        return True

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if self.legacy_reaction_service is not None:
            await self.legacy_reaction_service.handle(payload, add=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if self.legacy_reaction_service is not None:
            await self.legacy_reaction_service.handle(payload, add=False)

    @commands.hybrid_command(
        name="rolesetting",
        aliases=["role_setting", "rolesettings"],
        description="Create a persistent self-role menu",
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True, embed_links=True)
    async def role_setting(
        self,
        ctx: commands.Context,
        *,
        label: str = "Self-assignable roles",
    ) -> None:
        if self.repository is None:
            await ctx.reply("MongoDB is not configured, so self-role menus are unavailable.")
            return
        normalized_label = label.strip()
        if not normalized_label or len(normalized_label) > 100:
            await ctx.reply("The label must contain between 1 and 100 characters.")
            return

        await ctx.send(
            "Select every role that members should be able to toggle:",
            view=RoleMenuBuilderView(self, ctx.author.id, normalized_label),
            ephemeral=ctx.interaction is not None,
        )

    @commands.hybrid_command(
        name="rolemenuedit",
        aliases=["rolesettingedit"],
        description="Edit a self-role dropdown using its message link or ID in this channel",
    )
    @app_commands.describe(
        message="Link or ID of the dropdown message in this channel",
        label="Optional new menu title (1 to 100 characters)",
    )
    @app_commands.default_permissions(manage_roles=True)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True, embed_links=True)
    async def role_menu_edit(
        self, ctx: commands.Context, message: str, *, label: str | None = None
    ) -> None:
        guild = ctx.guild
        if guild is None:
            return
        await ctx.defer(ephemeral=True)
        if self.repository is None:
            await ctx.send(
                "MongoDB is not configured, so self-role menus are unavailable.", ephemeral=True
            )
            return
        if label is not None:
            label = label.strip()
            if not 1 <= len(label) <= 100:
                await ctx.send(
                    "The label must contain between 1 and 100 characters.", ephemeral=True
                )
                return
        try:
            target = await commands.PartialMessageConverter().convert(ctx, message)
        except commands.BadArgument:
            await ctx.send(
                "Use the menu's message link or message ID in its own channel.", ephemeral=True
            )
            return
        if target.channel.id != ctx.channel.id:
            await ctx.send("Run this command in the channel containing the menu.", ephemeral=True)
            return
        try:
            menu = await self.repository.get_select_menu(guild.id, ctx.channel.id, target.id)
        except PyMongoError:
            log.exception("Could not load self-role menu %s", target.id)
            await ctx.send("I could not load the menu. Please try again.", ephemeral=True)
            return
        if menu is None:
            await ctx.send(
                "That message is not a stored BeanBot self-role dropdown in this channel.",
                ephemeral=True,
            )
            return
        view = RoleMenuEditView(self, ctx.author.id, label or menu.label, menu, guild)
        await ctx.send(
            f"Editing **{discord.utils.escape_markdown(view.label)}**. Adjust the selected roles, then press Save.",
            view=view,
            ephemeral=True,
            allowed_mentions=_safe_allowed_mentions(),
        )

    async def edit_role_menu(
        self,
        interaction: discord.Interaction,
        original: RoleMenu,
        label: str,
        role_ids: Sequence[int],
    ) -> bool:
        repository = self.repository
        guild = interaction.guild
        channel = interaction.channel
        if (
            repository is None
            or guild is None
            or guild.id != original.guild_id
            or not isinstance(channel, discord.abc.Messageable)
            or channel.id != original.channel_id
            or not isinstance(interaction.user, discord.Member)
        ):
            await interaction.followup.send("This editor is unavailable here.", ephemeral=True)
            return False
        if not interaction.app_permissions.embed_links:
            await interaction.followup.send(
                "I need Embed Links in this channel to edit the menu.", ephemeral=True
            )
            return False
        roles = [role for role_id in role_ids if (role := guild.get_role(role_id)) is not None]
        if len(roles) != len(role_ids):
            await interaction.followup.send(
                "A selected role was deleted. Choose your roles again.", ephemeral=True
            )
            return False
        error = _role_configuration_error(guild, interaction.user, roles)
        if error:
            await interaction.followup.send(error, ephemeral=True)
            return False

        if original.message_id in self._editing_messages:
            await interaction.followup.send(
                "Another save is in progress for this menu. Please retry.", ephemeral=True
            )
            return False
        self._editing_messages.add(original.message_id)
        try:
            try:
                message = await channel.fetch_message(original.message_id)
            except (discord.HTTPException, aiohttp.ClientError, OSError):
                log.exception("Could not access self-role menu %s", original.message_id)
                await interaction.followup.send(
                    "I could not access the original menu message.", ephemeral=True
                )
                return False
            if self.bot.user is None or message.author.id != self.bot.user.id:
                await interaction.followup.send(
                    "I can only edit my own menu messages.", ephemeral=True
                )
                return False
            updated = replace(
                original, label=label, roles=_stored_roles(roles), revision=original.revision + 1
            )
            return await self._save_dropdown_edit(
                repository, interaction, message, updated, expected_revision=original.revision
            )
        finally:
            self._editing_messages.discard(original.message_id)

    async def _save_dropdown_edit(
        self,
        repository: RoleMenuRepository,
        interaction: discord.Interaction,
        message: discord.Message,
        updated: RoleMenu,
        *,
        expected_revision: int,
    ) -> bool:
        try:
            saved = await repository.update_select_menu(
                updated, expected_revision=expected_revision
            )
        except PyMongoError:
            log.exception("Could not confirm save for self-role menu %s", message.id)
            await interaction.followup.send(
                "I could not confirm the database update. Reopen the editor before retrying.",
                ephemeral=True,
            )
            return False
        if not saved:
            await interaction.followup.send(
                "This menu changed since you opened it. Reopen the editor to get the latest version.",
                ephemeral=True,
            )
            return False

        view = SelfRoleMenuView(repository, updated)
        try:
            await message.edit(
                embed=role_menu_embed(updated.label, updated.roles),
                view=view,
                allowed_mentions=_safe_allowed_mentions(),
            )
        except (discord.HTTPException, aiohttp.ClientError, OSError):
            log.exception("Could not publish saved self-role menu %s", message.id)
            self.bot.add_view(view, message_id=message.id)
            await interaction.followup.send(
                "Saved the menu, but I couldn't update the Discord post. Check my channel permissions, "
                "then reopen the editor and press Save to retry.",
                ephemeral=True,
            )
            return False
        return True

    async def create_role_menu(
        self,
        interaction: discord.Interaction,
        label: str,
        roles: Sequence[discord.Role],
    ) -> bool:
        repository = self.repository
        if repository is None:
            await interaction.followup.send("MongoDB is not configured.", ephemeral=True)
            return False
        guild = interaction.guild
        channel = interaction.channel
        if (
            guild is None
            or not isinstance(channel, discord.abc.Messageable)
            or not isinstance(interaction.user, discord.Member)
        ):
            await interaction.followup.send("This setup only works in a server.", ephemeral=True)
            return False

        error = _role_configuration_error(guild, interaction.user, roles)
        if error:
            await interaction.followup.send(error, ephemeral=True)
            return False

        stored = _stored_roles(roles)
        embed = role_menu_embed(label, stored)

        try:
            role_message = await channel.send(
                embed=embed,
                allowed_mentions=_safe_allowed_mentions(),
            )
        except discord.HTTPException:
            log.exception(
                "Could not publish self-role menu message: guild=%s channel=%s",
                guild.id,
                channel.id,
            )
            try:
                await interaction.followup.send(
                    "I could not publish the self-role menu in this channel.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                log.exception(
                    "Could not report self-role menu publication failure: guild=%s channel=%s",
                    guild.id,
                    channel.id,
                )
            return False

        menu = RoleMenu(
            guild_id=guild.id,
            channel_id=channel.id,
            message_id=role_message.id,
            label=label,
            roles=stored,
        )

        return await self._persist_role_menu(
            repository,
            interaction,
            role_message,
            menu,
            guild.id,
        )

    async def _persist_role_menu(
        self,
        repository: RoleMenuRepository,
        interaction: discord.Interaction,
        role_message: discord.Message,
        menu: RoleMenu,
        guild_id: int,
    ) -> bool:
        try:
            await repository.save(menu)
            await role_message.edit(view=SelfRoleMenuView(repository, menu))
        except (discord.HTTPException, PyMongoError):
            log.exception(
                "Could not create self-role menu: guild=%s message=%s",
                guild_id,
                role_message.id,
            )
            try:
                await repository.delete(role_message.id)
            except PyMongoError:
                log.exception(
                    "Could not remove failed self-role menu record: guild=%s message=%s",
                    guild_id,
                    role_message.id,
                )
            try:
                await role_message.delete()
            except discord.HTTPException:
                log.exception(
                    "Could not remove failed self-role menu message: guild=%s message=%s",
                    guild_id,
                    role_message.id,
                )
            try:
                await interaction.followup.send(
                    "I could not create that self-role menu.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                log.exception(
                    "Could not report failed self-role menu creation: guild=%s message=%s",
                    guild_id,
                    role_message.id,
                )
            return False

        return True


async def setup(bot: BeanBot) -> None:
    await bot.add_cog(RoleMenusCog(bot))

# Self-role menus

Beanbot's self-role feature is a vertical slice under
`src/beanbot/features/role_menus/`:

- `models.py` defines the versioned Mongo document model and emoji-key normalization.
- `repository.py` owns MongoDB queries and indexes.
- `service.py` contains Discord-independent role toggling plus legacy reaction handling.
- `views.py` defines the persistent Discord role picker and administrator setup UI.
- `cog.py` wires commands, views, storage, and Discord events together.

New menus use Discord components. An administrator runs `%rolesetting [label]`, selects up to 20
roles at once, and Beanbot publishes a persistent multi-select. A member can then toggle several
roles in one interaction.

To edit an existing dropdown, copy its message link and run
`%rolemenuedit <message-link-or-ID> [new label]` in the same channel, or use `/rolemenuedit`.
The picker starts with the menu's existing server roles selected. Add or remove roles and press
**Save**, or use **Cancel** to discard the draft. To rename a menu, supply the new label and
press **Save**. Editing changes future choices on the original message. Members keep roles
they already have. Migrated emoji-reaction messages continue to use the legacy handler.

Only the person who opened the five-minute editor can save it. BeanBot rechecks Manage Roles
and role hierarchy at save time. If another administrator saved first, reopen the editor to
review their changes. Each save updates the existing MongoDB record before publishing to Discord.
If Discord cannot update the post, restore channel access and reopen the editor to retry.
Member selections are checked against the stored role list, including while a post needs repair.

At startup Beanbot fetches every stored select-menu message. If the message exists but its role
component or embed is missing or stale, the bot repairs the post before registering its persistent
callback. Deleted or inaccessible channels and messages are logged with their guild, channel, and
message IDs; stored records are not deleted automatically.

## Storage

Runtime configuration defaults to the new `BeanBotPythonDB.roleMenus` namespace. The C# bot's
`BeanBotDB.roleSettings` collection is not opened by the runtime feature and is never mutated by
the migration.

Each target document has a `schema_version`, a `menu_type`, Discord location IDs, a label, and an
ordered `roles` array. New component menus use `menu_type: "select"`. Migrated messages use
`menu_type: "reaction"` and retain a canonical emoji key so their existing reactions continue to
work.

Canonical emoji keys are either `custom:<discord-id>` or `name:<emoji-name-or-unicode>`. The
migration accepts both legacy `emojiId` and `emojiKey` fields.

Migrated documents are uniquely identified by the complete source namespace: source database,
source collection, and legacy `_id`. Startup and migration initialization replace the earlier
legacy-ID-only index with this compound unique index. This allows separate source collections to
contain the same `_id` without colliding.

`last_accessed` is best-effort operational metadata. A transient MongoDB failure while updating it
is logged and never blocks a select-menu response or a migrated reaction-role change.

## Migration procedure

1. Back up `BeanBotDB` using the normal MongoDB backup process.
2. Stop the C# bot so role-setting documents do not change during the copy.
3. Run the default dry run:

   ```powershell
   python -m beanbot.migrations.migrate_role_settings
   ```

4. Confirm `invalid` and `conflicts` are both zero.
5. Confirm the target MongoDB deployment supports transactions. Apply requires a replica set or
   mongos; it refuses to insert on a standalone server.
6. Apply the copy:

   ```powershell
   python -m beanbot.migrations.migrate_role_settings --apply
   ```

7. Run the dry run again. Every valid document should now appear as `already migrated`.
8. Start the Python bot and verify one migrated reaction message and one newly created select menu.

Apply mode performs a complete preflight before its first write, then inserts every eligible
document in one MongoDB transaction. Invalid source documents or preflight conflicts prevent the
transaction from starting. A duplicate or write failure during the write phase aborts the
transaction, so no candidate from that run is committed. If transactions are unavailable, apply
reports that condition and inserts nothing. The legacy database remains the rollback source;
deleting the new `BeanBotPythonDB` database does not affect it.

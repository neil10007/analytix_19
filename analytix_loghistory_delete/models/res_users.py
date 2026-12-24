# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import AccessError

SUPER_ADMIN_GROUP = 'analytix_loghistory_delete.group_log_history_super_admin'


class ResGroups(models.Model):
    _inherit = 'res.groups'

    @api.model
    def _get_view_group_hierarchy(self):
        """Hide the Log History Delete Super Admin group from non-super-admins.

        Because the group has no privilege_id, Odoo 19 renders it under Extra Rights
        only when Developer Mode is enabled. Filtering it here ensures that even in
        Developer Mode, only Super Administrators can see it.
        """
        hierarchy = super()._get_view_group_hierarchy()
        if self.env['mail.message']._is_log_history_super_admin():
            return hierarchy

        super_group = self.env.ref(SUPER_ADMIN_GROUP, raise_if_not_found=False)
        if not super_group or super_group.id not in hierarchy.get('groups', {}):
            return hierarchy

        return {
            **hierarchy,
            'groups': {
                gid: gdata
                for gid, gdata in hierarchy['groups'].items()
                if gid != super_group.id
            },
        }

    def write(self, vals):
        """Prevent non-super-admins from modifying the Log History Delete Super Admin group."""
        if not self.env['mail.message']._is_log_history_super_admin():
            super_group = self.env.ref(SUPER_ADMIN_GROUP, raise_if_not_found=False)
            if super_group and super_group in self:
                raise AccessError(
                    _("Only Super Administrators can modify the Log History Delete access group.")
                )
        return super().write(vals)


class ResUsers(models.Model):
    _inherit = 'res.users'

    @api.model
    def _init_store_data(self, store):
        """Expose Super Admin log-deletion capability to the frontend mail store."""
        super()._init_store_data(store)
        store.add_global_values(
            isLogHistorySuperAdmin=self.env['mail.message']._is_log_history_super_admin(),
        )

    def write(self, vals):
        """Prevent non-super-admins from granting or revoking the Super Admin log-delete group.

        Also preserves existing membership when a non-super-admin saves a Super Admin user
        via the res_user_group_ids widget (which uses Command.set without hidden groups).
        """
        if 'group_ids' in vals and not self.env['mail.message']._is_log_history_super_admin():
            super_group = self.env.ref(SUPER_ADMIN_GROUP, raise_if_not_found=False)
            if super_group:
                gid = super_group.id
                users_with_group = self.sudo().filtered(lambda u: super_group in u.group_ids)
                commands = vals['group_ids']

                for cmd in commands:
                    if not isinstance(cmd, (list, tuple)) or not cmd:
                        continue
                    op = cmd[0]
                    if op == fields.Command.LINK and cmd[1] == gid:
                        raise AccessError(
                            _("Only Super Administrators can assign Log History Delete access.")
                        )
                    if op == fields.Command.UNLINK and cmd[1] == gid:
                        raise AccessError(
                            _("Only Super Administrators can revoke Log History Delete access.")
                        )
                    if op == fields.Command.SET and gid in (cmd[2] or []):
                        if len(users_with_group) != len(self):
                            raise AccessError(
                                _("Only Super Administrators can assign Log History Delete access.")
                            )

                res = super().write(vals)
                # Preserve existing Super Admin membership if Command.set/clear omitted the hidden group
                if users_with_group:
                    missing = users_with_group.filtered(lambda u: super_group not in u.group_ids)
                    if missing:
                        missing.sudo().write({'group_ids': [fields.Command.link(gid)]})
                return res

        return super().write(vals)

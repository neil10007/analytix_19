# -*- coding: utf-8 -*-
import logging

from odoo import api, models

_logger = logging.getLogger(__name__)

DASHBOARD_ACTION_XML_IDS = (
    'analytix_finance_dashboard.action_analytix_finance_dashboard',
    'analytix_finance_dashboard.action_analytix_finance_dashboard_accounting',
)


class ResUsers(models.Model):
    _inherit = 'res.users'

    @api.model
    def _get_dashboard_access_and_actions(self):
        access_group = self.env.ref(
            'analytix_dashboard_access.group_analytix_dashboard_access',
            raise_if_not_found=False,
        )
        primary_action = self.env.ref(
            'analytix_finance_dashboard.action_analytix_finance_dashboard',
            raise_if_not_found=False,
        )
        dashboard_action_ids = set()
        for xml_id in DASHBOARD_ACTION_XML_IDS:
            action = self.env.ref(xml_id, raise_if_not_found=False)
            if action:
                dashboard_action_ids.add(action.id)
        return access_group, primary_action, dashboard_action_ids

    def _sync_dashboard_home_action(self):
        """Ensure home action matches Dashboard Access group membership."""
        if self.env.context.get('_skip_dashboard_home_sync'):
            return
        access_group, primary_action, dashboard_action_ids = self._get_dashboard_access_and_actions()
        if not access_group or not dashboard_action_ids:
            return

        for user in self.sudo():
            if user.share:
                continue
            has_access = access_group in user.all_group_ids
            # Compare by ID because user.action_id is an ir.actions.actions recordset
            # while env.ref(...) returns an ir.actions.client recordset.
            if not has_access and user.action_id.id in dashboard_action_ids:
                user.with_context(_skip_dashboard_home_sync=True).write({'action_id': False})
            elif has_access and not user.action_id and primary_action:
                user.with_context(_skip_dashboard_home_sync=True).write({'action_id': primary_action.id})

    @api.model
    def _sync_all_dashboard_home_actions(self):
        """Clear Dashboard home action for all internal users without Dashboard access."""
        access_group, _primary_action, dashboard_action_ids = self._get_dashboard_access_and_actions()
        if not access_group or not dashboard_action_ids:
            return

        candidates = self.sudo().search([
            ('share', '=', False),
            ('action_id', 'in', list(dashboard_action_ids)),
        ])
        unauthorized_users = candidates.filtered(lambda u: access_group not in u.all_group_ids)
        if unauthorized_users:
            unauthorized_users.with_context(_skip_dashboard_home_sync=True).write({'action_id': False})
            _logger.info(
                "Analytix Dashboard Access: cleared Dashboard home action for %d unauthorized user(s).",
                len(unauthorized_users),
            )

    @api.model_create_multi
    def create(self, vals_list):
        users = super().create(vals_list)
        users._sync_dashboard_home_action()
        return users

    def write(self, vals):
        res = super().write(vals)
        if not self.env.context.get('_skip_dashboard_home_sync'):
            self._sync_dashboard_home_action()
        return res


class ResGroups(models.Model):
    _inherit = 'res.groups'

    def write(self, vals):
        access_group = self.env.ref(
            'analytix_dashboard_access.group_analytix_dashboard_access',
            raise_if_not_found=False,
        )
        track_membership = bool(access_group and ('user_ids' in vals or 'implied_ids' in vals))
        before_relevant = bool(
            track_membership
            and any(access_group in group.all_implied_ids for group in self.sudo())
        )
        before_users = self.sudo().mapped('user_ids') if track_membership else self.env['res.users']
        res = super().write(vals)
        if track_membership:
            after_relevant = any(access_group in group.all_implied_ids for group in self.sudo())
            if before_relevant or after_relevant:
                after_users = self.sudo().mapped('user_ids')
                (before_users | after_users)._sync_dashboard_home_action()
        return res

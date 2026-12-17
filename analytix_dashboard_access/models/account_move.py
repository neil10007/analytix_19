# -*- coding: utf-8 -*-
from odoo import _, api, models
from odoo.exceptions import AccessError


class AccountMove(models.Model):
    _inherit = 'account.move'

    @api.model
    def _check_analytix_dashboard_access(self):
        if not self.env.su and not self.env.user.has_group(
            'analytix_dashboard_access.group_analytix_dashboard_access'
        ):
            raise AccessError(_("You do not have access to the Analytix Finance Dashboard."))

    @api.model
    def get_analytix_dashboard_data(self, filter_name='this_month', date_from=None, date_to=None):
        self._check_analytix_dashboard_access()
        return super().get_analytix_dashboard_data(
            filter_name=filter_name,
            date_from=date_from,
            date_to=date_to,
        )

    @api.model
    def get_analytix_inventory_data(self):
        self._check_analytix_dashboard_access()
        return super().get_analytix_inventory_data()

    @api.model
    def get_analytix_invoices_data(self, filter_name='this_month', move_type='customer', date_from=None, date_to=None):
        self._check_analytix_dashboard_access()
        return super().get_analytix_invoices_data(
            filter_name=filter_name,
            move_type=move_type,
            date_from=date_from,
            date_to=date_to,
        )

    @api.model
    def get_analytix_journals_data(self, filter_name='this_month', date_from=None, date_to=None):
        self._check_analytix_dashboard_access()
        return super().get_analytix_journals_data(
            filter_name=filter_name,
            date_from=date_from,
            date_to=date_to,
        )

    @api.model
    def get_analytix_pl_data(self, filter_name='this_month', date_from=None, date_to=None, compare_date_from=None, compare_date_to=None):
        self._check_analytix_dashboard_access()
        return super().get_analytix_pl_data(
            filter_name=filter_name,
            date_from=date_from,
            date_to=date_to,
            compare_date_from=compare_date_from,
            compare_date_to=compare_date_to,
        )

    @api.model
    def get_analytix_balance_sheet_data(self, as_of_date_str=None, compare_date_str=None):
        self._check_analytix_dashboard_access()
        return super().get_analytix_balance_sheet_data(
            as_of_date_str=as_of_date_str,
            compare_date_str=compare_date_str,
        )

    @api.model
    def get_analytix_trial_balance_data(
        self,
        filter_name='this_month',
        date_from=None,
        date_to=None,
        target_moves='posted',
        hide_zero='hide',
        hierarchy_level='none',
    ):
        self._check_analytix_dashboard_access()
        return super().get_analytix_trial_balance_data(
            filter_name=filter_name,
            date_from=date_from,
            date_to=date_to,
            target_moves=target_moves,
            hide_zero=hide_zero,
            hierarchy_level=hierarchy_level,
        )

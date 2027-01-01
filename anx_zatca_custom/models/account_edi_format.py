from odoo import _, models


class AccountEdiFormat(models.Model):
    _inherit = 'account.edi.format'

    def _l10n_sa_check_seller_missing_info(self, invoice):
        company = invoice.company_id
        missing_fields = []
        if not company._get_zatca_state_id():
            missing_fields.append(_('State'))
        if not company._get_zatca_city():
            missing_fields.append(_('City'))
        return missing_fields

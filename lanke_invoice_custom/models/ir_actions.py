# -*- coding: utf-8 -*-
from odoo import models


class IrActions(models.Model):
    _inherit = 'ir.actions.actions'

    def get_bindings(self, model_name):
        result = super().get_bindings(model_name)
        if model_name == 'account.move' and result.get('report'):
            lanke_report = self.env.ref(
                'lanke_invoice_custom.action_report_lanke_vat_invoice',
                raise_if_not_found=False,
            )
            if lanke_report:
                reports = list(result['report'])
                lanke_idx = next(
                    (i for i, act in enumerate(reports) if act.get('id') == lanke_report.id),
                    None,
                )
                if lanke_idx is not None:
                    lanke_action = reports.pop(lanke_idx)
                    invoice_pdf = self.env.ref(
                        'account.account_invoices',
                        raise_if_not_found=False,
                    )
                    insert_idx = 0
                    if invoice_pdf:
                        inv_idx = next(
                            (i for i, act in enumerate(reports) if act.get('id') == invoice_pdf.id),
                            None,
                        )
                        if inv_idx is not None:
                            insert_idx = inv_idx
                    reports.insert(insert_idx, lanke_action)
                    result['report'] = reports
        return result

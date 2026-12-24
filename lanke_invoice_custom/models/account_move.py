# -*- coding: utf-8 -*-
from odoo import fields, models


class AccountMove(models.Model):
    _inherit = 'account.move'

    lanke_internal_ref = fields.Char(
        string="Internal Ref.",
        copy=False,
        help="Internal reference number displayed on the Lanke VAT Invoice.",
    )
    lanke_billing_period = fields.Char(
        string="Billing Period",
        copy=False,
        help="Billing period displayed on the Lanke VAT Invoice (e.g. Dec-2026).",
    )
    lanke_project_name = fields.Char(
        string="Project",
        copy=False,
        help="Project name displayed on the Lanke VAT Invoice.",
    )
    lanke_contract_no = fields.Char(
        string="Contract NO.",
        copy=False,
        help="Contract number displayed on the Lanke VAT Invoice.",
    )

    def _lanke_get_partner_address(self, partner):
        """Build a clean single-line formatted address for a partner."""
        self.ensure_one()
        if not partner:
            return ''
        parts = [
            partner.street,
            partner.street2,
            f"Postal Code {partner.zip}" if partner.zip else False,
            partner.city,
            partner.state_id.name if partner.state_id else False,
            partner.country_id.name if partner.country_id else False,
        ]
        return ', '.join(p for p in parts if p)

    def _lanke_get_bank_info(self):
        """Return bank details dict from invoice bank, company bank fields, or company partner banks."""
        self.ensure_one()
        company = self.company_id
        bank = self.partner_bank_id
        if bank:
            swift = getattr(bank, 'swift_code', False) or (bank.bank_id.bic if bank.bank_id else '') or ''
            iban = getattr(bank, 'iban', False) or ''
            acc_num = bank.acc_number or ''
            return {
                'acc_name': bank.acc_holder_name or company.name or '',
                'bank_name': bank.bank_id.name if bank.bank_id else '',
                'swift_code': swift,
                'acc_number': acc_num,
                'iban': iban,
                'currency_label': (
                    (bank.currency_id.currency_unit_label or bank.currency_id.name)
                    if bank.currency_id
                    else (self.currency_id.currency_unit_label or self.currency_id.name or '')
                ),
            }

        # Check company-level bank fields (e.g. from advanced_vat_invoice on res.company)
        comp_bank_name = getattr(company, 'bank_name', False) or ''
        comp_acc_num = getattr(company, 'bank_account_number', False) or ''
        comp_iban = getattr(company, 'bank_iban', False) or ''
        comp_swift = getattr(company, 'bank_swift', False) or ''
        comp_acc_name = getattr(company, 'bank_account_name', False) or ''
        if any((comp_bank_name, comp_acc_num, comp_iban, comp_swift, comp_acc_name)):
            return {
                'acc_name': comp_acc_name or company.name or '',
                'bank_name': comp_bank_name,
                'swift_code': comp_swift,
                'acc_number': comp_acc_num,
                'iban': comp_iban,
                'currency_label': '',
            }

        # Fallback to company's res.partner.bank records
        if company and company.partner_id:
            banks = company.partner_id.bank_ids.filtered(
                lambda b: not b.company_id or b.company_id == company
            )
            bank = banks[:1]
            if bank:
                swift = getattr(bank, 'swift_code', False) or (bank.bank_id.bic if bank.bank_id else '') or ''
                iban = getattr(bank, 'iban', False) or ''
                return {
                    'acc_name': bank.acc_holder_name or company.name or '',
                    'bank_name': bank.bank_id.name if bank.bank_id else '',
                    'swift_code': swift,
                    'acc_number': bank.acc_number or '',
                    'iban': iban,
                    'currency_label': (
                        (bank.currency_id.currency_unit_label or bank.currency_id.name)
                        if bank.currency_id
                        else (self.currency_id.currency_unit_label or self.currency_id.name or '')
                    ),
                }

        return {
            'acc_name': company.name or '',
            'bank_name': '',
            'swift_code': '',
            'acc_number': '',
            'iban': '',
            'currency_label': '',
        }

    def _lanke_get_amount_in_words(self):
        """Return total amount in words in English, formatted like the Lanke sample."""
        self.ensure_one()
        if not self.currency_id:
            return ''
        text = self.currency_id.with_context(lang='en_US').amount_to_text(self.amount_total)
        # Ensure it ends with 'Only' if not already present
        if text and not text.strip().lower().endswith('only'):
            text = f"{text} Only"
        return text

    def _lanke_get_invoice_titles(self):
        """Return bilingual (Arabic, English) ZATCA-compliant invoice title tuple."""
        self.ensure_one()
        if self.move_type == 'out_refund':
            return ('إشعار دائن', 'CREDIT NOTE')
        if self.move_type == 'out_invoice' and self.debit_origin_id:
            return ('إشعار مدين', 'DEBIT NOTE')
        if self._l10n_sa_is_simplified():
            return ('فاتورة ضريبية مبسطة', 'SIMPLIFIED TAX INVOICE')
        return ('فاتورة ضريبية', 'TAX INVOICE')

    def _lanke_get_line_vat_rate(self, line):
        """Return formatted VAT percentage string for an invoice line (e.g. '15%')."""
        self.ensure_one()
        pct_taxes = line.tax_ids.filtered(lambda t: t.amount_type == 'percent')
        if not pct_taxes:
            return '0%'
        rate = sum(pct_taxes.mapped('amount'))
        if rate == int(rate):
            return f"{int(rate)}%"
        return f"{rate:.2f}%"

import base64
from base64 import b64encode
from datetime import datetime
from lxml import etree

from odoo import api, fields, models
from odoo.tools import float_repr


class AccountMove(models.Model):
    _inherit = 'account.move'

    @api.model
    def _l10n_sa_get_qr_code(self, company_id, unsigned_xml, certificate, signature, is_b2c=False):
        """Use effective ZATCA company name and VAT (falling back to standard company fields)."""
        if not company_id.zatca_company_name and not company_id.zatca_vat:
            return super()._l10n_sa_get_qr_code(
                company_id, unsigned_xml, certificate, signature, is_b2c=is_b2c
            )

        def xpath_ns(expr):
            return root.xpath(expr, namespaces=edi_format._l10n_sa_get_namespaces())[0].text.strip()

        qr_code_str = b''
        root = etree.fromstring(unsigned_xml)
        edi_format = self.env['account.edi.xml.ubl_21.zatca']

        etree.indent(root, space='    ')

        invoice_date = xpath_ns('//cbc:IssueDate')
        invoice_time = xpath_ns('//cbc:IssueTime')
        invoice_datetime = datetime.strptime(invoice_date + ' ' + invoice_time, '%Y-%m-%d %H:%M:%S')

        seller_name = company_id._get_zatca_company_name()
        seller_vat = company_id._get_zatca_vat()

        if invoice_datetime and seller_vat and certificate and signature:
            prehash_content = etree.tostring(root)
            invoice_hash = edi_format._l10n_sa_generate_invoice_xml_hash(prehash_content, 'digest')

            amount_total = float(xpath_ns('//cbc:PayableAmount'))
            amount_tax = float(xpath_ns('//cac:TaxTotal/cbc:TaxAmount'))
            seller_name_enc = self._l10n_sa_get_qr_code_encoding(1, seller_name.encode())
            seller_vat_enc = self._l10n_sa_get_qr_code_encoding(2, seller_vat.encode())
            timestamp_enc = self._l10n_sa_get_qr_code_encoding(
                3, invoice_datetime.strftime("%Y-%m-%dT%H:%M:%S").encode()
            )
            amount_total_enc = self._l10n_sa_get_qr_code_encoding(4, float_repr(abs(amount_total), 2).encode())
            amount_tax_enc = self._l10n_sa_get_qr_code_encoding(5, float_repr(abs(amount_tax), 2).encode())
            invoice_hash_enc = self._l10n_sa_get_qr_code_encoding(6, invoice_hash)
            signature_enc = self._l10n_sa_get_qr_code_encoding(7, signature.encode())
            public_key_enc = self._l10n_sa_get_qr_code_encoding(
                8, base64.b64decode(certificate._get_public_key_bytes(formatting='base64'))
            )

            qr_code_str = (
                seller_name_enc + seller_vat_enc + timestamp_enc + amount_total_enc
                + amount_tax_enc + invoice_hash_enc + signature_enc + public_key_enc
            )

            if is_b2c:
                qr_code_str += self._l10n_sa_get_qr_code_encoding(
                    9, base64.b64decode(certificate._get_signature_bytes(formatting='base64'))
                )

        return qr_code_str

    @api.depends('company_id.zatca_company_name', 'company_id.zatca_vat')
    def _compute_qr_code_str(self):
        super()._compute_qr_code_str()
        for move in self:
            if not move.company_id.zatca_company_name and not move.company_id.zatca_vat:
                continue
            zatca_document = move.edi_document_ids.filtered(lambda d: d.edi_format_id.code == 'sa_zatca')
            is_phase_two = (
                move.country_code == 'SA'
                and move.move_type in ('out_invoice', 'out_refund')
                and bool(zatca_document)
                and move.state != 'draft'
            )
            if not is_phase_two:
                seller_vat = move.company_id._get_zatca_vat()
                if move.l10n_sa_confirmation_datetime and seller_vat:
                    seller_name = move.company_id._get_zatca_company_name()
                    seller_name_enc = self._l10n_sa_get_qr_code_encoding(1, seller_name.encode())
                    company_vat_enc = self._l10n_sa_get_qr_code_encoding(2, seller_vat.encode())
                    time_sa = fields.Datetime.context_timestamp(
                        self.with_context(tz='Asia/Riyadh'), move.l10n_sa_confirmation_datetime
                    )
                    timestamp_enc = self._l10n_sa_get_qr_code_encoding(
                        3, time_sa.strftime(self._get_iso_format_asia_riyadh_date('T')).encode()
                    )
                    totals = move._get_l10n_sa_totals()
                    invoice_total_enc = self._l10n_sa_get_qr_code_encoding(
                        4, float_repr(abs(totals['total_amount']), 2).encode()
                    )
                    total_vat_enc = self._l10n_sa_get_qr_code_encoding(
                        5, float_repr(abs(totals['total_tax']), 2).encode()
                    )
                    str_to_encode = (
                        seller_name_enc + company_vat_enc + timestamp_enc + invoice_total_enc + total_vat_enc
                    )
                    move.l10n_sa_qr_code_str = b64encode(str_to_encode).decode()

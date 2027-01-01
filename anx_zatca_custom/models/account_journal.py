from lxml import etree

from odoo import _, models
from odoo.exceptions import UserError


class AccountJournal(models.Model):
    _inherit = 'account.journal'

    def _l10n_sa_generate_csr(self):
        self.ensure_one()
        required_fields = self._l10n_sa_csr_required_fields()
        missing_fields = [
            self.company_id._fields[f].string
            for f in required_fields
            if not self.company_id._get_zatca_field_value(f)
        ]
        if missing_fields:
            raise UserError(
                _(
                    "Please set the following on %(company_name)s: %(fields)s",
                    company_name=self.company_id.name,
                    fields=", ".join(missing_fields),
                ),
            )
        self._l10n_sa_reset_certificates()
        self.l10n_sa_csr = self.env['certificate.certificate'].sudo()._l10n_sa_get_csr_str(self)

    def _l10n_sa_prepare_invoice_xml(self, xml_content):
        company = self.company_id
        if not company.zatca_company_name and not company.zatca_vat:
            return super()._l10n_sa_prepare_invoice_xml(xml_content)

        ubl_extensions = etree.fromstring(
            self.env['ir.qweb']._render('l10n_sa_edi.export_sa_zatca_ubl_extensions')
        )
        root = etree.fromstring(xml_content.encode())
        root.insert(0, ubl_extensions)
        ns_map = self.env['account.edi.xml.ubl_21.zatca']._l10n_sa_get_namespaces()

        zatca_vat = company._get_zatca_vat()
        if zatca_vat:
            for vat_xpath in [
                '//cac:AccountingSupplierParty/cac:Party/cac:PartyTaxScheme/cbc:CompanyID',
                '//cac:AccountingSupplierParty/cac:Party/cac:PartyLegalEntity/cbc:CompanyID',
            ]:
                elements = root.xpath(vat_xpath, namespaces=ns_map)
                if elements:
                    elements[0].text = zatca_vat

        zatca_name = company._get_zatca_company_name()
        name_nodes = [
            'cac:PartyName/cbc:Name',
            'cac:PartyTaxScheme/cbc:RegistrationName',
            'cac:PartyLegalEntity/cbc:RegistrationName',
            'cac:Contact/cbc:Name',
        ]
        for node in name_nodes:
            elements = root.xpath('//cac:AccountingSupplierParty/cac:Party/' + node, namespaces=ns_map)
            if elements:
                elements[0].text = zatca_name

        return etree.tostring(root)

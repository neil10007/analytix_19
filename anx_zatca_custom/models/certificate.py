from odoo import _, api, models, service

from odoo.addons.l10n_sa_edi.models.certificate import CERT_TEMPLATE_NAME


class CertificateCertificate(models.Model):
    _inherit = 'certificate.certificate'

    @api.model
    def _l10n_sa_get_csr_vals(self, journal):
        company_id = journal.company_id
        parent_company_id = company_id.parent_id
        version_info = service.common.exp_version()

        company_name = company_id._get_zatca_company_name()
        parent_name = parent_company_id._get_zatca_company_name() if parent_company_id else False
        company_vat = company_id._get_zatca_vat() or ''
        parent_vat = parent_company_id._get_zatca_vat() if parent_company_id else False

        return {
            "country_name": {
                "value": company_id._get_zatca_country_id().code,
                "name": _("Country Name"),
            },
            "org_unit_name": {
                "value": company_name if parent_company_id else company_vat[:10],
                "name": _("Company Name"),
            },
            "org_name": {
                "value": parent_name if parent_company_id else company_name,
                "name": _("Parent Company Name") if parent_company_id else _("Company Name"),
            },
            "common_name": {
                "value": f"{journal.code}-{journal.name}-{company_name}",
                "name": _("Common Name"),
            },
            "org_id": {
                "value": parent_vat if parent_company_id else company_vat,
                "name": _("Parent Company VAT") if parent_company_id else _("Company VAT"),
            },
            "state_name": {
                "value": company_id._get_zatca_state_id().name,
                "name": _("State/Province Name"),
            },
            "locality_name": {
                "value": company_id._get_zatca_city(),
                "name": _("Locality Name"),
            },
            "egs_serial": {
                "value": f"1-Odoo|2-{version_info['server_serie']}|3-{journal.id}",
                "name": _("Journal Serial Number"),
            },
            "org_uid": {
                "value": company_vat,
                "name": _("Company VAT"),
            },
            "invoice_type": {
                "value": company_id._l10n_sa_get_csr_invoice_type(),
                "name": _("Invoice Type"),
            },
            "location": {
                "value": company_id._get_zatca_street(),
                "name": _("Street"),
            },
            "industry": {
                "value": company_id._get_zatca_industry_name(),
                "name": _("Partner Industry Name"),
            },
            "cert_tmp": {
                "value": CERT_TEMPLATE_NAME[company_id.l10n_sa_api_mode],
                "name": _("Certificate Template Name"),
            },
        }

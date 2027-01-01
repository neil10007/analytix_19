import re

from odoo import _, fields, models

ZATCA_IDENTIFICATION_SCHEMES = [
    ('TIN', 'Tax Identification Number'),
    ('CRN', 'Commercial Registration Number'),
    ('MOM', 'Momra License'),
    ('MLS', 'MLSD License'),
    ('700', '700 Number'),
    ('SAG', 'Sagia License'),
    ('NAT', 'National ID'),
    ('GCC', 'GCC ID'),
    ('IQA', 'Iqama Number'),
    ('PAS', 'Passport ID'),
    ('OTH', 'Other ID'),
]


class ResCompany(models.Model):
    _inherit = 'res.company'

    # Identity & Tax / Registration
    zatca_company_name = fields.Char(
        string="ZATCA Company Name",
        help="Legal company name used for ZATCA e-invoicing. Falls back to Company Name if empty.",
    )
    zatca_vat = fields.Char(
        string="ZATCA VAT Number",
        help="15-digit VAT number used for ZATCA e-invoicing. Falls back to Company VAT if empty.",
    )
    zatca_identification_scheme = fields.Selection(
        selection=ZATCA_IDENTIFICATION_SCHEMES,
        string="ZATCA Identification Scheme",
        help="Additional Identification Scheme for ZATCA Seller. Falls back to Company Identification Scheme if empty.",
    )
    zatca_identification_number = fields.Char(
        string="ZATCA Identification Number",
        help="Additional Identification Number (e.g. CR Number) for ZATCA Seller. Falls back to Company Identification Number if empty.",
    )
    zatca_industry_id = fields.Many2one(
        comodel_name='res.partner.industry',
        string="ZATCA Industry",
        help="Industry used in the ZATCA CSR. Falls back to Company Partner Industry if empty.",
    )

    # Address
    zatca_street = fields.Char(string="ZATCA Street")
    zatca_street2 = fields.Char(string="ZATCA District")
    zatca_building_number = fields.Char(string="ZATCA Building Number")
    zatca_plot_identification = fields.Char(string="ZATCA Plot Identification")
    zatca_city = fields.Char(string="ZATCA City")
    zatca_state_id = fields.Many2one(
        comodel_name='res.country.state',
        string="ZATCA State",
        domain="[('country_id', '=?', zatca_country_id)]",
    )
    zatca_zip = fields.Char(string="ZATCA ZIP")
    zatca_country_id = fields.Many2one(
        comodel_name='res.country',
        string="ZATCA Country",
    )

    # Contact
    zatca_phone = fields.Char(string="ZATCA Phone")
    zatca_email = fields.Char(string="ZATCA Email")

    # ====== Effective ZATCA Value Helpers (with fallback to standard company fields) ======

    def _get_zatca_company_name(self):
        self.ensure_one()
        return self.zatca_company_name or self.name

    def _get_zatca_vat(self):
        self.ensure_one()
        return self.zatca_vat or self.vat

    def _get_zatca_identification_scheme(self):
        self.ensure_one()
        return self.zatca_identification_scheme or self.partner_id.commercial_partner_id.l10n_sa_edi_additional_identification_scheme

    def _get_zatca_identification_number(self):
        self.ensure_one()
        return self.zatca_identification_number or self.partner_id.commercial_partner_id.l10n_sa_edi_additional_identification_number

    def _get_zatca_industry_name(self):
        self.ensure_one()
        return self.zatca_industry_id.name or self.partner_id.industry_id.name or _("Other")

    def _get_zatca_street(self):
        self.ensure_one()
        return self.zatca_street or self.street

    def _get_zatca_street2(self):
        self.ensure_one()
        return self.zatca_street2 or self.street2

    def _get_zatca_building_number(self):
        self.ensure_one()
        return self.zatca_building_number or self.l10n_sa_edi_building_number

    def _get_zatca_plot_identification(self):
        self.ensure_one()
        return self.zatca_plot_identification or self.l10n_sa_edi_plot_identification

    def _get_zatca_city(self):
        self.ensure_one()
        return self.zatca_city or self.city

    def _get_zatca_state_id(self):
        self.ensure_one()
        return self.zatca_state_id or self.state_id

    def _get_zatca_zip(self):
        self.ensure_one()
        return self.zatca_zip or self.zip

    def _get_zatca_country_id(self):
        self.ensure_one()
        return self.zatca_country_id or self.country_id

    def _get_zatca_phone(self):
        self.ensure_one()
        return self.zatca_phone or self.phone

    def _get_zatca_email(self):
        self.ensure_one()
        return self.zatca_email or self.email

    def _get_zatca_field_value(self, field_name):
        """Map standard company field names used by l10n_sa_edi to effective ZATCA values."""
        self.ensure_one()
        mapping = {
            'name': self._get_zatca_company_name,
            'vat': self._get_zatca_vat,
            'street': self._get_zatca_street,
            'street2': self._get_zatca_street2,
            'city': self._get_zatca_city,
            'state_id': self._get_zatca_state_id,
            'zip': self._get_zatca_zip,
            'country_id': self._get_zatca_country_id,
            'phone': self._get_zatca_phone,
            'email': self._get_zatca_email,
        }
        if field_name in mapping:
            return mapping[field_name]()
        return self[field_name]

    def _l10n_sa_check_organization_unit(self):
        self.ensure_one()
        vat = self._get_zatca_vat()
        if not vat:
            return False
        return len(vat) == 15 and bool(re.match(r'^3\d{13}3$', vat))

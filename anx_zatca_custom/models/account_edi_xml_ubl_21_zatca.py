import re

from odoo import fields, models


class AccountEdiXmlUbl_21Zatca(models.AbstractModel):
    _inherit = 'account.edi.xml.ubl_21.zatca'

    def _export_invoice_filename(self, invoice):
        zatca_vat = invoice.company_id.zatca_vat
        if not zatca_vat:
            return super()._export_invoice_filename(invoice)
        invoice_number = re.sub(r'[^a-zA-Z0-9 -]+', '-', invoice.name)
        invoice_date = fields.Datetime.context_timestamp(
            self.with_context(tz='Asia/Riyadh'), invoice.l10n_sa_confirmation_datetime
        )
        file_name = f"{zatca_vat}_{invoice_date.strftime('%Y%m%dT%H%M%S')}_{invoice_number}"
        file_format = self.env.context.get('l10n_sa_file_format', 'xml')
        if file_format:
            file_name = f'{file_name}.{file_format}'
        return file_name

    def _add_invoice_header_nodes(self, document_node, vals):
        super()._add_invoice_header_nodes(document_node, vals)
        invoice = vals['invoice']
        company_country = invoice.company_id._get_zatca_country_id()
        if invoice.company_id.zatca_country_id and document_node.get('cbc:InvoiceTypeCode'):
            is_simplified = invoice._l10n_sa_is_simplified()
            is_export = invoice.commercial_partner_id.country_id != company_country and not is_simplified
            document_node['cbc:InvoiceTypeCode']['name'] = '0%s00%s00' % (
                '2' if is_simplified else '1',
                '1' if is_export else '0',
            )

    def _is_zatca_sa_supplier(self, supplier):
        if supplier.country_id.code == 'SA':
            return True
        company = self.env['res.company'].sudo().search([('partner_id', '=', supplier.id)], limit=1)
        return bool(company and company._get_zatca_country_id().code == 'SA')

    def _get_tax_category_code(self, customer, supplier, tax):
        if supplier.country_id.code != 'SA' and self._is_zatca_sa_supplier(supplier):
            from odoo.addons.l10n_sa_edi.models.account_edi_xml_ubl_21_zatca import (
                TAX_EXEMPTION_CODES,
                TAX_ZERO_RATE_CODES,
            )
            if tax and tax.amount != 0:
                return 'S'
            elif tax and tax.l10n_sa_exemption_reason_code in TAX_EXEMPTION_CODES:
                return 'E'
            elif tax and tax.l10n_sa_exemption_reason_code in TAX_ZERO_RATE_CODES:
                return 'Z'
            else:
                return 'O'
        return super()._get_tax_category_code(customer, supplier, tax)

    def _get_tax_exemption_reason(self, customer, supplier, tax):
        if supplier.country_id.code != 'SA' and self._is_zatca_sa_supplier(supplier):
            if tax and tax.amount == 0:
                exemption_reason_by_code = dict(
                    tax._fields["l10n_sa_exemption_reason_code"]._description_selection(self.env)
                )
                code = tax.l10n_sa_exemption_reason_code
                return {
                    'tax_exemption_reason_code': code or "VATEX-SA-OOS",
                    'tax_exemption_reason': (
                        exemption_reason_by_code[code].split(code)[1].lstrip()
                        if code else "Not subject to VAT"
                    ),
                }
            return {
                'tax_exemption_reason_code': None,
                'tax_exemption_reason': None,
            }
        return super()._get_tax_exemption_reason(customer, supplier, tax)

    def _get_zatca_supplier_address_node(self, company):
        country = company._get_zatca_country_id()
        state = company._get_zatca_state_id()
        return {
            'cbc:StreetName': {'_text': company._get_zatca_street()},
            'cbc:BuildingNumber': {'_text': company._get_zatca_building_number()},
            'cbc:PlotIdentification': {'_text': company._get_zatca_plot_identification()},
            'cbc:CitySubdivisionName': {'_text': company._get_zatca_street2()},
            'cbc:CityName': {'_text': company._get_zatca_city()},
            'cbc:PostalZone': {'_text': company._get_zatca_zip()},
            'cbc:CountrySubentity': {'_text': state.name},
            'cbc:CountrySubentityCode': {'_text': state.code},
            'cac:AddressLine': None,
            'cac:Country': {
                'cbc:IdentificationCode': {'_text': country.code},
                'cbc:Name': {'_text': country.name},
            },
        }

    def _get_zatca_supplier_identification_number(self, company):
        identification_number = company._get_zatca_identification_number()
        scheme = company._get_zatca_identification_scheme()
        vat = re.sub(r'[^a-zA-Z0-9]', '', company._get_zatca_vat() or "")
        country_code = company._get_zatca_country_id().code
        if country_code != "SA" and vat:
            identification_number = vat
        elif scheme == 'TIN':
            identification_number = vat[:10]
        return identification_number, scheme

    def _get_party_node(self, vals):
        party_node = super()._get_party_node(vals)
        if vals.get('role') != 'supplier':
            return party_node

        invoice = vals.get('invoice')
        company = vals.get('company') or (invoice.company_id if invoice else self.env['res.company'])
        if not company:
            return party_node

        zatca_name = company._get_zatca_company_name()
        zatca_vat = company._get_zatca_vat()
        zatca_country = company._get_zatca_country_id()
        address_node = self._get_zatca_supplier_address_node(company)

        # Party Identification (CRN / TIN / OTH / etc.)
        identification_number, scheme = self._get_zatca_supplier_identification_number(company)
        if identification_number:
            party_node['cac:PartyIdentification'] = {
                'cbc:ID': {
                    '_text': identification_number,
                    'schemeID': scheme,
                }
            }

        # Party Name
        if party_node.get('cac:PartyName'):
            party_node['cac:PartyName']['cbc:Name'] = {'_text': zatca_name}

        # Postal Address
        party_node['cac:PostalAddress'] = address_node

        # Party Tax Scheme
        if zatca_vat and zatca_vat != '/':
            party_node['cac:PartyTaxScheme'] = {
                'cbc:RegistrationName': {'_text': zatca_name},
                'cbc:CompanyID': {'_text': zatca_vat},
                'cac:RegistrationAddress': address_node,
                'cac:TaxScheme': {
                    'cbc:ID': {'_text': 'VAT'},
                },
            }

        # Party Legal Entity
        party_node['cac:PartyLegalEntity'] = {
            'cbc:RegistrationName': {'_text': zatca_name},
            'cbc:CompanyID': {'_text': zatca_vat} if zatca_country.code == 'SA' else None,
            'cac:RegistrationAddress': address_node,
        }

        # Contact
        phone = company._get_zatca_phone()
        email = company._get_zatca_email()
        if party_node.get('cac:Contact'):
            party_node['cac:Contact']['cbc:Name'] = {'_text': zatca_name}
            party_node['cac:Contact']['cbc:Telephone'] = {
                '_text': re.sub(r"[^+\d]", '', phone) if phone else None
            }
            party_node['cac:Contact']['cbc:ElectronicMail'] = {'_text': email}

        return party_node

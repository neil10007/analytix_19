# -*- coding: utf-8 -*-
{
    'name': "Lanke VAT Invoice",
    'summary': "ZATCA-compliant bilingual Lanke VAT Invoice PDF report",
    'description': """
Custom ZATCA-compliant bilingual (Arabic / English) VAT Invoice format for Lanke,
appearing above the standard Invoice PDF option in the Invoice Print menu.
    """,
    'author': "Lanke",
    'category': 'Accounting/Localizations',
    'version': '19.0.1.0.0',
    'depends': ['account', 'l10n_sa', 'advanced_vat_invoice'],
    'data': [
        'views/account_move_views.xml',
        'report/lanke_vat_invoice_report.xml',
        'report/lanke_vat_invoice_template.xml',
    ],
    'installable': True,
    'application': False,
    'license': 'LGPL-3',
}

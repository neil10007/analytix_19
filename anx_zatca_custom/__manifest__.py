{
    'name': "ANX ZATCA Custom",
    'summary': "Configure a dedicated ZATCA Company Name per company for ZATCA EDI integration",
    'description': """
Allows configuring a separate ZATCA Company Name on each company (in a dedicated ZATCA tab after Branches)
so multiple Odoo companies sharing the same legal entity / VAT / CR can integrate with ZATCA Phase 2 EDI
without colliding on Odoo's unique company name constraint.
    """,
    'author': "ANX",
    'category': 'Accounting/Localizations/EDI',
    'version': '19.0.1.0.0',
    'license': 'LGPL-3',
    'depends': ['base', 'l10n_sa_edi'],
    'data': [
        'views/res_company_views.xml',
    ],
    'installable': True,
    'application': False,
}

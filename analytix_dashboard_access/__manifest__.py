# -*- coding: utf-8 -*-
{
    'name': 'Analytix Dashboard Access',
    'version': '19.0.1.0.0',
    'category': 'Accounting/Accounting',
    'summary': 'Restrict Finance Dashboard menu visibility by user access rights',
    'description': """
        Adds a dedicated Dashboard access section right after the Accounting section
        in User Access Rights. Only users granted Dashboard access can see the
        Dashboard menu; all other users will not see it.
    """,
    'author': 'Analytix 360',
    'depends': ['base', 'account', 'analytix_finance_dashboard'],
    'data': [
        'security/dashboard_security.xml',
        'views/menu_views.xml',
    ],
    'post_init_hook': 'post_init_hook',
    'installable': True,
    'application': False,
    'auto_install': False,
    'license': 'LGPL-3',
}

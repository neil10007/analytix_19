# -*- coding: utf-8 -*-
{
    'name': 'Analytix Purchase Slips Custom',
    'version': '19.0.1.0.0',
    'category': 'Inventory/Purchase',
    'summary': 'Standardized Goods Receipt Note, Purchase Return Slip, and Delivery Note with complete Vendor & VAT details',
    'description': """
Analytix Purchase Slips Customizations for Odoo 19
==================================================
- Complete Vendor Details: Displays full vendor address (street, street2, city, state, zip,
  country), phone, email, VAT Number, and CR/Company Registry on Goods Receipt Notes and
  Purchase Return Slips (falling back cleanly to commercial partner fields).
- Return Slip Support: Properly detects Purchase Returns (outgoing transfers to supplier
  locations or returns of incoming receipts) and Customer Returns, displaying Vendor and
  Warehouse addresses, appropriate slip titles, and return column labels.
- Standardized Slip Layout: Adds structured document metadata, styled product tables with
  quantity totals, remarks/notes section, and a standardized signature sign-off block while
  preserving full compatibility with lots/serial numbers, packages, and backorders.
    """,
    'author': 'Analytix',
    'depends': ['stock', 'purchase_stock'],
    'data': [
        'report/report_deliveryslip.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
    'license': 'LGPL-3',
}

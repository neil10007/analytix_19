# -*- coding: utf-8 -*-
{
    'name': 'Analytix Log History Delete (Super Admin Only)',
    'version': '19.0.1.0.0',
    'category': 'Technical',
    'summary': 'Allow only Super Admin to permanently delete chatter log history across all Odoo models',
    'description': """
Analytix Log History Delete
===========================
Enables ONLY Super Administrators to permanently delete chatter log history
(tracking logs, log notes, emails, notifications) for every model in Odoo:

- **Per-Message Permanent Delete**: Delete any individual chatter log or tracking
  entry directly from any record's chatter.
- **Clear Record Log History**: One-click button in the chatter topbar to clear
  all log history for the current record.
- **Bulk Log History Delete Wizard**: Available under Settings -> Technical ->
  Delete Log History to delete log history across all models or selected models
  with date, message type, and author filters, using memory-efficient batching.
- **Strict Super Admin Security**: Enforced at both UI and backend ORM levels;
  non-super-admin users cannot see the actions or invoke the deletion methods.
    """,
    'author': 'Analytix 360',
    'depends': ['base', 'mail'],
    'data': [
        'security/log_history_security.xml',
        'security/ir.model.access.csv',
        'wizard/log_history_delete_wizard_views.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'analytix_loghistory_delete/static/src/core/common/store_service_patch.js',
            'analytix_loghistory_delete/static/src/core/common/message_actions_patch.js',
            'analytix_loghistory_delete/static/src/chatter/web/chatter_patch.js',
            'analytix_loghistory_delete/static/src/chatter/web/chatter.xml',
        ],
    },
    'installable': True,
    'application': False,
    'auto_install': False,
    'license': 'LGPL-3',
}

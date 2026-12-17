# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)

DASHBOARD_MENU_XML_IDS = (
    'analytix_finance_dashboard.menu_analytix_finance_dashboard',
    'analytix_finance_dashboard.menu_analytix_finance_dashboard_section',
    'analytix_finance_dashboard.menu_analytix_finance_dashboard_accounting',
)


def _sync_dashboard_menu_groups(env):
    """Ensure Dashboard menus are strictly restricted to the Dashboard Access group."""
    access_group = env.ref(
        'analytix_dashboard_access.group_analytix_dashboard_access',
        raise_if_not_found=False,
    )
    if not access_group:
        return

    for xml_id in DASHBOARD_MENU_XML_IDS:
        menu = env.ref(xml_id, raise_if_not_found=False)
        if menu:
            menu.sudo().write({'group_ids': [(6, 0, [access_group.id])]})
    _logger.info("Analytix Dashboard Access: restricted %d dashboard menu(s) to %s.", len(DASHBOARD_MENU_XML_IDS), access_group.name)


def _sync_user_home_actions(env):
    """Clear the Dashboard home action for internal users without Dashboard access."""
    env['res.users'].sudo()._sync_all_dashboard_home_actions()


def post_init_hook(env):
    """Apply Dashboard menu restrictions and home action cleanup on install."""
    _sync_dashboard_menu_groups(env)
    _sync_user_home_actions(env)


def post_migrate_hook(env):
    """Re-apply Dashboard menu restrictions and home action cleanup on upgrade."""
    _sync_dashboard_menu_groups(env)
    _sync_user_home_actions(env)

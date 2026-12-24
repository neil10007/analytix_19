# -*- coding: utf-8 -*-
import logging

from odoo import _, api, models
from odoo.exceptions import AccessError, ValidationError

_logger = logging.getLogger(__name__)

SUPER_ADMIN_GROUP = 'analytix_loghistory_delete.group_log_history_super_admin'
DEFAULT_DELETE_BATCH_SIZE = 1000


class MailMessage(models.Model):
    _inherit = 'mail.message'

    @api.model
    def _is_log_history_super_admin(self):
        """Return True if the current user is Superuser or in the Log History Super Admin group."""
        return bool(
            self.env.is_superuser()
            or self.env.user.has_group(SUPER_ADMIN_GROUP)
        )

    @api.model
    def _check_log_history_super_admin(self):
        """Strictly enforce Super Admin access before any log history deletion."""
        if not self._is_log_history_super_admin():
            raise AccessError(
                _("Only Super Administrators are allowed to delete log history.")
            )

    @api.model
    def _delete_messages_in_batches(self, domain, batch_size=DEFAULT_DELETE_BATCH_SIZE):
        """Delete mail.message records matching domain in memory-safe batches.

        Cascades mail.tracking.value, mail.notification, reactions, and direct
        message attachments through mail.message.unlink().
        """
        self._check_log_history_super_admin()
        batch_size = max(1, int(batch_size or DEFAULT_DELETE_BATCH_SIZE))
        Message = self.env['mail.message'].sudo().with_context(mail_notrack=True)

        total_deleted = 0
        while True:
            batch = Message.search(domain, limit=batch_size, order='id asc')
            if not batch:
                break
            batch_count = len(batch)
            batch.unlink()
            total_deleted += batch_count

        if total_deleted:
            _logger.info(
                "Super Admin %s (uid=%s) permanently deleted %d log history message(s) matching %s",
                self.env.user.login,
                self.env.uid,
                total_deleted,
                domain,
            )
        return total_deleted

    def action_super_admin_delete_messages(self):
        """Permanently delete specific mail.message records (tracking, notes, emails, etc.)."""
        self._check_log_history_super_admin()
        messages = self.sudo().with_context(mail_notrack=True).exists()
        if not messages:
            return {'deleted_count': 0, 'deleted_ids': []}

        deleted_ids = messages.ids
        messages.unlink()
        _logger.info(
            "Super Admin %s (uid=%s) permanently deleted %d log message(s): %s",
            self.env.user.login,
            self.env.uid,
            len(deleted_ids),
            deleted_ids,
        )
        return {
            'deleted_count': len(deleted_ids),
            'deleted_ids': deleted_ids,
        }

    @api.model
    def action_super_admin_clear_record_logs(self, res_model, res_id, message_types=None):
        """Permanently delete all chatter log history for a single record of any model."""
        self._check_log_history_super_admin()
        if not res_model or not res_id:
            raise ValidationError(_("A valid model and record ID are required to clear log history."))
        if res_model not in self.env:
            raise ValidationError(_("Model '%s' does not exist.", res_model))

        domain = [
            ('model', '=', res_model),
            ('res_id', '=', int(res_id)),
        ]
        if message_types:
            domain.append(('message_type', 'in', list(message_types)))

        deleted_count = self._delete_messages_in_batches(domain)
        return {
            'deleted_count': deleted_count,
            'res_model': res_model,
            'res_id': int(res_id),
        }

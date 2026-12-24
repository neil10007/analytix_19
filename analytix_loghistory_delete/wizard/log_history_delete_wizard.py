# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class LogHistoryDeleteWizard(models.TransientModel):
    _name = 'log.history.delete.wizard'
    _description = 'Super Admin Bulk Log History Delete Wizard'

    scope = fields.Selection(
        selection=[
            ('selected_models', 'Selected Models'),
            ('all_models', 'All Models in Odoo'),
        ],
        string='Scope',
        default='selected_models',
        required=True,
    )
    model_ids = fields.Many2many(
        comodel_name='ir.model',
        string='Models',
        domain="[('transient', '=', False)]",
        help="Select one or more Odoo models whose chatter log history will be permanently deleted.",
    )
    message_type_filter = fields.Selection(
        selection=[
            ('all', 'All Log History (Tracking, Notes, Emails, Notifications)'),
            ('tracking_only', 'Field Tracking Logs Only'),
            ('notification', 'System & Tracking Notifications'),
            ('comment', 'Log Notes & Comments'),
            ('email', 'Emails Only'),
        ],
        string='Log Type',
        default='all',
        required=True,
    )
    date_from = fields.Datetime(
        string='From Date',
        help="Optional lower bound on message creation date.",
    )
    date_to = fields.Datetime(
        string='To Date',
        help="Optional upper bound on message creation date.",
    )
    author_id = fields.Many2one(
        comodel_name='res.partner',
        string='Author',
        help="Optionally restrict deletion to log entries created by a specific author.",
    )
    record_ids_text = fields.Char(
        string='Specific Record IDs',
        help="Optional comma-separated record IDs (e.g. 12, 45, 78). Applies when a single model is selected.",
    )
    batch_size = fields.Integer(
        string='Batch Size',
        default=1000,
        required=True,
        help="Number of messages deleted per batch for memory efficiency (100 - 10000).",
    )
    matching_message_count = fields.Integer(
        string='Matching Log Entries',
        compute='_compute_matching_message_count',
    )

    @api.constrains('batch_size')
    def _check_batch_size(self):
        for rec in self:
            if rec.batch_size < 100 or rec.batch_size > 10000:
                raise ValidationError(_("Batch size must be between 100 and 10,000."))

    @api.constrains('date_from', 'date_to')
    def _check_date_range(self):
        for rec in self:
            if rec.date_from and rec.date_to and rec.date_from > rec.date_to:
                raise ValidationError(_("'From Date' must be earlier than or equal to 'To Date'."))

    def _parse_record_ids(self):
        self.ensure_one()
        if not self.record_ids_text:
            return []
        raw_parts = [p.strip() for p in self.record_ids_text.split(',') if p.strip()]
        parsed = []
        for part in raw_parts:
            if not part.isdigit():
                raise ValidationError(
                    _("Invalid record ID '%s'. Please enter comma-separated integer IDs.", part)
                )
            parsed.append(int(part))
        return parsed

    def _build_message_domain(self):
        self.ensure_one()
        domain = [('model', '!=', False), ('res_id', '!=', False)]

        if self.scope == 'selected_models':
            if not self.model_ids:
                return None
            model_names = self.model_ids.mapped('model')
            domain.append(('model', 'in', model_names))
            if len(model_names) == 1 and self.record_ids_text:
                res_ids = self._parse_record_ids()
                if res_ids:
                    domain.append(('res_id', 'in', res_ids))
        else:
            # Exclude discuss.channel chat messages when clearing model log history across all models
            domain.append(('model', '!=', 'discuss.channel'))

        if self.message_type_filter == 'tracking_only':
            domain.append(('tracking_value_ids', '!=', False))
        elif self.message_type_filter == 'notification':
            domain.append(('message_type', '=', 'notification'))
        elif self.message_type_filter == 'comment':
            domain.append(('message_type', '=', 'comment'))
        elif self.message_type_filter == 'email':
            domain.append(('message_type', 'in', ['email', 'email_outgoing']))

        if self.date_from:
            domain.append(('date', '>=', self.date_from))
        if self.date_to:
            domain.append(('date', '<=', self.date_to))
        if self.author_id:
            domain.append(('author_id', '=', self.author_id.id))

        return domain

    @api.depends(
        'scope',
        'model_ids',
        'message_type_filter',
        'date_from',
        'date_to',
        'author_id',
        'record_ids_text',
    )
    def _compute_matching_message_count(self):
        Message = self.env['mail.message'].sudo()
        for wizard in self:
            if not Message._is_log_history_super_admin():
                wizard.matching_message_count = 0
                continue
            try:
                domain = wizard._build_message_domain()
            except ValidationError:
                wizard.matching_message_count = 0
                continue
            wizard.matching_message_count = Message.search_count(domain) if domain is not None else 0

    def action_delete_log_history(self):
        """Execute batched permanent deletion of matching chatter log history."""
        self.ensure_one()
        Message = self.env['mail.message']
        Message._check_log_history_super_admin()

        if self.scope == 'selected_models' and not self.model_ids:
            raise UserError(_("Please select at least one model or choose 'All Models in Odoo'."))

        domain = self._build_message_domain()
        deleted_count = Message._delete_messages_in_batches(domain, batch_size=self.batch_size)

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Log History Deleted'),
                'message': _(
                    '%d log history entry/entries were permanently deleted.',
                    deleted_count,
                ),
                'type': 'success' if deleted_count else 'warning',
                'sticky': False,
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }

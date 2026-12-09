# -*- coding: utf-8 -*-
from odoo import _, models
from odoo.exceptions import UserError

from .qb_connection import QBO_HISTORY


class AccountMove(models.Model):
    _inherit = 'account.move'

    def _post(self, soft=True):
        """Cola 1115: a document of the QuickBooks history is cancelled and never posts (reset to draft, it is refused
        here). Its amounts are already in the opening entry (the Trial Balance at the cut-off): posting it would count
        them twice."""
        history = self.ids and self.env['migration.record.link'].sudo().search([
            ('res_model', '=', 'account.move'), ('res_id', 'in', self.ids),
            ('object_type', 'in', [key for key in QBO_HISTORY if key != 'attachable'])], limit=1)
        if history:
            raise UserError(_('%(document)s is history of QuickBooks, kept for reference: its amounts are already in '
                              'the QuickBooks opening entry, so it is never posted (it would count them twice).',
                              document=self.browse(history.res_id).ref or self.browse(history.res_id).display_name))
        return super()._post(soft=soft)

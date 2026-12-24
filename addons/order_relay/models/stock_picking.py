from odoo import models


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def _action_done(self):
        result = super()._action_done()
        self.env["relay.order"]._transfers_changed(self.sale_id)
        return result

    def action_cancel(self):
        result = super().action_cancel()
        self.env["relay.order"]._transfers_changed(self.sale_id)
        return result

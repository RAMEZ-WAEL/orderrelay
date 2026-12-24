from odoo import api, fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # Computed on purpose: a stored link on the sale could be forged by anyone who may edit sales.
    relay_order_id = fields.Many2one(
        "relay.order", compute="_compute_relay_order_id", search="_search_relay_order_id",
        string="Store order", groups="order_relay.group_viewer")

    def _compute_relay_order_id(self):
        links = {order.sale_order_id.id: order for order in self.env["relay.order"].search([
            ("sale_order_id", "in", self.ids)])}
        for sale in self:
            sale.relay_order_id = links.get(sale._origin.id, False)

    @api.model
    def _search_relay_order_id(self, operator, value):
        if operator not in ("in", "not in"):
            return NotImplemented
        linked = self.env["relay.order"].search([("sale_order_id", "!=", False)])
        ids = {item for item in value if item}
        matches = linked.filtered(lambda order: order.id in ids).sale_order_id.ids
        if False in value:
            unlinked = [("id", "not in", linked.sale_order_id.ids)]
            domain = ["|", ("id", "in", matches), *unlinked]
        else:
            domain = [("id", "in", matches)]
        return domain if operator == "in" else ["!", *domain]

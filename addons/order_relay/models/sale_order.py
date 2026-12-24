from odoo import api, fields, models
from odoo.fields import Domain


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # Every import looks for an unlinked sale with the order's reference; Odoo has no index for that.
    client_order_ref = fields.Char(index="btree_not_null")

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
        """Answered by one subquery, so filtering sales does not load every link."""
        if operator not in ("in", "not in"):
            return NotImplemented
        orders = self.env["relay.order"]
        domain = Domain("id", "in", orders._search(
            [("id", "in", [item for item in value if item]), ("sale_order_id", "!=", False)]).subselect("sale_order_id"))
        if False in value:
            domain |= Domain("id", "not in", orders._search([("sale_order_id", "!=", False)]).subselect("sale_order_id"))
        return domain if operator == "in" else ~domain

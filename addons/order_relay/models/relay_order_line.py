from odoo import fields, models


class RelayOrderLine(models.Model):
    """What the store asked for, as last read. Kept beside the sale so both can be compared."""

    _name = "relay.order.line"
    _description = "Store order line"
    _check_company_auto = True
    _order = "id"

    order_id = fields.Many2one("relay.order", required=True, index=True, ondelete="cascade", readonly=True)
    store_id = fields.Many2one(related="order_id.store_id", store=True, index=True)
    company_id = fields.Many2one(related="order_id.company_id", store=True, index=True)
    currency_id = fields.Many2one(related="order_id.currency_id")
    external_line_id = fields.Char(required=True, readonly=True)
    external_product_id = fields.Char(readonly=True)
    external_variation_id = fields.Char(readonly=True)
    sku = fields.Char(string="Store SKU", readonly=True)
    name = fields.Char(string="Store product", readonly=True)
    quantity = fields.Float(digits="Product Unit", readonly=True)
    total = fields.Monetary(readonly=True)
    product_id = fields.Many2one("product.product", string="Odoo product", readonly=True, ondelete="restrict")

    _identity = models.Constraint("UNIQUE(order_id, external_line_id)", "Duplicate store line.")

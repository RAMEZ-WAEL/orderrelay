from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError


class RelayMappingMixin(models.AbstractModel):
    _name = "relay.mapping.mixin"
    _description = "Store identity mapping"

    store_id = fields.Many2one("relay.store", required=True, index=True, ondelete="restrict")
    company_id = fields.Many2one(related="store_id.company_id", store=True, index=True)

    _identity_fields = ()

    def write(self, vals):
        if {"store_id", *self._identity_fields} & vals.keys():
            raise UserError(self.env._("A mapping keeps its store and store ID. Create another one instead."))
        return super().write(vals)

    @api.model
    def _check_external(self, *values):
        for value in values:
            if not (value and value.isascii() and value.isdigit()) or (value != "0" and value[0] == "0"):
                raise ValidationError(self.env._("Store IDs are plain numbers, exactly as the store shows them."))


class RelayProductMap(models.Model):
    _name = "relay.product.map"
    _inherit = ["relay.mapping.mixin"]
    _description = "Store product mapping"
    _check_company_auto = True
    _rec_name = "external_sku"

    external_product_id = fields.Char(required=True, string="Store product ID")
    external_variation_id = fields.Char(required=True, default="0", string="Store variation ID")
    external_sku = fields.Char(string="Store SKU", help="For people only. Matching always uses the IDs.")
    product_id = fields.Many2one(
        "product.product", required=True, check_company=True, ondelete="restrict", string="Odoo product",
        domain="[('is_storable', '=', True)]")

    _identity_fields = ("external_product_id", "external_variation_id")
    _identity = models.Constraint(
        "UNIQUE(store_id, external_product_id, external_variation_id)",
        "This store product is already mapped.")

    @api.constrains("external_product_id", "external_variation_id")
    def _check_identity(self):
        for mapping in self:
            self._check_external(mapping.external_product_id, mapping.external_variation_id)

    @api.constrains("product_id")
    def _check_product(self):
        for mapping in self:
            if not mapping.product_id.is_storable:
                raise ValidationError(self.env._("Only products with tracked stock can be fulfilled."))

    @api.model
    def _resolve(self, store, lines):
        """{(product id, variation id): product} for snapshot lines, in a single query."""
        mappings = self.search([
            ("store_id", "=", store.id),
            ("external_product_id", "in", [line.product_id for line in lines]),
        ])
        return {(m.external_product_id, m.external_variation_id): m.product_id for m in mappings}


class RelayCustomerMap(models.Model):
    _name = "relay.customer.map"
    _inherit = ["relay.mapping.mixin"]
    _description = "Store customer mapping"
    _check_company_auto = True
    _rec_name = "external_customer_id"

    external_customer_id = fields.Char(
        required=True, string="Store customer ID", help="Use 0 to choose one contact for all guest orders.")
    partner_id = fields.Many2one(
        "res.partner", required=True, check_company=True, ondelete="restrict", string="Odoo customer")

    _identity_fields = ("external_customer_id",)
    _identity = models.Constraint(
        "UNIQUE(store_id, external_customer_id)", "This store customer is already mapped.")

    @api.constrains("external_customer_id")
    def _check_identity(self):
        for mapping in self:
            self._check_external(mapping.external_customer_id)

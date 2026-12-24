import re
import secrets

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.orm.models import NO_ACCESS

from ..services.woo_client import WooClient

GROUP_VIEWER = "order_relay.group_viewer"
GROUP_OPERATOR = "order_relay.group_operator"
GROUP_SUPERVISOR = "order_relay.group_supervisor"
GROUP_INTEGRATION = "order_relay.group_integration"
IDENTITY_FIELDS = {"company_id", "code"}


class RelayStore(models.Model):
    """One WooCommerce shop connected to one Odoo company and one warehouse."""

    _name = "relay.store"
    _description = "Connected store"
    _check_company_auto = True
    _order = "name, id"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    code = fields.Char(
        required=True, help="Short, permanent prefix used in the customer reference of imported orders.")
    company_id = fields.Many2one(
        "res.company", required=True, index=True, default=lambda self: self.env.company, ondelete="restrict")
    warehouse_id = fields.Many2one("stock.warehouse", required=True, check_company=True, ondelete="restrict")
    pricelist_id = fields.Many2one(
        "product.pricelist", check_company=True, ondelete="restrict",
        help="Only needed when the store sells in a currency other than the company's.")
    currency_id = fields.Many2one("res.currency", required=True, default=lambda self: self.env.company.currency_id)
    integration_user_id = fields.Many2one(
        "res.users", required=True, ondelete="restrict",
        help="Every automatic action runs with this user's access rights, never as an administrator.")
    shortfall_policy = fields.Selection(
        [("hold", "Hold for review"), ("backorder", "Import and wait for stock")],
        required=True, default="hold", string="When stock is short")

    base_url = fields.Char(required=True, string="API address", help="https:// address used by the Odoo server.")
    admin_url = fields.Char(string="Store admin address", help="Address your browser uses to open store orders.")
    ca_bundle = fields.Char(
        string="CA bundle path", groups="base.group_system",
        help="Server path of a private certificate authority. Leave empty for public certificates.")
    intake_key = fields.Char(
        required=True, copy=False, readonly=True, groups="base.group_system",
        default=lambda self: secrets.token_hex(16))
    webhook_path = fields.Char(compute="_compute_webhook_path", groups="base.group_system")

    # Secrets can be set but never read back: NO_ACCESS hides them from every user, administrators included.
    webhook_secret = fields.Char(groups=NO_ACCESS, copy=False)
    api_key = fields.Char(groups=NO_ACCESS, copy=False)
    api_secret = fields.Char(groups=NO_ACCESS, copy=False)
    new_webhook_secret = fields.Char(
        compute="_compute_blank", inverse="_inverse_secrets", groups="base.group_system", string="Webhook secret")
    new_api_key = fields.Char(
        compute="_compute_blank", inverse="_inverse_secrets", groups="base.group_system", string="Consumer key")
    new_api_secret = fields.Char(
        compute="_compute_blank", inverse="_inverse_secrets", groups="base.group_system", string="Consumer secret")
    has_credentials = fields.Boolean(compute="_compute_has_credentials", compute_sudo=True)

    max_attempts = fields.Integer(default=6, required=True)
    retry_base_seconds = fields.Integer(default=15, required=True)
    scan_interval_minutes = fields.Integer(default=30, required=True, string="Check every (minutes)")
    scan_overlap_minutes = fields.Integer(default=10, required=True, string="Overlap (minutes)")
    scan_page_size = fields.Integer(default=50, required=True, string="Orders per page")
    scan_lookback_days = fields.Integer(default=7, required=True, string="First check looks back (days)")

    product_map_ids = fields.One2many("relay.product.map", "store_id")
    customer_map_ids = fields.One2many("relay.customer.map", "store_id")
    order_ids = fields.One2many("relay.order", "store_id")
    scan_ids = fields.One2many("relay.scan", "store_id")

    _intake_key_unique = models.Constraint("UNIQUE(intake_key)", "This intake key is already in use.")
    _code_unique = models.Constraint("UNIQUE(company_id, code)", "Store codes must be unique in a company.")
    _limits = models.Constraint(
        "CHECK(max_attempts BETWEEN 1 AND 20 AND retry_base_seconds BETWEEN 1 AND 900 "
        "AND scan_interval_minutes >= 5 AND scan_overlap_minutes BETWEEN 1 AND 1440 "
        "AND scan_page_size BETWEEN 1 AND 100 AND scan_lookback_days BETWEEN 1 AND 90)",
        "A retry or check setting is outside its allowed range.")

    # -- Computes and constraints ---------------------------------------------------------------
    @api.depends("intake_key")
    def _compute_webhook_path(self):
        for store in self:
            store.webhook_path = f"/order_relay/webhook/{store.intake_key}"

    def _compute_blank(self):
        self.new_webhook_secret = self.new_api_key = self.new_api_secret = False

    def _inverse_secrets(self):
        for store in self:
            values = {
                target: store[f"new_{target}"].strip()
                for target in ("webhook_secret", "api_key", "api_secret") if store[f"new_{target}"]
            }
            if values:
                store.sudo().write(values)

    @api.depends("webhook_secret", "api_key", "api_secret")
    def _compute_has_credentials(self):
        for store in self:
            store.has_credentials = bool(store.webhook_secret and store.api_key and store.api_secret)

    @api.constrains("code", "base_url", "admin_url")
    def _check_format(self):
        for store in self:
            if not re.fullmatch(r"[A-Z0-9]{2,8}", store.code or ""):
                raise ValidationError(self.env._("The store code must be 2 to 8 capital letters or digits."))
            if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?(/[\w./-]*)?", store.base_url or ""):
                raise ValidationError(self.env._("The API address must be a plain https:// URL."))
            if store.admin_url and not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?(/[\w./-]*)?", store.admin_url):
                raise ValidationError(self.env._("The store admin address must be an http(s) URL."))

    @api.constrains("currency_id", "pricelist_id", "company_id")
    def _check_currency(self):
        for store in self:
            if store.currency_id != (store.pricelist_id or store.company_id).currency_id:
                raise ValidationError(self.env._(
                    "The store currency must be the pricelist's currency, or the company's without a pricelist."))

    @api.constrains("integration_user_id", "company_id")
    def _check_integration_user(self):
        for store in self:
            user = store.integration_user_id
            if not user.has_group(GROUP_INTEGRATION) or store.company_id not in user.company_ids:
                raise ValidationError(self.env._(
                    "The integration user needs the OrderRelay integration role in the store's company."))
            if user._is_superuser() or user.has_group("base.group_system"):
                raise ValidationError(self.env._("The integration user must not be an administrator."))

    @api.model_create_multi
    def create(self, vals_list):
        stores = super().create(vals_list)
        stores._forget_entered_secrets()
        return stores

    def write(self, vals):
        if IDENTITY_FIELDS & vals.keys() and self.sudo().order_ids:
            raise UserError(self.env._("The company and code are part of each order's identity and cannot change."))
        result = super().write(vals)
        self._forget_entered_secrets()
        return result

    def _forget_entered_secrets(self):
        """The web client saves and reads back in one request; without this it would be sent the secret again."""
        self.invalidate_recordset(["new_webhook_secret", "new_api_key", "new_api_secret"])

    # -- Server-side boundary -------------------------------------------------------------------
    def _as_engine(self):
        """This store as seen by its integration user: the only place work changes identity.

        Callers must have authorized the request first. The caller's context is dropped, so nothing an
        RPC client puts there can reach the engine; the real actor is carried along for the audit log.
        """
        self.ensure_one()
        store = self.sudo()
        actor_id = self.env.context.get("relay_actor_id") if self.env.uid == store.integration_user_id.id else self.env.uid
        return self.with_user(store.integration_user_id).with_context({
            "allowed_company_ids": store.company_id.ids,
            "relay_actor_id": actor_id or self.env.uid,
            "lang": "en_US",
            "tz": "UTC",
        })

    def _client(self):
        """REST client for this store. Elevated only to read the credentials nobody may read."""
        self.ensure_one()
        store = self.sudo()
        if not store.has_credentials:
            raise UserError(self.env._("Store %s has no API credentials yet.", store.name))
        return WooClient(store.base_url, store.api_key, store.api_secret, ca_bundle=store.ca_bundle or None)

    # -- Actions --------------------------------------------------------------------------------
    def action_check_now(self):
        """Compare recently modified store orders with Odoo. Never imports anything by itself."""
        self.ensure_one()
        authorize(self, GROUP_OPERATOR)
        scan = self._as_engine().env["relay.scan"]._start(self.id, "manual")
        return {"scan_id": scan.id}


def authorize(records, group):
    """Explicit gate for every public action: record access first, then the role."""
    records.check_access("read")
    if not records.env.user.has_group(group):
        raise AccessError(records.env._("Your OrderRelay role does not allow this action."))

{
    "name": "OrderRelay for WooCommerce",
    "summary": "Import each WooCommerce order exactly once, and repair what notifications missed",
    "version": "19.0.1.1.0",
    "category": "Sales/Sales",
    "author": "Ramez Wael",
    "license": "Other proprietary",
    "depends": ["sale_stock"],
    "data": [
        "security/groups.xml",
        "security/ir.model.access.csv",
        "security/rules.xml",
        "data/ir_cron.xml",
        "views/relay_store_views.xml",
        "views/relay_order_views.xml",
        "views/relay_support_views.xml",
        "views/sale_order_views.xml",
        "views/menus.xml",
    ],
    "assets": {
        "web.assets_backend": ["order_relay/static/src/**/*"],
    },
    "application": True,
}

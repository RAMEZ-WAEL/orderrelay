"""1.0 kept one problem per order, in columns of relay_order. 1.1 keeps a row per problem.

It also drops indexes that slowed imports down; Odoo itself leaves unexpected indexes in place.
"""
from odoo.tools import SQL

UNSELECTIVE = {
    "relay_order": ("store_id", "company_id"),
    "relay_order_line": ("order_id", "store_id", "company_id"),  # UNIQUE(order_id, ...) serves order_id
    "relay_event": ("store_id", "company_id"),
    "relay_log": ("company_id",),
    "relay_preview": ("company_id",),
    "relay_outbound": ("store_id", "company_id"),
}


def migrate(cr, version):
    cr.execute("""
        INSERT INTO relay_issue (order_id, company_id, code, detail, since, create_uid, write_uid, create_date, write_date)
        SELECT id, company_id, issue_code, COALESCE(issue_detail, issue_code),
               COALESCE(issue_since, write_date), write_uid, write_uid, write_date, write_date
          FROM relay_order
         WHERE issue_code IS NOT NULL
            ON CONFLICT (order_id, code) DO NOTHING
    """)
    for table, columns in UNSELECTIVE.items():
        for column in columns:
            cr.execute(SQL("DROP INDEX IF EXISTS %s", SQL.identifier(f"{table}__{column}_index")))

"""1.0 kept one problem per order, in columns of relay_order. 1.1 keeps a row per problem."""


def migrate(cr, version):
    cr.execute("""
        INSERT INTO relay_issue (order_id, company_id, code, detail, since, create_uid, write_uid, create_date, write_date)
        SELECT id, company_id, issue_code, COALESCE(issue_detail, issue_code),
               COALESCE(issue_since, write_date), write_uid, write_uid, write_date, write_date
          FROM relay_order
         WHERE issue_code IS NOT NULL
            ON CONFLICT (order_id, code) DO NOTHING
    """)

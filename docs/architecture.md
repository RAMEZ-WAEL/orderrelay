# Architecture

## Components

```mermaid
flowchart LR
    subgraph store["WooCommerce (unmodified)"]
        shop["Orders, REST API v3"]
        hooks["Webhooks and scheduler"]
    end
    subgraph odoo["Odoo 19 (unmodified) with the order_relay addon"]
        intake["Webhook intake<br/>controllers/webhook.py"]
        worker["Three scheduled workers<br/>relay_job_mixin.py"]
        core["Order rules<br/>relay_order.py"]
        screen["Order Exceptions<br/>Owl client action"]
        native["Standard Sales and Inventory"]
    end
    db[("PostgreSQL<br/>orders, problems, queues")]
    people(["Operator, supervisor"])
    wh(["Warehouse user"])

    hooks -- "signed notification" --> intake
    intake -- "event" --> db
    db -- "claim" --> worker
    worker --> core
    core -- "read, complete" --> shop
    core -- "sale, reservation" --> native
    people --> screen --> core
    wh -- "validate transfer" --> native
    native -- "store update, same transaction" --> db
```

| Layer | Files | Knows about |
| --- | --- | --- |
| Intake | `controllers/webhook.py` | HTTP and signatures. Stores an event, decides nothing |
| Services | `services/` | WooCommerce's format, HTTP errors, signatures, transactions. No Odoo models, so each can be tested alone |
| Rules | `models/relay_order.py`, `relay_issue.py` | When an order may be imported, compared, delivered or must wait for a person |
| Queues | `models/relay_job_mixin.py`, `relay_event.py`, `relay_outbound.py`, `relay_scan.py` | Claims, leases, retries |
| Screen | `models/relay_order_workspace.py`, `static/src/exceptions/` | What a role may see and do. The server decides, the browser shows |

WooCommerce owns the content of an order. Odoo owns reservation and delivery. OrderRelay never writes stock quantities.

## An order arrives

```mermaid
sequenceDiagram
    autonumber
    participant W as WooCommerce
    participant H as Webhook intake
    participant D as PostgreSQL
    participant J as Worker

    W->>H: Signed notification
    H->>H: Check signature on the raw body
    H->>D: Store the event, commit
    H-->>W: 200
    J->>D: Claim: attempt + 1, lease of 120 s, commit
    J->>D: Lock the order's row (created if new)
    J->>W: Read the current order
    alt Everything maps and stock is free
        J->>D: Binding + confirmed sale + reserved transfer
    else Anything is unclear
        J->>D: One row per problem, order waits whole
    end
    J->>D: Event done, commit
```

## Goods leave, and the answer is lost

```mermaid
sequenceDiagram
    autonumber
    participant P as Warehouse user
    participant D as PostgreSQL
    participant J as Worker
    participant W as WooCommerce

    P->>D: Validate the transfer + queue the store update, one transaction
    J->>D: Claim the update
    J->>W: Read the order: processing, content unchanged
    J->>W: Set completed, with our reference
    W--xJ: Done, but the answer never arrives
    J->>D: Outcome unknown: try again later
    J->>W: Read the order: completed, with our reference
    J->>D: Confirmed. Nothing is sent twice
```

## A notification never arrives

```mermaid
sequenceDiagram
    autonumber
    participant J as Worker
    participant W as WooCommerce
    participant D as PostgreSQL
    participant O as Operator

    J->>W: Orders modified since the checkpoint, one page at a time
    J->>D: Send missing and differing orders to review
    J->>D: Move the checkpoint, only when the last page is done
    O->>W: Preview (reads the order, changes nothing)
    O->>W: Approve (reads it again)
    alt Same content and same plan as previewed
        O->>D: Import through the same path as a notification
    else Something changed
        O->>D: Refused, preview again
    end
```

## States of a store order

```mermaid
stateDiagram-v2
    [*] --> new: first seen
    new --> open: imported, sale confirmed
    new --> closed: cancelled in the store, or finished before the connection
    open --> delivered: every unit delivered in Odoo
    delivered --> open: goods returned before the store was updated
    delivered --> completed: store updated and read back
    open --> closed: cancelled on both sides, nothing delivered
    closed --> open: changed again in the store
```

Problems are independent of the state. An order in any state can have several open problems, or none.

## Data model

```mermaid
erDiagram
    RES_COMPANY ||--o{ RELAY_STORE : owns
    RELAY_STORE ||--o{ RELAY_PRODUCT_MAP : "UNIQUE store, product, variation"
    RELAY_STORE ||--o{ RELAY_CUSTOMER_MAP : "UNIQUE store, customer"
    RELAY_STORE ||--o{ RELAY_EVENT : receives
    RELAY_STORE ||--o{ RELAY_SCAN : "one running at a time"
    RELAY_STORE ||--o{ RELAY_ORDER : "UNIQUE store, external ID"
    RELAY_ORDER ||--|{ RELAY_ORDER_LINE : "UNIQUE order, line ID"
    RELAY_ORDER ||--o{ RELAY_ISSUE : "UNIQUE order, code"
    RELAY_ORDER ||--o{ RELAY_EVENT : "announced by"
    RELAY_ORDER |o--o| SALE_ORDER : "UNIQUE sale"
    RELAY_ORDER ||--o| RELAY_OUTBOUND : "UNIQUE order"
    RELAY_ORDER ||--o{ RELAY_PREVIEW : "approved from"
    RELAY_ORDER ||--o{ RELAY_LOG : "append-only history"
    SALE_ORDER ||--o{ STOCK_PICKING : "standard Odoo"

    RELAY_ORDER {
        char external_id "WooCommerce's numeric ID"
        selection state "new, open, delivered, completed, closed"
        char fingerprint "content the sale was agreed against"
        datetime source_modified_at "refuses older answers"
        selection issue_code "first open problem, stored for the queue"
    }
    RELAY_ISSUE {
        selection code "20 reasons, in the order to solve them"
        char detail
        datetime since
    }
    RELAY_EVENT {
        char delivery_id
        char body_hash "UNIQUE with store and delivery"
        selection outcome
        int attempts
        datetime next_attempt_at "also the lease"
    }
    RELAY_OUTBOUND {
        selection state "pending, done, failed"
        int attempts
        datetime verified_at "read back from the store"
    }
    RELAY_SCAN {
        datetime window_start
        datetime window_end
        datetime cursor_at "position in the data, not a page number"
    }
```

Partial indexes cover the review queue and the due jobs of each queue. The addon also adds an index on
`sale_order.client_order_ref`, which every import searches ([measured](performance.md)).

## Access

| | No role | Viewer | Operator | Supervisor | Warehouse | Integration user | Administrator |
| --- | --- | --- | --- | --- | --- | --- | --- |
| See store orders and history | – | yes | yes | yes | – | yes | yes |
| Check store, preview, approve, ask for a mapping | – | – | yes | yes | – | – | – |
| Map products and customers | – | – | – | yes | – | – | yes |
| Link an existing sale, close an order | – | – | – | yes | – | – | – |
| Validate transfers | – | – | – | – | yes | – | – |
| Configure stores and secrets | – | – | – | – | – | – | yes |
| Write orders, events and updates directly | – | – | – | – | – | yes | – |

The columns show what each role adds. A person can hold several, and other Odoo groups grant their own rights. Record
rules limit everything to the user's companies.

**Elevated work.** An approved action runs as the store's integration user through `RelayStore._as_engine()`, after the
person's role has been checked. This user has sales and stock rights only. The person is recorded as the actor. The few
remaining `sudo()` calls find a store by its intake key, read its secrets, wake a scheduled action, keep a sale's
relay state current after a transfer changes, or show a name.

**Secrets.** API and webhook secrets can be entered but not read back, not even by an administrator in the interface.
They are stored unencrypted in the database, like other Odoo credentials, so database access must be protected.

**Personal data.** Names, addresses, e-mail and phone numbers are dropped while an order is parsed. They never reach
OrderRelay's tables, the log or the browser. The warehouse ships to the address of the mapped Odoo contact.

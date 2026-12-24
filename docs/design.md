# Design

## Decision 1: what makes an order "the same order"

**Problem.** WooCommerce sends the same order many times with different delivery IDs. It may also send two messages at the
same moment, handled by two workers.

**Decision.** The identity of an order is the store record plus WooCommerce's numeric order ID, enforced by
`UNIQUE(store_id, external_id)` on `relay.order`. A second constraint, `UNIQUE(sale_order_id)`, stops one sale from being
linked twice. Delivery IDs are kept for the history and never decide whether to create something.

The worker locks the order's row first, then reads the store, then writes. The binding, the sale, its confirmation and the
stock reservation are one transaction. If two workers race, PostgreSQL lets one commit. The other retries, finds the
existing sale and does nothing.

**Alternatives.** Searching before creating leaves a gap between the two steps. Using the delivery ID as identity fails
as soon as WooCommerce sends a new one. The order *number* can be changed by store plugins; the ID cannot.

**Cost.** The row stays locked during one HTTP read, so work on a single order is sequential. Other orders are not affected.

## Decision 2: when the network answer is lost

**Problem.** Odoo asks the store to complete an order and the connection times out. The store may or may not have done it.

**Decision.** The intention to update is saved as a `relay.outbound` row in the same transaction as the warehouse validation,
once per order. The worker then:

1. reads the store order,
2. records success if it is already completed with the same content; our reference in the order shows whether the
   earlier attempt did it or someone else,
3. sends it to review if it was cancelled or changed,
4. otherwise sets it to completed together with a reference, and reads it back.

After a timeout the next attempt starts at step 1, so it finds the earlier update and does not send a second one. Retries
back off and are limited. After the last one the order goes to a person.

**Limit.** This gives at most one *effect*, not exactly-once delivery. WooCommerce's REST API has no conditional update,
so an edit made between steps 1 and 4 cannot be excluded.

## Background work

Work is stored in PostgreSQL and drained by three scheduled actions, woken as soon as there is something to do. A claim
commits a lease and the attempt number before any work starts, so a killed worker's job becomes available again when the
lease ends. The OCA `queue_job` module is a good alternative with more features. It also needs a server-wide module and
its own runner, which was more than three small job types needed.

## Reconciliation

A check reads orders modified between the last finished check, minus ten minutes, and a fixed end time. It continues from
the last modification time and the IDs already seen at that second. Page numbers would skip orders when one is edited
during the check. The checkpoint moves only when a check has finished.

## Data model

```mermaid
erDiagram
    RES_COMPANY ||--o{ RELAY_STORE : owns
    RELAY_STORE ||--o{ RELAY_PRODUCT_MAP : "store product to variant"
    RELAY_STORE ||--o{ RELAY_CUSTOMER_MAP : "store customer to partner"
    RELAY_STORE ||--o{ RELAY_EVENT : receives
    RELAY_STORE ||--o{ RELAY_SCAN : "is compared by"
    RELAY_STORE ||--o{ RELAY_ORDER : "UNIQUE store + external ID"
    RELAY_ORDER ||--|{ RELAY_ORDER_LINE : contains
    RELAY_ORDER |o--o| SALE_ORDER : "UNIQUE sale"
    SALE_ORDER ||--o{ STOCK_PICKING : "standard Odoo"
    RELAY_ORDER ||--o| RELAY_OUTBOUND : "UNIQUE order"
    RELAY_ORDER ||--o{ RELAY_PREVIEW : "approved from"
    RELAY_ORDER ||--o{ RELAY_LOG : "append-only history"
```

WooCommerce owns the order's content. Odoo owns reservation and delivery. OrderRelay never writes stock quantities.

## Access matrix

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

# Engineering decisions

## 1. What makes an order "the same order"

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

## 2. When the network answer is lost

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

## 3. One row per problem, and who may withdraw it

**Problem.** Version 1.0 kept one problem per order. A second problem replaced the first, and solving the second cleared
both. A review of version 1.0 found four ways in which an order could leave the queue with something still wrong.

**Decision.** Each open problem is a `relay.issue` row, unique per order and reason. A check calls
`_report(scope, problems)`. The scope names the reasons this check is able to judge: reading the store can judge the
store's side, Odoo's transfers can judge the delivery. Inside its scope the check replaces what is open. Everything outside
stays open.

**Alternatives.** Restoring a lost problem case by case was tried first and fixed one case out of four. A free list of
messages would not say who may remove what.

**Cost.** One more table, a migration, and a rule every new check must follow. `_report` raises an error if a check
reports outside its scope.

## 4. Scheduled actions instead of a job queue

**Decision.** Work is stored in PostgreSQL and drained by three scheduled actions, woken as soon as there is something to
do. A claim commits a lease and the attempt number before any work starts, so a killed worker's job becomes available again
when the lease ends. A job that has used all its attempts this way goes to a person instead of killing another worker.

**Alternatives.** The OCA `queue_job` module has more features: channels, priorities, a job screen. It also needs a
server-wide module and its own runner, which was more than three small job types needed.

**Cost.** One scheduled action runs once at a time, so one queue uses one worker. The claim uses `SKIP LOCKED` and is tested
with parallel workers, so a second scheduled action on the same queue is possible without code changes.

## 5. A notification is a signal, not data

**Decision.** The body of a notification is checked and hashed, and only its order ID is used. The worker always reads the
current order from the store. Late, repeated and out-of-order messages therefore cannot move anything backwards. An answer older
than one already processed is retried, never applied.

**Cost.** One more HTTP request per batch of notifications. Notifications waiting for the same order share one.

## 6. Checking the store by position, not by page number

**Decision.** A check reads orders modified between the last finished check, minus ten minutes, and a fixed end time. It
continues from the last modification time and the IDs already seen at that second. The checkpoint moves only when a check
has finished.

**Alternatives.** Page numbers skip orders when one is edited during the check, because the later ones move up one place.

## 7. Report, never repair silently

**Decision.** A change in the store after the import is reported and never applied to the sale. A check of the store never
imports by itself. Cancelling, refunding and correcting stay with a person, who sees the evidence first.

**Cost.** More work for people in shops where orders change often. For this project, a wrong automatic correction of stock
was judged worse than a question.

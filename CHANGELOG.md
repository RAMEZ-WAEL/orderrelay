# Changelog

## 1.1.2

Addon version 19.0.1.1.2. No manual step is needed for the update.

### Fixed

- When somebody assigned a store order to another customer after the import, the change was accepted without a word, and the goods
  went to the first customer. It now goes to review, and the store update waits. An order that WooCommerce moves from a guest to the
  account this guest opened later is still accepted.
- An existing sale of another customer could be linked, if its reference, products and total were right.
- A warehouse that reserves by hand or shortly before the delivery date could not import anything: every order stopped with
  "Not enough stock", although there was enough. An order that is held for stock is now reserved during the import.
- When a finished transfer was corrected before the store was told, the store update stopped with a wrong reason. It now names the
  quantities.

## 1.1.1

Maintenance of the tools around the addon. The addon itself is unchanged and keeps its version 19.0.1.1.0, so an installed 1.1.0
needs no update.

- The processor limits of the local stacks adapt to the machine. In 1.1.0 they were fixed, and Docker refuses a limit above the
  number of processors it has: with fewer than four, `make test` and `make verify` could not start. `ORDERRELAY_CPUS` lowers the
  limits further, and a wrong value is refused with an explanation.
- On small machines the addon tests run in smaller groups, one per processor.
- Every command, test group and scenario has a time limit. One that takes too long is stopped and reported as failed.
- The store's queue service stops at once when asked, and gives up if WooCommerce never becomes active.
- The GitHub workflow uses `actions/checkout` 7.0.1 and `actions/upload-artifact` 7.0.2, pinned to their commits. Its reports were
  skipped before, because they are in a hidden folder.

## 1.1.0

### Fixed

- An order with several problems kept only the last one, and solving it cleared all. Every problem is now separate and stays open
  until it is solved itself.
- A partial refund in the store after the import was accepted without a word, because WooCommerce leaves lines and total
  unchanged. It now goes to review.
- An order cancelled on both sides, or closed by a person, was ignored when the store reopened it.
- An order cancelled on both sides was closed even if goods had already left the warehouse.
- An order closed by a supervisor could be imported automatically after a store outage or a second change. Now only a person
  can import it.
- After a partial delivery, reducing the store order to what was delivered left the order in fulfillment for ever.
- "Changed in the store" was withdrawn when the store went back, even if the sale had been edited in the meantime. The sale
  itself is compared now, and an edited price stops the store update.
- An existing sale without a link was forgotten when the store cancelled the order.
- One order that the store could not show stopped every later store check.
- A job that killed its worker every time was repeated without end.
- An order could not be closed while its store was unreachable.
- With separate picking and delivery, goods still to be picked were reported as missing.
- Two transfers validated at the same moment could both see the order as incomplete.
- Notifications that had given up stayed "Needs attention" after the store was read successfully.

### Changed

- A slow store check saves its position every 20 seconds.
- Answers from the store are read with a size limit and a total time limit.
- Imports stay fast in databases with many sales: the customer reference is now indexed.
- One log line per background job, with duration and result.
- The local stacks have limits for memory and processor, and heavy commands check for free room first.
- `python3 tools/orderrelay.py --mode test remove` removes only the test stack. It used to remove the demo too.

### Update

The migration carries open problems over with their explanation and age. No manual step.

## 1.0.0

First version: signed webhooks, one sale per order, store checks, preview and approval, delivery update, roles and companies.

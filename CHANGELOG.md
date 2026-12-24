# Changelog

## 1.1.0

### Fixed

- An order with several problems kept only the last one, and solving it cleared all. Every problem is now separate and stays open
  until it is solved itself.
- A partial refund in the store after the import was accepted without a word, because WooCommerce leaves lines and total
  unchanged. It now goes to review.
- An order cancelled on both sides, or closed by a person, was ignored when the store reopened it.
- An order cancelled on both sides was closed even if goods had already left the warehouse.
- Notifications that had given up stayed "Needs attention" after the store was read successfully.

### Changed

- Answers from the store are read with a size limit and a total time limit.
- Imports stay fast in databases with many sales: the customer reference is now indexed.
- One log line per background job, with duration and result.

### Update

The migration carries open problems over with their explanation and age. No manual step.

## 1.0.0

First version: signed webhooks, one sale per order, store checks, preview and approval, delivery update, roles and companies.

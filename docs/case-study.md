# Case study: one order, one sale

*A self-contained portfolio project with synthetic data. No client, no production use.*

## The situation

A retailer sells online with WooCommerce and ships from a warehouse run in Odoo. WooCommerce announces every order with a
webhook. That works until a message arrives twice, arrives late, or does not arrive. Then the warehouse ships twice, an old
state overwrites a new one, or a customer has paid and nobody knows.

## What had to be true

1. One store order leads to at most one Odoo sale, whatever the store sends and however many workers run.
2. A paid order that Odoo never heard about is found.
3. The store is told "completed" only after everything was really delivered, and never twice.
4. When something is unclear, a person decides, with the evidence in front of them.

## The approach

**Trust the current state, not the message.** A notification only says "look at order 123". The worker locks that order in
PostgreSQL and then reads it from the store. The last writer has therefore also read last.

**Let the database hold the promise.** `UNIQUE(store, order ID)` decides who creates the sale. The loser of a race is
aborted by PostgreSQL, tries again and finds the finished work.

**Write down work before doing it.** Notifications, store updates and store checks are rows with an attempt counter and a
lease. A killed process leaves a row that becomes due again.

**Read before repeating.** If the answer to "set order 123 to completed" is lost, nobody in Odoo knows whether it happened.
The next attempt reads first and recognizes its own reference in the order.

**Stop as a whole.** An order with one unknown product, a refund or a cent of difference is not imported in part. It waits
with a reason, a next step and a preview.

## The bug that changed the design

Version 1.0 kept one problem per order. While real failures were being tested, an order disappeared from the review queue
although the store had never been updated. A second problem had replaced the first, and solving the second had cleared both.

The first fix restored that one case. A later review asked where else the same kind of mistake could happen, and tests
written for the unfixed code showed more: a short delivery hidden by a status change, a partial refund accepted without a
word, a reopened order nobody looked at.

Version 1.1 stores each problem as its own row, and every check may withdraw only what it is able to judge. The rule is
enforced in one method, and an update from a filled version 1.0 database was tested.

## The question a green test run did not ask

All 112 addon tests passed before this project was published. A last review asked what else a person can change in a WooCommerce
order after the import, and tried it. Quantities, prices, refunds and status were covered. The *customer* was not: the change was
noticed, compared by products and total, found equal, and accepted. The goods would have gone to the first customer.

The obvious fix, "the customer must be the same", would have been wrong too. WooCommerce moves the orders of a guest to the account
this guest opens later, so harmless orders would have filled the review queue. Version 1.1.2 stops a real change of customer, lets
that case pass, and has a test for each. The same review found a warehouse setting under which nothing could be imported at all.

## How it was tested

The hard part of an integration is what happens when the other side misbehaves. So the other side was made to misbehave:

- A small plugin in the *test* store refuses requests, hangs up, answers nonsense, or does the work and keeps the answer back.
- Odoo is killed with `SIGKILL` in the middle of an update.
- Writes are counted by the store, not by Odoo. After a lost answer Odoo is the one that does not know.
- Two real transactions race for the same new order.
- The published archive is unpacked in an empty directory and has to pass everything again.

Numbers and limits are in [verification](verification.md) and [performance](performance.md).

## What it does not solve

WooCommerce offers no conditional update, so an edit in the moment between the last read and the write cannot be excluded.
Taxes, shipping, discounts and refunds go to a person. Metrics and alerts for operations are missing. For a business that
needs those today, an established connector is the better choice.

## How it was built

scenarios and reviews were used to find what was still wrong. The defects found that way are listed in
[verification](verification.md#defects-found).

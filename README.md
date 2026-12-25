# OrderRelay

[![CI](https://github.com/RAMEZ-WAEL/orderrelay/actions/workflows/ci.yml/badge.svg)](https://github.com/RAMEZ-WAEL/orderrelay/actions/workflows/ci.yml)

**Every paid WooCommerce order becomes exactly one Odoo sale, and the ones that go missing are found and recovered safely.**

OrderRelay is an Odoo 19 Community addon with a real, locally running WooCommerce store. It imports orders, lets the
warehouse deliver them in standard Odoo, and marks the store order completed only after full delivery. When a
notification is repeated, late or lost, the result does not change: one order, one sale, one transfer.

![A lost order is found by a store check, previewed, approved, and becomes one confirmed sale. Then a supervisor maps an unknown product](docs/images/walkthrough.gif)

This is a portfolio project that runs on your machine with synthetic data. It has not been used in production.

## The problem

A shop sells with WooCommerce and ships from a warehouse in Odoo. WooCommerce announces orders with webhooks, and webhooks
arrive twice, late, or not at all. Then the warehouse ships twice, an old state overwrites a new one, or a customer has paid
and nobody knows.

| What goes wrong | What OrderRelay does |
| --- | --- |
| A notification is repeated or arrives late | Reads the current order from the store. One order stays one sale |
| A notification is lost | Compares both systems regularly and puts the missing order in review |
| The store answers with an error, or its answer is lost | Tries again with growing pauses, and reads before it writes again |
| The server dies in the middle of the work | Another worker takes over when the lease ends |
| A product is unknown, stock is short, or an order was refunded | Imports nothing, and shows a person the reason and the next step |
| An order has several problems | Keeps each one open until it is solved itself |

## Quick start

You need Linux, Docker with Compose v2, Python 3.10+, Git, about 3 GB of free memory and 8 GB of disk.

```bash
make doctor        # read-only check of prerequisites, ports and resources
make demo          # installs Odoo, WordPress and WooCommerce, connects them, prints the URLs
make credentials   # sign-in details generated for this machine
```

The first start downloads several images. Without Make, use `python3 tools/orderrelay.py <command>`.

| Command | What it does |
| --- | --- |
| `make replay` | Sends ten notifications for one order, delivers it, replays a late one, and compares the numbers |
| `make recover` | Creates an order whose notification is lost and prints the clicks to recover it |
| `make test` | Installs the addon in an empty database and runs its tests |
| `make verify` | Runs every required check in fresh stacks, including the real store and a browser |
| `make workload` | Measures many orders against an in-memory store |
| `make lint` | Static checks for Python, PHP, JavaScript, XML and the CI workflow |
| `make stop` | Stops the demo and keeps its data |
| `make remove` | Deletes this copy's containers, volumes and generated secrets |

## See it fail, then recover

`make replay` prints what Odoo actually holds at five moments. It exits with an error if any row differs.

| After | Sales | Transfers | On hand | Reserved | Free |
| --- | --- | --- | --- | --- | --- |
| Opening stock | 0 | 0 | 10 | 0 | 10 |
| One order for two units | 1 | 1 open | 10 | 2 | 8 |
| Ten notifications for that order | 1 | 1 open | 10 | 2 | 8 |
| Warehouse validates delivery | 1 | 1 done | 8 | 0 | 8 |
| One late notification | 1 | 1 done | 8 | 0 | 8 |

`make recover` prepares the opposite problem, an order Odoo never heard about. The recording at the top shows its recovery; the
[demo script](docs/demo.md) has the exact clicks. Nothing changes before a person has seen what the import would do:

![Preview of a recovered order: 2 ordered, 10 free now, 8 free after import](docs/images/recovery-preview.png)

## How it works

```mermaid
sequenceDiagram
    autonumber
    participant W as WooCommerce
    participant H as Webhook intake
    participant D as PostgreSQL
    participant J as Odoo worker
    participant P as Warehouse user

    W->>H: Signed notification
    H->>H: Check signature on the raw body
    H->>D: Store the event, commit
    H-->>W: 200
    J->>D: Claim the event, lock the order row
    J->>W: Read the current order (REST v3)
    alt Everything maps and stock is free
        J->>D: Binding + confirmed sale + reserved transfer, one transaction
    else Anything is unclear
        J->>D: Put in Order Exceptions with a reason
    end
    P->>D: Validate the transfer and queue the store update, one transaction
    J->>W: Read, set completed, read back
    J->>D: Record as completed
    loop Every scan interval, or on request
        J->>W: List orders changed since the checkpoint
        J->>D: Send missing and differing orders to review
    end
```

A notification is only a signal. The worker always reads the current order from the store, so old, repeated and
out-of-order messages cannot move anything backwards.

## Claims, code and tests

| Claim | Code | Tests |
| --- | --- | --- |
| Two workers cannot both create a sale | [`relay_order.py`](addons/order_relay/models/relay_order.py) `_lock_or_create`, `_import` | [`test_concurrency.py`](addons/order_relay/tests/test_concurrency.py), with two real committed transactions |
| Repeats change nothing | [`relay_event.py`](addons/order_relay/models/relay_event.py) `_receive`, `_perform` | [`test_import.py`](addons/order_relay/tests/test_import.py), [`replay.py`](tools/live/replay.py) |
| Unclear orders wait, whole, for a person | `relay_order.py` `_assess`, `_verify_import` | `test_import.py`, [`test_mapping_recovery.py`](addons/order_relay/tests/test_mapping_recovery.py) |
| A solved problem never takes another one with it | [`relay_issue.py`](addons/order_relay/models/relay_issue.py), `relay_order.py` `_report` | [`test_review.py`](addons/order_relay/tests/test_review.py), [`fulfillment.py`](tools/live/fulfillment.py) `independent` |
| Lost notifications are found | [`relay_scan.py`](addons/order_relay/models/relay_scan.py) `_perform`, `_checkpoint` | [`test_reconcile.py`](addons/order_relay/tests/test_reconcile.py), [`checks.py`](tools/live/checks.py) `paging`, `outage-recover` |
| A timeout never causes a blind repeat | [`relay_outbound.py`](addons/order_relay/models/relay_outbound.py) `_perform` | [`test_outbound.py`](addons/order_relay/tests/test_outbound.py), and [`failures.py`](tools/live/failures.py) `lost-answer` against the real store |
| A killed worker's update is taken over, and lands once | [`relay_job_mixin.py`](addons/order_relay/models/relay_job_mixin.py) `_claim`, `_run` | `failures.py` `death-start` and `death-finish`, with a real SIGKILL |
| Only full delivery completes the store order | `relay_order.py` `_evaluate_delivery` | `fulfillment.py` `partial`, `test_import.py` |
| Only signed messages are accepted | [`webhook.py`](addons/order_relay/controllers/webhook.py), [`signature.py`](addons/order_relay/services/signature.py) | [`test_webhook.py`](addons/order_relay/tests/test_webhook.py), `checks.py` `boundaries` |
| Companies and roles are separated | [`rules.xml`](addons/order_relay/security/rules.xml), [`relay_store.py`](addons/order_relay/models/relay_store.py) `authorize` | [`test_access.py`](addons/order_relay/tests/test_access.py) |
| The screen works for each role | [`exceptions/`](addons/order_relay/static/src/exceptions) | [`test_order_exceptions.py`](tests/e2e/test_order_exceptions.py) |

## Documentation

| | |
| --- | --- |
| [Case study](docs/case-study.md) | The problem, the approach, and the bug that changed the design |
| [Demo script](docs/demo.md) | Three minutes, with exact clicks |
| [User guide](docs/user-guide.md) | Roles, the review screen, and what to do for each reason |
| [Installation and configuration](docs/installation.md) | Demo, existing Odoo, settings, update |
| [Architecture](docs/architecture.md) | Parts, data model, sequences, states, access |
| [Decisions](docs/decisions.md) | What was chosen, what was rejected, and the price |
| [Interfaces](docs/api.md) | Webhook, WooCommerce requests, methods and roles |
| [Testing](docs/testing.md) | Commands, levels, breaking the store yourself |
| [Verification](docs/verification.md) | Results of the last run, defects found, what was not verified |
| [Performance](docs/performance.md) | Measured speed and limits |
| [Troubleshooting](docs/troubleshooting.md) | Symptoms and what to do |
| [Changelog](CHANGELOG.md) | Versions |

## The same order in three places

| WooCommerce, as placed | Odoo sale |
| --- | --- |
| ![Order in WooCommerce with status Processing](docs/images/source-order.png) | ![Confirmed sale in Odoo linked to the store order](docs/images/odoo-sale.png) |
| **Odoo transfer, delivered** | **WooCommerce, after delivery** |
| ![Transfer in Odoo with status Done](docs/images/odoo-transfer.png) | ![The same WooCommerce order with status Completed](docs/images/store-completed.png) |

## Limitations

- One warehouse and one currency per store. Shipping fees, coupons, taxes, refunds and unusual quantities are sent to
  review and never imported automatically.
- Customers must be mapped, and the goods go to the address of the mapped Odoo contact. The delivery address typed into the store is
  not read. There is no catalogue sync, stock export, invoicing or refund automation.
- Odoo and WooCommerce cannot share a transaction, and WooCommerce has no conditional update. If someone edits the order
  in the moment between the last read and the update, the update can still land. It is read back and recorded.
- A store order that changes after import is reported, not applied. One that is moved to the trash is noticed at delivery,
  because WooCommerce leaves the trash out of its lists.
- Store checks look back ten minutes further than the last one. If the clocks of both servers differ by more, raise the overlap.
- The store checks run against a private network with a project-local certificate authority. A public deployment needs
  its own TLS, monitoring and backups.

## Stack

Odoo 19.0 Community (LGPL-3), PostgreSQL 17, WordPress 7.1 (GPL-2.0-or-later), WooCommerce 11.4 (GPL-3.0-or-later),
MariaDB 11.8 (GPL-2.0) and nginx 1.29 (BSD-2-Clause). Tests use Playwright (Apache-2.0) and pytest (MIT). They are
downloaded from their publishers in pinned versions, used unmodified, and keep their own licenses. OrderRelay is not affiliated
with Odoo S.A. or Automattic.

## How this was built

checks are written down in [docs](docs/), so you can judge the result yourself.

## Copyright

Copyright (c) 2026 Ramez Wael. All rights reserved. The code is published for viewing as a portfolio project. The tools it
runs with are not part of this repository.

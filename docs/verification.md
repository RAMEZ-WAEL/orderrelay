# Verification

Everything here comes from one command, `make verify`, which GitHub runs on every push. It deletes the test stack, installs Odoo, WordPress and
WooCommerce again, and runs every check. It fails if a check fails or does not run.

| | |
| --- | --- |
| Result | All required checks passed |
| Finished | 2026-12-26 10:04 UTC on GitHub, after 686 seconds: [the run and its log](https://github.com/RAMEZ-WAEL/orderrelay/actions/runs/51930674021) |
| Commit | `6720595`, version 1.1.2. Later commits only change texts |
| Machine | GitHub runner `ubuntu-24.04` with four processors |
| Versions | Odoo 19.0-20261215, PostgreSQL 17.12, WooCommerce 11.4.1, WordPress 7.1.5, MariaDB 11.8.10, Playwright 1.66.1 |

Before publication the same checks ran on a desktop with 16 threads. There `make package` also unpacked the archive of version 1.1.1 in
a new directory and ran everything again (A12).

## Two kinds of evidence

- **Live**: real Odoo, real WooCommerce and, where stated, a real browser.
- **Addon tests**: real Odoo and PostgreSQL with an in-memory store ([`fake_store.py`](../addons/order_relay/tests/fake_store.py)).
  They cover many more variations than the live checks can.

The live checks also break things on purpose. A [small plugin](../deploy/store/mu-plugins/orderrelay-faults.php) in the
test store can refuse a request, hang up, answer nonsense, or do the work and keep the answer back. It also writes down every
request Odoo makes and every status change, so writes are counted without asking Odoo. A fault is a file on a private Docker
volume that names one order. No web request can create one, and outside the test stack the plugin does nothing. The worker is
killed with SIGKILL while an update is under way, which the check confirms in the database, and then the product's real
120-second lease has to end. Odoo starts timed work with a precision of one minute, so a retry can come up to a minute later than
planned.

To repeat only these checks: `python3 tools/orderrelay.py verify --keep`, then `python3 tools/orderrelay.py failures`.

## Results

| ID | Expected | Observed | Evidence | Result |
| --- | --- | --- | --- | --- |
| A01 | Install without demo data, update, restart and a second setup leave existing links alone and add nothing | Order links, two webhook subscriptions, mappings, users and products identical before and after | Live: `checks.py state` | PASS |
| A02 | A genuine store order becomes a linked sale and transfer | Store order #16 is S00001 with WH/OUT/00001, USD 36.50 | Live: `first_order.py` | PASS |
| A03 | Ten notifications and a late replay keep the numbers in the README table | All five rows matched. An order sold while Odoo was dead was imported once, and its late and repeated notifications changed nothing | Live: `replay.py`, `notifications.py`. Addon tests: `test_import.py` | PASS |
| A04 | Workers racing for one order create one sale | 32 notifications, 4 approvals and a store check at once for 8 orders: 8 sales, 8 units reserved, 0 failed jobs | Live: `notifications.py burst`. Addon tests: `test_concurrency.py`, committed transactions | PASS |
| A05 | A missed order is found, previewed without effect, and imported once when approved twice | `imported`, then `no_change`. Also after an outage of Odoo, and after an outage of the store in which the retry limit was reached | Live: `checks.py`, `notifications.py`. Browser: `test_operator_recovers_a_missed_order` | PASS |
| A06 | An unmapped line holds the whole order until a supervisor maps it, and an outdated preview cannot be approved | Both lines in one sale. An order that changed from 4 to 3 units after its preview was refused, and imported once after a new preview | Browser: `test_supervisor_maps_what_the_operator_could_not`. Live: `checks.py stale` | PASS |
| A07 | Cancelled, returned, refunded, short and partly delivered orders never complete the store order | After 1 of 3 units no write; the backorder completed the order with one. Cancelled, returned and partly refunded orders went to review with 0 writes. Two independent problems were solved in both orders, and each stayed until it was solved itself | Live: `fulfillment.py`. Addon tests: `test_import.py`, `test_review.py`, `test_sequences.py` | PASS |
| A08 | Lost answers, refusals, nonsense, a dead worker and retry limits end verified or in review | Lost answer: 2 attempts, 1 write. HTTP 503: gave up after 3 answers, and the operator's retry completed it once. HTTP 400: 1 attempt, no repeat. Killed worker: taken over 48 seconds after its lease ended, 1 write | Live: `failures.py`. Addon tests: `test_outbound.py` | PASS |
| A09 | Several pages, an interruption and equal timestamps lose nothing | 5 unannounced orders found over 5 real pages of 2; 8 orders compared | Live: `checks.py paging`. Interruption and equal timestamps: `test_reconcile.py` | PASS |
| A10 | Bad signatures, malformed messages, wrong roles, direct writes and other companies are refused | 11 live boundaries held | Live: `checks.py boundaries`. Addon tests: `test_access.py`, `test_webhook.py` | PASS |
| A11 | Recovery and refusal work in a browser, wide and narrow, without console errors | 18 of 18 passed | Browser: [`test_order_exceptions.py`](../tests/e2e/test_order_exceptions.py) | PASS |
| A12 | The archive works from a new directory with new ports and volumes | Passed for 1.1.1. A GitHub run starts from an empty machine and a fresh copy too | `make package` | Separate |

Tests: 9 tool tests, 119 addon tests and 18 browser tests ran. None were skipped.

An update of a filled 1.0.0 database to this version (`python3 tools/orderrelay.py upgrade --from <1.0.0 archive>`) left all 5 orders
unchanged, kept both open problems, and the unfinished work continued. This was run for 1.1.0; the
database tables have not changed since.

## Workload

[`test_workload.py`](../addons/order_relay/tests/test_workload.py) is part of every run: 1,000 shuffled notifications for 200 orders,
compared with a separately calculated expectation. Last run: 419 exact repeats, 0 errors, totals matched.

Larger runs, up to 1,000 orders in the real store, are in [performance](performance.md).

## Not verified

- The live worker death is a killed Odoo container. A power cut of the database server was not tried.
- A store edit in the moment between the last read and the update cannot be prevented. See [decisions](decisions.md).
- Tested with Chromium only. Keyboard use and labels are tested; a screen reader was not used.
- Tested on two Linux machines, a desktop and a GitHub runner. macOS and Windows were not tried.

## Defects found

| Found by | Defect | Fix |
| --- | --- | --- |
| Addon tests | Saving a store sent the newly entered API secret back to the browser | Entered secrets are cleared before the answer is built |
| Addon tests | A failing store check never reached its retry limit because its counter was empty | The counter starts at 0 and is required |
| Addon tests | An order closed by a supervisor did not return to review after the store changed it | The change is now assessed and sent to a person |
| Browser | The preview table showed columns of a sale that did not exist yet | The server returns no sale instead of an empty record |
| Work on the live failure checks | An order whose store update had failed could leave review without being solved: a second problem replaced the first, and solving it cleared both. The order then waited forever, with no way to retry | The failed update returns to review. An addon test covers it |
| Archive check | Odoo's own chat greeting covered the narrow screen on a user's first visit, so one browser test failed | The demo users are created with the greeting turned off |
| Archive check | Searching the queue failed for viewers, because it looked into sales they may not open. A quick click had hidden it from the browser test | The search no longer needs access to sales; an addon test covers it, and the browser test waits for the search |
| `make verify` | A busy disk stalled the store database for 47 seconds and one live check timed out | The synthetic store flushes to disk less often |

Found while preparing 1.1.0:

| Found by | Defect | Fix |
| --- | --- | --- |
| Own review | An order kept only its last problem, and solving that one cleared all of them | One row per problem; each stays until it is solved itself. Addon tests and a live scenario solve two problems in both orders |
| Own review | A partial refund after the import was accepted without a word, because WooCommerce leaves lines and total unchanged | Refunds are read and go to review |
| Own review | An order cancelled on both sides was ignored when the store reopened it, or closed although goods had left | Both cases go to review |
| Code review | An order closed by a supervisor could be imported automatically later | Only a person can import it |
| Code review | "Changed in the store" was withdrawn when the store went back, even if the sale had been edited | The sale itself is compared, and an edited sale stops the store update |
| Code review | After a partial delivery, reducing the store order to what was delivered left it in fulfillment for ever | Delivery is assessed again when the contents agree |
| Code review | An existing sale without a link was forgotten when the store cancelled the order | The search for such a sale comes first |
| Code review | One order the store could not show stopped every later store check | It goes to review and the check continues |
| Code review | A job that killed its worker every time was repeated without end | It goes to a person after the attempt limit |
| Code review | An order could not be closed while its store was unreachable | Closing no longer needs the store |
| Code review | With separate picking and delivery, goods still to be picked were reported as missing | Every open transfer counts |
| Code review | Two transfers validated at the same moment could both see the order as incomplete | The lock now makes the second transaction start again with current data |
| Table statistics under load | Indexes on store and company made PostgreSQL read whole tables | Removed, see [performance](performance.md) |

Found while preparing 1.1.1:

| Found by | Defect | Fix |
| --- | --- | --- |
| Reading the Compose files | Fixed processor limits above what small machines have, which Docker refuses | The limits follow the machine; tested by [`test_limits.py`](../tests/tools/test_limits.py) |
| Reading the documentation of `upload-artifact` | The workflow would have uploaded no report, because hidden folders are skipped | Hidden files are included for the two paths concerned |

Found while preparing 1.1.2:

| Found by | Defect | Fix |
| --- | --- | --- |
| Trying unusual sequences | A store order given to another customer after the import was accepted, and the goods went to the first customer | It goes to review and the store update waits. Orders that WooCommerce moves from a guest to a new account still pass |
| Trying unusual sequences | An existing sale of another customer could be linked | The customer has to fit as well |
| Trying unusual sequences | With a warehouse that reserves by hand or by date, every import stopped with "Not enough stock" | An order that is held for stock is reserved during the import |
| Trying unusual sequences | A transfer corrected before the store update stopped it with a wrong reason | The reason names the quantities |

Each of these was reproduced by a test that failed before the fix.

Found after 1.1.2, in the test stack only:

| Found by | Defect | Fix |
| --- | --- | --- |
| Two GitHub runs that failed | WooCommerce builds a delivery ID from the current second. When an order changed twice in one second, the second recorded notification overwrote the first, and a live check waited for it in vain. Odoo had kept both, because it compares the content too | The time of sending is part of the file name |

The code review was a separate pass over the finished code. Each finding was reproduced
by a test that failed before the fix.

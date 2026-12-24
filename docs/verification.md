# Verification

Everything here comes from one command, `make verify`. It deletes the test stack, installs Odoo, WordPress and
WooCommerce again, and runs every check. It fails if a check fails or does not run.

| | |
| --- | --- |
| Result | All required checks passed |
| Finished | 2026-12-24 16:43 UTC, after 619 seconds, 204 of them for the live failure checks |
| Source hash | `7c8ebda4b3545e2a3df5ea4b17a5f64d551d1f11a3d80734fb7f54c57b6ead84` |
| Machine | AMD Ryzen 7 2700X (16 threads), 24 GB memory, Linux, Docker 29.10.1, shared with other work |
| Container limits | Odoo 2 GB, store 1 GB, store database 512 MB |
| Versions | Odoo 19.0-20261215, PostgreSQL 17.12, WooCommerce 11.4.1, WordPress 7.1.5, MariaDB 11.8.10, Playwright 1.66.1 |

The source hash covers every published file except documentation. `make verify` prints it, so you can compare.
The packaged archive is checked separately (A12). Its result is in `release-receipt.json`, delivered next to the archive.

## Two kinds of evidence

- **Live**: real Odoo, real WooCommerce and, where stated, a real browser.
- **Addon tests**: real Odoo and PostgreSQL with an in-memory store ([`fake_store.py`](../addons/order_relay/tests/fake_store.py)).
  They cover many more variations than the live checks can.

The live checks also break things on purpose. A [small plugin](../deploy/store/mu-plugins/orderrelay-faults.php) in the
test store can answer HTTP 503, or do the work and keep the answer back. It also writes down every request Odoo makes and
every status change, so writes are counted without asking Odoo. A fault is a file on a private Docker volume that names one order.
No web request can create one, and outside the test stack the plugin does nothing. The worker is killed with SIGKILL,
and the check then waits for the product's real 120-second lease, so this part takes two to four minutes. Odoo starts
timed work with a precision of one minute, so a retry can come up to a minute later than planned.

To repeat only these checks: `python3 tools/orderrelay.py verify --keep`, then `python3 tools/orderrelay.py failures`.

## Results

| ID | Expected | Observed | Evidence | Result |
| --- | --- | --- | --- | --- |
| A01 | Install without demo data, update, restart and a second setup leave existing links alone and add nothing | Order links, two webhook subscriptions, mappings, users and products identical before and after | Live: `checks.py state` | PASS |
| A02 | A genuine store order becomes a linked sale and transfer | Store order #16 is S00001 with WH/OUT/00001, USD 36.50 | Live: `first_order.py` | PASS |
| A03 | Ten notifications and a late replay keep the numbers in the README table | All five rows matched | Live: `replay.py`. Addon tests: `test_import.py` | PASS |
| A04 | Two workers racing for one order create one sale | One sale. One transaction was aborted by PostgreSQL and its retry found the sale | Addon tests: `test_concurrency.py`, committed transactions | PASS |
| A05 | A missed order is found, previewed without effect, and imported once when approved twice | `imported`, then `no_change`. Also after an outage of Odoo | Live and browser: `checks.py outage-recover`, `test_operator_recovers_a_missed_order` | PASS |
| A06 | An unmapped line holds the whole order until a supervisor maps it | Both lines in one sale. A second approval changed nothing | Browser: `test_supervisor_maps_what_the_operator_could_not` | PASS |
| A07 | Cancelled, late, short and partly delivered orders never complete the store order | After 1 of 3 units: 9 on hand, 2 reserved, the store still processing and not written to; the backorder completed it with one write. An order cancelled in the store went to review with its sale and stock untouched, and stayed cancelled even after it was shipped | Live: `fulfillment.py`. Addon tests: `test_import.py`, also for late and short orders | PASS |
| A08 | Lost answers, echoes, a dead worker and retry limits end verified or in review | Lost answer: 2 attempts, 1 write. Two HTTP 503 answers: 3 attempts, 75 and 70 seconds apart (at least 15 and 30 are planned), completed once. Odoo killed in the middle of an update: taken over 3 seconds after its lease ended, 1 write | Live: `failures.py`. Addon tests: `test_outbound.py`, also for retry limits | PASS |
| A09 | Several pages, an interruption and equal timestamps lose nothing | 5 unannounced orders found over 5 real pages of 2; 8 orders compared | Live: `checks.py paging`. Interruption and equal timestamps: `test_reconcile.py` | PASS |
| A10 | Bad signatures, malformed messages, wrong roles, direct writes and other companies are refused | All refused, nothing leaked | Live: `checks.py boundaries`. Addon tests: `test_access.py`, `test_webhook.py` | PASS |
| A11 | Recovery and refusal work in a browser, wide and narrow, without console errors | 8 of 8 passed | Browser: [`test_order_exceptions.py`](../tests/e2e/test_order_exceptions.py) | PASS |
| A12 | The archive works from a new directory with new ports and volumes | See the release receipt | `make package` | Separate |

Tests: 80 addon tests and 8 browser tests ran. None were skipped.

## Synthetic workload

[`test_workload.py`](../addons/order_relay/tests/test_workload.py) sends 1,000 notifications for 200 orders in a shuffled, seeded
order: some exact repeats, some new deliveries for a known order. Sales, units, amounts and reserved stock are compared
with a separately calculated expectation.

Last run: 200 orders, 1,000 notifications, 419 exact repeats, 0 errors, 44.0 seconds. Totals matched.

This measures Odoo's side against an in-memory store in one process. It is not WooCommerce throughput and says nothing
about production capacity.

## Not verified

- **GitHub Actions has not run.** The workflow passes `actionlint` and calls the same `make` commands used here.
- Reaching the retry limit, a refused update and goods returned before the update were tested with the in-memory store only.
- The live worker death is a killed Odoo container. A power cut of the database server was not tried.
- A store edit in the moment between the last read and the update cannot be prevented. See [design](design.md).
- Tested with Chromium only. Keyboard use and labels are tested; a screen reader was not used.
- Tested on one Linux machine. macOS and Windows were not tried.

## Defects found by these checks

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

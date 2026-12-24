# Verification

Everything here comes from one command, `make verify`. It deletes the test stack, installs Odoo, WordPress and
WooCommerce again, and runs every check. It fails if a check fails or does not run.

| | |
| --- | --- |
| Result | All required checks passed |
| Finished | 2026-12-24 15:54 UTC, after 269 seconds |
| Source hash | `754c4f227b16eeebe145444573b2f076e6f236400e12aa3361352f89ea3ac9bd` |
| Machine | AMD Ryzen 7 2700X (16 threads), 24 GB memory, Linux, Docker 29.10.1, shared with other work |
| Container limits | Odoo 2 GB, store 1 GB, store database 512 MB |
| Versions | Odoo 19.0-20261215, PostgreSQL 17.12, WooCommerce 11.4.1, WordPress 7.1.5, MariaDB 11.8.10, Playwright 1.66.1 |

The source hash covers every published file except documentation. `make verify` prints it, so you can compare.
The packaged archive is checked separately (A12). Its result is in `release-receipt.json`, delivered next to the archive.

## Two kinds of evidence

- **Live**: real Odoo, real WooCommerce and, where stated, a real browser.
- **Addon tests**: real Odoo and PostgreSQL with an in-memory store ([`fake_store.py`](../addons/order_relay/tests/fake_store.py)).
  They cover failures that a real store cannot produce on request, such as losing an answer after the update succeeded.

## Results

| ID | Expected | Observed | Evidence | Result |
| --- | --- | --- | --- | --- |
| A01 | Install without demo data, update, restart and a second setup leave existing links alone and add nothing | Order links, two webhook subscriptions, mappings, users and products identical before and after | Live: `checks.py state` | PASS |
| A02 | A genuine store order becomes a linked sale and transfer | Store order #16 is S00001 with WH/OUT/00001, USD 36.50 | Live: `first_order.py` | PASS |
| A03 | Ten notifications and a late replay keep the numbers in the README table | All five rows matched | Live: `replay.py`. Addon tests: `test_import.py` | PASS |
| A04 | Two workers racing for one order create one sale | One sale. One transaction was aborted by PostgreSQL and its retry found the sale | Addon tests: `test_concurrency.py`, committed transactions | PASS |
| A05 | A missed order is found, previewed without effect, and imported once when approved twice | `imported`, then `no_change`. Also after an outage of Odoo | Live and browser: `checks.py outage-recover`, `test_operator_recovers_a_missed_order` | PASS |
| A06 | An unmapped line holds the whole order until a supervisor maps it | Both lines in one sale. A second approval changed nothing | Browser: `test_supervisor_maps_what_the_operator_could_not` | PASS |
| A07 | Cancelled, late, short and partly delivered orders never complete the store order | Each went to review or stayed open | Addon tests: `test_import.py`. Full delivery is also live | PASS |
| A08 | Lost answers, echoes, a dead worker and retry limits end verified or in review | One update per order in the store | Addon tests: `test_outbound.py` | PASS |
| A09 | Several pages, an interruption and equal timestamps lose nothing | 5 unannounced orders found over 5 real pages of 2; 8 orders compared | Live: `checks.py paging`. Interruption and equal timestamps: `test_reconcile.py` | PASS |
| A10 | Bad signatures, malformed messages, wrong roles, direct writes and other companies are refused | All refused, nothing leaked | Live: `checks.py boundaries`. Addon tests: `test_access.py`, `test_webhook.py` | PASS |
| A11 | Recovery and refusal work in a browser, wide and narrow, without console errors | 8 of 8 passed | Browser: [`test_order_exceptions.py`](../tests/e2e/test_order_exceptions.py) | PASS |
| A12 | The archive works from a new directory with new ports and volumes | See the release receipt | `make package` | Separate |

Tests: 79 addon tests and 8 browser tests ran. None were skipped.

## Synthetic workload

[`test_workload.py`](../addons/order_relay/tests/test_workload.py) sends 1,000 notifications for 200 orders in a shuffled, seeded
order: some exact repeats, some new deliveries for a known order. Sales, units, amounts and reserved stock are compared
with a separately calculated expectation.

Last run: 200 orders, 1,000 notifications, 419 exact repeats, 0 errors, 36.7 seconds. Totals matched.

This measures Odoo's side against an in-memory store in one process. It is not WooCommerce throughput and says nothing
about production capacity.

## Not verified

- **GitHub Actions has not run.** The workflow passes `actionlint` and calls the same `make` commands used here.
- Lost answers, server errors and worker death were tested with the in-memory store, not by breaking the real one.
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
| Archive check | Odoo's own chat greeting covered the narrow screen on a user's first visit, so one browser test failed | The demo users are created with the greeting turned off |
| Archive check | Searching the queue failed for viewers, because it looked into sales they may not open. A quick click had hidden it from the browser test | The search no longer needs access to sales; an addon test covers it, and the browser test waits for the search |
| `make verify` | A busy disk stalled the store database for 47 seconds and one live check timed out | The synthetic store flushes to disk less often |

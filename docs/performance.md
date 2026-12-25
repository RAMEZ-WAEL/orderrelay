# Performance

Two different measurements, and they must not be mixed up:

| | Synthetic workload | Live load |
| --- | --- | --- |
| Command | `python3 tools/orderrelay.py workload --orders 500` | `python3 tools/orderrelay.py load --orders 100` |
| Store | In memory, answers after 20 ms | Real WooCommerce over TLS, with its own scheduler |
| Odoo | One process, no web server | Two web workers and three scheduled workers |
| Database | PostgreSQL **in memory with `fsync` off** | PostgreSQL on the normal disk |
| Failures | 2 % of the store requests fail on purpose | None on purpose |
| Tells you | How the addon's work grows with the number of orders | How long the whole path takes on this machine |

Neither is a production capacity. All runs used one desktop (AMD Ryzen 7 2700X, 16 threads, 24 GB memory) that was busy
with other work at the same time, so equal runs differ noticeably. Each run also checks its results: one sale per order, exact
units and amounts, stock shipped once, no unfinished job, nothing in review. A run with a wrong record fails.

## Synthetic workload

Five notifications per order, shuffled; about 42 % are exact repeats. One run per size, 2026-12-25.

| | 100 orders | 500 orders | 1,000 orders |
| --- | --- | --- | --- |
| Notifications | 500 | 2,500 | 5,000 |
| Notifications stored per second | 79 | 96 | 90 |
| Import, ms per order | 208 | 183 | 223 |
| Import, SQL queries per order | 128 | 127 | 127 |
| Store updates per second | 8.3 | 10.5 | 10.5 |
| Slowest recovery from an injected failure | 10.9 s | 69.0 s | 216.5 s |
| Peak memory of the Odoo process | 149 MB | 151 MB | 150 MB |
| Duplicate sales | 0 | 0 | 0 |
| All record checks | passed | passed | passed |

- The time per order includes the 20 ms answer of the store and all of the order's notifications.
- Queries and memory stay flat as the number of orders grows.
- Recovery takes longer with more orders because a retry joins the queue behind the jobs that were due before it. The
  test uses one worker and a first retry delay of 1 second; the default delay is longer.

## Live load

WooCommerce creates the orders in batches of 50 and its own scheduler sends the notifications. Every order gets one more
notification, half of them exact copies. The warehouse then validates all transfers. One run per size, 2026-12-25.

| | 100 orders | 500 orders | 1,000 orders |
| --- | --- | --- | --- |
| Genuine and repeated notifications | 400 | 2,000 | 4,000 |
| WooCommerce created the orders in | 34.5 s | 111.4 s | 233.4 s |
| Last order imported after | 61.8 s | 189.2 s | 513.9 s |
| Imported per minute, from the first order created | 97 | 159 | 117 |
| Wait of a new order's notification: median, 95th percentile, longest | 7, 11, 18 s | 36, 56, 60 s | 82, 198, 216 s |
| Completed in the store per minute, from the first delivery | 66 | 100 | 106 |
| Failed notifications, orders in review | 0, 0 | 0, 0 | 0, 0 |
| Duplicate sales | 0 | 0 | 0 |
| Peak memory: Odoo, store | 410 MB, 200 MB | 475 MB, 192 MB | 271 MB, 185 MB |
| Peak processor use: Odoo, store (100 % is one core) | 135 %, 138 % | 147 %, 144 % | 134 %, 193 % |

WooCommerce needs a large part of the time to create the orders, so the rate from creation to import is not the speed of Odoo alone.

## What was changed because of measurements

**An index on the sale's customer reference.** Every import looks for an existing sale with the store's order number. In a
database with 200,000 older sales that query took 59 ms and now takes 0.06 ms. Import time per order went from 189 and 194 ms to
169 and 147 ms (two runs each).

**Fewer indexes on store and company.** Nearly every row has the same store and company, so these indexes select nothing.
Without fresh statistics PostgreSQL still chose them and read a whole table for one order. They were removed. The evidence is
the statistics of the indexes. The times point the same way for larger runs but not for the small one, and with one run each
they are no proof of a particular gain:

| Import, ms per order | 100 orders | 500 orders | 1,000 orders |
| --- | --- | --- | --- |
| Before | 177 | 227 | 259 |
| After | 208 | 183 | 223 |

**Three scheduled workers instead of one** (`--max-cron-threads=3` in the demo). With one worker, notifications wait while
store updates are sent. Two live runs of 100 orders each, alternating:

| | One worker | Three workers |
| --- | --- | --- |
| Wait of a new order's notification, 95th percentile | 16 s, 25 s | 12 s, 11 s |
| Notifications still waiting when the last order was completed | 77, 90 | 5, 1 |
| Orders imported per minute | 126, 114 | 123, 170 |
| Orders completed per minute after delivery | 40, 184 | 98, 117 |

The first two rows are the reason for the change. The last two vary too much between equal runs to claim a gain, and the run with
40 per minute fell into a period of heavy disk use on the machine.

## Limits

- These runs were made before the stacks got processor limits (2 cores each for Odoo, the store and the databases). Odoo
  and the store stayed below that, the databases were not measured. The runs were not repeated with the limits.

- Import time per order still rises somewhat between 500 and 1,000 orders. The addon's own queries do not grow in number;
  the remaining cause was not isolated.
- One store and one product were used. Many products, large orders and several stores were not measured.
- Nothing ran for hours, so slow growth over days is unknown.

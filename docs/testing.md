# Testing

| Command | Checks | Needs |
| --- | --- | --- |
| `make lint` | Python, PHP, JavaScript, XML and the workflow file | Docker |
| `make test` | The tools' own tests, installation in an empty database, then all addon tests | Docker, 2 GB memory |
| `make verify` | Everything required, in fresh stacks: addon tests, real store, failures, browser | Docker, 3 GB memory |
| `make package` | The published archive, unpacked in a new directory | A clean Git tree |
| `python3 tools/orderrelay.py workload --orders 500` | Speed and consistency with many orders, in-memory store | Docker |
| `python3 tools/orderrelay.py load --orders 100` | The same with the real store | A running test stack |
| `python3 tools/orderrelay.py upgrade --from <older archive>` | Update of a filled database | An archive of an older release |

Results of the last run are in [verification](verification.md), measurements in [performance](performance.md).

## Levels

- **Addon tests** ([`tests/`](../addons/order_relay/tests)) use real Odoo and PostgreSQL. The store is replaced by
  [`fake_store.py`](../addons/order_relay/tests/fake_store.py), which behaves like the REST API and can fail in many ways.
  [`test_concurrency.py`](../addons/order_relay/tests/test_concurrency.py) commits for real and lets transactions race.
- **Tool tests** ([`tests/tools/`](../tests/tools)) check the processor limits and the waiting in `tools/orderrelay.py`. They need only
  Python: `python3 -m unittest discover -s tests/tools`.
- **Live checks** ([`tools/live/`](../tools/live)) use real WooCommerce, its own notifications, TLS and Odoo's scheduled worker.
- **Browser tests** ([`tests/e2e/`](../tests/e2e)) use Chromium on the live systems, for each role, wide and narrow.

## Rules that keep the result honest

- `make test` counts the test methods in the source and fails if fewer ran. A test class that is not scheduled is an error.
- `make verify` reads the list of live scenarios from the scripts and fails if one was not started.
- Browser tests fail on any console error that the test does not expect. Skipped tests count as failures.
- Writes to the store are counted by the store, not by Odoo.
- Nothing is retried until it passes. One scenario starts again if its own condition was missed: Odoo has to die *during* an
  update, and the database shows whether it did.

## Use of the machine

The heavy parts of `make verify` run one after the other. Every service with real work has a limit for memory and processor, the
database of the addon tests may use 2 GB of memory, and one measurement takes at most 1,000 orders. `verify`, `workload`, `load` and
`package` refuse to start with less than 3 GB of free memory or 8 GB of free disk. Disk speed is not limited: on a shared disk, a slowed container can hold up the others. Start only one of these
commands at a time.

The processor limits follow the number of processors Docker has. To leave more for other work, set the most that one service may
use, for example `ORDERRELAY_CPUS=1.5 make verify`. `make doctor` shows the value in use.

Nothing waits without an end. A test group or scenario is stopped after 20 minutes and any other step after an hour, and both count
as failed.

## Break the store yourself

```bash
python3 tools/orderrelay.py verify --keep
python3 tools/orderrelay.py failures
python3 tools/orderrelay.py --mode test remove
```

The first command leaves the test stack running, the second repeats only the failure scenarios. A
[plugin](../deploy/store/mu-plugins/orderrelay-faults.php) in the *test* store refuses, delays, cuts or replaces answers. A fault
is a file on a private Docker volume that names one order. No web request can create one, and outside the test stack the
plugin does nothing.

The worker is killed with `SIGKILL`, and the check waits for the real lease of 120 seconds. Odoo starts timed work with a
precision of one minute, so this part takes several minutes.

## Update from an older release

`upgrade` installs the older archive, creates orders in every state with that code, updates the database to this version, and
compares state, sale, transfers, problems, dates and history of each order. Then it continues to work on the old data: it adds a
mapping, imports, delivers, and solves an old conflict.

## Continuous integration

[`ci.yml`](../.github/workflows/ci.yml) runs `make lint`, `make test` and `make verify` on every push and pull request.

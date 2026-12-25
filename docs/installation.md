# Installation and configuration

- [Demo on one machine](#demo-on-one-machine): both systems, connected, with sample data
- [In an existing Odoo](#in-an-existing-odoo): the addon only

## Demo on one machine

Needs Linux, Docker with Compose v2, Python 3.10 or newer, Git, about 3 GB of free memory and 8 GB of disk. Nothing else is
installed on the machine.

```bash
make doctor        # read-only check
make demo          # first start: downloads the images, then 2 to 4 minutes
make credentials   # addresses and generated sign-in details
```

Without Make, `python3 tools/orderrelay.py <command>` does the same.

Each copy of the project gets its own Compose project, network, volumes, ports, certificates and secrets. The name contains a
hash of the folder's path, so several copies can run side by side. Ports 28069 and 28080 are used if they are free,
otherwise the next free ones. Everything listens on `127.0.0.1` only, and the containers have no route to the internet.

`make stop` keeps the data. `make remove` deletes this copy's containers, volumes and secrets.

### What the demo sets up

- WordPress with WooCommerce, a small catalogue, one synthetic buyer, no payment gateway and no outgoing mail
- an API user in the store that may read and edit orders and nothing else
- webhooks for `order.created` and `order.updated`, sent by WooCommerce's own scheduler
- Odoo with one company, one warehouse, mapped products and one person per role
- TLS between both systems with a certificate authority that exists only in this folder

## In an existing Odoo

Needs Odoo 19.0 with **Sales** and **Inventory**. Tested with the Community edition only. Try
it on a copy of the database first.

1. Copy `addons/order_relay` into a folder of your `addons_path`, restart Odoo, update the app list and install
   **OrderRelay for WooCommerce**.
2. Create a user for the integration. Give it only the group **OrderRelay integration (technical)** and the store's company.
   Every automatic action runs with this user's rights.
3. In WooCommerce, create a REST API key (**WooCommerce, Settings, Advanced, REST API**) with read and write permission for
   a user who may edit orders. A role limited to orders is safer than an administrator;
   [`bootstrap.php`](../deploy/store/bootstrap.php) shows one.
4. In Odoo, open **OrderRelay, Configuration, Stores** and create the store. Enter the address, key, secret and a webhook
   secret of your choice. Saved secrets are never shown again.
5. In WooCommerce, create two active webhooks (**Settings, Advanced, Webhooks**), topics **Order created** and **Order
   updated**, API version WP REST API v3, with the webhook secret and this delivery address: your Odoo address followed by
   the **webhook path** on the store form.
6. Map the products and customers. Customer `0` stands for all guest orders.
7. Give people the role **Viewer**, **Operator** or **Supervisor**.
8. Open **Order Exceptions** and click **Check store now**. Orders of the last seven days that are missing in Odoo appear in
   the queue. Nothing is imported before you approve it.

Both systems need public or privately trusted certificates. For a private certificate authority, enter its path on the Odoo
server in **CA bundle path**. Odoo needs at least one cron worker. With `--max-cron-threads=3`
imports, store updates and store checks do not wait for each other.

## Store settings

| Setting | Default | Meaning |
| --- | --- | --- |
| When stock is short | Hold for review | Or import and let the transfer wait for stock. With **Hold for review** the import reserves the goods itself, whatever the warehouse is set to do |
| Pricelist | – | Only if the store sells in another currency than the company's |
| Check every | 30 minutes | Pause between scheduled store checks |
| Overlap | 10 minutes | How far each check reaches back before the last finished one |
| Orders per page | 50 | 1 to 100 |
| First check looks back | 7 days | 1 to 90 |
| Attempts | 6 | Tries before a person is asked |
| First pause | 15 seconds | Doubles after each failure, at most 15 minutes, plus a random part |

The code and the company cannot change after the first order, because they are part of each sale's reference.

## Update

```bash
odoo -d <database> -u order_relay --stop-after-init
```

Back up the database first. Version 1.1 moves open problems into their own table and keeps their age. See the
[changelog](../CHANGELOG.md) and how the update was [tested](testing.md#update-from-an-older-release).

## Removal

Uninstalling the addon removes its own tables, including mappings, history and the link between store orders and sales.
Sales and transfers stay. Disable the webhooks in WooCommerce first.

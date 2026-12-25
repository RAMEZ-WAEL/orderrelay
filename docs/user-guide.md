# User guide

For people who work with orders. Setup is described in [installation](installation.md).

## Who does what

| Role | Can | Demo user |
| --- | --- | --- |
| Viewer | Look at orders, problems and history | `viewer` |
| Operator | Also check the store, preview and approve imports, retry a store update, ask for a mapping | `operator` |
| Supervisor | Also add mappings, link an existing sale, close an order | `supervisor` |
| Warehouse user | Validates transfers in Odoo Inventory as always. Needs no OrderRelay role | `warehouse` |
| Administrator | Also connects stores and enters credentials | `admin` |

Most orders need nobody. They are imported, reserved, delivered and reported to the store. This guide is about the others.

## Order Exceptions

![Order Exceptions with an order that has two problems](images/exceptions-two-problems.png)

- **Top left:** how many orders need review, and the one that has waited longest. Next to it, orders in fulfillment,
  waiting for a store update, and completed. Every number opens its list.
- **Top right:** each store with its last check. **Check store now** compares the store's recent orders with Odoo.
- **Left:** the queue, oldest first. Search by order, SKU or sale, or choose one reason.
- **Right:** the selected order. What is wrong, what to do, the quantities on both sides, the documents and the history.

Signs next to a reason:

| Sign | Meaning |
| --- | --- |
| Triangle | Both sides disagree |
| Cross | The order could not be processed |
| Pause | The import stopped |
| Arrow | Ready to import |

**+1 more** means that the order has another problem. The screen shows the one to solve first and lists the rest below it.
Each problem disappears only when it is solved itself.

With the keyboard, the arrow keys move through the queue and Enter opens an order. On a phone, **Back to queue** or Escape returns.

## Import an order

1. Select the order and click **Preview import**. OrderRelay reads the store again and shows the sale it would create, the
   quantities, and the free stock before and after. Nothing is changed.
2. Click **Approve import**. The store is read once more. If anything differs from the preview, nothing is imported and you
   are asked to preview again. A preview is valid for 15 minutes.

The order arrives as a confirmed sale with a reserved transfer.

## Reasons and what to do

| Reason | What to do |
| --- | --- |
| **Missing in Odoo** | Preview and approve the import |
| **Product not mapped**, **Customer not mapped** | Supervisor: choose the Odoo record and click **Save mapping**. Operator: click **Request mapping** |
| **Not enough stock** | Receive or count stock, then preview again |
| **Possible existing sale** | Supervisor: check it and click **Link existing sale**. It must match the store order exactly, including the customer |
| **Quantity not supported**, **Totals do not agree** | Correct the order in the store, then preview again |
| **Charges or refunds not supported**, **Currency not supported** | Handle the order by hand. A supervisor then clicks **Close order** and gives a reason |
| **Store status conflict**, **Changed in the store**, **Completed before delivery** | Decide with the customer, correct the sale or the store order, then **Check again** |
| **Product cannot be fulfilled**, **Refused by Odoo** | Correct the Odoo record named in the explanation, then preview again |
| **Processing error** | **Check again**. If it returns, ask your administrator to look at the Odoo log |
| **Delivery does not match** | Create or correct the transfer, then **Check again** |
| **Store not updated** | Look at the store order, then **Retry store update** |
| **Not found in the store**, **Unreadable store order**, **Store could not be read** | Look at the order in the store. When it is readable again, **Check again** |

**Close order** ends the automation for this order. The sale, the stock and the store stay as they are. If the store order
changes later, it returns to review.

**If the customer of a store order changed** after the import, the reason is **Changed in the store** and the explanation names the
new store customer. Cancel the sale, set it back to quotation, choose the right customer, make sure that
prices and taxes are still those of the store order, confirm it, and click **Check again**. If it
is the same company with a new store account, a supervisor adds a customer mapping for that account instead.

## Deliver

Validate the transfer in **Inventory**. After the last unit is delivered, OrderRelay sets the store order to completed. A
partial delivery with a backorder leaves the store order open until the backorder is delivered.

## Other screens

- **Store Orders:** every order OrderRelay knows, with filters and the full record.
- **Activity:** notifications and store checks, with attempts and errors.
- **Configuration:** stores, product mappings and customer mappings.

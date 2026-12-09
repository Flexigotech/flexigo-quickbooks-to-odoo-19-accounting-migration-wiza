# QuickBooks to Odoo Migration Wizard — User Guide

Wizard-driven toolkit for QuickBooks → Odoo 18 cutover migrations

## Installation
1. Download the module and add it to your Odoo addons path (or deploy via Odoo.sh).
2. Update the Apps list and install the module from the Apps menu.
3. Open the module menu from the main navigation to get started.

## Getting started
The module provides the following capabilities:
- Monetization tier
- 1. Context and Problem
- 1.1 What is Happening Now (without the app)
- 1.2 Consequences of Doing Nothing (or doing it ad-hoc)
- 1.3 Source-System Context (QuickBooks, as of 2026)
- 1.4 Why Odoo-Native (vs external ETL)
- 2. Target Client and Users
- 2.1 Company Profile
- 2.2 User Roles
- 2.3 Primary Buyer & Decision Driver
- 3. Product Objectives
- 4. Full Functional Scope (no MVP, no phases)

## Open documents and currencies (1.1.8)
- Open estimates (Pending or Accepted in QuickBooks, not yet converted into an invoice) are loaded as quotations
  in Sales. Confirm them in Odoo when the customer orders.
- Open purchase orders are loaded in Purchase. One with nothing billed yet is confirmed, so Odoo waits for the
  goods. One that is partly billed stays a request for quotation: check its quantities, then confirm it.
- Closed, rejected or converted estimates and closed purchase orders stay in QuickBooks.
- Each keeps its customer or vendor, currency, lines, discount, the tax its tax code became, and its memo.
  In the US edition a taxable line (TAX) takes the tax of the document's sales tax code; if that code became no
  tax of Odoo, the product's taxes; with no sales tax on the document (an exempt customer), none. Outside the US,
  a line whose tax code has rates but became no tax of Odoo (reverse charge, compound, 0 % GST-free) stops its
  document: map the code in the mapping set of the project and load again (1.1.9). A tax of Odoo is of one use: a
  code with rates on sales and on purchases is mapped once by its name and once by its Id, to a sales tax and to a
  purchase tax, or once to a tax of no use (1.1.10).
  A line of an item that was not loaded, or a purchase order line on an account with no item, is reported in the
  load log: create that document by hand.
- With multicurrency on in QuickBooks, its exchange rates at the cut-off date become rates of your company. A currency used by an open
  invoice, bill, credit note, estimate or purchase order is activated. A rate your company already has for that day
  is kept.
- Loading again creates nothing twice and changes nothing you edited in Odoo.

## Employees and hours (1.1.11)
- With the Employees app installed, the employees of QuickBooks (active and inactive) become employees of your
  company, with their work email, phones and hourly cost. One that is inactive or released is archived. An employee
  your company already has with the same work email is used, not created twice. Social security number, birth
  date, gender and home address stay in QuickBooks.
- With the Timesheets app installed, every time activity of QuickBooks becomes a timesheet: same day, description
  and hours (hours and minutes, or start and end time less the break). It goes on a project of its customer (one per
  customer, created once) or, with no customer, on the project «QuickBooks time». Odoo costs it at the employee's
  hourly cost. The time of a vendor (a contractor) goes to an employee with the vendor's name. The hours of an
  employee who is released or inactive are loaded as well, and the employee stays archived.
- The time of an «Other» name of QuickBooks (neither employee nor vendor) is not loaded: the load log names each one.
  Enter it in Odoo by hand, or change it to an employee or vendor in QuickBooks before the migration.
- Without Employees or Timesheets, the load log says once how many employees or time activities were not loaded.
  Install the app and load again: they come then.
- QuickBooks' billable status and hourly rate are not carried: a timesheet of Odoo is billed from a sales order.

## History of the last months (1.1.12)
- Off by default. On the QuickBooks connection, «Months of history» says how many months back to bring (0: none).
- With N months, Extract also reads the invoices, sales receipts, payments, bills, expenses, bill payments, journal
  entries, deposits and transfers dated in the last N months, and the attachments of QuickBooks. Load makes them
  cancelled documents of Odoo: customer invoices, vendor bills (or refunds) with their lines, and journal entries of their
  accounts, each with its customer or vendor, date, currency and memo, and its attachments (a note as a message).
- They are for reference and are cancelled: Odoo refuses to post them, also after a reset to draft. Their amounts
  are already in the opening entry at the cut-off date, so your balances and the reconciliation are the same with or
  without history. Being cancelled, not draft, they do not stop the lock dates: you can lock the period before the
  migration (in the Cancelled filter of Accounting you find them).
- Their taxes come as in the open estimates and purchase orders: in the US edition, the tax of the transaction; a
  tax code that became no tax of Odoo stops the document, and the load log says to map it and load again.
- An attachment on a customer, vendor or item, or on a transaction older than the months asked for, is not loaded.
- Loading again creates nothing twice and downloads no file again.

## Support
90 days of free support are included with your purchase.
Email comercial@flexigotech.com with your Odoo version and a short description — response within 1 business day.

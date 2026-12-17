## 20.0.1.1.18 (2026-12-17)
- The class split of an open item never passes 100 % in an analytic plan: a line with a negative amount and no
  class (a refund on the invoice), or a discount of a class bigger than the lines of that class, used to give the
  other class 133 % or 200 % of what is open. Each class nets its lines and discounts; one that nets to zero or
  less takes no share and lowers the others alike, as a discount with no class does.

## 20.0.1.1.17 (2026-12-17)
- The open invoices, bills and credit notes keep their QuickBooks class and location (department) in the opening entry:
  their line carries them as analytic distribution, so the receivables and payables by class or location add up in
  Odoo. A class of the whole document is all of it; classes of its lines take their share of what the lines add up to (a
  discount of a class lowers it); a class or location marked Do Not Migrate is left out. With classes and locations
  mapped to the same analytic plan, the item would count twice in it: the load says so and makes no opening entry.

## 20.0.1.1.16 (2026-12-10)
- No Live Preview button on the App Store page for now: the public FlexigoTech demo does not have this module yet,
  so the button opened an action the demo does not have.
- Tests: the tests of the employees and their hours (test_17, test_18) run in the gate with Timesheets installed,
  through a test-only module outside the module folder (test_bridges/flexigo_quickbooks_hr_test_bridge, not
  published: the App Store and Odoo.sh only read the modules at the top of the repository). Nothing changes in use.

## 20.0.1.1.15 (2026-12-10)
- App Store page: the module is free and its only payment is the FlexigoTech Cloud subscription, with a 14-day free trial (no more one-off payment or 9 EUR). No change in the module itself.

# Changelog — QuickBooks to Odoo Migration Wizard

## 20.0.1.1.14 (unreleased)
- Support mail comercial@flexigotech.com in the manifest, the App Store page and the README (they said flexigobe.com).
- The App Store page says every purchase includes 2 months of support (install, set up and get it working, by
  email and video call), and that support for the service stays included while you are subscribed.

## 20.0.1.1.13 (unreleased)
- The top of the App Store page says the history of the last months comes as cancelled documents, as it does since
  1.1.12 (it still said draft).
- What the connector links itself (a history document, the opening entry, the hours of a released employee, a record
  of Odoo a QuickBooks record is mapped to) says which load made it (Loaded by on the link), as what the engine creates.
- The App Store page no longer puts a price on the module: it is free since 1.1.7 and works with a FlexigoTech Cloud
  subscription (it still said 9 EUR once per Odoo version, a one-off payment).

## 20.0.1.1.12 (unreleased)
- Optional history: «Months of history» on the QuickBooks connection (0 by default: nothing changes). With N months,
  the invoices, sales receipts, payments, bills, expenses (Purchase), bill payments, journal entries, deposits and
  transfers of QuickBooks of the last N months come as cancelled documents of Odoo: customer invoices, vendor bills (a
  refund for an expense credit) with their lines, products, accounts and taxes, and journal entries of their accounts,
  with their customer or vendor, date, currency and memo. Their attachments come as files of their documents (a note
  as a message).
- They are cancelled and cannot be posted: their amounts are already in the opening entry at the cut-off, so the
  balances, the open items and the reconciliation are the same with or without history. Cancelled, not draft, so the
  lock dates of the period before the migration can be set (Odoo refuses a lock date with drafts in the period).
- Their lines take the taxes as the open estimates and purchase orders do: in the US edition (TAX or NON on the line)
  the tax of the transaction (TxnTaxDetail), so their totals are the ones of QuickBooks; a tax code with rates that
  became no tax of Odoo stops the document and the load log says to map it. Loading again creates and
  downloads nothing twice.

## 20.0.1.1.11 (unreleased)
- The employees of QuickBooks become employees of Odoo when Employees is installed (work email, phones, hourly cost;
  archived when inactive or released; one with the same work email is used, not created twice).
- The time activities of QuickBooks become timesheets when Timesheets is installed: day, description and hours, on a
  project of their customer (or «QuickBooks time»), costed at the employee's hourly cost. A vendor's time goes to an
  employee with the vendor's name. The hours of an employee who is released or inactive are loaded too (the employee
  stays archived); the time of an «Other» name of QuickBooks, who is neither employee nor vendor, is not loaded and
  the load log says so.
- Without Employees or Timesheets, the load log says once how many were not loaded; loading again after installing
  them brings them. Loading again creates nothing twice.

## 20.0.1.1.10 (unreleased)
- A tax code with rates on sales and on purchases that has to be mapped by hand (Australia's GST free, for example)
  is mapped for each use: a tax of Odoo is of one use, so map the code once by its name and once by its Id, to a
  sales tax and to a purchase tax (or once to a tax of no use). A side with no mapping of its use becomes a tax by
  its rates when it can. In 1.1.9 the code took one tax for one side, and the documents of the other side stopped
  for ever. The load log now says which use is missing.
- A US estimate or purchase order with no sales tax (TotalTax 0) has no tax also when TAX is mapped by hand.

## 20.0.1.1.9 (unreleased)
- An estimate or purchase order line whose tax code has rates but became no tax of Odoo (a reverse charge,
  foreign or compound code, or Australia's 0 % GST-free and export, which are mapped by hand) is not loaded and
  the load log says which code to map; once it is mapped, loading again brings it. In 1.1.8 the line took its
  product's taxes, so the total was higher than QuickBooks'. A tax code with no rates on that side is no tax.
- A US estimate or purchase order with no sales tax (TotalTax 0, an exempt customer) has no tax on its lines.

## 20.0.1.1.8 (unreleased)
- A US estimate or purchase order (automated sales tax: each line only says TAX or NON) keeps its sales tax: a taxable
  line takes the tax the tax code of the transaction became (TxnTaxDetail), so its total is QuickBooks'. A line whose
  tax code became no tax of Odoo keeps its product's taxes.
- A QuickBooks Online company without multicurrency is not asked for exchange rates.
- Open estimates (Pending or Accepted, not converted into an invoice) become quotations of Odoo, and open purchase
  orders become purchase orders: confirmed when nothing of them is billed yet, a request for quotation when part is.
  Each keeps its customer or vendor, currency, lines (product, quantity, unit price, discount, the tax its tax code
  became), notes and memo. Closed, rejected or converted ones stay in QuickBooks. Loading again changes nothing.
- The exchange rates of QuickBooks at the cut-off date become rates of the company, for the currencies active in Odoo
  or used by an open invoice, bill, credit note, estimate or purchase order. A rate the company already has that day
  is kept.
- An open item in a currency that is not active in Odoo now activates it and goes into the opening entry. Before, it
  was left out with a warning.

## 20.0.1.1.7
- Free: the only payment is the FlexigoTech Cloud subscription.

## 20.0.1.1.6 (unreleased)
- A US company with the chart of accounts Odoo gives it loads again: in Odoo 19 and 20 that is the chart us
  (l10n_us_account, installed with Accounting), which 1.1.5 took for another country's and stopped the load.
- A tax that includes the price is never taken for a QuickBooks rate (its rates are on the amount without tax):
  a new tax is made instead.

## 20.0.1.1.5 (unreleased)
- A QuickBooks Online company of another edition, localization or home currency than the company of the project now
  stops the load before anything is loaded (the run fails and says why; load again once the company is the right
  one). Before, the check was only one more error line and taxes, customers and items were loaded anyway.
- Two rates of the same percentage in one tax code (India's GST 18 = CGST 9 + SGST 9, a county and a city rate) are
  two taxes of the group: before, the second rate took the tax of the first and the group charged half.
- The tax of the localization is never guessed: a tax another rate already became is not taken again, and with
  several taxes of the localization of that use and percentage (Canada's 7 % PST of British Columbia and of Manitoba,
  Australia's 0 % GST-free and export) the company's default one is taken, else the load names them and asks to map
  the code. A compound rate (on the amount plus another tax) is mapped by hand too.
- An agency that tracks its sales and its purchases on the same account is one Tax line of the reconciliation;
  the charts xi (Northern Ireland) and in_sch3 count as l10n_uk and l10n_in.

## 20.0.1.1.4 (unreleased)
- Every edition of QuickBooks Online (US, Canada, UK, Australia, France, India…). Extract reads the company
  (CompanyInfo: its country; Preferences: its home currency), the tax agencies (TaxAgency) and the tax rates
  (TaxRate) with the tax codes. Load says first when the edition is of another country than the company of the
  project, when the company does not have the chart of accounts of that country's localization (l10n_us, l10n_ca,
  l10n_uk, l10n_au, l10n_fr, l10n_in), or when the home currency is another one.
- A tax code of QuickBooks becomes the taxes of Odoo of its sales and purchase rates: a tax of the localization with
  the same use and percentage when the company has one, else a new tax «QuickBooks <rate>» that posts to the
  account its agency tracks that tax on; several rates make a group. A tax code mapped by the user in the mapping
  set (Tax Code) keeps that tax. Reverse charge and foreign tax rates are not guessed: the load says to map them.
  Tax codes with no rates (TAX and NON of the automated sales tax of the US edition) are only mapped, as before.
- Items get the taxes of their sales and purchase tax codes; a customer whose default tax code is another sales tax
  than the company's default gets the fiscal position of the localization that maps one to the other, if there is one.
- The reconciliation has a Tax line per agency and side (sales, purchases): QuickBooks' balance of the account the
  agency tracks the tax on, against Odoo's balance at the cut-off of the accounts its taxes post to.
- Odoo 17 and 18: a Trial Balance or an Inventory Valuation Summary in another currency than the company's said
  «got multiple values for argument 'source'» instead of the message; it now says which currency it is in.

## 20.0.1.1.3 (unreleased)
- Inactive accounts, customers, vendors, items, payment terms, classes and departments of QuickBooks Online are
  extracted too (QuickBooks only gives the inactive ones when asked) and loaded archived. Before, an inactive account
  with a balance in the Trial Balance, or an inactive customer or vendor with an open invoice or bill, stopped the
  opening entry and mapping them did not help; now the opening posts on them and ties out. An inactive account,
  class, department or date-driven term that nobody mapped stays out without an error: if the Trial Balance needs
  the account, it says so. Inactive tax codes are not asked for (a tax code is only mapped).

## 20.0.1.1.2 (unreleased)
- A signed reconciliation line whose figures change afterwards (its amounts, tolerance or account, edited by hand or
  brought by a new load) is no longer signed: the reviewer signs it again. The same figures, the name of the account
  or the notes keep the signature. Duplicating a signed line gives an unsigned copy instead of an access error.

## 20.0.1.1.1 (unreleased)
- QuickBooks Desktop: a File Upload connection takes the IIF export of the lists (File > Utilities > Export > Lists to
  IIF Files). Test Connection says how many accounts, classes, customers, vendors and items Extract reads from it,
  which lists of the file it does not read, or why the file cannot be read; Extract and Load bring them like those of
  QuickBooks Online. The opening entry, the open items and the stock come only from QuickBooks Online.
- A 429 or 5xx of QuickBooks Online is asked again up to 3 times (Retry-After, at most 10 seconds) before the run
  stops as Failed, which keeps what it extracted and goes on from that page.
- A connection made before 1.1.0 renews its access token once with the refresh token when QuickBooks answers 401,
  stores the new tokens encrypted and asks again; if Intuit does not renew it, it says to connect again.
- QuickBooks Migration / Reviewer signs off the reconciliation (Sign Off); other internal users only read it, and a
  Migration Manager edits a line but cannot write who signed it or when.
- Migration > Staging shows what Extract brought before Load writes anything, and a Migration Manager
  deletes the staging of a loaded project (Delete Staging), with the personal data of customers and vendors in it.
  Staging rows and the links of what was loaded are not deleted one by one (a deleted link would load that record
  twice).
- A file that is no IIF export (a picture, an archive, a PDF) is told as such by Test Connection and Extract.
- The README says only what the module does (it promised a dry-run mode, delta sync, a Refresh Token button, PII
  redaction and a rollback that do not exist).

## 20.0.1.1.0 (unreleased)
- First Odoo 20.0 release, ported from 19.0.1.1.0 with the same features. Needs FlexigoTech Migration Base 20.0.1.1.0 (its
  migration engine). Access rights and the company rules are rows of `security/ir.access.csv`; the stock at the cut-off is
  moved with the Odoo 20 unit field of stock moves; the encryption key reads the database secret with Odoo 20's
  `ir.config_parameter.get_str`.

## 19.0.1.1.0 (unreleased)
- An account the user maps follows the mapping: changing the mapping after a load (or mapping again an account deleted
  in Odoo after a load) is the account of the opening of the next load. The opening entry and the stock at the cut-off
  are made once per company: another migration project of the same company says so and posts nothing.
- The listing says what the module does: a one-time move of QuickBooks Online into Odoo at a cut-off date, not a sync.
- New QuickBooks Online connections go through FlexigoTech Cloud, which needs its trial or subscription (Settings >
  FlexigoTech Cloud): the client ID and secret of your Intuit app go to its vault with your consent and never stay in
  Odoo, every call to QuickBooks passes through it, and the authorization code is exchanged there, so no QuickBooks
  token reaches Odoo. Without the service nothing is sent and nothing in Odoo is deleted.
- Connections made before 1.1.0 keep working exactly as bought ("Direct"): the OAuth from Odoo, "Test Connection" and
  their tokens encrypted in Odoo. A connection's route never changes, and only an administrator deletes a direct one.
- Upgrading: put `flexigotech_cloud` in the same addons path, restart and update the module (Apps > Upgrade, or
  `-u flexigo_quickbooks_to_odoo_19_accounting_migration_wiza`); restarting without updating does not load it.
- A copy of the database (neutralized) forgets the QuickBooks tokens; uninstalling deletes the Intuit apps kept in
  FlexigoTech Cloud. New connections default to QuickBooks API minor version 75.
- Extraction into the migration staging, page by page through FlexigoTech Cloud, by the engine of the Migration Base
  (Extract on a migration run): accounts, tax codes, terms, classes, departments, customers, vendors, items, open
  invoices and open bills, and the Trial Balance to the day of the extraction. If FlexigoTech Cloud stops answering or
  the service ends, the run pauses where it was and goes on by itself; the staging is never deleted. A connection made
  before 1.1.0 says that extracting needs a new connection through FlexigoTech Cloud. The Intuit app and the sandbox of
  a connection already saved in FlexigoTech Cloud no longer change (create a new connection instead).
- The unused report client (it sent `as_of_date`, which QuickBooks Online reports do not take) and the query helper
  that never ended are gone.
- Load of the master data from the staging into Odoo (Load on a migration run), in the company of the project and
  archived when inactive in QuickBooks; loading again updates the same records and never creates again what you
  deleted. Accounts are mapped to your chart (an Account Type value of the project's mapping set, else the account
  number) and only created when the mapping gives the code of a new one; customers and vendors become partners,
  inventory, non-inventory and service items products (with their income and expense accounts once those are
  loaded), terms with due days payment terms (with their early payment discount), and classes and departments
  analytic accounts in the plan of the dimension mapping. A tax code is never created as a tax; date-driven terms
  and unmapped accounts, classes and departments are listed in the run instead of being guessed.
- The Trial Balance becomes ONE posted opening entry at its end date, in the first general journal of the company
  (the one Odoo's own opening entry takes): one line per account with its balance (accounts grouped in sections of
  the report included; section totals are not counted), and the receivable and payable
  accounts one line per open invoice or bill (customer or vendor, its number as label, due date and open balance, in
  its own currency when it has another), so you match them with payments in Odoo; no invoice or bill is created, so
  no tax or income is counted twice. A Trial Balance that does not balance creates nothing, and loading again
  duplicates nothing. Then Odoo's balance at that date is compared with QuickBooks', account by account, and each
  receivable and payable account with its open items, in the reconciliation of the project: a difference of more
  than 0.01 blocks Reconciled.
- Unapplied credit memos and vendor credits are open items of the opening entry too, with the opposite sign (a credit
  on the receivables, a debit on the payables), with their customer or vendor and in their own currency at their
  exchange rate, so the receivables and payables tie-outs match QuickBooks. Every credit memo and vendor credit is
  extracted (QuickBooks cannot be asked for only the open ones); the fully applied ones give no line.
- The stock at the cut-off: QuickBooks' Inventory Valuation Summary at the date of the Trial Balance (extracted with
  it) gives the quantity and the asset value of each inventory item, and they go into the main warehouse of the
  company of the project, on the products the items became, valued at QuickBooks' value (its cost is the value over
  the quantity). They come from a location of their own, "QuickBooks opening stock", with no valuation account, so no
  stock valuation entry is made, in perpetual or periodic valuation: the inventory account keeps the balance of the
  opening entry, and Odoo's stock closing finds nothing to post. An item that is not loaded as a storable product, or
  below zero, is listed and no stock is loaded; loading again moves nothing twice and does not put back the purchase
  cost of the items. Odoo's value against QuickBooks', item by item, goes to the reconciliation (Inventory): a
  difference of more than 0.01 blocks Reconciled. The names of the report's columns (Qty, Asset Value) are not yet
  checked against a QuickBooks sandbox.

## 19.0.1.0.7 (2026-11-07)
- App Store listing: the manifest no longer links to an external website (its description gave a web address for service enquiries; now the e-mail) and the page links only to the support e-mail and to FlexigoTech apps on Odoo Apps (Odoo Apps vendor guidelines). No functional change.

## 19.0.1.0.6 (2026-11-07)
- Only a Migration Manager creates, edits and deletes the QuickBooks object catalogue, staging rows, value
  mappings and Class/Location maps; every other internal user reads them. Before, any internal user could
  change or delete them, while the connection was already for Migration Managers only.

## 19.0.1.0.5 (2026-11-05)
- Each QuickBooks connection and staging row stays in its company: a Migration Manager of another company no longer
  sees a connection, starts its authorization or writes its company and tokens (there were no company rules).
- An odd refresh-token lifetime from QuickBooks shows the error page instead of a server error.
- "Test Connection" only shows on QuickBooks Online connections.
- A Migration Manager who is not an administrator is told to ask one for the Client Secret, which only administrators see.

## 19.0.1.0.4 (2026-10-23)
- QuickBooks Online can be connected from Odoo. The connection form has the Client ID and Secret, the Redirect URI
  to register in Intuit and a "Connect to QuickBooks Online" button. Before, the form had no such fields, the
  authorization and its return failed with an error, the return looked for the company under the wrong name and
  the code exchange did not send the redirect URI.
- The authorization uses a random state checked on return, and errors show a page that says what went wrong.
- Sandbox connections go to the QuickBooks Online sandbox (they went to hosts that are not QuickBooks Online).
- Only members of the Migration Manager group manage connections; an administrator needs that group too.

## 19.0.1.0.3 (2026-10-23)
- Security: the QuickBooks OAuth client secret and tokens are really encrypted now. Without the
  MIGRATION_ENCRYPTION_KEY environment variable the key used to be a fixed text that is not a valid Fernet key, so
  the encryption failed and the value was stored as it came; the OAuth callback also stored the tokens as they came.
  The key is now MIGRATION_ENCRYPTION_KEY when it is a valid Fernet key, otherwise one derived from the database
  secret, and the upgrade encrypts what was stored in plain text.
- Security: only the administrator reads those fields, and only Migration Managers change, delete or use a QuickBooks
  connection: refreshing the token, testing the connection and the OAuth callback (until now every internal user
  could). Both keys decrypt, so setting MIGRATION_ENCRYPTION_KEY later loses nothing; credentials that no key opens
  (a duplicated database, a changed variable) raise an error asking to enter them again instead of being sent.

## 19.0.1.0.2 (2026-09-15)
- Maintained release: quality, compatibility and store-listing updates.
- Validated on Odoo.sh (install, CRUD and smoke tests).

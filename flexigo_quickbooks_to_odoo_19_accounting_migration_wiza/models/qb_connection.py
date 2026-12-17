# -*- coding: utf-8 -*-
import base64
import csv
import hashlib
import json
import logging
import os
import requests
import time as clock
from datetime import datetime, time, timedelta
from urllib.parse import urlparse

from dateutil.relativedelta import relativedelta
from odoo import Command, models, fields, api, _
from odoo.exceptions import AccessError, RedirectWarning, UserError

from ..lib.qbdt_export_parser import IIF_LISTS, decode, iif_records

_logger = logging.getLogger(__name__)

# BW plan §2.2-2.6 (17.0.1.1.0, ported from 19.0.1.1.0): FlexigoTech Cloud keeps the customer's Intuit app and its tokens, one vault entry per
# connection (quickbooks@<id>, quickbooks-test@<id> for the sandbox), and renews the access by itself.
FGT_MODULE = 'flexigo_quickbooks_to_odoo_19_accounting_migration_wiza'
FGT_PLATFORMS = ('quickbooks', 'quickbooks-test')
INTUIT_TOKEN_URL = 'https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer'
QBO_HOSTS = {False: 'https://quickbooks.api.intuit.com', True: 'https://sandbox-quickbooks.api.intuit.com'}
# BW step 4b: what the migration engine extracts, in load order (accounts before invoices). object_type of the staging:
# (QuickBooks entity, WHERE of its query, field of the name, field of the code). Then the Trial Balance report, staged as
# 'custom' (the staging has no type for a report). Intuit's query syntax and pages: developer.intuit.com/quickbooks-online/
# docs/learn/explore-the-quickbooks-online-api/data-queries (MAXRESULTS is 1000 at most; STARTPOSITION starts at 1).
# Cola 1416: a list entity made inactive is soft-deleted and its references stay (a balance of the Trial Balance, the
# customer of an open invoice), but «If you query and don't filter for "inactive" entities, the server only returns
# results for "active" entities» (…/learn/explore-the-quickbooks-online-api, «Doing soft deletes»): the lists ask for
# both, and what is inactive is loaded archived. A tax code is only mapped (never loaded): the inactive ones are not asked.
ACTIVE_TOO = 'Active IN (true, false)'
# Cola 1112, every edition: the company (CompanyInfo.Country, Preferences: TaxPrefs, CurrencyPrefs) is checked against
# the company and the localization of Odoo before anything is loaded; the tax agencies (TaxAgency, a Vendor with the
# accounts its tax is tracked on) and the tax rates (TaxRate: RateValue, AgencyRef, SpecialTaxType) are read for the tax
# codes (TaxCode: SalesTaxRateList, PurchaseTaxRateList), which become taxes of Odoo. Intuit's schema:
# github.com/intuit/QuickBooks-V3-Java-SDK, ipp-v3-java-data/src/main/xsd (Finance.xsd: CompanyInfo, Preferences,
# TaxRate, TaxCode; IntuitNamesTypes.xsd: TaxAgency); …/workflows/calculate-sales-tax/automated-sales-tax-for-non-us-locales.
QBO_ENTITIES = {
    'companyinfo': ('CompanyInfo', '', 'CompanyName', 'Country'),
    'preferences': ('Preferences', '', None, None),
    'account': ('Account', ACTIVE_TOO, 'FullyQualifiedName', 'AcctNum'),
    'taxagency': ('TaxAgency', '', 'DisplayName', None),
    'taxrate': ('TaxRate', '', 'Name', None),
    'taxcode': ('TaxCode', '', 'Name', None),
    'term': ('Term', ACTIVE_TOO, 'Name', None),
    'class': ('Class', ACTIVE_TOO, 'FullyQualifiedName', None),
    'location': ('Department', ACTIVE_TOO, 'FullyQualifiedName', None),
    'customer': ('Customer', ACTIVE_TOO, 'DisplayName', None),
    'vendor': ('Vendor', ACTIVE_TOO, 'DisplayName', None),
    # Cola 1119: the employees (IntuitNamesTypes.xsd, Employee), loaded when Odoo has Employees (hr)
    'employee': ('Employee', ACTIVE_TOO, 'DisplayName', 'EmployeeNumber'),
    'item': ('Item', ACTIVE_TOO, 'FullyQualifiedName', 'Sku'),
    # Cola 1116: the rates at the cut-off date (its WHERE is AsOfDate = today, as the Trial Balance); no Id: one a currency
    'exchangerate': ('ExchangeRate', None, 'SourceCurrencyCode', 'AsOfDate'),
    'invoice': ('Invoice', "Balance > '0'", 'CustomerRef', 'DocNumber'),   # open ones only
    # every credit note: what is left of it cannot be asked for (RemainingCredit is not filterable, VendorCredit.Balance
    # only in QBW: Finance.xsd); the opening skips the ones at 0
    'creditmemo': ('CreditMemo', '', 'CustomerRef', 'DocNumber'),
    'bill': ('Bill', "Balance > '0'", 'VendorRef', 'DocNumber'),
    'vendorcredit': ('VendorCredit', '', 'VendorRef', 'DocNumber'),
    # Cola 1116: every estimate and purchase order comes; the loader takes the open ones (QBO_ORDERS)
    'estimate': ('Estimate', '', 'CustomerRef', 'DocNumber'),
    'purchaseorder': ('PurchaseOrder', '', 'VendorRef', 'DocNumber'),
    # Cola 1119: every time activity (Finance.xsd, TimeActivity), the hours of an employee or a vendor, loaded as
    # timesheets when Odoo has Timesheets (hr_timesheet); after the customers, whose projects they go on
    'timeactivity': ('TimeActivity', '', 'EmployeeRef', 'TxnDate'),
}
# Cola 1115, the history (off unless the connection asks for some months): the transactions of QuickBooks of the last N
# months (TxnDate from that day on; Intuit's query has no OR, so the open invoices and bills are asked apart, as before)
# become CANCELLED documents of Odoo, which never post: their amounts are already in the Trial Balance of the opening
# entry at the cut-off, and posting them would count them twice (account.move._post refuses it); cancelled, not draft,
# so the lock dates of the period before the migration can be set (Odoo refuses them with drafts in the period).
# Then the attachments
# (Attachable: AttachableRef.EntityRef names the transaction) on their document. Finance.xsd of the Java SDK: Invoice,
# SalesReceipt, Payment, Bill, Purchase, BillPayment, JournalEntry, Deposit, Transfer, Attachable (TempDownloadUri,
# «can be directly downloaded by clients»); IntuitBaseTypes.xsd: AttachableRef, ReferenceType (value, name, type).
HISTORY_SINCE = 'TxnDate'
QBO_HISTORY = {
    'history_invoice': ('Invoice', HISTORY_SINCE, 'CustomerRef', 'DocNumber'),
    'salesreceipt': ('SalesReceipt', HISTORY_SINCE, 'CustomerRef', 'DocNumber'),
    'payment': ('Payment', HISTORY_SINCE, 'CustomerRef', 'PaymentRefNum'),
    'history_bill': ('Bill', HISTORY_SINCE, 'VendorRef', 'DocNumber'),
    'purchase': ('Purchase', HISTORY_SINCE, 'EntityRef', 'DocNumber'),
    'billpayment': ('BillPayment', HISTORY_SINCE, 'VendorRef', 'DocNumber'),
    'journalentry': ('JournalEntry', HISTORY_SINCE, 'DocNumber', 'DocNumber'),
    'deposit': ('Deposit', HISTORY_SINCE, 'DepositToAccountRef', 'DocNumber'),
    'transfer': ('Transfer', HISTORY_SINCE, 'FromAccountRef', 'TxnDate'),
    'attachable': ('Attachable', '', 'FileName', None),
}
# the documents with lines of items or accounts: (move type, partner type, its reference, tax side, item line)
QBO_HISTORY_DOCUMENTS = {
    'history_invoice': ('out_invoice', 'customer', 'CustomerRef', 'sale', 'SalesItemLineDetail'),
    'salesreceipt': ('out_invoice', 'customer', 'CustomerRef', 'sale', 'SalesItemLineDetail'),
    'history_bill': ('in_invoice', 'vendor', 'VendorRef', 'purchase', 'ItemBasedExpenseLineDetail'),
    'purchase': ('in_invoice', None, 'EntityRef', 'purchase', 'ItemBasedExpenseLineDetail'),
}
# the EntityRef.type of an attachment → the history document it goes on
QBO_HISTORY_TYPES = {QBO_HISTORY[key][0]: key for key in QBO_HISTORY if key != 'attachable'}
# the hosts a TempDownloadUri (or the download endpoint) may send the file from: Intuit's storage
QBO_FILE_HOSTS = ('.amazonaws.com', '.intuit.com')
TRIAL_BALANCE = 'custom'
# BW step 4b-2d: staged as 'custom' too, by its Header.ReportName (the reports of Intuit say it: QuickBooks-V3-DotNET-SDK,
# Test/Intuit.Ipp.Test/SDKV3Test/Services/QBO/Reports.cs), the stock at the cut-off; and the location it comes from.
INVENTORY_REPORT = 'InventoryValuationSummary'
OPENING_STOCK = 'QuickBooks opening stock'
QBO_PAGE = 1000
# A 429 (throttled) or 5xx of Intuit is asked again up to QBO_RETRIES times, waiting what its Retry-After says or 2, 4
# and 8 seconds, never more than QBO_RETRY_WAIT: then the run fails where it was and Extract goes on from that page.
QBO_RETRIES = 3
QBO_RETRY_WAIT = 10
# BW step 4b-2a, the type of an account the user creates: Intuit's AccountType (AccountTypeEnum, and the two
# AccountSubType values Odoo has a type of its own for) → account_type of Odoo. Intuit's schema:
# github.com/intuit/QuickBooks-V3-Java-SDK, ipp-v3-java-data/src/main/xsd/Finance.xsd (AccountTypeEnum,
# AccountSubTypeEnum); developer.intuit.com/quickbooks-online/docs/learn/learn-basic-bookkeeping/accounts.
QBO_ACCOUNT_TYPES = {
    'Bank': 'asset_cash',
    'Accounts Receivable': 'asset_receivable',
    'Other Current Asset': 'asset_current',
    'Fixed Asset': 'asset_fixed',
    'Other Asset': 'asset_non_current',
    'Accounts Payable': 'liability_payable',
    'Credit Card': 'liability_credit_card',
    'Other Current Liability': 'liability_current',
    'Long Term Liability': 'liability_non_current',
    'Equity': 'equity',
    'Income': 'income',
    'Other Income': 'income_other',
    'Cost of Goods Sold': 'expense_direct_cost',
    'Expense': 'expense',
    'Other Expense': 'expense',   # 17/18 have no expense_other
    'Non-Posting': 'off_balance',
}
QBO_ACCOUNT_SUBTYPES = {'PrepaidExpenses': 'asset_prepayments', 'Depreciation': 'expense_depreciation'}
# Item.Type (ItemTypeEnum of the same Finance.xsd) → product of Odoo; the other kinds (Category, Group, Assembly…)
# are no product and stay out.
QBO_ITEM_TYPES = {
    'Inventory': {'detailed_type': 'product'},
    'NonInventory': {'detailed_type': 'consu'},
    'Service': {'detailed_type': 'service'},
}
# BW step 4b-2b, the open items of the opening entry, by staging type: (partner type, its reference, the reference of
# its account, the Odoo type of that account, sign, the field of what is left open, its field in the home currency).
# Finance.xsd: Invoice and Bill (Balance, HomeBalance, DueDate, ARAccountRef, APAccountRef); 4b-2c, the credit notes
# with the opposite sign: CreditMemo (RemainingCredit, of a SalesTransaction like Invoice) and VendorCredit (Balance,
# of a PurchaseByVendor: no DueDate). Neither has a home amount of what is left: it goes at its ExchangeRate.
QBO_OPEN_ITEMS = {
    'invoice': ('customer', 'CustomerRef', 'ARAccountRef', 'asset_receivable', 1, 'Balance', 'HomeBalance'),
    'creditmemo': ('customer', 'CustomerRef', 'ARAccountRef', 'asset_receivable', -1, 'RemainingCredit', None),
    'bill': ('vendor', 'VendorRef', 'APAccountRef', 'liability_payable', -1, 'Balance', 'HomeBalance'),
    'vendorcredit': ('vendor', 'VendorRef', 'APAccountRef', 'liability_payable', 1, 'Balance', None),
}
# Cola 1116, what the customer still works on at the cut-off (Finance.xsd): an Estimate with TxnStatus Pending or Accepted
# and no LinkedTxn to its Invoice is a quotation of Odoo (draft: confirming would make deliveries and reserve stock the
# cut-off already counts); a PurchaseOrder with POStatus Open a purchase order, confirmed when nothing of it is billed
# yet (no LinkedTxn: the vendor has it, Odoo waits for the goods) and a request for quotation when part is (so nothing is
# billed twice). (model, partner type, its reference, tax side, the DetailType of an item line, the quantity field.)
QBO_ORDERS = {
    'estimate': ('sale.order', 'customer', 'CustomerRef', 'sale', 'SalesItemLineDetail', 'product_uom_qty'),
    'purchaseorder': ('purchase.order', 'vendor', 'VendorRef', 'purchase', 'ItemBasedExpenseLineDetail', 'product_qty'),
}
QBO_AGING = {'asset_receivable': 'ar_aging', 'liability_payable': 'ap_aging'}
RECONCILIATION_TOLERANCE = 0.01
# CompanyInfo.Country of each edition → the country of Odoo and the charts of accounts of its localization
# (@template of l10n_us → generic_coa, l10n_ca, l10n_uk, l10n_au, l10n_fr / l10n_fr_account, l10n_in; Odoo 17-20).
# Intuit writes the country as a code ("US" in its CompanyInfo samples); its name or the older UK/USA are read too.
QBO_COUNTRIES = {'USA': 'US', 'UNITED STATES': 'US', 'CANADA': 'CA', 'UK': 'GB', 'UNITED KINGDOM': 'GB',
                 'AUSTRALIA': 'AU', 'FRANCE': 'FR', 'INDIA': 'IN'}
# xi (Northern Ireland, Odoo 19+) is a child of uk and in_sch3 (Odoo 20) of in: they are the same localization
# us (l10n_us_account, Odoo 19+, installed with account) is the chart Odoo gives a US company
QBO_CHARTS = {'US': ('generic_coa', 'us'), 'CA': ('ca_2023',), 'GB': ('uk', 'xi'), 'AU': ('au',),
              'FR': ('fr', 'fr_asso', 'fr_comp'), 'IN': ('in', 'in_sch3')}
QBO_LOCALIZATIONS = {'US': 'l10n_us', 'CA': 'l10n_ca', 'GB': 'l10n_uk', 'AU': 'l10n_au', 'FR': 'l10n_fr',
                     'IN': 'l10n_in'}
# the side of a tax code and the account of its agency the tax is tracked on (IntuitNamesTypes.xsd, TaxAgency)
QBO_TAX_SIDES = {'sale': ('SalesTaxRateList', 'TaxTrackedOnSales', 'TaxTrackedOnSalesAccountRef'),
                 'purchase': ('PurchaseTaxRateList', 'TaxTrackedOnPurchases', 'TaxOnPurchasesAccountRef')}


def _report_rows(report):
    """The cells of the rows of an Intuit report that name an account or an item (ColData[0].id), those inside its
    sections too: a row is a section (Header, Rows, Summary) or a data row (ColData), Report.xsd Row. A section, its
    summary and the TOTAL name none and are left out."""
    rows = list((report.get('Rows') or {}).get('Row', []))
    for row in rows:   # the rows of a section are added to the list being walked
        rows += (row.get('Rows') or {}).get('Row', [])
    return [row['ColData'] for row in rows if (row.get('ColData') or [{}])[0].get('id')]


def _hours(row):
    """Cola 1119: the hours of a TimeActivity (Finance.xsd): Hours, Minutes and Seconds; without them, EndTime less
    StartTime less BreakHours, BreakMinutes and BreakSeconds (dateTime with its offset: «Z» is read as UTC)."""
    if any(row.get(key) is not None for key in ('Hours', 'Minutes', 'Seconds')):
        return int(row.get('Hours') or 0) + int(row.get('Minutes') or 0) / 60 + int(row.get('Seconds') or 0) / 3600
    if not (row.get('StartTime') and row.get('EndTime')):
        return 0.0
    start, end = (datetime.fromisoformat(row[key].replace('Z', '+00:00')) for key in ('StartTime', 'EndTime'))
    pause = int(row.get('BreakHours') or 0) * 3600 + int(row.get('BreakMinutes') or 0) * 60 + int(row.get('BreakSeconds') or 0)
    return ((end - start).total_seconds() - pause) / 3600


def _retry_wait(response, attempt):
    """Seconds before asking again: the Retry-After of the answer (in seconds), else 2, 4, 8…, at most QBO_RETRY_WAIT."""
    try:
        wait = float((response.headers or {}).get('Retry-After'))
    except (TypeError, ValueError):
        wait = 2.0 ** (attempt + 1)
    return min(max(wait, 0.0), QBO_RETRY_WAIT)


def _fernet(env):
    """FR-004: the Fernet keys are MIGRATION_ENCRYPTION_KEY when it is a valid key, and one derived from the database
    secret (only administrators read it). New values use the first; any of them decrypts, so setting or removing the
    variable loses nothing. Before 1.0.1 a missing key made the encryption fail and store the value as it came."""
    from cryptography.fernet import Fernet, MultiFernet
    keys = []
    key = os.environ.get('MIGRATION_ENCRYPTION_KEY')
    if key:
        try:
            keys.append(Fernet(key))
        except ValueError:
            _logger.warning("MIGRATION_ENCRYPTION_KEY is not a valid Fernet key: using the key derived from the database")
    secret = env['ir.config_parameter'].sudo().get_param('database.secret')
    keys.append(Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())))
    return MultiFernet(keys)


def _is_token(value):
    """A Fernet token, whatever key made it: version byte 0x80, then timestamp, IV, 16-byte blocks and HMAC."""
    try:
        raw = base64.urlsafe_b64decode(value.encode())
    except ValueError:
        return False
    return raw[:1] == b'\x80' and len(raw) >= 73 and (len(raw) - 57) % 16 == 0


def encrypt_value(env, value):
    """FR-004: Encrypt sensitive values using Fernet (never stored as they come)"""
    return _fernet(env).encrypt(value.encode()).decode() if value else value


def decrypt_value(env, value):
    """FR-004: Decrypt sensitive values. What versions before 1.0.1 stored in plain text is returned as it is until the
    upgrade encrypts it; a token that no key opens (a duplicated database, a changed MIGRATION_ENCRYPTION_KEY) raises
    instead of going to QuickBooks as the credential."""
    from cryptography.fernet import InvalidToken
    if not value:
        return value
    try:
        return _fernet(env).decrypt(value.encode()).decode()
    except InvalidToken:
        if _is_token(value):
            context = {'lang': env.lang}  # noqa: F841 - read by _() in Odoo 17 (no env._ there)
            raise UserError(_("The QuickBooks credentials were encrypted with another key (the database was "
                             "duplicated or MIGRATION_ENCRYPTION_KEY changed): enter them again.")) from None
        return value


class QbConnection(models.Model):
    _name = 'qb.connection'
    _description = 'QuickBooks Connection Profile'
    _inherit = 'migration.connection'
    # FR-001: QBO realm ID (company ID in QBO)
    # FR-002: QBO OAuth 2.0 connection profile with token management
    # FR-003: QBDT export upload profile
    # FR-004: Credentials stored encrypted (Fernet symmetric encryption, env var key)
    # FR-005: Test connection action (validates OAuth, parses company info; QBDT validates files)
    # FR-022–FR-026: Loader section (idempotent, batched, dependency-ordered, resumable)
    # FR-023: Idempotency guarantee (x_quickbooks_id, x_migration_run_id, x_mapping_version)
    # FR-025: Batch & resume (configurable batch size, progress persistence)
    # FR-026: Per-record error capture (try/except per record, continue on fail)

    # FR-001: QBO realm ID (company ID in QBO)
    realm_id = fields.Char(
        string='QuickBooks Realm ID',
        help='Unique identifier for QuickBooks Online company'
    )

    # FR-002: QBO OAuth 2.0 connection profile
    oauth_client_id = fields.Char(
        string='OAuth Client ID',
        help='Intuit OAuth client ID'
    )
    # Written in plain text, stored encrypted (create/write); only the administrator reads them.
    oauth_client_secret_encrypted = fields.Char(
        string='OAuth Client Secret (Encrypted)', groups='base.group_system', copy=False
    )
    oauth_access_token_encrypted = fields.Char(
        string='OAuth Access Token (Encrypted)', groups='base.group_system', copy=False
    )
    oauth_refresh_token_encrypted = fields.Char(
        string='OAuth Refresh Token (Encrypted)', groups='base.group_system', copy=False
    )
    oauth_refresh_token_expiry = fields.Datetime(
        string='Refresh Token Expiry'
    )
    minorversion = fields.Char(
        string='API Minor Version',
        default='75',
        help='QuickBooks API minor version for schema pinning'
    )
    is_sandbox = fields.Boolean(
        string='Use Sandbox',
        default=False
    )
    # FR-006: Configurable concurrency cap
    concurrency_cap = fields.Integer(
        string='Max Concurrent Requests',
        default=10,
        help='Maximum concurrent API requests (default ≤10 per Intuit limit)'
    )
    # Cola 1115: off (0) as before; N brings the transactions of the last N months as cancelled documents, with files
    history_months = fields.Integer(
        string='Months of history', default=0,
        help='0: only what is open at the cut-off (the opening entry). N: also the invoices, sales receipts, payments, '
             'bills, expenses, bill payments, journal entries, deposits and transfers of QuickBooks of the last N '
             'months, with their attachments, as cancelled documents for reference. They never post: their amounts '
             'are already in the opening entry.')
    max_retries = fields.Integer(
        string='Max Retries',
        default=5,
        help='Maximum retry attempts on HTTP 429'
    )
    # QuickBooks Desktop: the IIF export of its lists, uploaded on a File Upload connection (lib/qbdt_export_parser.py)
    qbdt_file = fields.Binary(string='QuickBooks Desktop export (IIF)', attachment=True, copy=False,
                              help='In QuickBooks Desktop: File > Utilities > Export > Lists to IIF Files.')
    qbdt_filename = fields.Char(string='File name', copy=False)

    # Where Intuit sends the user back: register this exact URL in the Intuit app (Redirect URIs)
    oauth_redirect_uri = fields.Char(string='Redirect URI', compute='_compute_oauth_redirect_uri')

    # 1.1.0 (BW plan §2.3-2.4): how this connection reaches Intuit. 'direct': it existed before 1.1.0 and goes on exactly
    # as bought (OAuth from this server, its tokens encrypted here); 'cloud': through FlexigoTech Cloud. create() always
    # gives 'cloud' and the route never changes afterwards (no default: the rows of 1.0.x get 'direct' in the migration).
    fgt_route = fields.Selection([('direct', 'Direct (bought before FlexigoTech Cloud)'),
                                  ('cloud', 'FlexigoTech Cloud')], string='Route', readonly=True, copy=False)
    fgt_client_secret = fields.Char(
        string='Client Secret', compute='_compute_fgt_client_secret', inverse='_inverse_fgt_client_secret',
        groups='base.group_system',
        help='The client secret of your Intuit app: it goes to the FlexigoTech Cloud vault and never stays in Odoo.')
    fgt_consent = fields.Boolean(
        string='Send my Intuit app to FlexigoTech Cloud', copy=False,
        help='FlexigoTech Cloud keeps the client ID and secret of your Intuit app and the QuickBooks tokens, encrypted, '
             'and passes the calls of this connection to QuickBooks Online. Without this consent nothing goes out.')
    fgt_saved_at = fields.Datetime(string='Intuit app saved in FlexigoTech Cloud', readonly=True, copy=False,
                                   groups='base.group_system')
    fgt_connected_on = fields.Datetime(string='Authorized through FlexigoTech Cloud', readonly=True, copy=False,
                                       groups='base.group_system')

    _SECRET_FIELDS = ('oauth_client_secret_encrypted', 'oauth_access_token_encrypted', 'oauth_refresh_token_encrypted')

    def _encrypt_secret_vals(self, vals):
        return {name: encrypt_value(self.env, value) if name in self._SECRET_FIELDS else value
                for name, value in vals.items()}

    def _no_secret_here(self):
        return UserError(_('A connection through FlexigoTech Cloud keeps no QuickBooks secret in Odoo: enter the Client '
                           'Secret of your Intuit app in its FlexigoTech Cloud field.'))

    @api.model_create_multi
    def create(self, vals_list):
        # Odoo 17/18 do not check the groups of the fields in create() (19 does): an administrator-only field, given or
        # through a default_ key of the context, is refused to anyone else here too
        names = {name for vals in vals_list for name in vals}
        names |= {key[8:] for key in self.env.context if key.startswith('default_')}
        self.check_field_access_rights('write', [name for name in names if name in self._fields])
        if any(vals.get(name) for vals in vals_list for name in self._SECRET_FIELDS):
            raise self._no_secret_here()
        return super().create([dict(vals, fgt_route='cloud') for vals in vals_list])

    def write(self, vals):
        if 'fgt_route' in vals and any(connection.fgt_route != vals['fgt_route'] for connection in self):
            raise UserError(_('The route of a QuickBooks connection never changes: a connection bought before '
                              'FlexigoTech Cloud keeps going direct, and a new one goes through FlexigoTech Cloud.'))
        if any(vals.get(name) for name in self._SECRET_FIELDS) and any(c.fgt_route == 'cloud' for c in self):
            raise self._no_secret_here()
        # the vault keeps the app under quickbooks@<id> or quickbooks-test@<id> with its tokens: another app or the
        # other environment needs a new connection (kb_conector_pasarela_pausas §14: fgt_saved_at stays as it is)
        if {'oauth_client_id', 'is_sandbox'} & vals.keys() and any(
                c.fgt_route == 'cloud' and c.sudo().fgt_saved_at
                and (vals.get('oauth_client_id', c.oauth_client_id) != c.oauth_client_id
                    or bool(vals.get('is_sandbox', c.is_sandbox)) != c.is_sandbox) for c in self):
            raise UserError(_('The Intuit app of this connection is saved in FlexigoTech Cloud: to use another app or '
                              'the sandbox, create a new QuickBooks connection.'))
        return super().write(self._encrypt_secret_vals(vals))

    def unlink(self):
        # a new connection goes through FlexigoTech Cloud: deleting a bought one cannot be undone
        self.check_access_rights('unlink')
        self.check_access_rule('unlink')
        if not self.env.is_system() and any(connection.fgt_route != 'cloud' for connection in self):
            raise UserError(_('Only an administrator deletes a connection bought before FlexigoTech Cloud: a new one '
                              'would go through FlexigoTech Cloud.'))
        return super().unlink()

    def _fgt_module(self):
        return FGT_MODULE

    def _fgt_platform(self):
        self.ensure_one()
        return '%s@%d' % (FGT_PLATFORMS[1] if self.is_sandbox else FGT_PLATFORMS[0], self.id)

    def _compute_fgt_client_secret(self):
        self.fgt_client_secret = False   # write-only: it lives in the FlexigoTech Cloud vault

    def _inverse_fgt_client_secret(self):
        """BW plan §2.3: the client ID and secret of the customer's Intuit app go to the FlexigoTech Cloud vault (the relay
        adds the tokens at the OAuth return); Odoo never stores the secret."""
        for connection in self.filtered('fgt_client_secret'):
            if connection.fgt_route != 'cloud':
                raise UserError(_('This connection was bought before FlexigoTech Cloud and goes on as before: enter '
                                  'the Client Secret of your Intuit app in its own field.'))
            if not connection.fgt_consent:
                raise UserError(_('Tick "Send my Intuit app to FlexigoTech Cloud" first: without it nothing goes out.'))
            if not connection.oauth_client_id:
                raise UserError(_('Fill in the Client ID of your Intuit app first.'))
            cloud = self.env['flexigotech.cloud']
            cloud.ensure_service(FGT_MODULE, raise_error=True)
            cloud._relay_store_credential(FGT_MODULE, connection._fgt_platform(), {
                'client_id': connection.oauth_client_id, 'client_secret': connection.fgt_client_secret})
            connection.sudo().fgt_saved_at = fields.Datetime.now()
        self.invalidate_recordset(['fgt_client_secret'])   # not even the cache of this request keeps it

    def _qbo_send(self, method, path, **kwargs):
        """The one way to Intuit (BW plan §2.6): the API (path 'v3/company/<realm>/...', relative to the QuickBooks
        Online host) and the token endpoint (path INTUIT_TOKEN_URL, a form with grant_type). 'direct' as bought, from
        this server with the app and the tokens encrypted here; 'cloud' through FlexigoTech Cloud, which keeps them."""
        self.ensure_one()
        kwargs.setdefault('timeout', 30)
        kwargs['headers'] = dict({'Accept': 'application/json'}, **(kwargs.get('headers') or {}))
        if self.fgt_route == 'cloud':
            return self._qbo_send_cloud(method, path, **kwargs)
        return self._qbo_send_direct(method, path, **kwargs)

    def _qbo_send_direct(self, method, path, **kwargs):
        if path == INTUIT_TOKEN_URL:
            return requests.post(path, auth=(self.oauth_client_id, self._get_oauth_client_secret()), **kwargs)
        def send():
            headers = dict(kwargs['headers'], Authorization='Bearer %s' % self._get_oauth_access_token())
            return getattr(requests, method.lower())('%s/%s' % (QBO_HOSTS[bool(self.is_sandbox)], path),
                                                     **dict(kwargs, headers=headers))
        response = send()
        if response.status_code == 401 and self.sudo().oauth_refresh_token_encrypted:
            # Intuit's access token lasts an hour: renew it once with the refresh token and ask again
            self.refresh_access_token()
            response = send()
        return response

    def _qbo_send_cloud(self, method, path, **kwargs):
        if not self.fgt_consent:   # withdrawn after saving: nothing goes out (kb_conector_pasarela_pausas §13)
            raise UserError(_('Tick "Send my Intuit app to FlexigoTech Cloud" on this connection first: without it '
                              'nothing goes out.'))
        cloud = self.env['flexigotech.cloud']
        cloud.ensure_service(FGT_MODULE, raise_error=True)
        if path == INTUIT_TOKEN_URL:
            # only the authorization code goes there: the relay exchanges it and keeps the tokens (204, none comes back)
            data = kwargs['data']
            if data.get('grant_type') != 'authorization_code':
                raise UserError(_('FlexigoTech Cloud renews the QuickBooks access by itself.'))
            return cloud._relay_request(FGT_MODULE, '_canje', 'POST', self._fgt_platform(), timeout=kwargs['timeout'],
                                        json={'code': data['code'], 'redirect_uri': data['redirect_uri']})
        return cloud._relay_request(FGT_MODULE, self._fgt_platform(), method, path, **kwargs)

    def _qbo_api_client(self):
        from ..lib.qbo_api_client import QboApiClient
        return QboApiClient(None, self.realm_id, self.minorversion, sandbox=self.is_sandbox,
                            concurrency_cap=self.concurrency_cap, max_retries=self.max_retries, send=self._qbo_send)

    # ---------- the migration engine (flexigo_migration_base, migration.run) ----------

    def _qb_check_extract(self):
        """BW plan §2.4: the extraction only goes through FlexigoTech Cloud. A connection bought before keeps what it
        bought, and is told so before anything is called or queued."""
        for connection in self:
            if connection.connection_type == 'upload':
                connection._qbdt_records()   # says why the file cannot be read
                continue
            if connection.fgt_route != 'cloud':
                raise UserError(_('This QuickBooks connection was made before FlexigoTech Cloud: it keeps working as '
                                  'bought (Connect to QuickBooks and Test Connection), but the extraction goes through '
                                  'FlexigoTech Cloud. To extract, create a new QuickBooks connection, which goes '
                                  'through FlexigoTech Cloud, and connect it with Intuit: it takes two minutes.'))
            if not connection.realm_id:
                raise UserError(_('Connect this QuickBooks connection with Intuit first (Connect to QuickBooks).'))

    def _migration_object_types(self):
        if self.connection_type == 'upload':
            return list(IIF_LISTS.values())
        return [*QBO_ENTITIES, *(QBO_HISTORY if self.history_months > 0 else ()), TRIAL_BALANCE]

    def _qb_history_since(self):
        """Cola 1115: the first day of the history, N months before today (the cut-off)."""
        return fields.Date.to_string(fields.Date.context_today(self) - relativedelta(months=self.history_months))

    def _qbdt_records(self):
        """The lists of the uploaded QuickBooks Desktop export as QuickBooks Online payloads, and the other lists of the
        file (not read); a UserError says why the file cannot be read."""
        self.ensure_one()
        if not self.qbdt_file:
            raise UserError(_('Upload the IIF export of QuickBooks Desktop on this connection first (in QuickBooks '
                              'Desktop: File > Utilities > Export > Lists to IIF Files).'))
        try:
            records, other = iif_records(decode(base64.b64decode(self.qbdt_file)))
        except csv.Error as error:   # a picture, an archive or a PDF read as text
            raise UserError(_('%(file)s cannot be read as an IIF export of QuickBooks Desktop (%(error)s): upload the '
                              'file QuickBooks Desktop writes in File > Utilities > Export > Lists to IIF Files.',
                              file=self.qbdt_filename or _('The file'), error=error)) from error
        if not any(records.values()):
            raise UserError(_('%(file)s has no account, class, customer, vendor or item list of an IIF export of '
                              'QuickBooks Desktop (File > Utilities > Export > Lists to IIF Files).',
                              file=self.qbdt_filename or _('The file')))
        return records, other

    def _migration_extract_page(self, object_type, cursor):
        """One page for the engine: the query of the entity from STARTPOSITION cursor (1 the first time) until a page
        comes short, or the reports to today: the Trial Balance and, at the same date, the Inventory Valuation Summary.
        A refusal of FlexigoTech Cloud goes up as it is: the engine pauses."""
        self.ensure_one()
        self._qb_check_extract()
        start = cursor or 1
        if self.connection_type == 'upload':
            rows = self._qbdt_records()[0][object_type][start - 1:start - 1 + QBO_PAGE]
            return rows, (start + QBO_PAGE if len(rows) == QBO_PAGE else None)
        if object_type == TRIAL_BALANCE:
            day = fields.Date.to_string(fields.Date.context_today(self))
            # the date of each report has its own name: end_date, and report_date for the inventory (Reports.cs of
            # QuickBooks-V3-DotNET-SDK l.202-206 and l.248-255; ReportService.cs l.219)
            return [self._qbo_get('reports/TrialBalance', {'end_date': day}),
                    self._qbo_get('reports/' + INVENTORY_REPORT, {'report_date': day})], None
        entity, where, _name, _code = {**QBO_ENTITIES, **QBO_HISTORY}[object_type]
        if where is None:   # the exchange rates at the cut-off date
            # 1.1.8, R-k of equipo-marc (R1): Intuit keeps them for a company with multicurrency on; a Fault would fail
            # the extraction of every company of one currency (Preferences.CurrencyPrefs.MultiCurrencyEnabled)
            query = 'SELECT * FROM Preferences STARTPOSITION 1 MAXRESULTS %d' % QBO_PAGE
            prefs = (self._qbo_get('query', {'query': query}).get('QueryResponse', {}).get('Preferences') or [{}])[0]
            if (prefs.get('CurrencyPrefs') or {}).get('MultiCurrencyEnabled') is False:
                return [], None
            where = "AsOfDate = '%s'" % fields.Date.to_string(fields.Date.context_today(self))
        elif where == HISTORY_SINCE:
            where = "TxnDate >= '%s'" % self._qb_history_since()
        query = 'SELECT * FROM %s%s STARTPOSITION %d MAXRESULTS %d' % (
            entity, where and ' WHERE ' + where, start, QBO_PAGE)
        # Intuit leaves the entity out of QueryResponse when there are no rows
        rows = self._qbo_get('query', {'query': query}).get('QueryResponse', {}).get(entity, [])
        return rows, (start + QBO_PAGE if len(rows) == QBO_PAGE else None)

    def _qbo_get(self, path, params):
        """GET v3/company/<realm>/<path> with the minor version of the connection: Intuit's JSON, or UserError. A 429 or
        5xx is asked again (QBO_RETRIES) before it fails."""
        for attempt in range(QBO_RETRIES + 1):
            response = self._qbo_send('GET', 'v3/company/%s/%s' % (self.realm_id, path),
                                      params=dict(params, minorversion=self.minorversion or '75'))
            if attempt == QBO_RETRIES or response.status_code != 429 and response.status_code < 500:
                break
            clock.sleep(_retry_wait(response, attempt))
        if response.status_code != 200:
            raise UserError(_('QuickBooks Online answered HTTP %(status)s to %(path)s.', status=response.status_code,
                              path=path))
        data = response.json()
        fault = data.get('Fault') or (data.get('QueryResponse') or {}).get('Fault')
        if fault:   # an error page is no empty page: it must not end the extraction of the entity
            raise UserError(_('QuickBooks Online refused %(path)s: %(fault)s', path=path, fault=json.dumps(fault)[:300]))
        return data

    def _migration_normalize(self, object_type, payload):
        """Staging values of one payload: its Id and realm, and the name, code and active flag of BW plan §2.6."""
        if object_type == TRIAL_BALANCE:
            header = payload.get('Header') or {}
            report = header.get('ReportName') or 'TrialBalance'
            return {'source_id': report, 'source_realm': self.realm_id, 'normalized_name': report,
                    'normalized_code': header.get('EndPeriod') or False, 'normalized_active': True}
        _entity, _where, name_field, code_field = {**QBO_ENTITIES, **QBO_HISTORY}[object_type]
        name = payload.get(name_field) or payload.get('Name') or payload.get('VendorRef')   # a vendor's time activity
        if isinstance(name, dict):   # the CustomerRef or VendorRef of an invoice or a bill
            name = name.get('name')
        # CompanyInfo and Preferences are one per company (Id 1)
        return {'source_id': payload.get('Id') or object_type == 'exchangerate' and name or _entity, 'source_realm': self.realm_id, 'normalized_name': name or False,
                'normalized_code': code_field and payload.get(code_field) or False,
                'normalized_active': payload.get('Active') is not False}

    def _migration_load_vals(self, staging):
        """What the engine loads from one staged record (BW plan §2.1, the master data), in the company of the project
        and archived when it is inactive in QuickBooks. A record that maps to one already in Odoo is linked to it with
        no values, so loading never changes it; None leaves it out: a tax code is only mapped, never a tax, and the open
        invoices, bills and credit notes are lines of the opening entry the Trial Balance makes. The other report is the
        stock at the cut-off. A UserError tells the user what to map."""
        if staging.object_type == TRIAL_BALANCE and staging.source_id == INVENTORY_REPORT:
            return self._qb_load_stock(staging, staging.raw_payload or {})
        loader = {'companyinfo': self._qb_check_edition, 'preferences': self._qb_check_preferences,
                  'taxcode': self._qb_load_tax_code,
                  'account': self._qb_load_account, 'term': self._qb_load_term, 'class': self._qb_load_dimension,
                  'location': self._qb_load_dimension, 'customer': self._qb_load_partner,
                  'vendor': self._qb_load_partner, 'item': self._qb_load_item,
                  'exchangerate': self._qb_load_exchange_rate, 'estimate': self._qb_load_order,
                  'purchaseorder': self._qb_load_order, 'employee': self._qb_load_employee,
                  'timeactivity': self._qb_load_time, 'attachable': self._qb_load_attachable,
                  **dict.fromkeys(set(QBO_HISTORY) - {'attachable'}, self._qb_load_history),
                  TRIAL_BALANCE: self._qb_load_opening}.get(staging.object_type)
        return loader(staging, staging.raw_payload or {}) if loader else None

    def _qb_existing(self, staging, record, source_id=None):
        """The source record is this record of Odoo: linked to it (the engine then updates nothing, and an item or the
        opening of step 4b-2b finds it), with no values. source_id links a side of it (a tax code's sale or purchase)."""
        key = {'project_id': staging.project_id.id, 'object_type': staging.object_type,
               'source_id': source_id or staging.source_id}
        Link = self.env['migration.record.link']
        link = Link.search([(name, '=', value) for name, value in key.items()], limit=1)
        if not link:
            # Cola 1120: the load that linked it says Loaded by, as for what the engine creates
            Link.create(dict(key, res_model=record._name, res_id=record.id,
                             run_id=self.env.context.get('qb_load_run') or False))
        elif (link.res_model, link.res_id) != (record._name, record.id):
            # the user mapped it to another record of Odoo (or the one of a load was deleted): the link follows the mapping
            link.write({'res_model': record._name, 'res_id': record.id})
        return record._name, {}

    def _qb_posted_elsewhere(self, staging):
        """Another project of the same company already posted this entry (the opening or the stock at the cutoff):
        one per company, whatever the project."""
        project = staging.project_id
        for link in self.env['migration.record.link'].search([
                ('object_type', '=', staging.object_type), ('source_id', '=', staging.source_id),
                ('project_id', '!=', project.id), ('project_id.company_id', '=', project.company_id.id)]):
            if self.env[link.res_model].browse(link.res_id).exists():
                raise UserError(_('%(company)s already has this QuickBooks entry, posted by the migration project '
                                  '%(project)s: it is made once per company.', company=project.company_id.name,
                                  project=link.project_id.name))

    def _qb_linked(self, project, object_type, source_id):
        """The record of Odoo already loaded from that QuickBooks record, or nothing."""
        link = source_id and self.env['migration.record.link'].search([
            ('project_id', '=', project.id), ('object_type', '=', object_type), ('source_id', '=', str(source_id))],
            limit=1)
        return link and self.env[link.res_model].browse(link.res_id).exists()

    def _qb_load_account(self, staging, row):
        """Mapped to the chart of the company: the mapping set of the project (an Account Type value whose source is
        the Id, number or name of the account and whose target is an account or its code), else the account number.
        Created only when the user gave a code no account has yet: that is how the mapping marks a new account."""
        company = staging.project_id.company_id
        Account = self.env['account.account'].with_company(company)
        in_company = Account._check_company_domain(company)
        keys = [row[key] for key in ('Id', 'AcctNum', 'Name', 'FullyQualifiedName') if row.get(key)]
        mapped = self.env['migration.mapping.value'].search([
            ('mapping_set_id', '=', staging.project_id.mapping_set_id.id), ('category', '=', 'account_type'),
            ('target_model', '=', 'account.account'), ('source_value', 'in', keys)], limit=1)
        if mapped.target_record_id:
            account = Account.search([*in_company, ('id', '=', mapped.target_record_id)])
            if not account:
                raise UserError(_('The mapping points to an account that is not in the chart of %s.', company.name))
            return self._qb_existing(staging, account)
        code = mapped.target_code or row.get('AcctNum')
        account = code and Account.search([*in_company, ('code', '=', code)], limit=1)
        if account:
            return self._qb_existing(staging, account)
        if not mapped.target_code:
            if not staging.normalized_active:   # inactive and unmapped: if the Trial Balance needs it, it says so
                return None
            raise UserError(_('No account of %(company)s has the number of %(account)s: map it in the mapping set of '
                              'the project to an account, or to the code of a new one.', company=company.name,
                              account=staging.normalized_name))
        account_type = (QBO_ACCOUNT_SUBTYPES.get(row.get('AccountSubType'))
                        or QBO_ACCOUNT_TYPES.get(row.get('AccountType')))
        if not account_type:
            raise UserError(_('QuickBooks account type %s is unknown.', row.get('AccountType')))
        return 'account.account', {'name': staging.normalized_name, 'code': mapped.target_code,
                                   'account_type': account_type, 'company_id': company.id,
                                   # Odoo 17/18: an account is deprecated, not archived (active came in 19)
                                   'deprecated': not staging.normalized_active}

    def _qb_load_term(self, staging, row):
        """A term with DueDays is one line of Odoo, with its early payment discount (DiscountPercent within
        DiscountDays). A date-driven one (DayOfMonthDue, DueNextMonthDays: Finance.xsd, SalesTerm) has a cut-off no
        line of Odoo has, so it is said instead of loaded wrong."""
        if row.get('DueDays') is None:
            if not staging.normalized_active:   # an old date-driven term: nothing loaded refers to it
                return None
            raise UserError(_('A date-driven term (due on a day of the month, next month after a cut-off) has no '
                              'payment term in Odoo that says the same: create it by hand.'))
        discount = bool(row.get('DiscountPercent') and row.get('DiscountDays'))
        vals = {'name': staging.normalized_name, 'company_id': staging.project_id.company_id.id,
                'active': staging.normalized_active, 'early_discount': discount,
                'line_ids': [Command.clear(), Command.create({'value': 'percent', 'value_amount': 100.0,
                                                              'delay_type': 'days_after', 'nb_days': row['DueDays']})]}
        if discount:
            vals.update(discount_percentage=row['DiscountPercent'], discount_days=row['DiscountDays'])
        return 'account.payment.term', vals

    def _qb_load_dimension(self, staging, row):
        """A class or a department, by the dimension mapping of the project, else the default map of this module: an
        analytic account of Odoo, the plan to create it in, or Do Not Migrate. Unmapped, it is said, not guessed."""
        keys = [row[key] for key in ('Id', 'Name', 'FullyQualifiedName') if row.get(key)]
        dimension = self.env['migration.dimension.map'].search([
            ('mapping_set_id', '=', staging.project_id.mapping_set_id.id), ('object_type', '=', staging.object_type),
            ('source_value', 'in', keys)], limit=1) or self.env['qb.dimension.default.map'].search([
                ('dimension_type', '=', staging.object_type), ('source_value', 'in', keys)], limit=1)
        if dimension.do_not_migrate:
            return None
        if dimension.analytic_account_id:
            return self._qb_existing(staging, dimension.analytic_account_id)
        if not dimension.analytic_plan_id:
            if not staging.normalized_active:   # an old class or location nobody mapped: nothing loaded refers to it
                return None
            raise UserError(_('Map %s to an analytic plan or account in the dimension mapping, or mark it Do Not '
                              'Migrate.', staging.normalized_name))
        return 'account.analytic.account', {'name': staging.normalized_name, 'plan_id': dimension.analytic_plan_id.id,
                                            'company_id': staging.project_id.company_id.id,
                                            'active': staging.normalized_active}

    def _qb_load_partner(self, staging, row):
        """A customer or a vendor is a partner of its own: Intuit keeps DisplayName unique across customers and
        vendors, so one that is both is two QuickBooks records, and they are not merged by guess."""
        customer = staging.object_type == 'customer'
        address = row.get('BillAddr') or {}
        Country = self.env['res.country']
        country_key = address.get('CountryCode') or address.get('Country')
        country = country_key and (Country.search([('code', '=ilike', country_key)], limit=1)
                                   or Country.search([('name', '=ilike', country_key)], limit=1))
        state = country and address.get('CountrySubDivisionCode') and self.env['res.country.state'].search([
            ('country_id', '=', country.id), ('code', '=ilike', address['CountrySubDivisionCode'])], limit=1)
        tax_id = row.get('PrimaryTaxIdentifier' if customer else 'TaxIdentifier')
        position = customer and self._qb_fiscal_position(staging.project_id, (row.get('DefaultTaxCodeRef') or {}))
        return 'res.partner', {
            **({'property_account_position_id': position.id} if position else {}),
            'name': staging.normalized_name, 'company_id': staging.project_id.company_id.id,
            'active': staging.normalized_active, 'customer_rank' if customer else 'supplier_rank': 1,
            'email': (row.get('PrimaryEmailAddr') or {}).get('Address') or False,
            'phone': (row.get('PrimaryPhone') or {}).get('FreeFormNumber') or False,
            'street': address.get('Line1') or False, 'street2': address.get('Line2') or False,
            'city': address.get('City') or False, 'zip': address.get('PostalCode') or False,
            'country_id': country.id if country else False, 'state_id': state.id if state else False,
            # a tax id Intuit sends masked (XXXXXX6789) is no tax id
            'vat': tax_id if tax_id and 'XXX' not in tax_id.upper() else False,
        }

    def _qb_load_item(self, staging, row):
        """Inventory, non-inventory and service items are products (storable, goods, service), with their income and
        expense accounts only when those accounts are already loaded."""
        kind = QBO_ITEM_TYPES.get(row.get('Type'))
        if not kind:
            return None
        vals = dict(kind, name=staging.normalized_name, default_code=row.get('Sku') or False,
                    list_price=row.get('UnitPrice') or 0.0, standard_price=row.get('PurchaseCost') or 0.0,
                    company_id=staging.project_id.company_id.id, active=staging.normalized_active)
        if kind['detailed_type'] == 'product' and self._qb_linked(staging.project_id, 'item', staging.source_id):
            # its cost values its stock (quantity × cost) since the stock load set QuickBooks' at the cut-off: loading
            # the items again does not revalue it
            del vals['standard_price']
        for field, ref in (('property_account_income_id', 'IncomeAccountRef'),
                           ('property_account_expense_id', 'ExpenseAccountRef')):
            account = self._qb_linked(staging.project_id, 'account', (row.get(ref) or {}).get('value'))
            if account:
                vals[field] = account.id
        # Cola 1112: the tax codes of the item (Finance.xsd, Item) as its taxes, when they became taxes of Odoo
        for field, ref, side in (('taxes_id', 'SalesTaxCodeRef', 'sale'),
                                 ('supplier_taxes_id', 'PurchaseTaxCodeRef', 'purchase')):
            tax = self._qb_code_tax(staging.project_id, (row.get(ref) or {}).get('value'), side)
            if tax:
                vals[field] = [Command.set(tax.ids)]
        return 'product.template', vals

    def _qb_staged(self, project, object_type, source_id):
        """The payload of a staged QuickBooks record, or {}."""
        staging = source_id and self.env['migration.staging.record'].search([
            ('project_id', '=', project.id), ('object_type', '=', object_type), ('source_id', '=', str(source_id))],
            limit=1)
        return staging and staging.raw_payload or {}

    def _qb_check_edition(self, staging, row):
        """Cola 1112: the edition of QuickBooks Online is its country (CompanyInfo.Country). The company of the project
        must be of that country and have the chart of its localization, or the taxes proposed would be another
        country's: what does not match is said before the taxes are loaded. Nothing is loaded from it."""
        company = staging.project_id.company_id
        country = (row.get('Country') or '').strip().upper()
        country = QBO_COUNTRIES.get(country, country)
        fiscal = company.account_fiscal_country_id.code
        chart = company.chart_template
        if country and fiscal and fiscal != country:
            raise UserError(_('The QuickBooks Online company is of the %(edition)s edition and %(company)s of '
                              '%(country)s in Odoo: migrate it into a company of %(edition)s.', edition=country,
                              company=company.name, country=fiscal))
        if chart and country in QBO_CHARTS and chart not in QBO_CHARTS[country]:
            raise UserError(_('The QuickBooks Online company is of the %(edition)s edition and %(company)s has the chart '
                              'of accounts %(chart)s: install the localization %(module)s and its chart before loading '
                              'the taxes.', edition=country, company=company.name, chart=chart,
                              module=QBO_LOCALIZATIONS[country]))
        return None

    def _qb_check_company(self, project):
        """R-k of equipo-marc (I1): the edition, localization and home currency of the staged CompanyInfo and Preferences,
        checked by the load run before each batch (the engine logs a record's error and goes on): UserError."""
        for object_type, check in (('companyinfo', self._qb_check_edition), ('preferences', self._qb_check_preferences)):
            staging = self.env['migration.staging.record'].search([('project_id', '=', project.id),
                                                                   ('object_type', '=', object_type)], limit=1)
            if staging:
                check(staging, staging.raw_payload or {})

    def _qb_check_preferences(self, staging, row):
        """Cola 1112: the home currency of QuickBooks (Preferences.CurrencyPrefs.HomeCurrency) is the company's, as the
        Trial Balance will need; said here, before anything is loaded."""
        company = staging.project_id.company_id
        home = ((row.get('CurrencyPrefs') or {}).get('HomeCurrency') or {}).get('value')
        if home and home != company.currency_id.name:
            raise UserError(_('The home currency of QuickBooks Online is %(qb_currency)s and %(company)s works in '
                              '%(target)s.', qb_currency=home, company=company.name, target=company.currency_id.name))
        return None

    def _qb_code_tax(self, project, code_id, side):
        """The tax of Odoo a QuickBooks tax code became on that side (sale, purchase), or nothing."""
        return code_id and self._qb_linked(project, 'taxcode', '%s/%s' % (code_id, side))

    def _qb_line_tax(self, project, row, code, side, product, partner):
        """1.1.8, R-k of equipo-marc (I2): the taxes of a line of an estimate or purchase order. Its tax code's tax; in
        the US edition (automated sales tax) the line only says TAX or NON, and the tax is the transaction's
        (TxnTaxDetail.TxnTaxCodeRef, else the rate of a single TaxLine: Finance.xsd, TxnTaxDetail); a US tax that
        became no tax of Odoo keeps the product's taxes (by the fiscal position of the partner), and a TotalTax of 0
        (an exempt customer) is no tax. No tax code, or NON, is no tax, as in QuickBooks. 1.1.9, R-k of equipo-marc
        (I3): any other code with rates on that side that became no tax of Odoo (reverse charge, foreign, compound,
        Australia's 0 % GST-free: mapped by hand) stops the order, said, as a product not loaded does; once mapped,
        loading again brings it. A code with no rates on that side is no tax. 1.1.10, R-k of equipo-marc (I4): the
        error says the use (a code with rates on both sides is mapped for each use: _qb_load_tax_code); (m11) a TotalTax
        of 0 is no tax also when TAX is mapped by hand."""
        detail = row.get('TxnTaxDetail') or {}
        if code == 'TAX' and detail.get('TotalTax') == 0:
            return self.env['account.tax']
        tax = self._qb_code_tax(project, code, side)
        if tax or not code or code == 'NON':
            return tax
        if code != 'TAX':
            staged = self._qb_staged(project, 'taxcode', code)
            if (staged.get(QBO_TAX_SIDES[side][0]) or {}).get('TaxRateDetail'):
                raise UserError(_('A line has the tax code %(code)s of QuickBooks Online, which became no %(use)s tax of '
                                  'Odoo: map it to a %(use)s tax of Odoo (or one of no use, for both sides) in the '
                                  'mapping set of the project, by its name or its Id %(id)s (one value for each use '
                                  'if they differ), and load again.', code=staged.get('Name') or code,
                                  use=_('sales') if side == 'sale' else _('purchase'), id=code))
            return tax
        tax = self._qb_code_tax(project, (detail.get('TxnTaxCodeRef') or {}).get('value'), side)
        rates = {((line.get('TaxLineDetail') or {}).get('TaxRateRef') or {}).get('value')
                 for line in detail.get('TaxLine') or []} - {None}
        if not tax and len(rates) == 1:
            tax = self._qb_linked(project, 'taxrate', '%s/%s' % (rates.pop(), side))
        if tax:
            return tax
        company = project.company_id
        if not product:   # a line on an account, or the shipping of a history document: no product's taxes to keep
            return self.env['account.tax']
        taxes = (product.taxes_id if side == 'sale' else product.supplier_taxes_id)._filter_taxes_by_company(company)
        return self.env['account.fiscal.position'].with_company(company)._get_fiscal_position(partner).map_tax(taxes)

    def _qb_load_tax_code(self, staging, row):
        """Cola 1112: a tax code is the taxes of Odoo of its sales and purchase rate lists. The mapping set of the
        project wins (a Tax Code value whose source is its Id or name and whose target is a tax); else each rate is
        the tax of the company's localization with the same use and percentage, or a new one that posts to the
        account of its agency; several rates are a group. A code with no rates (the TAX and NON of the automated
        sales tax of the US edition) is only mapped, as before. 1.1.10, R-k of equipo-marc (I4): a tax is of one use,
        so a code with rates on both sides may be mapped twice, once by its Id and once by its name (a mapping set maps
        a value once), each side taking the mapped tax of its use or of no use; a side with no mapping of its use
        becomes a tax by its rates when it can, else its lines say so (_qb_line_tax)."""
        project = staging.project_id
        company = project.company_id
        Tax = self.env['account.tax'].with_company(company)
        mapped = self.env['migration.mapping.value'].search([
            ('mapping_set_id', '=', project.mapping_set_id.id), ('category', '=', 'tax_code'),
            ('target_model', '=', 'account.tax'), ('source_value', 'in', [row.get('Id'), row.get('Name')])])
        ids = set(mapped.mapped('target_record_id')) - {0, False}
        targets = Tax.search([*Tax._check_company_domain(company), ('id', 'in', list(ids))])
        if len(targets) < len(ids):
            raise UserError(_('The mapping points to a tax that is not of %s.', company.name))
        taxes = {}
        for side, (rates, _tracked, _account) in QBO_TAX_SIDES.items():
            details = (row.get(rates) or {}).get('TaxRateDetail') or []
            target = targets.filtered(lambda tax: tax.type_tax_use in (side, 'none'))[:1]
            if target:
                taxes[side] = target
            elif details and not targets:
                taxes[side] = self._qb_rates_tax(project, side, row, details)
            elif details:
                try:   # mapped for the other use only: this side by its rates if they are one tax, else its lines say so
                    with self.env.cr.savepoint():
                        taxes[side] = self._qb_rates_tax(project, side, row, details)
                except UserError:
                    pass
        if not taxes:
            return None
        for side, tax in taxes.items():
            self._qb_existing(staging, tax, '%s/%s' % (staging.source_id, side))
        return self._qb_existing(staging, next(iter(taxes.values())))

    def _qb_rates_tax(self, project, side, code, details):
        """The tax of one side of a tax code: its only rate, or the group of its rates (the same group if Odoo has
        it). A rate QuickBooks does not give, or one of a kind a plain tax is not (reverse charge, foreign tax), is
        said: map the code by hand."""
        company = project.company_id
        Tax = self.env['account.tax'].with_company(company)
        children = Tax
        if any(detail.get('TaxTypeApplicable') in ('TaxOnAmountPlusTax', 'TaxOnTax') for detail in details):
            # a tax on the amount plus another tax (Finance.xsd, TaxTypeApplicablityEnum) is no plain tax of a group
            raise UserError(_('The tax code %(code)s is a compound tax (a rate on the amount plus another tax): map it to '
                              'a tax of Odoo in the mapping set of the project.', code=code.get('Name')))
        for detail in details:
            rate_id = (detail.get('TaxRateRef') or {}).get('value')
            rate = self._qb_staged(project, 'taxrate', rate_id)
            if rate.get('RateValue') is None or rate.get('SpecialTaxType') in ('REVERSE_CHARGE', 'FOREIGN_TAX'):
                raise UserError(_('The tax code %(code)s has a rate with no percentage, or a reverse charge or foreign '
                                  'tax: map it to a tax of Odoo in the mapping set of the project.',
                                  code=code.get('Name')))
            children |= self._qb_rate_tax(project, side, rate_id, rate, code, children)
        if len(children) == 1:
            return children
        group = Tax.search([*Tax._check_company_domain(company), ('amount_type', '=', 'group'),
                            ('type_tax_use', '=', side)]).filtered(lambda tax: tax.children_tax_ids == children)
        return group[:1] or Tax.create({
            'name': _('QuickBooks %s', code.get('Name')), 'amount_type': 'group', 'type_tax_use': side,
            'company_id': company.id, 'children_tax_ids': [Command.set(children.ids)],
            'country_id': company.account_fiscal_country_id.id, 'tax_group_id': self._qb_tax_group(company).id})

    def _qb_rate_tax(self, project, side, rate_id, rate, code, children):
        """One rate on one side: the tax it already became, else the tax of the company's localization with that use and
        percentage, else a new tax that posts to the account its agency tracks that side on (when loaded). R-k of
        equipo-marc: a tax another rate of the project became, or one of the other rates of the code (children), is not
        taken again (a group adds its taxes up: CGST 9 + SGST 9 is 18); of several taxes of the localization, the
        company's default one of that side is taken, else none is guessed (Canada's 7 % PST of BC and of MB, Australia's
        0 % GST-free and export): the code is mapped by hand. R-k of equipo-marc (m1, 1.1.6): a tax that includes the
        price unlike a new tax of the company would is never taken (QuickBooks rates are on the amount without tax)."""
        company = project.company_id
        Tax = self.env['account.tax'].with_company(company)
        key = '%s/%s' % (rate_id, side)
        tax = self._qb_linked(project, 'taxrate', key)
        if not tax:
            amount = float(rate['RateValue'])
            taken = self.env['migration.record.link'].search([('project_id', '=', project.id),
                                                              ('object_type', '=', 'taxrate'),
                                                              ('res_model', '=', 'account.tax')]).mapped('res_id')
            included = Tax.new({'company_id': company.id}).price_include
            tax = Tax.search([*Tax._check_company_domain(company), ('type_tax_use', '=', side),
                              ('amount_type', '=', 'percent'), ('amount', '=', amount),
                              ('country_id', '=', company.account_fiscal_country_id.id),
                              ('id', 'not in', taken + children.ids)], order='sequence, id').filtered(
                lambda candidate: candidate.price_include == included)
            if len(tax) > 1:
                default = company.account_sale_tax_id if side == 'sale' else company.account_purchase_tax_id
                if default not in tax:
                    raise UserError(_('The tax code %(code)s has a rate of %(amount)s%% and %(company)s has several taxes '
                                      'of that use and percentage (%(taxes)s): map the code to one of them in the mapping '
                                      'set of the project.', code=code.get('Name'), amount=amount, company=company.name,
                                      taxes=', '.join(sorted(tax.mapped('name')))))
                tax = default
            if not tax:
                agency = self._qb_staged(project, 'taxagency', (rate.get('AgencyRef') or {}).get('value'))
                account = self._qb_linked(project, 'account', (agency.get(QBO_TAX_SIDES[side][2]) or {}).get('value'))
                tax = Tax.create({'name': _('QuickBooks %s', rate.get('Name') or rate_id), 'amount': amount,
                                  'amount_type': 'percent', 'type_tax_use': side, 'company_id': company.id,
                                  'country_id': company.account_fiscal_country_id.id,
                                  'tax_group_id': self._qb_tax_group(company).id})
                if account:
                    (tax.invoice_repartition_line_ids | tax.refund_repartition_line_ids).filtered(
                        lambda line: line.repartition_type == 'tax').account_id = account
            self.env['migration.record.link'].create({'project_id': project.id, 'object_type': 'taxrate',
                                                      'source_id': key, 'res_model': tax._name, 'res_id': tax.id})
        return tax

    def _qb_tax_group(self, company):
        """The tax group Odoo would give a new tax of the company (its country's, else one with no country), or a new
        «QuickBooks» one: with none, Odoo leaves the tax without a group and the database refuses it."""
        Group = self.env['account.tax.group'].with_company(company)
        in_company = Group._check_company_domain(company)
        country = company.account_fiscal_country_id
        return (Group.search([*in_company, ('country_id', '=', country.id)], limit=1)
                or Group.search([*in_company, ('country_id', '=', False)], limit=1)
                or Group.create({'name': 'QuickBooks', 'company_id': company.id, 'country_id': country.id}))

    def _qb_fiscal_position(self, project, code_ref):
        """Cola 1112: a customer whose default tax code (DefaultTaxCodeRef) became another sales tax than the company's
        default one gets the fiscal position of the localization that maps the one to the other, if Odoo has it."""
        company = project.company_id
        tax = self._qb_code_tax(project, code_ref.get('value'), 'sale')
        default = company.account_sale_tax_id
        if not tax or not default or tax == default:
            return None
        Position = self.env['account.fiscal.position'].with_company(company)
        return Position.search(Position._check_company_domain(company)).filtered(
            lambda position: position.map_tax(default) == tax)[:1]

    def _qb_tax_tie_out(self, project, balances, cutoff):
        """Cola 1112, the tax balances: for each agency and side it tracks, QuickBooks' balance of the account it
        tracks that side on (Trial Balance) against Odoo's posted balance at the cut-off of the accounts the taxes of
        its rates post to in Odoo. A difference means the tax returns of Odoo will not start from QuickBooks' liability."""
        company = project.company_id
        Line = self.env['account.move.line'].with_company(company)
        agencies = self.env['migration.staging.record'].search([('project_id', '=', project.id),
                                                                ('object_type', '=', 'taxagency')], order='id')
        rates = self.env['migration.staging.record'].search([('project_id', '=', project.id),
                                                             ('object_type', '=', 'taxrate')])
        for agency in agencies:
            row = agency.raw_payload or {}
            lines = {}   # the account of QuickBooks (or the side, with none) → its sides and the accounts of Odoo
            for side, (_rates, tracked, account_ref) in QBO_TAX_SIDES.items():
                source = self._qb_linked(project, 'account', (row.get(account_ref) or {}).get('value'))
                if not row.get(tracked) and not source:
                    continue
                taxes = self.env['account.tax']
                for rate in rates.filtered(
                        lambda r: ((r.raw_payload or {}).get('AgencyRef') or {}).get('value') == agency.source_id):
                    taxes |= self._qb_linked(project, 'taxrate', '%s/%s' % (rate.source_id, side)) or taxes
                # R-k of equipo-marc (m3): one account for both sides is one balance, compared once
                key = source.id if source else side
                sides, accounts = lines.get(key, ([], self.env['account.account']))
                lines[key] = (sides + [side], accounts | taxes.invoice_repartition_line_ids.filtered(
                    lambda line: line.repartition_type == 'tax').account_id)
            for key, (sides, accounts) in lines.items():
                target = sum(total for _account, total in Line._read_group(
                    [('company_id', '=', company.id), ('parent_state', '=', 'posted'), ('date', '<=', cutoff),
                     ('account_id', 'in', accounts.ids)], ['account_id'], ['balance:sum'])) if accounts else 0.0
                side = '+'.join(sides)
                self._qb_tie_out(project, 'tax', '%s/%s' % (agency.normalized_name or agency.source_id, side),
                                 _('Tax of %(agency)s (%(side)s)', agency=agency.normalized_name, side=side),
                                 balances.get(key, 0.0), target)

    def _qb_load_opening(self, staging, report):
        """BW plan §2.1: the Trial Balance at its end date becomes ONE posted opening entry, made once (its link), and
        every time it is loaded Odoo's balance at that date is reconciled with it, account by account."""
        project = staging.project_id
        balances, cutoff = self._qb_trial_balance(project, report)
        items = self._qb_open_items(project, balances)
        if not self.env['migration.record.link'].search_count([
                ('project_id', '=', project.id), ('object_type', '=', staging.object_type),
                ('source_id', '=', staging.source_id)]):
            self._qb_posted_elsewhere(staging)
            self._qb_existing(staging, self._qb_opening_move(project, balances, items, cutoff))
        accounts = self.env['account.account'].with_company(project.company_id).browse(
            list(dict.fromkeys([*balances, *items])))
        self._qb_reconcile(project, balances, accounts, cutoff)
        self._qb_tax_tie_out(project, balances, cutoff)
        return 'account.move', {}

    def _qb_trial_balance(self, project, report):
        """{account id: balance} of Intuit's Trial Balance report (Debit minus Credit of each row, by the link of its
        account) and its end date. The report is in the home currency, which must be the company's."""
        header, currency = report.get('Header') or {}, project.company_id.currency_id
        if header.get('Currency', currency.name) != currency.name:
            raise UserError(_('The Trial Balance of QuickBooks is in %(qb_currency)s and %(company)s works in %(target)s.',
                              qb_currency=header['Currency'], company=project.company_id.name, target=currency.name))
        titles = [column.get('ColTitle') for column in (report.get('Columns') or {}).get('Column', [])]
        if not header.get('EndPeriod') or not {'Debit', 'Credit'} <= set(titles):
            raise UserError(_('The Trial Balance of QuickBooks has no end date or no Debit and Credit columns.'))
        debit, credit = titles.index('Debit'), titles.index('Credit')
        balances, missing = {}, []
        for cells in _report_rows(report):
            account = self._qb_linked(project, 'account', cells[0]['id'])
            amount = float(cells[debit].get('value') or 0) - float(cells[credit].get('value') or 0)
            if not account:
                missing.append(cells[0].get('value') or cells[0]['id'])
            elif amount:
                balances[account.id] = balances.get(account.id, 0.0) + amount
        if missing:
            raise UserError(_('These accounts of the Trial Balance are not loaded, or were deleted in Odoo after a load, so '
                              'there is no opening entry: %s. Map them to an account of the chart in the mapping set of '
                              'the project and load again.', ', '.join(missing)))
        return balances, fields.Date.to_date(header['EndPeriod'])

    def _qb_open_items(self, project, balances):
        """{account id: [lines]} of the open invoices, bills and credit notes staged: its partner by its link,
        DocNumber as label (the ref of a line is its entry's in Odoo), DueDate, and what is left open (QBO_OPEN_ITEMS);
        in another currency, that in it and its home field (HomeBalance) or, with none, at its ExchangeRate in the
        company's. The account is the one the item names, else the only receivable or payable one of the Trial
        Balance. What cannot be placed is said, not guessed."""
        company = project.company_id
        currency = company.currency_id
        in_balance = self.env['account.account'].with_company(company).browse(list(balances))
        items, problems = {}, []
        for staging in self.env['migration.staging.record'].search([
                ('project_id', '=', project.id), ('object_type', 'in', list(QBO_OPEN_ITEMS)),
                ('validation_status', '!=', 'invalid')], order='object_type, id'):
            partner_type, partner_ref, account_ref, account_type, sign, open_field, home_field = \
                QBO_OPEN_ITEMS[staging.object_type]
            row = staging.raw_payload or {}
            amount = row.get(open_field)
            if not amount:
                continue
            label = row.get('DocNumber') or '%s %s' % (QBO_ENTITIES[staging.object_type][0], staging.source_id)
            partner = self._qb_linked(project, partner_type, (row.get(partner_ref) or {}).get('value'))
            account = self._qb_linked(project, 'account', (row.get(account_ref) or {}).get('value'))
            if not account:
                account = in_balance.filtered(lambda a: a.account_type == account_type)
            code = (row.get('CurrencyRef') or {}).get('value') or currency.name
            foreign = code != currency.name and self._qb_currency(code)
            if code == currency.name:
                home = amount
            elif home_field:
                home = row.get(home_field)
            else:   # Finance.xsd: ExchangeRate = home currency units for one unit of the CurrencyRef
                home = float(amount) * float(row['ExchangeRate']) if row.get('ExchangeRate') else None
            if not partner or len(account) != 1 or code != currency.name and not (foreign and home is not None):
                problems.append(label)
                continue
            line = {'account_id': account.id, 'partner_id': partner.id, 'name': label,
                    'date_maturity': row.get('DueDate') or False, 'balance': currency.round(sign * float(home))}
            if foreign:
                line.update(currency_id=foreign.id, amount_currency=foreign.round(sign * float(amount)))
            analytic = self._qb_analytic(project, row, label)
            if analytic:
                line['analytic_distribution'] = analytic
            items.setdefault(account.id, []).append(line)
        if problems:
            raise UserError(_('These open invoices, bills or credit notes cannot go into the opening entry (their '
                              'customer or vendor is not loaded, the Trial Balance has no single receivable or payable '
                              'account for them, or their currency is not in Odoo or has no HomeBalance or '
                              'ExchangeRate): %s.', ', '.join(problems)))
        return items

    def _qb_analytic(self, project, row, label):
        """Casuística 3 (p257): the class and the location of an open item as the analytic distribution of its line of
        the opening entry. Intuit (…/workflows/categorize-income-and-expenses): «For sales transactions, class tracking
        is supported at either the transaction level or line level. For expense transactions, class tracking is
        supported only at the line level»; the location is the DepartmentRef of the transaction (Finance.xsd,
        Transaction). What is open is the whole document, so each class of its lines takes its share of what the lines
        add up to (a discount of a class lowers it; one with no class lowers every line alike and is left out). A class
        or location marked Do Not Migrate is left out; one plan for both would count the item twice there: said.
        R-k 20261217-160612 (I1): each class nets its lines and discounts, and the lines with no class (or with a class
        left out) net as one more group that takes no analytic. A group that nets to zero or less cannot take a share
        of what is open (a negative percentage, or one that pushes the rest past 100 %): it lowers the others alike,
        as a discount with no class does, so the shares are of what the groups above zero add up to. No plan passes
        100 % (Odoo does not check the analytic of receivable and payable lines) and no share is negative."""
        location = self._qb_linked(project, 'location', (row.get('DepartmentRef') or {}).get('value'))
        whole = self._qb_linked(project, 'class', (row.get('ClassRef') or {}).get('value'))
        shares = {}
        if whole:
            shares = {whole: 1.0}
        else:
            lines = list(row.get('Line') or [])
            for line in lines:
                kind = line.get('DetailType')
                detail = line.get(kind) or {}
                if kind == 'GroupLineDetail':   # a bundle: its lines are the ones with an amount and a class
                    lines += detail.get('Line') or []
                    continue
                ref = (detail.get('ClassRef') or {}).get('value')
                if kind == 'DiscountLineDetail' and ref:
                    amount = -float(line.get('Amount') or 0)
                elif kind in ('SalesItemLineDetail', 'ItemBasedExpenseLineDetail', 'AccountBasedExpenseLineDetail'):
                    amount = float(line.get('Amount') or 0)
                else:
                    continue
                analytic = self._qb_linked(project, 'class', ref) or None   # None: no class, or one left out
                shares[analytic] = shares.get(analytic, 0.0) + amount
        total = sum(share for share in shares.values() if share > 0)
        distribution = {str(analytic.id): 100.0 * share / total
                        for analytic, share in shares.items() if analytic and share > 0}
        if location:
            if location.root_plan_id in self.env['account.analytic.account'].browse(
                    [int(key) for key in distribution]).root_plan_id:
                raise UserError(_('The open item %(item)s has a class and a location in the same analytic plan '
                                  '(%(plan)s): it would count twice there. Map the classes and the locations to '
                                  'different analytic plans.',
                                  item=label, plan=location.root_plan_id.name))
            distribution[str(location.id)] = 100.0
        return distribution

    def _qb_currency(self, code):
        """Cola 1116: the currency of Odoo with that code, activated if it was not (an open item, estimate or purchase
        order of QuickBooks is in it: before 1.1.7 it was left out with a warning), or nothing."""
        currency = self.env['res.currency'].with_context(active_test=False).search([('name', '=', code)], limit=1)
        if currency and not currency.active:
            currency.active = True
        return currency

    def _qb_load_exchange_rate(self, staging, row):
        """Cola 1116: QuickBooks' rate of a currency to the home one at the cut-off (Rate: home units for one unit of the
        source) is a rate of the company in Odoo (units for one unit of the company's currency), for the currencies
        active in Odoo or of a staged open item, estimate or purchase order (which it activates). A rate the company
        already has that day is kept, and loading again never changes the one it made."""
        project = staging.project_id
        company = project.company_id
        linked = self._qb_linked(project, 'exchangerate', staging.source_id)
        if linked:
            return self._qb_existing(staging, linked)
        code, rate, day = row.get('SourceCurrencyCode'), row.get('Rate'), row.get('AsOfDate')
        currency = self.env['res.currency'].with_context(active_test=False).search([('name', '=', code)], limit=1)
        if (not currency or not rate or not day or currency == company.currency_id
                or row.get('TargetCurrencyCode', company.currency_id.name) != company.currency_id.name):
            return None
        if not currency.active:
            used = self.env['migration.staging.record'].search([
                ('project_id', '=', project.id), ('object_type', 'in', [*QBO_OPEN_ITEMS, *QBO_ORDERS])])
            if code not in {((s.raw_payload or {}).get('CurrencyRef') or {}).get('value') for s in used}:
                return None
            self._qb_currency(code)
        own = self.env['res.currency.rate'].search([('currency_id', '=', currency.id),
                                                    ('company_id', '=', company.id), ('name', '=', day)], limit=1)
        if own:
            return self._qb_existing(staging, own)
        return 'res.currency.rate', {'currency_id': currency.id, 'company_id': company.id, 'name': day,
                                     'rate': 1 / float(rate)}

    def _qb_load_order(self, staging, row):
        """Cola 1116: an open estimate or purchase order (QBO_ORDERS) in Odoo, with its customer or vendor, currency
        (activated if it was not; an estimate's by a pricelist in it), lines (an item's product, quantity, unit price
        and its taxes: _qb_line_tax; a description only line as a note; the lines of a
        group; a discount line as the discount of every line) and memo. Closed, rejected or converted ones are left out.
        Loading again changes nothing: it may be confirmed or edited in Odoo."""
        project = staging.project_id
        model, partner_type, partner_ref, side, detail_type, qty_field = QBO_ORDERS[staging.object_type]
        links = row.get('LinkedTxn') or []
        if staging.object_type == 'estimate':
            if row.get('TxnStatus') not in ('Pending', 'Accepted') or any(
                    link.get('TxnType') == 'Invoice' for link in links):
                return None
        elif row.get('POStatus') != 'Open':
            return None
        linked = self._qb_linked(project, staging.object_type, staging.source_id)
        if linked:
            return self._qb_existing(staging, linked)
        company = project.company_id
        label = '%s %s' % (QBO_ENTITIES[staging.object_type][0], row.get('DocNumber') or staging.source_id)
        partner = self._qb_linked(project, partner_type, (row.get(partner_ref) or {}).get('value'))
        if not partner:
            raise UserError(_('%(order)s: its customer or vendor %(partner)s is not loaded.', order=label,
                              partner=(row.get(partner_ref) or {}).get('name')))
        code = (row.get('CurrencyRef') or {}).get('value') or company.currency_id.name
        currency = self._qb_currency(code)
        if not currency:
            raise UserError(_('%(order)s is in %(currency)s, a currency Odoo does not have.', order=label,
                              currency=code))
        Order, Line = self.env[model].with_company(company), self.env[model + '.line']
        tax_field = next(name for name in ('tax_ids', 'tax_id', 'taxes_id') if name in Line._fields)
        lines = self._qb_item_lines(project, label, row, side, detail_type, qty_field, tax_field,
                                    partner=partner)
        vals = {'partner_id': partner.id, 'company_id': company.id, 'origin': label,
                'order_line': [Command.create(line) for line in lines]}
        if row.get('TxnDate'):
            vals['date_order'] = row['TxnDate']
        memo = ((row.get('CustomerMemo') or {}).get('value') if model == 'sale.order' else row.get('Memo'))
        if memo:
            vals['note' if 'note' in Order._fields else 'notes'] = memo
        if model == 'purchase.order':
            vals['currency_id'] = currency.id
        else:
            if row.get('ExpirationDate'):
                vals['validity_date'] = row['ExpirationDate']
            if currency != company.currency_id:
                Pricelist = self.env['product.pricelist'].with_company(company)
                vals['pricelist_id'] = (Pricelist.search([('currency_id', '=', currency.id),
                                                          ('company_id', 'in', (company.id, False))], limit=1)
                                        or Pricelist.create({'name': 'QuickBooks %s' % code,
                                                             'currency_id': currency.id,
                                                             'company_id': company.id})).id
        if 'picking_type_id' in Order._fields and not Order.default_get(['picking_type_id']).get('picking_type_id'):
            # Odoo 18+ makes the warehouse of a new company only in tests (stock, res_company.py): without one, no
            # purchase order of Odoo can say where its goods go
            raise UserError(_('%(company)s has no warehouse to receive %(order)s in: create one in Inventory and load '
                              'again.', company=company.name, order=label))
        order = Order.create(vals)
        if model == 'purchase.order' and not links:
            order.button_confirm()
        return self._qb_existing(staging, order)

    def _qb_item_lines(self, project, label, row, side, detail_type, qty_field, tax_field, on_account=False,
                       partner=None):
        """The lines of an estimate, a purchase order or a history document (Finance.xsd Line): an item's product,
        quantity, unit price and the tax its tax code became, else none, as in QuickBooks (with the partner of an
        estimate or purchase order: _qb_line_tax, Cola 1116 b); a description only line as a
        note; the lines of a group; a discount line as the discount of every line. A line on an account (a bill or an
        expense) is a line of that account when on_account, else the document cannot have it."""
        rows = []
        for line in row.get('Line') or []:
            rows += (line.get('GroupLineDetail') or {}).get('Line') or [line]
        lines, discount = [], 0.0
        for line in rows:
            kind = line.get('DetailType')
            detail = line.get(kind) or {}
            code = (detail.get('TaxCodeRef') or {}).get('value')
            tax = self._qb_code_tax(project, code, side)
            if kind == detail_type:
                item = detail.get('ItemRef') or {}
                product = self._qb_linked(project, 'item', item.get('value'))
                if not product and not on_account:
                    raise UserError(_('%(order)s has a line of %(item)s, which is not loaded as a product.',
                                      order=label, item=item.get('name') or item.get('value')))
                if partner is not None:
                    tax = self._qb_line_tax(project, row, code, side, product, partner)
                qty = float(detail.get('Qty') or 1)
                price = detail.get('UnitPrice')
                # a history document keeps a line of an item that is no product (the shipping of an invoice,
                # ItemRef SHIPPING_ITEM_ID) as a line with no product, on the account of its journal
                vals = {'name': line.get('Description') or (product.name if product else item.get('name') or label),
                        qty_field: qty, tax_field: [Command.set(tax.ids if tax else [])],
                        'price_unit': float(price) if price is not None else float(line.get('Amount') or 0) / qty}
                if product:
                    vals['product_id'] = product.product_variant_id.id
                if qty_field == 'product_qty' and row.get('DueDate'):
                    vals['date_planned'] = row['DueDate']
                lines.append(vals)
            elif kind == 'DescriptionOnly' and line.get('Description'):
                lines.append({'display_type': 'line_note', 'name': line['Description']})
            elif kind == 'DiscountLineDetail':
                subtotal = sum(float(other.get('Amount') or 0) for other in rows if other.get('DetailType') == detail_type)
                discount = float(detail.get('DiscountPercent') or 0) if detail.get('PercentBased') else (
                    subtotal and 100 * float(line.get('Amount') or 0) / subtotal)
            elif kind == 'AccountBasedExpenseLineDetail':
                if not on_account:
                    raise UserError(_('%(order)s has a line on an account, with no item: a purchase order of Odoo needs '
                                      'a product on each line. Create it by hand.', order=label))
                account = self._qb_history_account(project, detail.get('AccountRef'), label)
                if partner is not None:
                    tax = self._qb_line_tax(project, row, code, side, None, partner)
                lines.append({'account_id': account.id, 'name': line.get('Description') or account.name,
                              qty_field: 1.0, 'price_unit': float(line.get('Amount') or 0),
                              tax_field: [Command.set(tax.ids if tax else [])]})
            # SubTotalLineDetail: a total of the other lines
        for vals in lines:
            if discount and 'product_id' in vals:
                vals['discount'] = discount
        return lines

    def _qb_history_account(self, project, ref, label):
        """Cola 1115: the account of Odoo a QuickBooks account became, or a UserError that names it."""
        account = self._qb_linked(project, 'account', (ref or {}).get('value'))
        if not account:
            raise UserError(_('%(document)s is on the account %(account)s, which is not loaded.', document=label,
                              account=(ref or {}).get('name') or (ref or {}).get('value')))
        return account

    def _qb_history_partner(self, project, ref, partner_type=None):
        """Cola 1115: the customer or vendor of Odoo of a reference (its type says which when partner_type does not)."""
        ref = ref or {}
        kinds = [partner_type] if partner_type else [{'Vendor': 'vendor', 'Customer': 'customer'}.get(ref.get('type'))]
        return next(filter(None, (self._qb_linked(project, kind, ref.get('value')) for kind in kinds if kind)),
                    self.env['res.partner'])

    def _qb_default_account(self, project, field, value, label):
        """Cola 1115: the account of QuickBooks QuickBooks itself takes when a transaction names none, in Odoo: Undeposited
        Funds (AccountSubType UndepositedFunds) for a payment with no DepositToAccountRef and the payments a deposit
        takes; the A/R or A/P account (AccountType) for one with no ARAccountRef or APAccountRef."""
        staged = self.env['migration.staging.record'].search([('project_id', '=', project.id),
                                                              ('object_type', '=', 'account')], order='id')
        for staging in staged:
            if (staging.raw_payload or {}).get(field) == value:
                return self._qb_history_account(project, {'value': staging.source_id}, label)
        raise UserError(_('%(document)s goes to the account %(account)s of QuickBooks, which is not loaded.',
                          document=label, account=value))

    def _qb_load_history(self, staging, row):
        """Cola 1115: a transaction of QuickBooks of the history months is a CANCELLED document of Odoo, never posted
        (account.move._post refuses it): its amounts are in the Trial Balance of the opening entry already, so nothing
        is counted twice and the tie-out (posted lines only) does not move. Invoices and sales receipts are customer
        invoices; bills and expenses (Purchase, a refund when Credit) vendor bills, with their lines; payments, bill
        payments, journal entries, deposits and transfers are journal entries of their accounts. Each keeps its date,
        currency, customer or vendor and memo. Loading again changes nothing."""
        project = staging.project_id
        linked = self._qb_linked(project, staging.object_type, staging.source_id)
        if linked:
            return self._qb_existing(staging, linked)
        company = project.company_id
        label = 'QuickBooks %s %s' % (QBO_HISTORY[staging.object_type][0], row.get('DocNumber') or staging.source_id)
        code = (row.get('CurrencyRef') or {}).get('value') or company.currency_id.name
        currency = self._qb_currency(code)
        if not currency:
            raise UserError(_('%(order)s is in %(currency)s, a currency Odoo does not have.', order=label,
                              currency=code))
        vals = {'company_id': company.id, 'ref': label, 'date': row.get('TxnDate') or False,
                'currency_id': currency.id, 'narration': row.get('PrivateNote') or False}
        document = QBO_HISTORY_DOCUMENTS.get(staging.object_type)
        if document:
            move_type, partner_type, partner_ref, side, detail_type = document
            if staging.object_type == 'purchase' and row.get('Credit'):
                move_type = 'in_refund'
            partner = self._qb_history_partner(project, row.get(partner_ref), partner_type)
            vals.update(move_type=move_type, invoice_date=row.get('TxnDate') or False,
                        invoice_date_due=row.get('DueDate') or False, partner_id=partner.id,
                        invoice_line_ids=[Command.create(line) for line in self._qb_item_lines(
                            project, label, row, side, detail_type, 'quantity', 'tax_ids', on_account=True,
                            partner=partner)])
            if not vals['invoice_date_due']:
                del vals['invoice_date_due']
            return self._qb_history_move(staging, vals)
        journal = self.env['account.journal'].search([('company_id', '=', company.id), ('type', '=', 'general')],
                                                     limit=1)
        lines = [{'account_id': account.id, 'partner_id': partner.id, 'name': label, 'amount': amount}
                 for account, partner, amount in self._qb_history_entry(project, staging.object_type, row, label)]
        rate = float(row.get('ExchangeRate') or 1) if currency != company.currency_id else 1.0
        for line in lines:
            amount = line.pop('amount')
            line['balance'] = company.currency_id.round(amount * rate)
            if currency != company.currency_id:
                line.update(currency_id=currency.id, amount_currency=currency.round(amount))
        rest = company.currency_id.round(sum(line['balance'] for line in lines))
        if currency != company.currency_id and lines and abs(rest) <= 0.01 * len(lines):
            # what the rounding to the company's currency leaves, on the last line: the entry adds up
            lines[-1]['balance'] = company.currency_id.round(lines[-1]['balance'] - rest)
        elif not company.currency_id.is_zero(rest):
            raise UserError(_('%(document)s does not add up in Odoo (its debits and credits differ by %(amount)s): '
                              'create it by hand.', document=label, amount=rest))
        vals.update(move_type='entry', journal_id=journal.id, line_ids=[Command.create(line) for line in lines])
        return self._qb_history_move(staging, vals)

    def _qb_history_move(self, staging, vals):
        """R-k of equipo-marc to 1115 c (I1): a history document is created cancelled, not left a draft. Cancelled, it
        still counts nowhere and never posts (reset to draft, _post refuses it), and the lock dates of the period before
        the migration can be set: Odoo refuses a (hard) lock date while drafts are in the period."""
        move = self.env['account.move'].create(vals)
        move.button_cancel()
        return self._qb_existing(staging, move)

    def _qb_history_entry(self, project, object_type, row, label):
        """Cola 1115: (account, partner, amount: + debit, - credit) of a payment, bill payment, journal entry, deposit
        or transfer of QuickBooks (Finance.xsd)."""
        def UNDEPOSITED(project, label):
            return self._qb_default_account(project, 'AccountSubType', 'UndepositedFunds', label)
        total = float(row.get('TotalAmt') or row.get('Amount') or 0)
        if object_type == 'payment':
            partner = self._qb_history_partner(project, row.get('CustomerRef'), 'customer')
            bank = (self._qb_history_account(project, row['DepositToAccountRef'], label)
                    if row.get('DepositToAccountRef') else UNDEPOSITED(project, label))
            receivable = (self._qb_history_account(project, row['ARAccountRef'], label) if row.get('ARAccountRef')
                          else self._qb_default_account(project, 'AccountType', 'Accounts Receivable', label))
            return [(bank, self.env['res.partner'], total), (receivable, partner, -total)]
        if object_type == 'billpayment':
            partner = self._qb_history_partner(project, row.get('VendorRef'), 'vendor')
            paid_from = ((row.get('CheckPayment') or {}).get('BankAccountRef')
                         or (row.get('CreditCardPayment') or {}).get('CCAccountRef'))
            payable = (self._qb_history_account(project, row['APAccountRef'], label) if row.get('APAccountRef')
                       else self._qb_default_account(project, 'AccountType', 'Accounts Payable', label))
            return [(payable, partner, total),
                    (self._qb_history_account(project, paid_from, label), self.env['res.partner'], -total)]
        if object_type == 'transfer':
            return [(self._qb_history_account(project, row.get('ToAccountRef'), label), self.env['res.partner'], total),
                    (self._qb_history_account(project, row.get('FromAccountRef'), label), self.env['res.partner'],
                     -total)]
        lines = []
        if object_type == 'journalentry':
            for line in row.get('Line') or []:
                detail = line.get('JournalEntryLineDetail')
                if not detail:   # a DescriptionOnly line
                    continue
                entity = detail.get('Entity') or {}
                partner = self._qb_history_partner(project, dict(entity.get('EntityRef') or {},
                                                                 type=entity.get('Type')))
                sign = 1 if detail.get('PostingType') == 'Debit' else -1
                lines.append((self._qb_history_account(project, detail.get('AccountRef'), label), partner,
                              sign * float(line.get('Amount') or 0)))
            return lines
        # a deposit: to its account, from the accounts of its lines (a payment deposited: Undeposited Funds) less the
        # cash back (CashBackInfo)
        lines.append((self._qb_history_account(project, row.get('DepositToAccountRef'), label), self.env['res.partner'],
                      total))
        for line in row.get('Line') or []:
            detail = line.get('DepositLineDetail') or {}
            account = (self._qb_history_account(project, detail['AccountRef'], label) if detail.get('AccountRef')
                       else UNDEPOSITED(project, label))
            lines.append((account, self._qb_history_partner(project, detail.get('Entity')),
                          -float(line.get('Amount') or 0)))
        cash_back = row.get('CashBack') or {}
        if cash_back.get('Amount'):
            lines.append((self._qb_history_account(project, cash_back.get('AccountRef'), label),
                          self.env['res.partner'], float(cash_back['Amount'])))
        return lines

    def _qb_load_attachable(self, staging, row):
        """Cola 1115: an attachment of QuickBooks (Attachable) on the history documents it names (AttachableRef): its
        file (from its TempDownloadUri, or a new one from the download endpoint when it has expired) as an attachment of
        each, or its note as a message. One on no loaded document is left out. Loading again changes nothing."""
        project = staging.project_id
        if self.env['migration.record.link'].search_count([('project_id', '=', project.id),
                                                           ('object_type', '=', 'attachable'),
                                                           ('source_id', '=', staging.source_id)]):
            # loaded before: never made or downloaded again, not even when it was deleted in Odoo
            linked = self._qb_linked(project, 'attachable', staging.source_id)
            return self._qb_existing(staging, linked) if linked else None
        targets = []
        for ref in row.get('AttachableRef') or []:
            entity = ref.get('EntityRef') or {}
            object_type = QBO_HISTORY_TYPES.get(entity.get('type'))
            record = object_type and self._qb_linked(project, object_type, entity.get('value'))
            if record:
                targets.append(record)
        if not targets or not (row.get('FileName') or row.get('Note')):
            return None
        if not row.get('FileName'):
            made = [record.message_post(body=row['Note']) for record in targets]
        else:
            data = self._qb_download(row)
            # raw, not datas: Odoo 20 takes the bytes only as raw (ir_attachment.py _check_contents)
            made = [self.env['ir.attachment'].create({
                'name': row['FileName'], 'raw': data, 'res_model': record._name, 'res_id': record.id,
                'mimetype': row.get('ContentType') or False, 'description': row.get('Note') or False})
                for record in targets]
        return self._qb_existing(staging, made[0])

    def _qb_download(self, row):
        """Cola 1115: the bytes of an attachment: its TempDownloadUri, and when that has expired (it lasts minutes) the
        one GET v3/company/<realm>/download/<Id> answers (in text). Only from Intuit's storage, over HTTPS."""
        url = row.get('TempDownloadUri')
        for attempt in range(2):
            if attempt:
                response = self._qbo_send('GET', 'v3/company/%s/download/%s' % (self.realm_id, row.get('Id')),
                                          headers={'Accept': 'text/plain'})
                url = response.status_code == 200 and (response.text or '').strip()
            parsed = urlparse(url or '')
            if parsed.scheme == 'https' and (parsed.hostname or '').endswith(QBO_FILE_HOSTS):
                response = requests.get(url, timeout=60, allow_redirects=False)
                if response.status_code == 200:
                    return response.content
        raise UserError(_('The file %(file)s of QuickBooks could not be downloaded: load again.',
                          file=row.get('FileName')))

    def _qb_not_installed(self, staging, message):
        """Cola 1119: the employees or time activities of QuickBooks with no app of Odoo to go to are said once, in the
        log of the load, on the first of them, with how many there are; the others are left out. Loading again once the
        app is installed loads them."""
        Staged = self.env['migration.staging.record']
        domain = [('project_id', '=', staging.project_id.id), ('object_type', '=', staging.object_type),
                  ('validation_status', '!=', 'invalid')]
        if staging == Staged.search(domain, order='id', limit=1):   # counted only on the first: not once per record
            raise UserError(message % {'count': Staged.search_count(domain)})
        return None

    def _qb_has_employees(self):
        """Cola 1119: Employees (hr) is installed (a method, so the test of the load without it runs with hr too)."""
        return 'hr.employee' in self.env

    def _qb_has_timesheets(self):
        """Cola 1119: Timesheets (hr_timesheet) is installed: it gives the analytic lines of Odoo their project."""
        return self._qb_has_employees() and 'project_id' in self.env['account.analytic.line']._fields

    def _qb_load_employee(self, staging, row):
        """Cola 1119: an employee of QuickBooks (IntuitNamesTypes.xsd, Employee) is an employee of Odoo in the company
        of the project, with its work email and phones and its hourly cost (CostRate, which costs its timesheets);
        archived when it is inactive or released. One of the company with the same work email is linked, not made
        twice. Its SSN, birth date, gender and home address stay in QuickBooks. Loading again changes nothing."""
        if not self._qb_has_employees():
            return self._qb_not_installed(staging, _('QuickBooks has %(count)s employees and Employees is not installed in '
                                                     'Odoo: they were not loaded. Install Employees and load again.'))
        project = staging.project_id
        linked = self._qb_linked(project, 'employee', staging.source_id)
        if linked:
            return self._qb_existing(staging, linked)
        company = project.company_id
        Employee = self.env['hr.employee'].with_company(company).with_context(active_test=False)
        email = (row.get('PrimaryEmailAddr') or {}).get('Address')
        # «_» and «%» of an email are no wildcards of =ilike: john_smith@ is not john.smith@
        escaped = email and email.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        same = email and Employee.search([('company_id', '=', company.id), ('work_email', '=ilike', escaped)], limit=1)
        if same:
            return self._qb_existing(staging, same)
        today = fields.Date.to_string(fields.Date.context_today(self))
        vals = {'name': staging.normalized_name or ' '.join(filter(None, (row.get('GivenName'), row.get('FamilyName')))),
                'company_id': company.id, 'work_email': email or False,
                'work_phone': (row.get('PrimaryPhone') or {}).get('FreeFormNumber') or False,
                'mobile_phone': (row.get('Mobile') or {}).get('FreeFormNumber') or False,
                'active': staging.normalized_active and (row.get('ReleasedDate') or '9999') > today}
        if row.get('CostRate') and 'hourly_cost' in Employee._fields:
            vals['hourly_cost'] = float(row['CostRate'])
        return 'hr.employee', vals

    def _qb_load_time(self, staging, row):
        """Cola 1119: a time activity of QuickBooks (Finance.xsd, TimeActivity) is a timesheet of Odoo on its day
        (TxnDate) with its description: of its employee, or of its vendor (a contractor: an employee of the company with
        the vendor's name, made once); on the project of its customer (ProjectRef, else CustomerRef: one project each,
        made once; none, the project «QuickBooks time»); its hours are Hours, Minutes and Seconds or, without them,
        EndTime less StartTime less the break. Odoo costs it at the employee's hourly cost. Loading again changes
        nothing."""
        if not self._qb_has_timesheets():
            return self._qb_not_installed(staging, _('QuickBooks has %(count)s time activities (hours worked) and '
                                                     'Timesheets is not installed in Odoo: they were not loaded. Install '
                                                     'Timesheets and load again to have them as timesheets.'))
        project = staging.project_id
        linked = self._qb_linked(project, 'timeactivity', staging.source_id)
        if linked:
            return self._qb_existing(staging, linked)
        company = project.company_id
        if row.get('NameOf') == 'Vendor':
            ref = row.get('VendorRef') or {}
            employee = self._qb_linked(project, 'timeactivity', 'vendor/%s' % ref.get('value'))
            vendor = self._qb_linked(project, 'vendor', ref.get('value'))
            if not employee and (vendor or ref.get('name')):
                Employee = self.env['hr.employee'].with_company(company)
                vals = {'name': vendor.name if vendor else ref['name'], 'company_id': company.id}
                if 'employee_type' in Employee._fields:   # 17-19; Odoo 20 has types of its own (hr.employee.type)
                    vals['employee_type'] = 'freelance'
                employee = Employee.create(vals)
                self._qb_existing(staging, employee, 'vendor/%s' % ref.get('value'))
        else:
            ref = row.get('EmployeeRef') or row.get('OtherNameRef') or {}
            employee = self._qb_linked(project, 'employee', (row.get('EmployeeRef') or {}).get('value'))
        if not employee:
            raise UserError(_('TimeActivity %(id)s is the time of %(name)s, who is not loaded as an employee or a vendor.',
                              id=staging.source_id, name=ref.get('name') or ref.get('value')))
        ref = row.get('ProjectRef') or row.get('CustomerRef') or {}
        key = 'project/%s' % (ref.get('value') or '')
        task_project = self._qb_linked(project, 'timeactivity', key)
        if not task_project:
            customer = self._qb_linked(project, 'customer', ref.get('value'))
            task_project = self.env['project.project'].with_company(company).create({
                'name': customer.name if customer else ref.get('name') or _('QuickBooks time'),
                'partner_id': customer.id if customer else False, 'company_id': company.id, 'allow_timesheets': True})
            self._qb_existing(staging, task_project, key)
        vals = {'name': row.get('Description') or '/', 'employee_id': employee.id, 'project_id': task_project.id,
                'company_id': company.id, 'date': row.get('TxnDate') or fields.Date.context_today(self),
                'unit_amount': _hours(row)}
        if employee.active:
            return 'account.analytic.line', vals
        # one released or inactive has hours too: hr_timesheet looks for the employee with active_test, so the line
        # of an archived one is created here with active_test off (the employee stays archived)
        line = self.env['account.analytic.line'].with_company(company).with_context(active_test=False).create(vals)
        return self._qb_existing(staging, line)

    def _qb_opening_move(self, project, balances, items, cutoff):
        """One posted entry in the journal Odoo's own opening entry takes (the first general journal of the company),
        one line per account with its balance; a receivable or payable account by its open items, and what they do not
        cover on a line with no partner, so the entry adds up and the A/R or A/P tie-out shows it. A Trial Balance
        that does not balance creates nothing."""
        company = project.company_id
        currency = company.currency_id
        if not currency.is_zero(sum(balances.values())):
            raise UserError(_('The Trial Balance of QuickBooks at %(date)s does not balance (debit %(debit)s, credit '
                              '%(credit)s): no opening entry is made.', date=cutoff,
                              debit=currency.round(sum(v for v in balances.values() if v > 0)),
                              credit=currency.round(-sum(v for v in balances.values() if v < 0))))
        Account = self.env['account.account'].with_company(company)
        lines = []
        for account_id in dict.fromkeys([*balances, *items]):
            own = items.get(account_id, [])
            rest = currency.round(balances.get(account_id, 0.0) - sum(line['balance'] for line in own))
            lines += own
            if not currency.is_zero(rest):
                aging = Account.browse(account_id).account_type in QBO_AGING
                lines.append({'account_id': account_id, 'balance': rest, 'name': _(
                    'QuickBooks balance not covered by open items') if aging else _('QuickBooks opening balance')})
        # an account inactive in QuickBooks is archived (deprecated in 17/18) in Odoo and still has its balance
        Move = self.env['account.move'].with_company(company).with_context(skip_account_deprecation_check=True)
        move = Move.create(dict(
            company._get_default_opening_move_values(), date=cutoff,
            ref=_('QuickBooks opening balance at %s', cutoff), line_ids=[Command.create(line) for line in lines]))
        move.action_post()
        return move

    def _qb_reconcile(self, project, balances, accounts, cutoff):
        """BW plan §2.1: Odoo's posted balance at the cut-off against QuickBooks', account by account (Trial Balance),
        and each receivable or payable account against its lines with a partner (A/R, A/P aging), to
        migration.reconciliation with a tolerance of 0.01: what does not match blocks «reconciled»."""
        company = project.company_id
        Line = self.env['account.move.line'].with_company(company)
        domain = [('company_id', '=', company.id), ('parent_state', '=', 'posted'), ('date', '<=', cutoff),
                  ('account_id', 'in', accounts.ids)]
        odoo = {account.id: total for account, total in Line._read_group(domain, ['account_id'], ['balance:sum'])}
        open_items = {account.id: total for account, total in Line._read_group(
            [*domain, ('partner_id', '!=', False)], ['account_id'], ['balance:sum'])}
        for account in accounts:
            for kind, target in (('trial_balance', odoo), (QBO_AGING.get(account.account_type), open_items)):
                if kind:
                    self._qb_tie_out(project, kind, account.code, account.name, balances.get(account.id, 0.0),
                                     target.get(account.id, 0.0))

    def _qb_tie_out(self, project, kind, code, name, source, target):
        """One line of migration.reconciliation, made or updated by project, type and code, with a tolerance of 0.01."""
        currency = project.company_id.currency_id
        key = {'project_id': project.id, 'reconciliation_type': kind, 'account_code': code}
        vals = {'account_name': name, 'tolerance': RECONCILIATION_TOLERANCE, 'source_amount': currency.round(source),
                'target_amount': currency.round(target), 'reconciliation_date': fields.Datetime.now()}
        Reconciliation = self.env['migration.reconciliation']
        line = Reconciliation.search([(field, '=', value) for field, value in key.items()], limit=1)
        if line:
            line.write(vals)
        else:
            Reconciliation.create(dict(key, **vals))

    def _qb_load_stock(self, staging, report):
        """BW plan §2.1, the stock at the cut-off: the quantity and asset value of each inventory item in Intuit's
        Inventory Valuation Summary go into the main warehouse of the company, once (its link), with no stock valuation
        entry; and every time it is loaded Odoo's value is reconciled with QuickBooks', item by item. No stock, nothing."""
        project = staging.project_id
        stock, cutoff = self._qb_inventory(project, report)
        if not stock:
            return None
        if not self.env['migration.record.link'].search_count([
                ('project_id', '=', project.id), ('object_type', '=', staging.object_type),
                ('source_id', '=', staging.source_id)]):
            self._qb_posted_elsewhere(staging)
            self._qb_existing(staging, self._qb_stock_moves(project.company_id, stock, cutoff))
        for product, (_quantity, value) in stock.items():
            self._qb_tie_out(project, 'inventory', product.default_code or product.name, product.name, value,
                             product.value_svl)
        return 'stock.location', {}

    def _qb_inventory(self, project, report):
        """{product: (quantity, value)} of Intuit's Inventory Valuation Summary, its rows by the link of their item
        (in sections too: Report.xsd), and its date, else the one of the Trial Balance asked with it. In the home
        currency, which must be the company's. An item that is not a loaded storable product, or below zero, is said
        and nothing is loaded."""
        company = project.company_id
        header = report.get('Header') or {}
        if header.get('Currency', company.currency_id.name) != company.currency_id.name:
            raise UserError(_('The Inventory Valuation Summary of QuickBooks is in %(qb_currency)s and %(company)s works in '
                              '%(target)s.', qb_currency=header['Currency'], company=company.name,
                              target=company.currency_id.name))
        titles = [column.get('ColTitle') for column in (report.get('Columns') or {}).get('Column', [])]
        if not {'Qty', 'Asset Value'} <= set(titles):
            raise UserError(_('The Inventory Valuation Summary of QuickBooks has no Qty and Asset Value columns.'))
        quantity_at, value_at = titles.index('Qty'), titles.index('Asset Value')
        stock, problems = {}, []
        for cells in _report_rows(report):
            quantity, value = (float(cells[at].get('value') or 0) for at in (quantity_at, value_at))
            if not quantity and not value:
                continue
            template = self._qb_linked(project, 'item', cells[0]['id'])
            if not template or template.detailed_type != 'product' or not template.product_variant_id or quantity <= 0:
                problems.append(cells[0].get('value') or cells[0]['id'])
            else:
                stock[template.product_variant_id.with_company(company)] = (quantity, value)
        if problems:
            raise UserError(_('These items of the Inventory Valuation Summary are not loaded as storable products, or '
                              'their quantity is below zero, so no stock is loaded: %s. Load them, or fix their '
                              'quantity in QuickBooks, and load again.', ', '.join(problems)))
        if not stock:
            return stock, None
        cutoff = header.get('EndPeriod') or self.env['migration.staging.record'].search([
            ('project_id', '=', project.id), ('object_type', '=', TRIAL_BALANCE), ('source_id', '=', 'TrialBalance')],
            limit=1).normalized_code
        if not cutoff:
            raise UserError(_('The Inventory Valuation Summary of QuickBooks has no date.'))
        return stock, cutoff

    def _qb_stock_moves(self, company, stock, cutoff):
        """The stock into the main warehouse of the company at the end of the cut-off day, from a location of its own
        whose moves post no stock valuation entry (StockMove._account_entry_move below): the opening entry already
        brought the inventory account, in perpetual (real_time) valuation too. Each product is valued at QuickBooks'
        asset value: its cost is the value over the quantity (what standard and average cost value the stock at) and
        the valuation layer of its move has that value, to the cent."""
        warehouse = self.env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
        if not warehouse:
            raise UserError(_('%s has no warehouse to put the stock of QuickBooks in.', company.name))
        Location = self.env['stock.location'].with_company(company)
        source = Location.search([('name', '=', OPENING_STOCK), ('usage', '=', 'inventory'),
                                  ('company_id', '=', company.id)], limit=1) \
            or Location.create({'name': OPENING_STOCK, 'usage': 'inventory', 'company_id': company.id})
        # the last second of the cut-off day in UTC and in the company's time zone
        day_end = datetime.combine(fields.Date.to_date(cutoff), time(23, 59, 59))
        offset = fields.Datetime.context_timestamp(company.with_context(tz=company.partner_id.tz or 'UTC'),
                                                   day_end).utcoffset()
        moment = min(day_end, day_end - offset)
        for product, (quantity, value) in stock.items():
            product.standard_price = value / quantity
        label = _('QuickBooks stock at %s', cutoff)
        moves = self.env['stock.move'].with_company(company).create([{
            'name': label, 'product_id': product.id, 'product_uom': product.uom_id.id, 'product_uom_qty': quantity,
            'price_unit': value / quantity, 'location_id': source.id, 'location_dest_id': warehouse.lot_stock_id.id,
            'company_id': company.id, 'origin': label} for product, (quantity, value) in stock.items()])
        moves = moves._action_confirm()
        moves._action_assign()
        moves.picked = True
        moves = moves._action_done()
        currency = company.currency_id
        for move in moves:
            quantity, value = stock[move.product_id]
            for layer in move.sudo().stock_valuation_layer_ids:
                if currency.compare_amounts(layer.value, value):   # the cost rounded to its digits, times the quantity
                    layer.write(dict({'value': value, 'unit_cost': value / quantity},
                                     **({'remaining_value': value} if layer.remaining_qty else {})))
        moves.write({'date': moment})
        moves.move_line_ids.write({'date': moment})   # 17/18: the date of a move does not go to its lines
        return source

    def _encrypt_stored_secrets(self):
        """1.0.1 upgrade: encrypt what older versions stored in plain text (a token of the key is left alone)."""
        for connection in self.sudo():
            plain = {name: connection[name] for name in self._SECRET_FIELDS
                     if connection[name] and not _is_token(connection[name])}
            if plain:
                connection.write(plain)

    def _check_can_manage(self):
        """The secrets go to QuickBooks with every call: only who may change the connection uses them."""
        self.check_access_rights('write')
        self.check_access_rule('write')

    # FR-004: Credentials never logged; admin-only fields, read through sudo for whoever runs the migration
    def _get_oauth_client_secret(self):
        return decrypt_value(self.env, self.sudo().oauth_client_secret_encrypted)

    def _get_oauth_access_token(self):
        return decrypt_value(self.env, self.sudo().oauth_access_token_encrypted)

    def _get_oauth_refresh_token(self):
        return decrypt_value(self.env, self.sudo().oauth_refresh_token_encrypted)

    def _get_oauth_redirect_uri(self):
        return self.get_base_url() + '/qb/oauth/callback'

    def _compute_oauth_redirect_uri(self):
        for connection in self:
            connection.oauth_redirect_uri = connection._get_oauth_redirect_uri()

    def action_connect_qbo(self):
        """FR-002: start the authorization with Intuit (the controller keeps the state in the session)."""
        self.ensure_one()
        self._check_can_manage()
        if self.fgt_route == 'cloud':
            self.env['flexigotech.cloud'].ensure_service(FGT_MODULE, raise_error=True)
            if not self.oauth_client_id or not self.sudo().fgt_saved_at or not self.fgt_consent:
                raise UserError(_('Ask an administrator (Settings) to fill in the Client ID and the Client Secret of '
                                  'your Intuit app on this connection, with the consent to send them to FlexigoTech '
                                  'Cloud, first.'))
        elif not self.oauth_client_id or not self.sudo().oauth_client_secret_encrypted:
            if not self.env.user.has_group('base.group_system'):  # the Client Secret is a Settings-only field
                raise UserError(_('Ask an administrator (Settings) to fill in the Client ID and the Client Secret of '
                                  'your Intuit app on this connection first: only administrators see the secret.'))
            raise UserError(_('Fill in the Client ID and the Client Secret of your Intuit app first.'))
        return {'type': 'ir.actions.act_url', 'url': '/qb/oauth/authorize?connection_id=%d' % self.id, 'target': 'self'}

    # FR-005: Test connection action
    def action_test_connection(self):
        self.ensure_one()
        self._check_can_manage()
        if self.connection_type == 'oauth':
            return self._test_qbo_connection()
        elif self.connection_type == 'upload':
            return self._test_qbdt_upload()
        else:
            raise UserError(_("Unknown connection type"))

    def _test_qbo_connection(self):
        """FR-005: Validate QBO OAuth credentials against CompanyInfo"""
        try:
            response = self._qbo_send('GET', f"v3/company/{self.realm_id}/companyinfo/{self.realm_id}",
                                      params={'minorversion': self.minorversion})

            if response.status_code == 200:
                data = response.json()
                company_name = data.get('CompanyInfo', {}).get('CompanyName', 'Unknown')
                self.is_validated = True
                self.validation_message = f"Connection successful. Company: {company_name}, RealmId: {self.realm_id}"
            elif response.status_code == 401:
                self.is_validated = False
                self.validation_message = _('Connection failed: QuickBooks refused the access of this connection '
                                            '(HTTP 401). Connect it again with Connect to QuickBooks Online.')
            else:
                self.is_validated = False
                self.validation_message = f"Connection failed: HTTP {response.status_code}"

        except Exception as e:
            if self.fgt_route == 'cloud' and isinstance(e, (UserError, RedirectWarning)):
                raise   # FlexigoTech Cloud: no service or consent, or it refused; the button says so
            self.is_validated = False
            # FR-004: Never log secrets (our own messages carry none)
            self.validation_message = "Connection failed: %s" % (
                e.args[0] if isinstance(e, UserError) else str(e)[:100])
        
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Connection Test'),
                'message': self.validation_message,
                'type': 'success' if self.is_validated else 'danger',
            }
        }

    def _test_qbdt_upload(self):
        """The uploaded QuickBooks Desktop export: what Extract reads from it, or why it cannot be read."""
        try:
            records, other = self._qbdt_records()
            labels = {'account': _('accounts'), 'class': _('classes'), 'customer': _('customers'),
                      'vendor': _('vendors'), 'item': _('items')}
            self.is_validated = True
            self.validation_message = _('Extract reads %s.', ', '.join(
                '%d %s' % (len(rows), labels[object_type]) for object_type, rows in records.items()))
            if other:
                self.validation_message += ' ' + _('Not read: %s.', ', '.join(
                    '%s (%d)' % (name, count) for name, count in sorted(other.items())))
        except UserError as error:
            self.is_validated = False
            self.validation_message = error.args[0]
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Upload Validation'),
                'message': self.validation_message,
                'type': 'success' if self.is_validated else 'danger',
            }
        }

    # FR-002: Refresh token handling with rotation
    @api.private
    def refresh_access_token(self):
        """FR-002: Refresh OAuth access token, handling refresh token rotation"""
        self._check_can_manage()
        if self.fgt_route == 'cloud':
            return True   # FlexigoTech Cloud renews the access by itself: no token is kept here
        if not self.sudo().oauth_refresh_token_encrypted:
            raise UserError(_("No refresh token available"))

        # FR-002: Atomic update of both tokens. Intuit's token endpoint, grant_type refresh_token: it answers a new
        # access token (expires_in) and a refresh token (x_refresh_token_expires_in) that replaces the one sent
        reconnect = _('Connect it again with Connect to QuickBooks Online.')
        try:
            response = self._qbo_send('POST', INTUIT_TOKEN_URL, data={
                'grant_type': 'refresh_token', 'refresh_token': self._get_oauth_refresh_token()})
        except requests.RequestException as e:
            raise UserError(_('Odoo could not reach QuickBooks to renew the access (%s). Try again in a moment.',
                              type(e).__name__)) from None
        try:
            data = response.json() if response.status_code == 200 else {}
            vals = {'oauth_access_token_encrypted': data['access_token'],
                    'oauth_refresh_token_encrypted': data['refresh_token']}
            if data.get('x_refresh_token_expires_in'):
                vals['oauth_refresh_token_expiry'] = fields.Datetime.now() + timedelta(
                    seconds=int(data['x_refresh_token_expires_in']))
        except (ValueError, KeyError, TypeError, OverflowError):
            raise UserError(_('QuickBooks did not renew the access of this connection (HTTP %(status)s): its '
                              'authorization ended or was revoked. %(reconnect)s', status=response.status_code,
                              reconnect=reconnect)) from None
        self.sudo().write(vals)   # write() encrypts the tokens
        return True


class StockMove(models.Model):
    _inherit = 'stock.move'

    def _account_entry_move(self, qty, description, svl_id, cost):
        """The QuickBooks stock at the cut-off comes from its own opening location and posts no stock valuation entry:
        the opening entry already brought the inventory account (19.0 gets the same from a location with no valuation
        account, which 17/18 do not have)."""
        if self.location_id.usage == 'inventory' and self.location_id.name == OPENING_STOCK:
            return []
        return super()._account_entry_move(qty, description, svl_id, cost)


class MigrationRun(models.Model):
    _inherit = 'migration.run'

    def _check_engine_runs(self, run_type):
        """Extract on a QuickBooks connection that cannot extract says why, before the guard and before queueing."""
        super()._check_engine_runs(run_type)
        if run_type == 'extract':
            for run in self.filtered(lambda r: r.source_ref._name == 'qb.connection'):
                run.source_ref._qb_check_extract()

    def _load_next_batch(self):
        """Cola 1112, R-k of equipo-marc (I1): a QuickBooks Online company of another edition, localization or home
        currency than the company of the project loads nothing: the run fails with why before each batch (the engine
        logs the error of one record and goes on with the others). Load again once the company is the right one."""
        conn = self.source_ref
        if conn and conn._name == 'qb.connection' and conn.exists():
            try:
                conn._qb_check_company(self.project_id)
            except UserError as error:
                self.write({'state': 'failed', 'error_messages': error.args[0]})
                return None
        return super(MigrationRun, self.with_context(qb_load_run=self.id))._load_next_batch()

class MigrationProject(models.Model):
    _inherit = 'migration.project'

    def action_qb_delete_staging(self):
        """Delete the staging of a loaded project (button, Migration Managers): the records as QuickBooks gave them, with
        the names, emails and phones of customers and vendors. What was loaded into Odoo stays, and so do the links
        that keep loading again from creating anything twice. Extract fills the staging again."""
        if not self.env.user.has_group('flexigo_migration_base.group_migration_manager'):
            raise AccessError(_('Only members of the Migration Manager group delete the staging of a project.'))
        self.check_access_rights('read')
        self.check_access_rule('read')
        for project in self:
            if project.status not in ('loaded', 'reconciled', 'live'):
                raise UserError(_('Delete the staging of %s once it is loaded: Load reads it.', project.name))
            if self.env['migration.run'].search_count([('project_id', '=', project.id),
                                                       ('state', 'in', ('queued', 'running', 'paused'))]):
                raise UserError(_('A run of %s is still going on: wait until it ends.', project.name))
        self.env['migration.staging.record'].sudo().search([('project_id', 'in', self.ids)]).unlink()
        return True


class MigrationReconciliation(models.Model):
    _inherit = 'migration.reconciliation'

    def action_qb_sign_off(self):
        """Sign off reconciliation lines (button): members of QuickBooks Migration / Reviewer, with their name and the
        time; the other internal users only read them."""
        if not self.env.user.has_group(
                'flexigo_quickbooks_to_odoo_19_accounting_migration_wiza.group_migration_reviewer'):
            raise AccessError(_('Only members of QuickBooks Migration / Reviewer sign off the reconciliation.'))
        self.check_access_rights('read')
        self.check_access_rule('read')
        self.sudo().write({'signed_off': True, 'signed_off_by': self.env.uid,
                           'signed_off_date': fields.Datetime.now()})
        return True

    _QB_SIGN_OFF_FIELDS = {'signed_off', 'signed_off_by', 'signed_off_date'}

    def _qb_check_sign_off_vals(self, vals_list, new=False):
        # only Sign Off signs, as superuser after checking the reviewer: nobody signs in a reviewer's name (R-k 524);
        # a new line may say it is not signed (the form sends the default)
        if not self.env.su and any(name in vals and (vals[name] or not new)
                                   for vals in vals_list for name in self._QB_SIGN_OFF_FIELDS):
            raise AccessError(_('Only Sign Off, by a member of QuickBooks Migration / Reviewer, signs off the '
                                'reconciliation.'))

    @api.model_create_multi
    def create(self, vals_list):
        self._qb_check_sign_off_vals(vals_list, new=True)
        return super().create(vals_list)

    # a duplicate is a new line nobody signed (it would otherwise carry the reviewer's signature into create)
    signed_off = fields.Boolean(copy=False)
    signed_off_by = fields.Many2one(copy=False)
    signed_off_date = fields.Datetime(copy=False)

    # what the reviewer signs: the line, its amounts and what decides whether they match
    _QB_SIGNED_FIGURES = ('project_id', 'reconciliation_type', 'account_code', 'source_amount', 'target_amount',
                          'tolerance', 'variance', 'within_tolerance', 'is_blocking')

    def write(self, vals):
        self._qb_check_sign_off_vals([vals])
        figures = [name for name in self._QB_SIGNED_FIGURES if name in vals]
        signed = self.filtered('signed_off') if figures else self.browse()
        before = {line.id: [line[name] for name in figures] for line in signed}
        result = super().write(vals)
        # a signed figure that changes (an edit, or a new load with other amounts) takes the signature off: the
        # reviewer signs again what is there now (Cola 524, delta of the R-k)
        changed = signed.filtered(lambda line: [line[name] for name in figures] != before[line.id])
        if changed:
            _logger.info('Reconciliation lines %s: a signed figure changed (%s), signature taken off', changed.ids,
                         ', '.join(figures))
            changed.sudo().write({'signed_off': False, 'signed_off_by': False, 'signed_off_date': False})
        return result


class MigrationStagingRecord(models.Model):
    _inherit = 'migration.staging.record'

    def unlink(self):
        # the staging goes with Delete Staging of a loaded project (its checks, then as superuser), not row by row;
        # qb.staging (its own table, Cola 259) inherits this class and keeps its delete
        if self._name == 'migration.staging.record' and not self.env.su:
            raise AccessError(_('Delete the staging with Delete Staging on the migration project, once it is loaded.'))
        return super().unlink()


class MigrationRecordLink(models.Model):
    _inherit = 'migration.record.link'

    def unlink(self):
        # a link says what was loaded: without it, the next load creates that record again
        if not self.env.su:
            raise AccessError(_('A migration link says what was loaded into Odoo: without it, the next load would '
                                'create that record twice.'))
        return super().unlink()

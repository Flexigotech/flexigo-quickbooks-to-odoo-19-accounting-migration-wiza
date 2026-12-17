# -*- coding: utf-8 -*-
"""18.0.1.1.0, BW step 4b-2b: what makes the migration add up. The Trial Balance of QuickBooks at its end date becomes
ONE posted opening entry (in the journal Odoo's own opening entry takes: the first general journal of the company), one
line per mapped account with its balance; the receivable and payable accounts are not one line but one per open invoice
or bill (partner by its link, DocNumber as label, DueDate as due date, Balance as amount, in its currency), so they can
be matched with payments in Odoo and no invoice is created (its taxes and income are already in the balances). What the
open items do not cover is not hidden: it stays on the account with no partner and the A/R or A/P tie-out shows it.
Then Odoo's balance at the end date against QuickBooks', account by account, in migration.reconciliation: what does not
match (0.01) blocks «reconciled». Staged by the real extraction and loaded by the real engine (migration.run)."""
import re
from datetime import timedelta
from unittest.mock import MagicMock, patch

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import file_open

from . import test_qb_load
from .test_fgt_cloud import RelayStandIn, _response
from .test_qb_extract import QUERY, _inventory_valuation, _queried

CUTOFF = '2026-10-31'
HTTP_GET = 'odoo.addons.flexigo_quickbooks_to_odoo_19_accounting_migration_wiza.models.qb_connection.requests.get'


def _ref(value, name):
    return {'value': value, 'name': name}


def _row(account_id, name, debit='', credit=''):
    """A row of Intuit's Trial Balance report: the account (its Id) and its Debit or Credit, as text."""
    return {'ColData': [{'value': name, 'id': account_id}, {'value': debit}, {'value': credit}]}


@tagged('post_install', '-at_install')
class TestQbOpening(RelayStandIn, TransactionCase):
    # the helpers of the master data tests (the module, not the class: its tests are not run twice)
    _engine = test_qb_load.TestQbLoad._engine
    _load = test_qb_load.TestQbLoad._load
    _loaded = test_qb_load.TestQbLoad._loaded

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.usd, cls.eur = cls.env.ref('base.USD'), cls.env.ref('base.EUR')
        cls.eur.active = True
        cls.company = cls.env['res.company'].create({'name': 'QB opening Co', 'currency_id': cls.usd.id})
        cls.project = cls.env['migration.project'].create({'name': 'QB opening', 'source_type': 'qbo',
                                                           'company_id': cls.company.id})
        cls.journal = cls.env['account.journal'].create({'name': 'Miscellaneous', 'code': 'QBMSC', 'type': 'general',
                                                         'company_id': cls.company.id})
        Account = cls.env['account.account'].with_company(cls.company)
        cls.accounts = {code: Account.create({'name': code, 'code': code, 'account_type': kind,
                                              'company_ids': [Command.set(cls.company.ids)]})
                        for code, kind in (('QB1010', 'asset_cash'), ('QB1200', 'asset_receivable'),
                                           ('QB2000', 'liability_payable'), ('QB3000', 'equity'),
                                           ('QB4000', 'income'), ('QB6000', 'expense'))}

    def setUp(self):
        super().setUp()
        self._stand_in()
        self.relay.side_effect = self._intuit
        self.connection = self._new(fgt_consent=True, company_id=self.company.id)
        accounts = (('33', 'Checking', 'QB1010', 'Bank'), ('84', 'Accounts Receivable (A/R)', 'QB1200',
                                                            'Accounts Receivable'),
                    ('91', 'Accounts Payable (A/P)', 'QB2000', 'Accounts Payable'),
                    ('92', 'Retained Earnings', 'QB3000', 'Equity'), ('79', 'Sales', 'QB4000', 'Income'),
                    ('60', 'Rent', 'QB6000', 'Expense'))
        self.intuit = {
            'Account': [{'Id': i, 'Name': name, 'FullyQualifiedName': name, 'AcctNum': code, 'AccountType': kind,
                         'Active': True} for i, name, code, kind in accounts],
            'TaxCode': [], 'Term': [], 'Class': [], 'Department': [], 'Item': [],
            'Customer': [{'Id': '1', 'DisplayName': "Amy's Bird Sanctuary", 'Active': True},
                         {'Id': '2', 'DisplayName': 'Jardins de Lyon', 'Active': True}],
            'Vendor': [{'Id': '56', 'DisplayName': "Bob's Burger Joint", 'Active': True}],
            'Invoice': [
                {'Id': '130', 'DocNumber': '1037', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
                 'DueDate': '2026-11-30', 'CurrencyRef': _ref('USD', 'United States Dollar'), 'TotalAmt': 362.07,
                 'Balance': 300.0},
                # in euros: Balance in its currency, HomeBalance in the home currency (Finance.xsd, Invoice)
                {'Id': '131', 'DocNumber': '1038', 'CustomerRef': _ref('2', 'Jardins de Lyon'),
                 'DueDate': '2026-12-15', 'CurrencyRef': _ref('EUR', 'Euro'), 'ExchangeRate': 1.2, 'TotalAmt': 100.0,
                 'Balance': 100.0, 'HomeBalance': 120.0},
            ],
            'Bill': [{'Id': '150', 'DocNumber': 'B-77', 'VendorRef': _ref('56', "Bob's Burger Joint"),
                      'DueDate': '2026-11-20', 'Balance': 108.09}],
            'CreditMemo': [], 'VendorCredit': [],   # test_08
        }
        self.inventory = []   # the rows of the Inventory Valuation Summary: test_qb_stock
        self.downloads = {}   # Cola 1115: Attachable Id -> the URL the download endpoint answers
        # debit 1000 + 420 + 200 = credit 108.09 + 911.91 + 600 = 1620
        self.trial_balance = [_row('33', 'Checking', '1000.00'), _row('84', 'Accounts Receivable (A/R)', '420.00'),
                              _row('60', 'Rent', '200.00'), _row('91', 'Accounts Payable (A/P)', credit='108.09'),
                              _row('92', 'Retained Earnings', credit='911.91'), _row('79', 'Sales', credit='600.00')]

    def _intuit(self, module, platform, method, path, **kwargs):
        """Intuit behind the relay: one short page per entity, and the report at its end date (Header.EndPeriod)."""
        params = kwargs.get('params') or {}
        if path.endswith('/reports/TrialBalance'):
            total = {'Summary': {'ColData': [{'value': 'TOTAL'}, {'value': ''}, {'value': ''}]}, 'type': 'Section',
                     'group': 'GrandTotal'}
            return _response(200, {
                'Header': {'ReportName': 'TrialBalance', 'EndPeriod': CUTOFF, 'Currency': 'USD'},
                'Columns': {'Column': [{'ColTitle': '', 'ColType': 'Account'}, {'ColTitle': 'Debit', 'ColType': 'Money'},
                                       {'ColTitle': 'Credit', 'ColType': 'Money'}]},
                'Rows': {'Row': [*self.trial_balance, total]}})
        if path.endswith('/reports/InventoryValuationSummary'):
            return _response(200, _inventory_valuation(CUTOFF, self.inventory))
        if '/download/' in path:   # Cola 1115: a new TempDownloadUri of an attachment, in text
            response = _response(200)
            response.text = self.downloads.get(path.rsplit('/', 1)[1], '')
            return response
        entity, where, start, _size = QUERY.fullmatch(params['query']).groups()
        rows = _queried(self.intuit.get(entity, []), where) if start == '1' else []
        if where and where.startswith('TxnDate >= '):   # Cola 1115: the history months
            rows = [row for row in rows if row.get('TxnDate', '') >= where.split("'")[1]]
        elif where == "Balance > '0'":
            rows = [row for row in rows if float(row.get('Balance') or 0) > 0]
        return _response(200, {'QueryResponse': {entity: rows} if rows else {}})

    def _moves(self):
        return self.env['account.move'].search([('company_id', '=', self.company.id)])

    def _lines(self, code):
        return self._loaded('custom', 'TrialBalance').line_ids.filtered(
            lambda line: line.account_id == self.accounts[code])

    def _tie_out(self, kind, code):
        line = self.project.reconciliation_line_ids.filtered(
            lambda r: r.reconciliation_type == kind and r.account_code == code)
        return line.source_amount, line.target_amount, line.is_blocking

    def _to_loaded(self):
        for status in ('connected', 'extracted', 'mapped', 'validated', 'loaded'):
            self.project.status = status

    def test_01_one_posted_opening_entry_with_receivables_and_payables_by_open_item(self):
        load = self._load()
        move = self._loaded('custom', 'TrialBalance')
        self.assertEqual(self._moves(), move, load.error_messages)
        self.assertEqual((move.move_type, move.state, move.date, move.journal_id, move.company_id, move.currency_id),
                         ('entry', 'posted', fields.Date.to_date(CUTOFF), self.journal, self.company, self.usd))
        self.assertEqual({code: sum(self._lines(code).mapped('balance')) for code in self.accounts},
                         {'QB1010': 1000.0, 'QB1200': 420.0, 'QB2000': -108.09, 'QB3000': -911.91, 'QB4000': -600.0,
                          'QB6000': 200.0})
        self.assertEqual(len(self._lines('QB1010')), 1)
        amy, lyon, bob = self._loaded('customer', '1'), self._loaded('customer', '2'), self._loaded('vendor', '56')
        self.assertEqual(sorted((line.name, line.partner_id.id, str(line.date_maturity), line.balance)
                                for line in self._lines('QB1200')),
                         [('1037', amy.id, '2026-11-30', 300.0), ('1038', lyon.id, '2026-12-15', 120.0)])
        self.assertEqual([(line.name, line.partner_id, str(line.date_maturity), line.balance)
                          for line in self._lines('QB2000')], [('B-77', bob, '2026-11-20', -108.09)])
        self.assertEqual(load.records_failed, 0, load.error_messages)   # no invoice or bill is created
        for staging in self.env['migration.staging.record'].search([('project_id', '=', self.project.id),
                                                                    ('object_type', 'in', ('invoice', 'bill'))]):
            self.assertIsNone(self.connection._migration_load_vals(staging))

    def test_02_an_open_item_in_another_currency_keeps_it(self):
        self._load()
        euros = self._lines('QB1200').filtered(lambda line: line.name == '1038')
        self.assertEqual((euros.currency_id, euros.amount_currency, euros.balance), (self.eur, 100.0, 120.0))
        dollars = self._lines('QB1200').filtered(lambda line: line.name == '1037')
        self.assertEqual((dollars.currency_id, dollars.amount_currency, dollars.balance), (self.usd, 300.0, 300.0))

    def test_03_a_trial_balance_that_does_not_balance_creates_nothing(self):
        self.trial_balance[4] = _row('92', 'Retained Earnings', credit='900.00')
        load = self._load()
        self.assertFalse(self._moves())
        self.assertFalse(self._loaded('custom', 'TrialBalance'))
        self.assertIn('custom TrialBalance: ', load.error_messages)
        self.assertIn('does not balance', load.error_messages)

    def test_04_loading_again_does_not_duplicate(self):
        self._load()
        move, tie_outs = self._loaded('custom', 'TrialBalance'), self.project.reconciliation_line_ids
        self._load()
        self.assertEqual(self._moves(), move)
        self.assertEqual(self.project.reconciliation_line_ids, tie_outs)
        self.assertEqual(self.env['migration.record.link'].search_count([('project_id', '=', self.project.id),
                                                                        ('object_type', '=', 'custom')]), 1)

    def test_05_odoo_matches_quickbooks_account_by_account_so_it_can_be_reconciled(self):
        self._load()
        trial_balance = self.project.reconciliation_line_ids.filtered(
            lambda r: r.reconciliation_type == 'trial_balance')
        self.assertEqual(sorted(trial_balance.mapped('account_code')), sorted(self.accounts))
        self.assertEqual(self._tie_out('trial_balance', 'QB1010'), (1000.0, 1000.0, False))
        self.assertEqual(self._tie_out('ar_aging', 'QB1200'), (420.0, 420.0, False))
        self.assertEqual(self._tie_out('ap_aging', 'QB2000'), (-108.09, -108.09, False))
        self.assertEqual(set(self.project.reconciliation_line_ids.mapped('tolerance')), {0.01})
        self.assertFalse(self.project.reconciliation_line_ids.filtered('is_blocking'))
        self._to_loaded()
        self.project.status = 'reconciled'
        self.assertEqual(self.project.status, 'reconciled')

    def test_06_receivables_the_open_items_do_not_cover_are_a_difference_that_blocks_reconciled(self):
        self.trial_balance[1] = _row('84', 'Accounts Receivable (A/R)', '500.00')
        self.trial_balance[4] = _row('92', 'Retained Earnings', credit='991.91')
        load = self._load()
        # the entry adds up: the 80.00 no open item covers stays on the account, with no partner, and is shown
        self.assertEqual([(line.partner_id, line.balance) for line in self._lines('QB1200') if not line.partner_id],
                         [(self.env['res.partner'], 80.0)], load.error_messages)
        self.assertEqual(self._tie_out('trial_balance', 'QB1200'), (500.0, 500.0, False))
        self.assertEqual(self._tie_out('ar_aging', 'QB1200'), (500.0, 420.0, True))
        self._to_loaded()
        with self.assertRaises(UserError):
            self.project.status = 'reconciled'

    def test_07_what_odoo_has_besides_the_opening_shows_in_the_tie_out(self):
        self._load()
        entry = self.env['account.move'].with_company(self.company).create({
            'journal_id': self.journal.id, 'date': CUTOFF, 'line_ids': [
                Command.create({'account_id': self.accounts['QB6000'].id, 'balance': 50.0}),
                Command.create({'account_id': self.accounts['QB1010'].id, 'balance': -50.0})]})
        entry.action_post()
        self._load()
        self.assertEqual(self._tie_out('trial_balance', 'QB1010'), (1000.0, 950.0, True))
        self.assertEqual(self._tie_out('trial_balance', 'QB6000'), (200.0, 250.0, True))
        self._to_loaded()
        with self.assertRaises(UserError):
            self.project.status = 'reconciled'

    def test_08_unapplied_credit_notes_are_open_items_with_the_opposite_sign(self):
        """What is left of a credit memo (RemainingCredit) is a credit on the receivables and of a vendor credit
        (Balance) a debit on the payables (Finance.xsd). In another currency they are at their ExchangeRate: neither has
        a home amount of what is left. One fully applied gives no line."""
        self.intuit['CreditMemo'] = [
            {'Id': '160', 'DocNumber': 'CM-9', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
             'CurrencyRef': _ref('USD', 'United States Dollar'), 'TotalAmt': 80.0, 'Balance': 50.0,
             'RemainingCredit': 50.0},
            {'Id': '161', 'DocNumber': 'CM-10', 'CustomerRef': _ref('2', 'Jardins de Lyon'),
             'CurrencyRef': _ref('EUR', 'Euro'), 'ExchangeRate': 1.2, 'TotalAmt': 10.0, 'RemainingCredit': 10.0}]
        self.intuit['VendorCredit'] = [
            {'Id': '170', 'DocNumber': 'VC-3', 'VendorRef': _ref('56', "Bob's Burger Joint"), 'TotalAmt': 8.09,
             'Balance': 8.09},
            {'Id': '171', 'DocNumber': 'VC-4', 'VendorRef': _ref('56', "Bob's Burger Joint"), 'TotalAmt': 5.0,
             'Balance': 0}]
        # A/R 420 - 50 - 12 = 358, A/P 108.09 - 8.09 = 100: debit 1000 + 358 + 200 = credit 100 + 858 + 600 = 1558
        self.trial_balance[1] = _row('84', 'Accounts Receivable (A/R)', '358.00')
        self.trial_balance[3] = _row('91', 'Accounts Payable (A/P)', credit='100.00')
        self.trial_balance[4] = _row('92', 'Retained Earnings', credit='858.00')
        load = self._load()
        move = self._loaded('custom', 'TrialBalance')
        self.assertEqual(move.state, 'posted', load.error_messages)
        self.assertEqual(self.usd.compare_amounts(sum(move.line_ids.mapped('debit')),
                                                  sum(move.line_ids.mapped('credit'))), 0)
        amy, lyon, bob = self._loaded('customer', '1'), self._loaded('customer', '2'), self._loaded('vendor', '56')
        self.assertEqual(sorted((line.name, line.partner_id.id, line.currency_id.name, line.amount_currency,
                                 line.balance) for line in self._lines('QB1200')),
                         [('1037', amy.id, 'USD', 300.0, 300.0), ('1038', lyon.id, 'EUR', 100.0, 120.0),
                          ('CM-10', lyon.id, 'EUR', -10.0, -12.0), ('CM-9', amy.id, 'USD', -50.0, -50.0)])
        self.assertEqual(sorted((line.name, line.partner_id.id, line.balance) for line in self._lines('QB2000')),
                         [('B-77', bob.id, -108.09), ('VC-3', bob.id, 8.09)])
        # the open items cover the receivables and payables of QuickBooks: nothing is left without a partner
        self.assertEqual(self._tie_out('ar_aging', 'QB1200'), (358.0, 358.0, False))
        self.assertEqual(self._tie_out('ap_aging', 'QB2000'), (-100.0, -100.0, False))
        self.assertFalse(self.project.reconciliation_line_ids.filtered('is_blocking'))
        self._to_loaded()
        self.project.status = 'reconciled'
        self.assertEqual(self.project.status, 'reconciled')
        staged = self.env['migration.staging.record'].search([
            ('project_id', '=', self.project.id), ('object_type', 'in', ('creditmemo', 'vendorcredit'))])
        self.assertEqual(sorted(staged.mapped('source_id')), ['160', '161', '170', '171'])
        for staging in staged:
            self.assertIsNone(self.connection._migration_load_vals(staging))   # no credit note is created

    def test_09_the_accounts_inside_sections_of_the_trial_balance_are_in_the_opening(self):
        """A row of an Intuit report is a section (Header, Rows, Summary) or a data row (ColData), Report.xsd Row:
        the accounts inside sections, nested too, are balances like the rest and nothing else counts."""
        def section(name, rows):
            return {'type': 'Section', 'Header': {'ColData': [{'value': name}, {'value': ''}, {'value': ''}]},
                    'Rows': {'Row': rows},
                    'Summary': {'ColData': [{'value': 'Total %s' % name}, {'value': '9999.00'}, {'value': ''}]}}
        rows = self.trial_balance
        self.trial_balance = [rows[0], section('Assets', [rows[1], section('Expenses', [rows[2]])]), *rows[3:]]
        load = self._load()
        move = self._loaded('custom', 'TrialBalance')
        self.assertEqual(move.state, 'posted', load.error_messages)
        self.assertEqual({code: sum(self._lines(code).mapped('balance')) for code in self.accounts},
                         {'QB1010': 1000.0, 'QB1200': 420.0, 'QB2000': -108.09, 'QB3000': -911.91, 'QB4000': -600.0,
                          'QB6000': 200.0})
        self.assertEqual(self._tie_out('trial_balance', 'QB6000'), (200.0, 200.0, False))

    def test_10_a_mapping_changed_after_a_load_is_the_account_of_the_opening(self):
        """R-k of marc (BW4, I-1): the link of an account the user maps follows the mapping. A first load that leaves no
        opening (the Trial Balance does not balance), then Checking mapped to another account of the chart: the opening
        of the next load is on that account, not on the one of the first load."""
        self.trial_balance[4] = _row('92', 'Retained Earnings', credit='900.00')
        self._load()
        self.assertEqual(self._loaded('account', '33'), self.accounts['QB1010'])
        other = self.env['account.account'].with_company(self.company).create({
            'name': 'Checking 2', 'code': 'QB1011', 'account_type': 'asset_cash',
            'company_ids': [Command.set(self.company.ids)]})
        self.project.mapping_set_id = self.env['migration.mapping.set'].create({
            'name': 'QB opening map', 'version': 'r2', 'project_id': self.project.id})
        self.env['migration.mapping.value'].create({
            'mapping_set_id': self.project.mapping_set_id.id, 'category': 'account_type', 'source_value': '33',
            'target_model': 'account.account', 'target_record_id': other.id})
        self.trial_balance[4] = _row('92', 'Retained Earnings', credit='911.91')
        load = self._load()
        self.assertEqual(self._loaded('account', '33'), other, load.error_messages)
        move = self._loaded('custom', 'TrialBalance')
        self.assertTrue(move, load.error_messages)
        self.assertEqual(sum(move.line_ids.filtered(lambda line: line.account_id == other).mapped('balance')), 1000.0)
        self.assertFalse(self._lines('QB1010'))

    def test_11_another_project_of_the_same_company_posts_no_second_opening(self):
        """R-k of marc (BW4, I-2): the opening of a company is made once, whatever the project: a second project of the
        same company loading the same QuickBooks company says so and posts nothing."""
        self._load()
        first = self._loaded('custom', 'TrialBalance')
        self.assertTrue(first)
        self.project = self.env['migration.project'].create({'name': 'QB opening again', 'source_type': 'qbo',
                                                             'company_id': self.company.id})
        self.connection = self._new(fgt_consent=True, company_id=self.company.id)
        load = self._load()
        self.assertEqual(self._moves(), first)
        self.assertFalse(self._loaded('custom', 'TrialBalance'))
        self.assertIn('QB opening', load.error_messages)
        self.assertIn('already', load.error_messages)

    def test_12_an_inactive_account_with_a_balance_and_an_inactive_customer_with_an_open_invoice(self):
        """Cola 1416: QuickBooks soft-deletes an account or a customer and keeps the references to it, so the Trial
        Balance at the cut-off can have a balance on an inactive account and an open invoice an inactive customer.
        Before 1.1.3 neither was extracted and the load stopped for good (mapping them did not help: they never came).
        Now the account comes archived (deprecated in 17 and 18), the customer archived, and the opening posts on them
        and ties out."""
        self.intuit['Account'].append({'Id': '95', 'Name': 'Old savings', 'FullyQualifiedName': 'Old savings',
                                       'AcctNum': 'QB1020', 'AccountType': 'Bank', 'Active': False})
        self.intuit['Customer'].append({'Id': '3', 'DisplayName': 'Closed shop', 'Active': False})
        self.intuit['Invoice'].append({'Id': '132', 'DocNumber': '1039', 'CustomerRef': _ref('3', 'Closed shop'),
                                       'DueDate': '2026-11-10', 'TotalAmt': 80.0, 'Balance': 80.0})
        # the user gives the code of the account to create for it (no account of the chart has QB1020)
        self.project.mapping_set_id = self.env['migration.mapping.set'].create({
            'name': 'QB opening map', 'version': '1416', 'project_id': self.project.id})
        self.env['migration.mapping.value'].create({
            'mapping_set_id': self.project.mapping_set_id.id, 'category': 'account_type', 'source_value': '95',
            'target_model': 'account.account', 'target_code': 'QB1020'})
        # debit 1000 + 500 + 200 + 50 = credit 108.09 + 1041.91 + 600 = 1750
        self.trial_balance[1] = _row('84', 'Accounts Receivable (A/R)', '500.00')
        self.trial_balance[4] = _row('92', 'Retained Earnings', credit='1041.91')
        self.trial_balance.append(_row('95', 'Old savings (deleted)', '50.00'))
        load = self._load()
        move = self._loaded('custom', 'TrialBalance')
        self.assertEqual(move.state, 'posted', load.error_messages)
        savings, shop = self._loaded('account', '95'), self._loaded('customer', '3')
        self.assertEqual(savings.code, 'QB1020')
        self.assertTrue(savings.deprecated if 'deprecated' in savings._fields else not savings.active)
        self.assertFalse(shop.active)
        self.assertEqual(sum(move.line_ids.filtered(lambda line: line.account_id == savings).mapped('balance')), 50.0)
        self.assertIn(('1039', shop.id, 80.0), [(line.name, line.partner_id.id, line.balance)
                                                for line in self._lines('QB1200')])
        self.assertEqual(self._tie_out('trial_balance', 'QB1020'), (50.0, 50.0, False))
        self.assertEqual(self._tie_out('ar_aging', 'QB1200'), (500.0, 500.0, False))
        self.assertFalse(self.project.reconciliation_line_ids.filtered('is_blocking'))

    # Cola 1116: what the customer still works on at the cut-off. Intuit's schema (QuickBooks-V3-Java-SDK, Finance.xsd):
    # Estimate (TxnStatus Pending, Accepted, Closed, Rejected; LinkedTxn its Invoice once converted; ExpirationDate,
    # CustomerMemo), PurchaseOrder (POStatus Open or Closed, PurchaseOrderStatusEnum; LinkedTxn its Bill; DueDate, Memo),
    # their Line (SalesItemLineDetail / ItemBasedExpenseLineDetail: ItemRef, Qty, UnitPrice, TaxCodeRef; DescriptionOnly;
    # DiscountLineDetail: PercentBased, DiscountPercent; SubTotalLineDetail; GroupLineDetail with its own Line) and
    # ExchangeRate (SourceCurrencyCode, TargetCurrencyCode, Rate: home units for one unit of the source, AsOfDate).
    def _item(self):
        self.intuit['Item'] = [{'Id': '11', 'Name': 'Pump', 'FullyQualifiedName': 'Pump', 'Type': 'NonInventory',
                                'UnitPrice': 10.0, 'Active': True}]

    @staticmethod
    def _sales_line(qty, price, kind='SalesItemLineDetail'):
        return {'DetailType': kind, 'Amount': qty * price, 'Description': 'Pump %s' % qty,
                kind: {'ItemRef': _ref('11', 'Pump'), 'Qty': qty, 'UnitPrice': price}}

    def _orders(self, model):
        return self.env[model].search([('company_id', '=', self.company.id)], order='id')

    def test_13_open_estimates_are_quotations_and_the_others_stay_in_quickbooks(self):
        self._item()
        chf = self.env.ref('base.CHF')
        chf.active = False
        self.intuit['Estimate'] = [
            {'Id': '41', 'DocNumber': 'E-41', 'TxnStatus': 'Pending', 'TxnDate': '2026-10-20',
             'ExpirationDate': '2026-11-20', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
             'CustomerMemo': {'value': 'Thanks'}, 'Line': [
                 self._sales_line(2, 10.0), {'DetailType': 'DescriptionOnly', 'Description': 'Installed on site'},
                 {'DetailType': 'GroupLineDetail', 'GroupLineDetail': {'Line': [self._sales_line(1, 30.0)]}},
                 {'DetailType': 'SubTotalLineDetail', 'Amount': 50.0, 'SubTotalLineDetail': {}},
                 {'DetailType': 'DiscountLineDetail', 'Amount': 5.0,
                  'DiscountLineDetail': {'PercentBased': True, 'DiscountPercent': 10}}]},
            # accepted, in Swiss francs (a currency not active in Odoo): a quotation in its currency
            {'Id': '42', 'DocNumber': 'E-42', 'TxnStatus': 'Accepted', 'TxnDate': '2026-10-21',
             'CustomerRef': _ref('2', 'Jardins de Lyon'), 'CurrencyRef': _ref('CHF', 'Swiss Franc'),
             'Line': [self._sales_line(3, 12.5)]},
            {'Id': '43', 'TxnStatus': 'Closed', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
             'Line': [self._sales_line(1, 10.0)]},
            {'Id': '44', 'TxnStatus': 'Rejected', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
             'Line': [self._sales_line(1, 10.0)]},
            {'Id': '45', 'TxnStatus': 'Accepted', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
             'LinkedTxn': [{'TxnId': '130', 'TxnType': 'Invoice'}], 'Line': [self._sales_line(1, 10.0)]},
        ]
        load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        orders = self._orders('sale.order')
        self.assertEqual(orders, self._loaded('estimate', '41') | self._loaded('estimate', '42'))
        first, second = orders
        self.assertEqual((first.state, first.partner_id, first.origin, str(first.validity_date), first.currency_id),
                         ('draft', self._loaded('customer', '1'), 'Estimate E-41', '2026-11-20', self.usd))
        self.assertIn('Thanks', str(first.note))
        self.assertEqual([(line.display_type or 'product', line.product_uom_qty, line.price_unit, line.discount)
                          for line in first.order_line],
                         [('product', 2.0, 10.0, 10.0), ('line_note', 0.0, 0.0, 0.0), ('product', 1.0, 30.0, 10.0)])
        self.assertEqual(first.amount_untaxed, 45.0)
        self.assertEqual(first.order_line[0].product_id, self._loaded('item', '11').product_variant_id)
        self.assertTrue(chf.active)
        self.assertEqual((second.state, second.currency_id, second.amount_untaxed), ('draft', chf, 37.5))
        for source_id in ('43', '44', '45'):
            staging = self.env['migration.staging.record'].search([
                ('project_id', '=', self.project.id), ('object_type', '=', 'estimate'), ('source_id', '=', source_id)])
            self.assertIsNone(self.connection._migration_load_vals(staging))
        first.order_line[0].product_uom_qty = 4   # edited in Odoo: loading again changes and duplicates nothing
        self._engine('load')
        self.assertEqual(self._orders('sale.order'), orders)
        self.assertEqual(first.order_line[0].product_uom_qty, 4.0)

    def test_14_open_purchase_orders_are_purchase_orders_and_the_closed_ones_stay_in_quickbooks(self):
        self._item()
        line = self._sales_line(5, 8.0, 'ItemBasedExpenseLineDetail')
        self.intuit['PurchaseOrder'] = [
            # nothing received or billed yet: the vendor has it, Odoo confirms it and waits for the goods
            {'Id': '61', 'DocNumber': 'PO-61', 'POStatus': 'Open', 'TxnDate': '2026-10-15', 'DueDate': '2026-11-05',
             'VendorRef': _ref('56', "Bob's Burger Joint"), 'Memo': 'Back door', 'Line': [line]},
            # partly billed (a LinkedTxn to its Bill): a request for quotation, so nothing is billed twice
            {'Id': '62', 'DocNumber': 'PO-62', 'POStatus': 'Open', 'VendorRef': _ref('56', "Bob's Burger Joint"),
             'LinkedTxn': [{'TxnId': '150', 'TxnType': 'Bill'}], 'Line': [line]},
            {'Id': '63', 'POStatus': 'Closed', 'VendorRef': _ref('56', "Bob's Burger Joint"), 'Line': [line]},
        ]
        load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        orders = self._orders('purchase.order')
        self.assertEqual(orders, self._loaded('purchaseorder', '61') | self._loaded('purchaseorder', '62'))
        confirmed, draft = orders
        self.assertEqual((confirmed.state, confirmed.partner_id, confirmed.origin, confirmed.currency_id,
                          confirmed.amount_untaxed), ('purchase', self._loaded('vendor', '56'), 'PurchaseOrder PO-61',
                                                      self.usd, 40.0))
        self.assertEqual((confirmed.order_line.product_qty, confirmed.order_line.price_unit,
                          str(confirmed.order_line.date_planned.date())), (5.0, 8.0, '2026-11-05'))
        self.assertIn('Back door', str(confirmed['note' if 'note' in confirmed._fields else 'notes']))
        self.assertEqual(draft.state, 'draft')
        self._engine('load')
        self.assertEqual(self._orders('purchase.order'), orders)
        self.assertEqual(confirmed.state, 'purchase')

    def test_23_a_us_estimate_keeps_its_sales_tax(self):
        """1.1.8, R-k of equipo-marc (I2): in the US edition (automated sales tax) a line's TaxCodeRef is only TAX or
        NON, and the tax code of the rate is the estimate's TxnTaxDetail.TxnTaxCodeRef (Finance.xsd, TxnTaxDetail).
        Before, a taxable line came with no tax at all, not even its product's: 20.00 in Odoo, 21.65 in QuickBooks.
        A TxnTaxCodeRef that became no tax of Odoo keeps the product's taxes; a NON line has none."""
        self._item()
        us = self.env.ref('base.us')
        self.env['account.tax.group'].create({'name': 'Sales tax', 'company_id': self.company.id, 'country_id': us.id})
        Tax = self.env['account.tax'].with_company(self.company)
        ca, city = (Tax.create({'name': name, 'amount': amount, 'amount_type': 'percent', 'type_tax_use': 'sale',
                                'company_id': self.company.id, 'country_id': us.id})
                    for name, amount in (('CA 8.25', 8.25), ('City 10', 10)))
        self.project.mapping_set_id = self.env['migration.mapping.set'].create({
            'name': 'QB opening map', 'version': 'us', 'project_id': self.project.id})
        for code, tax in (('3', ca), ('4', city)):
            self.env['migration.mapping.value'].create({
                'mapping_set_id': self.project.mapping_set_id.id, 'category': 'tax_code', 'source_value': code,
                'target_model': 'account.tax', 'target_record_id': tax.id})
        self.intuit['TaxCode'] = [{'Id': 'TAX', 'Name': 'TAX', 'Active': True},
                                  {'Id': 'NON', 'Name': 'NON', 'Active': True},
                                  {'Id': '3', 'Name': 'California', 'Active': True},
                                  {'Id': '4', 'Name': 'City', 'Active': True}]
        self.intuit['Item'][0]['SalesTaxCodeRef'] = _ref('3', 'California')   # the product's tax: CA 8.25

        def taxed(qty, price, code):
            vals = self._sales_line(qty, price)
            vals['SalesItemLineDetail']['TaxCodeRef'] = _ref(code, code)
            return vals
        self.intuit['Estimate'] = [
            {'Id': '51', 'DocNumber': 'E-51', 'TxnStatus': 'Pending', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
             'Line': [taxed(2, 10.0, 'TAX'), taxed(1, 5.0, 'NON')], 'TotalAmt': 27.0,
             'TxnTaxDetail': {'TxnTaxCodeRef': _ref('4', 'City'), 'TotalTax': 2.0}},
            # the probe of equipo-marc: a rate of a tax code that became no tax of Odoo (not extracted)
            {'Id': '52', 'DocNumber': 'E-52', 'TxnStatus': 'Pending', 'CustomerRef': _ref('1', "Amy's Bird Sanctuary"),
             'Line': [taxed(2, 10.0, 'TAX')], 'TotalAmt': 21.65,
             'TxnTaxDetail': {'TxnTaxCodeRef': _ref('9', 'Nevada'), 'TotalTax': 1.65}},
        ]
        load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        self.assertEqual(self._loaded('item', '11').taxes_id, ca)
        first, second = self._loaded('estimate', '51'), self._loaded('estimate', '52')
        field = next(name for name in ('tax_ids', 'tax_id') if name in first.order_line._fields)
        self.assertEqual([line[field] for line in first.order_line], [city, Tax])
        totals = lambda order: ['%.2f' % order[name] for name in ('amount_untaxed', 'amount_tax', 'amount_total')]
        self.assertEqual(totals(first), ['25.00', '2.00', '27.00'])
        self.assertEqual(second.order_line[field], ca)
        self.assertEqual(totals(second), ['20.00', '1.65', '21.65'])

    def test_24_a_tax_code_that_became_no_tax_stops_its_estimate(self):
        """1.1.9, R-k of equipo-marc (I3): a line's tax code other than TAX that has rates on that side but became no
        tax of Odoo (reverse charge, foreign, compound, Australia's 0 % GST-free: mapped by hand) stops its estimate,
        said, as a product not loaded does. In 1.1.8 the line took its product's taxes: 22.00 in Odoo for 20.00 in
        QuickBooks. Once the code is mapped, loading again brings the estimate with that tax. A code with no rates on
        that side is no tax. (m7) A US estimate whose TxnTaxDetail.TotalTax is 0 (an exempt customer) has no tax."""
        self._item()
        country = self.env.ref('base.us')   # the company's country, as in test_23
        self.env['account.tax.group'].create({'name': 'GST', 'company_id': self.company.id, 'country_id': country.id})
        Tax = self.env['account.tax'].with_company(self.company)
        gst, free = (Tax.create({'name': name, 'amount': amount, 'amount_type': 'percent', 'type_tax_use': 'sale',
                                 'company_id': self.company.id, 'country_id': country.id})
                     for name, amount in (('GST 10', 10), ('GST-free 0', 0)))
        self.project.mapping_set_id = self.env['migration.mapping.set'].create({
            'name': 'QB opening map', 'version': 'au', 'project_id': self.project.id})
        Value = self.env['migration.mapping.value']
        Value.create({'mapping_set_id': self.project.mapping_set_id.id, 'category': 'tax_code', 'source_value': '3',
                      'target_model': 'account.tax', 'target_record_id': gst.id})
        self.intuit['TaxRate'] = [{'Id': '50', 'Name': 'Reverse charge', 'RateValue': 10, 'AgencyRef': _ref('1', 'ATO'),
                                   'SpecialTaxType': 'REVERSE_CHARGE', 'Active': True}]
        self.intuit['TaxCode'] = [
            {'Id': '3', 'Name': 'GST', 'Active': True},
            {'Id': '5', 'Name': 'Reverse charge', 'Active': True, 'SalesTaxRateList': {'TaxRateDetail': [
                {'TaxRateRef': _ref('50', 'Reverse charge'), 'TaxTypeApplicable': 'TaxOnAmount', 'TaxOrder': 0}]}},
            {'Id': '6', 'Name': 'Out of scope', 'Active': True},
            {'Id': 'TAX', 'Name': 'TAX', 'Active': True}]
        self.intuit['Item'][0]['SalesTaxCodeRef'] = _ref('3', 'GST')   # the product's tax: GST 10

        def estimate(number, code, detail=None):
            line = self._sales_line(2, 10.0)
            line['SalesItemLineDetail']['TaxCodeRef'] = _ref(code, code)
            return dict({'Id': number, 'DocNumber': 'E-%s' % number, 'TxnStatus': 'Pending', 'Line': [line],
                         'CustomerRef': _ref('1', "Amy's Bird Sanctuary"), 'TotalAmt': 20.0},
                        **({'TxnTaxDetail': detail} if detail else {}))
        self.intuit['Estimate'] = [estimate('61', '5'), estimate('62', '6'),
                                   estimate('63', 'TAX', {'TxnTaxCodeRef': _ref('3', 'GST'), 'TotalTax': 0})]
        load = self._load()
        self.assertFalse(self._loaded('estimate', '61'), load.error_messages)
        self.assertIn('estimate 61: ', load.error_messages)
        self.assertIn('Reverse charge', load.error_messages.split('estimate 61: ')[1].split('\n')[0])
        out, exempt = self._loaded('estimate', '62'), self._loaded('estimate', '63')
        field = next(name for name in ('tax_ids', 'tax_id') if name in out.order_line._fields)
        totals = lambda order: ['%.2f' % order[name] for name in ('amount_untaxed', 'amount_tax', 'amount_total')]
        for order in (out, exempt):
            self.assertEqual(order.order_line[field], Tax)
            self.assertEqual(totals(order), ['20.00', '0.00', '20.00'])
        Value.create({'mapping_set_id': self.project.mapping_set_id.id, 'category': 'tax_code', 'source_value': '5',
                      'target_model': 'account.tax', 'target_record_id': free.id})
        self._engine('load')
        mapped = self._loaded('estimate', '61')
        self.assertEqual(mapped.order_line[field], free)
        self.assertEqual(totals(mapped), ['20.00', '0.00', '20.00'])

    def test_25_a_tax_code_with_rates_on_both_sides_is_mapped_for_each_use(self):
        """1.1.10, R-k of equipo-marc (I4): a tax code with rates on both sides that becomes no tax by itself
        (Australia's GST free: three 0 % sales taxes in l10n_au) could only be mapped to one tax, which is of one use:
        the orders of the other side stopped for ever with «map it ... and load again». Now a side with no mapping of
        its use becomes a tax by its rates when it can, and the code can be mapped once by its Id and once by its name,
        a tax of each use. (m11) A US estimate with TotalTax 0 has no tax even when TAX is mapped by hand."""
        self._item()
        country = self.env.ref('base.us')
        # rates become taxes of the fiscal country (_qb_rate_tax): both, as in a company made in the US (test_qb_tax)
        self.company.write({'country_id': country.id, 'account_fiscal_country_id': country.id})
        self.env['account.tax.group'].create({'name': 'GST', 'company_id': self.company.id, 'country_id': country.id})
        Tax = self.env['account.tax'].with_company(self.company)
        free, export, free_buy, _input, gst_buy, state = (
            Tax.create({'name': name, 'amount': amount, 'amount_type': 'percent', 'type_tax_use': use,
                        'company_id': self.company.id, 'country_id': country.id})
            for name, amount, use in (('GST free', 0, 'sale'), ('Export', 0, 'sale'),
                                      ('GST free purchases', 0, 'purchase'), ('Input taxed', 0, 'purchase'),
                                      ('GST 10 purchases', 10, 'purchase'), ('State 8', 8, 'sale')))
        self.project.mapping_set_id = self.env['migration.mapping.set'].create({
            'name': 'QB opening map', 'version': 'au', 'project_id': self.project.id})
        Value = self.env['migration.mapping.value']
        for source, tax in (('5', free), ('7', export), ('TAX', state)):
            Value.create({'mapping_set_id': self.project.mapping_set_id.id, 'category': 'tax_code',
                          'source_value': source, 'target_model': 'account.tax', 'target_record_id': tax.id})
        self.intuit['TaxRate'] = [{'Id': rate, 'Name': name, 'RateValue': amount, 'AgencyRef': _ref('1', 'ATO'),
                                   'Active': True}
                                  for rate, name, amount in (('51', 'GST free (sales)', 0), ('52', 'GST free (purchases)', 0),
                                                             ('53', 'GST (purchases)', 10), ('54', 'Export', 0))]
        rates = lambda rate: {'TaxRateDetail': [{'TaxRateRef': _ref(rate, rate), 'TaxTypeApplicable': 'TaxOnAmount',
                                                 'TaxOrder': 0}]}
        self.intuit['TaxCode'] = [
            {'Id': '5', 'Name': 'GST free', 'Active': True, 'SalesTaxRateList': rates('51'),
             'PurchaseTaxRateList': rates('52')},
            {'Id': '7', 'Name': 'Export and GST', 'Active': True, 'SalesTaxRateList': rates('54'),
             'PurchaseTaxRateList': rates('53')},
            {'Id': 'TAX', 'Name': 'TAX', 'Active': True}]

        def estimate(number, code, detail=None):
            line = self._sales_line(2, 10.0)
            line['SalesItemLineDetail']['TaxCodeRef'] = _ref(code, code)
            return dict({'Id': number, 'DocNumber': 'E-%s' % number, 'TxnStatus': 'Pending', 'Line': [line],
                         'CustomerRef': _ref('1', "Amy's Bird Sanctuary"), 'TotalAmt': 20.0},
                        **({'TxnTaxDetail': detail} if detail else {}))

        def order(number, code):
            line = self._sales_line(2, 10.0, 'ItemBasedExpenseLineDetail')
            line['ItemBasedExpenseLineDetail']['TaxCodeRef'] = _ref(code, code)
            return {'Id': number, 'DocNumber': 'PO-%s' % number, 'POStatus': 'Open', 'Line': [line],
                    'VendorRef': _ref('56', "Bob's Burger Joint")}
        self.intuit['Estimate'] = [estimate('71', '5'), estimate('72', '7'), estimate('73', 'TAX', {'TotalTax': 0})]
        self.intuit['PurchaseOrder'] = [order('81', '5'), order('82', '7')]
        load = self._load()
        taxes = lambda record: record.order_line[next(name for name in ('tax_ids', 'tax_id', 'taxes_id')
                                                      if name in record.order_line._fields)]
        self.assertEqual([taxes(self._loaded('estimate', number)) for number in ('71', '72', '73')],
                         [free, export, Tax], load.error_messages)
        # the purchase side of code 7 is not mapped and its 10 % rate is one tax of Odoo: it becomes that tax
        self.assertEqual(taxes(self._loaded('purchaseorder', '82')), gst_buy, load.error_messages)
        # the purchase side of code 5 is not mapped and 0 % is two purchase taxes of Odoo: said, with its use
        self.assertFalse(self._loaded('purchaseorder', '81'), load.error_messages)
        said = load.error_messages.split('purchaseorder 81: ')[1].split('\n')[0]
        self.assertIn('GST free', said)
        self.assertIn('purchase', said)
        Value.create({'mapping_set_id': self.project.mapping_set_id.id, 'category': 'tax_code',
                      'source_value': 'GST free', 'target_model': 'account.tax', 'target_record_id': free_buy.id})
        self._engine('load')
        self.assertEqual(taxes(self._loaded('purchaseorder', '81')), free_buy)
        self.assertEqual(taxes(self._loaded('estimate', '71')), free)

    def test_15_exchange_rates_activate_the_currencies_of_open_items_without_overwriting_rates(self):
        """Before 1.1.7 an open invoice in a currency not active in Odoo stopped the opening entry."""
        chf, jpy = self.env.ref('base.CHF'), self.env.ref('base.JPY')
        (chf | jpy).active = False
        Rate = self.env['res.currency.rate']
        today = fields.Date.to_string(fields.Date.context_today(self.connection))
        own = Rate.create({'currency_id': self.eur.id, 'company_id': self.company.id, 'name': today, 'rate': 0.8})
        self.intuit['Invoice'].append({'Id': '132', 'DocNumber': '1039', 'CustomerRef': _ref('2', 'Jardins de Lyon'),
                                       'DueDate': '2026-12-20', 'CurrencyRef': _ref('CHF', 'Swiss Franc'),
                                       'ExchangeRate': 1.1, 'Balance': 100.0, 'HomeBalance': 110.0})
        self.intuit['ExchangeRate'] = [
            {'SourceCurrencyCode': code, 'TargetCurrencyCode': 'USD', 'Rate': rate, 'AsOfDate': today}
            for code, rate in (('CHF', 1.1), ('EUR', 1.2), ('JPY', 0.0067))]
        # debit 1000 + 530 + 200 = credit 108.09 + 1021.91 + 600 = 1730
        self.trial_balance[1] = _row('84', 'Accounts Receivable (A/R)', '530.00')
        self.trial_balance[4] = _row('92', 'Retained Earnings', credit='1021.91')
        load = self._load()
        self.assertEqual(self._loaded('custom', 'TrialBalance').state, 'posted', load.error_messages)
        francs = self._lines('QB1200').filtered(lambda line: line.name == '1039')
        self.assertEqual((francs.currency_id, francs.amount_currency, francs.balance), (chf, 100.0, 110.0))
        self.assertTrue(chf.active)
        self.assertFalse(jpy.active)   # nothing open in yen: neither activated nor given a rate
        rates = Rate.search([('company_id', '=', self.company.id), ('name', '=', today)])
        self.assertEqual(rates.mapped('currency_id'), chf | self.eur)
        self.assertAlmostEqual(rates.filtered(lambda r: r.currency_id == chf).rate, 1 / 1.1)
        self.assertEqual(own.rate, 0.8)   # the rate the customer had is kept
        self._engine('load')
        self.assertEqual(Rate.search([('company_id', '=', self.company.id), ('name', '=', today)]), rates)

    def _people(self):
        """Cola 1119, QuickBooks' employees (IntuitNamesTypes.xsd, Employee) and time activities (Finance.xsd,
        TimeActivity): the hours by Hours and Minutes, or by StartTime and EndTime less the break; a vendor's time; the
        time of an «Other» name, who is no employee."""
        self.intuit['Employee'] = [
            {'Id': '55', 'DisplayName': 'Emily Platt', 'GivenName': 'Emily', 'FamilyName': 'Platt', 'Active': True,
             'PrimaryEmailAddr': {'Address': 'emily@example.com'}, 'PrimaryPhone': {'FreeFormNumber': '(540) 555-9645'},
             'Mobile': {'FreeFormNumber': '(540) 555-0101'}, 'CostRate': 20, 'HiredDate': '2024-01-15'},
            {'Id': '57', 'DisplayName': 'John Johnson', 'Active': True, 'ReleasedDate': '2026-01-31'},
            {'Id': '58', 'DisplayName': 'Kate Old', 'Active': False, 'PrimaryEmailAddr': {'Address': 'kate@example.com'}},
        ]
        self.intuit['TimeActivity'] = [
            {'Id': '1', 'TxnDate': '2026-11-30', 'NameOf': 'Employee', 'EmployeeRef': _ref('55', 'Emily Platt'),
             'CustomerRef': _ref('1', "Amy's Bird Sanctuary"), 'Hours': 2, 'Minutes': 30,
             'Description': 'Garden design', 'BillableStatus': 'Billable', 'HourlyRate': 75},
            {'Id': '2', 'TxnDate': '2026-11-29', 'NameOf': 'Employee', 'EmployeeRef': _ref('55', 'Emily Platt'),
             'CustomerRef': _ref('1', "Amy's Bird Sanctuary"), 'StartTime': '2026-11-29T08:00:00-08:00',
             'EndTime': '2026-11-29T17:00:00-08:00', 'BreakHours': 1, 'BreakMinutes': 0},
            {'Id': '3', 'TxnDate': '2026-11-28', 'NameOf': 'Vendor', 'VendorRef': _ref('56', "Bob's Burger Joint"),
             'Hours': 4, 'Minutes': 0},
            {'Id': '4', 'TxnDate': '2026-11-27', 'NameOf': 'Vendor', 'VendorRef': _ref('56', "Bob's Burger Joint"),
             'Hours': 1, 'Minutes': 15},
            {'Id': '5', 'TxnDate': '2026-11-26', 'NameOf': 'Other', 'OtherNameRef': _ref('9', 'Mystery helper'),
             'Hours': 3, 'Minutes': 0},
        ]

    def test_16_without_employees_the_employees_and_hours_are_said_once_in_the_log_of_the_load(self):
        # an Odoo without Employees, also where hr is installed (the gate installs Timesheets for test_17 and test_18)
        self._people()
        with patch.object(type(self.connection), '_qb_has_employees', return_value=False):
            load = self._load()
        self.assertEqual(self._loaded('custom', 'TrialBalance').state, 'posted', load.error_messages)
        self.assertEqual(load.records_failed, 2, load.error_messages)
        self.assertEqual(load.error_messages.count('employee 55: QuickBooks has 3 employees and Employees is not '
                                                   'installed in Odoo'), 1, load.error_messages)
        self.assertEqual(load.error_messages.count('timeactivity 1: QuickBooks has 5 time activities (hours worked) '
                                                   'and Timesheets is not installed in Odoo'), 1, load.error_messages)
        self.assertFalse(self.env['migration.record.link'].search_count([
            ('project_id', '=', self.project.id), ('object_type', 'in', ('employee', 'timeactivity'))]))

    def test_17_employees_and_their_hours_are_employees_and_timesheets(self):
        if not self.connection._qb_has_timesheets():
            self.skipTest('Timesheets (hr_timesheet) is not installed: test_16')
        Employee = self.env['hr.employee'].with_context(active_test=False)
        kate = Employee.create({'name': 'Kate', 'work_email': 'KATE@example.com', 'company_id': self.company.id})
        # «_» is no wildcard: emily_p@ is not this other person
        decoy = Employee.create({'name': 'Decoy', 'work_email': 'emilyxp@example.com', 'company_id': self.company.id})
        employees = Employee.search_count([])
        Project = self.env['project.project'].with_context(active_test=False)
        projects = Project.search([('company_id', '=', self.company.id)])   # Timesheets' «Internal» one
        self._people()
        self.intuit['Employee'][0]['PrimaryEmailAddr'] = {'Address': 'emily_p@example.com'}
        # the hours of one released before the migration are loaded too (before the fix hr_timesheet refused them)
        self.intuit['TimeActivity'].append({'Id': '6', 'TxnDate': '2025-12-01', 'NameOf': 'Employee',
                                            'EmployeeRef': _ref('57', 'John Johnson'), 'Hours': 1})
        load = self._load()
        self.assertEqual(load.records_failed, 1, load.error_messages)
        self.assertIn('TimeActivity 5 is the time of Mystery helper', load.error_messages)
        emily, john = self._loaded('employee', '55'), self._loaded('employee', '57')
        self.assertNotEqual(emily, decoy)
        self.assertEqual((emily.name, emily.work_email, emily.work_phone, emily.mobile_phone, emily.active,
                          emily.company_id), ('Emily Platt', 'emily_p@example.com', '(540) 555-9645', '(540) 555-0101',
                                              True, self.company))
        if 'hourly_cost' in emily._fields:
            self.assertEqual(emily.hourly_cost, 20.0)
        self.assertFalse(john.active)   # released
        self.assertEqual(self._loaded('employee', '58'), kate)   # the same work email: linked, not made twice
        bob = self._loaded('timeactivity', 'vendor/56')
        self.assertEqual((bob.name, bob.company_id), ("Bob's Burger Joint", self.company))
        self.assertEqual(Employee.search_count([]), employees + 3)   # Emily, John and the vendor
        sheets = self.env['account.analytic.line'].search([('company_id', '=', self.company.id),
                                                           ('project_id', '!=', False)], order='date desc')
        self.assertEqual(sheets, self._loaded('timeactivity', '1') | self._loaded('timeactivity', '2')
                         | self._loaded('timeactivity', '3') | self._loaded('timeactivity', '4')
                         | self._loaded('timeactivity', '6'))
        self.assertFalse(john.active)   # still archived after his hours
        # R-k of equipo-marc to 1119 e (m1): its link says which load made it, as for the active ones
        self.assertEqual(self.env['migration.record.link'].search([('project_id', '=', self.project.id), ('object_type', '=', 'timeactivity'), ('source_id', '=', '6')]).run_id, load)
        amy = self._loaded('timeactivity', 'project/1')
        alone = self._loaded('timeactivity', 'project/')
        self.assertEqual((amy.name, amy.partner_id, amy.company_id), ("Amy's Bird Sanctuary",
                                                                      self._loaded('customer', '1'), self.company))
        self.assertEqual((alone.name, alone.partner_id.id), ('QuickBooks time', False))
        self.assertEqual([(str(s.date), s.employee_id, s.project_id, s.name, s.unit_amount) for s in sheets], [
            ('2026-11-30', emily, amy, 'Garden design', 2.5), ('2026-11-29', emily, amy, '/', 8.0),
            ('2026-11-28', bob, alone, '/', 4.0), ('2026-11-27', bob, alone, '/', 1.25),
            ('2025-12-01', john, alone, '/', 1.0)])
        if 'hourly_cost' in emily._fields:
            self.assertEqual(sheets[0].amount, -50.0)   # Odoo costs it at the hourly cost
        self._engine('load')   # loading again changes nothing
        self.assertEqual(self.env['account.analytic.line'].search([('company_id', '=', self.company.id),
                                                                    ('project_id', '!=', False)]), sheets)
        self.assertEqual(Employee.search_count([]), employees + 3)
        self.assertEqual(Project.search([('company_id', '=', self.company.id)]), projects | amy | alone)

    def test_18_with_employees_but_without_timesheets_the_hours_are_said_once(self):
        if 'hr.employee' not in self.env:
            self.skipTest('Employees (hr) is not installed: test_16')
        self._people()
        with patch.object(type(self.connection), '_qb_has_timesheets', return_value=False):
            load = self._load()
        self.assertEqual(load.records_failed, 1, load.error_messages)
        self.assertIn('timeactivity 1: QuickBooks has 5 time activities (hours worked) and Timesheets is not installed',
                      load.error_messages)
        self.assertEqual(self._loaded('employee', '55').name, 'Emily Platt')
        self.assertFalse(self.env['migration.record.link'].search_count([
            ('project_id', '=', self.project.id), ('object_type', '=', 'timeactivity')]))

    # Cola 1115: the history months (Finance.xsd: Invoice, SalesReceipt, Payment, Bill, Purchase, BillPayment,
    # JournalEntry, Deposit, Transfer, Attachable; IntuitBaseTypes.xsd: AttachableRef, ReferenceType value/name/type)
    def _history(self):
        self._item()
        Account = self.env['account.account'].with_company(self.company)
        Account.create({'name': 'QB1499', 'code': 'QB1499', 'account_type': 'asset_current',   # Undeposited Funds
                        'company_ids': [Command.set(self.company.ids)]})
        self.intuit['Account'].append({'Id': '35', 'Name': 'Undeposited Funds', 'FullyQualifiedName': 'Undeposited Funds',
                                       'AcctNum': 'QB1499', 'AccountType': 'Other Current Asset',
                                       'AccountSubType': 'UndepositedFunds', 'Active': True})
        # the journals a company with a chart has (the product's account, else the journal's, goes on a line of an item)
        for kind, code, account in (('sale', 'QBINV', 'QB4000'), ('purchase', 'QBBIL', 'QB6000')):
            self.env['account.journal'].create({'name': code, 'code': code, 'type': kind, 'company_id': self.company.id,
                                                'default_account_id': self.accounts[account].id})
        today = fields.Date.context_today(self.connection)
        day = fields.Date.to_string(today - timedelta(days=20))
        old = fields.Date.to_string(today - timedelta(days=500))
        amy, bob = _ref('1', "Amy's Bird Sanctuary"), _ref('56', "Bob's Burger Joint")
        rent = {'DetailType': 'AccountBasedExpenseLineDetail', 'Amount': 50.0, 'Description': 'November rent',
                'AccountBasedExpenseLineDetail': {'AccountRef': _ref('60', 'Rent')}}
        self.intuit['Invoice'] += [
            {'Id': '201', 'DocNumber': '1001', 'TxnDate': day, 'DueDate': day, 'CustomerRef': amy, 'Balance': 0,
             'TotalAmt': 20.0, 'PrivateNote': 'Paid at the door',
             'Line': [self._sales_line(2, 10.0), {'DetailType': 'DescriptionOnly', 'Description': 'Thanks'},
                      {'DetailType': 'SubTotalLineDetail', 'Amount': 20.0, 'SubTotalLineDetail': {}}]},
            {'Id': '202', 'DocNumber': '0900', 'TxnDate': old, 'CustomerRef': amy, 'Balance': 0, 'TotalAmt': 10.0,
             'Line': [self._sales_line(1, 10.0)]}]
        # with its shipping: Intuit's ItemRef SHIPPING_ITEM_ID is no item of the list
        self.intuit['SalesReceipt'] = [{'Id': '301', 'DocNumber': 'SR-1', 'TxnDate': day, 'CustomerRef': amy,
                                        'Line': [self._sales_line(1, 10.0), {
                                            'DetailType': 'SalesItemLineDetail', 'Amount': 5.0, 'SalesItemLineDetail': {
                                                'ItemRef': _ref('SHIPPING_ITEM_ID', 'Shipping')}}]}]
        self.intuit['Payment'] = [
            {'Id': '401', 'TxnDate': day, 'CustomerRef': amy, 'TotalAmt': 20.0, 'DepositToAccountRef': _ref('33', 'Checking'),
             'Line': [{'Amount': 20.0, 'LinkedTxn': [{'TxnId': '201', 'TxnType': 'Invoice'}]}]},
            {'Id': '402', 'TxnDate': day, 'CustomerRef': amy, 'TotalAmt': 25.0}]   # to Undeposited Funds
        self.intuit['Bill'] += [{'Id': '501', 'DocNumber': 'B-80', 'TxnDate': day, 'VendorRef': bob, 'Balance': 0,
                                 'TotalAmt': 50.0, 'Line': [rent]}]
        self.intuit['Purchase'] = [
            {'Id': '601', 'TxnDate': day, 'PaymentType': 'Cash', 'AccountRef': _ref('33', 'Checking'),
             'EntityRef': dict(bob, type='Vendor'), 'TotalAmt': 30.0, 'Line': [dict(rent, Amount=30.0)]},
            {'Id': '602', 'TxnDate': day, 'PaymentType': 'CreditCard', 'Credit': True, 'AccountRef': _ref('33', 'Checking'),
             'EntityRef': dict(bob, type='Vendor'), 'TotalAmt': 5.0, 'Line': [dict(rent, Amount=5.0)]}]
        self.intuit['BillPayment'] = [{'Id': '701', 'TxnDate': day, 'VendorRef': bob, 'PayType': 'Check',
                                       'CheckPayment': {'BankAccountRef': _ref('33', 'Checking')}, 'TotalAmt': 50.0,
                                       'APAccountRef': _ref('91', 'Accounts Payable (A/P)')}]
        self.intuit['JournalEntry'] = [{'Id': '801', 'DocNumber': 'JE-1', 'TxnDate': day, 'Line': [
            {'Amount': 15.0, 'DetailType': 'JournalEntryLineDetail', 'JournalEntryLineDetail': {
                'PostingType': 'Debit', 'AccountRef': _ref('60', 'Rent')}},
            {'Amount': 15.0, 'DetailType': 'JournalEntryLineDetail', 'JournalEntryLineDetail': {
                'PostingType': 'Credit', 'AccountRef': _ref('84', 'Accounts Receivable (A/R)'),
                'Entity': {'Type': 'Customer', 'EntityRef': amy}}}]}]
        self.intuit['Deposit'] = [{'Id': '901', 'TxnDate': day, 'DepositToAccountRef': _ref('33', 'Checking'),
                                   'TotalAmt': 28.0, 'CashBack': {'AccountRef': _ref('60', 'Rent'), 'Amount': 2.0},
                                   'Line': [{'Amount': 25.0, 'LinkedTxn': [{'TxnId': '402', 'TxnType': 'Payment'}]},
                                            {'Amount': 5.0, 'DetailType': 'DepositLineDetail', 'DepositLineDetail': {
                                                'AccountRef': _ref('79', 'Sales'), 'Entity': dict(amy, type='Customer')}}]}]
        self.intuit['Transfer'] = [{'Id': '1001', 'TxnDate': day, 'Amount': 100.0,
                                    'FromAccountRef': _ref('33', 'Checking'), 'ToAccountRef': _ref('35', 'Undeposited Funds')}]
        s3 = 'https://intuit-qbo-prod-30.s3.amazonaws.com/9130/attachments/'
        self.intuit['Attachable'] = [
            {'Id': '1101', 'FileName': 'receipt.pdf', 'ContentType': 'application/pdf', 'TempDownloadUri': s3 + 'r1',
             'AttachableRef': [{'EntityRef': {'type': 'Invoice', 'value': '201'}},
                               {'EntityRef': {'type': 'Bill', 'value': '501'}}]},
            {'Id': '1102', 'Note': 'Paid in cash', 'AttachableRef': [{'EntityRef': {'type': 'Purchase', 'value': '601'}}]},
            # its TempDownloadUri has expired: the download endpoint gives a new one
            {'Id': '1103', 'FileName': 'slip.png', 'ContentType': 'image/png', 'TempDownloadUri': s3 + 'expired',
             'AttachableRef': [{'EntityRef': {'type': 'Deposit', 'value': '901'}}]},
            # on a customer, not a document of the history: left out
            {'Id': '1104', 'FileName': 'w9.pdf', 'TempDownloadUri': s3 + 'w9',
             'AttachableRef': [{'EntityRef': {'type': 'Customer', 'value': '1'}}]}]
        self.downloads = {'1103': s3 + 'fresh'}
        self.connection.history_months = 12

    def _download(self, url, **kwargs):
        self.assertEqual(kwargs.get('allow_redirects'), False)
        return MagicMock(status_code=403 if url.endswith('expired') else 200, content=b'file ' + url.encode())

    def _history_doc(self, object_type, source_id):
        return self._loaded(object_type, source_id)

    def test_19_the_history_months_are_cancelled_documents_that_never_count_twice(self):
        """The opening entry is the Trial Balance at the cut-off, which has every transaction of the history in it: the
        history is cancelled (posted lines only count), so the opening and the tie-out are the same as without it.
        R-k of equipo-marc to 1115 c (I1): drafts, as before, stopped the lock date of the period before the
        migration (Odoo refuses it with drafts in the period)."""
        self._history()
        with patch(HTTP_GET, side_effect=self._download) as get:
            load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        opening = self._loaded('custom', 'TrialBalance')
        moves = self._moves()
        self.assertEqual(moves.filtered(lambda m: m.state == 'posted'), opening)
        self.assertEqual(set((moves - opening).mapped('state')), {'cancel'})
        self.assertEqual(len(moves - opening), 11)   # 202 is older than the 12 months: not asked for
        self.assertFalse(self._loaded('history_invoice', '202'))
        self.assertEqual({code: sum(self._lines(code).mapped('balance')) for code in self.accounts},
                         {'QB1010': 1000.0, 'QB1200': 420.0, 'QB2000': -108.09, 'QB3000': -911.91, 'QB4000': -600.0,
                          'QB6000': 200.0})
        self.assertEqual(self._tie_out('trial_balance', 'QB1010'), (1000.0, 1000.0, False))
        self.assertEqual(self._tie_out('ar_aging', 'QB1200'), (420.0, 420.0, False))
        self.assertFalse(self.project.reconciliation_line_ids.filtered('is_blocking'))
        # an open invoice is still an open item of the opening, never a history document
        self.assertFalse(self._loaded('history_invoice', '130'))
        amy, bob = self._loaded('customer', '1'), self._loaded('vendor', '56')
        invoice = self._history_doc('history_invoice', '201')
        self.assertEqual((invoice.move_type, invoice.partner_id, invoice.ref, invoice.currency_id, invoice.amount_untaxed),
                         ('out_invoice', amy, 'QuickBooks Invoice 1001', self.usd, 20.0))
        self.assertIn('Paid at the door', str(invoice.narration))
        self.assertEqual([(line.display_type, line.product_id, line.name) for line in invoice.invoice_line_ids],
                         [('product', self._loaded('item', '11').product_variant_id, 'Pump 2'),
                          ('line_note', self.env['product.product'], 'Thanks')])
        self.assertEqual((invoice.invoice_line_ids[0].quantity, invoice.invoice_line_ids[0].price_unit), (2.0, 10.0))
        receipt = self._history_doc('salesreceipt', '301')
        self.assertEqual([(line.product_id.name or line.name, line.price_unit) for line in receipt.invoice_line_ids],
                         [('Pump', 10.0), ('Shipping', 5.0)])
        bill = self._history_doc('history_bill', '501')
        self.assertEqual((bill.move_type, bill.partner_id, bill.amount_untaxed, bill.invoice_line_ids.account_id),
                         ('in_invoice', bob, 50.0, self.accounts['QB6000']))
        self.assertEqual(self._history_doc('purchase', '601').move_type, 'in_invoice')
        self.assertEqual(self._history_doc('purchase', '602').move_type, 'in_refund')

        def entry(object_type, source_id):
            return sorted((line.account_id.code, line.partner_id.name or '', line.balance)
                          for line in self._history_doc(object_type, source_id).line_ids)
        self.assertEqual(entry('payment', '401'), [('QB1010', '', 20.0), ('QB1200', amy.name, -20.0)])
        self.assertEqual(entry('payment', '402'), [('QB1200', amy.name, -25.0), ('QB1499', '', 25.0)])
        self.assertEqual(entry('billpayment', '701'), [('QB1010', '', -50.0), ('QB2000', bob.name, 50.0)])
        self.assertEqual(entry('journalentry', '801'), [('QB1200', amy.name, -15.0), ('QB6000', '', 15.0)])
        self.assertEqual(entry('deposit', '901'), [('QB1010', '', 28.0), ('QB1499', '', -25.0),
                                                   ('QB4000', amy.name, -5.0), ('QB6000', '', 2.0)])
        self.assertEqual(entry('transfer', '1001'), [('QB1010', '', -100.0), ('QB1499', '', 100.0)])
        # the attachments, on their documents; a note as a message; the one on a customer left out
        Attachment = self.env['ir.attachment']

        def files(record):
            return [(a.name, bytes(a.raw)) for a in Attachment.search([('res_model', '=', 'account.move'),
                                                                ('res_id', '=', record.id)])]
        s3 = b'file https://intuit-qbo-prod-30.s3.amazonaws.com/9130/attachments/'
        self.assertEqual(files(invoice), [('receipt.pdf', s3 + b'r1')])
        self.assertEqual(files(bill), [('receipt.pdf', s3 + b'r1')])
        self.assertEqual(files(self._history_doc('deposit', '901')), [('slip.png', s3 + b'fresh')])
        self.assertIn('Paid in cash', self._history_doc('purchase', '601').message_ids.mapped('body')[0])
        self.assertFalse(self._loaded('attachable', '1104'))
        self.assertFalse(Attachment.search([('name', '=', 'w9.pdf')]))
        calls = get.call_count
        # never posted: it would count the history twice
        with self.assertRaisesRegex(UserError, 'never posted'):
            invoice.action_post()
        with self.assertRaisesRegex(UserError, 'never posted'):
            self._history_doc('journalentry', '801').action_post()
        invoice.button_draft()   # reset to draft by hand, it still never posts
        with self.assertRaisesRegex(UserError, 'never posted'):
            invoice.action_post()
        invoice.button_cancel()
        # loading again creates nothing twice and downloads nothing again, not even an attachment deleted in Odoo
        Attachment.search([('name', '=', 'slip.png')]).unlink()
        with patch(HTTP_GET, side_effect=self._download) as get:
            self._engine('load')
        self.assertEqual(self._moves(), moves)
        self.assertEqual(get.call_count, 0, calls)
        self.assertEqual(len(files(invoice)), 1)
        self.assertFalse(files(self._history_doc('deposit', '901')))
        # the period before the migration can be locked (Odoo 18+ hard lock date; 17 the lock date of all users)
        lock = 'hard_lock_date' if 'hard_lock_date' in self.company._fields else 'fiscalyear_lock_date'
        self.company.write({lock: fields.Date.context_today(self.connection)})
        self.assertEqual(self.company[lock], fields.Date.context_today(self.connection))

    def test_26_a_us_history_invoice_keeps_its_sales_tax(self):
        """R-k of equipo-marc to 1115 c (I2): a history document took only its line's tax code, which in the US edition
        is TAX or NON (the rate is the TxnTaxDetail's), so it came with no tax and its total was not QuickBooks'. It
        takes the tax as an estimate does (_qb_line_tax); a code with rates that became no tax of Odoo is said."""
        self._history()
        us = self.env.ref('base.us')
        # a US company: Odoo refuses on an invoice a tax of another country than its fiscal one
        self.company.write({'country_id': us.id, 'account_fiscal_country_id': us.id})
        self.env['account.tax.group'].create({'name': 'Sales tax', 'company_id': self.company.id, 'country_id': us.id})
        city = self.env['account.tax'].with_company(self.company).create({
            'name': 'City 10', 'amount': 10, 'amount_type': 'percent', 'type_tax_use': 'sale',
            'company_id': self.company.id, 'country_id': us.id})
        self.project.mapping_set_id = self.env['migration.mapping.set'].create({
            'name': 'QB history map', 'version': 'us', 'project_id': self.project.id})
        self.env['migration.mapping.value'].create({
            'mapping_set_id': self.project.mapping_set_id.id, 'category': 'tax_code', 'source_value': '4',
            'target_model': 'account.tax', 'target_record_id': city.id})
        self.intuit['TaxCode'] = [{'Id': 'TAX', 'Name': 'TAX', 'Active': True},
                                  {'Id': 'NON', 'Name': 'NON', 'Active': True},
                                  {'Id': '4', 'Name': 'City', 'Active': True}]
        invoice = next(row for row in self.intuit['Invoice'] if row['Id'] == '201')
        invoice['Line'][0]['SalesItemLineDetail']['TaxCodeRef'] = _ref('TAX', 'TAX')
        invoice.update(TotalAmt=22.0, TxnTaxDetail={'TxnTaxCodeRef': _ref('4', 'City'), 'TotalTax': 2.0})
        with patch(HTTP_GET, side_effect=self._download):
            load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        document = self._history_doc('history_invoice', '201')
        self.assertEqual(document.invoice_line_ids.filtered('product_id').tax_ids, city)
        self.assertEqual(['%.2f' % document[name] for name in ('amount_untaxed', 'amount_tax', 'amount_total')],
                         ['20.00', '2.00', '22.00'])

    def test_22_an_entry_that_does_not_add_up_is_said_not_made_up(self):
        """A journal entry of QuickBooks whose lines do not add up in Odoo (its tax lines are apart, in TxnTaxDetail) is
        said in the log, never balanced on one of its lines."""
        self._history()
        self.intuit['JournalEntry'][0]['Line'][0]['Amount'] = 16.5
        with patch(HTTP_GET, side_effect=self._download):
            load = self._load()
        self.assertFalse(self._loaded('journalentry', '801'))
        self.assertIn('journalentry 801: ', load.error_messages)
        self.assertIn('differ by 1.5', load.error_messages)

    def test_20_without_history_months_nothing_changes(self):
        """Off by default: the same queries and documents as before 1.1.9."""
        self._history()
        self.connection.history_months = 0
        with patch(HTTP_GET, side_effect=self._download) as get:
            load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        self.assertEqual(self._moves(), self._loaded('custom', 'TrialBalance'))
        self.assertFalse(get.called)
        queried = {call.kwargs['params'].get('query', '').split(' WHERE')[0] for call in self.relay.call_args_list}
        self.assertFalse({'SELECT * FROM Payment', 'SELECT * FROM Attachable'} & queried)

    def test_21_an_attachment_only_comes_from_intuit_over_https(self):
        self._history()
        self.intuit['Attachable'] = [{'Id': '1105', 'FileName': 'x.pdf', 'TempDownloadUri': 'http://169.254.169.254/x',
                                      'AttachableRef': [{'EntityRef': {'type': 'Invoice', 'value': '201'}}]}]
        self.downloads = {'1105': 'https://evil.example.com/x'}
        with patch(HTTP_GET, side_effect=self._download) as get:
            load = self._load()
        self.assertFalse(get.called)
        self.assertIn('attachable 1105: ', load.error_messages)
        self.assertIn('could not be downloaded', load.error_messages)

    def test_27_the_page_says_the_history_comes_cancelled(self):
        """R-k of equipo-marc to 1115 e (m1): the history is created cancelled, and the top of the App Store page still
        said the last months came as draft documents."""
        with file_open('flexigo_quickbooks_to_odoo_19_accounting_migration_wiza/static/description/index.html') as page:
            html = page.read()
        self.assertNotIn('draft documents', html)
        self.assertEqual(html.count('as cancelled documents'), 2)   # the top of the page and the history paragraph

    def test_28_a_link_says_which_load_made_it(self):
        """R-k of equipo-marc to 1119 e (m1) and 1115 e (m2): what the connector links itself (a history document, the
        opening entry, the hours of a released employee) had no Loaded by, unlike what the engine creates."""
        self._history()
        with patch(HTTP_GET, side_effect=self._download):
            load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)

        def run(object_type, source_id):
            return self.env['migration.record.link'].search([('project_id', '=', self.project.id),
                                                             ('object_type', '=', object_type),
                                                             ('source_id', '=', source_id)]).run_id
        self.assertEqual(run('customer', '1'), load)   # made by the engine
        self.assertEqual(run('history_invoice', '201'), load)
        self.assertEqual(run('journalentry', '801'), load)
        self.assertEqual(run('custom', 'TrialBalance'), load)
        with patch(HTTP_GET, side_effect=self._download):
            self._engine('load')   # loading again keeps the run that made it
        self.assertEqual(run('history_invoice', '201'), load)

    def test_29_the_page_puts_no_price_on_the_free_module(self):
        """Pago único (1.1.7): the module is free (no price in the manifest) and works with FlexigoTech Cloud, but the App
        Store page still sold it for 9 EUR once per Odoo version, a one-off payment (as the Cola 2201 of the others)."""
        from odoo.modules.module import get_manifest
        self.assertNotIn('price', get_manifest('flexigo_quickbooks_to_odoo_19_accounting_migration_wiza'))
        with file_open('flexigo_quickbooks_to_odoo_19_accounting_migration_wiza/static/description/index.html') as page:
            html = ' '.join(page.read().split())
        for price in (r'(&euro;|\u20ac)\s*9(?![\d.,])', r'(?<![\d.,])9 EUR', r'(?i)once per odoo version',
                      r'(?i)9 for the module', r'(?i)one-off'):
            self.assertIsNone(re.search(price, html), price)
        self.assertIn('The module itself is free and works with an active FlexigoTech Cloud subscription', html)

    def test_30_the_page_has_no_live_preview_yet_support_mail_and_two_months(self):
        """Cola 1117: no Live Preview button (live_test_url) while the public demo does not have the module (NOPASA of
        equipo-victor 20261210-062949: it opened «The action ... does not exist»), the support mail of
        19/20 at flexigotech.com (it still said flexigobe.com), the standard 2 months of support, and QuickBooks Online
        in the summary so a search for quickbooks finds it."""
        from odoo.modules.module import get_manifest
        module = 'flexigo_quickbooks_to_odoo_19_accounting_migration_wiza'
        manifest = get_manifest(module)
        # Odoo fills the manifest with defaults ('live_test_url': ''), so the key is always there: it must be empty
        self.assertFalse(manifest.get('live_test_url'))   # back when the demo has the module and opens its action
        self.assertEqual(manifest['support'], 'comercial@flexigotech.com')
        self.assertIn('QuickBooks Online', manifest['name'] + manifest['summary'])
        with file_open(module + '/static/description/index.html') as page:
            html = ' '.join(page.read().split())
        with file_open(module + '/README.rst') as readme:
            rst = readme.read()
        for text in (html, rst):
            self.assertNotIn('flexigobe', text)
            self.assertIn('comercial@flexigotech.com', text)
        self.assertEqual(html.count('Every purchase includes 2 months of support: we help you install it, set it up and '
                                    'get it working, by email and video call. While you\'re subscribed, support for '
                                    'the service stays included.'), 2)   # under the price and in Before you buy

    def _dimensions(self, location_plan=None):
        """Casuística 3 (p257): classes East and West to a plan of classes, North not migrated, the location Garden to a
        plan of locations (or to location_plan)."""
        plan_class = self.env['account.analytic.plan'].create({'name': 'QB opening classes'})
        plan_location = location_plan or self.env['account.analytic.plan'].create({'name': 'QB opening locations'})
        Default = self.env['qb.dimension.default.map']
        for name, vals in (('East', {'analytic_plan_id': plan_class.id}), ('West', {'analytic_plan_id': plan_class.id}),
                           ('North', {'do_not_migrate': True})):
            Default.create(dict(vals, dimension_type='class', source_value=name))
        Default.create({'dimension_type': 'location', 'source_value': 'Garden', 'analytic_plan_id': plan_location.id})
        self.intuit['Class'] = [{'Id': i, 'Name': name, 'FullyQualifiedName': name, 'Active': True}
                                for i, name in (('5', 'East'), ('6', 'West'), ('7', 'North'))]
        self.intuit['Department'] = [{'Id': '1', 'Name': 'Garden', 'FullyQualifiedName': 'Garden', 'Active': True}]
        amy, lyon = self.intuit['Invoice']
        # Intuit, categorize-income-and-expenses: «For sales transactions, class tracking is supported at either the
        # transaction level or line level. For expense transactions, class tracking is supported only at the line
        # level»; the location is the DepartmentRef of the transaction (Finance.xsd, Transaction)
        amy.update(DepartmentRef=_ref('1', 'Garden'), Line=[
            {'Amount': 200.0, 'DetailType': 'SalesItemLineDetail', 'SalesItemLineDetail': {'ClassRef': _ref('5', 'East')}},
            {'Amount': 100.0, 'DetailType': 'GroupLineDetail', 'GroupLineDetail': {'Line': [
                {'Amount': 60.0, 'DetailType': 'SalesItemLineDetail',
                 'SalesItemLineDetail': {'ClassRef': _ref('6', 'West')}},
                {'Amount': 40.0, 'DetailType': 'SalesItemLineDetail',
                 'SalesItemLineDetail': {'ClassRef': _ref('7', 'North')}}]}},
            # a discount of a class lowers that class; one of the whole document (no class) lowers every line alike
            {'Amount': 20.0, 'DetailType': 'DiscountLineDetail', 'DiscountLineDetail': {'ClassRef': _ref('5', 'East')}},
            {'Amount': 30.0, 'DetailType': 'DiscountLineDetail', 'DiscountLineDetail': {'PercentBased': False}},
            {'Amount': 250.0, 'DetailType': 'SubTotalLineDetail', 'SubTotalLineDetail': {}}])
        lyon.update(ClassRef=_ref('6', 'West'), Line=[
            {'Amount': 100.0, 'DetailType': 'SalesItemLineDetail', 'SalesItemLineDetail': {'ClassRef': _ref('5', 'East')}}])
        self.intuit['Bill'][0].update(Line=[
            {'Amount': 100.0, 'DetailType': 'AccountBasedExpenseLineDetail',
             'AccountBasedExpenseLineDetail': {'ClassRef': _ref('5', 'East')}},
            {'Amount': 8.09, 'DetailType': 'AccountBasedExpenseLineDetail', 'AccountBasedExpenseLineDetail': {}}])
        return plan_class, plan_location

    def test_31_the_class_and_location_of_an_open_item_are_its_analytic(self):
        """Casuística 3 (p257): an open invoice, credit note or bill brings its class and location to its line of the
        opening entry as analytic distribution, so the receivables and payables by class or location add up in Odoo.
        A class of the whole document is all of it; classes of its lines take their share of what the lines add up to;
        a class marked Do Not Migrate is left out."""
        self._dimensions()
        load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        east, west, garden = (self._loaded(kind, key) for kind, key in (('class', '5'), ('class', '6'),
                                                                         ('location', '1')))
        self.assertFalse(self._loaded('class', '7'))
        self.assertTrue(east and west and garden)

        def distribution(code, label):
            line = self._lines(code).filtered(lambda line: line.name == label)
            return {int(key): value for key, value in (line.analytic_distribution or {}).items()}

        # 1037: East 200 - 20, West 60, North 40 (not migrated) of 280, and Garden for all of it
        self.assertEqual(distribution('QB1200', '1037'), {east.id: 64.29, west.id: 21.43, garden.id: 100.0})
        self.assertEqual(distribution('QB1200', '1038'), {west.id: 100.0})   # the class of the document wins
        self.assertEqual(distribution('QB2000', 'B-77'), {east.id: 92.52})   # 100 of 108.09; 8.09 with no class
        # posted: the analytic items of the open invoice are there, in its plans
        amy = self._lines('QB1200').filtered(lambda line: line.name == '1037')
        self.assertEqual(sorted(abs(amount) for amount in amy.analytic_line_ids.mapped('amount')),
                         [64.29, 192.87, 300.0])

    def test_32_a_class_and_a_location_in_the_same_plan_are_said_not_doubled(self):
        """Casuística 3 (p257): with the classes and the locations in one analytic plan, an open item with both would
        count twice in it (100 % of its class and 100 % of its location): it is said, and no opening entry is made."""
        plan_class, _plan = self._dimensions()
        self.env['qb.dimension.default.map'].search([('source_value', '=', 'Garden')]).analytic_plan_id = plan_class
        load = self._load()
        self.assertFalse(self._loaded('custom', 'TrialBalance'))
        self.assertIn('1037', load.error_messages)
        self.assertIn('Map the classes and the locations to different analytic plans', load.error_messages)

    def test_33_a_negative_line_or_a_discount_beyond_its_lines_never_passes_100(self):
        """R-k 20261217-160612 (I1): a line with a negative amount and no class (a refund on the invoice), or a discount
        of a class bigger than the lines of that class, used to push the other class past 100 % of its plan (133 % and
        200 %), and Odoo does not check the analytic of receivable and payable lines, so the analytic item of the open
        item came out inflated. Each class nets its lines and discounts; one that nets to zero or less takes no share,
        and the shares are of what the classes that are left add up to (no class counts as one that is left out): no
        plan ever passes 100 % and no share is negative."""
        self._dimensions()
        amy, lyon = self.intuit['Invoice']
        amy['Line'] = [
            {'Amount': 200.0, 'DetailType': 'SalesItemLineDetail', 'SalesItemLineDetail': {'ClassRef': _ref('5', 'East')}},
            {'Amount': -50.0, 'DetailType': 'SalesItemLineDetail', 'SalesItemLineDetail': {}}]
        lyon.pop('ClassRef')
        lyon['Line'] = [
            {'Amount': 100.0, 'DetailType': 'SalesItemLineDetail', 'SalesItemLineDetail': {'ClassRef': _ref('5', 'East')}},
            {'Amount': 150.0, 'DetailType': 'DiscountLineDetail', 'DiscountLineDetail': {'ClassRef': _ref('5', 'East')}},
            {'Amount': 100.0, 'DetailType': 'SalesItemLineDetail', 'SalesItemLineDetail': {'ClassRef': _ref('6', 'West')}}]
        load = self._load()
        self.assertEqual(load.records_failed, 0, load.error_messages)
        east, west, garden = (self._loaded(kind, key) for kind, key in (('class', '5'), ('class', '6'),
                                                                         ('location', '1')))

        def distribution(label):
            line = self._lines('QB1200').filtered(lambda line: line.name == label)
            return line, {int(key): value for key, value in (line.analytic_distribution or {}).items()}

        # 1037: East 200 and -50 with no class: East is all of what is open (it was 133.33 %), Garden all of it too
        amy_line, amy_split = distribution('1037')
        self.assertEqual(amy_split, {east.id: 100.0, garden.id: 100.0})
        # 1038: East 100 - 150 nets below zero and takes no share; West is all of it (it was 200 %)
        self.assertEqual(distribution('1038')[1], {west.id: 100.0})
        # posted: each analytic item is at most what is open, never 133 % of it
        self.assertEqual(sorted(abs(amount) for amount in amy_line.analytic_line_ids.mapped('amount')),
                         [abs(amy_line.balance)] * 2)

# -*- coding: utf-8 -*-
"""17.0.1.1.0, BW step 4b-1: QuickBooks Online extracted into the staging by the migration engine of
flexigo_migration_base (migration.run, the real one). Only a connection through FlexigoTech Cloud extracts: each page is
one _relay_request (quickbooks@<id>, quickbooks-test@<id> for the sandbox) to Intuit's query endpoint, STARTPOSITION
from 1 and MAXRESULTS 1000 until a short page, open invoices and bills only (and every credit memo and vendor credit:
the open ones cannot be asked for), and then the Trial Balance to an end_date. A connection bought before FlexigoTech
Cloud ('direct') keeps what it bought and does not extract. A refusal of FlexigoTech Cloud pauses the run where it was.
The relay is stood in for as in test_fgt_cloud: nothing reaches it or Intuit."""
import json
import re
from collections import Counter
from unittest.mock import patch

from dateutil.relativedelta import relativedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from odoo.addons.flexigotech_cloud.exceptions import FlexigotechRelayError, FlexigotechServiceInactive

from .test_fgt_cloud import MODULE, RelayStandIn, _response

QUERY = re.compile(r"SELECT \* FROM (\w+)(?: WHERE (.+))? STARTPOSITION (\d+) MAXRESULTS (\d+)")
# Intuit soft-deletes a list entity (Active false) and keeps the references to it: «If you query and don't filter for
# "inactive" entities, the server only returns results for "active" entities»; all of them with WHERE Active IN (true,
# false) (developer.intuit.com/quickbooks-online/docs/learn/explore-the-quickbooks-online-api, «Doing soft deletes»,
# and …/explore-the-quickbooks-online-api/data-queries, «More filter examples»)
ACTIVE_TOO = 'Active IN (true, false)'


def _queried(rows, where):
    """The rows Intuit's query answers: the inactive ones only when the WHERE asks for them."""
    return [row for row in rows if row.get('Active') is not False or where == ACTIVE_TOO]


TYPES = ['companyinfo', 'preferences', 'account', 'taxagency', 'taxrate', 'taxcode', 'term', 'class', 'location',
         'customer', 'vendor', 'employee', 'item', 'exchangerate', 'invoice', 'creditmemo',
         'bill', 'vendorcredit', 'estimate', 'purchaseorder', 'timeactivity', 'custom']
QUERIES = [
    "SELECT * FROM CompanyInfo STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Preferences STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Account WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM TaxAgency STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM TaxRate STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM TaxCode STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Term WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Class WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Department WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Customer WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Customer WHERE Active IN (true, false) STARTPOSITION 1001 MAXRESULTS 1000",
    "SELECT * FROM Vendor WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    # Cola 1119: the employees, inactive too (Employee is a list entity: IntuitNamesTypes.xsd)
    "SELECT * FROM Employee WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Item WHERE Active IN (true, false) STARTPOSITION 1 MAXRESULTS 1000",
    # Cola 1116: the rates at the cut-off date (today), as the Trial Balance; 1.1.8 (R1 of equipo-marc): only for a
    # company with multicurrency on (Preferences.CurrencyPrefs.MultiCurrencyEnabled, Finance.xsd), asked first
    "SELECT * FROM Preferences STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM ExchangeRate WHERE AsOfDate = 'TODAY' STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Invoice WHERE Balance > '0' STARTPOSITION 1 MAXRESULTS 1000",
    # every credit note: RemainingCredit is not filterable and VendorCredit.Balance only in QBW (Finance.xsd)
    "SELECT * FROM CreditMemo STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM Bill WHERE Balance > '0' STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM VendorCredit STARTPOSITION 1 MAXRESULTS 1000",
    # every estimate and purchase order: only the open ones are loaded (TxnStatus, POStatus)
    "SELECT * FROM Estimate STARTPOSITION 1 MAXRESULTS 1000",
    "SELECT * FROM PurchaseOrder STARTPOSITION 1 MAXRESULTS 1000",
    # Cola 1119: every time activity (the hours of the employees and vendors)
    "SELECT * FROM TimeActivity STARTPOSITION 1 MAXRESULTS 1000",
]
COUNTS = {'companyinfo': 1, 'preferences': 1, 'account': 1, 'taxagency': 1, 'taxrate': 1, 'taxcode': 1, 'class': 1,
          'location': 1, 'customer': 1001, 'vendor': 1, 'item': 1, 'invoice': 1,
          'creditmemo': 1, 'bill': 1, 'vendorcredit': 1, 'exchangerate': 1, 'estimate': 1, 'purchaseorder': 1,
          'employee': 1, 'timeactivity': 1, 'custom': 2}


def _trial_balance(end_date):
    """The shape of Intuit's report (Header, Columns, Rows), shortened."""
    return {'Header': {'ReportName': 'TrialBalance', 'EndPeriod': end_date, 'Currency': 'USD'},
            'Columns': {'Column': [{'ColTitle': '', 'ColType': 'Account'}, {'ColTitle': 'Debit', 'ColType': 'Money'},
                                   {'ColTitle': 'Credit', 'ColType': 'Money'}]},
            'Rows': {'Row': [{'ColData': [{'value': 'Checking', 'id': '33'}, {'value': '1201.00'}, {'value': ''}]}]}}


def _inventory_valuation(report_date, rows=()):
    """The Inventory Valuation Summary at report_date in the shape of Intuit's reports (Report.xsd of the Java SDK:
    Header with ReportName, Columns, Rows of ColData with value and id, nested in sections, and the TOTAL summary):
    the item, SKU, Qty, Asset Value and Calc. Avg. The titles of the columns are not verified with a sandbox."""
    total = {'Summary': {'ColData': [{'value': 'TOTAL'}, {'value': ''}, {'value': ''}, {'value': ''}, {'value': ''}]},
             'type': 'Section', 'group': 'GrandTotal'}
    return {'Header': {'ReportName': 'InventoryValuationSummary', 'EndPeriod': report_date, 'Currency': 'USD'},
            'Columns': {'Column': [{'ColTitle': '', 'ColType': 'ProductsAndService'},
                                   {'ColTitle': 'SKU', 'ColType': 'String'}, {'ColTitle': 'Qty', 'ColType': 'Number'},
                                   {'ColTitle': 'Asset Value', 'ColType': 'Money'},
                                   {'ColTitle': 'Calc. Avg', 'ColType': 'Money'}]},
            'Rows': {'Row': [*rows, total]}}


def _refusal(code):
    """What flexigotech.cloud raises when the relay refuses a call (402 no_service, permit_expired, busy…)."""
    error = FlexigotechServiceInactive('Refused by FlexigoTech Cloud', 0, 'Settings') if code == 'no_service' \
        else FlexigotechRelayError('Refused by FlexigoTech Cloud')
    error.code = code
    return error


@tagged('post_install', '-at_install')
class TestQbExtract(RelayStandIn, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.project = cls.env['migration.project'].create({'name': 'QB extract', 'source_type': 'qbo'})

    def setUp(self):
        super().setUp()
        self._stand_in()
        self.health = self.startPatcher(patch.object(type(self.env['flexigotech.cloud']), '_report_health',
                                                     return_value=True))
        self.relay.side_effect = self._intuit
        self.refuse, self.answers = {}, {}
        self.intuit = {   # the QuickBooks Online company: rows of each entity, in Intuit's JSON
            'Account': [{'Id': '33', 'Name': 'Checking', 'FullyQualifiedName': 'Checking', 'AcctNum': '1010',
                         'Active': True}],
            'CompanyInfo': [{'Id': '1', 'CompanyName': 'Sandbox Co', 'Country': 'US'}],
            'Preferences': [{'Id': '1', 'CurrencyPrefs': {'HomeCurrency': {'value': 'USD'}}}],
            'TaxAgency': [{'Id': '1', 'DisplayName': 'Arizona Dept. of Revenue', 'TaxTrackedOnSales': True}],
            'TaxRate': [{'Id': '1', 'Name': 'AZ State tax', 'RateValue': 7.1, 'AgencyRef': {'value': '1'}}],
            'TaxCode': [{'Id': '2', 'Name': 'TAX', 'Active': True}],
            'Term': [],
            'Class': [{'Id': '5', 'Name': 'East', 'FullyQualifiedName': 'East', 'Active': True}],
            'Department': [{'Id': '1', 'Name': 'Garden', 'FullyQualifiedName': 'Garden', 'Active': True}],
            'Customer': [{'Id': str(i), 'DisplayName': 'Customer %d' % i, 'Active': True} for i in range(1, 1002)],
            'Vendor': [{'Id': '56', 'DisplayName': "Bob's Burger Joint", 'Active': True}],
            'Item': [{'Id': '11', 'Name': 'Pump', 'FullyQualifiedName': 'Pump', 'Sku': 'P-11', 'Active': True}],
            'Invoice': [{'Id': '130', 'DocNumber': '1037', 'CustomerRef': {'value': '1', 'name': 'Customer 1'},
                         'Balance': 362.07}],
            'CreditMemo': [{'Id': '160', 'DocNumber': '1040', 'CustomerRef': {'value': '1', 'name': 'Customer 1'},
                            'RemainingCredit': 50.0}],
            'Bill': [{'Id': '150', 'VendorRef': {'value': '56', 'name': "Bob's Burger Joint"}, 'Balance': 108.09}],
            'VendorCredit': [{'Id': '170', 'VendorRef': {'value': '56', 'name': "Bob's Burger Joint"},
                              'Balance': 8.09}],
            # Cola 1116 (Finance.xsd): an ExchangeRate has no Id, its source currency is its key
            'ExchangeRate': [{'SourceCurrencyCode': 'EUR', 'TargetCurrencyCode': 'USD', 'Rate': 1.08,
                              'AsOfDate': '2026-12-03'}],
            'Estimate': [{'Id': '41', 'DocNumber': 'E-41', 'TxnStatus': 'Pending',
                          'CustomerRef': {'value': '1', 'name': 'Customer 1'}}],
            'PurchaseOrder': [{'Id': '61', 'DocNumber': 'PO-61', 'POStatus': 'Open',
                               'VendorRef': {'value': '56', 'name': "Bob's Burger Joint"}}],
            # Cola 1119 (IntuitNamesTypes.xsd, Employee; Finance.xsd, TimeActivity)
            'Employee': [{'Id': '55', 'DisplayName': 'Emily Platt', 'GivenName': 'Emily', 'FamilyName': 'Platt',
                          'Active': True}],
            'TimeActivity': [{'Id': '1', 'TxnDate': '2026-11-30', 'NameOf': 'Employee',
                              'EmployeeRef': {'value': '55', 'name': 'Emily Platt'}, 'Hours': 2, 'Minutes': 30}],
        }

    def _intuit(self, module, platform, method, path, **kwargs):
        """Intuit behind the relay: a page of the query (no entity key when there are no rows) or the report."""
        self.assertEqual((module, method), (MODULE, 'GET'))
        self.assertNotIn('authorization', {h.lower() for h in kwargs.get('headers') or {}})
        params = kwargs['params']
        if path == 'v3/company/9130/reports/TrialBalance':
            return _response(200, _trial_balance(params['end_date']))
        if path == 'v3/company/9130/reports/InventoryValuationSummary':
            return _response(200, _inventory_valuation(params['report_date']))
        self.assertEqual(path, 'v3/company/9130/query')
        entity, where, start, size = QUERY.fullmatch(params['query']).groups()
        key = (entity, int(start))
        if key in self.refuse:
            raise self.refuse.pop(key)
        if key in self.answers:
            return self.answers.pop(key)
        rows = _queried(self.intuit[entity], where)[int(start) - 1:int(start) - 1 + int(size)]
        page = {entity: rows, 'startPosition': int(start), 'maxResults': len(rows)} if rows else {}
        return _response(200, {'QueryResponse': page, 'time': '2026-11-06T04:00:00.000-07:00'})

    def _run(self, connection):
        return self.env['migration.run'].create({'project_id': self.project.id, 'run_type': 'extract',
                                                 'source_ref': '%s,%d' % (connection._name, connection.id)})

    def _cron(self, run, until=('done', 'failed'), passes=30):
        for _i in range(passes):
            if run.state in until:
                break
            self.env['migration.run']._cron_process()
        return run.state

    def _staged(self):
        return self.env['migration.staging.record'].search([('project_id', '=', self.project.id)], order='id')

    def _counts(self):
        return dict(Counter(self._staged().mapped('object_type')))

    def _snapshot(self):
        return [(s.id, s.object_type, s.source_id, json.dumps(s.raw_payload, sort_keys=True)) for s in self._staged()]

    def test_01_object_types_in_load_order_known_to_the_engine(self):
        connection = self._new()
        self.assertEqual(connection._migration_object_types(), TYPES)
        self.assertFalse(set(TYPES) - set(dict(self.env['migration.staging.record']._fields['object_type'].selection)))
        self.assertIn('qb.connection', dict(self.env['migration.run']._selection_source_ref()))

    def test_02_a_cloud_connection_extracts_every_entity_page_by_page_only_through_the_relay(self):
        connection = self._new(fgt_consent=True)
        run = self._run(connection)
        with patch('requests.get') as get, patch('requests.post') as post, \
                patch('requests.Session.request') as session:
            run.action_extract()
            self.assertEqual(self._cron(run), 'done')
        for mock in (get, post, session):
            mock.assert_not_called()
        calls = self.relay.call_args_list
        self.assertEqual({c.args[:3] for c in calls}, {(MODULE, 'quickbooks@%d' % connection.id, 'GET')})
        today = fields.Date.to_string(fields.Date.context_today(connection))
        self.assertEqual([c.kwargs['params']['query'] for c in calls[:-2]],
                         [query.replace('TODAY', today) for query in QUERIES])
        self.assertEqual({c.args[3] for c in calls[:-2]}, {'v3/company/9130/query'})
        self.assertEqual({c.kwargs['params']['minorversion'] for c in calls}, {'75'})
        # both reports at the same date, each with its parameter: end_date, and report_date for the inventory
        # (QuickBooks-V3-DotNET-SDK, Test/Intuit.Ipp.Test/SDKV3Test/Services/QBO/Reports.cs)
        self.assertEqual([(c.args[3], c.kwargs['params']) for c in calls[-2:]],
                         [('v3/company/9130/reports/TrialBalance', {'end_date': today, 'minorversion': '75'}),
                          ('v3/company/9130/reports/InventoryValuationSummary',
                           {'report_date': today, 'minorversion': '75'})])
        self.assertEqual(self._counts(), COUNTS)
        self.assertEqual(self._staged().filtered(lambda s: s.object_type == 'exchangerate').mapped('source_id'), ['EUR'])
        reports = self._staged().filtered(lambda s: s.object_type == 'custom')
        self.assertEqual([(report.source_id, report.normalized_code, report.raw_payload) for report in reports],
                         [('TrialBalance', today, _trial_balance(today)),
                          ('InventoryValuationSummary', today, _inventory_valuation(today))])
        invoice = self._staged().filtered(lambda s: s.object_type == 'invoice')
        self.assertEqual((invoice.source_id, invoice.source_realm, invoice.raw_payload),
                         ('130', '9130', self.intuit['Invoice'][0]))
        self.assertEqual(run.objects_processed, sum(COUNTS.values()))

    def test_03_a_sandbox_connection_extracts_through_quickbooks_test(self):
        self.intuit['Customer'] = self.intuit['Customer'][:2]
        connection = self._new(fgt_consent=True, is_sandbox=True)
        run = self._run(connection)
        run.action_extract()
        self.assertEqual(self._cron(run), 'done')
        self.assertEqual({c.args[1] for c in self.relay.call_args_list}, {'quickbooks-test@%d' % connection.id})

    def test_04_a_direct_connection_does_not_extract_and_calls_nothing(self):
        bought = self._bought()
        unconnected = self._new(name='QB not connected', fgt_consent=True, realm_id=False)
        with patch('requests.get') as get, patch('requests.post') as post, \
                patch('requests.Session.request') as session:
            for connection, says in ((bought, 'create a new QuickBooks connection'), (unconnected, 'Connect')):
                with self.subTest(connection=connection.name):
                    run = self._run(connection)
                    with self.assertRaises(UserError) as refused:
                        run.action_extract()
                    self.assertIn(says, str(refused.exception))
                    self._cron(run)
                    self.assertFalse(run.state)
                    with self.assertRaises(UserError):   # nor when the engine asks for a page some other way
                        connection._migration_extract_page('account', None)
        self.assertFalse(self._staged())
        for mock in (get, post, session, self.relay, self.ensure):
            mock.assert_not_called()

    def test_05_extracting_again_updates_the_same_staging_rows(self):
        self.intuit['Customer'] = self.intuit['Customer'][:3]
        connection = self._new(fgt_consent=True)
        run = self._run(connection)
        run.action_extract()
        self._cron(run)
        first = self._staged()
        self.intuit['Customer'][0] = dict(self.intuit['Customer'][0], DisplayName='Customer 1 Ltd')
        for again in (self._run(connection), run):   # a new run of the project, and Extract on the finished one
            again.action_extract()
            self.assertEqual(self._cron(again), 'done')
            self.assertEqual(self._staged(), first)
        changed = first.filtered(lambda s: s.object_type == 'customer' and s.source_id == '1')
        self.assertEqual((changed.normalized_name, changed.validation_status), ('Customer 1 Ltd', 'pending'))

    def test_06_a_refusal_of_the_relay_mid_run_pauses_it_with_its_cursor_and_the_staging_as_it_was(self):
        connection = self._new(fgt_consent=True)
        for code in ('no_service', 'permit_expired', 'busy', 'credential_missing'):
            with self.subTest(code=code):
                self.health.reset_mock()
                run = self._run(connection)
                run.action_extract()
                self.refuse[('Customer', 1001)] = _refusal(code)
                before = None
                for _i in range(30):
                    if run.state == 'paused':
                        break
                    before = self._snapshot()
                    self.env['migration.run']._cron_process()
                self.assertEqual(run.state, 'paused')
                self.assertEqual((run.cursor, run.pending_objects[0]), (1001, 'customer'))
                self.assertIn('Refused by FlexigoTech Cloud', run.error_messages)
                self.assertEqual(self._snapshot(), before)
                self.health.assert_called_once_with(MODULE, {}, [{'type': 'relay', 'code': code, 'count': 1}])
                self.assertEqual(self._cron(run), 'done')
                self.assertEqual(self._counts(), COUNTS)

    def test_07_the_normalizer(self):
        connection = self._new()
        cases = {
            'account': ({'Id': '33', 'Name': 'Checking', 'FullyQualifiedName': 'Bank:Checking', 'AcctNum': '1010',
                         'Active': False}, 'Bank:Checking', '1010', False),
            'taxcode': ({'Id': '2', 'Name': 'TAX', 'Active': True}, 'TAX', False, True),
            'term': ({'Id': '3', 'Name': 'Net 30'}, 'Net 30', False, True),
            'class': ({'Id': '5', 'Name': 'East', 'FullyQualifiedName': 'Region:East'}, 'Region:East', False, True),
            'location': ({'Id': '1', 'Name': 'Garden', 'FullyQualifiedName': 'Garden', 'Active': False}, 'Garden',
                         False, False),
            'customer': ({'Id': '7', 'DisplayName': "Amy's Bird Sanctuary", 'FullyQualifiedName': 'Amy:Birds',
                          'Active': True}, "Amy's Bird Sanctuary", False, True),
            'vendor': ({'Id': '56', 'DisplayName': "Bob's Burger Joint", 'AcctNum': 'V-1'}, "Bob's Burger Joint",
                       False, True),
            'item': ({'Id': '11', 'Name': 'Pump', 'FullyQualifiedName': 'Garden:Pump', 'Sku': 'P-11'}, 'Garden:Pump',
                     'P-11', True),
            'invoice': ({'Id': '130', 'DocNumber': '1037', 'CustomerRef': {'value': '7', 'name': "Amy's Bird"},
                         'Balance': 362.07}, "Amy's Bird", '1037', True),
            'bill': ({'Id': '150', 'VendorRef': {'value': '56', 'name': "Bob's Burger Joint"}, 'Balance': 108.09},
                     "Bob's Burger Joint", False, True),
            'creditmemo': ({'Id': '160', 'DocNumber': '1040', 'CustomerRef': {'value': '7', 'name': "Amy's Bird"},
                            'RemainingCredit': 50.0}, "Amy's Bird", '1040', True),
            'vendorcredit': ({'Id': '170', 'DocNumber': 'VC-3', 'Balance': 8.09,
                              'VendorRef': {'value': '56', 'name': "Bob's Burger Joint"}}, "Bob's Burger Joint", 'VC-3',
                             True),
            # Cola 1119: an employee by its DisplayName and EmployeeNumber; a time activity by whose time it is
            'employee': ({'Id': '55', 'DisplayName': 'Emily Platt', 'EmployeeNumber': 'E-7', 'Active': False},
                         'Emily Platt', 'E-7', False),
            'timeactivity': ({'Id': '1', 'TxnDate': '2026-11-30', 'NameOf': 'Vendor',
                              'VendorRef': {'value': '56', 'name': "Bob's Burger Joint"}}, "Bob's Burger Joint",
                             '2026-11-30', True),
        }
        for object_type, (payload, name, code, active) in cases.items():
            with self.subTest(object_type=object_type):
                self.assertEqual(connection._migration_normalize(object_type, payload), {
                    'source_id': payload['Id'], 'source_realm': '9130', 'normalized_name': name,
                    'normalized_code': code, 'normalized_active': active})
        self.assertEqual(connection._migration_normalize('custom', _trial_balance('2026-10-31')), {
            'source_id': 'TrialBalance', 'source_realm': '9130', 'normalized_name': 'TrialBalance',
            'normalized_code': '2026-10-31', 'normalized_active': True})
        self.assertEqual(connection._migration_normalize('custom', _inventory_valuation('2026-10-31')), {
            'source_id': 'InventoryValuationSummary', 'source_realm': '9130',
            'normalized_name': 'InventoryValuationSummary', 'normalized_code': '2026-10-31', 'normalized_active': True})

    def test_08_an_error_of_intuit_fails_the_run_and_keeps_its_cursor(self):
        connection = self._new(fgt_consent=True)
        fault = {'Fault': {'Error': [{'Message': 'Invalid query', 'code': '4000'}], 'type': 'ValidationFault'}}
        for answer in (_response(400, fault), _response(200, {'QueryResponse': fault})):
            with self.subTest(status=answer.status_code):
                run = self._run(connection)
                run.action_extract()
                self.answers[('Customer', 1001)] = answer
                with mute_logger('odoo.addons.flexigo_migration_base.models.migration_run'):
                    self.assertEqual(self._cron(run), 'failed')
                self.assertEqual((run.cursor, run.pending_objects[0]), (1001, 'customer'))
                self.assertIn('QuickBooks', run.error_messages)
                self.health.assert_not_called()

    def test_10_the_inactive_accounts_customers_vendors_and_lists_are_extracted_too(self):
        """Cola 1416: what was made inactive in QuickBooks is still referenced by the Trial Balance and the open items
        (Intuit keeps the references), so it is extracted, inactive, like the rest. A tax code is only mapped, never
        loaded: an inactive one is not asked for."""
        for entity in ('Account', 'TaxCode', 'Term', 'Class', 'Department', 'Customer', 'Vendor', 'Item',
                       'Employee'):   # Cola 1119: and the employees
            self.intuit[entity] = [*self.intuit[entity][:1], {
                'Id': '9%d' % len(entity), 'Name': 'Old %s' % entity, 'DisplayName': 'Old %s' % entity,
                'FullyQualifiedName': 'Old %s' % entity, 'DueDays': 30, 'Active': False}]
        run = self._run(self._new(fgt_consent=True))
        run.action_extract()
        self.assertEqual(self._cron(run), 'done', run.error_messages)
        inactive = self._staged().filtered(lambda s: not s.normalized_active)
        self.assertEqual(sorted((s.object_type, s.normalized_name) for s in inactive), [
            ('account', 'Old Account'), ('class', 'Old Class'), ('customer', 'Old Customer'),
            ('employee', 'Old Employee'), ('item', 'Old Item'), ('location', 'Old Department'), ('term', 'Old Term'), ('vendor', 'Old Vendor')])

    def test_09_another_intuit_app_or_the_sandbox_on_a_saved_cloud_connection_needs_a_new_connection(self):
        connection = self._new(fgt_consent=True, fgt_client_secret='the-secret')
        saved_at = connection.fgt_saved_at
        self.assertTrue(saved_at)
        for vals in ({'oauth_client_id': 'other-app'}, {'is_sandbox': True}):
            with self.subTest(vals=vals), self.assertRaises(UserError):
                connection.write(vals)
        self.assertEqual((connection.oauth_client_id, connection.is_sandbox, connection.fgt_saved_at),
                         ('client-id', False, saved_at))
        connection.write({'oauth_client_id': 'client-id', 'is_sandbox': False, 'name': 'the same values are fine'})
        self._new().write({'oauth_client_id': 'other-app', 'is_sandbox': True})      # nothing saved yet
        self._bought().write({'oauth_client_id': 'other-app', 'is_sandbox': True})   # bought: as before
        self.store.assert_called_once()

    def test_11_the_history_months_ask_for_the_transactions_since_that_day_and_the_attachments(self):
        """Cola 1115: off (0) by default; N months: the nine transactions with TxnDate from N months before today,
        and every Attachable, before the reports (Intuit's query has no OR: the open invoices and bills are still
        asked apart)."""
        connection = self._new(fgt_consent=True, history_months=3)
        history = ['history_invoice', 'salesreceipt', 'payment', 'history_bill', 'purchase', 'billpayment',
                   'journalentry', 'deposit', 'transfer', 'attachable']
        self.assertEqual(connection._migration_object_types(), [*TYPES[:-1], *history, 'custom'])
        self.assertFalse(set(history) - set(dict(self.env['migration.staging.record']._fields['object_type'].selection)))
        since = fields.Date.to_string(fields.Date.context_today(connection) - relativedelta(months=3))
        for object_type, entity in (('payment', 'Payment'), ('history_invoice', 'Invoice'), ('attachable', 'Attachable')):
            self.intuit[entity] = []
            self.relay.reset_mock()
            self.assertEqual(connection._migration_extract_page(object_type, None), ([], None))
            where = '' if entity == 'Attachable' else " WHERE TxnDate >= '%s'" % since
            self.assertEqual(self.relay.call_args.kwargs['params']['query'],
                             'SELECT * FROM %s%s STARTPOSITION 1 MAXRESULTS 1000' % (entity, where))
        self.assertEqual(self._new()._migration_object_types(), TYPES)

    def test_12_a_company_without_multicurrency_is_not_asked_its_exchange_rates(self):
        """1.1.8, R-k of equipo-marc (R1): Intuit keeps ExchangeRate for companies with multicurrency on; a Fault for it
        would fail the extraction of every company of one currency. MultiCurrencyEnabled false: not asked."""
        self.intuit['Customer'] = self.intuit['Customer'][:2]
        self.intuit['Preferences'][0]['CurrencyPrefs']['MultiCurrencyEnabled'] = False
        fault = {'Fault': {'Error': [{'Message': 'Multicurrency is not enabled', 'code': '610'}],
                           'type': 'ValidationFault'}}
        self.answers[('ExchangeRate', 1)] = _response(200, {'QueryResponse': fault})
        run = self._run(self._new(fgt_consent=True))
        run.action_extract()
        self.assertEqual(self._cron(run), 'done', run.error_messages)
        self.assertIn(('ExchangeRate', 1), self.answers)   # never asked
        self.assertFalse(self._staged().filtered(lambda s: s.object_type == 'exchangerate'))
        self.assertEqual(self._counts()['estimate'], 1)   # and the types after it are extracted

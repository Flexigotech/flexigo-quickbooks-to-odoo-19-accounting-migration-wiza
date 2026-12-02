# -*- coding: utf-8 -*-
"""20.0.1.1.4, Cola 1112: every edition of QuickBooks Online. The extraction reads the company (CompanyInfo.Country,
Preferences), the tax agencies (TaxAgency) and the tax rates (TaxRate) with the tax codes; the load checks the edition
against the company and its localization, makes each tax code the taxes of Odoo of its rates (the localization's with the
same use and percentage, else new ones that post to the account of the agency, several rates a group), gives them to
the items and, for a customer whose default tax code is another sales tax, the fiscal position of the localization that
maps it; and the opening reconciles the tax balance of each agency. Intuit's JSON as in its schema
(github.com/intuit/QuickBooks-V3-Java-SDK, ipp-v3-java-data/src/main/xsd: Finance.xsd CompanyInfo, Preferences,
TaxRate, TaxCode, Item; IntuitNamesTypes.xsd TaxAgency, Customer) and the UK sample of developer.intuit.com/
quickbooks-online/docs/workflows/calculate-sales-tax/automated-sales-tax-for-non-us-locales (TaxCode «20.0% S» of the
rate «SS-20.0»). No sandbox of Intuit was reachable: the shapes are the official ones, not seen in a real company."""
from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from . import test_qb_load
from .test_fgt_cloud import RelayStandIn, _response
from .test_qb_extract import QUERY, _inventory_valuation, _queried

CUTOFF = '2026-10-31'


def _ref(value):
    return {'value': value}


def _rates(*ids):
    return {'TaxRateDetail': [{'TaxRateRef': _ref(i), 'TaxTypeApplicable': 'TaxOnAmount', 'TaxOrder': 0}
                              for i in ids]}


def _row(account_id, name, debit='', credit=''):
    return {'ColData': [{'value': name, 'id': account_id}, {'value': debit}, {'value': credit}]}


def _maps(position, source, target):
    """The fiscal position maps source to target (Odoo 19: the replacement tax names the position and what it replaces)."""
    target.write({'fiscal_position_ids': [Command.link(position.id)], 'original_tax_ids': [Command.link(source.id)]})


@tagged('post_install', '-at_install')
class TestQbTax(RelayStandIn, TransactionCase):
    _engine = test_qb_load.TestQbLoad._engine
    _load = test_qb_load.TestQbLoad._load
    _loaded = test_qb_load.TestQbLoad._loaded

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.gbp = cls.env.ref('base.GBP')
        cls.gbp.active = True
        cls.company = cls.env['res.company'].create({'name': 'QB UK Co', 'currency_id': cls.gbp.id,
                                                     'country_id': cls.env.ref('base.uk').id})
        cls.project = cls.env['migration.project'].create({'name': 'QB tax', 'source_type': 'qbo',
                                                           'company_id': cls.company.id})
        cls.mapping = cls.env['migration.mapping.set'].create({'name': 'QB tax', 'version': '1112',
                                                               'project_id': cls.project.id})
        cls.project.mapping_set_id = cls.mapping
        cls.env['account.journal'].create({'name': 'Miscellaneous', 'code': 'QBMSC', 'type': 'general',
                                           'company_id': cls.company.id})
        Account = cls.env['account.account'].with_company(cls.company)
        cls.accounts = {code: Account.create({'name': code, 'code': code, 'account_type': kind,
                                              'company_ids': [Command.set(cls.company.ids)]})
                        for code, kind in (('QB1010', 'asset_cash'), ('QB2200', 'liability_current'),
                                           ('QB2201', 'asset_current'), ('QB2300', 'liability_current'),
                                           ('QB3000', 'equity'), ('QB4000', 'income'))}
        # what the localization (l10n_uk) gives the company: 20% and 0% (EC) sales taxes, the 20% one by default, on
        # QB2200, and a fiscal position that maps the one to the other
        cls.env['account.tax.group'].create({'name': 'VAT', 'company_id': cls.company.id,
                                             'country_id': cls.env.ref('base.uk').id})
        Tax = cls.env['account.tax'].with_company(cls.company)
        cls.standard, cls.ec = (Tax.create({'name': name, 'amount': amount, 'amount_type': 'percent',
                                            'type_tax_use': 'sale', 'company_id': cls.company.id,
                                            'country_id': cls.env.ref('base.uk').id})
                                for name, amount in (('20% ST', 20.0), ('0% EC G', 0.0)))
        cls.standard.invoice_repartition_line_ids.filtered(lambda l: l.repartition_type == 'tax').account_id = \
            cls.accounts['QB2200']
        cls.company.account_sale_tax_id = cls.standard
        cls.eu = cls.env['account.fiscal.position'].create({'name': 'EU', 'company_id': cls.company.id})
        _maps(cls.eu, cls.standard, cls.ec)

    def setUp(self):
        super().setUp()
        self._stand_in()
        self.relay.side_effect = self._intuit
        self.connection = self._new(fgt_consent=True, company_id=self.company.id)
        accounts = (('33', 'Current', 'QB1010', 'Bank', 'Checking'),
                    ('70', 'VAT Control', 'QB2200', 'Other Current Liability', 'GlobalTaxPayable'),
                    ('71', 'VAT Suspense', 'QB2201', 'Other Current Asset', 'GlobalTaxSuspense'),
                    ('72', 'Old VAT', 'QB2300', 'Other Current Liability', 'GlobalTaxPayable'),
                    ('92', 'Retained Earnings', 'QB3000', 'Equity', 'RetainedEarnings'),
                    ('79', 'Sales', 'QB4000', 'Income', 'SalesOfProductIncome'))
        self.intuit = {
            'CompanyInfo': [{'Id': '1', 'CompanyName': "Craig's Design UK", 'Country': 'GB'}],
            'Preferences': [{'Id': '1', 'TaxPrefs': {'UsingSalesTax': True},
                             'CurrencyPrefs': {'MultiCurrencyEnabled': False, 'HomeCurrency': _ref('GBP')}}],
            'Account': [{'Id': i, 'Name': name, 'FullyQualifiedName': name, 'AcctNum': code, 'AccountType': kind,
                         'AccountSubType': sub, 'Active': True} for i, name, code, kind, sub in accounts],
            'TaxAgency': [
                {'Id': '1', 'DisplayName': 'HM Revenue & Customs', 'TaxTrackedOnSales': True,
                 'TaxTrackedOnPurchases': True, 'TaxTrackedOnSalesAccountRef': _ref('70'),
                 'TaxOnPurchasesAccountRef': _ref('71')},
                # an agency whose rates are mapped to no tax of Odoo: its balance is not where Odoo's taxes post
                {'Id': '2', 'DisplayName': 'Old agency', 'TaxTrackedOnSales': True,
                 'TaxTrackedOnSalesAccountRef': _ref('72')},
            ],
            'TaxRate': [
                {'Id': '4', 'Name': 'SS-20.0', 'RateValue': 20, 'AgencyRef': _ref('1'), 'SpecialTaxType': 'NONE',
                 'Active': True},
                {'Id': '6', 'Name': 'RR-12.5', 'Description': 'Reduced', 'RateValue': 12.5, 'AgencyRef': _ref('1'),
                 'SpecialTaxType': 'NONE', 'Active': True},
                {'Id': '7', 'Name': 'ECG-0.0', 'RateValue': 0, 'AgencyRef': _ref('1'), 'SpecialTaxType': 'ZERO_RATE',
                 'Active': True},
                {'Id': '8', 'Name': 'RC-20.0', 'RateValue': 20, 'AgencyRef': _ref('1'),
                 'SpecialTaxType': 'REVERSE_CHARGE', 'Active': True},
            ],
            'TaxCode': [
                {'Id': '3', 'Name': '20.0% S', 'Taxable': True, 'TaxGroup': True, 'Active': True,
                 'SalesTaxRateList': _rates('4'), 'PurchaseTaxRateList': _rates('4')},
                {'Id': '5', 'Name': '12.5% R', 'Taxable': True, 'TaxGroup': True, 'Active': True,
                 'SalesTaxRateList': _rates('6')},
                {'Id': '6', 'Name': 'EC Goods Zero-rated', 'Taxable': True, 'TaxGroup': True, 'Active': True,
                 'SalesTaxRateList': _rates('7')},
                {'Id': '7', 'Name': 'Two rates', 'Taxable': True, 'TaxGroup': True, 'Active': True,
                 'SalesTaxRateList': _rates('4', '6')},
                {'Id': '8', 'Name': 'Reverse charge', 'Taxable': True, 'TaxGroup': True, 'Active': True,
                 'PurchaseTaxRateList': _rates('8')},
                {'Id': '9', 'Name': 'NON', 'Taxable': False, 'Active': True},
            ],
            'Customer': [{'Id': '1', 'DisplayName': 'Lyon Gardens', 'DefaultTaxCodeRef': _ref('6'), 'Active': True},
                         {'Id': '2', 'DisplayName': 'Leeds Tiles', 'DefaultTaxCodeRef': _ref('3'), 'Active': True}],
            'Item': [{'Id': '11', 'Name': 'Design', 'FullyQualifiedName': 'Design', 'Type': 'Service',
                      'UnitPrice': 75, 'SalesTaxCodeRef': _ref('5'), 'PurchaseTaxCodeRef': _ref('3'),
                      'Active': True}],
        }
        self.trial_balance = [_row('33', 'Current', debit='1250.00'), _row('70', 'VAT Control', credit='200.00'),
                              _row('71', 'VAT Suspense', debit='50.00'), _row('72', 'Old VAT', credit='30.00'),
                              _row('92', 'Retained Earnings', credit='1070.00')]

    def _intuit(self, module, platform, method, path, **kwargs):
        params = kwargs['params']
        if path == 'v3/company/9130/reports/TrialBalance':
            return _response(200, {
                'Header': {'ReportName': 'TrialBalance', 'EndPeriod': CUTOFF, 'Currency': 'GBP'},
                'Columns': {'Column': [{'ColTitle': '', 'ColType': 'Account'},
                                       {'ColTitle': 'Debit', 'ColType': 'Money'},
                                       {'ColTitle': 'Credit', 'ColType': 'Money'}]},
                'Rows': {'Row': self.trial_balance}})
        if path == 'v3/company/9130/reports/InventoryValuationSummary':
            return _response(200, _inventory_valuation(params['report_date']))
        entity, where, start, _size = QUERY.fullmatch(params['query']).groups()
        rows = _queried(self.intuit.get(entity, []), where) if start == '1' else []
        return _response(200, {'QueryResponse': {entity: rows} if rows else {}})

    def test_01_tax_codes_become_the_taxes_of_the_localization_or_new_ones_on_the_agency_account(self):
        Tax = self.env['account.tax'].with_company(self.company)
        before = Tax.search_count([('company_id', '=', self.company.id)])
        load = self._load()
        sale, purchase = self._loaded('taxcode', '3/sale'), self._loaded('taxcode', '3/purchase')
        self.assertEqual(sale, self.standard)                      # the localization's 20% sales tax
        self.assertEqual((purchase.amount, purchase.type_tax_use, purchase.name), (20.0, 'purchase', 'QuickBooks SS-20.0'))
        self.assertEqual(purchase.invoice_repartition_line_ids.filtered(lambda l: l.repartition_type == 'tax').account_id,
                         self.accounts['QB2201'])                  # TaxOnPurchasesAccountRef of the agency
        reduced = self._loaded('taxcode', '5/sale')
        self.assertEqual((reduced.amount, reduced.type_tax_use, reduced.name), (12.5, 'sale', 'QuickBooks RR-12.5'))
        self.assertEqual(reduced.refund_repartition_line_ids.filtered(lambda l: l.repartition_type == 'tax').account_id,
                         self.accounts['QB2200'])                  # TaxTrackedOnSalesAccountRef
        self.assertEqual(self._loaded('taxcode', '6/sale'), self.ec)
        group = self._loaded('taxcode', '7/sale')
        self.assertEqual((group.amount_type, group.children_tax_ids), ('group', self.standard | reduced))
        self.assertFalse(self._loaded('taxcode', '8/purchase'))   # reverse charge: mapped by hand
        self.assertIn('taxcode 8:', load.error_messages)
        self.assertFalse(self._loaded('taxcode', '9'))             # no rates: only mapped
        self.assertEqual(Tax.search_count([('company_id', '=', self.company.id)]), before + 3)
        design = self._loaded('item', '11')
        self.assertEqual((design.taxes_id, design.supplier_taxes_id), (reduced, purchase))
        self.assertEqual(self._loaded('customer', '1').property_account_position_id, self.eu)
        self.assertFalse(self._loaded('customer', '2').property_account_position_id)   # the default tax
        # loading again makes nothing twice
        self._load()
        self.assertEqual(Tax.search_count([('company_id', '=', self.company.id)]), before + 3)

    def test_02_the_mapping_of_the_user_wins(self):
        self.env['migration.mapping.value'].create({'mapping_set_id': self.mapping.id, 'category': 'tax_code',
                                                    'source_value': '12.5% R', 'target_model': 'account.tax',
                                                    'target_record_id': self.standard.id})
        self._load()
        self.assertEqual(self._loaded('taxcode', '5/sale'), self.standard)
        self.assertEqual(self._loaded('taxcode', '5/sale').amount, 20.0)

    def test_03_the_tax_balances_of_each_agency_are_reconciled(self):
        self._load()
        lines = self.env['migration.reconciliation'].search([('project_id', '=', self.project.id),
                                                             ('reconciliation_type', '=', 'tax')])
        found = {line.account_code: (line.source_amount, line.target_amount) for line in lines}
        self.assertEqual(found, {'HM Revenue & Customs/sale': (-200.0, -200.0),
                                 'HM Revenue & Customs/purchase': (50.0, 50.0),
                                 'Old agency/sale': (-30.0, 0.0)})

    def test_04_another_edition_currency_or_localization_is_said_before_loading(self):
        self.intuit['CompanyInfo'][0]['Country'] = 'CA'
        self.intuit['Preferences'][0]['CurrencyPrefs']['HomeCurrency'] = _ref('CAD')
        load = self._load()
        self.assertIn('companyinfo 1: The QuickBooks Online company is of the CA edition', load.error_messages)
        self.assertIn('preferences 1: The home currency of QuickBooks Online is CAD', load.error_messages)
        self.intuit['CompanyInfo'][0]['Country'] = 'United Kingdom'
        self.company.chart_template = 'generic_coa'
        load = self._load()
        self.assertIn('install the localization l10n_uk', load.error_messages)

    def test_05_a_report_in_another_currency_is_said_in_words(self):
        """In Odoo 17 and 18 the first argument of _() is named «source»: a placeholder with that name made a TypeError
        («got multiple values for argument 'source'») of the message (odoo/tools/translate.py, 17: GettextAlias.__call__,
        18: get_text_alias; 19 and 20 take it positional-only)."""
        report = {'Header': {'Currency': 'CAD', 'EndPeriod': CUTOFF}, 'Columns': {'Column': []}}
        with self.assertRaisesRegex(UserError, 'Trial Balance of QuickBooks is in CAD and QB UK Co works in GBP'):
            self.connection._qb_trial_balance(self.project, report)
        with self.assertRaisesRegex(UserError, 'Inventory Valuation Summary of QuickBooks is in CAD and QB UK Co works in GBP'):
            self.connection._qb_inventory(self.project, report)

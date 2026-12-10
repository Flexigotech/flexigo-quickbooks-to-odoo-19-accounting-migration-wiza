# -*- coding: utf-8 -*-
# Only for the gate: installs Timesheets (hr_timesheet, with Employees) next to the QuickBooks migration so the tests of the
# employees and their hours (tests/test_qb_opening.py test_17 and test_18) run. Outside the top of the repository on
# purpose: the App Store and Odoo.sh only read the modules there, so it is never published nor installed by a customer.
{
    'name': 'QuickBooks Migration: Timesheets test bridge',
    'version': '18.0.1.0.0',
    'summary': 'Test-only: Timesheets next to the QuickBooks migration, for its tests of employees and hours.',
    'author': 'FlexigoTech',
    'license': 'OPL-1',
    'category': 'Hidden/Tests',
    'depends': ['flexigo_quickbooks_to_odoo_19_accounting_migration_wiza', 'hr_timesheet'],
    'data': [],
    'installable': True,
    'application': False,
    'auto_install': False,
}

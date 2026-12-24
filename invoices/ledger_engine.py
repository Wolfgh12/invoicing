"""
NanaBill Corporate Double-Entry General Ledger, Cashbook & Trial Balance Engine.
Extracted cleanly from invoices/views.py for modularity, editor speed, and
audit maintainability with 100% route and feature compatibility.
"""
import os
import re
import csv
from datetime import datetime, date
from decimal import Decimal

from django.http import HttpResponse, JsonResponse
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.template.loader import get_template
from django.db.models.functions import Lower
from django.utils import timezone
from xhtml2pdf import pisa

from .models import (
    Invoice,
    Payment,
    Student,
    SystemConfiguration,
    ActivityLog,
    PaystackTransaction,
    AccountingPeriodLock,
    LedgerExpense,
    LedgerReconciliation,
)
from .licensing import (
    can_view_ledger,
    get_effective_branch_scope,
    get_request_workspace,
    is_workspace_owner,
    scope_queryset_by_workspace,
    scope_queryset_for_tenant,
)


# --- LAZY SHARED HELPERS (ZERO CIRCULAR IMPORT RISK) ---
def _clean_inquiry_text(raw_val, max_len=100, fallback=""):
    from .views import _clean_inquiry_text as _fn
    return _fn(raw_val, max_len=max_len, fallback=fallback)


def _extract_installment_events(payment, invoice, online_txs):
    from .views import _extract_installment_events as _fn
    return _fn(payment, invoice, online_txs)


def _normalize_report_mode_key(raw_label, fallback_method='cash'):
    from .views import _normalize_report_mode_key as _fn
    return _fn(raw_label, fallback_method=fallback_method)


def get_brand_assets(config):
    from .views import get_brand_assets as _fn
    return _fn(config)


def get_brand_theme(config):
    from .views import get_brand_theme as _fn
    return _fn(config)


def is_invoice_cleared(invoice):
    from .views import is_invoice_cleared as _fn
    return _fn(invoice)


def link_callback(uri, rel):
    from .views import link_callback as _fn
    return _fn(uri, rel)


LEDGER_ALLOWED_CURRENCIES = ('GHS', 'USD', 'EUR', 'GBP')
LEDGER_ALLOWED_PERIODS = (
    ('month', 'This Month'),
    ('quarter', 'This Quarter'),
    ('year', 'This Year'),
    ('all', 'All Time'),
    ('custom', 'Custom Range'),
)
LEDGER_PERIOD_LABELS = dict(LEDGER_ALLOWED_PERIODS)
LEDGER_MODE_LABELS = {
    'momo': 'Mobile Money (MoMo)',
    'card': 'Card',
    'bank': 'Bank Transfer',
    'cash': 'Cash',
}
LEDGER_CHART_OF_ACCOUNTS = {
    '1010': ('Mobile Money Clearing (MoMo)', 'Asset', 'DR'),
    '1020': ('Bank & Card Settlement Account', 'Asset', 'DR'),
    '1030': ('Cash on Hand', 'Asset', 'DR'),
    '1200': ('Accounts Receivable (AR)', 'Asset', 'DR'),
    '2200': ('Output Tax Payable (GRA VAT / NHIL / GETFund)', 'Liability', 'CR'),
    '2300': ("Director's Loan & Owner Equity", 'Equity / Liability', 'CR'),
    '4000': ('Operating / Service Revenue', 'Revenue', 'CR'),
    '5100': ('Paystack Gateway Fees', 'Expense', 'DR'),
    '5110': ('Legacy Platform Fees (Historical)', 'Expense', 'DR'),
    '5200': ('General Operating Expenses', 'Expense', 'DR'),
    '5210': ('Salaries, Wages & Allowances', 'Expense', 'DR'),
    '5220': ('Rent & Office Space', 'Expense', 'DR'),
    '5230': ('Utilities, Internet & Airtime', 'Expense', 'DR'),
    '5240': ('Supplies, Equipment & Inventory', 'Expense', 'DR'),
    '5250': ('Marketing & Advertising', 'Expense', 'DR'),
    '5260': ('Transport, Fuel & Logistics', 'Expense', 'DR'),
    '5270': ('Professional Services & Legal', 'Expense', 'DR'),
    '5280': ('Taxes, Levies & Compliance', 'Expense', 'DR'),
    '5290': ('Software & Subscriptions', 'Expense', 'DR'),
}


def _mode_to_cash_account(mode_key):
    mk = (mode_key or 'cash').strip().lower()
    if mk == 'momo':
        return '1010'
    if mk in ('bank', 'card'):
        return '1020'
    return '1030'


def _parse_iso_date_safe(raw_val):
    clean = (raw_val or '').strip()
    if not clean:
        return None
    try:
        return datetime.strptime(clean, '%Y-%m-%d').date()
    except ValueError:
        return None


def _csv_safe_cell(val):
    """Neutralizes spreadsheet formula injection (=, +, -, @, tab, CR) on CSV export."""
    text = str(val if val is not None else '').replace('\r', ' ').replace('\n', ' ').strip()
    if text and text[0] in ('=', '+', '-', '@', '\t'):
        return "'" + text
    return text


def _build_general_ledger_data(request, for_export=False):
    """
    Corporate Double-Entry General Ledger, Cashbook & Trial Balance engine.
    - Every posting writes balanced Dr/Cr legs across Chart of Accounts (1010-5290).
    - Tracks Invoices (AR), Dated Installments, Operating Expenses, Formal Reversals,
      and verified Paystack Gateway + Platform Fees.
    - Enforces AccountingPeriodLock read-only flags and Bank/MoMo reconciliation state.
    """
    from urllib.parse import quote
    from django.urls import reverse

    today = timezone.localdate()
    workspace = get_request_workspace(request)
    config = workspace
    ledger_enabled = bool(getattr(config, 'auto_generate_ledger', True)) if config else True
    active_lock_date = AccountingPeriodLock.get_active_lock_date(workspace=workspace)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    raw_curr = (request.GET.get('currency') or 'GHS').strip().upper()
    selected_currency = raw_curr if raw_curr in LEDGER_ALLOWED_CURRENCIES else 'GHS'

    raw_tab = (request.GET.get('tab') or 'journal').strip().lower()
    selected_tab = raw_tab if raw_tab in ('journal', 'cashbook', 'trial_balance') else 'journal'

    raw_start = _parse_iso_date_safe(request.GET.get('start_date'))
    raw_end = _parse_iso_date_safe(request.GET.get('end_date'))

    raw_period = (request.GET.get('period') or '').strip().lower()
    if raw_period in LEDGER_PERIOD_LABELS:
        selected_period = raw_period
    elif raw_start or raw_end:
        selected_period = 'custom'
    else:
        selected_period = 'month'

    if selected_period == 'month':
        start_date = date(today.year, today.month, 1)
        end_date = today
    elif selected_period == 'quarter':
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        start_date = date(today.year, q_start_month, 1)
        end_date = today
    elif selected_period == 'year':
        start_date = date(today.year, 1, 1)
        end_date = today
    elif selected_period == 'all':
        start_date = None
        end_date = None
    else:
        start_date = raw_start
        end_date = raw_end
        if start_date and end_date and start_date > end_date:
            start_date, end_date = end_date, start_date

    raw_type = (request.GET.get('entry_type') or 'all').strip().upper()
    entry_type = raw_type if raw_type in ('ALL', 'INVOICE', 'PAYMENT', 'EXPENSE', 'FEE', 'REVERSAL') else 'ALL'

    raw_mode = (request.GET.get('mode') or 'all').strip().lower()
    selected_mode = raw_mode if raw_mode in ('all', 'momo', 'card', 'bank', 'cash') else 'all'

    raw_recon = (request.GET.get('recon') or 'all').strip().lower()
    selected_recon = raw_recon if raw_recon in ('all', 'reconciled', 'pending') else 'all'

    raw_sort = (request.GET.get('sort') or 'desc').strip().lower()
    sort_dir = 'asc' if raw_sort == 'asc' else 'desc'

    search_q = re.sub(r'[\x00-\x1f\x7f]+', ' ', (request.GET.get('q') or '')).strip()[:80]

    selected_client_id = None
    selected_client_name = ''
    raw_client = (request.GET.get('client_id') or '').strip()
    if raw_client.isdigit():
        selected_client_id = int(raw_client)

    try:
        page_num = max(1, int(request.GET.get('page') or 1))
    except (TypeError, ValueError):
        page_num = 1

    inv_scope_qs = scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch)
    exp_scope_qs = scope_queryset_for_tenant(LedgerExpense.objects.all(), workspace, active_branch)

    active_currencies = set(
        c.strip().upper()
        for c in inv_scope_qs.values_list('currency', flat=True).distinct()
        if c
    ) | set(
        c.strip().upper()
        for c in exp_scope_qs.values_list('currency', flat=True).distinct()
        if c
    )
    currency_has_data = {c: (c in active_currencies) for c in LEDGER_ALLOWED_CURRENCIES}

    # Anti-IDOR: prevent inspecting a client ID belonging to another Business Vault or Branch
    if selected_client_id:
        cli_qs = scope_queryset_for_tenant(Student.objects.filter(id=selected_client_id), workspace, active_branch)
        cli_obj = cli_qs.only('id', 'full_name').first()
        if cli_obj:
            selected_client_name = cli_obj.full_name
        else:
            selected_client_id = None
            selected_client_name = ''

    inv_qs = (
        inv_scope_qs.filter(currency=selected_currency)
        .select_related('student', 'branch')
        .prefetch_related('items', 'payments')
    )
    if selected_client_id:
        inv_qs = inv_qs.filter(student_id=selected_client_id)

    invoices_list = list(inv_qs)
    invoice_ids = [inv.id for inv in invoices_list]

    txs_by_invoice = {}
    all_paid_txs = []
    if invoice_ids:
        all_paid_txs = list(
            PaystackTransaction.objects.filter(
                invoice_id__in=invoice_ids,
                processed=True,
                status='SUCCESS',
            ).select_related('invoice', 'invoice__student').order_by('verified_at', 'created_at', 'id')
        )
        for tx in all_paid_txs:
            txs_by_invoice.setdefault(tx.invoice_id, []).append(tx)

    # Operating expenses apply strictly inside this Business Vault & active Branch
    expenses_list = []
    reversed_expense_ids = set()
    if not selected_client_id:
        expenses_list = list(
            exp_scope_qs.filter(currency=selected_currency)
            .select_related('created_by', 'reversed_expense', 'branch')
            .order_by('date', 'id')
        )
        reversed_expense_ids = {
            e.reversed_expense_id for e in expenses_list if e.reversed_expense_id
        }

    recon_map = {
        r.entry_key: r
        for r in scope_queryset_by_workspace(
            LedgerReconciliation.objects.filter(currency=selected_currency),
            workspace,
        ).select_related('reconciled_by')
    }

    # Trial balance accumulators (cumulative through end_date + period activity)
    tb_period_dr = {code: Decimal('0.00') for code in LEDGER_CHART_OF_ACCOUNTS}
    tb_period_cr = {code: Decimal('0.00') for code in LEDGER_CHART_OF_ACCOUNTS}
    tb_cum_dr = {code: Decimal('0.00') for code in LEDGER_CHART_OF_ACCOUNTS}
    tb_cum_cr = {code: Decimal('0.00') for code in LEDGER_CHART_OF_ACCOUNTS}

    def _post_tb(ev_date, dr_code, cr_code, amt_dec):
        if amt_dec <= Decimal('0.00'):
            return
        if end_date is None or ev_date <= end_date:
            if dr_code in tb_cum_dr:
                tb_cum_dr[dr_code] += amt_dec
            if cr_code in tb_cum_cr:
                tb_cum_cr[cr_code] += amt_dec
            if start_date is None or ev_date >= start_date:
                if dr_code in tb_period_dr:
                    tb_period_dr[dr_code] += amt_dec
                if cr_code in tb_period_cr:
                    tb_period_cr[cr_code] += amt_dec

    def _recon_meta(entry_key):
        rec = recon_map.get(entry_key)
        if rec and rec.reconciled:
            return (
                True,
                rec.reconciled_by.username if rec.reconciled_by else 'System',
                timezone.localtime(rec.reconciled_at).strftime('%d %b %Y, %I:%M %p') if rec.reconciled_at else '',
            )
        return False, '', ''

    current_year = today.year
    prev_year = current_year - 1
    yoy_current = {m: Decimal('0.00') for m in range(1, 13)}
    yoy_prev = {m: Decimal('0.00') for m in range(1, 13)}

    prior_ar_debits = Decimal('0.00')
    prior_ar_credits = Decimal('0.00')
    prior_cash_in = Decimal('0.00')
    prior_cash_out = Decimal('0.00')

    period_entries = []
    dashboard_url_base = reverse('dashboard')
    receipts_url_base = reverse('receipt_list')

    # 1. Invoices & Dated Installment Payments
    for inv in invoices_list:
        client_name = inv.student.full_name if inv.student else 'Unassigned Account'
        client_code = inv.student.index_number if inv.student else ''
        client_url = reverse('student_detail', args=[inv.student_id]) if inv.student_id else ''

        inv_date = timezone.localdate(inv.date_created) if inv.date_created else today
        tax_info = inv.tax_breakdown
        inv_total = Decimal(tax_info['grand_total'] or 0)
        inv_net_rev = Decimal(tax_info['subtotal_excl_tax'] or 0)
        inv_tax_amt = Decimal(tax_info['tax_total'] or 0)
        inv_cleared = is_invoice_cleared(inv)

        _post_tb(inv_date, '1200', '4000', inv_net_rev)
        if inv_tax_amt > Decimal('0.00'):
            _post_tb(inv_date, '1200', '2200', inv_tax_amt)

        acct_summary_str = (
            'Dr 1200 AR / Cr 4000 Rev & 2200 Tax'
            if inv_tax_amt > Decimal('0.00')
            else 'Dr 1200 AR / Cr 4000 Rev'
        )
        desc_str = (
            f"Invoice issued to {client_name} (Net {selected_currency} {inv_net_rev:,.2f} + Tax {selected_currency} {inv_tax_amt:,.2f})"
            if inv_tax_amt > Decimal('0.00')
            else f"Invoice issued to {client_name}"
        )

        if start_date and inv_date < start_date:
            prior_ar_debits += inv_total
        elif (start_date is None or inv_date >= start_date) and (end_date is None or inv_date <= end_date):
            e_key = f"inv_{inv.id}"
            is_rec, rec_by, rec_at = _recon_meta(e_key)
            period_entries.append({
                'entry_key': e_key,
                'date_obj': inv_date,
                'date_iso': inv_date.isoformat(),
                'date_display': inv_date.strftime('%d %b %Y'),
                'sort_rank': 0,
                'sort_id': inv.id,
                'reference': inv.invoice_number,
                'reference_url': f"{dashboard_url_base}?q={quote(inv.invoice_number)}",
                'counterparty': client_name,
                'counterparty_code': client_code,
                'counterparty_url': client_url,
                'description': desc_str,
                'type': 'INVOICE',
                'type_label': 'Invoice • AR Debit',
                'debit_account': '1200',
                'credit_account': '4000',
                'account_summary': acct_summary_str,
                'mode': '',
                'mode_label': '—',
                'debit': inv_total,
                'credit': Decimal('0.00'),
                'amount': inv_total,
                'ar_delta': inv_total,
                'cash_delta': Decimal('0.00'),
                'is_cash_event': False,
                'reconciled': is_rec,
                'reconciled_by': rec_by,
                'reconciled_at': rec_at,
                'is_locked': bool(active_lock_date and inv_date <= active_lock_date),
                'can_reverse': False,
                'expense_id': None,
            })

        inv_txs = txs_by_invoice.get(inv.id, [])
        for pay in inv.payments.all():
            events = _extract_installment_events(pay, inv, inv_txs)
            rec_ref = (pay.receipt_number or inv.invoice_number) if inv_cleared else inv.invoice_number
            for ev_idx, ev in enumerate(events):
                ev_date = ev['date']
                ev_amt = Decimal(ev['amount'] or 0)
                ev_mode = ev['mode'] or 'cash'
                cash_acct = _mode_to_cash_account(ev_mode)

                _post_tb(ev_date, cash_acct, '1200', ev_amt)

                if ev_date.year == current_year:
                    yoy_current[ev_date.month] += ev_amt
                elif ev_date.year == prev_year:
                    yoy_prev[ev_date.month] += ev_amt

                if start_date and ev_date < start_date:
                    prior_ar_credits += ev_amt
                    prior_cash_in += ev_amt
                elif (start_date is None or ev_date >= start_date) and (end_date is None or ev_date <= end_date):
                    mode_lbl = LEDGER_MODE_LABELS.get(ev_mode, ev_mode.title())
                    e_key = f"pay_{pay.id}_{ev_idx}"
                    is_rec, rec_by, rec_at = _recon_meta(e_key)
                    period_entries.append({
                        'entry_key': e_key,
                        'date_obj': ev_date,
                        'date_iso': ev_date.isoformat(),
                        'date_display': ev_date.strftime('%d %b %Y'),
                        'sort_rank': 1,
                        'sort_id': (pay.id * 1000) + ev_idx,
                        'reference': rec_ref,
                        'reference_url': f"{receipts_url_base}?q={quote(inv.invoice_number)}",
                        'counterparty': client_name,
                        'counterparty_code': client_code,
                        'counterparty_url': client_url,
                        'description': f"Payment received from {client_name} (Inv #{inv.invoice_number})",
                        'type': 'PAYMENT',
                        'type_label': 'Payment • Cash Inflow',
                        'debit_account': cash_acct,
                        'credit_account': '1200',
                        'account_summary': f"Dr {cash_acct} / Cr 1200 AR",
                        'mode': ev_mode,
                        'mode_label': mode_lbl,
                        'debit': Decimal('0.00'),
                        'credit': ev_amt,
                        'amount': ev_amt,
                        'ar_delta': -ev_amt,
                        'cash_delta': ev_amt,
                        'is_cash_event': True,
                        'reconciled': is_rec,
                        'reconciled_by': rec_by,
                        'reconciled_at': rec_at,
                        'is_locked': bool(active_lock_date and ev_date <= active_lock_date),
                        'can_reverse': False,
                        'expense_id': None,
                    })

    # 2. Automatic Paystack Gateway (5100) & NanaBill Platform (5110) Fee Postings
    if selected_currency == 'GHS' and not selected_client_id:
        for tx in all_paid_txs:
            gateway_fee = Decimal(tx.paystack_fee_ghs or 0)
            platform_fee = Decimal(tx.platform_fee_ghs or 0)
            if gateway_fee <= Decimal('0.00') and platform_fee <= Decimal('0.00'):
                continue

            tx_dt = tx.verified_at or tx.created_at
            tx_date = timezone.localdate(tx_dt) if tx_dt else today
            tx_mode = _normalize_report_mode_key(tx.channel or tx.payment_instrument, fallback_method='bank')
            cash_acct = _mode_to_cash_account(tx_mode)
            inv_no = tx.invoice.invoice_number if tx.invoice else 'N/A'
            in_period = (start_date is None or tx_date >= start_date) and (end_date is None or tx_date <= end_date)
            is_prior = bool(start_date and tx_date < start_date)
            mode_lbl = LEDGER_MODE_LABELS.get(tx_mode, tx_mode.title())
            tx_locked = bool(active_lock_date and tx_date <= active_lock_date)

            # 2A. Account 5100 — Paystack Gateway Fee
            if gateway_fee > Decimal('0.00'):
                _post_tb(tx_date, '5100', cash_acct, gateway_fee)
                if is_prior:
                    prior_cash_out += gateway_fee
                elif in_period:
                    e_key = f"psfee_{tx.id}"
                    is_rec, rec_by, rec_at = _recon_meta(e_key)
                    period_entries.append({
                        'entry_key': e_key,
                        'date_obj': tx_date,
                        'date_iso': tx_date.isoformat(),
                        'date_display': tx_date.strftime('%d %b %Y'),
                        'sort_rank': 2,
                        'sort_id': tx.id * 2,
                        'reference': tx.reference,
                        'reference_url': f"{dashboard_url_base}?q={quote(inv_no)}",
                        'counterparty': 'Paystack Gateway Fee',
                        'counterparty_code': '5100',
                        'counterparty_url': '',
                        'description': f"Paystack processing fee for Inv #{inv_no}",
                        'type': 'FEE',
                        'type_label': 'Paystack Gateway Fee',
                        'debit_account': '5100',
                        'credit_account': cash_acct,
                        'account_summary': f"Dr 5100 Gateway / Cr {cash_acct}",
                        'mode': tx_mode,
                        'mode_label': mode_lbl,
                        'debit': gateway_fee,
                        'credit': Decimal('0.00'),
                        'amount': gateway_fee,
                        'ar_delta': Decimal('0.00'),
                        'cash_delta': -gateway_fee,
                        'is_cash_event': True,
                        'reconciled': is_rec,
                        'reconciled_by': rec_by,
                        'reconciled_at': rec_at,
                        'is_locked': tx_locked,
                        'can_reverse': False,
                        'expense_id': None,
                    })

            # 2B. Account 5110 — NanaBill Platform Fee
            if platform_fee > Decimal('0.00'):
                _post_tb(tx_date, '5110', cash_acct, platform_fee)
                if is_prior:
                    prior_cash_out += platform_fee
                elif in_period:
                    e_key = f"plfee_{tx.id}"
                    is_rec, rec_by, rec_at = _recon_meta(e_key)
                    period_entries.append({
                        'entry_key': e_key,
                        'date_obj': tx_date,
                        'date_iso': tx_date.isoformat(),
                        'date_display': tx_date.strftime('%d %b %Y'),
                        'sort_rank': 2,
                        'sort_id': (tx.id * 2) + 1,
                        'reference': tx.reference,
                        'reference_url': f"{dashboard_url_base}?q={quote(inv_no)}",
                        'counterparty': 'Legacy Platform Fee',
                        'counterparty_code': '5110',
                        'counterparty_url': '',
                        'description': f"Historical platform fee for Inv #{inv_no}",
                        'type': 'FEE',
                        'type_label': 'Legacy Platform Fee',
                        'debit_account': '5110',
                        'credit_account': cash_acct,
                        'account_summary': f"Dr 5110 Platform / Cr {cash_acct}",
                        'mode': tx_mode,
                        'mode_label': mode_lbl,
                        'debit': platform_fee,
                        'credit': Decimal('0.00'),
                        'amount': platform_fee,
                        'ar_delta': Decimal('0.00'),
                        'cash_delta': -platform_fee,
                        'is_cash_event': True,
                        'reconciled': is_rec,
                        'reconciled_by': rec_by,
                        'reconciled_at': rec_at,
                        'is_locked': tx_locked,
                        'can_reverse': False,
                        'expense_id': None,
                    })

    # 3. Operating Expenses, Director's Loan / Owner Equity (2300) & Formal Reversals
    for exp in expenses_list:
        exp_amt = Decimal(exp.amount or 0)
        exp_date = exp.date
        exp_mode = exp.payment_method or 'momo'
        cash_acct = _mode_to_cash_account(exp_mode)
        acct_code = exp.account_code if exp.account_code in LEDGER_CHART_OF_ACCOUNTS else '5200'
        is_director_loan = (acct_code == '2300')
        is_inflow_dir = (getattr(exp, 'flow_direction', 'OUTFLOW') == 'INFLOW')

        if exp.is_reversal:
            # Reversing a Director's Loan INFLOW reverses cash back out; reversing an OUTFLOW brings cash back in
            rev_is_cash_out = is_inflow_dir
            if rev_is_cash_out:
                _post_tb(exp_date, acct_code, cash_acct, exp_amt)
            else:
                _post_tb(exp_date, cash_acct, acct_code, exp_amt)

            if start_date and exp_date < start_date:
                if rev_is_cash_out:
                    prior_cash_out += exp_amt
                else:
                    prior_cash_in += exp_amt
            elif (start_date is None or exp_date >= start_date) and (end_date is None or exp_date <= end_date):
                e_key = f"exp_{exp.id}"
                is_rec, rec_by, rec_at = _recon_meta(e_key)
                period_entries.append({
                    'entry_key': e_key,
                    'date_obj': exp_date,
                    'date_iso': exp_date.isoformat(),
                    'date_display': exp_date.strftime('%d %b %Y'),
                    'sort_rank': 4,
                    'sort_id': exp.id,
                    'reference': exp.reference,
                    'reference_url': '',
                    'counterparty': exp.vendor_name,
                    'counterparty_code': acct_code,
                    'counterparty_url': '',
                    'description': f"{exp.description}" + (f" — Reason: {exp.reversal_reason}" if exp.reversal_reason else ""),
                    'type': 'REVERSAL',
                    'type_label': 'Reversal • Contra',
                    'debit_account': acct_code if rev_is_cash_out else cash_acct,
                    'credit_account': cash_acct if rev_is_cash_out else acct_code,
                    'account_summary': f"Dr {acct_code} / Cr {cash_acct}" if rev_is_cash_out else f"Dr {cash_acct} / Cr {acct_code}",
                    'mode': exp_mode,
                    'mode_label': LEDGER_MODE_LABELS.get(exp_mode, exp_mode.title()),
                    'debit': exp_amt if rev_is_cash_out else Decimal('0.00'),
                    'credit': Decimal('0.00') if rev_is_cash_out else exp_amt,
                    'amount': exp_amt,
                    'ar_delta': Decimal('0.00'),
                    'cash_delta': (-exp_amt) if rev_is_cash_out else exp_amt,
                    'is_cash_event': True,
                    'is_director_loan': is_director_loan,
                    'reconciled': is_rec,
                    'reconciled_by': rec_by,
                    'reconciled_at': rec_at,
                    'is_locked': bool(active_lock_date and exp_date <= active_lock_date),
                    'can_reverse': False,
                    'expense_id': exp.id,
                })
        elif is_director_loan and is_inflow_dir:
            # Director's Loan / Owner Capital Injection: Dr Cash (1010/1020/1030) / Cr 2300
            _post_tb(exp_date, cash_acct, '2300', exp_amt)
            if start_date and exp_date < start_date:
                prior_cash_in += exp_amt
            elif (start_date is None or exp_date >= start_date) and (end_date is None or exp_date <= end_date):
                e_key = f"exp_{exp.id}"
                is_rec, rec_by, rec_at = _recon_meta(e_key)
                already_rev = exp.id in reversed_expense_ids
                entry_locked = bool(active_lock_date and exp_date <= active_lock_date)
                receipt_url = ''
                if exp.receipt_file:
                    try:
                        receipt_url = exp.receipt_file.url
                    except Exception:
                        receipt_url = ''
                period_entries.append({
                    'entry_key': e_key,
                    'date_obj': exp_date,
                    'date_iso': exp_date.isoformat(),
                    'date_display': exp_date.strftime('%d %b %Y'),
                    'sort_rank': 1,
                    'sort_id': exp.id,
                    'reference': exp.reference,
                    'reference_url': receipt_url,
                    'counterparty': exp.vendor_name,
                    'counterparty_code': '2300',
                    'counterparty_url': '',
                    'description': exp.description + (f" (Ref: {exp.external_reference})" if exp.external_reference else "") + (" [REVERSED]" if already_rev else ""),
                    'type': 'DIRECTOR_IN',
                    'type_label': "Director's Loan • Capital In",
                    'debit_account': cash_acct,
                    'credit_account': '2300',
                    'account_summary': f"Dr {cash_acct} / Cr 2300 Equity",
                    'mode': exp_mode,
                    'mode_label': LEDGER_MODE_LABELS.get(exp_mode, exp_mode.title()),
                    'debit': Decimal('0.00'),
                    'credit': exp_amt,
                    'amount': exp_amt,
                    'ar_delta': Decimal('0.00'),
                    'cash_delta': exp_amt,
                    'is_cash_event': True,
                    'is_director_loan': True,
                    'reconciled': is_rec,
                    'reconciled_by': rec_by,
                    'reconciled_at': rec_at,
                    'is_locked': entry_locked,
                    'can_reverse': bool(not entry_locked and not already_rev),
                    'expense_id': exp.id,
                })
        else:
            # Standard Operating Expense (5200-5290) OR Owner Drawings / Loan Repayment (2300 Outflow)
            _post_tb(exp_date, acct_code, cash_acct, exp_amt)
            if start_date and exp_date < start_date:
                prior_cash_out += exp_amt
            elif (start_date is None or exp_date >= start_date) and (end_date is None or exp_date <= end_date):
                e_key = f"exp_{exp.id}"
                is_rec, rec_by, rec_at = _recon_meta(e_key)
                already_rev = exp.id in reversed_expense_ids
                entry_locked = bool(active_lock_date and exp_date <= active_lock_date)
                receipt_url = ''
                if exp.receipt_file:
                    try:
                        receipt_url = exp.receipt_file.url
                    except Exception:
                        receipt_url = ''
                period_entries.append({
                    'entry_key': e_key,
                    'date_obj': exp_date,
                    'date_iso': exp_date.isoformat(),
                    'date_display': exp_date.strftime('%d %b %Y'),
                    'sort_rank': 3,
                    'sort_id': exp.id,
                    'reference': exp.reference,
                    'reference_url': receipt_url,
                    'counterparty': exp.vendor_name,
                    'counterparty_code': acct_code,
                    'counterparty_url': '',
                    'description': exp.description + (f" (Ref: {exp.external_reference})" if exp.external_reference else "") + (" [REVERSED]" if already_rev else ""),
                    'type': 'EXPENSE',
                    'type_label': "Owner Drawing • 2300" if is_director_loan else 'Expense • Outflow',
                    'debit_account': acct_code,
                    'credit_account': cash_acct,
                    'account_summary': f"Dr {acct_code} / Cr {cash_acct}",
                    'mode': exp_mode,
                    'mode_label': LEDGER_MODE_LABELS.get(exp_mode, exp_mode.title()),
                    'debit': exp_amt,
                    'credit': Decimal('0.00'),
                    'amount': exp_amt,
                    'ar_delta': Decimal('0.00'),
                    'cash_delta': -exp_amt,
                    'is_cash_event': True,
                    'is_director_loan': is_director_loan,
                    'reconciled': is_rec,
                    'reconciled_by': rec_by,
                    'reconciled_at': rec_at,
                    'is_locked': entry_locked,
                    'can_reverse': bool(not entry_locked and not already_rev),
                    'expense_id': exp.id,
                })

    # Chronological Double-Entry Running Balances (Both AR & Cashbook)
    opening_balance = prior_ar_debits - prior_ar_credits
    opening_cash = prior_cash_in - prior_cash_out
    period_entries.sort(key=lambda e: (e['date_obj'], e['sort_rank'], e['sort_id']))

    running_ar = opening_balance
    running_cash = opening_cash
    period_debits = Decimal('0.00')
    period_credits = Decimal('0.00')
    period_expenses = Decimal('0.00')
    period_fees = Decimal('0.00')
    cash_inflows = Decimal('0.00')
    cash_outflows = Decimal('0.00')
    invoice_entry_count = 0
    payment_entry_count = 0
    cashbook_count = 0
    reconciled_cash_count = 0

    for entry in period_entries:
        is_dir_2300 = bool(entry.get('is_director_loan'))
        if entry['type'] == 'INVOICE':
            period_debits += entry['amount']
            invoice_entry_count += 1
        elif entry['type'] == 'PAYMENT':
            period_credits += entry['amount']
            cash_inflows += entry['amount']
            payment_entry_count += 1
        elif entry['type'] == 'DIRECTOR_IN':
            cash_inflows += entry['amount']
        elif entry['type'] == 'EXPENSE':
            if not is_dir_2300:
                period_expenses += entry['amount']
            cash_outflows += entry['amount']
        elif entry['type'] == 'FEE':
            period_fees += entry['amount']
            cash_outflows += entry['amount']
        elif entry['type'] == 'REVERSAL':
            if entry['cash_delta'] < Decimal('0.00'):
                cash_outflows += abs(entry['cash_delta'])
            else:
                if not is_dir_2300:
                    period_expenses -= entry['amount']
                cash_outflows -= entry['amount']

        if entry['is_cash_event']:
            cashbook_count += 1
            if entry['reconciled']:
                reconciled_cash_count += 1

        running_ar += entry['ar_delta']
        running_cash += entry['cash_delta']
        entry['running_ar_balance'] = running_ar
        entry['running_cash_balance'] = running_cash

    closing_balance = opening_balance + period_debits - period_credits
    closing_cash = opening_cash + cash_inflows - cash_outflows
    net_operating_surplus = cash_inflows - cash_outflows

    # Build Balanced Trial Balance
    tb_rows = []
    tot_per_dr = Decimal('0.00')
    tot_per_cr = Decimal('0.00')
    tot_end_dr = Decimal('0.00')
    tot_end_cr = Decimal('0.00')

    for code in sorted(LEDGER_CHART_OF_ACCOUNTS.keys()):
        acct_name, acct_class, _ = LEDGER_CHART_OF_ACCOUNTS[code]
        p_dr = tb_period_dr[code]
        p_cr = tb_period_cr[code]
        c_dr = tb_cum_dr[code]
        c_cr = tb_cum_cr[code]
        if p_dr == 0 and p_cr == 0 and c_dr == 0 and c_cr == 0:
            continue
        net = c_dr - c_cr
        end_dr = net if net > Decimal('0.00') else Decimal('0.00')
        end_cr = (-net) if net < Decimal('0.00') else Decimal('0.00')
        tot_per_dr += p_dr
        tot_per_cr += p_cr
        tot_end_dr += end_dr
        tot_end_cr += end_cr
        tb_rows.append({
            'code': code,
            'name': acct_name,
            'account_class': acct_class,
            'period_dr': float(p_dr),
            'period_cr': float(p_cr),
            'ending_dr': float(end_dr),
            'ending_cr': float(end_cr),
        })

    tb_variance = abs(tot_end_dr - tot_end_cr)
    trial_balance = {
        'rows': tb_rows,
        'total_period_dr': float(tot_per_dr),
        'total_period_cr': float(tot_per_cr),
        'total_ending_dr': float(tot_end_dr),
        'total_ending_cr': float(tot_end_cr),
        'variance': float(tb_variance),
        'is_balanced': tb_variance <= Decimal('0.01'),
    }

    # Filter entries by active tab & UI filters
    filtered_entries = period_entries
    if selected_tab == 'cashbook':
        filtered_entries = [e for e in filtered_entries if e['is_cash_event']]
    if entry_type in ('INVOICE', 'PAYMENT', 'EXPENSE', 'FEE', 'REVERSAL'):
        filtered_entries = [e for e in filtered_entries if e['type'] == entry_type]
    if selected_mode != 'all':
        filtered_entries = [e for e in filtered_entries if e['mode'] == selected_mode]
    if selected_recon == 'reconciled':
        filtered_entries = [e for e in filtered_entries if e['reconciled']]
    elif selected_recon == 'pending':
        filtered_entries = [e for e in filtered_entries if not e['reconciled']]
    if search_q:
        q_low = search_q.lower()
        filtered_entries = [
            e for e in filtered_entries
            if q_low in str(e.get('reference') or '').lower()
            or q_low in str(e.get('counterparty') or '').lower()
            or q_low in str(e.get('counterparty_code') or '').lower()
            or q_low in str(e.get('description') or '').lower()
            or q_low in str(e.get('account_summary') or '').lower()
            or q_low in str(e.get('mode_label') or '').lower()
            or q_low in str(e.get('type_label') or '').lower()
            or q_low in str(e.get('date_display') or '').lower()
            or q_low in str(e.get('date_iso') or '').lower()
            or q_low in f"{e.get('amount', 0):,.2f}".lower()
            or q_low in f"{e.get('amount', 0):.2f}".lower()
        ]

    if not for_export and sort_dir == 'desc':
        display_entries = list(reversed(filtered_entries))
    else:
        display_entries = list(filtered_entries)

    if selected_period == 'custom':
        if start_date and end_date:
            period_display = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')}"
        elif start_date:
            period_display = f"From {start_date.strftime('%d %b %Y')}"
        elif end_date:
            period_display = f"Up to {end_date.strftime('%d %b %Y')}"
        else:
            period_display = 'All Time'
    else:
        period_display = LEDGER_PERIOD_LABELS.get(selected_period, 'This Month')

    opening_note = (
        f"Brought forward prior to {start_date.strftime('%d %b %Y')}"
        if start_date
        else "Start of ledger history (All Time)"
    )

    yoy_chart_data = {
        'current_year_label': str(current_year),
        'prev_year_label': str(prev_year),
        'current_year': [float(yoy_current[m]) for m in range(1, 13)],
        'prev_year': [float(yoy_prev[m]) for m in range(1, 13)],
        'labels': ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'],
    }

    def _serialize_entry(e):
        bal_val = e['running_cash_balance'] if selected_tab == 'cashbook' else e['running_ar_balance']
        return {
            'entry_key': e['entry_key'],
            'date_iso': e['date_iso'],
            'date_display': e['date_display'],
            'reference': e['reference'],
            'reference_url': e['reference_url'],
            'counterparty': e['counterparty'],
            'counterparty_code': e['counterparty_code'],
            'counterparty_url': e['counterparty_url'],
            'description': e['description'],
            'type': e['type'],
            'type_label': e['type_label'],
            'account_summary': e['account_summary'],
            'mode': e['mode'],
            'mode_label': e['mode_label'],
            'debit': float(e['debit']),
            'credit': float(e['credit']),
            'amount': float(e['amount']),
            'running_balance': float(bal_val),
            'reconciled': e['reconciled'],
            'reconciled_by': e['reconciled_by'],
            'reconciled_at': e['reconciled_at'],
            'is_locked': e['is_locked'],
            'can_reverse': e['can_reverse'],
            'expense_id': e['expense_id'],
        }

    paginator = Paginator(display_entries, 20)
    page_obj = paginator.get_page(page_num)

    is_filtered_subset = bool(entry_type != 'ALL' or selected_mode != 'all' or selected_recon != 'all' or search_q)
    summary_payload = {
        'ledger_enabled': ledger_enabled,
        'tab': selected_tab,
        'currency': selected_currency,
        'period': selected_period,
        'period_label': period_display,
        'start_date': start_date.isoformat() if start_date else '',
        'end_date': end_date.isoformat() if end_date else '',
        'entry_type': entry_type.lower(),
        'mode': selected_mode,
        'recon': selected_recon,
        'sort': sort_dir,
        'q': search_q,
        'client_id': str(selected_client_id) if selected_client_id else '',
        'client_name': selected_client_name,
        'is_superuser': bool(is_workspace_owner(request.user)),
        'branch_name': active_branch.name if active_branch else 'All Branches',
        'branch_code': active_branch.code if active_branch else 'ALL',
        'is_branch_scoped': bool(active_branch is not None),
        'active_lock_date': active_lock_date.isoformat() if active_lock_date else '',
        'active_lock_display': active_lock_date.strftime('%d %b %Y') if active_lock_date else '',
        'opening_balance': float(opening_balance),
        'opening_note': opening_note,
        'period_debits': float(period_debits),
        'period_credits': float(period_credits),
        'closing_balance': float(closing_balance),
        'opening_cash': float(opening_cash),
        'cash_inflows': float(cash_inflows),
        'cash_outflows': float(cash_outflows),
        'closing_cash': float(closing_cash),
        'period_expenses': float(period_expenses),
        'period_fees': float(period_fees),
        'net_operating_surplus': float(net_operating_surplus),
        'invoice_count': invoice_entry_count,
        'payment_count': payment_entry_count,
        'cashbook_count': cashbook_count,
        'reconciled_cash_count': reconciled_cash_count,
        'total_entries': len(period_entries),
        'filtered_count': len(display_entries),
        'is_filtered_subset': is_filtered_subset,
        'currency_has_data': currency_has_data,
        'yoy_chart': yoy_chart_data,
        'trial_balance': trial_balance,
        'pagination': {
            'page': page_obj.number,
            'num_pages': paginator.num_pages,
            'has_previous': page_obj.has_previous(),
            'has_next': page_obj.has_next(),
            'start_index': page_obj.start_index() if paginator.count else 0,
            'end_index': page_obj.end_index() if paginator.count else 0,
            'total_count': paginator.count,
        },
        'entries': [_serialize_entry(e) for e in page_obj.object_list],
    }

    return {
        'config': config,
        'payload': summary_payload,
        'all_entries': display_entries,
        'opening_balance': opening_balance,
        'period_debits': period_debits,
        'period_credits': period_credits,
        'closing_balance': closing_balance,
        'opening_cash': opening_cash,
        'cash_inflows': cash_inflows,
        'cash_outflows': cash_outflows,
        'closing_cash': closing_cash,
        'period_expenses': period_expenses,
        'period_fees': period_fees,
        'net_operating_surplus': net_operating_surplus,
        'trial_balance': trial_balance,
        'active_lock_date': active_lock_date,
        'start_date': start_date,
        'end_date': end_date,
        'selected_currency': selected_currency,
        'selected_period': selected_period,
        'period_display': period_display,
        'opening_note': opening_note,
        'selected_client_name': selected_client_name,
        'active_branch': active_branch,
        'workspace': workspace,
    }


@login_required
def ledger_list(request):
    if not can_view_ledger(request.user):
        messages.error(request, "Access restricted: The General Ledger has been blocked for your login by the Workspace Owner.")
        return redirect('dashboard')
    built = _build_general_ledger_data(request, for_export=False)
    clients = list(
        scope_queryset_for_tenant(Student.objects.all(), built.get('workspace'), built.get('active_branch'))
        .order_by(Lower('full_name'), 'id')
        .values('id', 'full_name', 'index_number')
    )

    return render(request, 'invoices/ledger_list.html', {
        'ledger_payload': built['payload'],
        'clients': clients,
        'all_currencies': list(LEDGER_ALLOWED_CURRENCIES),
        'all_periods': list(LEDGER_ALLOWED_PERIODS),
        'expense_accounts': list(LedgerExpense.ACCOUNT_CHOICES),
        'today_iso': timezone.localdate().isoformat(),
        'config': built['config'],
    })


@login_required
def ledger_data_api(request):
    if not can_view_ledger(request.user):
        return JsonResponse({'ok': False, 'message': 'General Ledger access is restricted for your account.'}, status=403)
    built = _build_general_ledger_data(request, for_export=False)
    return JsonResponse(built['payload'])


@login_required
@require_POST
def create_ledger_expense(request):
    """
    Posts a validated, immutable operating expense (Dr 52xx / Cr 1010-1030).
    Enforces closed-period lock and strict receipt file validation (magic bytes + 5 MB cap).
    """
    if not can_view_ledger(request.user):
        return JsonResponse({'ok': False, 'message': 'General Ledger access is restricted for your account.'}, status=403)
    raw_date = _parse_iso_date_safe(request.POST.get('date')) or timezone.localdate()
    raw_curr = (request.POST.get('currency') or 'GHS').strip().upper()
    currency = raw_curr if raw_curr in LEDGER_ALLOWED_CURRENCIES else 'GHS'

    valid_accounts = {k for k, _ in LedgerExpense.ACCOUNT_CHOICES}
    account_code = (request.POST.get('account_code') or '5200').strip()
    if account_code not in valid_accounts:
        account_code = '5200'

    raw_method = (request.POST.get('payment_method') or 'momo').strip().lower()
    payment_method = raw_method if raw_method in ('momo', 'bank', 'card', 'cash') else 'momo'

    vendor_name = _clean_inquiry_text(request.POST.get('vendor_name'), max_len=160)
    description = _clean_inquiry_text(request.POST.get('description'), max_len=255)
    external_ref = _clean_inquiry_text(request.POST.get('external_reference'), max_len=120)

    if len(vendor_name) < 2:
        return JsonResponse({'ok': False, 'message': 'Please enter a valid vendor or payee name.'}, status=400)
    if len(description) < 2:
        return JsonResponse({'ok': False, 'message': 'Please enter a short description for this expense.'}, status=400)

    try:
        amount_val = Decimal(str(request.POST.get('amount') or '0').replace(',', '').strip())
    except Exception:
        amount_val = Decimal('0.00')

    if amount_val <= Decimal('0.00') or amount_val > Decimal('999999999.99'):
        return JsonResponse({'ok': False, 'message': 'Expense amount must be greater than 0.00.'}, status=400)

    receipt_upload = request.FILES.get('receipt_file')
    if receipt_upload:
        if receipt_upload.size > 5 * 1024 * 1024:
            return JsonResponse({'ok': False, 'message': 'Supporting receipt exceeds the 5 MB limit.'}, status=400)
        ext = os.path.splitext(receipt_upload.name or '')[1].lower()
        if ext not in ('.pdf', '.png', '.jpg', '.jpeg', '.webp'):
            return JsonResponse({'ok': False, 'message': 'Only PDF, PNG, JPG, or WEBP receipts are permitted.'}, status=400)
        head = receipt_upload.read(16)
        receipt_upload.seek(0)
        valid_sig = (
            head.startswith(b'%PDF')
            or head.startswith(b'\x89PNG\r\n\x1a\n')
            or head.startswith(b'\xff\xd8\xff')
            or (head.startswith(b'RIFF') and b'WEBP' in head)
        )
        if not valid_sig:
            return JsonResponse({'ok': False, 'message': 'Uploaded receipt file signature does not match a valid PDF or image.'}, status=400)

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned to this account.'}, status=403)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    raw_flow = (request.POST.get('flow_direction') or 'OUTFLOW').strip().upper()
    flow_direction = 'INFLOW' if (account_code == '2300' and raw_flow == 'INFLOW') else 'OUTFLOW'

    try:
        expense = LedgerExpense.objects.create(
            workspace=workspace,
            branch=active_branch,
            date=raw_date,
            currency=currency,
            account_code=account_code,
            flow_direction=flow_direction,
            vendor_name=vendor_name,
            description=description,
            amount=amount_val,
            payment_method=payment_method,
            external_reference=external_ref,
            receipt_file=receipt_upload,
            created_by=request.user,
        )
    except ValidationError as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        return JsonResponse({'ok': False, 'message': msg}, status=400)

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Posted Expense {expense.reference} ({currency} {amount_val:,.2f} — {account_code} • {vendor_name})"[:255],
    )
    return JsonResponse({
        'ok': True,
        'reference': expense.reference,
        'message': f"Expense {expense.reference} posted cleanly to the General Ledger.",
    })


@login_required
@require_POST
def reverse_ledger_expense(request, expense_id):
    """
    Owner/Superuser-only audit-safe contra reversal for a posted expense.
    Strictly isolated to the caller's Business Vault & active Branch.
    """
    from django.db import transaction

    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse({'ok': False, 'message': 'Owner / Superuser clearance is required to post a reversal entry.'}, status=403)

    reason = _clean_inquiry_text(request.POST.get('reason'), max_len=255)
    if len(reason) < 3:
        return JsonResponse({'ok': False, 'message': 'Please provide a clear audit reason for reversing this entry.'}, status=400)

    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    with transaction.atomic():
        orig = get_object_or_404(
            LedgerExpense.objects.select_for_update().filter(workspace=workspace),
            pk=expense_id,
        )
        if active_branch is not None and orig.branch_id != active_branch.id:
            return JsonResponse({'ok': False, 'message': 'This expense belongs to a different Branch Account.'}, status=403)
        if orig.is_reversal:
            return JsonResponse({'ok': False, 'message': 'A reversal entry cannot be reversed again.'}, status=400)
        if LedgerExpense.objects.filter(reversed_expense=orig).exists():
            return JsonResponse({'ok': False, 'message': f'Expense {orig.reference} has already been reversed.'}, status=400)

        try:
            AccountingPeriodLock.assert_date_unlocked(
                orig.date,
                action_label=f"reverse {orig.reference}",
                workspace=workspace,
            )
            rev_date = timezone.localdate()
            rev = LedgerExpense.objects.create(
                workspace=workspace,
                branch=orig.branch,
                date=rev_date,
                currency=orig.currency,
                account_code=orig.account_code,
                vendor_name=orig.vendor_name,
                description=f"Reversal of {orig.reference} — {orig.description}"[:255],
                amount=orig.amount,
                payment_method=orig.payment_method,
                external_reference=orig.reference,
                is_reversal=True,
                reversed_expense=orig,
                reversal_reason=reason,
                created_by=request.user,
            )
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            return JsonResponse({'ok': False, 'message': msg}, status=400)

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Reversed Expense {orig.reference} via {rev.reference} ({orig.currency} {orig.amount:,.2f}) — {reason}"[:255],
    )
    return JsonResponse({
        'ok': True,
        'reference': rev.reference,
        'message': f"Formal reversal {rev.reference} posted against {orig.reference}.",
    })


@login_required
@require_POST
def toggle_ledger_reconciliation(request):
    """
    Marks or unmarks a ledger posting as Bank/MoMo Reconciled strictly inside the
    caller's Business Vault & active Branch.
    """
    if not can_view_ledger(request.user):
        return JsonResponse({'ok': False, 'message': 'General Ledger access is restricted for your account.'}, status=403)
    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned to this account.'}, status=403)

    entry_key = re.sub(r'[^a-zA-Z0-9_-]+', '', (request.POST.get('entry_key') or '').strip())[:100]
    raw_curr = (request.POST.get('currency') or 'GHS').strip().upper()
    currency = raw_curr if raw_curr in LEDGER_ALLOWED_CURRENCIES else 'GHS'
    entry_date = _parse_iso_date_safe(request.POST.get('entry_date'))

    if not entry_key or not re.match(r'^(?:inv_\d+|pay_\d+_\d+|exp_\d+|psfee_\d+|plfee_\d+)$', entry_key):
        return JsonResponse({'ok': False, 'message': 'Invalid ledger entry key.'}, status=400)

    # Anti-IDOR: Verify the entry belongs strictly to THIS Business Vault & active Branch
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    parts = entry_key.split('_')
    kind, obj_id = parts[0], int(parts[1])
    owns_entry = False
    if kind == 'inv':
        owns_entry = scope_queryset_for_tenant(Invoice.objects.filter(pk=obj_id), workspace, active_branch).exists()
    elif kind == 'pay':
        owns_entry = scope_queryset_for_tenant(
            Payment.objects.filter(pk=obj_id),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ).exists()
    elif kind == 'exp':
        owns_entry = scope_queryset_for_tenant(LedgerExpense.objects.filter(pk=obj_id), workspace, active_branch).exists()
    elif kind in ('psfee', 'plfee'):
        owns_entry = scope_queryset_for_tenant(
            PaystackTransaction.objects.filter(pk=obj_id),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ).exists()
    if not owns_entry:
        return JsonResponse({'ok': False, 'message': 'Access denied: entry does not belong to your workspace.'}, status=403)

    try:
        AccountingPeriodLock.assert_date_unlocked(
            entry_date,
            action_label="change reconciliation inside a closed period",
            workspace=workspace,
        )
    except ValidationError as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        return JsonResponse({'ok': False, 'message': msg}, status=400)

    rec, created = LedgerReconciliation.objects.get_or_create(
        entry_key=entry_key,
        defaults={
            'workspace': workspace,
            'currency': currency,
            'entry_date': entry_date,
            'reconciled': True,
            'reconciled_by': request.user,
        },
    )
    if not created:
        rec.workspace = workspace
        rec.reconciled = not rec.reconciled
        rec.reconciled_by = request.user
        rec.entry_date = entry_date or rec.entry_date
        rec.save()

    state_word = 'Reconciled' if rec.reconciled else 'Unreconciled'
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Marked ledger entry {entry_key} ({currency}) as {state_word}",
    )
    return JsonResponse({
        'ok': True,
        'entry_key': entry_key,
        'reconciled': rec.reconciled,
        'by': request.user.username,
        'at': timezone.localtime(rec.reconciled_at).strftime('%d %b %Y, %I:%M %p'),
    })


@login_required
@require_POST
def manage_period_lock(request):
    """
    Workspace Owner / Superuser-only Month-End Period Close Lock controller
    scoped strictly to THIS Business Vault.
    """
    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse({'ok': False, 'message': 'Owner / Superuser clearance is required to lock or unlock accounting periods.'}, status=403)

    action = (request.POST.get('action') or 'lock').strip().lower()
    if action == 'unlock':
        active_locks = AccountingPeriodLock.objects.filter(workspace=workspace, is_active=True)
        if not active_locks.exists():
            return JsonResponse({'ok': True, 'message': 'Books are already open.', 'active_lock_date': ''})
        active_locks.update(is_active=False, unlocked_by=request.user, unlocked_at=timezone.now())
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='AUTH',
            action="Unlocked Accounting Period Close Lock in General Ledger",
        )
        return JsonResponse({'ok': True, 'message': 'Accounting period lock lifted. Books are now open.', 'active_lock_date': ''})

    lock_date = _parse_iso_date_safe(request.POST.get('lock_through_date'))
    reason = _clean_inquiry_text(request.POST.get('reason'), max_len=255, fallback='Month-End Close')
    if not lock_date:
        return JsonResponse({'ok': False, 'message': 'Please select a valid closing date.'}, status=400)
    if lock_date > timezone.localdate():
        return JsonResponse({'ok': False, 'message': 'Closing date cannot be in the future.'}, status=400)

    AccountingPeriodLock.objects.filter(workspace=workspace, is_active=True).update(
        is_active=False,
        unlocked_by=request.user,
        unlocked_at=timezone.now(),
    )
    lock_obj = AccountingPeriodLock.objects.create(
        workspace=workspace,
        lock_through_date=lock_date,
        reason=reason,
        is_active=True,
        locked_by=request.user,
    )
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='AUTH',
        action=f"Closed & Locked Accounting Period through {lock_date.strftime('%d %b %Y')} ({reason})"[:255],
    )
    return JsonResponse({
        'ok': True,
        'active_lock_date': lock_obj.lock_through_date.isoformat(),
        'message': f"Accounting books locked through {lock_date.strftime('%d %b %Y')}.",
    })


@login_required
def export_ledger_pdf(request):
    if not can_view_ledger(request.user):
        return HttpResponse('Access restricted: General Ledger is blocked for your login.', status=403)
    try:
        built = _build_general_ledger_data(request, for_export=True)
        config = built['config']
        if config and not getattr(config, 'auto_generate_ledger', True):
            return HttpResponse('General Ledger is currently disabled in Settings.', status=403)

        logo_path, watermark_path = get_brand_assets(config)
        selected_currency = built['selected_currency']
        period_slug = re.sub(r'[^A-Za-z0-9]+', '_', built['period_display']).strip('_') or 'Statement'

        context = {
            'config': config,
            'logo_path': logo_path,
            'watermark_path': watermark_path,
            'generated_at': timezone.now(),
            'user': request.user,
            'selected_currency': selected_currency,
            'period_display': built['period_display'],
            'start_date': built['start_date'],
            'end_date': built['end_date'],
            'opening_note': built['opening_note'],
            'selected_client_name': built['selected_client_name'],
            'active_lock_date': built['active_lock_date'],
            'opening_balance': built['opening_balance'],
            'period_debits': built['period_debits'],
            'period_credits': built['period_credits'],
            'closing_balance': built['closing_balance'],
            'opening_cash': built['opening_cash'],
            'cash_inflows': built['cash_inflows'],
            'cash_outflows': built['cash_outflows'],
            'closing_cash': built['closing_cash'],
            'period_expenses': built['period_expenses'],
            'period_fees': built['period_fees'],
            'net_operating_surplus': built['net_operating_surplus'],
            'trial_balance': built['trial_balance'],
            'entries': built['all_entries'],
            'entry_count': len(built['all_entries']),
            **get_brand_theme(config),
        }

        branch_obj = built.get('active_branch')
        branch_slug = f"{branch_obj.code}_" if branch_obj else ""
        context['active_branch'] = branch_obj
        filename = f"General_Ledger_{branch_slug}{selected_currency}_{period_slug}_{timezone.localdate()}.pdf"
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['X-Content-Type-Options'] = 'nosniff'

        template = get_template('invoices/ledger_pdf_template.html')
        html = template.render(context)
        pisa_status = pisa.CreatePDF(html, dest=response, link_callback=link_callback)

        if pisa_status.err:
            print(f"LEDGER PDF PISA ERROR: {pisa_status.err}")
            return HttpResponse('Unable to render General Ledger PDF right now.', status=500, content_type='text/plain')
        return response
    except Exception as exc:
        print(f"LEDGER PDF EXPORT ERROR: {exc}")
        return HttpResponse('Unable to generate General Ledger PDF right now. Please try again.', status=500, content_type='text/plain')


@login_required
def export_ledger_csv(request):
    if not can_view_ledger(request.user):
        return HttpResponse('Access restricted: General Ledger is blocked for your login.', status=403)

    built = _build_general_ledger_data(request, for_export=True)
    config = built['config']
    if config and not getattr(config, 'auto_generate_ledger', True):
        return HttpResponse('General Ledger is currently disabled in Settings.', status=403)

    curr = built['selected_currency']
    period_slug = re.sub(r'[^A-Za-z0-9]+', '_', built['period_display']).strip('_') or 'Statement'
    branch_obj = built.get('active_branch')
    branch_slug = f"{branch_obj.code}_" if branch_obj else ""
    filename = f"General_Ledger_{branch_slug}{curr}_{period_slug}_{timezone.localdate()}.csv"

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response.write('\ufeff')

    writer = csv.writer(response)
    writer.writerow([
        'Date',
        'Reference',
        'Counterparty / Account',
        'Account Code',
        'Double-Entry Legs',
        'Description',
        'Entry Type',
        'Payment Mode',
        f'Debit ({curr})',
        f'Credit ({curr})',
        f'Cash Impact ({curr})',
        f'AR Running Balance ({curr})',
        'Reconciliation Status',
    ])

    writer.writerow([
        built['start_date'].isoformat() if built['start_date'] else 'Beginning',
        'OPENING',
        _csv_safe_cell(built['selected_client_name'] or 'All Accounts'),
        '1200',
        'Balance Brought Forward',
        _csv_safe_cell(built['opening_note']),
        'Opening Balance',
        '—',
        '0.00',
        '0.00',
        f"{built['opening_cash']:.2f}",
        f"{built['opening_balance']:.2f}",
        'System',
    ])

    for e in built['all_entries']:
        writer.writerow([
            e['date_iso'],
            _csv_safe_cell(e['reference']),
            _csv_safe_cell(e['counterparty']),
            _csv_safe_cell(e['counterparty_code'] or e['debit_account']),
            _csv_safe_cell(e['account_summary']),
            _csv_safe_cell(e['description']),
            _csv_safe_cell(e['type_label']),
            _csv_safe_cell(e['mode_label']),
            f"{e['debit']:.2f}",
            f"{e['credit']:.2f}",
            f"{e['cash_delta']:.2f}",
            f"{e.get('running_ar_balance', Decimal('0.00')):.2f}",
            'Reconciled' if e['reconciled'] else 'Pending',
        ])

    writer.writerow([])
    writer.writerow(['TRIAL BALANCE SUMMARY', f'Period: {built["period_display"]}', f'Currency: {curr}'])
    writer.writerow(['Account Code', 'Account Name', 'Class', f'Period Debits ({curr})', f'Period Credits ({curr})', f'Ending Debit ({curr})', f'Ending Credit ({curr})'])
    for r in built['trial_balance']['rows']:
        writer.writerow([
            r['code'],
            _csv_safe_cell(r['name']),
            r['account_class'],
            f"{r['period_dr']:.2f}",
            f"{r['period_cr']:.2f}",
            f"{r['ending_dr']:.2f}",
            f"{r['ending_cr']:.2f}",
        ])
    writer.writerow([
        'TOTAL',
        'BALANCED' if built['trial_balance']['is_balanced'] else 'CHECK VARIANCE',
        '',
        f"{built['trial_balance']['total_period_dr']:.2f}",
        f"{built['trial_balance']['total_period_cr']:.2f}",
        f"{built['trial_balance']['total_ending_dr']:.2f}",
        f"{built['trial_balance']['total_ending_cr']:.2f}",
    ])

    return response


@login_required
@require_POST
def scan_ledger_expense_receipt(request):
    """
    Snap-to-Expense AI OCR Auto-Fill (RBAC-enforced, rate-limited, human-reviewed):
    Extracts Vendor Name, Date, Amount, Currency, Payment Method, Txn Reference,
    and Account Code (5200-5290) from an uploaded receipt photo or PDF without
    auto-posting, preserving strict human review before immutable ledger entry.
    """
    from django.core.cache import cache
    from .ai_reports_engine import _call_portal_multicloud_llm, _parse_and_sanitize_ai_attachment

    if not can_view_ledger(request.user):
        return JsonResponse({'ok': False, 'message': 'General Ledger access is restricted for your account.'}, status=403)

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned.'}, status=403)

    rate_key = f"nb_snap_expense_{request.user.id}"
    if cache.get(rate_key):
        return JsonResponse({'ok': False, 'message': 'Please wait a few seconds before scanning another receipt.'}, status=429)
    cache.set(rate_key, 1, timeout=4)

    uploaded = request.FILES.get('receipt_file')
    if not uploaded:
        return JsonResponse({'ok': False, 'message': 'Please choose a receipt image or PDF first.'}, status=400)

    ext = os.path.splitext(uploaded.name or '')[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp', '.pdf'):
        return JsonResponse({'ok': False, 'message': 'Snap-to-Expense supports JPG, PNG, WEBP, or PDF receipts.'}, status=400)

    attachment, err = _parse_and_sanitize_ai_attachment(uploaded)
    if err:
        return JsonResponse({'ok': False, 'message': err}, status=400)

    valid_codes = {code for code, _ in LedgerExpense.ACCOUNT_CHOICES if code != '2300'}
    sys_prompt = (
        "You are an accounting receipt OCR parser for a Ghanaian business ledger. "
        "Extract fields from the attached receipt image or PDF and reply ONLY with a single raw JSON object "
        "(no markdown fences, no commentary) containing exact keys:\n"
        '{"vendor_name":"","date":"YYYY-MM-DD","amount":"0.00","currency":"GHS","payment_method":"momo",'
        '"external_reference":"","account_code":"5200","description":""}\n'
        "Rules:\n"
        "- currency must be GHS, USD, EUR, or GBP (default GHS).\n"
        "- payment_method must be momo, bank, card, or cash.\n"
        "- account_code must be one of: 5200 (General), 5210 (Salaries), 5220 (Rent), 5230 (Utilities/Internet/Airtime), "
        "5240 (Supplies/Equipment), 5250 (Marketing), 5260 (Transport/Fuel), 5270 (Legal/Professional), 5280 (Taxes/Compliance), 5290 (Software/Subscriptions).\n"
        "- If any field is unclear, leave it empty or use today's date / 5200."
    )
    raw_reply = _call_portal_multicloud_llm(
        system_instruction=sys_prompt,
        context_prompt="[RECEIPT OCR EXTRACTION REQUEST]",
        context_ack="Ready to extract structured receipt JSON.",
        question="Extract vendor_name, date, amount, currency, payment_method, external_reference, account_code, and description from this receipt.",
        history=[],
        attachment=attachment,
    )

    extracted = {}
    if raw_reply:
        json_match = re.search(r'\{[\s\S]*\}', raw_reply)
        if json_match:
            try:
                parsed = json.loads(json_match.group(0))
                if isinstance(parsed, dict):
                    extracted = parsed
            except Exception:
                extracted = {}

    # Deterministic local regex fallback if OCR cloud is unavailable or returned partial text
    local_txt = (attachment.get('extracted_text') or '').strip()
    if not extracted and local_txt:
        amt_hits = re.findall(r'(?:GHS|GH₵|USD|EUR|GBP|\$|€|£)?\s*(\d[\d,]*\.\d{2})', local_txt)
        if amt_hits:
            try:
                nums = [Decimal(a.replace(',', '')) for a in amt_hits]
                extracted['amount'] = f"{max(nums):.2f}"
            except Exception:
                pass
        date_hit = re.search(r'(\d{4}-\d{2}-\d{2})', local_txt)
        if date_hit:
            extracted['date'] = date_hit.group(1)
        first_line = next((ln.strip() for ln in local_txt.splitlines() if len(ln.strip()) >= 3), '')
        if first_line:
            extracted['vendor_name'] = first_line[:80]

    clean_curr = str(extracted.get('currency') or 'GHS').strip().upper()
    if clean_curr not in LEDGER_ALLOWED_CURRENCIES:
        clean_curr = 'GHS'

    clean_method = str(extracted.get('payment_method') or 'momo').strip().lower()
    if clean_method not in ('momo', 'bank', 'card', 'cash'):
        clean_method = 'momo'

    clean_code = str(extracted.get('account_code') or '5200').strip()
    if clean_code not in valid_codes:
        clean_code = '5200'

    clean_date = _parse_iso_date_safe(str(extracted.get('date') or '')) or timezone.localdate()

    try:
        amt_dec = Decimal(str(extracted.get('amount') or '0').replace(',', '').strip())
        clean_amt = f"{amt_dec:.2f}" if amt_dec > Decimal('0.00') else ''
    except Exception:
        clean_amt = ''

    clean_vendor = _clean_inquiry_text(extracted.get('vendor_name'), max_len=160)
    clean_ref = _clean_inquiry_text(extracted.get('external_reference'), max_len=120)
    clean_desc = _clean_inquiry_text(extracted.get('description'), max_len=255)
    if not clean_desc and clean_vendor:
        clean_desc = f"Receipt payment to {clean_vendor}"[:255]

    return JsonResponse({
        'ok': True,
        'fields': {
            'vendor_name': clean_vendor,
            'date': clean_date.isoformat(),
            'amount': clean_amt,
            'currency': clean_curr,
            'payment_method': clean_method,
            'external_reference': clean_ref,
            'account_code': clean_code,
            'description': clean_desc,
        },
        'message': (
            "Receipt scanned! Review the pre-filled fields below and click Post Expense to Ledger."
            if (clean_vendor or clean_amt)
            else "Receipt attached. Please confirm the amount and vendor details below before posting."
        ),
    })


@login_required
@require_POST
def auto_reconcile_statement_view(request):
    """
    One-Click Bank / Mobile Money Statement Auto-Reconciler (CSV / PDF):
    Parses statement rows safely, matches pending Cashbook entries inside THIS
    Business Vault & Branch by amount (within +/- 3 days, including Paystack net
    payouts), marks verified matches as Reconciled, and lists unmatched statement
    lines for rapid review.
    """
    from datetime import timedelta
    from django.core.cache import cache
    from .ai_reports_engine import _parse_and_sanitize_ai_attachment

    if not can_view_ledger(request.user):
        return JsonResponse({'ok': False, 'message': 'General Ledger access is restricted for your account.'}, status=403)

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned.'}, status=403)

    rate_key = f"nb_stmt_recon_{request.user.id}"
    if cache.get(rate_key):
        return JsonResponse({'ok': False, 'message': 'Please wait a few seconds before importing another statement.'}, status=429)
    cache.set(rate_key, 1, timeout=5)

    uploaded = request.FILES.get('statement_file')
    if not uploaded:
        return JsonResponse({'ok': False, 'message': 'Please upload a Bank or Mobile Money statement (.csv or .pdf).'}, status=400)

    ext = os.path.splitext(uploaded.name or '')[1].lower()
    if ext not in ('.csv', '.pdf'):
        return JsonResponse({'ok': False, 'message': 'Only .csv or .pdf Bank/MoMo statements are supported.'}, status=400)

    raw_curr = (request.POST.get('currency') or 'GHS').strip().upper()
    currency = raw_curr if raw_curr in LEDGER_ALLOWED_CURRENCIES else 'GHS'

    attachment, err = _parse_and_sanitize_ai_attachment(uploaded)
    if err:
        return JsonResponse({'ok': False, 'message': err}, status=400)

    raw_text = (attachment.get('extracted_text') or '').strip()
    if not raw_text:
        return JsonResponse({
            'ok': False,
            'message': 'Could not read text rows from this statement. Export a CSV or text-based PDF from your Bank/MoMo portal and retry.',
        }, status=400)

    # Extract candidate (date, amount, description) rows from CSV or PDF statement text
    statement_rows = []
    date_patterns = (
        (re.compile(r'\b(\d{4}-\d{2}-\d{2})\b'), '%Y-%m-%d'),
        (re.compile(r'\b(\d{2}/\d{2}/\d{4})\b'), '%d/%m/%Y'),
        (re.compile(r'\b(\d{2}-\d{2}-\d{4})\b'), '%d-%m-%Y'),
    )
    for line in raw_text.splitlines()[:400]:
        clean_ln = line.strip()
        if not clean_ln:
            continue
        parsed_dt = None
        for pat, fmt in date_patterns:
            m = pat.search(clean_ln)
            if m:
                try:
                    parsed_dt = datetime.strptime(m.group(1), fmt).date()
                    break
                except ValueError:
                    continue
        if not parsed_dt:
            continue

        amt_matches = re.findall(r'(?<!\d)(\d{1,3}(?:,\d{3})*\.\d{2})(?!\d)', clean_ln)
        for raw_amt in amt_matches:
            try:
                val = Decimal(raw_amt.replace(',', ''))
                if Decimal('0.50') <= val <= Decimal('50000000.00'):
                    statement_rows.append({
                        'date': parsed_dt,
                        'amount': val,
                        'snippet': _clean_inquiry_text(clean_ln, max_len=110),
                    })
                    break
            except Exception:
                continue

    if not statement_rows:
        return JsonResponse({
            'ok': False,
            'message': 'No dated monetary rows were detected in that statement. Check that the file contains transaction dates and decimal amounts.',
        }, status=400)

    # Load all currently pending Cashbook entries in this currency
    built = _build_general_ledger_data(request, for_export=True)
    active_lock_date = built.get('active_lock_date')
    pending_cash_entries = [
        e for e in built['all_entries']
        if e.get('is_cash_event')
        and not e.get('reconciled')
        and not (active_lock_date and e['date_obj'] <= active_lock_date)
    ]

    # Also build Paystack net-settlement lookup so a single T+1 Paystack bank credit reconciles the payment + fee rows
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    net_txs = list(
        scope_queryset_for_tenant(
            PaystackTransaction.objects.filter(processed=True, status='SUCCESS', invoice_currency=currency),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ).select_related('invoice')
    )

    matched_keys = set()
    unmatched_samples = []

    for s_row in statement_rows:
        s_date = s_row['date']
        s_amt = s_row['amount']
        found_match = False

        # 1. Direct 1-to-1 match against pending Cashbook rows (+/- 3 days, +/- 0.02 tolerance)
        for entry in pending_cash_entries:
            if entry['entry_key'] in matched_keys:
                continue
            if abs((entry['date_obj'] - s_date).days) <= 3 and abs(Decimal(entry['amount']) - s_amt) <= Decimal('0.02'):
                matched_keys.add(entry['entry_key'])
                found_match = True
                break

        # 2. Match against Paystack Net T+1 Settlement (gross minus Paystack fee)
        if not found_match and currency == 'GHS':
            for tx in net_txs:
                tx_dt = timezone.localdate(tx.verified_at or tx.created_at)
                if abs((tx_dt - s_date).days) <= 4 and abs(Decimal(tx.net_settlement_ghs or 0) - s_amt) <= Decimal('0.05'):
                    for entry in pending_cash_entries:
                        if entry['entry_key'] in matched_keys:
                            continue
                        if tx.invoice and tx.invoice.invoice_number in str(entry.get('description') or ''):
                            matched_keys.add(entry['entry_key'])
                            found_match = True
                        elif entry['entry_key'] in (f"psfee_{tx.id}", f"plfee_{tx.id}"):
                            matched_keys.add(entry['entry_key'])
                            found_match = True
                    if found_match:
                        break

        if not found_match and len(unmatched_samples) < 8:
            unmatched_samples.append({
                'date': s_date.isoformat(),
                'amount': f"{s_amt:,.2f}",
                'snippet': s_row['snippet'],
            })

    reconciled_now = 0
    entry_date_map = {e['entry_key']: e['date_obj'] for e in pending_cash_entries}
    for ek in matched_keys:
        rec, created = LedgerReconciliation.objects.get_or_create(
            entry_key=ek,
            defaults={
                'workspace': workspace,
                'currency': currency,
                'entry_date': entry_date_map.get(ek),
                'reconciled': True,
                'reconciled_by': request.user,
            },
        )
        if not created and not rec.reconciled:
            rec.workspace = workspace
            rec.reconciled = True
            rec.reconciled_by = request.user
            rec.save()
        reconciled_now += 1

    if reconciled_now > 0:
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='FINANCE',
            action=f"Auto-reconciled {reconciled_now} {currency} Cashbook row(s) via Bank/MoMo statement import"[:255],
        )

    return JsonResponse({
        'ok': True,
        'scanned_rows': len(statement_rows),
        'reconciled_count': reconciled_now,
        'unmatched_count': max(0, len(statement_rows) - reconciled_now),
        'unmatched_samples': unmatched_samples,
        'message': (
            f"Matched and reconciled {reconciled_now} Cashbook entry(ies) from {len(statement_rows)} statement row(s)."
            if reconciled_now > 0
            else f"Scanned {len(statement_rows)} statement row(s) — no new pending Cashbook matches found."
        ),
    })

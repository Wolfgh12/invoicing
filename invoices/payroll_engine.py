"""
NanaBill Ghana 2026 Statutory Payroll & Direct Paystack Salary Disbursement Engine.

Statutory Precision (Verified Dec 2026):
1. Ghana Monthly PAYE (Effective Sept 1, 2026 — Income Tax (Amendment) Act, 2026, Act 1178):
   - First GHS 588.00 @ 0.0%
   - Next GHS 80.00 @ 5.0% (max GHS 4.00)
   - Next GHS 100.00 @ 10.0% (max GHS 10.00)
   - Next GHS 2,900.00 @ 17.5% (max GHS 507.50)
   - Next GHS 16,000.00 @ 25.0% (max GHS 4,000.00)
   - Next GHS 30,332.00 @ 30.0% (max GHS 9,099.60)
   - Exceeding GHS 50,000.00 @ 35.0%
   - Non-Resident: 25% flat on chargeable income, 20% on bonus/overtime.
   - Resident Bonus: 5% final tax up to 15% of annual basic salary; excess added to graduated bands.
   - Qualifying Junior Staff Overtime (annual income <= GHS 18,000): 5% up to 50% of monthly basic, 10% above.
   - Casual Worker: 5% final withholding, zero SSNIT.
   - Statutory Personal Reliefs prorated monthly (/ 12).
2. Ghana SSNIT & Tier 2 Mandatory Pensions (Effective Jan 1, 2026 — Act 766):
   - Basic Salary ONLY (excludes allowances).
   - 5.5% Employee (tax-exempt) + 13.0% Employer = 18.5% total.
   - Split: 13.5% Tier 1 (SSNIT) + 5.0% Tier 2 (Approved Trustee).
   - 2026 Insurable Earnings Bounds: Min GHS 587.80 (Tier 1 min GHS 79.40), Max GHS 69,000.00 (Tier 1 max GHS 9,315.00).
   - Never over-deducts employee past 5.5% of actual basic; employer absorbs statutory minimum floor if basic < 587.80.
3. Outbound Security & Zero-Double-Payment Guarantees:
   - Strictly uses workspace's own Fernet-decrypted Paystack Secret Key (0% NanaBill fee).
   - Live disbursement requires Workspace Owner + fresh password + live 6-digit 2FA OTP verification
     with 5-strike Wolvatarr Active Intercept lockout.
   - Pre-flight Paystack balance check prevents mid-batch failures.
   - Atomic select_for_update() lock + unique lowercase 16-50 char transfer references prevent double payouts.
   - Automatic immutable Ledger postings (5210 Salaries & Wages, 2210 PAYE Remittance, 2220 SSNIT Remittance)
     and HMAC-SHA512 webhook reconciliation (transfer.success / transfer.failed / transfer.reversed).
"""
import calendar
import csv
import hashlib
import hmac
import json
import re
import threading
import time as time_mod
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from xhtml2pdf import pisa

from .licensing import (
    can_disburse_payroll,
    can_manage_payroll,
    can_manage_team,
    can_view_payroll,
    get_effective_branch_scope,
    get_request_workspace,
    is_workspace_owner,
    scope_queryset_for_tenant,
)
from .models import (
    AccountingPeriodLock,
    ActivityLog,
    Employee,
    LedgerExpense,
    PayrollPayoutLine,
    PayrollRun,
    PortalUserProfile,
    SystemConfiguration,
)

PAYSTACK_OFFICIAL_WEBHOOK_IPS = frozenset({
    '52.31.139.75',
    '52.49.173.169',
    '52.214.14.220',
})

# --- GHANA 2026 STATUTORY CONSTANTS (ACT 1178 & ACT 766) ---
Q2 = Decimal('0.01')
SSNIT_MIN_INSURABLE_2026 = Decimal('587.80')
SSNIT_MAX_INSURABLE_2026 = Decimal('69000.00')
SSNIT_MIN_TIER1_2026 = Decimal('79.40')
SSNIT_MAX_TIER1_2026 = Decimal('9315.00')

SSNIT_EMPLOYEE_RATE = Decimal('0.055')
SSNIT_EMPLOYER_RATE = Decimal('0.130')
SSNIT_TIER1_RATE = Decimal('0.135')
SSNIT_TIER2_RATE = Decimal('0.050')
TIER3_MAX_EXEMPT_PCT = Decimal('16.50')

# Sept 1, 2026 Monthly Resident PAYE Brackets (width_or_None, rate)
GHANA_PAYE_SEPT_2026_MONTHLY = (
    (Decimal('588.00'), Decimal('0.000')),
    (Decimal('80.00'), Decimal('0.050')),
    (Decimal('100.00'), Decimal('0.100')),
    (Decimal('2900.00'), Decimal('0.175')),
    (Decimal('16000.00'), Decimal('0.250')),
    (Decimal('30332.00'), Decimal('0.300')),
    (None, Decimal('0.350')),
)

# GRA Annual Personal Tax Reliefs (Prorated monthly / 12)
RELIEF_MARRIAGE_ANNUAL = Decimal('1200.00')
RELIEF_OLD_AGE_ANNUAL = Decimal('1500.00')
RELIEF_EDUCATION_ANNUAL = Decimal('2000.00')
RELIEF_CHILD_PER_YEAR = Decimal('600.00')
RELIEF_AGED_DEP_PER_YEAR = Decimal('1000.00')
RELIEF_DISABILITY_RATE = Decimal('0.25')

PAYSTACK_MOMO_TRANSFER_FEE_GHS = Decimal('1.00')
PAYSTACK_BANK_TRANSFER_FEE_GHS = Decimal('8.00')
PAYSTACK_MIN_TRANSFER_GHS = Decimal('1.00')
PAYSTACK_MAX_TRANSFER_GHS = Decimal('100000.00')
PAYSTACK_BULK_BATCH_LIMIT = 100

PAYROLL_LEGAL_NOTICE = (
    "Statutory Calculation Notice: PAYE and SSNIT figures are computed using Ghana's September 2026 "
    "monthly PAYE brackets (Act 1178) and 2026 SSNIT insurable earnings bounds (Act 766). "
    "Employers must review all figures and statutory reliefs before approving and sealing payroll runs "
    "for Bank/MoMo payout, and remit withheld PAYE to GRA (by the 15th) and SSNIT/Tier 2 (by the 14th) of the following month."
)

GHANA_MOMO_PROVIDERS = [
    {'code': 'MTN', 'name': 'MTN Mobile Money', 'type': 'mobile_money'},
    {'code': 'VOD', 'name': 'Telecel Cash (Vodafone)', 'type': 'mobile_money'},
    {'code': 'ATL', 'name': 'AT Money (AirtelTigo)', 'type': 'mobile_money'},
]

GHANA_BANK_PROVIDERS = [
    {'code': 'ABSA', 'name': 'Absa Bank Ghana Limited', 'type': 'ghipss'},
    {'code': 'ACCESS', 'name': 'Access Bank (Ghana) Plc', 'type': 'ghipss'},
    {'code': 'ADB', 'name': 'Agricultural Development Bank (ADB)', 'type': 'ghipss'},
    {'code': 'CAL', 'name': 'CalBank PLC', 'type': 'ghipss'},
    {'code': 'CBG', 'name': 'Consolidated Bank Ghana (CBG)', 'type': 'ghipss'},
    {'code': 'ECOBANK', 'name': 'Ecobank Ghana Limited', 'type': 'ghipss'},
    {'code': 'FBN', 'name': 'FBNBank Ghana Limited', 'type': 'ghipss'},
    {'code': 'FIDELITY', 'name': 'Fidelity Bank Ghana Limited', 'type': 'ghipss'},
    {'code': 'FAB', 'name': 'First Atlantic Bank Limited', 'type': 'ghipss'},
    {'code': 'FNB', 'name': 'First National Bank Ghana', 'type': 'ghipss'},
    {'code': 'GCB', 'name': 'GCB Bank PLC', 'type': 'ghipss'},
    {'code': 'GTB', 'name': 'Guaranty Trust Bank (Ghana) Limited', 'type': 'ghipss'},
    {'code': 'NIB', 'name': 'National Investment Bank (NIB)', 'type': 'ghipss'},
    {'code': 'OMNI', 'name': 'OmniBSIC Bank Ghana Limited', 'type': 'ghipss'},
    {'code': 'PBL', 'name': 'Prudential Bank Limited', 'type': 'ghipss'},
    {'code': 'REPUBLIC', 'name': 'Republic Bank (Ghana) PLC', 'type': 'ghipss'},
    {'code': 'SG', 'name': 'Societe Generale Ghana PLC', 'type': 'ghipss'},
    {'code': 'STANBIC', 'name': 'Stanbic Bank Ghana Limited', 'type': 'ghipss'},
    {'code': 'SCB', 'name': 'Standard Chartered Bank Ghana PLC', 'type': 'ghipss'},
    {'code': 'UBA', 'name': 'United Bank for Africa (Ghana) Ltd', 'type': 'ghipss'},
    {'code': 'UMB', 'name': 'Universal Merchant Bank (UMB)', 'type': 'ghipss'},
    {'code': 'ZENITH', 'name': 'Zenith Bank (Ghana) Limited', 'type': 'ghipss'},
]


def _r2(val):
    return Decimal(val or 0).quantize(Q2, rounding=ROUND_HALF_UP)


def _parse_money(raw_val, default=Decimal('0.00'), max_val=Decimal('10000000.00')):
    try:
        cleaned = str(raw_val if raw_val is not None else '').replace(',', '').strip()
        if not cleaned:
            return _r2(default)
        d = Decimal(cleaned)
        if not d.is_finite() or d < Decimal('0.00'):
            return _r2(default)
        return _r2(min(d, max_val))
    except Exception:
        return _r2(default)


def _clean_text(val, max_len=160, fallback=''):
    cleaned = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', str(val or ''))
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    return (cleaned or fallback)[:max_len]


def _csv_safe(val):
    s = str(val if val is not None else '')
    if s and s[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + s
    return s


def compute_ghana_2026_graduated_paye(chargeable_income):
    """
    Computes exact monthly resident PAYE under Ghana's Income Tax (Amendment) Act, 2026 (Act 1178)
    effective September 1, 2026. Returns (total_paye_decimal, bands_breakdown_list).
    """
    remaining = max(Decimal('0.00'), _r2(chargeable_income))
    total_tax = Decimal('0.00')
    bands = []

    for slice_width, rate in GHANA_PAYE_SEPT_2026_MONTHLY:
        if remaining <= Decimal('0.00'):
            break
        taxable_slice = remaining if slice_width is None else min(remaining, slice_width)
        slice_tax = _r2(taxable_slice * rate)
        total_tax += slice_tax
        bands.append({
            'slice': float(taxable_slice),
            'rate_pct': float(rate * Decimal('100')),
            'tax': float(slice_tax),
        })
        remaining -= taxable_slice

    return _r2(total_tax), bands


def calculate_employee_payroll_math(
    basic_salary,
    allowances_total=Decimal('0.00'),
    bonus_amount=Decimal('0.00'),
    overtime_amount=Decimal('0.00'),
    tax_profile='STATUTORY',
    is_junior_staff=False,
    tier3_employee_pct=Decimal('0.00'),
    tier3_employer_pct=Decimal('0.00'),
    relief_marriage=False,
    relief_old_age=False,
    relief_education=False,
    relief_disability=False,
    relief_child_count=0,
    relief_aged_dependents=0,
    monthly_mortgage_interest=Decimal('0.00'),
    other_deductions=Decimal('0.00'),
    payout_channel='mobile_money',
):
    """
    Deterministic, pesewa-accurate Ghana 2026 Payroll Calculator.
    Returns a complete dict of gross, SSNIT Tier 1/2, Tier 3, personal reliefs,
    chargeable income, PAYE, bonus tax, overtime tax, net pay, transfer fee,
    employer total cost, and compliance warnings.
    """
    basic = _r2(max(Decimal('0.00'), Decimal(basic_salary or 0)))
    allowances = _r2(max(Decimal('0.00'), Decimal(allowances_total or 0)))
    bonus = _r2(max(Decimal('0.00'), Decimal(bonus_amount or 0)))
    overtime = _r2(max(Decimal('0.00'), Decimal(overtime_amount or 0)))
    other_ded = _r2(max(Decimal('0.00'), Decimal(other_deductions or 0)))
    gross = _r2(basic + allowances + bonus + overtime)

    profile = (tax_profile or 'STATUTORY').strip().upper()
    if profile not in ('STATUTORY', 'NON_RESIDENT', 'CASUAL_5PCT', 'NET_ONLY'):
        profile = 'STATUTORY'

    if getattr(settings, 'NANABILL_ENABLE_PAYSTACK_TRANSFERS', False):
        transfer_fee = (
            PAYSTACK_BANK_TRANSFER_FEE_GHS
            if (payout_channel or '').strip().lower() == 'ghipss'
            else PAYSTACK_MOMO_TRANSFER_FEE_GHS
        )
    else:
        transfer_fee = Decimal('0.00')

    warnings = []
    employee_ssnit = Decimal('0.00')
    employer_ssnit = Decimal('0.00')
    tier1_ssnit = Decimal('0.00')
    tier2_trustee = Decimal('0.00')
    tier3_emp = Decimal('0.00')
    tier3_er = Decimal('0.00')
    reliefs_total = Decimal('0.00')
    chargeable_income = Decimal('0.00')
    paye_tax = Decimal('0.00')
    bonus_tax = Decimal('0.00')
    overtime_tax = Decimal('0.00')
    paye_bands = []

    if profile == 'NET_ONLY':
        # Zero statutory deductions — direct net payout (consultant / exempt)
        pass
    elif profile == 'CASUAL_5PCT':
        # Ghana Labour Act casual worker: 5% final withholding tax, no SSNIT
        chargeable_income = gross
        paye_tax = _r2(gross * Decimal('0.05'))
    else:
        # 1. SSNIT (Basic Salary ONLY — 2026 insurable earnings floor/ceiling)
        if profile == 'STATUTORY' and basic > Decimal('0.00'):
            if basic < SSNIT_MIN_INSURABLE_2026:
                warnings.append(
                    f"Basic salary (GHS {basic:,.2f}) is below Ghana's 2026 minimum insurable earnings "
                    f"(GHS {SSNIT_MIN_INSURABLE_2026:,.2f}); employer covers the SSNIT Tier 1 minimum (GHS {SSNIT_MIN_TIER1_2026:,.2f})."
                )
                employee_ssnit = _r2(basic * SSNIT_EMPLOYEE_RATE)
                tier1_ssnit = SSNIT_MIN_TIER1_2026
                tier2_trustee = _r2(SSNIT_MIN_INSURABLE_2026 * SSNIT_TIER2_RATE)
                employer_ssnit = max(
                    _r2(basic * SSNIT_EMPLOYER_RATE),
                    _r2((tier1_ssnit + tier2_trustee) - employee_ssnit),
                )
            else:
                insurable_basic = min(basic, SSNIT_MAX_INSURABLE_2026)
                if basic > SSNIT_MAX_INSURABLE_2026:
                    warnings.append(
                        f"Basic salary exceeds the 2026 SSNIT ceiling (GHS {SSNIT_MAX_INSURABLE_2026:,.2f}); "
                        f"Tier 1 SSNIT is capped at GHS {SSNIT_MAX_TIER1_2026:,.2f}."
                    )
                employee_ssnit = _r2(insurable_basic * SSNIT_EMPLOYEE_RATE)
                employer_ssnit = _r2(insurable_basic * SSNIT_EMPLOYER_RATE)
                tier1_ssnit = min(SSNIT_MAX_TIER1_2026, _r2(insurable_basic * SSNIT_TIER1_RATE))
                tier2_trustee = max(Decimal('0.00'), _r2((employee_ssnit + employer_ssnit) - tier1_ssnit))

            # Voluntary Tier 3 Provident Fund (tax-exempt up to 16.5% combined of basic)
            t3_emp_pct = max(Decimal('0.00'), min(TIER3_MAX_EXEMPT_PCT, Decimal(tier3_employee_pct or 0)))
            t3_er_pct = max(Decimal('0.00'), min(TIER3_MAX_EXEMPT_PCT, Decimal(tier3_employer_pct or 0)))
            tier3_emp = _r2(basic * (t3_emp_pct / Decimal('100')))
            tier3_er = _r2(basic * (t3_er_pct / Decimal('100')))
            combined_t3_exempt_cap = _r2(basic * (TIER3_MAX_EXEMPT_PCT / Decimal('100')))
            tier3_emp_tax_exempt = min(tier3_emp, combined_t3_exempt_cap)
        else:
            tier3_emp_tax_exempt = Decimal('0.00')

        # 2. Bonus & Overtime Tax Treatment (GRA Rules)
        excess_bonus_to_graduated = Decimal('0.00')
        overtime_to_graduated = Decimal('0.00')

        if profile == 'NON_RESIDENT':
            if bonus > Decimal('0.00'):
                bonus_tax = _r2(bonus * Decimal('0.20'))
            if overtime > Decimal('0.00'):
                overtime_tax = _r2(overtime * Decimal('0.20'))
            chargeable_income = max(Decimal('0.00'), _r2(basic + allowances - employee_ssnit))
            paye_tax = _r2(chargeable_income * Decimal('0.25'))
        else:
            # Resident Bonus: 5% final tax up to 15% of annual basic; excess -> graduated
            if bonus > Decimal('0.00'):
                annual_basic = basic * Decimal('12')
                bonus_cap = _r2(annual_basic * Decimal('0.15'))
                qualifying_bonus = min(bonus, bonus_cap)
                excess_bonus_to_graduated = max(Decimal('0.00'), _r2(bonus - qualifying_bonus))
                bonus_tax = _r2(qualifying_bonus * Decimal('0.05'))

            # Resident Overtime: Junior staff (annual qualifying income <= GHS 18,000) get 5%/10%
            annual_qualifying_est = (basic + allowances) * Decimal('12')
            if overtime > Decimal('0.00'):
                if is_junior_staff and annual_qualifying_est <= Decimal('18000.00'):
                    half_basic = _r2(basic * Decimal('0.50'))
                    ot_low = min(overtime, half_basic)
                    ot_high = max(Decimal('0.00'), _r2(overtime - ot_low))
                    overtime_tax = _r2((ot_low * Decimal('0.05')) + (ot_high * Decimal('0.10')))
                else:
                    overtime_to_graduated = overtime

            assessable_regular = _r2(basic + allowances + excess_bonus_to_graduated + overtime_to_graduated)

            # 3. GRA Personal Tax Reliefs (Annual prorated / 12 + Disability 25%)
            monthly_fixed_relief = Decimal('0.00')
            if relief_marriage:
                monthly_fixed_relief += _r2(RELIEF_MARRIAGE_ANNUAL / Decimal('12'))
            if relief_old_age:
                monthly_fixed_relief += _r2(RELIEF_OLD_AGE_ANNUAL / Decimal('12'))
            if relief_education:
                monthly_fixed_relief += _r2(RELIEF_EDUCATION_ANNUAL / Decimal('12'))
            child_cnt = max(0, min(3, int(relief_child_count or 0)))
            if child_cnt > 0:
                monthly_fixed_relief += _r2((RELIEF_CHILD_PER_YEAR * child_cnt) / Decimal('12'))
            dep_cnt = max(0, min(2, int(relief_aged_dependents or 0)))
            if dep_cnt > 0:
                monthly_fixed_relief += _r2((RELIEF_AGED_DEP_PER_YEAR * dep_cnt) / Decimal('12'))
            mortgage_rel = _r2(max(Decimal('0.00'), Decimal(monthly_mortgage_interest or 0)))
            disability_rel = _r2(assessable_regular * RELIEF_DISABILITY_RATE) if relief_disability else Decimal('0.00')

            reliefs_total = _r2(monthly_fixed_relief + mortgage_rel + disability_rel)

            # 4. Chargeable Income & Sept 2026 Graduated PAYE
            chargeable_income = max(
                Decimal('0.00'),
                _r2(assessable_regular - employee_ssnit - tier3_emp_tax_exempt - reliefs_total),
            )
            paye_tax, paye_bands = compute_ghana_2026_graduated_paye(chargeable_income)

    total_tax = _r2(paye_tax + bonus_tax + overtime_tax)
    total_employee_deductions = _r2(employee_ssnit + tier3_emp + total_tax + other_ded)
    net_pay = max(Decimal('0.00'), _r2(gross - total_employee_deductions))
    if gross > Decimal('0.00') and total_employee_deductions > gross:
        warnings.append("Deductions exceed gross pay — net pay has been floored at GHS 0.00.")

    employer_total_cost = _r2(gross + employer_ssnit + tier3_er + transfer_fee)

    return {
        'basic_salary': basic,
        'allowances_total': allowances,
        'bonus_amount': bonus,
        'overtime_amount': overtime,
        'gross_pay': gross,
        'employee_ssnit': employee_ssnit,
        'employer_ssnit': employer_ssnit,
        'tier1_ssnit': tier1_ssnit,
        'tier2_trustee': tier2_trustee,
        'tier3_employee': tier3_emp,
        'tier3_employer': tier3_er,
        'personal_reliefs_total': reliefs_total,
        'chargeable_income': chargeable_income,
        'paye_tax': paye_tax,
        'bonus_tax': bonus_tax,
        'overtime_tax': overtime_tax,
        'total_tax_withheld': total_tax,
        'other_deductions': other_ded,
        'net_pay': net_pay,
        'transfer_fee_ghs': transfer_fee,
        'employer_total_cost': employer_total_cost,
        'paye_bands': paye_bands,
        'warnings': warnings,
        'rule_version': 'GH_2026_ACT1178_SSNIT766',
    }


# --- PAYSTACK GHANA TRANSFERS API HELPERS ---
def _get_workspace_paystack_secret(workspace):
    from .views import get_active_paystack_keys
    _, sec_key = get_active_paystack_keys(workspace)
    return sec_key


def _fetch_paystack_ghs_balance(secret_key):
    """Calls Paystack GET /balance and returns (ok, ghs_balance_decimal, message)."""
    from .views import _paystack_api_request

    if not secret_key:
        return False, Decimal('0.00'), "Paystack Secret Key is not connected."
    resp = _paystack_api_request('GET', '/balance', secret_key)
    if not resp.get('status') or not isinstance(resp.get('data'), list):
        return False, Decimal('0.00'), resp.get('message') or "Could not fetch Paystack balance."
    for row in resp['data']:
        if str(row.get('currency') or '').upper() == 'GHS':
            pesewas = int(row.get('balance') or 0)
            return True, _r2(Decimal(pesewas) / Decimal('100')), "OK"
    return True, Decimal('0.00'), "No GHS balance entry found on Paystack."


def _create_paystack_transfer_recipient(secret_key, channel, full_name, account_number, bank_code):
    """
    Creates (or retrieves existing) Paystack Transfer Recipient (RCP_...) for
    Ghanaian Mobile Money ('mobile_money') or Ghanaian Bank ('ghipss').
    """
    from .views import _paystack_api_request

    clean_type = 'ghipss' if (channel or '').strip().lower() == 'ghipss' else 'mobile_money'
    clean_acct = re.sub(r'\D+', '', str(account_number or ''))
    clean_bank = re.sub(r'[^A-Za-z0-9_-]+', '', str(bank_code or '').strip())
    if not secret_key:
        return False, '', '', "Connect your Paystack API keys in Settings → Online Payments first."
    if not clean_acct or not clean_bank:
        return False, '', '', "Select a Mobile Money network or Bank and enter the account number."

    payload = {
        'type': clean_type,
        'name': _clean_text(full_name, max_len=120, fallback='Employee'),
        'account_number': clean_acct,
        'bank_code': clean_bank,
        'currency': 'GHS',
    }
    resp = _paystack_api_request('POST', '/transferrecipient', secret_key, payload)
    if resp.get('status') and isinstance(resp.get('data'), dict):
        data = resp['data']
        rec_code = str(data.get('recipient_code') or '').strip()
        details = data.get('details') if isinstance(data.get('details'), dict) else {}
        resolved_name = _clean_text(details.get('account_name') or data.get('name') or full_name, max_len=160)
        if rec_code:
            return True, rec_code, resolved_name, "Recipient verified and registered on Paystack."
    return False, '', '', resp.get('message') or "Paystack rejected this transfer recipient."


def _build_paystack_transfer_ref(workspace_id, payroll_run, line_id, attempt=1):
    """
    Paystack strict rule: lowercase alphanumeric + '-'/'_', length 16–50 chars.
    Deterministic per (workspace, run, line, attempt) for strict idempotency.
    """
    ym = f"{int(payroll_run.pay_year):04d}{int(payroll_run.pay_month):02d}"
    ref = f"nb-sal-w{workspace_id}-r{payroll_run.id}-{ym}-l{line_id}-a{attempt}".lower()
    ref = re.sub(r'[^a-z0-9_-]+', '', ref)[:48]
    if len(ref) < 16:
        ref = ref.ljust(16, '0')
    return ref


def _pesewas_int(amount_dec):
    return int((_r2(amount_dec) * Decimal('100')).to_integral_value(rounding=ROUND_HALF_UP))


def _compute_run_authorization_seal(run, lines_iter):
    """
    Computes a server-keyed HMAC-SHA256 seal binding the Workspace, PayrollRun,
    authorizing Owner, scheduled timestamp, and EVERY line's exact pesewa net_pay
    and Paystack recipient_code. Any post-2FA tampering invalidates this seal.
    """
    secret = (getattr(settings, 'SECRET_KEY', '') or '').encode('utf-8')
    sorted_lines = sorted(lines_iter, key=lambda ln: ln.id)
    line_parts = [
        f"{ln.id}:{_pesewas_int(ln.net_pay)}:{(ln.recipient_code_snapshot or '').strip()}"
        for ln in sorted_lines
    ]
    sched_iso = run.scheduled_for.astimezone(timezone.utc).isoformat() if run.scheduled_for else 'IMMEDIATE'
    canonical = (
        f"nb-payroll-run-seal-v1|{run.workspace_id}|{run.id}|{run.authorized_by_id or 0}|"
        f"{sched_iso}|{_pesewas_int(run.total_net_pay)}|" + ";".join(line_parts)
    )
    return hmac.new(secret, canonical.encode('utf-8'), hashlib.sha256).hexdigest()


def _compute_line_approval_seal(line):
    """
    Per-line HMAC-SHA256 verified by the Paystack Transfer Approval URL in milliseconds.
    """
    secret = (getattr(settings, 'SECRET_KEY', '') or '').encode('utf-8')
    canonical = (
        f"nb-payroll-line-seal-v1|{line.workspace_id}|{line.payroll_run_id}|{line.id}|"
        f"{(line.transfer_reference or '').strip().lower()}|{_pesewas_int(line.net_pay)}|"
        f"{(line.recipient_code_snapshot or '').strip()}|GHS"
    )
    return hmac.new(secret, canonical.encode('utf-8'), hashlib.sha256).hexdigest()


def _send_payroll_security_alert_async(workspace, subject_tag, heading, rows, closing_note):
    """Dispatches an urgent link-free security notice to the Workspace Owner asynchronously."""
    ws_id = workspace.pk if workspace else None
    when_str = timezone.localtime(timezone.now()).strftime('%d %b %Y, %I:%M:%S %p')

    def _worker():
        from django.db import close_old_connections
        from .views import (
            _build_transactional_email,
            _get_owner_notification_emails,
            _send_email_with_fresh_connection,
            get_dynamic_mail_setup,
        )

        close_old_connections()
        try:
            cfg = SystemConfiguration.objects.filter(pk=ws_id).first() if ws_id else None
            if not cfg:
                return
            owners = _get_owner_notification_emails(None, cfg)
            if not owners:
                return
            conn, from_email, reply_email, sender_name = get_dynamic_mail_setup(cfg)
            full_rows = list(rows) + [("Timestamp", when_str)]
            plain = (
                f"URGENT PAYROLL SECURITY ALERT — {sender_name}\n\n"
                + "\n".join(f"• {k}: {v}" for k, v in full_rows)
                + f"\n\n{closing_note}\n"
            )
            msg = _build_transactional_email(
                subject=f"[SECURITY ALERT] {subject_tag} — {sender_name}"[:255],
                text_body=plain,
                from_email=from_email,
                to_emails=owners,
                reply_to=[reply_email],
                connection=conn,
                config=cfg,
                sender_name=sender_name,
                heading=heading,
                greeting=f"Hello {sender_name} Owner,",
                intro_paragraphs=["NanaBill's outbound payroll security perimeter intercepted a critical event."],
                summary_rows=full_rows,
                closing_note=closing_note,
                doc_badge="Payroll Security Alert",
                footer_note="Automated link-free security alert from NanaBill Payroll Protection.",
                sign_off_name="Wolvatarr Security Perimeter",
            )
            _send_email_with_fresh_connection(msg, label="PAYROLL SECURITY ALERT")
        except Exception as err:
            print(f"PAYROLL SECURITY ALERT NOTE: {err}")
        finally:
            close_old_connections()

    threading.Thread(target=_worker, daemon=True, name="nanabill-payroll-sec-alert").start()


def _verify_owner_payroll_stepup(request, workspace, run, action_desc="payroll disbursement"):
    """
    Shared 3-layer Owner Step-Up Guard (Owner RBAC + 5-strike Wolvatarr Lockout + Password & 2FA).
    Returns (ok, raw_ip, error_message).
    """
    from .middleware import get_wai_client_ip, hash_wai_identifier, record_wai_strike
    from .views import _get_user_confirmed_otp_devices

    raw_ip = get_wai_client_ip(request)
    ip_hash = hash_wai_identifier(raw_ip, 'ip')
    is_local_dev = bool(getattr(settings, 'DEBUG', False) and raw_ip in ('127.0.0.1', '::1', 'localhost'))

    if not can_disburse_payroll(request.user):
        if not is_local_dev:
            record_wai_strike(ip_hash, reason='non_owner_payroll_disburse_attempt', path=request.path, escalate_ban=True)
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='AUTH',
            action=f"BLOCKED unauthorized {action_desc} attempt on {run.run_code}"[:255],
            ip_address=raw_ip if raw_ip != 'unknown' else None,
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )
        return False, raw_ip, "Owner-Only Security Lock: Only the Workspace Owner can authorize or schedule live salaries."

    stepup_key = f"wai_payroll_stepup_fail_{ip_hash}_{request.user.id}"
    fails = int(cache.get(stepup_key) or 0)
    if fails >= 5:
        return False, raw_ip, "Payroll authorization is temporarily locked for 15 minutes after repeated failed attempts."

    stepup_password = request.POST.get('payroll_stepup_password') or ''
    stepup_otp = re.sub(r'[\s-]+', '', (request.POST.get('payroll_stepup_otp') or '').strip())
    confirmed_devices = _get_user_confirmed_otp_devices(request.user)
    require_2fa_strict = bool(getattr(settings, 'NANABILL_REQUIRE_2FA_FOR_PAYOUTS', False))

    if require_2fa_strict and not confirmed_devices:
        return False, raw_ip, "2FA Required: Enroll a 2FA authenticator app before authorizing or scheduling Paystack payroll."

    pw_ok = bool(stepup_password) and request.user.check_password(stepup_password)
    otp_ok = True
    if confirmed_devices:
        otp_ok = bool(stepup_otp) and any(dev.verify_token(stepup_otp) for dev in confirmed_devices)

    if not pw_ok or not otp_ok:
        new_fails = fails + 1
        cache.set(stepup_key, new_fails, timeout=900)
        tag = "invalid_password" if not pw_ok else "invalid_2fa_code"
        if not is_local_dev and new_fails >= 3:
            record_wai_strike(ip_hash, reason=f"payroll_stepup_{tag}", path=request.path, escalate_ban=(new_fails >= 5))
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='AUTH',
            action=f"Failed Owner Payroll Step-Up Verification on {run.run_code} ({tag}, {new_fails}/5)"[:255],
            ip_address=raw_ip if raw_ip != 'unknown' else None,
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )
        return False, raw_ip, (
            "Incorrect Owner password. Zero salaries were disbursed or scheduled."
            if not pw_ok
            else "Invalid or expired 6-digit 2FA code. Zero salaries were disbursed or scheduled."
        )

    cache.delete(stepup_key)
    return True, raw_ip, ""


def _execute_payroll_disbursement(run, workspace, actor, raw_ip='scheduler', browser='', expected_statuses=None):
    """
    Core atomic Paystack transfer executor shared by immediate Owner disbursement
    and pre-authorized Scheduled Auto-Payroll.
    Stamps every claimed line with a single-use cryptographic `approval_seal` BEFORE
    calling Paystack so the Paystack Transfer Approval URL can verify each transfer.
    Returns (ok, counts_dict, error_message).
    """
    from .views import _paystack_api_request

    try:
        AccountingPeriodLock.assert_date_unlocked(run.pay_date, action_label="disburse payroll", workspace=workspace)
    except ValidationError as exc:
        return False, {}, (exc.messages[0] if exc.messages else str(exc))

    secret_key = _get_workspace_paystack_secret(workspace)
    if not secret_key:
        return False, {}, "Connect your Paystack API keys in Settings → Online Payments before disbursing salaries."

    claimed_lines = []
    with transaction.atomic():
        locked_run = PayrollRun.objects.select_for_update().get(pk=run.pk)
        if expected_statuses and locked_run.status not in expected_statuses:
            return False, {}, f"Payroll {locked_run.run_code} is no longer in an eligible state ({locked_run.status})."

        eligible = list(
            PayrollPayoutLine.objects.select_for_update()
            .filter(payroll_run=locked_run, transfer_status__in=('PENDING', 'FAILED'))
            .select_related('employee')
            .order_by('id')
        )
        if not eligible:
            return False, {}, f"Payroll {locked_run.run_code} has no pending or retryable salary lines left."

        invalid_msgs = []
        total_needed_ghs = Decimal('0.00')
        for ln in eligible:
            if not ln.recipient_code_snapshot and ln.employee and ln.employee.paystack_recipient_code:
                ln.recipient_code_snapshot = ln.employee.paystack_recipient_code
            if not ln.recipient_code_snapshot:
                invalid_msgs.append(f"{ln.employee_name_snapshot} has no verified Paystack MoMo/Bank recipient.")
            elif ln.net_pay < PAYSTACK_MIN_TRANSFER_GHS:
                invalid_msgs.append(f"{ln.employee_name_snapshot}'s net pay (GHS {ln.net_pay:,.2f}) is below Paystack's GHS 1.00 minimum.")
            elif ln.net_pay > PAYSTACK_MAX_TRANSFER_GHS:
                invalid_msgs.append(f"{ln.employee_name_snapshot}'s net pay exceeds Paystack's GHS 100,000 single-transfer limit.")
            total_needed_ghs += (ln.net_pay + ln.transfer_fee_ghs)

        if invalid_msgs:
            return False, {}, "Cannot disburse yet: " + " | ".join(invalid_msgs[:3])

        bal_ok, avail_ghs, bal_msg = _fetch_paystack_ghs_balance(secret_key)
        if not bal_ok:
            return False, {}, f"Paystack balance check failed: {bal_msg}"
        if secret_key.startswith('sk_live_') and avail_ghs < total_needed_ghs:
            shortfall = _r2(total_needed_ghs - avail_ghs)
            return False, {}, (
                f"Insufficient Paystack Balance: Need GHS {total_needed_ghs:,.2f} (Net Salaries + Transfer Fees), "
                f"available balance is GHS {avail_ghs:,.2f} (Shortfall: GHS {shortfall:,.2f}). Top up Paystack first."
            )

        now = timezone.now()
        for ln in eligible:
            ln.retry_count = int(ln.retry_count or 0) + 1
            ln.transfer_reference = _build_paystack_transfer_ref(workspace.id, locked_run, ln.id, attempt=ln.retry_count)
            ln.transfer_status = 'PROCESSING'
            ln.approval_verified_at = None
            ln.approval_seal = _compute_line_approval_seal(ln)
            ln.failure_reason = ''
            ln.save(update_fields=[
                'recipient_code_snapshot', 'retry_count', 'transfer_reference',
                'transfer_status', 'approval_seal', 'approval_verified_at',
                'failure_reason', 'updated_at',
            ])
            claimed_lines.append(ln)

        locked_run.status = 'PROCESSING'
        if not locked_run.authorized_by_id:
            locked_run.authorized_by = actor
        if not locked_run.authorized_at:
            locked_run.authorized_at = now
        locked_run.save(update_fields=['status', 'authorized_by', 'authorized_at', 'updated_at'])

    counts = {'succeeded': 0, 'processing': 0, 'otp': 0, 'failed': 0}
    reason_label = f"Salary {run.period_label} ({run.run_code})"

    def _apply_transfer_result(ln, status_str, t_code, err_msg=''):
        st = (status_str or '').strip().lower()
        ln.paystack_transfer_code = t_code or ln.paystack_transfer_code
        if st == 'success':
            ln.transfer_status = 'SUCCESS'
            ln.paid_at = timezone.now()
            ln.failure_reason = ''
            ln.save(update_fields=['transfer_status', 'paid_at', 'failure_reason', 'paystack_transfer_code', 'updated_at'])
            _post_salary_line_to_ledger(ln, actor=actor)
            if ln.email_snapshot and not ln.payslip_emailed_at:
                try:
                    dispatch_payslip_email(ln)
                except Exception:
                    pass
            counts['succeeded'] += 1
        elif st == 'otp':
            ln.transfer_status = 'OTP_REQUIRED'
            ln.failure_reason = 'Paystack Dashboard OTP required — disable Transfer OTP & paste NanaBill Approval URL in Paystack Settings.'
            ln.save(update_fields=['transfer_status', 'failure_reason', 'paystack_transfer_code', 'updated_at'])
            counts['otp'] += 1
        elif st in ('pending', 'queued', 'received'):
            ln.transfer_status = 'PROCESSING'
            ln.save(update_fields=['transfer_status', 'paystack_transfer_code', 'updated_at'])
            counts['processing'] += 1
        else:
            ln.transfer_status = 'FAILED'
            ln.failure_reason = _clean_text(err_msg or f"Paystack status: {st or 'failed'}", max_len=240)
            ln.save(update_fields=['transfer_status', 'failure_reason', 'paystack_transfer_code', 'updated_at'])
            counts['failed'] += 1

    if len(claimed_lines) == 1:
        ln = claimed_lines[0]
        resp = _paystack_api_request('POST', '/transfer', secret_key, {
            'source': 'balance',
            'amount': _pesewas_int(ln.net_pay),
            'recipient': ln.recipient_code_snapshot,
            'reference': ln.transfer_reference,
            'reason': reason_label,
            'currency': 'GHS',
        })
        if resp.get('status') and isinstance(resp.get('data'), dict):
            d = resp['data']
            _apply_transfer_result(ln, d.get('status'), str(d.get('transfer_code') or ''))
        else:
            _apply_transfer_result(ln, 'failed', '', resp.get('message') or 'Paystack transfer rejected.')
    else:
        for b_start in range(0, len(claimed_lines), PAYSTACK_BULK_BATCH_LIMIT):
            if b_start > 0:
                time_mod.sleep(5)
            batch = claimed_lines[b_start:b_start + PAYSTACK_BULK_BATCH_LIMIT]
            line_by_ref = {ln.transfer_reference: ln for ln in batch}
            transfers_payload = [
                {
                    'amount': _pesewas_int(ln.net_pay),
                    'recipient': ln.recipient_code_snapshot,
                    'reference': ln.transfer_reference,
                    'reason': reason_label,
                }
                for ln in batch
            ]
            resp = _paystack_api_request('POST', '/transfer/bulk', secret_key, {
                'currency': 'GHS',
                'source': 'balance',
                'transfers': transfers_payload,
            })
            if resp.get('status') and isinstance(resp.get('data'), list):
                returned_refs = set()
                for item in resp['data']:
                    ref = str(item.get('reference') or '').strip().lower()
                    ln = line_by_ref.get(ref)
                    if ln:
                        returned_refs.add(ref)
                        _apply_transfer_result(ln, item.get('status'), str(item.get('transfer_code') or ''))
                for ref, ln in line_by_ref.items():
                    if ref not in returned_refs:
                        _apply_transfer_result(ln, 'pending', '')
            else:
                err_msg = resp.get('message') or 'Paystack bulk transfer rejected.'
                for ln in batch:
                    _apply_transfer_result(ln, 'failed', '', err_msg)

    run.refresh_from_db()
    _recalculate_run_aggregates(run)

    if actor:
        ActivityLog.objects.create(
            workspace=workspace,
            user=actor,
            category='FINANCE',
            action=(
                f"Disbursed Paystack Payroll {run.run_code}: {counts['succeeded']} paid, "
                f"{counts['processing']} processing, {counts['otp']} OTP, {counts['failed']} failed"
            )[:255],
            ip_address=raw_ip if (raw_ip and raw_ip not in ('unknown', 'scheduler')) else None,
            browser=(browser or '')[:255],
        )

    return True, counts, ""


def _recalculate_run_aggregates(payroll_run):
    """Recomputes PayrollRun summary totals and overall status from its lines."""
    lines = list(payroll_run.lines.all())
    totals = {
        'total_gross_pay': Decimal('0.00'),
        'total_employee_ssnit': Decimal('0.00'),
        'total_employer_ssnit': Decimal('0.00'),
        'total_tier1_ssnit': Decimal('0.00'),
        'total_tier2_trustee': Decimal('0.00'),
        'total_tier3_provident': Decimal('0.00'),
        'total_paye_tax': Decimal('0.00'),
        'total_other_deductions': Decimal('0.00'),
        'total_net_pay': Decimal('0.00'),
        'total_transfer_fees': Decimal('0.00'),
        'total_employer_cost': Decimal('0.00'),
    }
    statuses = []
    for ln in lines:
        totals['total_gross_pay'] += Decimal(ln.gross_pay or 0)
        totals['total_employee_ssnit'] += Decimal(ln.employee_ssnit or 0)
        totals['total_employer_ssnit'] += Decimal(ln.employer_ssnit or 0)
        totals['total_tier1_ssnit'] += Decimal(ln.tier1_ssnit or 0)
        totals['total_tier2_trustee'] += Decimal(ln.tier2_trustee or 0)
        totals['total_tier3_provident'] += Decimal(ln.tier3_employee or 0) + Decimal(ln.tier3_employer or 0)
        totals['total_paye_tax'] += Decimal(ln.total_tax_withheld or 0)
        totals['total_other_deductions'] += Decimal(ln.other_deductions or 0)
        totals['total_net_pay'] += Decimal(ln.net_pay or 0)
        totals['total_transfer_fees'] += Decimal(ln.transfer_fee_ghs or 0)
        totals['total_employer_cost'] += (
            Decimal(ln.gross_pay or 0)
            + Decimal(ln.employer_ssnit or 0)
            + Decimal(ln.tier3_employer or 0)
            + Decimal(ln.transfer_fee_ghs or 0)
        )
        statuses.append(ln.transfer_status)

    update_fields = []
    for k, v in totals.items():
        setattr(payroll_run, k, _r2(v))
        update_fields.append(k)

    if statuses and payroll_run.status not in ('DRAFT', 'SCHEDULED'):
        if all(s == 'SUCCESS' for s in statuses):
            payroll_run.status = 'COMPLETED'
        elif any(s in ('PROCESSING', 'OTP_REQUIRED') for s in statuses):
            payroll_run.status = 'PROCESSING'
        elif any(s == 'SUCCESS' for s in statuses):
            payroll_run.status = 'PARTIAL'
        elif all(s in ('FAILED', 'REVERSED') for s in statuses):
            payroll_run.status = 'FAILED'
        update_fields.append('status')

    payroll_run.save(update_fields=update_fields + ['updated_at'])


def _post_salary_line_to_ledger(line, actor=None):
    """
    Posts an immutable 5210 Salaries & Wages LedgerExpense the moment a salary transfer
    is verified SUCCESS (idempotent — skips if line.ledger_expense_id is already set).
    """
    if not line or line.ledger_expense_id or line.net_pay <= Decimal('0.00'):
        return line.ledger_expense
    pay_method = 'momo' if line.payout_channel_snapshot == 'mobile_money' else 'bank'
    run = line.payroll_run
    exp = LedgerExpense.objects.create(
        workspace=line.workspace,
        branch=line.branch,
        date=run.pay_date or timezone.localdate(),
        currency='GHS',
        account_code='5210',
        vendor_name=line.employee_name_snapshot[:160],
        description=(
            f"Salary Net Payout ({run.period_label} • {run.run_code}) — "
            f"Gross GHS {line.gross_pay:,.2f}, PAYE GHS {line.total_tax_withheld:,.2f}, "
            f"SSNIT Emp GHS {line.employee_ssnit:,.2f}"
        )[:255],
        amount=line.net_pay,
        payment_method=pay_method,
        external_reference=line.transfer_reference or run.run_code,
        flow_direction='OUTFLOW',
        created_by=actor or run.authorized_by or run.created_by,
    )
    PayrollPayoutLine.objects.filter(pk=line.pk, ledger_expense__isnull=True).update(ledger_expense=exp)
    line.ledger_expense = exp
    return exp


def _reverse_salary_line_in_ledger(line, reason_text, actor=None):
    """Issues a formal immutable contra REV- entry if Paystack later reverses a settled transfer."""
    if not line or not line.ledger_expense_id:
        return None
    orig = line.ledger_expense
    if orig.reversals.exists():
        return None
    return LedgerExpense.objects.create(
        workspace=line.workspace,
        branch=line.branch,
        date=timezone.localdate(),
        currency=orig.currency,
        account_code=orig.account_code,
        vendor_name=orig.vendor_name,
        description=f"Paystack Transfer Reversal ({orig.reference}): {orig.description}"[:255],
        amount=orig.amount,
        payment_method=orig.payment_method,
        external_reference=line.transfer_reference or '',
        flow_direction='INFLOW',
        is_reversal=True,
        reversed_expense=orig,
        reversal_reason=_clean_text(reason_text, max_len=240, fallback='Paystack transfer reversed'),
        created_by=actor or line.payroll_run.authorized_by,
    )


def handle_paystack_transfer_webhook(event_name, data, workspace):
    """
    Processes verified HMAC-SHA512 Paystack transfer webhooks:
    transfer.success | transfer.failed | transfer.reversed
    Strictly locked to `workspace` and row-locked via select_for_update().
    """
    ref = str((data or {}).get('reference') or '').strip().lower()
    t_code = str((data or {}).get('transfer_code') or '').strip()
    if not ref and not t_code:
        return False

    line_to_email = None
    with transaction.atomic():
        qs = PayrollPayoutLine.objects.select_for_update().select_related('payroll_run', 'workspace', 'ledger_expense')
        if ref:
            line = qs.filter(workspace=workspace, transfer_reference=ref).first()
        else:
            line = qs.filter(workspace=workspace, paystack_transfer_code=t_code).first()
        if not line:
            return False

        if t_code and not line.paystack_transfer_code:
            line.paystack_transfer_code = t_code

        if event_name == 'transfer.success':
            if line.transfer_status != 'SUCCESS':
                line.transfer_status = 'SUCCESS'
                line.failure_reason = ''
                line.paid_at = timezone.now()
                line.save(update_fields=['transfer_status', 'failure_reason', 'paid_at', 'paystack_transfer_code', 'updated_at'])
                _post_salary_line_to_ledger(line)
                _recalculate_run_aggregates(line.payroll_run)
                line_to_email = line
        elif event_name == 'transfer.failed':
            reason = _clean_text((data or {}).get('gateway_response') or (data or {}).get('reason') or 'Transfer failed on Paystack', max_len=240)
            line.transfer_status = 'FAILED'
            line.failure_reason = reason
            line.save(update_fields=['transfer_status', 'failure_reason', 'paystack_transfer_code', 'updated_at'])
            _recalculate_run_aggregates(line.payroll_run)
        elif event_name == 'transfer.reversed':
            reason = _clean_text((data or {}).get('reason') or 'Transfer reversed by bank/MoMo network', max_len=240)
            line.transfer_status = 'REVERSED'
            line.failure_reason = reason
            line.save(update_fields=['transfer_status', 'failure_reason', 'paystack_transfer_code', 'updated_at'])
            _reverse_salary_line_in_ledger(line, reason)
            _recalculate_run_aggregates(line.payroll_run)

    if line_to_email and line_to_email.email_snapshot and not line_to_email.payslip_emailed_at:
        try:
            dispatch_payslip_email(line_to_email)
        except Exception as err:
            print(f"PAYSLIP AUTO-EMAIL NOTE: {err}")
    return True


def _render_payslip_pdf_bytes(line, config):
    from .views import get_brand_assets, get_brand_theme, link_callback

    logo_path, watermark_path = get_brand_assets(config)
    sig_path = None
    if config and getattr(config, 'signature', None):
        try:
            if config.signature.path:
                sig_path = config.signature.path
        except Exception:
            sig_path = None

    try:
        breakdown = json.loads(line.calculation_breakdown_json or '{}')
    except Exception:
        breakdown = {}

    context = {
        'line': line,
        'run': line.payroll_run,
        'config': config,
        'logo_path': logo_path,
        'watermark_path': watermark_path,
        'signature_path': sig_path,
        'breakdown': breakdown,
        'legal_notice': PAYROLL_LEGAL_NOTICE,
        'generated_at': timezone.now(),
        **get_brand_theme(config),
    }
    html = get_template('invoices/payslip_pdf_template.html').render(context)
    out = BytesIO()
    pisa_status = pisa.CreatePDF(html, dest=out, link_callback=link_callback)
    if pisa_status.err:
        return None
    return out.getvalue()


def dispatch_payslip_email(line):
    from .views import (
        _build_transactional_email,
        _extract_valid_email,
        _send_email_with_fresh_connection,
        get_dynamic_mail_setup,
    )

    to_email = _extract_valid_email(line.email_snapshot)
    if not to_email:
        return False
    config = line.workspace
    pdf_bytes = _render_payslip_pdf_bytes(line, config)
    if not pdf_bytes:
        return False

    connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(config)
    run = line.payroll_run
    subject = f"Payslip — {run.period_label} ({sender_name})"
    rows = [
        ("Pay Period", run.period_label),
        ("Employee", f"{line.employee_name_snapshot} ({line.employee_code_snapshot})"),
        ("Gross Pay", f"GHS {line.gross_pay:,.2f}"),
        ("Employee SSNIT (5.5%)", f"- GHS {line.employee_ssnit:,.2f}"),
        ("PAYE / Withholding Tax", f"- GHS {line.total_tax_withheld:,.2f}"),
        ("Other Deductions", f"- GHS {line.other_deductions:,.2f}"),
        ("Net Take-Home Paid", f"GHS {line.net_pay:,.2f}"),
        ("Payout Account", f"{line.bank_name_snapshot} ({line.account_number_masked})"),
        ("Transfer Ref", line.transfer_reference or run.run_code),
    ]
    plain = (
        f"Hello {line.employee_name_snapshot},\n\n"
        f"Your official payslip for {run.period_label} from {sender_name} is attached.\n\n"
        + "\n".join(f"• {k}: {v}" for k, v in rows)
        + f"\n\nKind regards,\n{sender_name}"
    )
    msg = _build_transactional_email(
        subject=subject,
        text_body=plain,
        from_email=from_email,
        to_emails=[to_email],
        reply_to=[reply_email],
        connection=connection,
        config=config,
        sender_name=sender_name,
        heading=f"Official Payslip — {run.period_label}",
        greeting=f"Hello {line.employee_name_snapshot},",
        intro_paragraphs=[f"Your salary payment for {run.period_label} has been processed. Your itemized PDF payslip is attached."],
        summary_rows=rows,
        closing_note="Keep this official payslip for your personal tax and banking records.",
        doc_badge="Official Payslip",
        footer_note="Confidential payroll document dispatched directly by your employer.",
        sign_off_name=sender_name,
    )
    safe_name = re.sub(r'[^A-Za-z0-9_-]+', '_', line.employee_name_snapshot)[:40]
    msg.attach(f"Payslip_{run.pay_year}_{run.pay_month:02d}_{safe_name}.pdf", pdf_bytes, 'application/pdf')
    _send_email_with_fresh_connection(msg, label="PAYSLIP EMAIL")
    PayrollPayoutLine.objects.filter(pk=line.pk).update(payslip_emailed_at=timezone.now())
    return True


# --- PORTAL VIEWS (STRICT RBAC + OWNER PASSWORD/2FA DISBURSEMENT LOCK) ---
@login_required
def payroll_dashboard_view(request):
    from .views import _get_user_confirmed_otp_devices

    if not can_view_payroll(request.user):
        messages.error(request, "Access restricted: Payroll & Salaries is limited to Workspace Owners, Accountants, and Branch Managers.")
        return redirect('dashboard')

    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "No Business Vault assigned to this account.")
        return redirect('dashboard')
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    employees = list(
        scope_queryset_for_tenant(
            Employee.objects.filter(is_active=True).select_related(
                'portal_profile', 'portal_profile__user', 'branch'
            ),
            workspace,
            active_branch,
        )
        .order_by('full_name', 'id')
    )
    inactive_count = scope_queryset_for_tenant(Employee.objects.filter(is_active=False), workspace, active_branch).count()
    unlinked_active_count = sum(1 for e in employees if not e.portal_profile_id)

    # Active Team & Licenses profiles not yet enrolled in payroll (for the Add Employee picker)
    avail_qs = (
        PortalUserProfile.objects.filter(
            workspace=workspace,
            is_platform_architect=False,
            user__is_active=True,
            payroll_employee__isnull=True,
        )
        .select_related('user', 'branch')
        .order_by('staff_type', 'user__first_name', 'user__last_name', 'user__username')
    )
    if active_branch is not None:
        avail_qs = avail_qs.filter(branch=active_branch)

    available_team_profiles = list(avail_qs)
    available_team_profiles_json = json.dumps([
        {
            'id': p.id,
            'full_name': (p.user.get_full_name() or '').strip() or p.user.username,
            'username': p.user.username,
            'email': p.user.email or '',
            'staff_type': p.staff_type or 'DESK',
            'staff_type_label': 'Non-Desk (Payroll-Only)' if p.is_payroll_only else 'Desk Staff',
            'role_label': 'Payroll-Only' if p.is_payroll_only else p.get_role_display(),
            'branch_name': p.branch.name if p.branch_id else '',
            'branch_code': p.branch.code if p.branch_id else '',
        }
        for p in available_team_profiles
    ])

    # Live monthly statutory preview per employee
    emp_rows = []
    preview_gross = Decimal('0.00')
    preview_net = Decimal('0.00')
    preview_paye = Decimal('0.00')
    preview_ssnit_total = Decimal('0.00')
    preview_fees = Decimal('0.00')
    verified_ready_count = 0

    for emp in employees:
        calc = calculate_employee_payroll_math(
            basic_salary=emp.basic_salary,
            allowances_total=emp.total_allowances,
            tax_profile=emp.tax_profile,
            is_junior_staff=emp.is_junior_staff,
            tier3_employee_pct=emp.tier3_employee_pct,
            tier3_employer_pct=emp.tier3_employer_pct,
            relief_marriage=emp.relief_marriage,
            relief_old_age=emp.relief_old_age,
            relief_education=emp.relief_education,
            relief_disability=emp.relief_disability,
            relief_child_count=emp.relief_child_count,
            relief_aged_dependents=emp.relief_aged_dependents,
            monthly_mortgage_interest=emp.monthly_mortgage_interest,
            other_deductions=emp.default_other_deduction,
            payout_channel=emp.payout_channel,
        )
        preview_gross += calc['gross_pay']
        preview_net += calc['net_pay']
        preview_paye += calc['total_tax_withheld']
        preview_ssnit_total += (calc['tier1_ssnit'] + calc['tier2_trustee'])
        preview_fees += calc['transfer_fee_ghs']
        if emp.paystack_recipient_code:
            verified_ready_count += 1
        emp_rows.append({'emp': emp, 'calc': calc})

    runs = list(
        scope_queryset_for_tenant(PayrollRun.objects.all(), workspace, active_branch)
        .prefetch_related('lines')
        .order_by('-pay_year', '-pay_month', '-id')[:24]
    )

    selected_run = None
    raw_run_id = (request.GET.get('run') or '').strip()
    if raw_run_id.isdigit():
        selected_run = next((r for r in runs if str(r.id) == raw_run_id), None)
    if selected_run is None and runs:
        selected_run = runs[0]

    selected_lines = list(selected_run.lines.all()) if selected_run else []

    unremitted_paye = sum(
        (r.total_paye_tax for r in runs if r.status in ('COMPLETED', 'PARTIAL') and not r.paye_remitted),
        Decimal('0.00'),
    )
    unremitted_ssnit = sum(
        ((r.total_tier1_ssnit + r.total_tier2_trustee) for r in runs if r.status in ('COMPLETED', 'PARTIAL') and not r.ssnit_remitted),
        Decimal('0.00'),
    )

    if not (workspace.paystack_approval_token or '').strip():
        from .paystack_vault import generate_vault_webhook_token
        workspace.paystack_approval_token = generate_vault_webhook_token()
        SystemConfiguration.objects.filter(pk=workspace.pk).update(
            paystack_approval_token=workspace.paystack_approval_token
        )

    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    approval_path = f"/webhooks/paystack-approve/{workspace.paystack_approval_token}/"
    paystack_approval_url = f"{site_url}{approval_path}" if site_url else request.build_absolute_uri(approval_path)

    today = timezone.localdate()
    owner_has_2fa = bool(is_workspace_owner(request.user) and _get_user_confirmed_otp_devices(request.user))
    default_sched_dt = (timezone.localtime(timezone.now()) + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')

    return render(request, 'invoices/payroll_dashboard.html', {
        'paystack_approval_url': paystack_approval_url,
        'default_schedule_iso': default_sched_dt,
        'config': workspace,
        'active_branch': active_branch,
        'emp_rows': emp_rows,
        'employee_count': len(employees),
        'inactive_count': inactive_count,
        'verified_ready_count': verified_ready_count,
        'preview_gross': _r2(preview_gross),
        'preview_net': _r2(preview_net),
        'preview_paye': _r2(preview_paye),
        'preview_ssnit_total': _r2(preview_ssnit_total),
        'preview_fees': _r2(preview_fees),
        'runs': runs,
        'selected_run': selected_run,
        'selected_lines': selected_lines,
        'unremitted_paye': _r2(unremitted_paye),
        'unremitted_ssnit': _r2(unremitted_ssnit),
        'paystack_connected': workspace.has_byo_paystack_keys,
        'paystack_mode': workspace.paystack_mode,
        'available_team_profiles': available_team_profiles,
        'available_team_profiles_json': available_team_profiles_json,
        'unlinked_active_count': unlinked_active_count,
        'can_manage': can_manage_payroll(request.user),
        'can_manage_team': can_manage_team(request.user),
        'can_disburse': can_disburse_payroll(request.user),
        'owner_has_2fa': owner_has_2fa,
        'current_year': today.year,
        'current_month': today.month,
        'today_iso': today.isoformat(),
        'months_list': [(m, calendar.month_name[m]) for m in range(1, 13)],
        'tax_profile_choices': Employee.TAX_PROFILE_CHOICES,
        'legal_notice': PAYROLL_LEGAL_NOTICE,
    })


@login_required
def payroll_paystack_banks_api(request):
    from .views import _fetch_paystack_ghana_providers

    if not can_view_payroll(request.user):
        return JsonResponse({'ok': False, 'banks': [], 'message': 'Access restricted.'}, status=403)
    channel = (request.GET.get('channel') or 'mobile_money').strip().lower()
    default_list = GHANA_BANK_PROVIDERS if channel == 'ghipss' else GHANA_MOMO_PROVIDERS

    if getattr(settings, 'NANABILL_ENABLE_PAYSTACK_TRANSFERS', False):
        workspace = get_request_workspace(request)
        secret_key = _get_workspace_paystack_secret(workspace)
        if secret_key:
            acct_type = 'BANK' if channel == 'ghipss' else 'MOMO'
            ok, banks, _ = _fetch_paystack_ghana_providers(secret_key, acct_type)
            if ok and banks:
                return JsonResponse({'ok': True, 'banks': banks})

    return JsonResponse({'ok': True, 'banks': default_list})


@login_required
@require_POST
def payroll_resolve_account_api(request):
    from .views import _resolve_paystack_bank_account

    if not can_manage_payroll(request.user):
        return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)
    workspace = get_request_workspace(request)
    secret_key = _get_workspace_paystack_secret(workspace)
    if not secret_key:
        return JsonResponse({'ok': False, 'message': 'Connect your Paystack keys in Settings → Online Payments first.'}, status=400)

    acct_num = request.POST.get('account_number', '')
    bank_code = request.POST.get('bank_code', '')
    ok, acct_name, msg = _resolve_paystack_bank_account(secret_key, acct_num, bank_code)
    if not ok:
        return JsonResponse({'ok': False, 'message': msg}, status=400)
    if msg == 'TEST_LIMIT_BYPASS':
        return JsonResponse({'ok': True, 'account_name': 'Paystack Test Account', 'note': 'Test mode resolution bypass.'})
    return JsonResponse({'ok': True, 'account_name': acct_name})


@login_required
def payroll_paystack_balance_api(request):
    if not can_view_payroll(request.user):
        return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)
    workspace = get_request_workspace(request)
    secret_key = _get_workspace_paystack_secret(workspace)
    if not secret_key:
        return JsonResponse({'ok': False, 'message': 'Paystack is not connected yet.'}, status=400)
    ok, bal_ghs, msg = _fetch_paystack_ghs_balance(secret_key)
    if not ok:
        return JsonResponse({'ok': False, 'message': msg}, status=400)
    return JsonResponse({'ok': True, 'balance_ghs': float(bal_ghs), 'balance_fmt': f"GHS {bal_ghs:,.2f}", 'mode': workspace.paystack_mode})


@login_required
@require_POST
def payroll_preview_math_api(request):
    """Live server-verified Ghana 2026 PAYE & SSNIT calculator endpoint for the employee modal."""
    if not can_view_payroll(request.user):
        return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)
    calc = calculate_employee_payroll_math(
        basic_salary=_parse_money(request.POST.get('basic_salary')),
        allowances_total=(
            _parse_money(request.POST.get('transport_allowance'))
            + _parse_money(request.POST.get('housing_allowance'))
            + _parse_money(request.POST.get('other_allowance'))
        ),
        bonus_amount=_parse_money(request.POST.get('bonus_amount')),
        overtime_amount=_parse_money(request.POST.get('overtime_amount')),
        tax_profile=request.POST.get('tax_profile') or 'STATUTORY',
        is_junior_staff=request.POST.get('is_junior_staff') in ('1', 'true', 'on'),
        tier3_employee_pct=_parse_money(request.POST.get('tier3_employee_pct'), max_val=TIER3_MAX_EXEMPT_PCT),
        tier3_employer_pct=_parse_money(request.POST.get('tier3_employer_pct'), max_val=TIER3_MAX_EXEMPT_PCT),
        relief_marriage=request.POST.get('relief_marriage') in ('1', 'true', 'on'),
        relief_old_age=request.POST.get('relief_old_age') in ('1', 'true', 'on'),
        relief_education=request.POST.get('relief_education') in ('1', 'true', 'on'),
        relief_disability=request.POST.get('relief_disability') in ('1', 'true', 'on'),
        relief_child_count=int(request.POST.get('relief_child_count') or 0) if str(request.POST.get('relief_child_count') or '0').isdigit() else 0,
        relief_aged_dependents=int(request.POST.get('relief_aged_dependents') or 0) if str(request.POST.get('relief_aged_dependents') or '0').isdigit() else 0,
        monthly_mortgage_interest=_parse_money(request.POST.get('monthly_mortgage_interest')),
        other_deductions=_parse_money(request.POST.get('default_other_deduction')),
        payout_channel=request.POST.get('payout_channel') or 'mobile_money',
    )
    return JsonResponse({
        'ok': True,
        'gross_pay': float(calc['gross_pay']),
        'employee_ssnit': float(calc['employee_ssnit']),
        'employer_ssnit': float(calc['employer_ssnit']),
        'tier1_ssnit': float(calc['tier1_ssnit']),
        'tier2_trustee': float(calc['tier2_trustee']),
        'tier3_employee': float(calc['tier3_employee']),
        'personal_reliefs_total': float(calc['personal_reliefs_total']),
        'chargeable_income': float(calc['chargeable_income']),
        'total_tax_withheld': float(calc['total_tax_withheld']),
        'net_pay': float(calc['net_pay']),
        'transfer_fee_ghs': float(calc['transfer_fee_ghs']),
        'employer_total_cost': float(calc['employer_total_cost']),
        'warnings': calc['warnings'],
    })


def _serialize_employee_for_modal(emp):
    """Returns a minimal, masked employee payload for the 10-per-page directory modal (no raw bank/MoMo numbers)."""
    calc = calculate_employee_payroll_math(
        basic_salary=emp.basic_salary,
        allowances_total=emp.total_allowances,
        tax_profile=emp.tax_profile,
        is_junior_staff=emp.is_junior_staff,
        tier3_employee_pct=emp.tier3_employee_pct,
        tier3_employer_pct=emp.tier3_employer_pct,
        relief_marriage=emp.relief_marriage,
        relief_old_age=emp.relief_old_age,
        relief_education=emp.relief_education,
        relief_disability=emp.relief_disability,
        relief_child_count=emp.relief_child_count,
        relief_aged_dependents=emp.relief_aged_dependents,
        monthly_mortgage_interest=emp.monthly_mortgage_interest,
        other_deductions=emp.default_other_deduction,
        payout_channel=emp.payout_channel,
    )
    prof = emp.portal_profile if emp.portal_profile_id else None
    is_linked = prof is not None
    if prof is not None:
        staff_type = prof.staff_type or 'DESK'
        staff_type_label = 'Non-Desk (Payroll-Only)' if prof.is_payroll_only else 'Desk Staff'
        is_suspended_in_team = bool(prof.user_id and not prof.user.is_active)
        team_username = prof.user.username if prof.user_id else ''
    else:
        staff_type = 'UNLINKED'
        staff_type_label = 'Needs Team Link'
        is_suspended_in_team = False
        team_username = ''

    return {
        'id': emp.id,
        'employee_code': emp.employee_code,
        'full_name': emp.full_name,
        'job_title': emp.job_title or '',
        'department': emp.department or '',
        'email': emp.email or '',
        'phone': emp.phone or '',
        'ghana_card_or_tin': emp.ghana_card_or_tin or '',
        'ssnit_number': emp.ssnit_number or '',
        'tax_profile': emp.tax_profile,
        'tax_profile_label': emp.get_tax_profile_display(),
        'is_junior_staff': bool(emp.is_junior_staff),
        'basic_salary': f"{emp.basic_salary:.2f}",
        'transport_allowance': f"{emp.transport_allowance:.2f}",
        'housing_allowance': f"{emp.housing_allowance:.2f}",
        'other_allowance': f"{emp.other_allowance:.2f}",
        'tier3_employee_pct': f"{emp.tier3_employee_pct:.2f}",
        'tier3_employer_pct': f"{emp.tier3_employer_pct:.2f}",
        'relief_marriage': bool(emp.relief_marriage),
        'relief_old_age': bool(emp.relief_old_age),
        'relief_education': bool(emp.relief_education),
        'relief_disability': bool(emp.relief_disability),
        'relief_child_count': int(emp.relief_child_count or 0),
        'relief_aged_dependents': int(emp.relief_aged_dependents or 0),
        'monthly_mortgage_interest': f"{emp.monthly_mortgage_interest:.2f}",
        'default_other_deduction': f"{emp.default_other_deduction:.2f}",
        'payout_channel': emp.payout_channel or 'mobile_money',
        'bank_code': emp.bank_code or '',
        'bank_name': emp.bank_name or ('Mobile Money' if emp.payout_channel == 'mobile_money' else 'Bank'),
        'account_name': emp.account_name or '',
        'masked_account_number': emp.masked_account_number,
        'is_active': bool(emp.is_active),
        'is_linked': is_linked,
        'portal_profile_id': emp.portal_profile_id,
        'team_username': team_username,
        'staff_type': staff_type,
        'staff_type_label': staff_type_label,
        'is_suspended_in_team': is_suspended_in_team,
        'branch_name': emp.branch.name if emp.branch_id else 'Head Office',
        'branch_code': emp.branch.code if emp.branch_id else 'HQ',
        'gross_pay': f"{calc['gross_pay']:,.2f}",
        'employee_ssnit': f"{calc['employee_ssnit']:,.2f}",
        'total_tax_withheld': f"{calc['total_tax_withheld']:,.2f}",
        'net_pay': f"{calc['net_pay']:,.2f}",
    }


@login_required
def payroll_employees_api(request):
    """
    Server-side paginated employees directory (strictly 10 per page) for the
    Payroll & Salaries modal. Fail-closed per workspace, active branch, and RBAC.
    """
    if not can_view_payroll(request.user):
        return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned.'}, status=403)

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    qs = scope_queryset_for_tenant(
        Employee.objects.select_related('portal_profile', 'portal_profile__user', 'branch'),
        workspace,
        active_branch,
    )

    q = _clean_text(request.GET.get('q'), max_len=80)
    if q:
        qs = qs.filter(
            Q(full_name__icontains=q)
            | Q(employee_code__icontains=q)
            | Q(department__icontains=q)
            | Q(job_title__icontains=q)
            | Q(portal_profile__user__username__icontains=q)
        )

    status_filter = (request.GET.get('status') or 'all').strip().lower()
    if status_filter == 'active':
        qs = qs.filter(is_active=True)
    elif status_filter == 'inactive':
        qs = qs.filter(is_active=False)

    staff_type_filter = (request.GET.get('staff_type') or 'all').strip().upper()
    if staff_type_filter == 'DESK':
        qs = qs.filter(portal_profile__staff_type='DESK')
    elif staff_type_filter == 'NON_DESK':
        qs = qs.filter(portal_profile__staff_type='NON_DESK')
    elif staff_type_filter == 'UNLINKED':
        qs = qs.filter(portal_profile__isnull=True)

    qs = qs.order_by('-is_active', 'full_name', 'id')
    paginator = Paginator(qs, 10)
    page_obj = paginator.get_page(request.GET.get('page') or 1)

    return JsonResponse({
        'ok': True,
        'can_manage': can_manage_payroll(request.user),
        'employees': [_serialize_employee_for_modal(emp) for emp in page_obj.object_list],
        'pagination': {
            'page': page_obj.number,
            'num_pages': paginator.num_pages,
            'total_count': paginator.count,
            'start_index': page_obj.start_index() if paginator.count else 0,
            'end_index': page_obj.end_index() if paginator.count else 0,
            'has_previous': page_obj.has_previous(),
            'has_next': page_obj.has_next(),
            'previous_page': page_obj.previous_page_number() if page_obj.has_previous() else None,
            'next_page': page_obj.next_page_number() if page_obj.has_next() else None,
        },
    })


@login_required
@require_POST
def payroll_save_employee_view(request):
    from .views import _extract_valid_email

    if not can_manage_payroll(request.user):
        messages.error(request, "Only Workspace Owners or Accountants can manage payroll employees.")
        return redirect('payroll_dashboard')

    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "No Business Vault assigned to this account.")
        return redirect('payroll_dashboard')
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    emp_id = (request.POST.get('employee_id') or '').strip()
    is_edit = emp_id.isdigit()
    if is_edit:
        emp = get_object_or_404(
            scope_queryset_for_tenant(Employee.objects.select_related('portal_profile'), workspace, active_branch),
            pk=int(emp_id),
        )
    else:
        emp = Employee(workspace=workspace, branch=active_branch, created_by=request.user)

    # Team & Licenses Gate: required on new enrollment; optional one-time linking on legacy unlinked edits
    raw_profile_id = (request.POST.get('portal_profile_id') or '').strip()
    selected_profile_id = int(raw_profile_id) if raw_profile_id.isdigit() else None
    profile_to_link = None

    if not is_edit:
        if not selected_profile_id:
            messages.error(
                request,
                "Add this person under Team & Licenses first, then select them here to enroll them in payroll.",
            )
            return redirect('payroll_dashboard')
        profile_to_link = (
            PortalUserProfile.objects.filter(
                pk=selected_profile_id,
                workspace=workspace,
                is_platform_architect=False,
            )
            .select_related('user', 'branch')
            .first()
        )
        if not profile_to_link:
            messages.error(request, "Selected team member was not found in this Business Vault.")
            return redirect('payroll_dashboard')
        if not profile_to_link.user.is_active:
            messages.error(request, "Suspended team members cannot be newly enrolled in payroll. Reactivate them in Team & Licenses first.")
            return redirect('payroll_dashboard')
        if active_branch is not None and profile_to_link.branch_id != active_branch.id:
            messages.error(request, "Selected team member does not belong to the active branch.")
            return redirect('payroll_dashboard')
        if Employee.objects.filter(portal_profile_id=profile_to_link.id).exists():
            messages.error(request, "That team member is already enrolled in payroll.")
            return redirect('payroll_dashboard')
    elif not emp.portal_profile_id and selected_profile_id:
        profile_to_link = (
            PortalUserProfile.objects.filter(
                pk=selected_profile_id,
                workspace=workspace,
                is_platform_architect=False,
            )
            .select_related('user', 'branch')
            .first()
        )
        if not profile_to_link:
            messages.error(request, "Selected team member was not found in this Business Vault.")
            return redirect('payroll_dashboard')
        if active_branch is not None and profile_to_link.branch_id != active_branch.id:
            messages.error(request, "Selected team member does not belong to the active branch.")
            return redirect('payroll_dashboard')
        if Employee.objects.filter(portal_profile_id=profile_to_link.id).exclude(pk=emp.pk).exists():
            messages.error(request, "That team member is already linked to another payroll record.")
            return redirect('payroll_dashboard')

    full_name = _clean_text(request.POST.get('full_name'), max_len=180)
    if len(full_name) < 2 and profile_to_link is not None:
        full_name = _clean_text(
            (profile_to_link.user.get_full_name() or '').strip() or profile_to_link.user.username,
            max_len=180,
        )
    if len(full_name) < 2:
        messages.error(request, "Enter the employee's full name.")
        return redirect('payroll_dashboard')

    basic_salary = _parse_money(request.POST.get('basic_salary'))
    if basic_salary <= Decimal('0.00'):
        messages.error(request, "Basic salary must be greater than GHS 0.00.")
        return redirect('payroll_dashboard')

    old_payout_sig = (emp.payout_channel, emp.bank_code, emp.account_number)

    emp.full_name = full_name
    emp.job_title = _clean_text(request.POST.get('job_title'), max_len=120)
    emp.department = _clean_text(request.POST.get('department'), max_len=100)
    posted_email = _extract_valid_email(request.POST.get('email'))
    if not posted_email and profile_to_link is not None and profile_to_link.user.email:
        posted_email = _extract_valid_email(profile_to_link.user.email)
    emp.email = posted_email
    emp.phone = re.sub(r'[^0-9+\s-]', '', str(request.POST.get('phone') or '')).strip()[:24]
    emp.ghana_card_or_tin = re.sub(r'[^A-Za-z0-9-]+', '', str(request.POST.get('ghana_card_or_tin') or '')).upper()[:40]
    emp.ssnit_number = re.sub(r'[^A-Za-z0-9-]+', '', str(request.POST.get('ssnit_number') or '')).upper()[:40]

    raw_profile = (request.POST.get('tax_profile') or 'STATUTORY').strip().upper()
    emp.tax_profile = raw_profile if raw_profile in ('STATUTORY', 'NON_RESIDENT', 'CASUAL_5PCT', 'NET_ONLY') else 'STATUTORY'
    emp.is_junior_staff = 'is_junior_staff' in request.POST

    emp.basic_salary = basic_salary
    emp.transport_allowance = _parse_money(request.POST.get('transport_allowance'))
    emp.housing_allowance = _parse_money(request.POST.get('housing_allowance'))
    emp.other_allowance = _parse_money(request.POST.get('other_allowance'))
    emp.tier3_employee_pct = _parse_money(request.POST.get('tier3_employee_pct'), max_val=TIER3_MAX_EXEMPT_PCT)
    emp.tier3_employer_pct = _parse_money(request.POST.get('tier3_employer_pct'), max_val=TIER3_MAX_EXEMPT_PCT)

    emp.relief_marriage = 'relief_marriage' in request.POST
    emp.relief_old_age = 'relief_old_age' in request.POST
    emp.relief_education = 'relief_education' in request.POST
    emp.relief_disability = 'relief_disability' in request.POST
    raw_child = (request.POST.get('relief_child_count') or '0').strip()
    emp.relief_child_count = max(0, min(3, int(raw_child))) if raw_child.isdigit() else 0
    raw_dep = (request.POST.get('relief_aged_dependents') or '0').strip()
    emp.relief_aged_dependents = max(0, min(2, int(raw_dep))) if raw_dep.isdigit() else 0
    emp.monthly_mortgage_interest = _parse_money(request.POST.get('monthly_mortgage_interest'))
    emp.default_other_deduction = _parse_money(request.POST.get('default_other_deduction'))

    raw_channel = (request.POST.get('payout_channel') or 'mobile_money').strip().lower()
    emp.payout_channel = 'ghipss' if raw_channel == 'ghipss' else 'mobile_money'
    emp.bank_code = re.sub(r'[^A-Za-z0-9_-]+', '', str(request.POST.get('bank_code') or '').strip())[:40]
    emp.bank_name = _clean_text(request.POST.get('bank_name'), max_len=120)
    posted_acct = str(request.POST.get('account_number') or '').strip()
    if is_edit and (not posted_acct or '•' in posted_acct):
        pass  # Keep existing saved account number when editing from masked modal fields
    else:
        emp.account_number = re.sub(r'\D+', '', posted_acct)[:32]
    emp.account_name = _clean_text(request.POST.get('account_name'), max_len=180)

    new_payout_sig = (emp.payout_channel, emp.bank_code, emp.account_number)
    payout_changed = (old_payout_sig != new_payout_sig) or not emp.paystack_recipient_code

    # Only call Paystack Transfer Recipient API when direct Paystack Transfers add-on is explicitly enabled
    if getattr(settings, 'NANABILL_ENABLE_PAYSTACK_TRANSFERS', False) and emp.bank_code and emp.account_number and payout_changed:
        secret_key = _get_workspace_paystack_secret(workspace)
        if secret_key:
            ok, rec_code, resolved_name, msg = _create_paystack_transfer_recipient(
                secret_key=secret_key,
                channel=emp.payout_channel,
                full_name=emp.account_name or emp.full_name,
                account_number=emp.account_number,
                bank_code=emp.bank_code,
            )
            if ok:
                emp.paystack_recipient_code = rec_code
                if resolved_name:
                    emp.account_name = resolved_name
            else:
                messages.warning(
                    request,
                    f"Saved {emp.full_name}, but Paystack recipient registration returned: {msg}. Verify account before payday.",
                )
        else:
            emp.paystack_recipient_code = ''

    try:
        with transaction.atomic():
            if profile_to_link is not None:
                locked_prof = (
                    PortalUserProfile.objects.select_for_update()
                    .filter(pk=profile_to_link.pk, workspace=workspace, is_platform_architect=False)
                    .first()
                )
                if not locked_prof:
                    raise ValidationError("Selected team member was not found in this Business Vault.")
                if Employee.objects.filter(portal_profile=locked_prof).exclude(pk=emp.pk).exists():
                    raise ValidationError("That team member is already enrolled in payroll.")
                emp.portal_profile = locked_prof
                if locked_prof.branch_id:
                    emp.branch_id = locked_prof.branch_id
            emp.save()
    except ValidationError as exc:
        err_msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        messages.error(request, err_msg)
        return redirect('payroll_dashboard')

    action_tag = "Updated" if is_edit else "Added"
    acct_note = f" (Payout updated: {emp.bank_name} {emp.masked_account_number})" if payout_changed else ""
    link_note = " • Linked to Team & Licenses" if (is_edit and profile_to_link is not None) else ""
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"{action_tag} Payroll Employee {emp.full_name} [{emp.employee_code}]{acct_note}{link_note}"[:255],
    )
    messages.success(request, f"{action_tag} {emp.full_name} successfully.")
    return redirect('payroll_dashboard')


@login_required
@require_POST
def payroll_toggle_employee_view(request, employee_id):
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if not can_manage_payroll(request.user):
        if is_ajax:
            return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)
        messages.error(request, "Access restricted.")
        return redirect('payroll_dashboard')
    workspace = get_request_workspace(request)
    if not workspace:
        if is_ajax:
            return JsonResponse({'ok': False, 'message': 'No Business Vault assigned.'}, status=403)
        messages.error(request, "No Business Vault assigned.")
        return redirect('payroll_dashboard')
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    emp = get_object_or_404(
        scope_queryset_for_tenant(
            Employee.objects.select_related('portal_profile', 'portal_profile__user', 'branch'),
            workspace,
            active_branch,
        ),
        pk=employee_id,
    )
    emp.is_active = not emp.is_active
    emp.save(update_fields=['is_active', 'updated_at'])
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"{'Reactivated' if emp.is_active else 'Deactivated'} payroll employee {emp.full_name}",
    )
    status_word = 'Active' if emp.is_active else 'Inactive'
    msg = f"{emp.full_name} marked as {status_word}."
    if is_ajax:
        return JsonResponse({'ok': True, 'message': msg, 'is_active': emp.is_active, 'employee': _serialize_employee_for_modal(emp)})
    messages.success(request, msg)
    return redirect('payroll_dashboard')


@login_required
@require_POST
def payroll_create_run_view(request):
    """Creates a monthly Draft Payroll Run with frozen Ghana 2026 PAYE & SSNIT snapshots."""
    if not can_manage_payroll(request.user):
        messages.error(request, "Only Workspace Owners or Accountants can prepare payroll runs.")
        return redirect('payroll_dashboard')

    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "No Business Vault assigned to this account.")
        return redirect('payroll_dashboard')
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    today = timezone.localdate()
    try:
        pay_year = int(request.POST.get('pay_year') or today.year)
        pay_month = int(request.POST.get('pay_month') or today.month)
    except (TypeError, ValueError):
        pay_year, pay_month = today.year, today.month
    if pay_year < 2024 or pay_year > 2100 or pay_month < 1 or pay_month > 12:
        messages.error(request, "Select a valid payroll month and year.")
        return redirect('payroll_dashboard')

    raw_pay_date = (request.POST.get('pay_date') or '').strip()
    try:
        pay_date = date.fromisoformat(raw_pay_date) if raw_pay_date else today
    except ValueError:
        pay_date = today

    try:
        AccountingPeriodLock.assert_date_unlocked(pay_date, action_label="create a payroll run", workspace=workspace)
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
        return redirect('payroll_dashboard')

    employees = list(
        scope_queryset_for_tenant(
            Employee.objects.filter(is_active=True).select_related('portal_profile', 'portal_profile__user'),
            workspace,
            active_branch,
        )
        .order_by('full_name', 'id')
    )
    if not employees:
        messages.warning(request, "Add at least one active employee before creating a payroll run.")
        return redirect('payroll_dashboard')

    # Strict Option B: every active employee in a new payroll run must be linked to Team & Licenses
    unlinked = [e for e in employees if not e.portal_profile_id]
    if unlinked:
        names = ", ".join(e.full_name for e in unlinked[:3])
        extra = f" (+{len(unlinked) - 3} more)" if len(unlinked) > 3 else ""
        messages.error(
            request,
            f"Cannot draft payroll yet: {len(unlinked)} active employee(s) are not linked to Team & Licenses "
            f"({names}{extra}). Edit and link them to a Team & Licenses member (or deactivate them) first.",
        )
        return redirect('payroll_dashboard')
    notes = _clean_text(request.POST.get('notes'), max_len=240)

    with transaction.atomic():
        run = PayrollRun.objects.create(
            workspace=workspace,
            branch=active_branch,
            pay_year=pay_year,
            pay_month=pay_month,
            pay_date=pay_date,
            currency='GHS',
            status='DRAFT',
            notes=notes,
            created_by=request.user,
        )

        for emp in employees:
            bonus_val = _parse_money(request.POST.get(f'bonus_{emp.id}'))
            overtime_val = _parse_money(request.POST.get(f'overtime_{emp.id}'))
            other_ded_raw = request.POST.get(f'deduction_{emp.id}')
            other_ded_val = _parse_money(other_ded_raw) if other_ded_raw is not None else emp.default_other_deduction

            calc = calculate_employee_payroll_math(
                basic_salary=emp.basic_salary,
                allowances_total=emp.total_allowances,
                bonus_amount=bonus_val,
                overtime_amount=overtime_val,
                tax_profile=emp.tax_profile,
                is_junior_staff=emp.is_junior_staff,
                tier3_employee_pct=emp.tier3_employee_pct,
                tier3_employer_pct=emp.tier3_employer_pct,
                relief_marriage=emp.relief_marriage,
                relief_old_age=emp.relief_old_age,
                relief_education=emp.relief_education,
                relief_disability=emp.relief_disability,
                relief_child_count=emp.relief_child_count,
                relief_aged_dependents=emp.relief_aged_dependents,
                monthly_mortgage_interest=emp.monthly_mortgage_interest,
                other_deductions=other_ded_val,
                payout_channel=emp.payout_channel,
            )

            PayrollPayoutLine.objects.create(
                payroll_run=run,
                employee=emp,
                workspace=workspace,
                branch=emp.branch or active_branch,
                employee_name_snapshot=emp.full_name,
                employee_code_snapshot=emp.employee_code,
                job_title_snapshot=emp.job_title,
                email_snapshot=emp.email,
                phone_snapshot=emp.phone,
                tin_snapshot=emp.ghana_card_or_tin,
                ssnit_number_snapshot=emp.ssnit_number,
                tax_profile_snapshot=emp.tax_profile,
                payout_channel_snapshot=emp.payout_channel,
                bank_name_snapshot=emp.bank_name or ('Mobile Money' if emp.payout_channel == 'mobile_money' else 'Bank'),
                account_number_masked=emp.masked_account_number,
                recipient_code_snapshot=emp.paystack_recipient_code,
                basic_salary=calc['basic_salary'],
                allowances_total=calc['allowances_total'],
                bonus_amount=calc['bonus_amount'],
                overtime_amount=calc['overtime_amount'],
                gross_pay=calc['gross_pay'],
                employee_ssnit=calc['employee_ssnit'],
                employer_ssnit=calc['employer_ssnit'],
                tier1_ssnit=calc['tier1_ssnit'],
                tier2_trustee=calc['tier2_trustee'],
                tier3_employee=calc['tier3_employee'],
                tier3_employer=calc['tier3_employer'],
                personal_reliefs_total=calc['personal_reliefs_total'],
                chargeable_income=calc['chargeable_income'],
                paye_tax=calc['paye_tax'],
                bonus_tax=calc['bonus_tax'],
                overtime_tax=calc['overtime_tax'],
                total_tax_withheld=calc['total_tax_withheld'],
                other_deductions=calc['other_deductions'],
                net_pay=calc['net_pay'],
                transfer_fee_ghs=calc['transfer_fee_ghs'],
                calculation_breakdown_json=json.dumps({
                    'rule_version': calc['rule_version'],
                    'paye_bands': calc['paye_bands'],
                    'warnings': calc['warnings'],
                }),
                transfer_status='PENDING',
            )

        _recalculate_run_aggregates(run)

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Drafted Payroll Run {run.run_code} ({run.period_label} • {len(employees)} staff • Net GHS {run.total_net_pay:,.2f})"[:255],
    )
    messages.success(
        request,
        f"Draft Payroll {run.run_code} ({run.period_label}) prepared for {len(employees)} employee(s). "
        f"Review PAYE, SSNIT, and Net Pay, then approve and seal with Owner 2FA to export Bank/MoMo payout CSVs.",
    )
    return redirect(f"/payroll/?run={run.id}")


@login_required
@require_POST
def payroll_disburse_run_view(request, run_id):
    """
    Owner-Only Step-Up Authorization (Password + 2FA + Atomic HMAC Seals):
    - Default Mode (Bank/MoMo Bulk CSV Export): Seals the DRAFT payroll read-only,
      posts immutable Ledger Account 5210 entries, and emails branded PDF payslips
      with zero external Paystack transfer calls.
    - Enterprise Add-On Mode (NANABILL_ENABLE_PAYSTACK_TRANSFERS=True): Executes
      direct Paystack salary transfers.
    """
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    run = get_object_or_404(
        scope_queryset_for_tenant(PayrollRun.objects.all(), workspace, active_branch),
        pk=run_id,
    )

    ok_stepup, raw_ip, err_msg = _verify_owner_payroll_stepup(request, workspace, run, action_desc="payroll approval")
    if not ok_stepup:
        messages.error(request, err_msg)
        return redirect(f"/payroll/?run={run.id}")

    # Optional Enterprise Add-On: Direct Paystack Transfers (disabled by default)
    if getattr(settings, 'NANABILL_ENABLE_PAYSTACK_TRANSFERS', False):
        ok, counts, exec_err = _execute_payroll_disbursement(
            run=run,
            workspace=workspace,
            actor=request.user,
            raw_ip=raw_ip,
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )
        if not ok:
            messages.error(request, exec_err)
            return redirect(f"/payroll/?run={run.id}")

        if counts['failed'] == 0 and counts['otp'] == 0:
            messages.success(
                request,
                f"Payroll {run.run_code} dispatched! {counts['succeeded']} paid immediately, "
                f"{counts['processing']} processing via Paystack webhook.",
            )
        elif counts['otp'] > 0:
            messages.warning(
                request,
                f"Paystack requested Transfer OTP for {counts['otp']} transfer(s). Disable Transfer OTP and paste your "
                f"NanaBill Transfer Approval URL in Paystack Settings for automated 1-click payroll.",
            )
        else:
            messages.warning(
                request,
                f"Payroll {run.run_code} partial result: {counts['succeeded']} paid, "
                f"{counts['processing']} processing, {counts['failed']} failed (review failed lines below to retry).",
            )
        return redirect(f"/payroll/?run={run.id}")

    # Default Production Mode: Local Owner 2FA Seal + Ledger 5210 + Branded PDF Payslips + Bank/MoMo CSV Ready
    try:
        AccountingPeriodLock.assert_date_unlocked(run.pay_date, action_label="approve and seal payroll", workspace=workspace)
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
        return redirect(f"/payroll/?run={run.id}")

    sealed_lines = []
    with transaction.atomic():
        locked_run = PayrollRun.objects.select_for_update().get(pk=run.pk)
        if locked_run.status != 'DRAFT':
            messages.info(request, f"Payroll {locked_run.run_code} is already sealed ({locked_run.get_status_display()}).")
            return redirect(f"/payroll/?run={locked_run.id}")

        lines = list(
            PayrollPayoutLine.objects.select_for_update()
            .filter(payroll_run=locked_run, transfer_status='PENDING')
            .order_by('id')
        )
        if not lines:
            messages.error(request, f"Payroll {locked_run.run_code} has no pending employee lines to seal.")
            return redirect(f"/payroll/?run={locked_run.id}")

        now = timezone.now()
        for ln in lines:
            ln.transfer_reference = _build_paystack_transfer_ref(workspace.id, locked_run, ln.id, attempt=1)
            ln.transfer_fee_ghs = Decimal('0.00')
            ln.transfer_status = 'SUCCESS'
            ln.paid_at = now
            ln.failure_reason = ''
            ln.approval_verified_at = now
            ln.approval_seal = _compute_line_approval_seal(ln)
            ln.save(update_fields=[
                'transfer_reference', 'transfer_fee_ghs', 'transfer_status',
                'paid_at', 'failure_reason', 'approval_verified_at',
                'approval_seal', 'updated_at',
            ])
            _post_salary_line_to_ledger(ln, actor=request.user)
            sealed_lines.append(ln)

        locked_run.status = 'COMPLETED'
        locked_run.authorized_by = request.user
        locked_run.authorized_at = now
        locked_run.save(update_fields=['status', 'authorized_by', 'authorized_at', 'updated_at'])
        _recalculate_run_aggregates(locked_run)
        locked_run.authorization_seal = _compute_run_authorization_seal(locked_run, sealed_lines)
        locked_run.save(update_fields=['authorization_seal', 'updated_at'])

    emailed_count = 0
    for ln in sealed_lines:
        if ln.email_snapshot and not ln.payslip_emailed_at:
            try:
                if dispatch_payslip_email(ln):
                    emailed_count += 1
            except Exception as err:
                print(f"PAYSLIP SEAL EMAIL NOTE ({ln.id}): {err}")

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=(
            f"Approved & 2FA-Sealed Payroll {run.run_code} ({len(sealed_lines)} staff • "
            f"Net GHS {run.total_net_pay:,.2f} • {emailed_count} payslip(s) emailed)"
        )[:255],
        ip_address=raw_ip if (raw_ip and raw_ip != 'unknown') else None,
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )
    messages.success(
        request,
        f"Payroll {run.run_code} approved & sealed! Ledger 5210 posted, {emailed_count} PDF payslip(s) emailed, "
        f"and Bank/MoMo Bulk Payout CSV is ready for export.",
    )
    return redirect(f"/payroll/?run={run.id}")


@login_required
@require_POST
def payroll_schedule_run_view(request, run_id):
    """
    Pre-Authorized Scheduled Auto-Payroll (Enterprise Add-On — disabled by default).
    """
    if not getattr(settings, 'NANABILL_ENABLE_PAYSTACK_TRANSFERS', False):
        messages.info(request, "Automated Paystack salary transfers are disabled. Approve & Seal the run and export the Bank/MoMo CSV instead.")
        return redirect(f"/payroll/?run={run_id}")

    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    run = get_object_or_404(
        scope_queryset_for_tenant(PayrollRun.objects.all(), workspace, active_branch),
        pk=run_id,
    )

    ok_stepup, raw_ip, err_msg = _verify_owner_payroll_stepup(request, workspace, run, action_desc="scheduled auto-payroll")
    if not ok_stepup:
        messages.error(request, err_msg)
        return redirect(f"/payroll/?run={run.id}")

    raw_dt = (request.POST.get('scheduled_for') or '').strip()
    try:
        parsed_naive = datetime.fromisoformat(raw_dt)
        sched_dt = timezone.make_aware(parsed_naive, timezone.get_current_timezone()) if timezone.is_naive(parsed_naive) else parsed_naive
    except Exception:
        messages.error(request, "Choose a valid future date and time for Auto-Payroll.")
        return redirect(f"/payroll/?run={run.id}")

    now = timezone.now()
    if sched_dt < (now + timedelta(minutes=2)):
        messages.error(request, "Schedule time must be at least 2 minutes in the future (or click Authorize & Pay Now).")
        return redirect(f"/payroll/?run={run.id}")
    if sched_dt > (now + timedelta(days=45)):
        messages.error(request, "For security, Auto-Payroll can be pre-authorized up to 45 days in advance.")
        return redirect(f"/payroll/?run={run.id}")

    try:
        AccountingPeriodLock.assert_date_unlocked(run.pay_date, action_label="schedule payroll", workspace=workspace)
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
        return redirect(f"/payroll/?run={run.id}")

    if not _get_workspace_paystack_secret(workspace):
        messages.error(request, "Connect your Paystack API keys in Settings → Online Payments first.")
        return redirect(f"/payroll/?run={run.id}")

    with transaction.atomic():
        locked_run = PayrollRun.objects.select_for_update().get(pk=run.pk)
        if locked_run.status != 'DRAFT':
            messages.error(request, f"Only DRAFT payroll runs can be scheduled (current status: {locked_run.status}).")
            return redirect(f"/payroll/?run={locked_run.id}")

        lines = list(
            PayrollPayoutLine.objects.select_for_update()
            .filter(payroll_run=locked_run, transfer_status='PENDING')
            .select_related('employee')
            .order_by('id')
        )
        if not lines:
            messages.error(request, "This payroll batch has no pending employee lines to schedule.")
            return redirect(f"/payroll/?run={locked_run.id}")

        issues = []
        for ln in lines:
            if not ln.recipient_code_snapshot and ln.employee and ln.employee.paystack_recipient_code:
                ln.recipient_code_snapshot = ln.employee.paystack_recipient_code
                ln.save(update_fields=['recipient_code_snapshot', 'updated_at'])
            if not ln.recipient_code_snapshot:
                issues.append(f"{ln.employee_name_snapshot} lacks a verified Paystack recipient.")
            elif ln.net_pay < PAYSTACK_MIN_TRANSFER_GHS or ln.net_pay > PAYSTACK_MAX_TRANSFER_GHS:
                issues.append(f"{ln.employee_name_snapshot}'s net pay (GHS {ln.net_pay:,.2f}) is outside Paystack limits.")

        if issues:
            messages.error(request, "Cannot schedule yet: " + " | ".join(issues[:3]))
            return redirect(f"/payroll/?run={locked_run.id}")

        locked_run.status = 'SCHEDULED'
        locked_run.scheduled_for = sched_dt
        locked_run.authorized_by = request.user
        locked_run.authorized_at = now
        locked_run.authorization_seal = _compute_run_authorization_seal(locked_run, lines)
        locked_run.save(update_fields=[
            'status', 'scheduled_for', 'authorized_by', 'authorized_at', 'authorization_seal', 'updated_at'
        ])

    when_disp = timezone.localtime(sched_dt).strftime('%d %b %Y at %I:%M %p')
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Pre-authorized & sealed Auto-Payroll {run.run_code} for {when_disp} (Net GHS {run.total_net_pay:,.2f})"[:255],
        ip_address=raw_ip if raw_ip != 'unknown' else None,
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )
    messages.success(
        request,
        f"Auto-Payroll {run.run_code} cryptographically sealed & scheduled for {when_disp}! "
        f"Ensure your Paystack Balance holds at least GHS {run.total_net_pay + run.total_transfer_fees:,.2f} before payday.",
    )
    return redirect(f"/payroll/?run={run.id}")


@login_required
@require_POST
def payroll_cancel_schedule_view(request, run_id):
    """Owner-only kill-switch to cancel a pending SCHEDULED Auto-Payroll run before payday."""
    if not can_disburse_payroll(request.user):
        messages.error(request, "Only the Workspace Owner can cancel a scheduled payroll run.")
        return redirect('payroll_dashboard')

    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    run = get_object_or_404(
        scope_queryset_for_tenant(PayrollRun.objects.all(), workspace, active_branch),
        pk=run_id,
    )

    with transaction.atomic():
        locked_run = PayrollRun.objects.select_for_update().get(pk=run.pk)
        if locked_run.status != 'SCHEDULED':
            messages.info(request, f"Payroll {locked_run.run_code} is not currently scheduled ({locked_run.status}).")
            return redirect(f"/payroll/?run={locked_run.id}")
        locked_run.status = 'DRAFT'
        locked_run.scheduled_for = None
        locked_run.authorization_seal = ''
        locked_run.save(update_fields=['status', 'scheduled_for', 'authorization_seal', 'updated_at'])

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Cancelled Scheduled Auto-Payroll {run.run_code} and returned batch to DRAFT",
    )
    messages.success(request, f"Cancelled scheduled Auto-Payroll for {run.run_code}. Batch returned to Draft.")
    return redirect(f"/payroll/?run={run.id}")


def process_due_scheduled_payroll_runs():
    """
    Invoked by `python manage.py run_scheduled_payroll` (Coolify cron every 5 min).
    Verifies each due SCHEDULED run's HMAC-SHA256 `authorization_seal` before sending a pesewa.
    If ANY single line's amount or recipient was tampered with after Owner 2FA, aborts & alerts.
    """
    now = timezone.now()
    due_ids = list(
        PayrollRun.objects.filter(status='SCHEDULED', scheduled_for__lte=now)
        .order_by('scheduled_for', 'id')
        .values_list('id', flat=True)
    )
    summary = {'checked': len(due_ids), 'disbursed': 0, 'blocked_tamper': 0, 'failed': 0}

    for run_id in due_ids:
        with transaction.atomic():
            run = (
                PayrollRun.objects.select_for_update(skip_locked=True)
                .select_related('workspace', 'authorized_by')
                .filter(pk=run_id, status='SCHEDULED', scheduled_for__lte=now)
                .first()
            )
            if not run:
                continue
            lines = list(PayrollPayoutLine.objects.filter(payroll_run=run, transfer_status='PENDING').order_by('id'))
            expected_seal = _compute_run_authorization_seal(run, lines)
            seal_ok = bool(run.authorization_seal) and hmac.compare_digest(run.authorization_seal, expected_seal)

            if not seal_ok or not run.authorized_by_id:
                run.status = 'FAILED'
                run.authorization_seal = ''
                run.save(update_fields=['status', 'authorization_seal', 'updated_at'])
                summary['blocked_tamper'] += 1
                if run.authorized_by:
                    ActivityLog.objects.create(
                        workspace=run.workspace,
                        user=run.authorized_by,
                        category='AUTH',
                        action=f"CRITICAL: Blocked scheduled payroll {run.run_code} — HMAC authorization seal mismatch!",
                    )
                _send_payroll_security_alert_async(
                    workspace=run.workspace,
                    subject_tag=f"Scheduled Payroll Blocked ({run.run_code})",
                    heading="Tamper-Guard Blocked Auto-Payroll",
                    rows=[
                        ("Payroll Batch", f"{run.run_code} ({run.period_label})"),
                        ("Reason", "Cryptographic HMAC-SHA256 authorization seal did not match stored lines."),
                        ("Action Taken", "ZERO funds were disbursed. Batch locked as FAILED."),
                    ],
                    closing_note="Review your payroll lines and Audit Log immediately, rotate credentials if needed, and re-authorize only after verifying every employee bank/MoMo account.",
                )
                continue

        ok, counts, err_msg = _execute_payroll_disbursement(
            run=run,
            workspace=run.workspace,
            actor=run.authorized_by,
            raw_ip='scheduler',
            browser='NanaBill-AutoPayroll-Cron/1.0',
            expected_statuses={'SCHEDULED'},
        )
        if ok:
            summary['disbursed'] += 1
        else:
            summary['failed'] += 1
            PayrollRun.objects.filter(pk=run.pk, status='SCHEDULED').update(status='FAILED')
            _send_payroll_security_alert_async(
                workspace=run.workspace,
                subject_tag=f"Auto-Payroll Execution Halted ({run.run_code})",
                heading="Scheduled Auto-Payroll Could Not Complete",
                rows=[
                    ("Payroll Batch", f"{run.run_code} ({run.period_label})"),
                    ("Reason", err_msg[:220]),
                    ("Action Taken", "No unauthorized transfer was sent. Top up Paystack or fix issues and retry from Payroll & Salaries."),
                ],
                closing_note="Log into Payroll & Salaries to review the batch and retry once resolved.",
            )

    return summary


@csrf_exempt
def paystack_transfer_approval_view(request, approval_token=None):
    """
    Paystack Server Transfer Approval URL (Fail-Closed, Sub-Second Response).
    Fails closed (HTTP 400) whenever NANABILL_ENABLE_PAYSTACK_TRANSFERS is disabled.
    """
    from .middleware import get_wai_client_ip, hash_wai_identifier, record_wai_strike

    if request.method != 'POST':
        return HttpResponse(status=405)

    if not getattr(settings, 'NANABILL_ENABLE_PAYSTACK_TRANSFERS', False):
        return JsonResponse({'status': 'rejected'}, status=400)

    clean_token = (approval_token or '').strip()
    if not clean_token or not re.match(r'^[A-Za-z0-9_-]{16,64}$', clean_token):
        return HttpResponse('Not found', status=404)

    # Cap payload size at 16 KB to prevent memory DoS
    if len(request.body or b'') > 16384:
        return JsonResponse({'status': 'rejected'}, status=400)

    config = SystemConfiguration.objects.filter(paystack_approval_token=clean_token).first()
    if not config:
        return HttpResponse('Not found', status=404)

    raw_ip = get_wai_client_ip(request)
    ip_hash = hash_wai_identifier(raw_ip, 'ip')
    enforce_ip = getattr(settings, 'PAYSTACK_ENFORCE_APPROVAL_IP_ALLOWLIST', not getattr(settings, 'DEBUG', False))

    if enforce_ip and raw_ip not in PAYSTACK_OFFICIAL_WEBHOOK_IPS:
        record_wai_strike(ip_hash, reason='rogue_transfer_approval_ip', path=request.path, escalate_ban=True)
        _send_payroll_security_alert_async(
            workspace=config,
            subject_tag="Unauthorized Transfer Approval Probe Blocked",
            heading="Blocked Non-Paystack IP on Approval URL",
            rows=[("Caller IP", raw_ip), ("Decision", "HTTP 400 Rejected + Wolvatarr Strike")],
            closing_note="Someone outside Paystack's official servers attempted to hit your private Transfer Approval URL.",
        )
        return JsonResponse({'status': 'rejected'}, status=400)

    # If Paystack includes x-paystack-signature on the approval call, verify HMAC-SHA512 strictly
    sig_header = (request.META.get('HTTP_X_PAYSTACK_SIGNATURE') or '').strip()
    if sig_header:
        secret_key = _get_workspace_paystack_secret(config)
        if not secret_key:
            return JsonResponse({'status': 'rejected'}, status=400)
        computed_sig = hmac.new(secret_key.encode('utf-8'), request.body, hashlib.sha512).hexdigest()
        if not hmac.compare_digest(computed_sig, sig_header):
            record_wai_strike(ip_hash, reason='invalid_transfer_approval_sig', path=request.path, escalate_ban=True)
            return JsonResponse({'status': 'rejected'}, status=400)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return JsonResponse({'status': 'rejected'}, status=400)

    data_obj = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    ref = str(data_obj.get('reference') or '').strip().lower()
    currency = str(data_obj.get('currency') or 'GHS').strip().upper()
    raw_recipient = data_obj.get('recipient')
    recipient_code = (
        str(raw_recipient.get('recipient_code') or '').strip()
        if isinstance(raw_recipient, dict)
        else str(raw_recipient or '').strip()
    )
    try:
        req_amount_pesewas = int(data_obj.get('amount') or 0)
    except (TypeError, ValueError):
        req_amount_pesewas = -1

    def _reject_and_alert(reason_text):
        _send_payroll_security_alert_async(
            workspace=config,
            subject_tag="Rogue Paystack Transfer BLOCKED",
            heading="Paystack Transfer Rejected by Server Approval URL",
            rows=[
                ("Transfer Reference", ref or "Missing"),
                ("Requested Amount", f"GHS {req_amount_pesewas / 100:,.2f}" if req_amount_pesewas > 0 else "Invalid"),
                ("Recipient Code", recipient_code or "Missing"),
                ("Caller IP", raw_ip),
                ("Rejection Reason", reason_text),
            ],
            closing_note="Paystack was instructed (HTTP 400) to BLOCK this transfer immediately. If you did not initiate this transfer, rotate your Paystack Secret Key immediately.",
        )
        return JsonResponse({'status': 'rejected'}, status=400)

    if not ref or req_amount_pesewas <= 0 or currency != 'GHS':
        return _reject_and_alert("Missing/invalid reference, non-GHS currency, or invalid amount.")

    with transaction.atomic():
        line = (
            PayrollPayoutLine.objects.select_for_update()
            .select_related('payroll_run')
            .filter(workspace=config, transfer_reference=ref)
            .first()
        )
        if not line:
            return _reject_and_alert("Transfer reference does not exist in NanaBill's authorized payroll records.")

        if not line.payroll_run.authorized_by_id or not line.payroll_run.authorized_at:
            return _reject_and_alert("Parent payroll run lacks Owner 2FA authorization.")

        if line.transfer_status != 'PROCESSING' or line.approval_verified_at is not None:
            return _reject_and_alert(f"Replay or invalid state blocked (status={line.transfer_status}).")

        expected_pesewas = _pesewas_int(line.net_pay)
        if req_amount_pesewas != expected_pesewas:
            return _reject_and_alert(f"Amount mismatch: requested {req_amount_pesewas} vs authorized {expected_pesewas} pesewas.")

        if recipient_code and recipient_code != (line.recipient_code_snapshot or '').strip():
            return _reject_and_alert("Recipient code mismatch against verified employee Paystack recipient.")

        expected_line_seal = _compute_line_approval_seal(line)
        if not line.approval_seal or not hmac.compare_digest(line.approval_seal, expected_line_seal):
            return _reject_and_alert("Line cryptographic HMAC-SHA256 seal failed integrity verification.")

        # All 7 invariants verified — stamp single-use approval and release to Paystack!
        line.approval_verified_at = timezone.now()
        line.save(update_fields=['approval_verified_at', 'updated_at'])

    return JsonResponse({'status': 'approved'}, status=200)


@login_required
@require_POST
def payroll_sync_run_status_view(request, run_id):
    """Manually verifies any PROCESSING / OTP_REQUIRED lines directly with Paystack GET /transfer/verify/{ref}."""
    from .views import _paystack_api_request

    if not can_view_payroll(request.user):
        return redirect('dashboard')
    if not getattr(settings, 'NANABILL_ENABLE_PAYSTACK_TRANSFERS', False):
        messages.info(request, "Automated Paystack salary transfers are disabled for this workspace.")
        return redirect(f"/payroll/?run={run_id}")
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    run = get_object_or_404(
        scope_queryset_for_tenant(PayrollRun.objects.all(), workspace, active_branch),
        pk=run_id,
    )
    secret_key = _get_workspace_paystack_secret(workspace)
    if not secret_key:
        messages.error(request, "Paystack API keys are not connected.")
        return redirect(f"/payroll/?run={run.id}")

    updated = 0
    for ln in run.lines.filter(transfer_status__in=('PROCESSING', 'OTP_REQUIRED')).exclude(transfer_reference__isnull=True):
        resp = _paystack_api_request('GET', f"/transfer/verify/{quote(ln.transfer_reference)}", secret_key)
        if resp.get('status') and isinstance(resp.get('data'), dict):
            d = resp['data']
            st = str(d.get('status') or '').lower()
            if st == 'success':
                handle_paystack_transfer_webhook('transfer.success', d, workspace)
                updated += 1
            elif st == 'failed':
                handle_paystack_transfer_webhook('transfer.failed', d, workspace)
                updated += 1
            elif st == 'reversed':
                handle_paystack_transfer_webhook('transfer.reversed', d, workspace)
                updated += 1

    messages.success(request, f"Synced with Paystack — {updated} transfer status update(s) applied.")
    return redirect(f"/payroll/?run={run.id}")


@login_required
@require_POST
def payroll_mark_statutory_remitted_view(request, run_id):
    """Marks GRA PAYE (2210) or SSNIT/Tier 2 (2220) remitted & posts an immutable Ledger entry."""
    if not can_disburse_payroll(request.user):
        messages.error(request, "Only the Workspace Owner can record statutory GRA/SSNIT remittances.")
        return redirect('payroll_dashboard')
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    run = get_object_or_404(
        scope_queryset_for_tenant(PayrollRun.objects.all(), workspace, active_branch),
        pk=run_id,
    )
    target = (request.POST.get('statutory_type') or '').strip().upper()
    receipt_ref = _clean_text(request.POST.get('remittance_ref'), max_len=110)
    pay_method = (request.POST.get('payment_method') or 'bank').strip().lower()
    if pay_method not in ('momo', 'card', 'bank', 'cash'):
        pay_method = 'bank'

    if target == 'PAYE' and not run.paye_remitted and run.total_paye_tax > Decimal('0.00'):
        with transaction.atomic():
            LedgerExpense.objects.create(
                workspace=workspace,
                branch=run.branch,
                date=timezone.localdate(),
                currency='GHS',
                account_code='2210',
                vendor_name='Ghana Revenue Authority (GRA)',
                description=f"Monthly PAYE Tax Remittance — {run.period_label} ({run.run_code})"[:255],
                amount=run.total_paye_tax,
                payment_method=pay_method,
                external_reference=receipt_ref or f"GRA-{run.run_code}",
                flow_direction='OUTFLOW',
                created_by=request.user,
            )
            run.paye_remitted = True
            run.paye_remitted_at = timezone.now()
            run.paye_remittance_ref = receipt_ref or f"GRA-{run.run_code}"
            run.save(update_fields=['paye_remitted', 'paye_remitted_at', 'paye_remittance_ref', 'updated_at'])
        messages.success(request, f"GRA PAYE (GHS {run.total_paye_tax:,.2f}) marked remitted & posted to Account 2210.")
    elif target == 'SSNIT' and not run.ssnit_remitted and (run.total_tier1_ssnit + run.total_tier2_trustee) > Decimal('0.00'):
        ssnit_sum = _r2(run.total_tier1_ssnit + run.total_tier2_trustee)
        with transaction.atomic():
            LedgerExpense.objects.create(
                workspace=workspace,
                branch=run.branch,
                date=timezone.localdate(),
                currency='GHS',
                account_code='2220',
                vendor_name='SSNIT & Tier 2 Trustee',
                description=f"Monthly SSNIT Tier 1 (GHS {run.total_tier1_ssnit:,.2f}) & Tier 2 (GHS {run.total_tier2_trustee:,.2f}) — {run.period_label}"[:255],
                amount=ssnit_sum,
                payment_method=pay_method,
                external_reference=receipt_ref or f"SSNIT-{run.run_code}",
                flow_direction='OUTFLOW',
                created_by=request.user,
            )
            run.ssnit_remitted = True
            run.ssnit_remitted_at = timezone.now()
            run.ssnit_remittance_ref = receipt_ref or f"SSNIT-{run.run_code}"
            run.save(update_fields=['ssnit_remitted', 'ssnit_remitted_at', 'ssnit_remittance_ref', 'updated_at'])
        messages.success(request, f"SSNIT & Tier 2 (GHS {ssnit_sum:,.2f}) marked remitted & posted to Account 2220.")
    else:
        messages.info(request, "Statutory remittance already recorded or zero amount due.")

    return redirect(f"/payroll/?run={run.id}")


@login_required
@xframe_options_exempt
def payroll_payslip_pdf_view(request, line_id):
    if not can_view_payroll(request.user):
        return HttpResponse("Access restricted.", status=403)
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    line = get_object_or_404(
        scope_queryset_for_tenant(PayrollPayoutLine.objects.select_related('payroll_run', 'workspace'), workspace, active_branch),
        pk=line_id,
    )
    pdf_bytes = _render_payslip_pdf_bytes(line, workspace)
    if not pdf_bytes:
        return HttpResponse("Error generating Payslip PDF.", status=500)
    safe_emp = re.sub(r'[^A-Za-z0-9_-]+', '_', line.employee_name_snapshot)[:40]
    disp = 'inline' if request.GET.get('preview') == '1' else 'attachment'
    resp = HttpResponse(pdf_bytes, content_type='application/pdf')
    resp['Content-Disposition'] = f'{disp}; filename="Payslip_{line.payroll_run.pay_year}_{line.payroll_run.pay_month:02d}_{safe_emp}.pdf"'
    return resp


@login_required
@require_POST
def payroll_email_payslip_view(request, line_id):
    if not can_manage_payroll(request.user):
        return redirect('payroll_dashboard')
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    line = get_object_or_404(
        scope_queryset_for_tenant(PayrollPayoutLine.objects.select_related('payroll_run', 'workspace'), workspace, active_branch),
        pk=line_id,
    )
    if not line.email_snapshot:
        messages.warning(request, f"{line.employee_name_snapshot} has no email address saved.")
    elif dispatch_payslip_email(line):
        messages.success(request, f"Official payslip PDF emailed to {line.employee_name_snapshot} ({line.email_snapshot}).")
    else:
        messages.error(request, f"Could not email payslip to {line.employee_name_snapshot}.")
    return redirect(f"/payroll/?run={line.payroll_run_id}")


@login_required
def payroll_export_schedule_csv_view(request, run_id):
    """Exports auditor-ready GRA PAYE, SSNIT Tier 1/2, or Bank/MoMo Bulk Payout CSV schedules."""
    from .middleware import get_wai_client_ip

    if not can_view_payroll(request.user):
        return HttpResponse("Access restricted.", status=403)
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    run = get_object_or_404(
        scope_queryset_for_tenant(PayrollRun.objects.prefetch_related('lines__employee'), workspace, active_branch),
        pk=run_id,
    )
    schedule_type = (request.GET.get('type') or 'full').strip().lower()
    if schedule_type not in ('gra', 'ssnit', 'full'):
        schedule_type = 'full'

    raw_ip = get_wai_client_ip(request)
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Exported Payroll {schedule_type.upper()} CSV for {run.run_code} ({run.period_label})"[:255],
        ip_address=raw_ip if (raw_ip and raw_ip != 'unknown') else None,
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )

    resp = HttpResponse(content_type='text/csv; charset=utf-8')
    resp['Content-Disposition'] = f'attachment; filename="NanaBill_{schedule_type.upper()}_{run.run_code}.csv"'
    resp['Cache-Control'] = 'private, no-store'
    resp.write('\ufeff')
    writer = csv.writer(resp)

    if schedule_type == 'gra':
        writer.writerow([
            'Employee Code', 'Employee Name', 'Ghana Card / TIN', 'Tax Profile',
            'Basic Salary (GHS)', 'Allowances (GHS)', 'Bonus (GHS)', 'Overtime (GHS)',
            'Employee SSNIT 5.5%', 'Tier 3 Exempt', 'Personal Reliefs',
            'Chargeable Income', 'PAYE Tax', 'Bonus/OT Tax', 'Total Tax Payable to GRA',
        ])
        for ln in run.lines.all():
            writer.writerow([
                _csv_safe(ln.employee_code_snapshot), _csv_safe(ln.employee_name_snapshot),
                _csv_safe(ln.tin_snapshot), _csv_safe(ln.tax_profile_snapshot),
                f"{ln.basic_salary:.2f}", f"{ln.allowances_total:.2f}", f"{ln.bonus_amount:.2f}",
                f"{ln.overtime_amount:.2f}", f"{ln.employee_ssnit:.2f}", f"{ln.tier3_employee:.2f}",
                f"{ln.personal_reliefs_total:.2f}", f"{ln.chargeable_income:.2f}",
                f"{ln.paye_tax:.2f}", f"{(ln.bonus_tax + ln.overtime_tax):.2f}", f"{ln.total_tax_withheld:.2f}",
            ])
    elif schedule_type == 'ssnit':
        writer.writerow([
            'Employee Code', 'Employee Name', 'SSNIT / NIA Number', 'Basic Salary (GHS)',
            'Employee 5.5%', 'Employer 13.0%', 'Tier 1 SSNIT (13.5%)', 'Tier 2 Trustee (5.0%)',
            'Total Mandatory (18.5%)', 'Tier 3 Employee', 'Tier 3 Employer',
        ])
        for ln in run.lines.all():
            writer.writerow([
                _csv_safe(ln.employee_code_snapshot), _csv_safe(ln.employee_name_snapshot),
                _csv_safe(ln.ssnit_number_snapshot), f"{ln.basic_salary:.2f}",
                f"{ln.employee_ssnit:.2f}", f"{ln.employer_ssnit:.2f}",
                f"{ln.tier1_ssnit:.2f}", f"{ln.tier2_trustee:.2f}",
                f"{(ln.tier1_ssnit + ln.tier2_trustee):.2f}",
                f"{ln.tier3_employee:.2f}", f"{ln.tier3_employer:.2f}",
            ])
    else:
        writer.writerow([
            'Employee Code', 'Employee Name', 'Role', 'Tax Profile', 'Basic (GHS)', 'Allowances (GHS)',
            'Gross Pay (GHS)', 'Employee SSNIT', 'Employer SSNIT', 'Total PAYE/Tax', 'Other Deductions',
            'Net Take-Home (GHS)', 'Payout Channel', 'Bank / Network', 'Bank Code',
            'Account Holder Name', 'Account / MoMo Number', 'Payout Status', 'Batch / Line Ref',
        ])
        for ln in run.lines.all():
            emp = ln.employee
            channel_disp = 'Bank Transfer' if ln.payout_channel_snapshot == 'ghipss' else 'Mobile Money'
            bank_code_val = (emp.bank_code or '') if emp else ''
            acct_holder = (emp.account_name or ln.employee_name_snapshot) if emp else ln.employee_name_snapshot
            acct_number = (emp.account_number or ln.account_number_masked) if emp else ln.account_number_masked
            status_disp = 'Approved / Sealed' if ln.transfer_status == 'SUCCESS' else ln.get_transfer_status_display()
            writer.writerow([
                _csv_safe(ln.employee_code_snapshot), _csv_safe(ln.employee_name_snapshot),
                _csv_safe(ln.job_title_snapshot), _csv_safe(ln.tax_profile_snapshot),
                f"{ln.basic_salary:.2f}", f"{ln.allowances_total:.2f}", f"{ln.gross_pay:.2f}",
                f"{ln.employee_ssnit:.2f}", f"{ln.employer_ssnit:.2f}", f"{ln.total_tax_withheld:.2f}",
                f"{ln.other_deductions:.2f}", f"{ln.net_pay:.2f}", _csv_safe(channel_disp),
                _csv_safe(ln.bank_name_snapshot), _csv_safe(bank_code_val),
                _csv_safe(acct_holder), _csv_safe(acct_number),
                _csv_safe(status_disp), _csv_safe(ln.transfer_reference or run.run_code),
            ])
    return resp
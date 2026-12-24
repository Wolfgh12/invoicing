import os
import re
import random
import calendar
import json
import threading
from datetime import datetime, time, date, timedelta
from django.http import HttpResponse, JsonResponse
from django.core.paginator import Paginator
from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.template.loader import get_template
from django.db.models import Q, Sum, F, Count
from django.db.models.functions import ExtractMonth, Lower
from django.contrib import messages
from xhtml2pdf import pisa
from decimal import Decimal
from urllib.parse import urlparse
from email.utils import parseaddr, formataddr, make_msgid
from email.message import MIMEPart
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.core.mail import send_mail, EmailMessage, EmailMultiAlternatives, get_connection


def _get_email_safe_url(url):
    """
    Prevents localhost, raw IP, or non-HTTPS links from entering outbound emails.
    Gmail and Yahoo heavily flag http://127.0.0.1 links alongside PDF attachments as spam.
    Once SITE_URL is set to your live HTTPS domain, links appear automatically.
    """
    clean = (url or '').strip()
    if not clean:
        return ""
    try:
        parsed = urlparse(clean)
    except Exception:
        return ""
    host = (parsed.hostname or '').lower()
    if not host or parsed.scheme not in ('http', 'https'):
        return ""
    is_local = (
        host in ('localhost', '127.0.0.1', '0.0.0.0', '::1')
        or host.endswith('.local')
        or bool(re.match(r'^\d{1,3}(?:\.\d{1,3}){3}$', host))
    )
    if is_local or parsed.scheme != 'https':
        if getattr(settings, 'ALLOW_LOCAL_EMAIL_LINKS', False):
            return clean
        return ""
    return clean


def _build_safe_mailto_url(raw_email, subject=""):
    """
    Builds an injection-safe mailto: URI so business owners can start a clean,
    fresh 1-to-1 email directly to a client without quoting internal owner alerts
    or triggering cross-thread Re:/In-Reply-To spam filters.
    """
    from urllib.parse import quote

    addr = _extract_valid_email(raw_email)
    if not addr:
        return ""
    clean_subj = _sanitize_header_text(subject)[:140]
    if clean_subj:
        return f"mailto:{addr}?subject={quote(clean_subj)}"
    return f"mailto:{addr}"


def _get_email_brand_logo_asset(config):
    """
    Loads the active white-label business logo (or default NanaBill logo), strips
    metadata by re-encoding to a crisp 2x Retina PNG in memory, and returns
    (png_bytes, display_width, display_height) for safe CID inline email embedding.
    """
    try:
        from PIL import Image

        default_logo = os.path.join(settings.BASE_DIR, 'invoices', 'static', 'NanaBill_fintech_logo.jpg')
        logo_path = default_logo
        if config and getattr(config, 'logo', None):
            try:
                if config.logo.path and os.path.isfile(config.logo.path):
                    logo_path = config.logo.path
            except Exception:
                logo_path = default_logo

        if not os.path.isfile(logo_path):
            return None, 0, 0

        with Image.open(logo_path) as src:
            img = src.convert('RGBA')
            # Fit inside 260x96 (2x Retina for 130x48 display) while preserving exact aspect ratio
            img.thumbnail((260, 96), Image.Resampling.LANCZOS)
            buf = BytesIO()
            img.save(buf, format='PNG', optimize=True)
            disp_w = max(24, round(img.width / 2))
            disp_h = max(24, round(img.height / 2))
            return buf.getvalue(), disp_w, disp_h
    except Exception as logo_err:
        print(f"EMAIL BRAND LOGO NOTE: {logo_err}")
        return None, 0, 0


def _build_transactional_email(
    subject,
    text_body,
    from_email,
    to_emails,
    reply_to,
    connection,
    config,
    sender_name,
    heading,
    greeting="",
    intro_paragraphs=None,
    summary_rows=None,
    settlement_title="",
    settlement_rows=None,
    settlement_note="",
    cta_url="",
    cta_label="",
    contact_url="",
    contact_label="",
    secondary_url="",
    secondary_label="",
    closing_note="",
    doc_badge="Official Billing Notice",
    footer_note="",
    sign_off_name="",
    cc=None,
    entity_ref="",
):
    """
    Builds a standards-compliant multipart (HTML + matching Plain Text) transactional email
    with an inline CID brand logo, sender-domain-aligned Message-ID, and sanitized headers.
    """
    clean_subject = _sanitize_header_text(subject, fallback=f"Billing Notice from {sender_name}")[:255]
    from_addr = _extract_valid_email(from_email)
    sender_domain = from_addr.split('@', 1)[1].lower() if ('@' in from_addr) else 'wolvatarr.com'

    headers = {
        'Message-ID': make_msgid(domain=sender_domain),
    }

    safe_cta = _get_email_safe_url(cta_url)
    safe_secondary = _get_email_safe_url(secondary_url)
    safe_contact = contact_url if str(contact_url or '').startswith('mailto:') else ""
    inst_address = _sanitize_header_text(getattr(config, 'institution_address', '') if config else '')
    paragraphs = [p for p in (intro_paragraphs or []) if str(p or '').strip()]
    rows = [(str(k), str(v)) for k, v in (summary_rows or []) if k and v is not None]
    s_rows = [(str(k), str(v)) for k, v in (settlement_rows or []) if k and v is not None]
    resolved_sign_off = _sanitize_header_text(sign_off_name, fallback=sender_name)
    logo_bytes, logo_w, logo_h = _get_email_brand_logo_asset(config)
    logo_cid = make_msgid(domain=sender_domain) if logo_bytes else ""
    logo_cid_ref = logo_cid[1:-1] if logo_cid else ""

    html_body = get_template('invoices/email_template.html').render({
        'heading': heading or clean_subject,
        'doc_badge': doc_badge,
        'sender_name': sender_name,
        'sign_off_name': resolved_sign_off,
        'has_brand_logo': bool(logo_bytes),
        'brand_logo_cid': logo_cid_ref,
        'brand_logo_width': logo_w,
        'brand_logo_height': logo_h,
        'greeting': greeting,
        'intro_paragraphs': paragraphs,
        'summary_rows': rows,
        'settlement_title': settlement_title,
        'settlement_rows': s_rows,
        'settlement_note': settlement_note,
        'cta_url': safe_cta,
        'cta_label': cta_label,
        'contact_url': safe_contact,
        'contact_label': contact_label,
        'secondary_url': safe_secondary,
        'secondary_label': secondary_label,
        'closing_note': closing_note,
        'footer_note': footer_note or "Reply directly to this email if you have any questions about this billing record.",
        'institution_address': inst_address,
        **get_brand_theme(config),
    })

    msg = EmailMultiAlternatives(
        subject=clean_subject,
        body=text_body,
        from_email=from_email,
        to=to_emails,
        cc=cc or [],
        reply_to=reply_to,
        connection=connection,
        headers=headers,
    )
    msg.attach_alternative(html_body, 'text/html')

    if logo_bytes:
        inline_logo = MIMEPart()
        inline_logo.set_content(
            logo_bytes,
            maintype='image',
            subtype='png',
            disposition='inline',
            filename='brand_logo.png',
            cid=logo_cid,
        )
        msg.attach(inline_logo)

    return msg


def _sanitize_header_text(value, fallback=""):
    """Strips CR/LF characters to prevent SMTP header injection."""
    cleaned = re.sub(r'[\r\n]+', ' ', str(value or '')).strip()
    return cleaned or fallback


def _extract_valid_email(raw_value):
    """Extracts and validates a pure email address from raw input or 'Name <email>' strings."""
    _, addr = parseaddr(str(raw_value or '').strip())
    addr = re.sub(r'[\r\n\s]+', '', addr)
    if not addr:
        return ""
    try:
        validate_email(addr)
        return addr
    except ValidationError:
        return ""


def _build_reply_to_list(raw_email, display_name="", fallback_email=""):
    """
    Returns an RFC 5322 compliant single-item Reply-To list using a validated address,
    falling back safely so replies always route to a real reachable mailbox.
    """
    addr = _extract_valid_email(raw_email) or _extract_valid_email(fallback_email)
    if not addr:
        return []
    clean_name = _sanitize_header_text(display_name)
    return [formataddr((clean_name, addr))] if clean_name else [addr]


def get_dynamic_mail_setup(config):
    from django.contrib.auth.models import User

    sender_name = _sanitize_header_text(
        config.institution_name if config and config.institution_name else "NanaBill",
        fallback="NanaBill",
    )
    user_email = _extract_valid_email(config.institution_email if config else "")
    relay_from = _extract_valid_email(getattr(settings, 'DEFAULT_FROM_EMAIL', '')) or 'nana@wolvatarr.com'
    default_reply_fallback = _extract_valid_email(getattr(settings, 'DEFAULT_REPLY_TO_EMAIL', ''))

    verified_domains = [d.lower() for d in getattr(settings, 'VERIFIED_SENDER_DOMAINS', ['wolvatarr.com'])]
    is_verified_sender = False
    if user_email and '@' in user_email:
        domain = user_email.split('@', 1)[1].lower().strip()
        is_verified_sender = domain in verified_domains

    # Route client replies to the real business owner inbox (never a placeholder address)
    if user_email and user_email.lower() != "billing@nanabill.com":
        owner_reply_addr = user_email
    elif default_reply_fallback:
        owner_reply_addr = default_reply_fallback
    else:
        admin_email = ""
        admin_user = User.objects.filter(is_superuser=True).exclude(email='').order_by('id').first()
        if admin_user:
            admin_email = _extract_valid_email(admin_user.email)
        owner_reply_addr = admin_email or relay_from

    actual_from_email = user_email if is_verified_sender else relay_from
    reply_to_email = formataddr((sender_name, owner_reply_addr))

    connection = get_connection(
        backend=settings.EMAIL_BACKEND,
        host=settings.EMAIL_HOST,
        port=settings.EMAIL_PORT,
        username=settings.EMAIL_HOST_USER,
        password=settings.EMAIL_HOST_PASSWORD,
        use_tls=settings.EMAIL_USE_TLS,
        timeout=getattr(settings, 'EMAIL_TIMEOUT', 20),
    )
    from_email = formataddr((sender_name, actual_from_email))
    return connection, from_email, reply_to_email, sender_name


def _format_payment_method_label(raw_method):
    clean_raw = re.sub(r'[\x00-\x1f\x7f<>]+', '', str(raw_method or '')).strip()
    if not clean_raw:
        return ''
    # Preserve safe masked Paystack instrument labels (e.g. "Visa Card •••• 4081" or "MTN Mobile Money •••• 1234")
    if '••••' in clean_raw:
        normalized = re.sub(r'\(\s*(••••\s*\d{4})\s*\)', r'\1', clean_raw)
        return re.sub(r'\s{2,}', ' ', normalized).strip()[:100]

    val = clean_raw.lower()
    if 'momo' in val or 'mobile' in val:
        return 'Mobile Money (MoMo)'
    if any(k in val for k in ('card', 'visa', 'master', 'verve', 'amex')):
        return 'Card (Visa / Mastercard)'
    if 'bank' in val or 'transfer' in val:
        return 'Bank Transfer'
    if 'cash' in val:
        return 'Cash'
    return clean_raw.title()[:80]


def get_accepted_payment_methods_display(invoice, config, payment_url=""):
    methods = ["Mobile Money (MoMo)", "Card", "Bank Transfer", "Cash"]
    if payment_url or can_accept_online_payment(invoice, config):
        methods[1] = "Card (Visa / Mastercard)"
    return " • ".join(methods)


def get_invoice_payment_timeline(invoice, payment=None):
    """
    Builds a chronological, server-verified list of every payment recorded on an
    invoice with compact weekday/date/time ('Mon, 07 Dec 2026 • 04:15 PM'),
    exact payment mode (or masked Paystack card/MoMo), and amount.
    """
    timeline = []
    if not invoice and not payment:
        return timeline

    inv = invoice or (payment.invoice if payment else None)
    curr = (inv.currency if inv and inv.currency else 'GHS').strip().upper()

    # Load verified online Paystack transactions to enrich masked card/MoMo & exact paid_at time
    online_txs = []
    if inv:
        online_txs = list(
            PaystackTransaction.objects.filter(invoice=inv, processed=True)
            .order_by('verified_at', 'created_at', 'id')
        )
    used_tx_ids = set()

    def _match_online_tx(raw_date_str, amt_dec):
        for tx in online_txs:
            if tx.id in used_tx_ids:
                continue
            tx_dt = tx.verified_at or tx.created_at
            tx_date_str = timezone.localdate(tx_dt).isoformat() if tx_dt else ''
            amt_match = abs(Decimal(tx.invoice_credit_amount or 0) - amt_dec) <= Decimal('0.01')
            if amt_match and (not raw_date_str or not tx_date_str or tx_date_str == raw_date_str):
                used_tx_ids.add(tx.id)
                return tx
        return None

    def _format_compact_day_time(raw_date_str, raw_time_str):
        day_date_str = raw_date_str or ''
        sort_date = raw_date_str or ''
        if raw_date_str:
            try:
                parsed_d = datetime.strptime(raw_date_str, '%Y-%m-%d')
                day_date_str = parsed_d.strftime('%a, %d %b %Y')
            except ValueError:
                day_date_str = raw_date_str

        time_disp = ''
        sort_time = '00:00:00'
        if raw_time_str:
            for fmt in ('%I:%M:%S %p', '%I:%M %p', '%H:%M:%S', '%H:%M', '%I:%M%p'):
                try:
                    parsed_t = datetime.strptime(raw_time_str.strip(), fmt)
                    time_disp = parsed_t.strftime('%I:%M %p')
                    sort_time = parsed_t.strftime('%H:%M:%S')
                    break
                except ValueError:
                    continue

        day_time = f"{day_date_str} • {time_disp}" if (day_date_str and time_disp) else (day_date_str or time_disp or 'Recorded')
        return day_time, f"{sort_date} {sort_time}"

    payments_qs = list(inv.payments.all().order_by('date', 'id')) if inv else ([payment] if payment else [])
    inv_activity_logs = (
        list(
            ActivityLog.objects.filter(
                category='FINANCE',
                action__icontains=inv.invoice_number,
            ).order_by('timestamp')
        )
        if inv and inv.invoice_number
        else []
    )

    for pay in payments_qs:
        log_lines = [ln.strip() for ln in (pay.payment_log or '').splitlines() if ln.strip()]
        if log_lines:
            for idx, ln in enumerate(log_lines):
                match = re.match(
                    r'^(\d{4}-\d{2}-\d{2})(?:\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[APap][Mm])?))?:\s*(?:[A-Z]{2,4}₵?|GH₵|\$|€|£)?\s*([\d,]+(?:\.\d+)?)\s*\((.+)\)\s*$',
                    ln,
                )
                if match:
                    raw_date = match.group(1).strip()
                    raw_time = (match.group(2) or '').strip()
                    amt_dec = Decimal(match.group(3).replace(',', ''))
                    raw_method = match.group(4).strip()

                    matched_tx = _match_online_tx(raw_date, amt_dec)
                    if matched_tx:
                        if matched_tx.payment_instrument and '••••' not in raw_method:
                            raw_method = matched_tx.payment_instrument
                        if not raw_time and (matched_tx.verified_at or matched_tx.created_at):
                            raw_time = timezone.localtime(matched_tx.verified_at or matched_tx.created_at).strftime('%I:%M:%S %p')

                    if not raw_time and idx < len(inv_activity_logs):
                        raw_time = timezone.localtime(inv_activity_logs[idx].timestamp).strftime('%I:%M:%S %p')

                    day_time, sort_key = _format_compact_day_time(raw_date, raw_time)
                    timeline.append({
                        'day_time': day_time,
                        'method': _format_payment_method_label(raw_method),
                        'currency': curr,
                        'amount_fmt': f"{amt_dec:,.2f}",
                        'sort_key': f"{sort_key}-{idx:03d}",
                    })
                else:
                    raw_date = pay.date.isoformat() if pay.date else ''
                    raw_time = (
                        timezone.localtime(inv_activity_logs[idx].timestamp).strftime('%I:%M:%S %p')
                        if idx < len(inv_activity_logs)
                        else ''
                    )
                    day_time, sort_key = _format_compact_day_time(raw_date, raw_time)
                    timeline.append({
                        'day_time': day_time,
                        'method': _format_payment_method_label(pay.get_method_display() or pay.method),
                        'currency': curr,
                        'amount_fmt': f"{Decimal(pay.amount or 0):,.2f}",
                        'sort_key': f"{sort_key}-{idx:03d}",
                    })
        else:
            raw_date = pay.date.isoformat() if pay.date else ''
            amt_dec = Decimal(pay.amount or 0)
            raw_method = pay.get_method_display() or pay.method or ''
            raw_time = ''

            matched_tx = _match_online_tx(raw_date, amt_dec)
            if matched_tx:
                if matched_tx.payment_instrument:
                    raw_method = matched_tx.payment_instrument
                if matched_tx.verified_at or matched_tx.created_at:
                    raw_time = timezone.localtime(matched_tx.verified_at or matched_tx.created_at).strftime('%I:%M:%S %p')
            elif inv_activity_logs:
                raw_time = timezone.localtime(inv_activity_logs[0].timestamp).strftime('%I:%M:%S %p')

            day_time, sort_key = _format_compact_day_time(raw_date, raw_time)
            timeline.append({
                'day_time': day_time,
                'method': _format_payment_method_label(raw_method),
                'currency': curr,
                'amount_fmt': f"{amt_dec:,.2f}",
                'sort_key': sort_key,
            })

    timeline.sort(key=lambda item: item['sort_key'])
    return timeline


def get_invoice_payment_methods_display(invoice, payment=None):
    """
    Returns a clean, deduplicated list of all payment method(s) used on an invoice
    across manual installments and verified Paystack online channels.
    """
    timeline = get_invoice_payment_timeline(invoice, payment=payment)
    methods = []
    for entry in timeline:
        label = entry.get('method') or ''
        if label and label not in methods:
            methods.append(label)

    if not methods and payment:
        fallback = _format_payment_method_label(payment.get_method_display() or payment.method)
        if fallback:
            methods.append(fallback)

    return ", ".join(methods)


def _get_owner_notification_emails(invoice, config, actor=None):
    """
    Collects unique, valid email addresses for the business owner (Settings)
    and the invoice creator so both parties receive automatic payment/receipt alerts.
    """
    recipients = []
    seen = set()

    def _add_email(addr):
        clean = _extract_valid_email(addr)
        if not clean:
            return
        low = clean.lower()
        if low == 'billing@nanabill.com':
            return
        if low not in seen:
            seen.add(low)
            recipients.append(clean)

    if config and getattr(config, 'institution_email', None):
        _add_email(config.institution_email)
    if invoice and getattr(invoice, 'user', None) and getattr(invoice.user, 'email', None):
        _add_email(invoice.user.email)
    if actor and getattr(actor, 'email', None):
        _add_email(actor.email)

    if not recipients:
        _add_email(getattr(settings, 'DEFAULT_REPLY_TO_EMAIL', ''))
    if not recipients:
        from django.contrib.auth.models import User
        admin_user = User.objects.filter(is_superuser=True).exclude(email='').order_by('id').first()
        if admin_user:
            _add_email(admin_user.email)
    if not recipients:
        _add_email(getattr(settings, 'DEFAULT_FROM_EMAIL', ''))

    return recipients


def _send_email_with_fresh_connection(email_msg, label="OWNER EMAIL"):
    """
    Dispatches an email over a dedicated fresh SMTP connection with one automatic
    retry on transient socket drops so back-to-back client + owner sends never clash.
    """
    import time as time_mod

    last_err = None
    for attempt in range(2):
        fresh_conn = get_connection(
            backend=settings.EMAIL_BACKEND,
            host=settings.EMAIL_HOST,
            port=settings.EMAIL_PORT,
            username=settings.EMAIL_HOST_USER,
            password=settings.EMAIL_HOST_PASSWORD,
            use_tls=settings.EMAIL_USE_TLS,
            timeout=getattr(settings, 'EMAIL_TIMEOUT', 20),
        )
        email_msg.connection = fresh_conn
        try:
            email_msg.send(fail_silently=False)
            print(f"[{label} SENT] To={email_msg.to} | Subject={email_msg.subject}")
            return True
        except Exception as err:
            last_err = err
            print(f"[{label} ATTEMPT {attempt + 1} ERROR] To={email_msg.to} | {err}")
            if attempt == 0:
                time_mod.sleep(0.6)
        finally:
            try:
                fresh_conn.close()
            except Exception:
                pass
    raise last_err
from django.utils import timezone
from io import BytesIO

# --- OTP Requirement for 2FA (Imported but swapped for @login_required to prevent AttributeErrors) ---
from django_otp.decorators import otp_required

# Ensure all models and forms are imported correctly
# UPDATED: Added ActivityLog to imports
from .models import (
    Invoice, Student, InvoiceItem, Payment, SystemConfiguration, EmailLog,
    WhatsAppLog, Receipt, ActivityLog, PaystackTransaction, PortalInquiry,
    AccountingPeriodLock, LedgerExpense, LedgerReconciliation, Branch,
)
from .forms import InvoiceForm, InvoiceItemFormSet, StudentForm
from .licensing import (
    can_view_ledger,
    can_view_reports,
    can_view_settings,
    get_effective_branch_scope,
    get_license_status,
    get_request_workspace,
    is_accountant,
    is_workspace_owner,
    scope_queryset_by_branch,
    scope_queryset_by_workspace,
    scope_queryset_for_tenant,
)
from .whatsapp_service import (
    is_whatsapp_live,
    encrypt_whatsapp_token,
    decrypt_whatsapp_token,
    encrypt_whatsapp_app_secret,
    decrypt_whatsapp_app_secret,
    mask_whatsapp_credential,
    sanitize_meta_template_name,
    get_vault_whatsapp_templates,
    test_whatsapp_credentials_and_templates,
    build_whatsapp_diagnostics,
    auto_provision_whatsapp_templates_and_webhook,
    subscribe_waba_webhook,
    normalize_whatsapp_phone,
    dispatch_whatsapp_invoice_document,
    dispatch_whatsapp_receipt_document,
    dispatch_whatsapp_reminder_document,
    verify_meta_webhook_signature,
    process_whatsapp_webhook_payload,
)
def link_callback(uri, rel):
    """
    Convert HTML URIs to absolute system paths.
    """
    # Handle Static files
    if uri.startswith(settings.STATIC_URL):
        relative_path = uri.replace(settings.STATIC_URL, "")
        # This builds: C:\Users\Nana\Desktop\invoicing\invoices\static\fonts\DejaVuSans.ttf
        path = os.path.join(settings.BASE_DIR, 'invoices', 'static', relative_path)
    
    # Handle Media files
    elif uri.startswith(settings.MEDIA_URL):
        relative_path = uri.replace(settings.MEDIA_URL, "")
        path = os.path.join(settings.MEDIA_ROOT, relative_path)
    else:
        return uri

    # CRITICAL: Clean up the path for Windows
    path = os.path.abspath(path)

    if not os.path.isfile(path):
        # This will show up in your CMD/Terminal window if it fails
        print(f"--- PISA ERROR: File not found: {path} ---")
        return uri
        
    return path


def get_brand_assets(config):
    """
    Resolves the active white-label logo (custom uploaded logo in Settings or default NanaBill logo)
    and builds a large, soft-opacity A4/A5-proportioned PNG watermark cached on disk for xhtml2pdf.
    """
    default_logo = os.path.join(settings.BASE_DIR, 'invoices', 'static', 'NanaBill_fintech_logo.jpg')
    logo_path = default_logo

    if config and getattr(config, 'logo', None):
        try:
            if config.logo.path and os.path.isfile(config.logo.path):
                logo_path = config.logo.path
        except Exception:
            logo_path = default_logo

    watermark_path = None
    try:
        from PIL import Image

        if os.path.isfile(logo_path):
            wm_dir = os.path.join(settings.MEDIA_ROOT, 'watermarks')
            os.makedirs(wm_dir, exist_ok=True)
            mtime = int(os.path.getmtime(logo_path))
            base_slug = re.sub(r'[^a-zA-Z0-9_-]', '_', os.path.splitext(os.path.basename(logo_path))[0])
            ws_prefix = f"wm_w{config.pk}_" if (config and getattr(config, 'pk', None)) else "wm_"
            wm_filename = f"{ws_prefix}{base_slug}_{mtime}.png"
            candidate_wm = os.path.join(wm_dir, wm_filename)

            if not os.path.isfile(candidate_wm):
                # Clean stale cached watermarks strictly for THIS Business Vault
                for old_file in os.listdir(wm_dir):
                    if old_file.startswith(ws_prefix) and old_file != wm_filename:
                        try:
                            os.remove(os.path.join(wm_dir, old_file))
                        except OSError:
                            pass

                # Build full-page white canvas (1200x1697) with huge centered 7.5%-opacity logo
                canvas_w, canvas_h = 1200, 1697
                canvas = Image.new("RGBA", (canvas_w, canvas_h), (255, 255, 255, 255))

                src = Image.open(logo_path).convert("RGBA")
                target_w = 780
                aspect = src.height / float(src.width or 1)
                target_h = int(target_w * aspect)
                if target_h > 920:
                    target_h = 920
                    target_w = int(target_h / (aspect or 1))

                src = src.resize((target_w, target_h), Image.Resampling.LANCZOS)

                # Soften alpha to 7.5% so watermark never obscures numbers or text
                r, g, b, a = src.split()
                a = a.point(lambda p: int(p * 0.075))
                faint_logo = Image.merge("RGBA", (r, g, b, a))

                paste_x = (canvas_w - target_w) // 2
                paste_y = (canvas_h - target_h) // 2
                canvas.alpha_composite(faint_logo, (paste_x, paste_y))
                canvas.convert("RGB").save(candidate_wm, format="PNG", optimize=True)

            watermark_path = f"{settings.MEDIA_URL}watermarks/{wm_filename}"
    except Exception as e:
        print(f"--- WATERMARK GENERATION NOTE: {e} ---")
        watermark_path = None

    return os.path.abspath(logo_path), watermark_path


def _hex_to_rgb(hex_color, fallback=(0, 33, 71)):
    h = (hex_color or "").strip().lstrip('#')
    if len(h) != 6:
        return fallback
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return fallback


def _load_stamp_font(size, bold=True):
    from PIL import ImageFont

    candidates = []
    static_fonts = os.path.join(settings.BASE_DIR, 'invoices', 'static', 'fonts')
    if bold:
        candidates.extend([
            os.path.join(static_fonts, 'DejaVuSans-Bold.ttf'),
            os.path.join(static_fonts, 'DejaVuSans.ttf'),
            r'C:\Windows\Fonts\segoeuib.ttf',
            r'C:\Windows\Fonts\arialbd.ttf',
            r'C:\Windows\Fonts\calibrib.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        ])
    else:
        candidates.extend([
            os.path.join(static_fonts, 'DejaVuSans.ttf'),
            r'C:\Windows\Fonts\segoeui.ttf',
            r'C:\Windows\Fonts\arial.ttf',
            r'C:\Windows\Fonts\calibri.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        ])

    for font_path in candidates:
        if os.path.isfile(font_path):
            try:
                return ImageFont.truetype(font_path, size)
            except Exception:
                continue

    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _fit_stamp_text(draw, text, max_width, start_size, min_size=14, bold=True):
    clean = (text or "").strip()
    for sz in range(start_size, min_size - 1, -2):
        font = _load_stamp_font(sz, bold=bold)
        bbox = draw.textbbox((0, 0), clean, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return clean, font

    font = _load_stamp_font(min_size, bold=bold)
    trimmed = clean
    while len(trimmed) > 4:
        candidate = trimmed[:-1].rstrip() + "..."
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return candidate, font
        trimmed = trimmed[:-1]
    return trimmed, font


def _enhance_signature_ink_clarity(sig_img):
    """
    Tightly crops transparent margins, boosts faint semi-transparent pen strokes
    into solid readable ink, and deepens washed-out phone-photo ink so signatures
    print bold and unmistakable on every PDF.
    """
    rgba = sig_img.convert("RGBA")
    bbox = rgba.getbbox()
    if bbox:
        rgba = rgba.crop(bbox)

    pixels = list(rgba.getdata())
    enhanced = []
    for r, g, b, a in pixels:
        if a < 16:
            enhanced.append((0, 0, 0, 0))
            continue
        new_a = min(255, int(round(((a / 255.0) ** 0.48) * 255)))
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        if lum > 85:
            r = int(r * 0.68)
            g = int(g * 0.68)
            b = int(b * 0.68)
        enhanced.append((r, g, b, new_a))
    rgba.putdata(enhanced)
    return rgba


def get_receipt_stamp_asset(payment, invoice, config):
    """
    Generates and caches a high-DPI transparent PNG combining:
    1) A tilted rectangular branded rubber stamp ('PAID' or 'PARTIALLY PAID' based on balance_due)
    2) The Authorized Signature line with the extracted real ink signature seated on it.
    """
    if not payment or not invoice:
        return None

    try:
        import hashlib
        from PIL import Image, ImageDraw

        theme = get_brand_theme(config)
        primary_ink_hex = theme['brand_primary_ink']
        secondary_ink_hex = _ensure_contrast(theme['brand_secondary'], '#FFFFFF', 4.0)
        primary_rgb = _hex_to_rgb(primary_ink_hex, (0, 33, 71))
        secondary_rgb = _hex_to_rgb(secondary_ink_hex, (158, 114, 30))

        inst_name = (config.institution_name.strip() if config and config.institution_name else "NANABILL").upper()
        balance_due = invoice.balance_due
        is_fully_paid = balance_due <= Decimal('0.00')
        status_label = "PAID" if is_fully_paid else "PARTIALLY PAID"

        receipt_no = (payment.receipt_number or "N/A").upper()
        if hasattr(payment.date, 'strftime'):
            pay_date_str = payment.date.strftime('%d %b %Y').upper()
        else:
            pay_date_str = str(payment.date or timezone.now().date()).upper()

        sig_path = None
        sig_mtime = "none"
        if config and getattr(config, 'signature', None):
            try:
                if config.signature.path and os.path.isfile(config.signature.path):
                    sig_path = config.signature.path
                    sig_mtime = str(int(os.path.getmtime(sig_path)))
            except Exception:
                sig_path = None

        stamp_dir = os.path.join(settings.MEDIA_ROOT, 'stamps')
        os.makedirs(stamp_dir, exist_ok=True)

        sig_scale_val = max(0.50, min(3.50, float(getattr(config, 'signature_scale', 1.00) or 1.00)))
        sig_off_x = max(-250, min(250, int(getattr(config, 'signature_offset_x', 0) or 0)))
        sig_off_y = max(-180, min(180, int(getattr(config, 'signature_offset_y', 0) or 0)))
        cache_seed = (
            f"sigv2|{payment.id}|{inst_name}|{status_label}|{receipt_no}|{pay_date_str}|"
            f"{primary_ink_hex}|{secondary_ink_hex}|{sig_mtime}|{sig_scale_val:.2f}|{sig_off_x}|{sig_off_y}"
        )
        digest = hashlib.md5(cache_seed.encode('utf-8')).hexdigest()[:12]
        filename = f"stamp_p{payment.id}_{digest}.png"
        candidate_path = os.path.join(stamp_dir, filename)

        if not os.path.isfile(candidate_path):
            prefix = f"stamp_p{payment.id}_"
            for old_file in os.listdir(stamp_dir):
                if old_file.startswith(prefix) and old_file != filename:
                    try:
                        os.remove(os.path.join(stamp_dir, old_file))
                    except OSError:
                        pass

            # --- 1. Build Crisp Rectangular Branded Rubber Stamp ---
            sw, sh = 560, 232
            stamp = Image.new("RGBA", (sw, sh), (255, 255, 255, 0))
            sdraw = ImageDraw.Draw(stamp)

            p_ink = primary_rgb + (232,)
            s_ink = secondary_rgb + (235,)
            band_fill = (primary_rgb + (24,)) if is_fully_paid else (secondary_rgb + (34,))

            # Double rectangular executive frame
            sdraw.rounded_rectangle((6, 6, sw - 6, sh - 6), radius=14, outline=p_ink, width=7)
            sdraw.rounded_rectangle((19, 19, sw - 19, sh - 19), radius=8, outline=s_ink, width=3)

            # Top row: Business / Institution Name
            top_text, top_font = _fit_stamp_text(sdraw, inst_name, sw - 76, start_size=26, min_size=14, bold=True)
            tb = sdraw.textbbox((0, 0), top_text, font=top_font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            sdraw.text(((sw - tw) // 2 - tb[0], 45 - th // 2 - tb[1]), top_text, font=top_font, fill=p_ink)

            # Divider 1
            sdraw.line((32, 74, sw - 32, 74), fill=s_ink, width=2)

            # Center band: PAID or PARTIALLY PAID
            sdraw.rounded_rectangle((32, 83, sw - 32, 155), radius=6, fill=band_fill, outline=s_ink if not is_fully_paid else None, width=2 if not is_fully_paid else 0)
            status_text, status_font = _fit_stamp_text(
                sdraw,
                status_label,
                sw - 86,
                start_size=54 if is_fully_paid else 42,
                min_size=24,
                bold=True,
            )
            sb = sdraw.textbbox((0, 0), status_text, font=status_font)
            stw, sth = sb[2] - sb[0], sb[3] - sb[1]
            sdraw.text(((sw - stw) // 2 - sb[0], 119 - sth // 2 - sb[1]), status_text, font=status_font, fill=p_ink)

            # Divider 2
            sdraw.line((32, 164, sw - 32, 164), fill=s_ink, width=2)

            # Bottom row: Date & Receipt Number
            meta_line = f"{pay_date_str}  •  {receipt_no}"
            bot_text, bot_font = _fit_stamp_text(sdraw, meta_line, sw - 76, start_size=20, min_size=13, bold=True)
            bb = sdraw.textbbox((0, 0), bot_text, font=bot_font)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            sdraw.text(((sw - bw) // 2 - bb[0], 188 - bh // 2 - bb[1]), bot_text, font=bot_font, fill=p_ink)

            # Slight authentic hand-stamped tilt
            stamp_rot = stamp.rotate(6.5, resample=Image.Resampling.BICUBIC, expand=True)

            # --- 2. Assemble Composite Canvas (Stamp + High-Visibility Authorized Signature) ---
            from PIL import ImageEnhance

            cw, ch = 1200, 430
            canvas = Image.new("RGBA", (cw, ch), (255, 255, 255, 0))
            cdraw = ImageDraw.Draw(canvas)

            # Paste rectangular stamp on the left aligned cleanly with the signature block
            stamp_y = max(12, ch - stamp_rot.height - 28)
            canvas.alpha_composite(stamp_rot, (16, stamp_y))

            # Draw Authorized Signature line & caption on the right
            line_x1, line_x2, line_y = 530, 1180, 344
            cdraw.line((line_x1, line_y, line_x2, line_y), fill=primary_rgb + (235,), width=3)

            sig_center_x = (line_x1 + line_x2) // 2
            lbl_font = _load_stamp_font(22, bold=True)
            lbl_text = "AUTHORIZED SIGNATURE"
            lb = cdraw.textbbox((0, 0), lbl_text, font=lbl_font)
            cdraw.text((sig_center_x - (lb[2] - lb[0]) // 2 - lb[0], line_y + 14 - lb[1]), lbl_text, font=lbl_font, fill=primary_rgb + (245,))

            sub_text, sub_font = _fit_stamp_text(cdraw, f"OFFICIAL SEAL • {inst_name}", (line_x2 - line_x1), start_size=15, min_size=11, bold=False)
            sb2 = cdraw.textbbox((0, 0), sub_text, font=sub_font)
            cdraw.text((sig_center_x - (sb2[2] - sb2[0]) // 2 - sb2[0], line_y + 44 - sb2[1]), sub_text, font=sub_font, fill=(71, 85, 105, 235))

            # Composite clarity-boosted ink signature using saved zoom & X/Y placement
            if sig_path:
                sig_img = _enhance_signature_ink_clarity(Image.open(sig_path))
                max_sig_w, max_sig_h = 620, 290
                base_scale = min(max_sig_w / float(sig_img.width or 1), max_sig_h / float(sig_img.height or 1))
                final_scale = base_scale * sig_scale_val
                new_w = max(1, min(cw - 16, int(sig_img.width * final_scale)))
                new_h = max(1, min(ch - 10, int(sig_img.height * final_scale)))
                sig_resized = sig_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                sig_resized = ImageEnhance.Sharpness(sig_resized).enhance(1.35)

                sig_x = max(0, min(cw - new_w, sig_center_x - (new_w // 2) + sig_off_x))
                sig_y = max(0, min(ch - new_h, (line_y + 14) - new_h + sig_off_y))
                canvas.alpha_composite(sig_resized, (sig_x, sig_y))

            canvas.save(candidate_path, format="PNG", optimize=True)

        return os.path.abspath(candidate_path)
    except Exception as e:
        print(f"--- STAMP/SIGNATURE GENERATION NOTE: {e} ---")
        return None


def is_invoice_cleared(invoice):
    """
    Returns True ONLY when an invoice is settled in full (balance_due <= 0.00).
    Installments are always logged in history, but official receipts remain locked
    (both automatic and manual) until the invoice is completely cleared.
    """
    if not invoice:
        return False
    return invoice.balance_due <= Decimal('0.00') and (invoice.grand_total > Decimal('0.00') or invoice.is_paid)


def get_invoice_status_label(invoice):
    """
    Determines the live billing state for an invoice:
    PAID | OVERDUE | PARTIALLY PAID | ISSUED
    """
    if not invoice:
        return "ISSUED"
    balance_due = invoice.balance_due
    if invoice.is_paid or (invoice.grand_total > Decimal('0.00') and balance_due <= Decimal('0.00')):
        return "PAID"
    if invoice.due_date and invoice.due_date < timezone.localdate():
        return "OVERDUE"
    if invoice.total_paid > Decimal('0.00'):
        return "PARTIALLY PAID"
    return "ISSUED"


def get_invoice_stamp_asset(invoice, config):
    """
    Generates and caches a high-DPI transparent PNG for invoices combining:
    1) A tilted rectangular branded rubber stamp ('ISSUED', 'PARTIALLY PAID', 'PAID', or isolated crimson 'OVERDUE')
    2) The Authorized Signature line with the extracted real ink signature seated on it.
    """
    if not invoice:
        return None

    try:
        import hashlib
        from PIL import Image, ImageDraw

        theme = get_brand_theme(config)
        primary_ink_hex = theme['brand_primary_ink']
        secondary_ink_hex = _ensure_contrast(theme['brand_secondary'], '#FFFFFF', 4.0)
        primary_rgb = _hex_to_rgb(primary_ink_hex, (0, 33, 71))
        secondary_rgb = _hex_to_rgb(secondary_ink_hex, (158, 114, 30))

        inst_name = (config.institution_name.strip() if config and config.institution_name else "NANABILL").upper()
        status_label = get_invoice_status_label(invoice)
        is_overdue = (status_label == "OVERDUE")
        is_partial = (status_label == "PARTIALLY PAID")

        inv_no = f"#{invoice.invoice_number}".upper()
        if status_label == "PAID":
            issue_dt = invoice.date_created
            date_str = issue_dt.strftime('%d %b %Y').upper() if hasattr(issue_dt, 'strftime') else str(issue_dt).upper()
            meta_line = f"SETTLED  •  {inv_no}"
        elif invoice.due_date and hasattr(invoice.due_date, 'strftime'):
            due_str = invoice.due_date.strftime('%d %b %Y').upper()
            meta_line = f"DUE {due_str}  •  {inv_no}"
        else:
            issue_dt = invoice.date_created
            date_str = issue_dt.strftime('%d %b %Y').upper() if hasattr(issue_dt, 'strftime') else str(timezone.localdate()).upper()
            meta_line = f"{date_str}  •  {inv_no}"

        sig_path = None
        sig_mtime = "none"
        if config and getattr(config, 'signature', None):
            try:
                if config.signature.path and os.path.isfile(config.signature.path):
                    sig_path = config.signature.path
                    sig_mtime = str(int(os.path.getmtime(sig_path)))
            except Exception:
                sig_path = None

        stamp_dir = os.path.join(settings.MEDIA_ROOT, 'stamps')
        os.makedirs(stamp_dir, exist_ok=True)

        sig_scale_val = max(0.50, min(3.50, float(getattr(config, 'signature_scale', 1.00) or 1.00)))
        sig_off_x = max(-250, min(250, int(getattr(config, 'signature_offset_x', 0) or 0)))
        sig_off_y = max(-180, min(180, int(getattr(config, 'signature_offset_y', 0) or 0)))
        cache_seed = (
            f"invv2|{invoice.id}|{inst_name}|{status_label}|{meta_line}|"
            f"{primary_ink_hex}|{secondary_ink_hex}|{sig_mtime}|{sig_scale_val:.2f}|{sig_off_x}|{sig_off_y}"
        )
        digest = hashlib.md5(cache_seed.encode('utf-8')).hexdigest()[:12]
        filename = f"invstamp_i{invoice.id}_{digest}.png"
        candidate_path = os.path.join(stamp_dir, filename)

        if not os.path.isfile(candidate_path):
            prefix = f"invstamp_i{invoice.id}_"
            for old_file in os.listdir(stamp_dir):
                if old_file.startswith(prefix) and old_file != filename:
                    try:
                        os.remove(os.path.join(stamp_dir, old_file))
                    except OSError:
                        pass

            # --- 1. Build Crisp Rectangular Branded Rubber Stamp ---
            sw, sh = 560, 232
            stamp = Image.new("RGBA", (sw, sh), (255, 255, 255, 0))
            sdraw = ImageDraw.Draw(stamp)

            p_ink = primary_rgb + (232,)
            s_ink = secondary_rgb + (235,)
            crimson_fill = (185, 28, 28, 242)

            # Double rectangular executive frame strictly in business brand colors
            sdraw.rounded_rectangle((6, 6, sw - 6, sh - 6), radius=14, outline=p_ink, width=7)
            sdraw.rounded_rectangle((19, 19, sw - 19, sh - 19), radius=8, outline=s_ink, width=3)

            # Top row: Business / Institution Name
            top_text, top_font = _fit_stamp_text(sdraw, inst_name, sw - 76, start_size=26, min_size=14, bold=True)
            tb = sdraw.textbbox((0, 0), top_text, font=top_font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            sdraw.text(((sw - tw) // 2 - tb[0], 45 - th // 2 - tb[1]), top_text, font=top_font, fill=p_ink)

            # Divider 1
            sdraw.line((32, 74, sw - 32, 74), fill=s_ink, width=2)

            # Center band: Isolated crimson badge for OVERDUE; pure brand colors for ISSUED / PARTIALLY PAID / PAID
            if is_overdue:
                # 12px clean vertical separation from brand dividers so crimson and brand colors never mesh
                sdraw.rounded_rectangle((36, 86, sw - 36, 152), radius=8, fill=crimson_fill)
                status_text, status_font = _fit_stamp_text(sdraw, status_label, sw - 96, start_size=48, min_size=24, bold=True)
                sb = sdraw.textbbox((0, 0), status_text, font=status_font)
                stw, sth = sb[2] - sb[0], sb[3] - sb[1]
                sdraw.text(((sw - stw) // 2 - sb[0], 119 - sth // 2 - sb[1]), status_text, font=status_font, fill=(255, 255, 255, 255))
            else:
                band_fill = (secondary_rgb + (34,)) if is_partial else (primary_rgb + (24,))
                sdraw.rounded_rectangle(
                    (32, 83, sw - 32, 155),
                    radius=6,
                    fill=band_fill,
                    outline=s_ink if is_partial else None,
                    width=2 if is_partial else 0,
                )
                status_text, status_font = _fit_stamp_text(
                    sdraw,
                    status_label,
                    sw - 86,
                    start_size=42 if is_partial else 52,
                    min_size=24,
                    bold=True,
                )
                sb = sdraw.textbbox((0, 0), status_text, font=status_font)
                stw, sth = sb[2] - sb[0], sb[3] - sb[1]
                sdraw.text(((sw - stw) // 2 - sb[0], 119 - sth // 2 - sb[1]), status_text, font=status_font, fill=p_ink)

            # Divider 2
            sdraw.line((32, 164, sw - 32, 164), fill=s_ink, width=2)

            # Bottom row: Due/Status Date & Invoice Number
            bot_text, bot_font = _fit_stamp_text(sdraw, meta_line, sw - 76, start_size=20, min_size=13, bold=True)
            bb = sdraw.textbbox((0, 0), bot_text, font=bot_font)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            sdraw.text(((sw - bw) // 2 - bb[0], 188 - bh // 2 - bb[1]), bot_text, font=bot_font, fill=p_ink)

            # Slight authentic hand-stamped tilt (identical angle to receipts)
            stamp_rot = stamp.rotate(6.5, resample=Image.Resampling.BICUBIC, expand=True)

            # --- 2. Assemble Composite Canvas (Stamp + High-Visibility Authorized Signature) ---
            from PIL import ImageEnhance

            cw, ch = 1200, 430
            canvas = Image.new("RGBA", (cw, ch), (255, 255, 255, 0))
            cdraw = ImageDraw.Draw(canvas)

            stamp_y = max(12, ch - stamp_rot.height - 28)
            canvas.alpha_composite(stamp_rot, (16, stamp_y))

            line_x1, line_x2, line_y = 530, 1180, 344
            cdraw.line((line_x1, line_y, line_x2, line_y), fill=primary_rgb + (235,), width=3)

            sig_center_x = (line_x1 + line_x2) // 2
            lbl_font = _load_stamp_font(22, bold=True)
            lbl_text = "AUTHORIZED SIGNATURE"
            lb = cdraw.textbbox((0, 0), lbl_text, font=lbl_font)
            cdraw.text((sig_center_x - (lb[2] - lb[0]) // 2 - lb[0], line_y + 14 - lb[1]), lbl_text, font=lbl_font, fill=primary_rgb + (245,))

            sub_text, sub_font = _fit_stamp_text(cdraw, f"OFFICIAL SEAL • {inst_name}", (line_x2 - line_x1), start_size=15, min_size=11, bold=False)
            sb2 = cdraw.textbbox((0, 0), sub_text, font=sub_font)
            cdraw.text((sig_center_x - (sb2[2] - sb2[0]) // 2 - sb2[0], line_y + 44 - sb2[1]), sub_text, font=sub_font, fill=(71, 85, 105, 235))

            if sig_path:
                sig_img = _enhance_signature_ink_clarity(Image.open(sig_path))
                max_sig_w, max_sig_h = 620, 290
                base_scale = min(max_sig_w / float(sig_img.width or 1), max_sig_h / float(sig_img.height or 1))
                final_scale = base_scale * sig_scale_val
                new_w = max(1, min(cw - 16, int(sig_img.width * final_scale)))
                new_h = max(1, min(ch - 10, int(sig_img.height * final_scale)))
                sig_resized = sig_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                sig_resized = ImageEnhance.Sharpness(sig_resized).enhance(1.35)

                sig_x = max(0, min(cw - new_w, sig_center_x - (new_w // 2) + sig_off_x))
                sig_y = max(0, min(ch - new_h, (line_y + 14) - new_h + sig_off_y))
                canvas.alpha_composite(sig_resized, (sig_x, sig_y))

            canvas.save(candidate_path, format="PNG", optimize=True)

        return os.path.abspath(candidate_path)
    except Exception as e:
        print(f"--- INVOICE STAMP/SIGNATURE GENERATION NOTE: {e} ---")
        return None


def _normalize_hex(color_str, fallback):
    val = (color_str or "").strip()
    if re.match(r'^#[0-9a-fA-F]{6}$', val):
        return val.upper()
    return fallback


def _wcag_luminance(hex_color):
    h = hex_color.lstrip('#')
    if len(h) != 6:
        return 0.2
    channels = []
    for i in (0, 2, 4):
        c = int(h[i:i + 2], 16) / 255.0
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast_ratio(hex1, hex2):
    l1, l2 = _wcag_luminance(hex1), _wcag_luminance(hex2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_contrast(fg_hex, bg_hex, min_ratio=4.8):
    fg = _normalize_hex(fg_hex, '#002147')
    bg = _normalize_hex(bg_hex, '#FFFFFF')
    if _contrast_ratio(fg, bg) >= min_ratio:
        return fg
    bg_is_light = _wcag_luminance(bg) > 0.179
    target = (10, 15, 28) if bg_is_light else (255, 255, 255)
    h = fg.lstrip('#')
    r0, g0, b0 = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    for step in range(1, 45):
        t = step / 44.0
        r = round(r0 + (target[0] - r0) * t)
        g = round(g0 + (target[1] - g0) * t)
        b = round(b0 + (target[2] - b0) * t)
        cand = f"#{r:02X}{g:02X}{b:02X}"
        if _contrast_ratio(cand, bg) >= min_ratio:
            return cand
    return '#0F172A' if bg_is_light else '#FFFFFF'


def get_brand_theme(config):
    """
    Computes WCAG AA/AAA contrast-guaranteed color tokens for all PDFs and templates.
    Ensures text is always sharp on white paper, dark surfaces, and colored banners.
    """
    primary = _normalize_hex(getattr(config, 'primary_color', None), '#002147')
    secondary = _normalize_hex(getattr(config, 'secondary_color', None), '#D4AF37')

    # Exact WCAG 4.5:1 luminance threshold (0.179) for dark vs white foreground text
    primary_text = '#0F172A' if _wcag_luminance(primary) > 0.179 else '#FFFFFF'
    secondary_text = '#0F172A' if _wcag_luminance(secondary) > 0.179 else '#FFFFFF'

    # Readable brand inks on white PDF paper / light pages
    primary_ink = _ensure_contrast(primary, '#FFFFFF', 5.0)
    secondary_ink = _ensure_contrast(secondary, '#FFFFFF', 4.8)

    # Readable accent color when rendered inside a solid brand_primary banner
    banner_accent = _ensure_contrast(secondary, primary, 4.6)

    return {
        'brand_primary': primary,
        'brand_secondary': secondary,
        'brand_primary_text': primary_text,
        'brand_secondary_text': secondary_text,
        'brand_primary_ink': primary_ink,
        'brand_secondary_ink': secondary_ink,
        'brand_banner_accent': banner_accent,
    }


# --- PUBLIC COMMERCIAL LANDING PAGE ---
def landing_view(request):
    return render(request, 'invoices/landing.html')


def _get_hashed_client_ip(request):
    """Returns a salted SHA-256 hash of the visitor's IP for privacy-safe rate limiting."""
    import hashlib

    cf_ip = (request.META.get('HTTP_CF_CONNECTING_IP') or '').strip()
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').split(',')[0].strip()
    raw_ip = cf_ip or xff or (request.META.get('REMOTE_ADDR') or 'unknown').strip()
    secret = (getattr(settings, 'SECRET_KEY', '') or 'nanabill').encode('utf-8')
    return hashlib.sha256(b"nb-lead-ip-v1:" + secret + b":" + raw_ip.encode('utf-8')).hexdigest()


def _clean_inquiry_text(raw_val, max_len=100, fallback=""):
    cleaned = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', str(raw_val or ''))
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    return (cleaned or fallback)[:max_len]


@require_POST
def submit_portal_inquiry(request):
    """
    CSRF-protected, rate-limited, honeypot-hardened lead capture endpoint for the
    public landing page. Saves verified inquiries to PostgreSQL and alerts the
    business owner asynchronously without slowing down the visitor's WhatsApp handoff.
    """
    import time as time_mod
    from django.core.cache import cache

    # 1. Silent bot traps (honeypot + sub-second / forged timestamp check)
    honeypot = (request.POST.get('website_url') or '').strip()
    if honeypot:
        return JsonResponse({'ok': True, 'message': 'Thank you! Your request has been received.'})

    raw_loaded = (request.POST.get('form_loaded_at') or '').strip()
    if raw_loaded:
        try:
            loaded_ms = int(raw_loaded)
            elapsed_ms = int(time_mod.time() * 1000) - loaded_ms
            if elapsed_ms < 1200 or elapsed_ms > 86_400_000:
                return JsonResponse({'ok': True, 'message': 'Thank you! Your request has been received.'})
        except (TypeError, ValueError):
            return JsonResponse({'ok': True, 'message': 'Thank you! Your request has been received.'})

    # 2. Dual-layer IP rate limiting (burst: 1 per 20s, hourly cap: 5 per hour)
    ip_hash = _get_hashed_client_ip(request)
    burst_key = f"nb_lead_burst_{ip_hash}"
    hour_key = f"nb_lead_hour_{ip_hash}"

    if cache.get(burst_key):
        return JsonResponse(
            {'ok': False, 'message': 'Please wait a few seconds before submitting another request.'},
            status=429,
        )

    hour_count = int(cache.get(hour_key) or 0)
    if hour_count >= 5:
        return JsonResponse(
            {'ok': False, 'message': 'Too many requests from this network. Please try again in an hour or message us directly on WhatsApp.'},
            status=429,
        )

    # 3. Strict input validation & normalization
    full_name = _clean_inquiry_text(request.POST.get('full_name'), max_len=80)
    business_name = _clean_inquiry_text(request.POST.get('business_name'), max_len=100)
    e164_digits = normalize_whatsapp_phone(request.POST.get('whatsapp_phone'))
    raw_email = (request.POST.get('email') or '').strip()
    clean_email = _extract_valid_email(raw_email)

    raw_domain = (request.POST.get('custom_domain') or '').strip().lower()
    raw_domain = re.sub(r'^https?://', '', raw_domain).split('/', 1)[0].strip()
    clean_domain = (
        raw_domain[:140]
        if (raw_domain and re.match(r'^[a-z0-9.-]+\.[a-z]{2,}$', raw_domain))
        else ''
    )

    allowed_industries = {
        'Agency / Creative Studio',
        'School / Academy',
        'Importer / Supplier / Wholesale',
        'Clinic / Healthcare / Lab',
        'Real Estate / Construction',
        'Consulting / Freelance Services',
        'Other Business',
    }
    raw_industry = _clean_inquiry_text(request.POST.get('industry'), max_len=60)
    industry = raw_industry if raw_industry in allowed_industries else 'Other Business'

    allowed_plans = {
        'Individual License — 6 Logins (₵2,000/yr)',
        'Corporate License — Unlimited + Branches (₵3,000/yr)',
    }
    raw_plan = _clean_inquiry_text(request.POST.get('plan_choice'), max_len=80)
    plan_choice = raw_plan if raw_plan in allowed_plans else 'Individual License — 6 Logins (₵2,000/yr)'

    if len(full_name) < 2:
        return JsonResponse({'ok': False, 'message': 'Please enter your full name.'}, status=400)
    if len(business_name) < 2:
        return JsonResponse({'ok': False, 'message': 'Please enter your business or organization name.'}, status=400)
    if not e164_digits:
        return JsonResponse({'ok': False, 'message': 'Please enter a valid WhatsApp phone number.'}, status=400)
    if not clean_email:
        return JsonResponse({'ok': False, 'message': 'Please enter a valid email address.'}, status=400)

    formatted_phone = f"+{e164_digits}"

    # Apply rate-limit markers only for validated requests
    cache.set(burst_key, 1, timeout=20)
    cache.set(hour_key, hour_count + 1, timeout=3600)

    # 4. Prevent duplicate rows/emails if visitor clicks twice within 10 minutes
    recent_cutoff = timezone.now() - timedelta(minutes=10)
    existing = PortalInquiry.objects.filter(
        whatsapp_phone=formatted_phone,
        created_at__gte=recent_cutoff,
    ).first()
    if existing:
        return JsonResponse({'ok': True, 'duplicate': True, 'inquiry_id': existing.id})

    inquiry = PortalInquiry.objects.create(
        full_name=full_name,
        business_name=business_name,
        whatsapp_phone=formatted_phone,
        email=clean_email,
        custom_domain=clean_domain,
        industry=industry,
        plan_choice=plan_choice,
        ip_hash=ip_hash,
    )

    # 5. Notify owner inbox asynchronously so response returns in milliseconds
    inquiry_id = inquiry.id

    def _notify_owner_lead():
        from django.db import close_old_connections

        close_old_connections()
        try:
            config = SystemConfiguration.objects.order_by('id').first()
            owner_emails = _get_owner_notification_emails(None, config)
            if not owner_emails:
                return
            connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(config)
            wa_reply_link = f"https://wa.me/{e164_digits}"
            subject = f"New NanaBill Portal Lead: {business_name} ({full_name})"[:255]
            summary_rows = [
                ("Lead ID", f"#LEAD-{inquiry_id}"),
                ("Contact Name", full_name),
                ("Business / Org", business_name),
                ("WhatsApp Number", formatted_phone),
                ("Email Address", clean_email),
                ("Custom Domain", clean_domain or "None provided (guided setup requested)"),
                ("Industry", industry),
                ("Annual Plan", plan_choice),
                ("Submitted At", timezone.localtime(timezone.now()).strftime('%d %b %Y, %I:%M %p')),
            ]
            plain_body = (
                f"Hello {sender_name} Team,\n\n"
                f"A new business just requested a branded NanaBill portal walkthrough:\n\n"
                + "\n".join(f"• {k}: {v}" for k, v in summary_rows)
                + f"\n\nDirect WhatsApp Reply: {wa_reply_link}\n\n"
                f"Kind regards,\nWolvatarr - Developers of NanaBill"
            )
            lead_email = _build_transactional_email(
                subject=subject,
                text_body=plain_body,
                from_email=from_email,
                to_emails=owner_emails,
                reply_to=[reply_email],
                connection=connection,
                config=config,
                sender_name=sender_name,
                heading=f"New Portal Lead — {business_name}",
                greeting=f"Hello {sender_name} Team,",
                intro_paragraphs=[
                    f"{full_name} from {business_name} just submitted a branded portal setup request from your landing page."
                ],
                summary_rows=summary_rows,
                cta_url=wa_reply_link,
                cta_label=f"Chat with {full_name} on WhatsApp",
                closing_note="This lead has been saved securely in your Django Admin under Portal Inquiries.",
                doc_badge="New Portal Lead",
                footer_note="Automated lead capture alert from your NanaBill public landing page.",
                sign_off_name="Wolvatarr - Developers of NanaBill",
            )
            _send_email_with_fresh_connection(lead_email, label="PORTAL LEAD ALERT")
        except Exception as lead_err:
            print(f"PORTAL LEAD EMAIL NOTE: {lead_err}")
        finally:
            close_old_connections()

    threading.Thread(target=_notify_owner_lead, daemon=True, name="nanabill-lead-notify").start()

    return JsonResponse({'ok': True, 'inquiry_id': inquiry.id})
    

# --- UPDATED DASHBOARD VIEW ---
@login_required 
def dashboard(request):
    workspace = get_request_workspace(request)
    config = workspace
    _reconcile_pending_paystack_transactions(request=request, max_checks=4)

    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    query = request.GET.get('q')
    all_invoices = scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch)
    
    # Fetch the latest 10 activities strictly inside THIS Business Vault
    recent_activities = scope_queryset_by_workspace(
        ActivityLog.objects.select_related('user').all(),
        workspace,
    )[:10]
    
    # 1. Identify EVERY unique currency used in this Business Vault's invoices
    used_currencies = all_invoices.values_list('currency', flat=True).distinct()
    
    # 2. Get Paid Totals grouped by currency (isolated to Business Vault + active Branch)
    revenue_by_currency = (
        scope_queryset_for_tenant(
            Payment.objects.all(),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        )
        .values('invoice__currency')
        .annotate(total=Sum('amount'))
        .order_by('invoice__currency')
    )
    
    # Map revenue for quick lookup
    revenue_dict = {
        item['invoice__currency']: item['total'] or Decimal('0.00') 
        for item in revenue_by_currency
    }

    # 3. Build the breakdown for EVERY currency found
    pending_metrics = []
    for curr in used_currencies:
        if not curr:
            continue 
            
        items_total = scope_queryset_for_tenant(
            InvoiceItem.objects.filter(invoice__currency=curr),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ).aggregate(
            total=Sum(F('quantity') * F('rate'))
        )['total'] or Decimal('0.00')
        
        fees_total = all_invoices.filter(currency=curr).aggregate(
            total_fees=Sum(F('application_fee') + F('tuition_fee'))
        )['total_fees'] or Decimal('0.00')
        
        total_billed = items_total + fees_total
        total_collected = revenue_dict.get(curr, Decimal('0.00'))
        total_owed = total_billed - total_collected
        
        pending_metrics.append({
            'currency': curr,
            'amount': total_owed,
            'collected': total_collected,
            'total_billed': total_billed
        })

    total_count = all_invoices.count()
    pending_count = all_invoices.filter(is_paid=False).count()

    # 4. Search & Pagination Logic
    qs = all_invoices.select_related('student', 'branch').prefetch_related('payments', 'items', 'paystack_transactions').order_by('-date_created')
    if query:
        qs = qs.filter(
            Q(student__full_name__icontains=query) | 
            Q(student__index_number__icontains=query) |
            Q(invoice_number__icontains=query)
        ).distinct()
    
    paginator = Paginator(qs, 10) 
    page_number = request.GET.get('page')
    invoices = paginator.get_page(page_number)
    trigger_throttled_dashboard_reminders(request, config)
    today = timezone.localdate()
    for inv in invoices:
        dual = _get_invoice_dual_currency_metrics(inv, config)
        total_amt = dual['disp_total_billed']
        paid_amt = dual['disp_total_paid']
        bal_amt = dual['disp_balance_due']

        inv.wa_total_billed = total_amt
        inv.wa_paid_amt = paid_amt
        inv.wa_balance_due = bal_amt
        inv.is_foreign_currency = dual['is_foreign_currency']
        inv.fx_rate = dual['fx_rate']
        inv.disp_total_billed_fmt = dual['disp_total_billed_fmt']
        inv.disp_total_paid_fmt = dual['disp_total_paid_fmt']
        inv.disp_balance_due_fmt = dual['disp_balance_due_fmt']
        inv.ghs_total_billed_fmt = dual['ghs_total_billed_fmt']
        inv.ghs_total_paid_fmt = dual['ghs_total_paid_fmt']
        inv.ghs_balance_due_fmt = dual['ghs_balance_due_fmt']
        inv.wa_pdf_url = build_public_pdf_url(request, 'public_invoice_pdf', 'inv', inv.id)
        inv.wa_pay_url = build_invoice_payment_url(request, inv, config)

        if inv.is_paid or (total_amt > Decimal('0.00') and bal_amt <= Decimal('0.00')):
            inv.dashboard_status = 'PAID'
            inv.wa_status = 'PAID'
            inv.is_locked = True
        elif paid_amt > Decimal('0.00'):
            inv.dashboard_status = 'PARTIALLY PAID'
            inv.wa_status = 'OVERDUE' if (inv.due_date and inv.due_date < today) else 'PARTIALLY PAID'
            inv.is_locked = False
        else:
            inv.dashboard_status = 'UNPAID'
            inv.wa_status = 'OVERDUE' if (inv.due_date and inv.due_date < today) else 'ISSUED'
            inv.is_locked = False
        
    license_status = get_license_status(config)
    seat_pct = (
        0
        if license_status['is_corporate']
        else min(100, int((license_status['used_seats'] / max(1, license_status['seat_limit'] or 6)) * 100))
    )

    # Corporate Head Office Multi-Branch Operations Deck (1 batched query, strictly inside THIS Business Vault)
    branch_cards = []
    if workspace and license_status['is_corporate'] and active_branch is None and is_workspace_owner(request.user):
        active_branches_qs = list(
            Branch.objects.filter(workspace=workspace, is_active=True)
            .annotate(
                staff_count=Count('staff_profiles', distinct=True),
                client_count=Count('clients', distinct=True),
            )
            .order_by('-is_head_office', 'name')
        )
        if active_branches_qs:
            branch_ids = [b.id for b in active_branches_qs]
            branch_invoices = list(
                Invoice.objects.filter(workspace=workspace, branch_id__in=branch_ids)
                .prefetch_related('items', 'payments')
            )
            invs_by_branch = {}
            for binv in branch_invoices:
                invs_by_branch.setdefault(binv.branch_id, []).append(binv)

            base_curr = (config.base_currency if config and config.base_currency else 'GHS').strip().upper()
            for br in active_branches_qs:
                b_invs = invs_by_branch.get(br.id, [])
                collected_map = {}
                outstanding_map = {}
                br_pending = 0
                br_paid = 0

                for binv in b_invs:
                    c_code = (binv.currency or base_curr).strip().upper()
                    gt = Decimal(binv.grand_total or 0)
                    tp = Decimal(binv.total_paid or 0)
                    bal = max(Decimal('0.00'), gt - tp)
                    collected_map[c_code] = collected_map.get(c_code, Decimal('0.00')) + tp
                    if binv.is_paid or (gt > Decimal('0.00') and bal <= Decimal('0.00')):
                        br_paid += 1
                    else:
                        br_pending += 1
                        outstanding_map[c_code] = outstanding_map.get(c_code, Decimal('0.00')) + bal

                all_br_currs = list(dict.fromkeys(list(collected_map.keys()) + list(outstanding_map.keys())))
                primary_curr = base_curr if (base_curr in all_br_currs or not all_br_currs) else all_br_currs[0]
                extra_currs = [c for c in all_br_currs if c != primary_curr]

                branch_cards.append({
                    'branch': br,
                    'staff_count': br.staff_count,
                    'client_count': br.client_count,
                    'invoice_count': len(b_invs),
                    'paid_count': br_paid,
                    'pending_count': br_pending,
                    'primary_currency': primary_curr,
                    'collected_fmt': f"{collected_map.get(primary_curr, Decimal('0.00')):,.2f}",
                    'outstanding_fmt': f"{outstanding_map.get(primary_curr, Decimal('0.00')):,.2f}",
                    'extra_currencies': ", ".join(extra_currs),
                })

    return render(request, 'invoices/dashboard.html', {
        'invoices': invoices,
        'query': query,
        'revenue_metrics': revenue_by_currency,
        'pending_metrics': pending_metrics,
        'total_count': total_count,
        'pending_count': pending_count,
        'recent_activities': recent_activities,
        'whatsapp_feature_live': is_whatsapp_live(workspace),
        'branch_cards': branch_cards,
        'seat_pct': seat_pct,
    })

# --- UPDATED FULL HISTORY VIEW ---
@login_required
def system_activity_log(request):
    if not is_workspace_owner(request.user):
        messages.error(request, "Only the Workspace Owner or Administrator can inspect the system activity log.")
        return redirect('dashboard')
    workspace = get_request_workspace(request)
    activities_list = scope_queryset_by_workspace(ActivityLog.objects.all(), workspace).select_related('user')
    paginator = Paginator(activities_list, 50)
    page_number = request.GET.get('page')
    activities = paginator.get_page(page_number)
    return render(request, 'invoices/system_activity_log.html', {'activities': activities})

REPORT_ALLOWED_CURRENCIES = ('GHS', 'USD', 'EUR', 'GBP')
REPORT_ALLOWED_PERIODS = (
    ('all', 'All Time'),
    ('month', 'This Month'),
    ('quarter', 'This Quarter'),
    ('year', 'This Year'),
)
REPORT_PERIOD_LABELS = dict(REPORT_ALLOWED_PERIODS) 
REPORT_PAYMENT_MODE_META = (
    ('momo', 'Mobile Money (MoMo)', '#F59E0B'),
    ('card', 'Card (Visa / Mastercard)', '#8B5CF6'),
    ('bank', 'Bank Transfer', '#0EA5E9'),
    ('cash', 'Cash', '#10B981'),
)


def _normalize_report_mode_key(raw_label, fallback_method='cash'):
    val = str(raw_label or '').strip().lower()
    if 'momo' in val or 'mobile' in val:
        return 'momo'
    if any(k in val for k in ('card', 'visa', 'master', 'verve', 'amex')):
        return 'card'
    if 'bank' in val or 'transfer' in val:
        return 'bank'
    if 'cash' in val:
        return 'cash'
    fb = str(fallback_method or 'cash').strip().lower()
    return fb if fb in ('momo', 'card', 'bank', 'cash') else 'cash'


def _shift_year_month(year, month, delta_months):
    total_months = (year * 12 + (month - 1)) + delta_months
    return total_months // 12, (total_months % 12) + 1


def _get_period_start_date(period_key, today):
    if period_key == 'month':
        return date(today.year, today.month, 1)
    if period_key == 'quarter':
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        return date(today.year, q_start_month, 1)
    if period_key == 'year':
        return date(today.year, 1, 1)
    return None


def _extract_installment_events(payment, invoice, online_txs):
    """
    Splits a consolidated Payment record into individual dated installment events
    (preserving each installment's exact date, mode, and amount) while guaranteeing
    total mathematical parity with payment.amount.
    """
    events = []
    pay_amt = Decimal(payment.amount or 0)
    if pay_amt <= Decimal('0.00'):
        return events

    used_tx_ids = set()

    def _match_online_channel(raw_date_obj, amt_dec):
        for tx in online_txs:
            if tx.id in used_tx_ids:
                continue
            tx_dt = tx.verified_at or tx.created_at
            tx_date = timezone.localdate(tx_dt) if tx_dt else None
            amt_match = abs(Decimal(tx.invoice_credit_amount or 0) - amt_dec) <= Decimal('0.01')
            if amt_match and (not raw_date_obj or not tx_date or tx_date == raw_date_obj):
                used_tx_ids.add(tx.id)
                return tx.payment_instrument or tx.channel or ''
        return ''

    log_lines = [ln.strip() for ln in (payment.payment_log or '').splitlines() if ln.strip()]
    parsed = []
    parsed_total = Decimal('0.00')

    for ln in log_lines:
        match = re.match(
            r'^(\d{4}-\d{2}-\d{2})(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[APap][Mm])?)?:\s*(?:[A-Z]{2,4}₵?|GH₵|\$|€|£)?\s*([\d,]+(?:\.\d+)?)\s*\((.+)\)\s*$',
            ln,
        )
        if not match:
            continue
        try:
            ev_date = datetime.strptime(match.group(1).strip(), '%Y-%m-%d').date()
            ev_amt = Decimal(match.group(2).replace(',', ''))
        except Exception:
            continue
        if ev_amt <= Decimal('0.00'):
            continue

        raw_method = match.group(3).strip()
        online_hint = _match_online_channel(ev_date, ev_amt)
        mode_key = _normalize_report_mode_key(online_hint or raw_method, fallback_method=payment.method)
        parsed.append({
            'date': ev_date,
            'amount': ev_amt,
            'mode': mode_key,
            'invoice': invoice,
        })
        parsed_total += ev_amt

    if parsed and abs(parsed_total - pay_amt) <= Decimal('0.05'):
        return parsed

    ev_date = payment.date or (timezone.localdate(invoice.date_created) if invoice and invoice.date_created else timezone.localdate())
    online_hint = _match_online_channel(ev_date, pay_amt)
    mode_key = _normalize_report_mode_key(online_hint or payment.method, fallback_method=payment.method)
    return [{
        'date': ev_date,
        'amount': pay_amt,
        'mode': mode_key,
        'invoice': invoice,
    }]


def _build_executive_reports_matrix(today=None, currencies=None, periods=None, workspace=None, active_branch=None):
    """
    Single-source executive analytics engine.
    Strictly scoped to the caller's Business Vault & active Branch with zero cross-tenant leakage.
    """
    from urllib.parse import quote
    from django.urls import reverse

    if today is None:
        today = timezone.localdate()
    next_30_days = today + timedelta(days=30)

    target_currencies = tuple(currencies) if currencies else REPORT_ALLOWED_CURRENCIES
    target_periods = tuple(periods) if periods else tuple(k for k, _ in REPORT_ALLOWED_PERIODS)

    # Strictly scoped to workspace (fail-closed) + active_branch
    all_invoices = list(
        scope_queryset_for_tenant(
            Invoice.objects.filter(currency__in=target_currencies),
            workspace,
            active_branch,
        )
        .select_related('student', 'branch')
        .prefetch_related('items', 'payments')
    )
    all_online_txs = list(
        scope_queryset_for_tenant(
            PaystackTransaction.objects.filter(
                processed=True,
                status='SUCCESS',
                invoice_currency__in=target_currencies,
            ),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ).order_by('verified_at', 'created_at', 'id')
    )

    txs_by_invoice = {}
    txs_by_currency = {c: [] for c in target_currencies}
    for tx in all_online_txs:
        txs_by_invoice.setdefault(tx.invoice_id, []).append(tx)
        curr_code = (tx.invoice_currency or 'GHS').strip().upper()
        if curr_code in txs_by_currency:
            txs_by_currency[curr_code].append(tx)

    invoices_by_currency = {c: [] for c in target_currencies}
    events_by_currency = {c: [] for c in target_currencies}

    for inv in all_invoices:
        curr_code = (inv.currency or 'GHS').strip().upper()
        if curr_code not in invoices_by_currency:
            continue
        inv_created_date = timezone.localdate(inv.date_created) if inv.date_created else today
        inv_grand_total = Decimal(inv.grand_total or 0)
        inv_total_paid = Decimal(inv.total_paid or 0)
        inv_balance_due = max(Decimal('0.00'), inv_grand_total - inv_total_paid)
        inv_cleared = bool(inv.is_paid or (inv_grand_total > Decimal('0.00') and inv_balance_due <= Decimal('0.00')))

        invoices_by_currency[curr_code].append({
            'obj': inv,
            'created_date': inv_created_date,
            'due_date': inv.due_date,
            'grand_total': inv_grand_total,
            'total_paid': inv_total_paid,
            'balance_due': Decimal('0.00') if inv_cleared else inv_balance_due,
            'is_cleared': inv_cleared,
            'items': list(inv.items.all()),
            'student': inv.student,
        })

        inv_txs = txs_by_invoice.get(inv.id, [])
        for pay in inv.payments.all():
            events_by_currency[curr_code].extend(_extract_installment_events(pay, inv, inv_txs))

    dashboard_base_url = reverse('dashboard')
    matrix = {}
    currency_has_data = {}

    for curr in target_currencies:
        curr_invs = invoices_by_currency[curr]
        curr_events = events_by_currency[curr]
        curr_txs = txs_by_currency[curr]
        currency_has_data[curr] = bool(curr_invs or curr_events)

        matrix[curr] = {}

        # Pre-compute 30-day expected cashflow (true remaining balances due within 30 days)
        expected_30d = Decimal('0.00')
        expected_30d_count = 0
        for row in curr_invs:
            if not row['is_cleared'] and row['balance_due'] > Decimal('0.00') and row['due_date']:
                if today <= row['due_date'] <= next_30_days:
                    expected_30d += row['balance_due']
                    expected_30d_count += 1

        for period_key in target_periods:
            p_start = _get_period_start_date(period_key, today)
            p_invs = [r for r in curr_invs if (p_start is None or r['created_date'] >= p_start)]
            p_events = [e for e in curr_events if (p_start is None or e['date'] >= p_start)]
            p_txs = [
                t for t in curr_txs
                if p_start is None or (timezone.localdate(t.verified_at or t.created_at) >= p_start)
            ]

            total_billed = sum((r['grand_total'] for r in p_invs), Decimal('0.00'))
            total_collected = sum((e['amount'] for e in p_events), Decimal('0.00'))
            invoice_count = len(p_invs)
            paid_invoice_count = sum(1 for r in p_invs if r['is_cleared'])

            # True Outstanding & Aging Radar across open invoices in this slice
            aging_buckets = {
                'current': {'key': 'current', 'label': 'Current (Not Yet Due)', 'short_label': 'Current', 'color': '#0EA5E9', 'amount': Decimal('0.00'), 'count': 0, 'accounts': []},
                '1_30': {'key': '1_30', 'label': '1–30 Days Overdue', 'short_label': '1–30 Days', 'color': '#F59E0B', 'amount': Decimal('0.00'), 'count': 0, 'accounts': []},
                '31_60': {'key': '31_60', 'label': '31–60 Days Overdue', 'short_label': '31–60 Days', 'color': '#F97316', 'amount': Decimal('0.00'), 'count': 0, 'accounts': []},
                '60_plus': {'key': '60_plus', 'label': '60+ Days Overdue', 'short_label': '60+ Days', 'color': '#DC2626', 'amount': Decimal('0.00'), 'count': 0, 'accounts': []},
            }

            outstanding_total = Decimal('0.00')
            outstanding_overdue = Decimal('0.00')
            outstanding_upcoming = Decimal('0.00')
            overdue_invoice_count = 0

            for r in p_invs:
                if r['is_cleared'] or r['balance_due'] <= Decimal('0.00'):
                    continue
                bal = r['balance_due']
                outstanding_total += bal
                days_over = (today - r['due_date']).days if r['due_date'] else 0

                if days_over <= 0:
                    b_key = 'current'
                    outstanding_upcoming += bal
                elif days_over <= 30:
                    b_key = '1_30'
                    outstanding_overdue += bal
                    overdue_invoice_count += 1
                elif days_over <= 60:
                    b_key = '31_60'
                    outstanding_overdue += bal
                    overdue_invoice_count += 1
                else:
                    b_key = '60_plus'
                    outstanding_overdue += bal
                    overdue_invoice_count += 1

                inv_obj = r['obj']
                stu = r['student']
                aging_buckets[b_key]['amount'] += bal
                aging_buckets[b_key]['count'] += 1
                aging_buckets[b_key]['accounts'].append({
                    'client_name': stu.full_name if stu else 'Unassigned Account',
                    'client_code': stu.index_number if stu else '',
                    'invoice_id': inv_obj.id,
                    'invoice_number': inv_obj.invoice_number,
                    'total_billed': float(r['grand_total']),
                    'total_paid': float(r['total_paid']),
                    'balance_due': float(bal),
                    'due_date': r['due_date'].strftime('%d %b %Y') if r['due_date'] else 'N/A',
                    'days_overdue': max(0, days_over),
                    'status': 'Partially Paid' if r['total_paid'] > Decimal('0.00') else 'Unpaid',
                    'record_payment_url': reverse('record_payment', args=[inv_obj.id]),
                    'dashboard_url': f"{dashboard_base_url}?q={quote(inv_obj.invoice_number)}",
                })

            for b in aging_buckets.values():
                b['accounts'].sort(key=lambda x: (-x['balance_due'], -x['days_overdue']))

            # Collection efficiency (ratio of collected to billed, clean 0-100 bar)
            if total_billed > Decimal('0.00'):
                efficiency_val = float((total_collected / total_billed) * Decimal('100'))
            elif total_collected > Decimal('0.00'):
                efficiency_val = 100.0
            else:
                efficiency_val = 0.0

            # Collection speed (average days before/after due date across installment events)
            vel_diffs = []
            for ev in p_events:
                inv_obj = ev['invoice']
                if inv_obj and inv_obj.due_date and ev['date']:
                    vel_diffs.append((inv_obj.due_date - ev['date']).days)
            velocity_days = round(sum(vel_diffs) / len(vel_diffs), 1) if vel_diffs else 0.0
            velocity_samples = len(vel_diffs)

            # Payment Mode Breakdown (MoMo / Card / Bank Transfer / Cash)
            mode_totals = {k: Decimal('0.00') for k, _, _ in REPORT_PAYMENT_MODE_META}
            mode_counts = {k: 0 for k, _, _ in REPORT_PAYMENT_MODE_META}
            for ev in p_events:
                mk = ev['mode'] if ev['mode'] in mode_totals else 'cash'
                mode_totals[mk] += ev['amount']
                mode_counts[mk] += 1

            payment_modes = []
            for mk, m_label, m_color in REPORT_PAYMENT_MODE_META:
                amt = mode_totals[mk]
                pct = float((amt / total_collected) * Decimal('100')) if total_collected > Decimal('0.00') else 0.0
                payment_modes.append({
                    'key': mk,
                    'label': m_label,
                    'color': m_color,
                    'amount': float(amt),
                    'count': mode_counts[mk],
                    'share_pct': round(pct, 1),
                })

            # Paystack Online Settlement Summary (verified GHS settlements)
            ps_gross = sum((Decimal(t.ghs_charge_amount or 0) for t in p_txs), Decimal('0.00'))
            ps_gateway_fees = sum((Decimal(t.paystack_fee_ghs or 0) for t in p_txs), Decimal('0.00'))
            ps_platform_fees = sum((Decimal(t.platform_fee_ghs or 0) for t in p_txs), Decimal('0.00'))
            ps_net = sum((Decimal(t.net_settlement_ghs or 0) for t in p_txs), Decimal('0.00'))
            paystack_summary = {
                'tx_count': len(p_txs),
                'gross_ghs': float(ps_gross),
                'gateway_fees_ghs': float(ps_gateway_fees),
                'platform_fees_ghs': float(ps_platform_fees),
                'total_fees_ghs': float(ps_gateway_fees + ps_platform_fees),
                'net_settlement_ghs': float(ps_net),
            }

            # Monthly Cashflow Trend (12 months Jan-Dec for This Year; rolling 6 months for Month/Quarter/All Time)
            if period_key == 'year':
                trend_slots = [(today.year, m) for m in range(1, 13)]
            else:
                trend_slots = [_shift_year_month(today.year, today.month, offset) for offset in range(-5, 1)]

            trend_billed_map = {slot: Decimal('0.00') for slot in trend_slots}
            trend_collected_map = {slot: Decimal('0.00') for slot in trend_slots}

            for r in curr_invs:
                slot = (r['created_date'].year, r['created_date'].month)
                if slot in trend_billed_map:
                    trend_billed_map[slot] += r['grand_total']

            for ev in curr_events:
                slot = (ev['date'].year, ev['date'].month)
                if slot in trend_collected_map:
                    trend_collected_map[slot] += ev['amount']

            trend_labels = [
                date(y, m, 1).strftime('%b') if period_key == 'year' else date(y, m, 1).strftime('%b %y')
                for y, m in trend_slots
            ]
            cashflow_trend = {
                'subtitle': f"Jan – Dec {today.year}" if period_key == 'year' else "Last 6 Months (Billed vs. Collected)",
                'labels': trend_labels,
                'billed': [float(trend_billed_map[s]) for s in trend_slots],
                'collected': [float(trend_collected_map[s]) for s in trend_slots],
            }

            # Top Clients / Accounts by Verified Collected Revenue
            client_rev = {}
            for ev in p_events:
                inv_obj = ev['invoice']
                stu = inv_obj.student if inv_obj else None
                c_key = stu.id if stu else f"anon_{inv_obj.id if inv_obj else 0}"
                if c_key not in client_rev:
                    client_rev[c_key] = {
                        'client_name': stu.full_name if stu else 'Unassigned Account',
                        'client_code': stu.index_number if stu else 'N/A',
                        'revenue': Decimal('0.00'),
                        'invoice_ids': set(),
                    }
                client_rev[c_key]['revenue'] += ev['amount']
                if inv_obj:
                    client_rev[c_key]['invoice_ids'].add(inv_obj.id)

            ranked_clients = sorted(
                (v for v in client_rev.values() if v['revenue'] > Decimal('0.00')),
                key=lambda x: x['revenue'],
                reverse=True,
            )[:10]

            top_clients = []
            for rank_idx, c_row in enumerate(ranked_clients, start=1):
                share = float((c_row['revenue'] / total_collected) * Decimal('100')) if total_collected > Decimal('0.00') else 0.0
                top_clients.append({
                    'rank': rank_idx,
                    'client_name': c_row['client_name'],
                    'client_code': c_row['client_code'],
                    'revenue': float(c_row['revenue']),
                    'share_pct': round(share, 1),
                    'invoice_count': len(c_row['invoice_ids']),
                })

            # Service & Line-Item Performance Breakdown (includes legacy app/tuition fees only when > 0)
            svc_map = {}

            def _add_service(desc_raw, val_dec):
                desc = (desc_raw or '').strip() or 'General Service'
                if desc not in svc_map:
                    svc_map[desc] = {'description': desc, 'usage_count': 0, 'total_value': Decimal('0.00')}
                svc_map[desc]['usage_count'] += 1
                svc_map[desc]['total_value'] += val_dec

            for r in p_invs:
                for it in r['items']:
                    _add_service(it.description, Decimal(it.quantity or 0) * Decimal(it.rate or 0))
                inv_obj = r['obj']
                if inv_obj.application_fee and inv_obj.application_fee > Decimal('0.00'):
                    _add_service('Application Fee', Decimal(inv_obj.application_fee))
                if inv_obj.tuition_fee and inv_obj.tuition_fee > Decimal('0.00'):
                    _add_service('Tuition Fee', Decimal(inv_obj.tuition_fee))

            sorted_svcs = sorted(svc_map.values(), key=lambda x: x['total_value'], reverse=True)
            service_stats = []
            for s_row in sorted_svcs:
                share = float((s_row['total_value'] / total_billed) * Decimal('100')) if total_billed > Decimal('0.00') else 0.0
                service_stats.append({
                    'description': s_row['description'],
                    'usage_count': s_row['usage_count'],
                    'total_value': float(s_row['total_value']),
                    'share_pct': round(share, 1),
                })

            aging_list = []
            for b_key in ('current', '1_30', '31_60', '60_plus'):
                b = aging_buckets[b_key]
                aging_list.append({
                    'key': b['key'],
                    'label': b['label'],
                    'short_label': b['short_label'],
                    'color': b['color'],
                    'amount': float(b['amount']),
                    'count': b['count'],
                    'accounts': b['accounts'],
                })

            matrix[curr][period_key] = {
                'currency': curr,
                'period': period_key,
                'period_label': REPORT_PERIOD_LABELS.get(period_key, 'All Time'),
                'invoice_count': invoice_count,
                'paid_invoice_count': paid_invoice_count,
                'payment_count': len(p_events),
                'total_billed': float(total_billed),
                'total_collected': float(total_collected),
                'outstanding_total': float(outstanding_total),
                'outstanding_overdue': float(outstanding_overdue),
                'outstanding_upcoming': float(outstanding_upcoming),
                'overdue_invoice_count': overdue_invoice_count,
                'efficiency': round(efficiency_val, 1),
                'velocity_days': velocity_days,
                'velocity_samples': velocity_samples,
                'expected_inflow': float(expected_30d),
                'expected_inflow_count': expected_30d_count,
                'cashflow_trend': cashflow_trend,
                'payment_modes': payment_modes,
                'paystack_summary': paystack_summary,
                'aging': aging_list,
                'top_clients': top_clients,
                'service_stats': service_stats,
            }

    return matrix, currency_has_data


@login_required
def reports_view(request):
    from .ai_reports_engine import (
        AI_LEGAL_DISCLAIMER,
        build_annual_financial_intelligence,
        get_available_fiscal_years,
    )

    if not can_view_reports(request.user):
        messages.error(request, "Access restricted: Executive Reports have been blocked for your login by the Workspace Owner.")
        return redirect('dashboard')
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    raw_currency = (request.GET.get('currency') or 'GHS').strip().upper()
    selected_currency = raw_currency if raw_currency in REPORT_ALLOWED_CURRENCIES else 'GHS'

    raw_period = (request.GET.get('period') or 'all').strip().lower()
    selected_period = raw_period if raw_period in REPORT_PERIOD_LABELS else 'all'

    available_years = get_available_fiscal_years(workspace, active_branch)
    raw_fy = (request.GET.get('fy') or '').strip()
    selected_fy = int(raw_fy) if raw_fy.isdigit() else available_years[0]

    matrix, currency_has_data = _build_executive_reports_matrix(
        workspace=workspace,
        active_branch=active_branch,
    )
    active_report = matrix[selected_currency][selected_period]

    # Build annual intelligence across all 4 currencies for instant zero-reload currency switching
    annual_matrix = {
        curr: build_annual_financial_intelligence(
            workspace=workspace,
            currency=curr,
            fiscal_year=selected_fy,
            active_branch=active_branch,
            user=request.user,
        )
        for curr in REPORT_ALLOWED_CURRENCIES
    }
    active_annual = annual_matrix[selected_currency]

    return render(request, 'invoices/reports.html', {
        'active_report': active_report,
        'reports_matrix': matrix,
        'annual_report': active_annual,
        'annual_matrix': annual_matrix,
        'available_years': available_years,
        'selected_fy': selected_fy,
        'ai_disclaimer': AI_LEGAL_DISCLAIMER,
        'ai_hybrid_live': bool(getattr(settings, 'GEMINI_API_KEY', '').strip()),
        'currency_has_data': currency_has_data,
        'selected_currency': selected_currency,
        'selected_period': selected_period,
        'selected_period_label': REPORT_PERIOD_LABELS[selected_period],
        'all_currencies': list(REPORT_ALLOWED_CURRENCIES),
        'all_periods': list(REPORT_ALLOWED_PERIODS),
    })


@login_required
@require_POST
def ask_nanabill_ai_view(request):
    """
    CSRF-protected, per-page Least-Privilege RBAC-enforced, rate-limited AskNanaBill AI endpoint.
    Strictly isolated per (workspace, request.user, page_context, currency, thread_id).
    """
    from .ai_copilot_engine import (
        answer_copilot_question,
        can_access_ai_page_context,
        normalize_page_context,
    )

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned to this account.'}, status=403)

    page_ctx = normalize_page_context(request.POST.get('page_context') or 'reports')
    if not can_access_ai_page_context(request.user, page_ctx):
        return JsonResponse(
            {'ok': False, 'message': 'Access restricted: Your login does not have clearance for this screen\'s AI assistant.'},
            status=403,
        )

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    question = request.POST.get('question') or ''
    currency = (request.POST.get('currency') or workspace.base_currency or 'GHS').strip().upper()
    raw_fy = (request.POST.get('fy') or '').strip()
    fy = int(raw_fy) if raw_fy.isdigit() else timezone.localdate().year
    raw_thread_id = (request.POST.get('thread_id') or '').strip()
    thread_id = int(raw_thread_id) if raw_thread_id.isdigit() else None
    uploaded_file = request.FILES.get('attachment')

    ok, payload, status_code = answer_copilot_question(
        request=request,
        workspace=workspace,
        question=question,
        page_context=page_ctx,
        currency=currency,
        fiscal_year=fy,
        active_branch=active_branch,
        thread_id=thread_id,
        uploaded_file=uploaded_file,
    )
    if ok:
        page_lbl = payload.get('page_label') or page_ctx.replace('_', ' ').title()
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='FINANCE',
            action=f"Queried AskNanaBill AI [{page_lbl}] (FY {payload['fiscal_year']} • {payload['currency']})"[:255],
        )
    return JsonResponse(payload, status=status_code)


@login_required
def ask_nanabill_threads_list_view(request):
    """
    Returns ONLY the logged-in user's own saved AI chat threads for the active page & currency.
    Zero cross-user, cross-page, or cross-currency bleed.
    """
    from .models import AskAiThread
    from .ai_reports_engine import serialize_ai_thread
    from .ai_copilot_engine import can_access_ai_page_context, normalize_page_context

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'threads': []}, status=403)

    page_ctx = normalize_page_context(request.GET.get('page_context') or 'reports')
    if not can_access_ai_page_context(request.user, page_ctx):
        return JsonResponse({'ok': False, 'threads': []}, status=403)

    raw_curr = (request.GET.get('currency') or workspace.base_currency or 'GHS').strip().upper()
    curr = raw_curr if raw_curr in REPORT_ALLOWED_CURRENCIES else 'GHS'

    threads_qs = (
        AskAiThread.objects.filter(
            workspace=workspace,
            user=request.user,
            page_context=page_ctx,
            currency=curr,
        )
        .annotate(msg_cnt=Count('messages'))
        .order_by('-is_pinned', '-updated_at', '-id')[:60]
    )
    return JsonResponse({
        'ok': True,
        'page_context': page_ctx,
        'currency': curr,
        'threads': [serialize_ai_thread(t, message_count=t.msg_cnt) for t in threads_qs],
    })


@login_required
def ask_nanabill_thread_detail_view(request, thread_id):
    """
    Loads the full message history of ONE private thread strictly owned by request.user,
    re-checking per-page RBAC fail-closed so revoked permissions take effect immediately.
    """
    from .models import AskAiThread
    from .ai_reports_engine import serialize_ai_thread
    from .ai_copilot_engine import can_access_ai_page_context

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned.'}, status=403)

    thread = AskAiThread.objects.filter(
        pk=thread_id,
        workspace=workspace,
        user=request.user,
    ).first()
    if not thread:
        return JsonResponse({'ok': False, 'message': 'Conversation not found.'}, status=404)
    if not can_access_ai_page_context(request.user, thread.page_context):
        return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)

    msgs = [
        {
            'id': m.id,
            'role': m.role,
            'content': m.content,
            'attachment': (
                {
                    'name': m.attachment_name,
                    'kind': m.attachment_kind,
                    'size_kb': m.attachment_size_kb,
                }
                if m.attachment_name
                else None
            ),
            'created_at': timezone.localtime(m.created_at).strftime('%d %b, %I:%M %p'),
        }
        for m in thread.messages.order_by('created_at', 'id')
    ]
    return JsonResponse({
        'ok': True,
        'thread': serialize_ai_thread(thread, message_count=len(msgs)),
        'messages': msgs,
    })


@login_required
@require_POST
def ask_nanabill_thread_update_view(request, thread_id):
    """
    Allows the thread owner (and ONLY the thread owner) to rename or pin/unpin a chat thread.
    """
    from .models import AskAiThread
    from .ai_reports_engine import serialize_ai_thread
    from .ai_copilot_engine import can_access_ai_page_context

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned.'}, status=403)

    thread = AskAiThread.objects.filter(
        pk=thread_id,
        workspace=workspace,
        user=request.user,
    ).first()
    if not thread:
        return JsonResponse({'ok': False, 'message': 'Conversation not found.'}, status=404)
    if not can_access_ai_page_context(request.user, thread.page_context):
        return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)

    updated_fields = []
    if 'title' in request.POST:
        clean_title = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', str(request.POST.get('title') or '')).strip()
        clean_title = re.sub(r'\s{2,}', ' ', clean_title)[:100]
        if len(clean_title) < 2:
            return JsonResponse({'ok': False, 'message': 'Please enter a chat name (at least 2 characters).'}, status=400)
        thread.title = clean_title
        updated_fields.append('title')

    if request.POST.get('toggle_pin') == '1':
        thread.is_pinned = not bool(thread.is_pinned)
        updated_fields.append('is_pinned')
    elif 'is_pinned' in request.POST:
        thread.is_pinned = str(request.POST.get('is_pinned')).strip().lower() in ('1', 'true', 'yes', 'on')
        updated_fields.append('is_pinned')

    if updated_fields:
        thread.save(update_fields=updated_fields)

    return JsonResponse({'ok': True, 'thread': serialize_ai_thread(thread)})


@login_required
@require_POST
def ask_nanabill_thread_delete_view(request, thread_id):
    """
    Permanently deletes ONE private chat thread strictly owned by request.user.
    """
    from .models import AskAiThread
    from .ai_copilot_engine import can_access_ai_page_context

    workspace = get_request_workspace(request)
    if not workspace:
        return JsonResponse({'ok': False, 'message': 'No Business Vault assigned.'}, status=403)

    thread = AskAiThread.objects.filter(
        pk=thread_id,
        workspace=workspace,
        user=request.user,
    ).first()
    if not thread:
        return JsonResponse({'ok': False, 'message': 'Conversation not found.'}, status=404)
    if not can_access_ai_page_context(request.user, thread.page_context):
        return JsonResponse({'ok': False, 'message': 'Access restricted.'}, status=403)

    deleted_id = thread.id
    thread.delete()
    return JsonResponse({'ok': True, 'deleted_id': deleted_id})


@login_required
def debt_detail_json(request):
    if not can_view_reports(request.user):
        return JsonResponse({'debtors': [], 'error': 'Reports access is restricted for your account.'}, status=403)
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    description = (request.GET.get('description') or '').strip()
    raw_currency = (request.GET.get('currency') or '').strip().upper()
    debtors_list = []
    if description:
        unpaid_items = scope_queryset_for_tenant(
            InvoiceItem.objects.filter(
                invoice__is_paid=False,
                description=description,
            ),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ).select_related('invoice__student').prefetch_related('invoice__items', 'invoice__payments')

        if raw_currency in REPORT_ALLOWED_CURRENCIES:
            unpaid_items = unpaid_items.filter(invoice__currency=raw_currency)

        for item in unpaid_items:
            inv = item.invoice
            if inv and inv.is_paid_in_full:
                continue
            client_name = inv.student.full_name if (inv and inv.student) else "Unassigned Account"
            debtors_list.append({
                'client': client_name,
                'student': client_name,
                'invoice_number': inv.invoice_number if inv else 'N/A',
                'owed': float(max(Decimal('0.00'), inv.balance_due) if inv else ((item.quantity or 0) * (item.rate or 0))),
            })
    return JsonResponse({'debtors': debtors_list})

# --- CORPORATE GENERAL LEDGER ENGINE (EXTRACTED TO invoices/ledger_engine.py) ---
from .ledger_engine import (
    LEDGER_ALLOWED_CURRENCIES,
    LEDGER_ALLOWED_PERIODS,
    LEDGER_PERIOD_LABELS,
    LEDGER_MODE_LABELS,
    LEDGER_CHART_OF_ACCOUNTS,
    _mode_to_cash_account,
    _parse_iso_date_safe,
    _csv_safe_cell,
    _build_general_ledger_data,
    ledger_list,
    ledger_data_api,
    create_ledger_expense,
    scan_ledger_expense_receipt,
    reverse_ledger_expense,
    toggle_ledger_reconciliation,
    auto_reconcile_statement_view,
    manage_period_lock,
    export_ledger_pdf,
    export_ledger_csv,
)
from .inventory_engine import (
    build_invoice_catalog_json,
    inventory_audit_adjust_view,
    inventory_create_item_view,
    inventory_dashboard_view,
    inventory_edit_item_view,
    inventory_export_csv_view,
    inventory_restock_view,
    inventory_transfer_view,
    sync_invoice_inventory_deductions,
)


@login_required
def generate_invoice_number(request):
    workspace = get_request_workspace(request)
    config = workspace
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    inst_name = config.institution_name.strip() if config and config.institution_name else "Invoice"
    prefix = "".join(word[0].upper() for word in inst_name.replace('-', ' ').split() if word)[:3]
    if not prefix:
        prefix = "INV"
    branch_tag = f"-{active_branch.code}" if active_branch else ""
        
    while True:
        random_suffix = random.randint(100000, 999999)
        new_number = f"{prefix}{branch_tag}-{random_suffix}"
        if not Invoice.objects.filter(invoice_number=new_number).exists():
            return JsonResponse({'invoice_number': new_number})


def _clean_wa_handoff_text(val, fallback="", max_len=120):
    cleaned = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(val or ''))
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    return (cleaned or fallback)[:max_len]


def _queue_whatsapp_handoff(
    request,
    invoice,
    config,
    payment=None,
    amount_just_paid=None,
    method_label="",
):
    """
    Queues a one-time, workspace- and user-bound Instant WhatsApp Handoff in the
    session right after creating an invoice or recording a manual payment when
    Meta Cloud API auto-delivery is not active for that document type.
    """
    import time as time_mod
    from decimal import ROUND_HALF_UP
    from django.urls import reverse

    if not request or not hasattr(request, 'session') or not invoice or not config:
        return
    student = getattr(invoice, 'student', None)
    if not student or not getattr(student, 'whatsapp_opt_in', True):
        return

    cleared = bool(payment is not None and is_invoice_cleared(invoice))
    if cleared:
        doc_type = 'RECEIPT'
        if is_whatsapp_live(config) and getattr(config, 'auto_send_whatsapp_receipts', False):
            return
    elif payment is not None:
        doc_type = 'PARTIAL'
        if is_whatsapp_live(config) and getattr(config, 'auto_send_whatsapp_invoices', False):
            return
    else:
        doc_type = 'INVOICE'
        if is_whatsapp_live(config) and getattr(config, 'auto_send_whatsapp_invoices', False):
            return

    dual = _get_invoice_dual_currency_metrics(invoice, config)
    safe_biz = _clean_wa_handoff_text(getattr(config, 'institution_name', ''), fallback='Our Business', max_len=80)
    safe_client = _clean_wa_handoff_text(student.full_name, fallback='Valued Client', max_len=80)
    safe_inv_no = _clean_wa_handoff_text(invoice.invoice_number, fallback='N/A', max_len=40)
    safe_curr = _clean_wa_handoff_text(invoice.currency, fallback='GHS', max_len=10).upper()
    safe_due = invoice.due_date.strftime('%d %b, %Y') if invoice.due_date else 'Upon Receipt'
    show_fx = bool(dual['is_foreign_currency'] and safe_curr != 'GHS')
    divider = '────────────────────'

    def _fmt_dual(native_fmt, ghs_fmt):
        if show_fx and ghs_fmt:
            return f"{safe_curr} {native_fmt} _(≈ GHS {ghs_fmt})_"
        return f"{safe_curr} {native_fmt}"

    total_line = _fmt_dual(dual['disp_total_billed_fmt'], dual['ghs_total_billed_fmt'])
    paid_line = _fmt_dual(dual['disp_total_paid_fmt'], dual['ghs_total_paid_fmt'])
    bal_line = (
        f"{safe_curr} 0.00" + (" _(≈ GHS 0.00)_" if show_fx else "")
        if cleared
        else _fmt_dual(dual['disp_balance_due_fmt'], dual['ghs_balance_due_fmt'])
    )

    wa_phone = normalize_whatsapp_phone(student.phone)
    edit_client_url = reverse('edit_student', args=[student.id])
    manual_instructions = (invoice.payment_instructions or getattr(config, 'default_payment_instructions', '') or '').strip()

    if doc_type == 'RECEIPT':
        receipt_no = _clean_wa_handoff_text(getattr(payment, 'receipt_number', ''), fallback='N/A', max_len=40)
        pdf_url = build_public_pdf_url(request, 'public_receipt_pdf', 'rec', payment.id)
        pay_url = ''
        methods_disp = _clean_wa_handoff_text(
            get_invoice_payment_methods_display(invoice, payment) or method_label,
            fallback='Recorded Payment',
            max_len=90,
        )
        lines = [
            f"*{safe_biz.upper()}*",
            "_Official Payment Receipt — Paid in Full_",
            divider,
            f"Hello *{safe_client}*,",
            "",
            f"Thank you for settling invoice `#{safe_inv_no}` with *{safe_biz}*. Your official stamped PAID receipt is ready.",
            "",
            f"> *Receipt No:* `#{receipt_no}`",
            f"> *Invoice No:* `#{safe_inv_no}`",
            f"> *Total Paid:* *{paid_line}*",
            f"> *Payment Method:* {methods_disp}",
            f"> *Balance Due:* *{bal_line}*",
            "> *Status:* *PAID IN FULL*",
        ]
        if pdf_url:
            lines.extend(["", "*View Official Stamped Receipt PDF:*", pdf_url])
        lines.extend([divider, f"_Thank you for choosing {safe_biz}._"])

        badge_label = "Official PAID Receipt Ready"
        title = f"Send Receipt #{receipt_no} on WhatsApp"
        subtitle = "Invoice cleared in full — tap below to open WhatsApp with the pre-filled receipt message."
        doc_number = f"#{receipt_no}"
        amount_summary = f"{safe_curr} {dual['disp_total_paid_fmt']} Paid in Full"
    else:
        status_label = get_invoice_status_label(invoice)
        raw_pdf_url = build_public_pdf_url(request, 'public_invoice_pdf', 'inv', invoice.id)
        raw_pay_url = build_invoice_payment_url(request, invoice, config)
        pdf_url = _get_email_safe_url(raw_pdf_url)
        pay_url = _get_email_safe_url(raw_pay_url)

        if doc_type == 'PARTIAL':
            amt_dec = Decimal(amount_just_paid or 0).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            ghs_inst_fmt = (
                f"{(amt_dec * dual['fx_rate']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"
                if show_fx else ""
            )
            inst_line = _fmt_dual(f"{amt_dec:,.2f}", ghs_inst_fmt)
            m_tag = f" ({_clean_wa_handoff_text(method_label, max_len=40)})" if method_label else ""
            subtitle_line = "Installment Update — Official Statement"
            intro_line = f"Thank you for your payment towards invoice `#{safe_inv_no}` with *{safe_biz}*. Here is your updated statement:"
            pay_cta_title = "*Settle Remaining Balance Online (MoMo / Card):*"
            pay_cta_prompt = "Tap the secure link below to clear the remaining balance or pay your next installment:"
            badge_label = "Installment Update Ready"
            title = f"Send Updated Invoice #{safe_inv_no} on WhatsApp"
            subtitle = "Balance updated — tap below to send the client their live remaining balance via WhatsApp."
            amount_summary = f"{safe_curr} {dual['disp_balance_due_fmt']} Remaining"
        else:
            inst_line = ""
            m_tag = ""
            if status_label == 'OVERDUE':
                subtitle_line = "Payment Reminder — Overdue Notice"
                intro_line = f"This is a polite reminder from *{safe_biz}* that invoice `#{safe_inv_no}` is past its due date (*{safe_due}*)."
                pay_cta_title = "*Settle Overdue Balance Now (MoMo / Card):*"
                pay_cta_prompt = "Tap the secure link below for instant balance clearance and automatic receipt delivery:"
            else:
                subtitle_line = "Official Invoice Statement"
                intro_line = f"Your official invoice `#{safe_inv_no}` from *{safe_biz}* is ready for your review."
                pay_cta_title = "*Pay Securely Online (MoMo / Card):*"
                pay_cta_prompt = "Tap the secure link below to pay in full or in flexible installments:"
            badge_label = "Invoice Ready for WhatsApp"
            title = f"Send Invoice #{safe_inv_no} on WhatsApp"
            subtitle = "One tap opens WhatsApp with the client's invoice summary and stamped PDF link ready to send."
            amount_summary = f"{safe_curr} {dual['disp_balance_due_fmt']} Due"

        lines = [
            f"*{safe_biz.upper()}*",
            f"_{subtitle_line}_",
            divider,
            f"Hello *{safe_client}*,",
            "",
            intro_line,
            "",
            f"> *Invoice No:* `#{safe_inv_no}`",
        ]
        if inst_line:
            lines.append(f"> *Installment Received:* {inst_line}{m_tag}")
        lines.extend([
            f"> *Total Billed:* {total_line}",
            f"> *Paid to Date:* {paid_line}",
            f"> *Balance Due:* *{bal_line}*",
            f"> *Due Date:* {safe_due}",
            f"> *Status:* *{status_label}*",
        ])
        if pay_url:
            lines.extend(["", pay_cta_title, pay_cta_prompt, pay_url])
        elif manual_instructions:
            lines.extend(["", "*Payment Details:*", manual_instructions[:300]])
        if pdf_url:
            lines.extend(["", "*View Stamped Invoice PDF:*", pdf_url])
        lines.extend([divider, f"_Thank you for choosing {safe_biz}._"])
        doc_number = f"#{safe_inv_no}"

    request.session['nb_wa_handoff_v1'] = {
        'workspace_id': config.id,
        'user_id': request.user.id,
        'created_ts': time_mod.time(),
        'doc_type': doc_type,
        'badge_label': badge_label,
        'title': title,
        'subtitle': subtitle,
        'client_name': safe_client,
        'client_phone_display': _clean_wa_handoff_text(student.phone, max_len=24),
        'wa_phone': wa_phone,
        'has_phone': bool(wa_phone),
        'edit_client_url': edit_client_url,
        'has_pay_link': bool(pay_url),
        'doc_number': doc_number,
        'amount_summary': amount_summary,
        'message_text': "\n".join(lines),
    }


@login_required
def create_invoice(request):
    from django.db import transaction

    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "Your account is not linked to an active Business Vault.")
        return redirect('dashboard')
    config = workspace
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    if request.method == 'POST':
        form = InvoiceForm(request.POST, workspace=workspace, branch=active_branch)
        formset = InvoiceItemFormSet(request.POST, form_kwargs={'workspace': workspace})

        if form.is_valid() and formset.is_valid():
            invoice = form.save(commit=False)
            invoice.user = request.user
            invoice.workspace = workspace
            invoice.branch = active_branch or (invoice.student.branch if invoice.student else None)

            app_fee = form.cleaned_data.get('application_fee') or 0
            tui_fee = form.cleaned_data.get('tuition_fee') or 0
            has_priority_fees = (app_fee > 0 or tui_fee > 0)

            custom_type = request.POST.get('invoice_type')
            if custom_type:
                invoice.invoice_type = custom_type

            instructions = request.POST.get('payment_instructions')
            if instructions:
                invoice.payment_instructions = instructions

            try:
                with transaction.atomic():
                    # Lock the client row(s) strictly inside this Business Vault
                    if invoice.student_id:
                        list(Student.objects.select_for_update().filter(pk=invoice.student_id, workspace=workspace))
                        open_inv = Invoice.find_open_invoice_for_student(invoice.student)
                        if open_inv:
                            raise ValidationError(
                                Invoice.build_duplicate_open_invoice_message(open_inv, invoice.student.full_name)
                            )

                    invoice.save()

                    instances = formset.save(commit=False)
                    new_qty_by_item = {}
                    for i, instance in enumerate(instances):
                        instance.invoice = invoice
                        instance.is_recurring = formset.forms[i].cleaned_data.get('is_recurring', False)

                        if instance.inventory_item_id:
                            instance.unit_cost_snapshot = Decimal(instance.inventory_item.cost_price or 0)
                            if not (instance.description or '').strip():
                                instance.description = instance.inventory_item.name
                            new_qty_by_item[instance.inventory_item_id] = (
                                new_qty_by_item.get(instance.inventory_item_id, 0) + int(instance.quantity or 0)
                            )

                        if has_priority_fees:
                            instance.rate = 0
                        elif instance.rate is None:
                            instance.rate = 0
                        instance.save()

                    for obj in formset.deleted_objects:
                        obj.delete()

                    if new_qty_by_item:
                        sync_invoice_inventory_deductions(
                            invoice,
                            old_qty_by_item_id={},
                            new_qty_by_item_id=new_qty_by_item,
                            user=request.user,
                        )
            except ValidationError as dup_err:
                err_msg = dup_err.messages[0] if dup_err.messages else "Could not save invoice. Please check client or stock availability."
                form.add_error(None, err_msg)
                messages.error(request, err_msg)
                return render(request, 'invoices/create_invoice.html', {
                    'form': form,
                    'formset': formset,
                    'auto_send_invoices': bool(config.auto_send_email_invoices),
                    'incomplete_students_json': _build_incomplete_students_json(workspace=workspace, branch=active_branch),
                    'open_invoices_json': _build_open_invoices_json(workspace=workspace, branch=active_branch),
                    'inventory_catalog_json': build_invoice_catalog_json(workspace, active_branch),
                })

            # LOG ACTIVITY: Invoice Created
            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                action=f"Created Invoice {invoice.invoice_number} for {invoice.student.full_name if invoice.student else 'Unknown'}"
            )

            missing_important = invoice.student.missing_important_fields if invoice.student else []
            client_label = invoice.student.full_name if invoice.student else "this client"
            has_client_email = bool(invoice.student and (invoice.student.email or '').strip())

            # Re-read the live saved toggle from DB so OFF strictly prevents any automatic email
            config.refresh_from_db()
            if bool(config.auto_send_email_invoices):
                if not has_client_email:
                    # Warn & Send: still save invoice and send owner copy, while alerting about blank Email (*)
                    dispatch_stamped_invoice_email(invoice, request=request, user=request.user, notify_owner=True)
                    messages.warning(
                        request,
                        f"Invoice #{invoice.invoice_number} saved! Warning: {client_label} is missing (*) Important fields "
                        f"({', '.join(missing_important)}). Email could not reach the client because Email Address (*) is blank — "
                        f"please fill in their (*) details in Users."
                    )
                elif dispatch_stamped_invoice_email(invoice, request=request, user=request.user, notify_owner=True):
                    messages.success(
                        request,
                        f"Invoice #{invoice.invoice_number} created and emailed to client & business owner."
                    )
                    if missing_important:
                        messages.warning(
                            request,
                            f"Important Reminder: {client_label} still has blank (*) fields ({', '.join(missing_important)}). "
                            f"Please update their profile in Users."
                        )
                else:
                    messages.warning(
                        request,
                        f"Invoice #{invoice.invoice_number} created, but automatic email delivery failed."
                    )
            else:
                messages.success(
                    request,
                    f"Invoice #{invoice.invoice_number} saved without emailing (Auto-Send Invoices is OFF — send manually anytime from Dashboard or Mailing Center)."
                )
                if missing_important:
                    messages.warning(
                        request,
                        f"Important Reminder: Before sending Invoice #{invoice.invoice_number} to {client_label}, "
                        f"please fill in their missing (*) Important fields: {', '.join(missing_important)}."
                    )

            _queue_whatsapp_handoff(request, invoice=invoice, config=config)
            return redirect('dashboard')
        else:
            if form.errors.get('student'):
                messages.error(request, form.errors['student'][0])
            else:
                messages.error(request, "There was an error. Please check the line items.")
    else:
        form = InvoiceForm(
            workspace=workspace,
            branch=active_branch,
            initial={
                'currency': config.base_currency or 'GHS',
                'application_fee': None,
                'tuition_fee': None,
                'payment_instructions': config.default_payment_instructions or ""
            },
        )
        formset = InvoiceItemFormSet(queryset=InvoiceItem.objects.none(), form_kwargs={'workspace': workspace})

    return render(request, 'invoices/create_invoice.html', {
        'form': form,
        'formset': formset,
        'auto_send_invoices': bool(config.auto_send_email_invoices),
        'incomplete_students_json': _build_incomplete_students_json(workspace=workspace, branch=active_branch),
        'open_invoices_json': _build_open_invoices_json(workspace=workspace, branch=active_branch),
        'inventory_catalog_json': build_invoice_catalog_json(workspace, active_branch),
    })

@login_required
def edit_invoice(request, invoice_id):
    from django.db import transaction

    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    invoice = get_object_or_404(
        scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
        id=invoice_id,
    )
    if is_invoice_cleared(invoice):
        messages.warning(request, f"Invoice #{invoice.invoice_number} is Paid in Full and read-only.")
        return redirect('dashboard')

    if request.method == 'POST':
        form = InvoiceForm(request.POST, instance=invoice, workspace=workspace, branch=active_branch)
        formset = InvoiceItemFormSet(request.POST, instance=invoice, form_kwargs={'workspace': workspace})

        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    old_qty_by_item = {}
                    for existing_it in invoice.items.all():
                        if existing_it.inventory_item_id:
                            old_qty_by_item[existing_it.inventory_item_id] = (
                                old_qty_by_item.get(existing_it.inventory_item_id, 0) + int(existing_it.quantity or 0)
                            )

                    updated_invoice = form.save(commit=False)

                    app_fee = form.cleaned_data.get('application_fee') or 0
                    tui_fee = form.cleaned_data.get('tuition_fee') or 0
                    has_priority_fees = (app_fee > 0 or tui_fee > 0)

                    custom_type = request.POST.get('invoice_type')
                    if custom_type:
                        updated_invoice.invoice_type = custom_type

                    instructions = request.POST.get('payment_instructions')
                    if instructions is not None:
                        updated_invoice.payment_instructions = instructions

                    updated_invoice.save()

                    instances = formset.save(commit=False)
                    for i, instance in enumerate(instances):
                        instance.invoice = updated_invoice
                        instance.is_recurring = formset.forms[i].cleaned_data.get('is_recurring', False)

                        if instance.inventory_item_id:
                            instance.unit_cost_snapshot = Decimal(instance.inventory_item.cost_price or 0)
                            if not (instance.description or '').strip():
                                instance.description = instance.inventory_item.name

                        if has_priority_fees:
                            instance.rate = 0
                        elif instance.rate is None:
                            instance.rate = 0
                        instance.save()

                    for obj in formset.deleted_objects:
                        obj.delete()

                    new_qty_by_item = {}
                    for saved_it in updated_invoice.items.all():
                        if saved_it.inventory_item_id:
                            new_qty_by_item[saved_it.inventory_item_id] = (
                                new_qty_by_item.get(saved_it.inventory_item_id, 0) + int(saved_it.quantity or 0)
                            )

                    if old_qty_by_item or new_qty_by_item:
                        sync_invoice_inventory_deductions(
                            updated_invoice,
                            old_qty_by_item_id=old_qty_by_item,
                            new_qty_by_item_id=new_qty_by_item,
                            user=request.user,
                        )
            except ValidationError as lock_err:
                err_msg = lock_err.messages[0] if lock_err.messages else "Could not update invoice."
                messages.error(request, err_msg)
                return render(request, 'invoices/create_invoice.html', {
                    'form': form,
                    'formset': formset,
                    'edit_mode': True,
                    'invoice': invoice,
                    'incomplete_students_json': _build_incomplete_students_json(workspace=workspace, branch=active_branch),
                    'open_invoices_json': _build_open_invoices_json(exclude_invoice_id=invoice.id, workspace=workspace, branch=active_branch),
                    'inventory_catalog_json': build_invoice_catalog_json(workspace, active_branch),
                })

            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                category='UPDATE',
                action=f"Updated Invoice {updated_invoice.invoice_number} for {updated_invoice.student.full_name if updated_invoice.student else 'Unknown'}"
            )
            messages.success(request, f"Invoice {updated_invoice.invoice_number} updated successfully.")
            return redirect('dashboard')
        else:
            if form.errors.get('student'):
                messages.error(request, form.errors['student'][0])
            else:
                messages.error(request, "There was an error updating the invoice. Please check the line items.")
    else:
        form = InvoiceForm(instance=invoice, workspace=workspace, branch=active_branch)
        formset = InvoiceItemFormSet(instance=invoice, form_kwargs={'workspace': workspace})

    return render(request, 'invoices/create_invoice.html', {
        'form': form,
        'formset': formset,
        'edit_mode': True,
        'invoice': invoice,
        'incomplete_students_json': _build_incomplete_students_json(workspace=workspace, branch=active_branch),
        'open_invoices_json': _build_open_invoices_json(exclude_invoice_id=invoice.id, workspace=workspace, branch=active_branch),
        'inventory_catalog_json': build_invoice_catalog_json(workspace, active_branch),
    })

@login_required
def record_payment(request, invoice_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    invoice = get_object_or_404(
        scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
        id=invoice_id,
    )
    if is_invoice_cleared(invoice):
        messages.info(request, f"Invoice #{invoice.invoice_number} is Paid in Full and read-only.")
        return redirect('dashboard')
    config = workspace
    balance_due = invoice.balance_due

    symbols = {'GHS': 'GH₵', 'USD': '$', 'EUR': '€', 'GBP': '£'}
    inv_curr = (invoice.currency or 'GHS').strip().upper()
    currency_symbol = symbols.get(inv_curr, inv_curr)
    exchange_rate = Decimal('1.0')

    if request.method == 'POST':
        try:
            amount_val = Decimal(str(request.POST.get('amount') or '0').replace(',', '').strip())
        except Exception:
            amount_val = Decimal('0.00')
        date_val = request.POST.get('date') or timezone.localdate().isoformat()
        raw_method = (request.POST.get('method') or 'momo').strip().lower()
        method_val = raw_method if raw_method in ('momo', 'card', 'bank', 'cash') else 'momo'
        reference_val = (request.POST.get('reference') or '').strip() or None

        if amount_val <= 0:
            messages.error(request, "Payment amount must be greater than zero.")
        elif amount_val > balance_due:
            messages.error(request, f"Amount exceeds balance due ({invoice.currency} {balance_due:,.2f})")
        else:
            try:
                target_payment = Payment.objects.create(
                    invoice=invoice,
                    amount=amount_val,
                    date=date_val,
                    method=method_val,
                    reference=reference_val,
                )
            except ValidationError as exc:
                err_msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                messages.error(request, err_msg)
                return render(request, 'invoices/payment.html', {
                    'invoice': invoice,
                    'balance_due': balance_due,
                    'currency_symbol': currency_symbol,
                    'exchange_rate': exchange_rate,
                })

            target_payment = Payment.objects.filter(invoice=invoice).order_by('-id').first() or target_payment

            target_payment.refresh_from_db()
            invoice.refresh_from_db()

            # LOG ACTIVITY: Payment Recorded
            ActivityLog.objects.create(
                user=request.user,
                action=f"Recorded Payment of {invoice.currency} {amount_val} for {invoice.invoice_number}"
            )

            client_name = invoice.student.full_name if invoice.student else "Client"
            receipt_no = target_payment.receipt_number or "N/A"
            method_display = _format_payment_method_label(method_val)

            notify_result = dispatch_smart_payment_notifications(
                target_payment,
                amount_just_paid=amount_val,
                method_label=method_display,
                source_label="Manual Record",
                request=request,
                user=request.user,
            )

            if notify_result['cleared']:
                if notify_result['dispatched']:
                    messages.success(
                        request,
                        f"Invoice cleared! Recorded {invoice.currency} {amount_val:,.2f} via {method_display} "
                        f"and emailed Official Receipt #{receipt_no} to both client & business owner."
                    )
                else:
                    messages.success(
                        request,
                        f"Invoice cleared! Recorded {invoice.currency} {amount_val:,.2f} for {client_name} — Official Receipt #{receipt_no} is now unlocked."
                    )
            else:
                if notify_result['dispatched']:
                    messages.success(
                        request,
                        f"Installment of {invoice.currency} {amount_val:,.2f} ({method_display}) logged. "
                        f"Updated Invoice PDF emailed to both client & business owner. "
                        f"Remaining balance: {invoice.currency} {invoice.balance_due:,.2f} (Official Receipt unlocks upon full clearance)."
                    )
                else:
                    messages.success(
                        request,
                        f"Installment of {invoice.currency} {amount_val:,.2f} logged in history for {client_name}. "
                        f"Remaining balance: {invoice.currency} {invoice.balance_due:,.2f} (Official Receipt unlocks upon full clearance)."
                    )

            _queue_whatsapp_handoff(
                request,
                invoice=invoice,
                config=config,
                payment=target_payment,
                amount_just_paid=amount_val,
                method_label=method_display,
            )
            return redirect('dashboard')

    from django.urls import reverse

    return redirect(f"{reverse('payment_list')}?open_invoice={invoice.id}")

@login_required
def payment_list(request):
    workspace = get_request_workspace(request)
    config = workspace
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    if request.method == 'POST':
        invoice_id = request.POST.get('invoice_id')
        amount_raw = request.POST.get('amount', '0').strip()
        date_val = request.POST.get('date') or timezone.localdate().isoformat()
        raw_method = (request.POST.get('method') or 'momo').strip().lower()
        method_val = raw_method if raw_method in ('momo', 'card', 'bank', 'cash') else 'momo'
        reference_val = request.POST.get('reference', '').strip() or None
        send_receipt_now = request.POST.get('send_receipt_pdf') == 'on'

        invoice = get_object_or_404(
            scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
            id=invoice_id,
        )
        if is_invoice_cleared(invoice):
            messages.info(request, f"Invoice #{invoice.invoice_number} is Paid in Full and read-only.")
            return redirect('payment_list')
        try:
            amount_val = Decimal(amount_raw.replace(',', ''))
        except Exception:
            amount_val = Decimal('0.00')

        balance_due = invoice.balance_due

        if amount_val <= 0:
            messages.error(request, "Payment amount must be greater than zero.")
            return redirect('payment_list')
        if amount_val > balance_due:
            messages.error(request, f"Amount exceeds remaining balance ({invoice.currency} {balance_due:,.2f}).")
            return redirect('payment_list')

        had_existing_payment = Payment.objects.filter(invoice=invoice).exists()

        # Triggers Payment.save(): auto-generates REC-XXXX & REF-XXXXXX, merges installments, updates is_paid
        try:
            payment_obj = Payment.objects.create(
                invoice=invoice,
                amount=amount_val,
                date=date_val,
                method=method_val,
                reference=reference_val,
            )
        except ValidationError as exc:
            err_msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, err_msg)
            return redirect('payment_list')
        payment_obj = Payment.objects.filter(invoice=invoice).order_by('-id').first() or payment_obj
        invoice.refresh_from_db()

        # post_save signal logs new payments; log consolidated installments explicitly here
        if had_existing_payment:
            ActivityLog.objects.create(
                user=request.user,
                category='FINANCE',
                action=f"Recorded Installment ({invoice.currency} {amount_val:,.2f}) on {payment_obj.receipt_number} for {invoice.invoice_number}"
            )

        receipt_no = payment_obj.receipt_number or "N/A"
        student_name = invoice.student.full_name if invoice.student else "Client"
        method_display = _format_payment_method_label(method_val)

        notify_result = dispatch_smart_payment_notifications(
            payment_obj,
            amount_just_paid=amount_val,
            method_label=method_display,
            source_label="Manual Record",
            request=request,
            user=request.user,
            force_receipt_email=send_receipt_now,
        )

        if notify_result['cleared']:
            if notify_result['dispatched']:
                messages.success(
                    request,
                    f"Invoice cleared! Recorded {invoice.currency} {amount_val:,.2f} via {method_display} "
                    f"for {student_name} and emailed Official Receipt #{receipt_no} to both client & business owner!"
                )
            else:
                messages.success(
                    request,
                    f"Invoice cleared! Recorded {invoice.currency} {amount_val:,.2f} for {student_name} — Official Receipt #{receipt_no} unlocked!"
                )
        else:
            if notify_result['dispatched']:
                messages.success(
                    request,
                    f"Installment of {invoice.currency} {amount_val:,.2f} ({method_display}) logged for {student_name}. "
                    f"Updated Invoice PDF sent to both client & business owner. "
                    f"Remaining balance: {invoice.currency} {invoice.balance_due:,.2f} — Official Receipt unlocks once cleared."
                )
            else:
                messages.success(
                    request,
                    f"Installment of {invoice.currency} {amount_val:,.2f} logged in history for {student_name}. "
                    f"Remaining balance: {invoice.currency} {invoice.balance_due:,.2f} — Official Receipt unlocks once cleared."
                )

        _queue_whatsapp_handoff(
            request,
            invoice=invoice,
            config=config,
            payment=payment_obj,
            amount_just_paid=amount_val,
            method_label=method_display,
        )
        return redirect('payment_list')

    payments = (
        scope_queryset_for_tenant(
            Payment.objects.all(),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        )
        .select_related('invoice', 'invoice__student')
        .prefetch_related('invoice__items', 'invoice__payments')
        .order_by('-date', '-id')
    )
    total_revenue = payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    # Fetch unpaid invoices strictly inside this Business Vault & active Branch
    candidate_invoices = (
        scope_queryset_for_tenant(Invoice.objects.filter(is_paid=False), workspace, active_branch)
        .select_related('student')
        .prefetch_related('items', 'payments')
        .order_by('-date_created')
    )
    unpaid_invoices = [inv for inv in candidate_invoices if inv.balance_due > 0]

    # Strict allow-list validation: only auto-open the modal if the ID is numeric and an active unpaid invoice
    raw_open_invoice = (request.GET.get('open_invoice') or '').strip()
    unpaid_id_set = {str(inv.id) for inv in unpaid_invoices}
    preselect_invoice_id = raw_open_invoice if (raw_open_invoice.isdigit() and raw_open_invoice in unpaid_id_set) else ''

    return render(request, 'invoices/payment_list.html', {
        'payments': payments,
        'total_revenue': total_revenue,
        'unpaid_invoices': unpaid_invoices,
        'preselect_invoice_id': preselect_invoice_id,
        'today_date': timezone.now().date().isoformat(),
        'config': config,
    })

@login_required
def receipt_list(request):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    payments = (
        scope_queryset_for_tenant(
            Payment.objects.all(),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        )
        .select_related('invoice', 'invoice__student')
        .order_by('-date')
    )
    
    q = request.GET.get('q')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')

    if q:
        payments = payments.filter(
            Q(receipt_number__icontains=q) | 
            Q(invoice__student__full_name__icontains=q) |
            Q(invoice__invoice_number__icontains=q)
        )
    
    if start_date:
        payments = payments.filter(date__gte=start_date)
    if end_date:
        payments = payments.filter(date__lte=end_date)
    
    total_collected = payments.aggregate(Sum('amount'))['amount__sum'] or Decimal('0.00')
    unique_invoice_ids = payments.values_list('invoice_id', flat=True).distinct()
    invoices_involved = Invoice.objects.filter(id__in=unique_invoice_ids).prefetch_related('items')
    
    total_invoiced_items = sum(
        (item.quantity or 0) * (item.rate or 0) 
        for inv in invoices_involved 
        for item in inv.items.all()
    )
    total_invoiced_fees = invoices_involved.aggregate(
        f=Sum(F('application_fee') + F('tuition_fee'))
    )['f'] or Decimal('0.00')
    
    total_invoiced = Decimal(str(total_invoiced_items)) + total_invoiced_fees
    balance_owed = total_invoiced - total_collected

    # Build complete installment history per student across all their invoices/payments
    student_ids = set(
        p.invoice.student_id for p in payments if p.invoice and p.invoice.student_id
    )
    student_histories = {}

    if student_ids:
        students_qs = Student.objects.filter(id__in=student_ids).prefetch_related(
            'invoices__items', 'invoices__payments'
        )
        for stu in students_qs:
            installments = []
            billed_by_curr = {}
            paid_by_curr = {}

            for inv in stu.invoices.all():
                curr = inv.currency or 'GHS'
                billed_by_curr[curr] = billed_by_curr.get(curr, Decimal('0.00')) + inv.grand_total
                inv_cleared = is_invoice_cleared(inv)

                for pay in inv.payments.all():
                    paid_by_curr[curr] = paid_by_curr.get(curr, Decimal('0.00')) + pay.amount
                    disp_receipt_no = (pay.receipt_number or 'N/A') if inv_cleared else 'Pending Clearance'
                    log_lines = [line.strip() for line in (pay.payment_log or '').splitlines() if line.strip()]

                    # Chronological ActivityLog entries for legacy records without an embedded timestamp
                    inv_activity_logs = list(
                        ActivityLog.objects.filter(
                            category='FINANCE',
                            action__icontains=inv.invoice_number
                        ).order_by('timestamp')
                    )

                    if log_lines:
                        for line_idx, line in enumerate(log_lines):
                            fallback_time = (
                                timezone.localtime(inv_activity_logs[line_idx].timestamp).strftime('%I:%M:%S %p')
                                if line_idx < len(inv_activity_logs) else ''
                            )
                            match = re.match(
                                r'^(\d{4}-\d{2}-\d{2})(?:\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[APap][Mm])?))?:\s*(?:[A-Z]{2,4}₵?|GH₵|\$|€|£)?\s*([\d,]+(?:\.\d+)?)\s*\((.+)\)\s*$',
                                line
                            )
                            if match:
                                raw_date = match.group(1).strip()
                                raw_time = (match.group(2) or '').strip()
                                disp_time = raw_time or fallback_time

                                try:
                                    disp_date = datetime.strptime(raw_date, '%Y-%m-%d').strftime('%a, %d %b %Y')
                                except ValueError:
                                    disp_date = raw_date

                                sort_time = f"00:00:{line_idx:02d}"
                                if disp_time:
                                    for fmt in ('%I:%M:%S %p', '%I:%M %p', '%H:%M:%S', '%H:%M', '%I:%M%p'):
                                        try:
                                            parsed_t = datetime.strptime(disp_time, fmt)
                                            sort_time = parsed_t.strftime('%H:%M:%S')
                                            disp_time = parsed_t.strftime('%I:%M %p')
                                            break
                                        except ValueError:
                                            continue

                                amt_val = Decimal(match.group(3).replace(',', ''))
                                raw_method_clean = _format_payment_method_label(match.group(4).strip())
                                raw_upper = raw_method_clean.upper()
                                if '••••' in raw_method_clean:
                                    method_code = raw_method_clean
                                elif 'MOMO' in raw_upper or 'MOBILE' in raw_upper:
                                    method_code = 'MOMO'
                                elif any(k in raw_upper for k in ('CARD', 'VISA', 'MASTER', 'VERVE', 'AMEX')):
                                    method_code = 'CARD'
                                elif 'BANK' in raw_upper:
                                    method_code = 'BANK'
                                elif 'CASH' in raw_upper:
                                    method_code = 'CASH'
                                else:
                                    method_code = raw_method_clean

                                installments.append({
                                    'date': disp_date,
                                    'time': disp_time,
                                    'sort_date': f"{raw_date} {sort_time}",
                                    'currency': curr,
                                    'amount': f"{amt_val:,.2f}",
                                    'method': method_code,
                                    'invoice_number': inv.invoice_number,
                                    'invoice_type': inv.invoice_type or 'Fees',
                                    'receipt_number': disp_receipt_no,
                                })
                            else:
                                raw_method = (pay.get_method_display() or pay.method or '').upper()
                                if 'MOMO' in raw_method or 'MOBILE' in raw_method:
                                    method_code = 'MOMO'
                                elif 'CARD' in raw_method:
                                    method_code = 'CARD'
                                elif 'BANK' in raw_method:
                                    method_code = 'BANK'
                                elif 'CASH' in raw_method:
                                    method_code = 'CASH'
                                else:
                                    method_code = raw_method
                                installments.append({
                                    'date': pay.date.strftime('%a, %d %b %Y') if pay.date else 'N/A',
                                    'time': fallback_time,
                                    'sort_date': f"{pay.date.isoformat() if pay.date else ''} 00:00",
                                    'currency': curr,
                                    'amount': f"{pay.amount:,.2f}",
                                    'method': method_code,
                                    'invoice_number': inv.invoice_number,
                                    'invoice_type': inv.invoice_type or 'Fees',
                                    'receipt_number': disp_receipt_no,
                                })
                    else:
                        fallback_time = (
                            timezone.localtime(inv_activity_logs[0].timestamp).strftime('%I:%M %p')
                            if inv_activity_logs else ''
                        )
                        raw_method = (pay.get_method_display() or pay.method or '').upper()
                        if 'MOMO' in raw_method or 'MOBILE' in raw_method:
                            method_code = 'MOMO'
                        elif 'CARD' in raw_method:
                            method_code = 'CARD'
                        elif 'BANK' in raw_method:
                            method_code = 'BANK'
                        elif 'CASH' in raw_method:
                            method_code = 'CASH'
                        else:
                            method_code = raw_method

                        installments.append({
                            'date': pay.date.strftime('%a, %d %b %Y') if pay.date else 'N/A',
                            'time': fallback_time,
                            'sort_date': f"{pay.date.isoformat() if pay.date else ''} 00:00",
                            'currency': curr,
                            'amount': f"{pay.amount:,.2f}",
                            'method': method_code,
                            'invoice_number': inv.invoice_number,
                            'invoice_type': inv.invoice_type or 'Fees',
                            'receipt_number': disp_receipt_no,
                        })

            # Newest installments first, numbered chronologically
            installments.sort(key=lambda x: x['sort_date'])
            for idx, item in enumerate(installments, start=1):
                item['installment_no'] = idx
            installments.reverse()

            all_currs = list(dict.fromkeys(list(billed_by_curr.keys()) + list(paid_by_curr.keys()))) or ['GHS']
            total_billed_str = " | ".join(
                f"{c} {billed_by_curr.get(c, Decimal('0.00')):,.2f}" for c in all_currs
            )
            total_paid_str = " | ".join(
                f"{c} {paid_by_curr.get(c, Decimal('0.00')):,.2f}" for c in all_currs
            )
            total_balance_decimal = sum(
                (billed_by_curr.get(c, Decimal('0.00')) - paid_by_curr.get(c, Decimal('0.00'))) for c in all_currs
            )
            balance_str = " | ".join(
                f"{c} {max(Decimal('0.00'), billed_by_curr.get(c, Decimal('0.00')) - paid_by_curr.get(c, Decimal('0.00'))):,.2f}"
                for c in all_currs
            )

            student_histories[str(stu.id)] = {
                'name': stu.full_name,
                'index_number': stu.index_number or '',
                'total_billed': total_billed_str,
                'total_paid': total_paid_str,
                'balance_due': balance_str,
                'is_settled': total_balance_decimal <= 0,
                'installments': installments,
            }

    config = workspace
    payments_list = list(
        payments.prefetch_related('invoice__items', 'invoice__payments', 'invoice__paystack_transactions')
    )
    for pay in payments_list:
        inv = pay.invoice
        if inv:
            dual = _get_invoice_dual_currency_metrics(inv, config)
            inv_total_billed = dual['disp_total_billed']
            inv_total_paid = dual['disp_total_paid']
            inv_balance_due = dual['disp_balance_due']
            is_settled = inv_balance_due <= Decimal('0.00') and (inv_total_billed > Decimal('0.00') or inv.is_paid)
            pay.wa_total_billed = inv_total_billed
            pay.wa_total_paid = inv_total_paid
            pay.wa_balance_due = inv_balance_due
            pay.wa_status = 'PAID' if is_settled else 'PARTIALLY PAID'
            pay.can_issue_receipt = is_settled
            pay.is_foreign_currency = dual['is_foreign_currency']
            pay.ghs_total_billed_fmt = dual['ghs_total_billed_fmt']
            pay.ghs_total_paid_fmt = dual['ghs_total_paid_fmt']
            pay.ghs_balance_due_fmt = dual['ghs_balance_due_fmt']
        else:
            pay.wa_total_billed = pay.amount
            pay.wa_total_paid = pay.amount
            pay.wa_balance_due = Decimal('0.00')
            pay.wa_status = 'PAID'
            pay.can_issue_receipt = True
            pay.is_foreign_currency = False
            pay.ghs_total_billed_fmt = ""
            pay.ghs_total_paid_fmt = ""
            pay.ghs_balance_due_fmt = ""
        pay.wa_pdf_url = build_public_pdf_url(request, 'public_receipt_pdf', 'rec', pay.id) if pay.can_issue_receipt else ""

    return render(request, 'invoices/receipt_list.html', {
        'payments': payments_list,
        'total_collected': total_collected,
        'total_invoiced': total_invoiced,
        'balance_owed': balance_owed,
        'student_histories_json': json.dumps(student_histories),
        'request': request,
        'whatsapp_feature_live': is_whatsapp_live(workspace),
    })

from django.views.decorators.clickjacking import xframe_options_exempt

@login_required
@xframe_options_exempt
def generate_pdf(request, invoice_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    invoice = get_object_or_404(
        scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
        id=invoice_id,
    )
    if _reconcile_pending_paystack_transactions(invoice=invoice, request=request, max_checks=2):
        invoice.refresh_from_db()
    config = invoice.workspace or workspace
    logo_path, watermark_path = get_brand_assets(config)
    stamp_signature_path = get_invoice_stamp_asset(invoice, config)
    invoice_status_label = get_invoice_status_label(invoice)

    symbols = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}
    currency_symbol = symbols.get(invoice.currency, 'GHS')
    payment_url = build_invoice_payment_url(request, invoice, config)

    context = {
        'invoice': invoice,
        'logo_path': logo_path,
        'watermark_path': watermark_path,
        'stamp_signature_path': stamp_signature_path,
        'invoice_status_label': invoice_status_label,
        'config': config,
        'generated_at': timezone.now(),
        'user': request.user,
        'exchange_rate': Decimal('1.0'),
        'currency_symbol': currency_symbol,
        'payment_instructions': invoice.payment_instructions,
        'payment_url': payment_url,
        'payment_methods_display': get_invoice_payment_methods_display(invoice),
        'payment_timeline': get_invoice_payment_timeline(invoice),
        'accepted_methods_display': get_accepted_payment_methods_display(invoice, config, payment_url),
        'tax_breakdown': invoice.tax_breakdown,
        **_get_invoice_dual_currency_metrics(invoice, config),
        **get_brand_theme(config),
    }

    response = HttpResponse(content_type='application/pdf')
    disposition = 'inline' if request.GET.get('preview') == '1' else 'attachment'
    response['Content-Disposition'] = f'{disposition}; filename="Invoice_{invoice.invoice_number}.pdf"'

    template = get_template('invoices/pdf_template.html')
    html = template.render(context)
    pisa_status = pisa.CreatePDF(html, dest=response, link_callback=link_callback)

    if pisa_status.err:
        return HttpResponse('Error generating PDF')

    if request.GET.get('preview') == '1':
        if 'X-Frame-Options' in response:
            del response['X-Frame-Options']
        if 'Content-Security-Policy' in response:
            del response['Content-Security-Policy']

    return response

@login_required
@xframe_options_exempt
def generate_receipt_pdf(request, payment_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    payment = get_object_or_404(
        scope_queryset_for_tenant(
            Payment.objects.all(),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ),
        id=payment_id,
    )
    if payment.invoice and not is_invoice_cleared(payment.invoice):
        if request.GET.get('preview') == '1' or request.META.get('HTTP_SEC_FETCH_DEST') == 'empty':
            return HttpResponse(
                'Official Receipt Locked: Invoice must be cleared in full before a receipt can be issued.',
                status=403,
            )
        messages.warning(
            request,
            f"Receipt locked: Invoice #{payment.invoice.invoice_number} still has an unpaid balance of "
            f"{payment.invoice.currency} {payment.invoice.balance_due:,.2f}."
        )
        return redirect('receipt_list')
    config = (payment.invoice.workspace if payment.invoice and payment.invoice.workspace_id else None) or workspace
    logo_path, watermark_path = get_brand_assets(config)
    stamp_signature_path = get_receipt_stamp_asset(payment, payment.invoice, config)

    symbols = {'GHS': 'GH₵', 'USD': '$', 'EUR': '€', 'GBP': '£'}
    selected_currency = payment.invoice.currency if payment.invoice else 'GHS'
    currency_symbol = symbols.get(selected_currency, selected_currency)

    context = {
        'payment': payment,
        'invoice': payment.invoice,
        'logo_path': logo_path,
        'watermark_path': watermark_path,
        'stamp_signature_path': stamp_signature_path,
        'config': config,
        'generated_at': timezone.now(),
        'user': request.user,
        'currency_symbol': currency_symbol,
        'exchange_rate': Decimal('1.0'),
        'payment_methods_display': get_invoice_payment_methods_display(payment.invoice, payment),
        'payment_timeline': get_invoice_payment_timeline(payment.invoice, payment),
        'tax_breakdown': payment.invoice.tax_breakdown if payment.invoice else None,
        **get_brand_theme(config),
    }

    filename = f"Receipt_{payment.receipt_number or 'N/A'}.pdf"
    response = HttpResponse(content_type='application/pdf')
    disposition = 'inline' if request.GET.get('preview') == '1' else 'attachment'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'

    template = get_template('invoices/receipt_pdf_template.html')
    html = template.render(context)
    pisa_status = pisa.CreatePDF(html, dest=response, link_callback=link_callback)

    if pisa_status.err:
        return HttpResponse('Error generating Receipt PDF')

    # Strip all blocking headers so the PDF renders in the modal iframe
    if request.GET.get('preview') == '1':
        if 'X-Frame-Options' in response:
            del response['X-Frame-Options']
        if 'Content-Security-Policy' in response:
            del response['Content-Security-Policy']

    return response


def build_public_pdf_url(request, url_name, doc_type, obj_id, base_url=None):
    """
    Creates a tamper-proof signed link so clients can open their stamped PDF
    directly from WhatsApp or email without needing an admin login.
    """
    from django.core import signing
    from django.urls import reverse

    token = signing.dumps({'t': doc_type, 'id': obj_id}, salt='nanabill-public-pdf-v1')
    path = reverse(url_name, kwargs={'token': token})
    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    if site_url:
        return f"{site_url}{path}"
    if base_url:
        return f"{str(base_url).strip().rstrip('/')}{path}"
    if request is not None:
        return request.build_absolute_uri(path)
    return ""


def public_invoice_pdf(request, token):
    from django.core import signing

    try:
        payload = signing.loads(token, salt='nanabill-public-pdf-v1', max_age=60 * 60 * 24 * 180)
    except signing.SignatureExpired:
        return HttpResponse('This invoice link has expired. Please request a fresh copy.', status=410)
    except signing.BadSignature:
        return HttpResponse('Invalid invoice link.', status=403)

    if payload.get('t') != 'inv' or not payload.get('id'):
        return HttpResponse('Invalid invoice link.', status=403)

    invoice = get_object_or_404(Invoice.objects.select_related('workspace'), id=payload['id'])
    if _reconcile_pending_paystack_transactions(invoice=invoice, request=request, max_checks=2):
        invoice.refresh_from_db()
    config = invoice.workspace or SystemConfiguration.objects.order_by('id').first()
    logo_path, watermark_path = get_brand_assets(config)
    stamp_signature_path = get_invoice_stamp_asset(invoice, config)
    invoice_status_label = get_invoice_status_label(invoice)

    symbols = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}
    currency_symbol = symbols.get(invoice.currency, 'GHS')
    payment_url = build_invoice_payment_url(request, invoice, config)

    context = {
        'invoice': invoice,
        'logo_path': logo_path,
        'watermark_path': watermark_path,
        'stamp_signature_path': stamp_signature_path,
        'invoice_status_label': invoice_status_label,
        'config': config,
        'generated_at': timezone.now(),
        'user': invoice.user,
        'exchange_rate': Decimal('1.0'),
        'currency_symbol': currency_symbol,
        'payment_instructions': invoice.payment_instructions,
        'payment_url': payment_url,
        'payment_methods_display': get_invoice_payment_methods_display(invoice),
        'payment_timeline': get_invoice_payment_timeline(invoice),
        'accepted_methods_display': get_accepted_payment_methods_display(invoice, config, payment_url),
        'tax_breakdown': invoice.tax_breakdown,
        **_get_invoice_dual_currency_metrics(invoice, config),
        **get_brand_theme(config),
    }

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="Invoice_{invoice.invoice_number}.pdf"'
    template = get_template('invoices/pdf_template.html')
    html = template.render(context)
    pisa_status = pisa.CreatePDF(html, dest=response, link_callback=link_callback)

    if pisa_status.err:
        return HttpResponse('Error generating Invoice PDF', status=500)
    return response


def public_receipt_pdf(request, token):
    from django.core import signing

    try:
        payload = signing.loads(token, salt='nanabill-public-pdf-v1', max_age=60 * 60 * 24 * 180)
    except signing.SignatureExpired:
        return HttpResponse('This receipt link has expired. Please request a fresh copy.', status=410)
    except signing.BadSignature:
        return HttpResponse('Invalid receipt link.', status=403)

    if payload.get('t') != 'rec' or not payload.get('id'):
        return HttpResponse('Invalid receipt link.', status=403)

    payment = get_object_or_404(Payment.objects.select_related('invoice__workspace'), id=payload['id'])
    if payment.invoice and not is_invoice_cleared(payment.invoice):
        return HttpResponse(
            'Official receipt will unlock automatically once this invoice is settled in full.',
            status=403,
        )
    config = (
        payment.invoice.workspace
        if (payment.invoice and payment.invoice.workspace_id)
        else SystemConfiguration.objects.order_by('id').first()
    )
    logo_path, watermark_path = get_brand_assets(config)
    stamp_signature_path = get_receipt_stamp_asset(payment, payment.invoice, config)

    symbols = {'GHS': 'GH₵', 'USD': '$', 'EUR': '€', 'GBP': '£'}
    selected_currency = payment.invoice.currency if payment.invoice else 'GHS'
    currency_symbol = symbols.get(selected_currency, selected_currency)

    context = {
        'payment': payment,
        'invoice': payment.invoice,
        'logo_path': logo_path,
        'watermark_path': watermark_path,
        'stamp_signature_path': stamp_signature_path,
        'config': config,
        'generated_at': timezone.now(),
        'user': payment.invoice.user if payment.invoice else None,
        'currency_symbol': currency_symbol,
        'exchange_rate': Decimal('1.0'),
        'payment_methods_display': get_invoice_payment_methods_display(payment.invoice, payment),
        'payment_timeline': get_invoice_payment_timeline(payment.invoice, payment),
        'tax_breakdown': payment.invoice.tax_breakdown if payment.invoice else None,
        **get_brand_theme(config),
    }

    filename = f"Receipt_{payment.receipt_number or 'N/A'}.pdf"
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    template = get_template('invoices/receipt_pdf_template.html')
    html = template.render(context)
    pisa_status = pisa.CreatePDF(html, dest=response, link_callback=link_callback)

    if pisa_status.err:
        return HttpResponse('Error generating Receipt PDF', status=500)
    return response


def _sync_live_ghs_fx_rates(config=None, force_refresh=False):
    """
    Fetches real-world USD/EUR/GBP -> GHS market rates using the free white-label
    EXCHANGERATE_API_KEY in .env (with automatic fallback to open.er-api.com),
    validates strict bounds, caches smartly up to 6 hours (~120 req/month), and
    persists fresh rates to SystemConfiguration for offline resilience.
    """
    import urllib.request
    from decimal import ROUND_HALF_UP
    from django.core.cache import cache

    cache_key = 'nb_live_fx_rates_to_ghs_v2'
    fail_key = 'nb_live_fx_rates_fail_v2'

    if not force_refresh:
        cached = cache.get(cache_key)
        if isinstance(cached, dict) and cached:
            return cached
        if cache.get(fail_key):
            return None

    raw_key = (getattr(settings, 'EXCHANGERATE_API_KEY', '') or '').strip()
    valid_key = raw_key if re.match(r'^[A-Za-z0-9_-]{8,128}$', raw_key) else ''

    endpoints = []
    if valid_key:
        endpoints.append(('Standard Keyed API', f'https://v6.exchangerate-api.com/v6/{valid_key}/latest/GHS'))
    endpoints.append(('Open Access Fallback', 'https://open.er-api.com/v6/latest/GHS'))

    payload = None
    last_err = None
    for source_label, url in endpoints:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    'Accept': 'application/json',
                    'User-Agent': 'NanaBill-FX-Engine/1.0',
                },
                method='GET',
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode('utf-8'))

            if data.get('result') == 'success' and isinstance(data.get('conversion_rates') or data.get('rates'), dict):
                payload = data
                break
            raise ValueError(f"{source_label} error: {data.get('error-type') or 'invalid payload'}")
        except Exception as exc:
            safe_err = str(exc).replace(valid_key, '***') if valid_key else str(exc)
            last_err = f"{source_label}: {safe_err}"
            continue

    if not payload:
        print(f"LIVE FX SYNC NOTE: {last_err}")
        cache.set(fail_key, 1, timeout=300)
        return None

    raw_rates = payload.get('conversion_rates') or payload.get('rates') or {}
    live_to_ghs = {}
    for code in ('USD', 'EUR', 'GBP'):
        inv_val = raw_rates.get(code)
        if inv_val is None:
            continue
        try:
            inv_dec = Decimal(str(inv_val))
        except Exception:
            continue
        if inv_dec <= Decimal('0'):
            continue
        rate_to_ghs = (Decimal('1') / inv_dec).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        if Decimal('0.01') < rate_to_ghs < Decimal('10000'):
            live_to_ghs[code] = rate_to_ghs

    if not live_to_ghs:
        cache.set(fail_key, 1, timeout=300)
        return None

    # Cache up to 6 hours (or until API's next update window, minimum 1 hour)
    cache_ttl = 21600
    next_unix = payload.get('time_next_update_unix')
    if isinstance(next_unix, (int, float)):
        secs_left = int(next_unix - timezone.now().timestamp()) + 120
        cache_ttl = max(3600, min(21600, secs_left))

    cache.set(cache_key, live_to_ghs, timeout=cache_ttl)
    cache.delete(fail_key)

    if config and getattr(config, 'pk', None):
        updates = {}
        if 'USD' in live_to_ghs:
            updates['usd_to_ghs_rate'] = live_to_ghs['USD']
            config.usd_to_ghs_rate = live_to_ghs['USD']
        if 'EUR' in live_to_ghs:
            updates['eur_to_ghs_rate'] = live_to_ghs['EUR']
            config.eur_to_ghs_rate = live_to_ghs['EUR']
        if 'GBP' in live_to_ghs:
            updates['gbp_to_ghs_rate'] = live_to_ghs['GBP']
            config.gbp_to_ghs_rate = live_to_ghs['GBP']
        if updates:
            SystemConfiguration.objects.filter(pk=config.pk).update(**updates)

    return live_to_ghs


def get_checkout_fx_rate(currency_code, config):
    curr = (currency_code or 'GHS').strip().upper()
    if curr == 'GHS':
        return Decimal('1.0000')

    live_rates = _sync_live_ghs_fx_rates(config)
    if live_rates and curr in live_rates:
        return live_rates[curr]

    if curr == 'USD':
        return (config.usd_to_ghs_rate if config and config.usd_to_ghs_rate else Decimal('11.9400'))
    if curr == 'EUR':
        return (config.eur_to_ghs_rate if config and config.eur_to_ghs_rate else Decimal('13.5000'))
    if curr == 'GBP':
        return (config.gbp_to_ghs_rate if config and config.gbp_to_ghs_rate else Decimal('15.6100'))
    return Decimal('1.0000')


def _get_invoice_dual_currency_metrics(invoice, config):
    """
    Computes live Total Billed, Paid to Date, and Balance Due in the invoice's
    native currency AND in GHS equivalents (using verified Paystack GHS settled
    totals for online payments + live Settings FX rate for remaining balances).
    """
    from decimal import ROUND_HALF_UP

    inv_curr = ((invoice.currency if invoice else 'GHS') or 'GHS').strip().upper()
    is_foreign = (inv_curr != 'GHS')
    fx_rate = get_checkout_fx_rate(inv_curr, config)

    total_billed = Decimal(invoice.grand_total or 0).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    total_paid = Decimal(invoice.total_paid or 0).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    balance_due = max(Decimal('0.00'), total_billed - total_paid).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    if is_foreign:
        ghs_total_billed = (total_billed * fx_rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        ghs_balance_due = (
            Decimal('0.00')
            if balance_due <= Decimal('0.00')
            else (balance_due * fx_rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        )

        # Sum verified GHS settled amounts from Paystack transactions (already prefetched on dashboard)
        tx_list = list(invoice.paystack_transactions.all())
        online_credit = sum(
            (Decimal(t.invoice_credit_amount or 0) for t in tx_list if t.processed and t.status == 'SUCCESS'),
            Decimal('0.00'),
        )
        online_ghs = sum(
            (Decimal(t.ghs_charge_amount or 0) for t in tx_list if t.processed and t.status == 'SUCCESS'),
            Decimal('0.00'),
        )
        manual_credit = max(Decimal('0.00'), total_paid - online_credit)
        ghs_total_paid = (online_ghs + (manual_credit * fx_rate)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    else:
        ghs_total_billed = total_billed
        ghs_total_paid = total_paid
        ghs_balance_due = balance_due

    return {
        'is_foreign_currency': is_foreign,
        'fx_rate': fx_rate,
        'disp_total_billed': total_billed,
        'disp_total_paid': total_paid,
        'disp_balance_due': balance_due,
        'disp_total_billed_fmt': f"{total_billed:,.2f}",
        'disp_total_paid_fmt': f"{total_paid:,.2f}",
        'disp_balance_due_fmt': f"{balance_due:,.2f}",
        'ghs_total_billed': ghs_total_billed,
        'ghs_total_paid': ghs_total_paid,
        'ghs_balance_due': ghs_balance_due,
        'ghs_total_billed_fmt': f"{ghs_total_billed:,.2f}",
        'ghs_total_paid_fmt': f"{ghs_total_paid:,.2f}",
        'ghs_balance_due_fmt': f"{ghs_balance_due:,.2f}",
    }


def _reconcile_pending_paystack_transactions(invoice=None, request=None, max_checks=4):
    """
    Auto-heals recent PENDING Paystack transactions whose browser redirect was
    interrupted (especially useful on localhost where webhooks cannot reach the PC).
    Scoped strictly to the active invoice or caller's Business Vault.
    """
    from django.core.cache import cache

    workspace = (
        invoice.workspace
        if (invoice is not None and getattr(invoice, 'workspace_id', None))
        else get_request_workspace(request)
    )
    config = workspace or SystemConfiguration.objects.order_by('id').first()
    _, secret_key = get_active_paystack_keys(config)
    if not secret_key:
        return 0

    now = timezone.now()
    qs = PaystackTransaction.objects.filter(
        status='PENDING',
        processed=False,
        created_at__gte=now - timedelta(days=7),
        created_at__lte=now - timedelta(seconds=8),
    ).order_by('-created_at')
    if invoice is not None:
        qs = qs.filter(invoice=invoice)
    elif workspace is not None:
        qs = qs.filter(invoice__workspace=workspace)

    recovered = 0
    for tx in qs[:max_checks]:
        cache_key = f"nb_ps_auto_verify_{tx.reference}"
        if cache.get(cache_key):
            continue
        cache.set(cache_key, 1, timeout=25)
        try:
            ok, _, _ = reconcile_paystack_reference(
                tx.reference,
                request=request,
                fail_if_incomplete=False,
            )
            if ok:
                recovered += 1
        except Exception as rec_err:
            print(f"AUTO-RECOVER PAYSTACK NOTE ({tx.reference}): {rec_err}")
    return recovered


def get_active_paystack_keys(config=None):
    """
    Strict Bring-Your-Own (BYO) Paystack key resolver:
    Resolves ONLY this Business Vault's own Paystack Public Key and Fernet-decrypted
    Secret Key. Zero fallback to platform .env keys — 100% direct white-label settlement.
    """
    from .paystack_vault import decrypt_paystack_secret

    if not config:
        return '', ''

    db_pub = (getattr(config, 'paystack_public_key', '') or '').strip()
    enc_sec = (getattr(config, 'paystack_secret_key_encrypted', '') or '').strip()
    db_sec = decrypt_paystack_secret(enc_sec) if enc_sec else ''

    # One-time seamless fallback if a workspace still holds a legacy unencrypted key before re-saving
    if not db_sec:
        db_sec = (getattr(config, 'paystack_secret_key', '') or '').strip()

    if db_pub and db_sec:
        return db_pub, db_sec
    return '', ''


def can_accept_online_payment(invoice, config):
    if not invoice or not config:
        return False
    if not getattr(config, 'enable_online_payments', False):
        return False
    pub_key, sec_key = get_active_paystack_keys(config)
    if not pub_key or not sec_key:
        return False
    if invoice.is_paid or invoice.grand_total <= Decimal('0.00') or invoice.balance_due <= Decimal('0.00'):
        return False
    inv_curr = (invoice.currency or 'GHS').strip().upper()
    if inv_curr != 'GHS' and not getattr(config, 'convert_foreign_to_ghs', True):
        return False
    return True


def build_invoice_payment_token(invoice, config=None):
    if config is None:
        config = SystemConfiguration.objects.order_by('id').first()
    if not can_accept_online_payment(invoice, config):
        return ""
    from django.core import signing

    return signing.dumps({'t': 'pay', 'id': invoice.id}, salt='nanabill-pay-link-v1')


def build_invoice_payment_url(request, invoice, config=None, base_url=None):
    if config is None:
        config = SystemConfiguration.objects.order_by('id').first()
    token = build_invoice_payment_token(invoice, config)
    if not token:
        return ""
    from django.urls import reverse

    path = reverse('pay_invoice', kwargs={'token': token})
    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    if site_url:
        return f"{site_url}{path}"
    if base_url:
        return f"{str(base_url).strip().rstrip('/')}{path}"
    if request is not None:
        return request.build_absolute_uri(path)
    return ""


def _get_og_brand_card_asset(config):
    """
    Builds and disk-caches a clean, EXIF-stripped 1200x630 Open Graph preview PNG
    in the business's exact white-label name, logo, and brand colors for rich
    WhatsApp link preview cards. Contains strictly zero client PII.
    """
    try:
        import hashlib
        from PIL import Image, ImageDraw

        theme = get_brand_theme(config)
        primary_rgb = _hex_to_rgb(theme['brand_primary'], (0, 33, 71))
        secondary_rgb = _hex_to_rgb(theme['brand_secondary'], (212, 175, 55))
        primary_text_rgb = _hex_to_rgb(theme['brand_primary_text'], (255, 255, 255))
        accent_text_rgb = _hex_to_rgb(theme['brand_banner_accent'], (243, 212, 120))

        biz_name = _sanitize_header_text(
            config.institution_name if (config and config.institution_name) else "NanaBill",
            fallback="NanaBill",
        )
        logo_path, _ = get_brand_assets(config)
        logo_mtime = str(int(os.path.getmtime(logo_path))) if (logo_path and os.path.isfile(logo_path)) else "none"

        og_dir = os.path.join(settings.MEDIA_ROOT, 'og_cards')
        os.makedirs(og_dir, exist_ok=True)

        seed = f"ogv1|{biz_name}|{theme['brand_primary']}|{theme['brand_secondary']}|{logo_mtime}"
        digest = hashlib.md5(seed.encode('utf-8')).hexdigest()[:12]
        ws_prefix = f"og_brand_w{config.pk}_" if (config and getattr(config, 'pk', None)) else "og_brand_"
        filename = f"{ws_prefix}{digest}.png"
        card_path = os.path.join(og_dir, filename)

        if not os.path.isfile(card_path):
            for old_file in os.listdir(og_dir):
                if old_file.startswith(ws_prefix) and old_file != filename:
                    try:
                        os.remove(os.path.join(og_dir, old_file))
                    except OSError:
                        pass

            w, h = 1200, 630
            canvas = Image.new("RGBA", (w, h), primary_rgb + (255,))
            draw = ImageDraw.Draw(canvas)

            # Executive top & bottom accent bars
            draw.rectangle((0, 0, w, 16), fill=secondary_rgb + (255,))
            draw.rectangle((0, h - 16, w, h), fill=secondary_rgb + (255,))

            # Subtle inner border frame
            draw.rounded_rectangle(
                (38, 44, w - 38, h - 44),
                radius=28,
                outline=secondary_rgb + (130,),
                width=3,
            )

            # Crisp white rounded logo badge on the left
            box_x1, box_y1, box_x2, box_y2 = 90, 175, 360, 445
            draw.rounded_rectangle(
                (box_x1, box_y1, box_x2, box_y2),
                radius=28,
                fill=(255, 255, 255, 255),
                outline=secondary_rgb + (255,),
                width=5,
            )
            if logo_path and os.path.isfile(logo_path):
                with Image.open(logo_path) as src_logo:
                    logo_rgba = src_logo.convert("RGBA")
                    logo_rgba.thumbnail((224, 224), Image.Resampling.LANCZOS)
                    lx = box_x1 + ((box_x2 - box_x1) - logo_rgba.width) // 2
                    ly = box_y1 + ((box_y2 - box_y1) - logo_rgba.height) // 2
                    canvas.alpha_composite(logo_rgba, (lx, ly))

            # Right-hand executive typography block
            text_x = 415
            max_text_w = w - text_x - 85

            badge_text, badge_font = _fit_stamp_text(
                draw,
                "OFFICIAL SECURE BILLING CHECKOUT",
                max_text_w,
                start_size=24,
                min_size=16,
                bold=True,
            )
            draw.text((text_x, 185), badge_text, font=badge_font, fill=accent_text_rgb + (255,))

            title_text, title_font = _fit_stamp_text(
                draw,
                biz_name.upper(),
                max_text_w,
                start_size=56,
                min_size=28,
                bold=True,
            )
            draw.text((text_x, 236), title_text, font=title_font, fill=primary_text_rgb + (255,))

            draw.line((text_x, 326, text_x + min(420, max_text_w), 326), fill=secondary_rgb + (235,), width=4)

            methods_text, methods_font = _fit_stamp_text(
                draw,
                "Mobile Money (MoMo)  •  Visa & Mastercard",
                max_text_w,
                start_size=28,
                min_size=18,
                bold=True,
            )
            draw.text((text_x, 356), methods_text, font=methods_font, fill=primary_text_rgb + (235,))

            sub_text, sub_font = _fit_stamp_text(
                draw,
                "Pay in Full or Installments  •  Instant Stamped Receipt",
                max_text_w,
                start_size=22,
                min_size=15,
                bold=False,
            )
            draw.text((text_x, 408), sub_text, font=sub_font, fill=accent_text_rgb + (225,))

            canvas.convert("RGB").save(card_path, format="PNG", optimize=True)

        return os.path.abspath(card_path), digest
    except Exception as og_err:
        print(f"OG BRAND CARD NOTE: {og_err}")
        return None, ""


def public_og_brand_card(request):
    """Serves the cached 1200x630 branded Open Graph PNG for WhatsApp link previews."""
    raw_ws = (request.GET.get('ws') or '').strip()
    config = (
        SystemConfiguration.objects.filter(pk=int(raw_ws)).first()
        if raw_ws.isdigit()
        else None
    ) or SystemConfiguration.objects.order_by('id').first()
    card_path, _ = _get_og_brand_card_asset(config)
    if not card_path or not os.path.isfile(card_path):
        return HttpResponse(status=404)

    with open(card_path, 'rb') as img_f:
        img_bytes = img_f.read()

    response = HttpResponse(img_bytes, content_type='image/png')
    response['Content-Disposition'] = 'inline; filename="checkout_preview.png"'
    response['Cache-Control'] = 'public, max-age=86400'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


NANABILL_PLATFORM_FEE_GHS = Decimal('0.00')
NANABILL_PLATFORM_FEE_PESEWAS = 0


def _test_paystack_secret_key_live(secret_key):
    """
    Calls Paystack's authenticated read-only endpoint (/transaction?perPage=1) to verify
    that the provided Secret Key is genuine and active without modifying any data.
    """
    resp = _paystack_api_request('GET', '/transaction?perPage=1', secret_key)
    if resp.get('status') is True:
        return True, "Paystack API credentials verified successfully."
    return False, _sanitize_header_text(
        resp.get('message'),
        fallback="Paystack rejected this Secret Key. Double-check your key in the Paystack Dashboard."
    )


def _send_byo_paystack_security_notice(config, actor, action_label, raw_ip, detail_line):
    """
    Sends a clean, link-free Security Notice exclusively to the business owner whenever
    their BYO Paystack API keys are linked, rotated, or disconnected.
    """
    actor_username = actor.username if actor else "Unknown"
    actor_email = _extract_valid_email(getattr(actor, 'email', '')) if actor else ""
    cfg_pk = config.pk if config else None
    when_str = timezone.localtime(timezone.now()).strftime('%d %b %Y, %I:%M %p')

    def _worker():
        from django.db import close_old_connections

        close_old_connections()
        try:
            live_cfg = SystemConfiguration.objects.filter(pk=cfg_pk).first() if cfg_pk else None
            if not live_cfg:
                return
            connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(live_cfg)
            biz_name = _sanitize_header_text(live_cfg.institution_name, fallback=sender_name)
            biz_email_clean = _extract_valid_email(live_cfg.institution_email)

            owner_recipients = []
            seen = set()
            for cand in (biz_email_clean, actor_email):
                if cand and cand.lower() != 'billing@nanabill.com' and cand.lower() not in seen:
                    seen.add(cand.lower())
                    owner_recipients.append(cand)
            if not owner_recipients:
                return

            rows = [
                ("Security Event", action_label),
                ("Business / Portal", biz_name),
                ("Authorized By", f"{actor_username}" + (f" ({actor_email})" if actor_email else "")),
                ("Details", detail_line),
                ("IP Address", raw_ip or "Unknown"),
                ("Timestamp", when_str),
            ]
            closing = (
                "Your Paystack Secret Key is Fernet-encrypted at rest and never exposed in plain text. "
                "If you did NOT authorize this change, change your password and rotate your Paystack API keys immediately."
            )
            plain_body = (
                f"Hello {biz_name} Team,\n\n"
                f"A Paystack payment gateway change was authorized via Owner Verification:\n\n"
                + "\n".join(f"• {k}: {v}" for k, v in rows)
                + f"\n\n{closing}\n\nKind regards,\n{sender_name}"
            )
            owner_email = _build_transactional_email(
                subject=f"Security Notice — {action_label}: {biz_name}"[:255],
                text_body=plain_body,
                from_email=from_email,
                to_emails=owner_recipients,
                reply_to=[reply_email],
                connection=connection,
                config=live_cfg,
                sender_name=sender_name,
                heading=f"Gateway Security Notice — {action_label}",
                greeting=f"Hello {biz_name} Team,",
                intro_paragraphs=[f"{actor_username} completed Owner Verification and performed: {action_label}."],
                summary_rows=rows,
                closing_note=closing,
                doc_badge="Gateway Security Notice",
                footer_note="Automated link-free security notice triggered whenever Paystack API credentials change.",
                sign_off_name=sender_name,
            )
            _send_email_with_fresh_connection(owner_email, label="BYO PAYSTACK SECURITY NOTICE")
        except Exception as err:
            print(f"BYO PAYSTACK SECURITY NOTICE NOTE: {err}")
        finally:
            close_old_connections()

    threading.Thread(target=_worker, daemon=True, name="nanabill-byo-paystack-notice").start()


@login_required
@require_POST
def paystack_test_keys_view(request):
    """
    Owner-only, rate-limited endpoint to test a business's own Paystack Public + Secret Key pair
    live against Paystack's API before saving.
    """
    from django.core.cache import cache
    from .paystack_vault import validate_paystack_key_pair

    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse({'ok': False, 'message': 'Workspace Owner clearance is required to test Paystack keys.'}, status=403)

    rate_key = f"nb_ps_test_keys_{request.user.id}"
    if cache.get(rate_key):
        return JsonResponse({'ok': False, 'message': 'Please wait a few seconds before testing again.'}, status=429)
    cache.set(rate_key, 1, timeout=4)

    posted_pk = (request.POST.get('paystack_public_key') or '').strip()
    posted_sk = (request.POST.get('paystack_secret_key') or '').strip()

    saved_pk, saved_sk = get_active_paystack_keys(workspace)
    effective_pk = posted_pk or saved_pk
    effective_sk = posted_sk or saved_sk

    if not effective_pk or not effective_sk:
        return JsonResponse({'ok': False, 'message': 'Enter both your Paystack Public Key and Secret Key first.'}, status=400)

    valid_ok, mode_tag, val_err = validate_paystack_key_pair(effective_pk, effective_sk)
    if not valid_ok:
        return JsonResponse({'ok': False, 'message': val_err}, status=400)

    live_ok, live_msg = _test_paystack_secret_key_live(effective_sk)
    if not live_ok:
        return JsonResponse({'ok': False, 'message': live_msg}, status=400)

    return JsonResponse({
        'ok': True,
        'mode': mode_tag,
        'message': f"Verified! Your Paystack {mode_tag} keys connected cleanly — 100% of funds settle directly to your Paystack account (0% NanaBill fee).",
    })


def _paystack_api_request(method, endpoint, secret_key, payload=None):
    import urllib.request
    import urllib.error

    url = f"https://api.paystack.co{endpoint}"
    headers = {
        'Authorization': f'Bearer {secret_key}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'NanaBill-Billing-Engine/1.0',
    }
    data_bytes = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode('utf-8')
            return json.loads(raw)
    except urllib.error.HTTPError as http_err:
        try:
            err_body = http_err.read().decode('utf-8')
            return json.loads(err_body)
        except Exception:
            return {'status': False, 'message': f'Paystack HTTP {http_err.code}'}
    except Exception as exc:
        return {'status': False, 'message': str(exc)}


def _fetch_paystack_ghana_providers(secret_key, account_type='MOMO'):
    """
    Fetches live Ghanaian banks or Mobile Money networks from Paystack.
    """
    if not secret_key:
        return False, [], "Paystack Secret Key is not configured in .env."

    want_momo = (account_type or 'MOMO').strip().upper() == 'MOMO'
    endpoint = '/bank?country=ghana&type=mobile_money&currency=GHS' if want_momo else '/bank?country=ghana&currency=GHS'
    resp = _paystack_api_request('GET', endpoint, secret_key)

    items = resp.get('data') if (resp.get('status') and isinstance(resp.get('data'), list)) else []
    if want_momo and not items:
        fallback_resp = _paystack_api_request('GET', '/bank?country=ghana&currency=GHS', secret_key)
        if fallback_resp.get('status') and isinstance(fallback_resp.get('data'), list):
            items = [
                b for b in fallback_resp['data']
                if 'mobile' in str(b.get('type') or '').lower()
                or str(b.get('code') or '').upper() in ('MTN', 'VOD', 'ATL', 'TGO')
            ]

    if not items and not resp.get('status'):
        return False, [], resp.get('message') or "Could not fetch Ghanaian banks/networks from Paystack."

    seen = set()
    cleaned = []
    for entry in items:
        if entry.get('active') is False or entry.get('is_deleted'):
            continue
        code = str(entry.get('code') or '').strip()
        name = str(entry.get('name') or '').strip()
        b_type = str(entry.get('type') or '').strip().lower()
        if not code or not name or code in seen:
            continue
        if not want_momo and ('mobile' in b_type or code.upper() in ('MTN', 'VOD', 'ATL', 'TGO')):
            continue
        seen.add(code)
        cleaned.append({'code': code, 'name': name, 'type': b_type})

    cleaned.sort(key=lambda x: x['name'].lower())
    return True, cleaned, ""


def _resolve_paystack_bank_account(secret_key, account_number, bank_code):
    """
    Verifies a Ghanaian bank account or Mobile Money wallet number with Paystack's
    Account Resolution API before creating/updating a settlement subaccount.
    """
    from urllib.parse import quote

    clean_acct = re.sub(r'\D+', '', str(account_number or ''))
    clean_bank = re.sub(r'[^A-Za-z0-9_-]+', '', str(bank_code or '').strip())
    if not secret_key:
        return False, "", "Paystack Secret Key is not configured."
    if len(clean_acct) < 9 or len(clean_acct) > 16:
        return False, "", "Please enter a valid 9 to 16-digit account or Mobile Money number."
    if not clean_bank:
        return False, "", "Please select a bank or Mobile Money network first."

    endpoint = f"/bank/resolve?account_number={quote(clean_acct)}&bank_code={quote(clean_bank)}"
    resp = _paystack_api_request('GET', endpoint, secret_key)
    if resp.get('status') and isinstance(resp.get('data'), dict):
        acct_name = _sanitize_header_text(resp['data'].get('account_name'))
        if acct_name:
            return True, acct_name, ""

    err_msg = resp.get('message') or "Could not verify account number with Paystack."
    # Paystack caps /bank/resolve calls per day on pk_test_ keys; allow graceful test-mode fallback
    if secret_key.startswith('sk_test_') and ('limit' in err_msg.lower() or 'test' in err_msg.lower()):
        return True, "", "TEST_LIMIT_BYPASS"
    return False, "", err_msg


def _sync_paystack_subaccount(config):
    """
    Creates or updates a Paystack Subaccount (ACCT_...) for the business so online
    payments settle directly to their bank/MoMo while NanaBill automatically collects
    its flat GH₵ 1.00 fee into the main platform account.
    """
    from urllib.parse import quote

    _, secret_key = get_active_paystack_keys(config)
    if not secret_key:
        return False, "", "Paystack keys are not configured in .env."

    bank_code = re.sub(r'[^A-Za-z0-9_-]+', '', str(config.payout_bank_code or '').strip())
    acct_num = re.sub(r'\D+', '', str(config.payout_account_number or ''))
    if not bank_code or not acct_num:
        return False, "", "Select a bank/Mobile Money network and enter your account number."

    verified_name = _sanitize_header_text(config.payout_account_name)
    if not verified_name:
        ok, resolved_name, err_msg = _resolve_paystack_bank_account(secret_key, acct_num, bank_code)
        if not ok:
            return False, "", err_msg
        verified_name = resolved_name or _sanitize_header_text(config.institution_name, fallback="NanaBill Merchant")
        config.payout_account_name = verified_name

    biz_name = _sanitize_header_text(config.institution_name, fallback="NanaBill Merchant")[:120]
    biz_email = _extract_valid_email(config.institution_email)

    payload = {
        'business_name': biz_name,
        'settlement_bank': bank_code,
        'account_number': acct_num,
        'percentage_charge': 0,
    }
    if biz_email:
        payload['primary_contact_email'] = biz_email

    from django.core.cache import cache

    existing_code = (config.paystack_subaccount_code or '').strip()
    if existing_code:
        resp = _paystack_api_request('PUT', f"/subaccount/{quote(existing_code)}", secret_key, payload)
        if resp.get('status') and isinstance(resp.get('data'), dict):
            code = (resp['data'].get('subaccount_code') or existing_code).strip()
            config.paystack_subaccount_code = code
            cache.delete(f"nb_ps_subacct_status_{existing_code}")
            cache.delete(f"nb_ps_subacct_status_{code}")
            return True, code, "Payout subaccount updated on Paystack."

    create_resp = _paystack_api_request('POST', '/subaccount', secret_key, payload)
    if create_resp.get('status') and isinstance(create_resp.get('data'), dict):
        code = (create_resp['data'].get('subaccount_code') or '').strip()
        if code:
            config.paystack_subaccount_code = code
            cache.delete(f"nb_ps_subacct_status_{code}")
            return True, code, f"Payout subaccount linked ({code})."

    return False, "", create_resp.get('message') or "Paystack could not register this settlement account."


def _fetch_paystack_subaccount_status(config, force_refresh=False):
    """
    Queries Paystack's GET /subaccount/{code} endpoint (cached 5 minutes) to read
    live `is_verified` and `active` flags so merchants & admins know whether T+1
    payouts are active or awaiting one-time Verify Subaccounts approval.
    """
    from urllib.parse import quote
    from django.core.cache import cache

    code = (getattr(config, 'paystack_subaccount_code', '') or '').strip() if config else ''
    if not code:
        return {
            'state': 'unlinked',
            'is_verified': False,
            'active': False,
            'subaccount_code': '',
            'badge_label': 'NOT LINKED YET',
            'detail': 'Connect a Ghanaian Bank or Mobile Money wallet to activate automatic T+1 split payouts.',
            'checked_at': '',
        }

    cache_key = f"nb_ps_subacct_status_{code}"
    if not force_refresh:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached

    _, secret_key = get_active_paystack_keys(config)
    checked_at = timezone.localtime(timezone.now()).strftime('%d %b %Y, %I:%M %p')
    if not secret_key:
        return {
            'state': 'unavailable',
            'is_verified': False,
            'active': True,
            'subaccount_code': code,
            'badge_label': 'STATUS UNAVAILABLE',
            'detail': 'Paystack API keys are not configured in environment variables.',
            'checked_at': checked_at,
        }

    resp = _paystack_api_request('GET', f"/subaccount/{quote(code)}", secret_key)
    if resp.get('status') and isinstance(resp.get('data'), dict):
        data = resp['data']
        is_verified = bool(data.get('is_verified'))
        is_active = data.get('active', True) is not False

        if not is_active:
            result = {
                'state': 'inactive',
                'is_verified': is_verified,
                'active': False,
                'subaccount_code': code,
                'badge_label': 'SUBACCOUNT INACTIVE',
                'detail': 'This Paystack subaccount is currently inactive. Contact platform support before collecting.',
                'checked_at': checked_at,
            }
        elif is_verified:
            result = {
                'state': 'verified',
                'is_verified': True,
                'active': True,
                'subaccount_code': code,
                'badge_label': 'VERIFIED • AUTOMATIC T+1 PAYOUTS ACTIVE',
                'detail': 'Paystack verified this settlement destination. Client payments settle automatically on T+1.',
                'checked_at': checked_at,
            }
        else:
            result = {
                'state': 'pending',
                'is_verified': False,
                'active': True,
                'subaccount_code': code,
                'badge_label': 'PENDING ONE-TIME PAYOUT VERIFICATION',
                'detail': (
                    'Collections work right now. Your first T+1 payout awaits a one-time '
                    'Verify Subaccounts approval in the master Paystack Dashboard.'
                ),
                'checked_at': checked_at,
            }
        cache.set(cache_key, result, timeout=300)
        return result

    err_detail = _sanitize_header_text(resp.get('message'), fallback='Could not reach Paystack right now.')
    fallback = {
        'state': 'unavailable',
        'is_verified': False,
        'active': True,
        'subaccount_code': code,
        'badge_label': 'STATUS CHECK UNAVAILABLE',
        'detail': f"Linked ({code}), but live Paystack check returned: {err_detail}",
        'checked_at': checked_at,
    }
    cache.set(cache_key, fallback, timeout=60)
    return fallback


def _get_user_confirmed_otp_devices(user):
    """Returns confirmed django-otp devices (TOTP/static) directly without requiring OTPMiddleware."""
    if not user or not getattr(user, 'is_authenticated', False):
        return []
    try:
        from django_otp import devices_for_user
        return list(devices_for_user(user, confirmed=True))
    except Exception:
        return []


def _send_payout_change_security_alert(
    config,
    actor,
    action_label,
    raw_ip,
    old_summary,
    new_summary,
    subaccount_code,
    account_name,
    needs_paystack_verification=True,
):
    """
    Asynchronously dispatches two completely separate payout alerts:
    1) Clean, link-free Security Notice to the business owner (no Paystack dashboard link or ACCT_ code).
    2) Private Platform Admin Verification Alert strictly to NANABILL_PLATFORM_ADMIN_EMAIL
       (default: nana@wolvatarr.com) with the ACCT_ code and direct Paystack Subaccounts link.
    """
    actor_username = actor.username if actor else "Unknown"
    actor_email = _extract_valid_email(getattr(actor, 'email', '')) if actor else ""
    cfg_pk = config.pk if config else None
    when_str = timezone.localtime(timezone.now()).strftime('%d %b %Y, %I:%M %p')

    def _worker():
        from django.db import close_old_connections

        close_old_connections()
        try:
            live_cfg = (
                SystemConfiguration.objects.filter(pk=cfg_pk).first()
                if cfg_pk
                else SystemConfiguration.objects.order_by('id').first()
            )
            connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(live_cfg)
            biz_name = _sanitize_header_text(
                live_cfg.institution_name if live_cfg else sender_name,
                fallback="NanaBill Business",
            )
            biz_email_clean = _extract_valid_email(getattr(live_cfg, 'institution_email', '') if live_cfg else '')
            platform_admin_email = (
                _extract_valid_email(getattr(settings, 'NANABILL_PLATFORM_ADMIN_EMAIL', 'nana@wolvatarr.com'))
                or 'nana@wolvatarr.com'
            )

            # --- EMAIL 1: CLEAN, LINK-FREE BUSINESS OWNER SECURITY NOTICE ---
            owner_recipients = []
            seen_owner = set()
            for candidate in (biz_email_clean, actor_email):
                if candidate and candidate.lower() != 'billing@nanabill.com' and candidate.lower() not in seen_owner:
                    seen_owner.add(candidate.lower())
                    owner_recipients.append(candidate)

            if owner_recipients:
                owner_subject = f"Security Notice — {action_label}: {biz_name}"[:255]
                owner_rows = [
                    ("Security Event", action_label),
                    ("Business / Portal", biz_name),
                    ("Authorized By", f"{actor_username}" + (f" ({actor_email})" if actor_email else "")),
                    ("IP Address", raw_ip or "Unknown"),
                    ("Timestamp", when_str),
                    ("Previous Destination", old_summary or "None linked"),
                    ("New Destination", new_summary or "Disconnected"),
                ]
                if account_name:
                    owner_rows.append(("Verified Account Name", account_name))

                owner_closing = (
                    "Online collections remain active right away. Automatic T+1 payouts to your updated destination "
                    "activate once one-time onboarding verification completes. If you did NOT authorize this change, "
                    "lock your account and contact support immediately."
                    if needs_paystack_verification
                    else "Your settlement payout destination has been disconnected. If you did NOT authorize this change, "
                    "lock your account and change your password immediately."
                )
                owner_plain_body = (
                    f"Hello {biz_name} Team,\n\n"
                    f"A payout settlement change was authorized on your portal via Owner Verification:\n\n"
                    + "\n".join(f"• {k}: {v}" for k, v in owner_rows)
                    + f"\n\n{owner_closing}\n\nKind regards,\n{sender_name}"
                )

                try:
                    owner_email = _build_transactional_email(
                        subject=owner_subject,
                        text_body=owner_plain_body,
                        from_email=from_email,
                        to_emails=owner_recipients,
                        reply_to=[reply_email],
                        connection=connection,
                        config=live_cfg,
                        sender_name=sender_name,
                        heading=f"Payout Security Notice — {action_label}",
                        greeting=f"Hello {biz_name} Team,",
                        intro_paragraphs=[
                            f"{actor_username} completed Owner Verification and performed: {action_label}."
                        ],
                        summary_rows=owner_rows,
                        cta_url="",
                        cta_label="",
                        secondary_url="",
                        secondary_label="",
                        closing_note=owner_closing,
                        doc_badge="Payout Security Notice",
                        footer_note="Automated link-free security notice triggered whenever payout settlement details change.",
                        sign_off_name=sender_name,
                    )
                    _send_email_with_fresh_connection(owner_email, label="OWNER PAYOUT SECURITY NOTICE")
                except Exception as owner_err:
                    print(f"OWNER PAYOUT NOTICE ERROR: {owner_err}")

            # --- EMAIL 2: PRIVATE PLATFORM ADMIN VERIFICATION ALERT (nana@wolvatarr.com ONLY) ---
            paystack_subacct_url = (
                "https://dashboard.paystack.com/#/subaccounts"
                if needs_paystack_verification
                else ""
            )
            admin_prefix = "[Admin Action Required]" if needs_paystack_verification else "[Admin Audit]"
            admin_subject = f"{admin_prefix} {action_label}: {biz_name}"[:255]
            admin_rows = [
                ("Security Event", action_label),
                ("Business / Portal", biz_name),
                ("Business Owner Email", biz_email_clean or "Not set"),
                ("Authorized By", f"{actor_username}" + (f" ({actor_email})" if actor_email else "")),
                ("IP Address", raw_ip or "Unknown"),
                ("Timestamp", when_str),
                ("Previous Destination", old_summary or "None linked"),
                ("New Destination", new_summary or "Disconnected"),
            ]
            if subaccount_code:
                admin_rows.append(("Paystack Subaccount", subaccount_code))
            if account_name:
                admin_rows.append(("Verified Account Name", account_name))

            admin_closing = (
                "Platform Owner Action: Open Paystack Dashboard -> Subaccounts, confirm the resolved account name "
                "matches the onboarded business, tick their row, and click 'Verify Subaccounts' to release T+1 payouts. "
                "Always verify your browser address bar reads https://dashboard.paystack.com before signing in."
                if needs_paystack_verification
                else "Recorded for platform audit. No Paystack subaccount verification is required for a disconnect event."
            )
            admin_plain_body = (
                f"Hello NanaBill Platform Admin,\n\n"
                f"A portal owner completed Step-Up Verification and performed: {action_label}.\n\n"
                + "\n".join(f"• {k}: {v}" for k, v in admin_rows)
                + (f"\n\nPaystack Subaccounts Dashboard: {paystack_subacct_url}\n" if paystack_subacct_url else "\n")
                + f"\n{admin_closing}\n\nKind regards,\nWolvatarr - Developers of NanaBill"
            )

            try:
                admin_email = _build_transactional_email(
                    subject=admin_subject,
                    text_body=admin_plain_body,
                    from_email=from_email,
                    to_emails=[platform_admin_email],
                    reply_to=[reply_email],
                    connection=connection,
                    config=live_cfg,
                    sender_name=sender_name,
                    heading=f"Platform Admin Alert — {action_label}",
                    greeting="Hello NanaBill Platform Admin,",
                    intro_paragraphs=[
                        f"{actor_username} ({biz_name}) completed Owner Step-Up Verification and performed: {action_label}."
                    ],
                    summary_rows=admin_rows,
                    cta_url=paystack_subacct_url,
                    cta_label="Open Paystack Subaccounts to Verify" if paystack_subacct_url else "",
                    secondary_url="",
                    secondary_label="",
                    closing_note=admin_closing,
                    doc_badge="Private Admin Verification",
                    footer_note=f"Private platform operations alert routed strictly to {platform_admin_email}. Never forwarded to clients.",
                    sign_off_name="Wolvatarr - Developers of NanaBill",
                )
                _send_email_with_fresh_connection(admin_email, label="PLATFORM ADMIN PAYOUT ALERT")
            except Exception as admin_err:
                print(f"PLATFORM ADMIN PAYOUT ALERT ERROR: {admin_err}")
        except Exception as alert_err:
            print(f"PAYOUT SECURITY ALERT EMAIL NOTE: {alert_err}")
        finally:
            close_old_connections()

    threading.Thread(target=_worker, daemon=True, name="nanabill-payout-alert").start()


@login_required
def paystack_banks_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse({'ok': False, 'banks': [], 'message': 'Owner clearance required.'}, status=403)
    config = workspace
    _, secret_key = get_active_paystack_keys(config)
    acct_type = (request.GET.get('type') or 'MOMO').strip().upper()
    ok, providers, msg = _fetch_paystack_ghana_providers(secret_key, acct_type)
    if not ok:
        return JsonResponse({'ok': False, 'banks': [], 'message': msg}, status=400)
    return JsonResponse({'ok': True, 'banks': providers})


@login_required
@require_POST
def paystack_resolve_account_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse({'ok': False, 'message': 'Owner clearance required to verify payout accounts.'}, status=403)
    config = workspace
    _, secret_key = get_active_paystack_keys(config)
    acct_num = request.POST.get('account_number', '')
    bank_code = request.POST.get('bank_code', '')

    ok, acct_name, msg = _resolve_paystack_bank_account(secret_key, acct_num, bank_code)
    if not ok:
        return JsonResponse({'ok': False, 'message': msg}, status=400)
    if msg == "TEST_LIMIT_BYPASS":
        fallback_name = _sanitize_header_text(config.institution_name if config else "", fallback="Test Account")
        return JsonResponse({
            'ok': True,
            'account_name': fallback_name,
            'note': 'Paystack Test Mode daily lookup limit reached — using business name for test mode.',
        })
    return JsonResponse({'ok': True, 'account_name': acct_name})


@login_required
def paystack_subaccount_status_view(request):
    """Returns live Paystack subaccount is_verified status for THIS Business Vault."""
    from django.core.cache import cache

    config = get_request_workspace(request)
    want_refresh = request.GET.get('refresh') == '1'
    if want_refresh:
        cooldown_key = f"nb_ps_subacct_refresh_cd_{request.user.id}"
        if cache.get(cooldown_key):
            status_data = _fetch_paystack_subaccount_status(config, force_refresh=False)
            return JsonResponse({'ok': True, 'throttled': True, **status_data})
        cache.set(cooldown_key, 1, timeout=10)

    status_data = _fetch_paystack_subaccount_status(config, force_refresh=want_refresh)
    return JsonResponse({'ok': True, 'throttled': False, **status_data})


def _extract_masked_paystack_instrument(data, fallback_label):
    """
    Extracts a clean, masked payment channel label (e.g. 'Visa Card (•••• 4081)'
    or 'MTN Mobile Money (•••• 1234)') from Paystack's verified authorization block.
    Never exposes or stores full card numbers or sensitive tokens.
    """
    raw_channel = (data.get('channel') or '').strip().lower()
    auth = data.get('authorization') if isinstance(data.get('authorization'), dict) else {}
    brand = _sanitize_header_text(auth.get('brand') or auth.get('card_type') or '')
    bank = _sanitize_header_text(auth.get('bank') or '')
    last4 = re.sub(r'\D+', '', str(auth.get('last4') or ''))[-4:]
    mask_suffix = f" •••• {last4}" if last4 else ""

    if 'mobile' in raw_channel or 'momo' in raw_channel:
        provider = bank or brand
        base = f"{provider} Mobile Money" if (provider and 'mobile' not in provider.lower()) else (provider or "Mobile Money (MoMo)")
        return f"{base}{mask_suffix}"[:120]
    if 'card' in raw_channel:
        card_brand = brand.title() if brand else "Card"
        base = f"{card_brand} Card" if 'card' not in card_brand.lower() else card_brand
        return f"{base}{mask_suffix}"[:120]
    if 'bank' in raw_channel:
        base = f"{bank} Bank Transfer" if bank else "Bank Transfer"
        return f"{base}{mask_suffix}"[:120]
    return f"{fallback_label}{mask_suffix}"[:120]


def _mask_account_number(raw_number):
    digits = re.sub(r'\D+', '', str(raw_number or ''))
    if len(digits) >= 4:
        return f"•••• {digits[-4:]}"
    return ""


def _build_paystack_email_tx_details(data, tx, config, method_display, instrument_display):
    from django.utils.dateparse import parse_datetime

    paid_dt = None
    raw_paid_at = data.get('paid_at') or data.get('transaction_date')
    if raw_paid_at:
        parsed = parse_datetime(str(raw_paid_at))
        if parsed is not None:
            paid_dt = timezone.make_aware(parsed, timezone.utc) if timezone.is_naive(parsed) else parsed
    if paid_dt is None:
        paid_dt = tx.verified_at or timezone.now()
    paid_at_display = timezone.localtime(paid_dt).strftime('%d %b %Y, %I:%M %p %Z').strip()

    inv_curr = (tx.invoice_currency or 'GHS').strip().upper()
    fx_display = (
        f"GHS {tx.ghs_charge_amount:,.2f} (1 {inv_curr} = GHS {tx.exchange_rate_used:,.4f})"
        if inv_curr != 'GHS'
        else ""
    )

    settlement_destination = "Direct to Your Connected Paystack Account"

    return {
        'reference': tx.reference,
        'paid_at_display': paid_at_display,
        'method_display': method_display,
        'instrument_display': instrument_display,
        'ghs_paid': tx.ghs_charge_amount,
        'paystack_fee_ghs': tx.paystack_fee_ghs,
        'platform_fee_ghs': tx.platform_fee_ghs,
        'net_settlement_ghs': tx.net_settlement_ghs,
        'settlement_destination': settlement_destination,
        'fx_display': fx_display,
        'is_online': True,
    }


def reconcile_paystack_reference(reference, request=None, fail_if_incomplete=True, expected_workspace=None):
    """
    Verifies a Paystack reference strictly against the owning Business Vault's own
    decrypted Paystack Secret Key, prevents cross-tenant webhook spoofing, and
    atomically credits the invoice with zero platform fee.
    """
    from decimal import ROUND_HALF_UP
    from urllib.parse import quote
    from django.db import transaction
    from django.contrib.auth.models import User

    ref = (reference or '').strip()
    tx_lookup = PaystackTransaction.objects.select_related('invoice__workspace').filter(reference=ref).first()

    if expected_workspace is not None:
        if tx_lookup and tx_lookup.invoice_id and tx_lookup.invoice.workspace_id != expected_workspace.id:
            return False, "Cross-tenant transaction reference rejected.", None
        config = expected_workspace
    else:
        config = (
            tx_lookup.invoice.workspace
            if (tx_lookup and tx_lookup.invoice_id and tx_lookup.invoice.workspace_id)
            else get_request_workspace(request)
        )

    _, secret_key = get_active_paystack_keys(config)
    if not ref or not secret_key:
        return False, "Online payment verification is not configured for this business.", None

    verify_resp = _paystack_api_request('GET', f'/transaction/verify/{quote(ref)}', secret_key)
    if not verify_resp.get('status') or not isinstance(verify_resp.get('data'), dict):
        return False, verify_resp.get('message') or "Could not verify transaction with Paystack.", None

    data = verify_resp['data']
    pay_status = (data.get('status') or '').lower()
    if pay_status != 'success':
        stale_cutoff = timezone.now() - timedelta(hours=2)
        if fail_if_incomplete or pay_status in ('failed', 'reversed'):
            PaystackTransaction.objects.filter(reference=ref, processed=False).update(status='FAILED')
        else:
            PaystackTransaction.objects.filter(
                reference=ref,
                processed=False,
                created_at__lte=stale_cutoff,
            ).update(status='FAILED')
        return False, f"Transaction status is '{pay_status or 'incomplete'}'. No charge was applied.", None

    try:
        paid_pesewas = int(data.get('amount') or 0)
    except (TypeError, ValueError):
        paid_pesewas = 0
    try:
        fees_pesewas = max(0, int(data.get('fees') or 0))
    except (TypeError, ValueError):
        fees_pesewas = 0

    ghs_paid = (Decimal(paid_pesewas) / Decimal('100')).quantize(Decimal('0.01'))
    paystack_fee_ghs = (Decimal(fees_pesewas) / Decimal('100')).quantize(Decimal('0.01'))

    from django.utils.dateparse import parse_datetime

    raw_channel = (data.get('channel') or 'momo').lower()
    if 'mobile' in raw_channel or 'momo' in raw_channel:
        mapped_method = 'momo'
    elif 'card' in raw_channel:
        mapped_method = 'card'
    else:
        mapped_method = 'bank'
    method_display = _format_payment_method_label(raw_channel) or _format_payment_method_label(mapped_method)
    instrument_display = _extract_masked_paystack_instrument(data, method_display)

    verified_paid_dt = None
    raw_paid_at = data.get('paid_at') or data.get('transaction_date')
    if raw_paid_at:
        parsed_dt = parse_datetime(str(raw_paid_at))
        if parsed_dt is not None:
            verified_paid_dt = timezone.make_aware(parsed_dt, timezone.utc) if timezone.is_naive(parsed_dt) else parsed_dt
    if verified_paid_dt is None:
        verified_paid_dt = timezone.now()

    newly_processed = False
    payment_obj = None
    invoice = None
    credit_amt = Decimal('0.00')
    tx_details = None

    with transaction.atomic():
        tx = (
            PaystackTransaction.objects.select_for_update()
            .filter(reference=ref)
            .first()
        )

        if tx and tx.processed:
            existing_pay = Payment.objects.filter(invoice=tx.invoice).first()
            return True, "Payment already verified and recorded.", existing_pay

        if tx:
            expected_pesewas = int((tx.ghs_charge_amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
            if paid_pesewas < expected_pesewas:
                return False, "Verified amount is lower than expected checkout charge.", None
            invoice = tx.invoice
            credit_amt = tx.invoice_credit_amount
        else:
            meta = data.get('metadata') if isinstance(data.get('metadata'), dict) else {}
            inv_id = meta.get('invoice_id')
            if not inv_id:
                return False, "Invoice metadata missing on transaction.", None
            inv_qs = Invoice.objects.filter(id=inv_id).select_related('student', 'user', 'workspace')
            if expected_workspace is not None:
                inv_qs = inv_qs.filter(workspace=expected_workspace)
            invoice = inv_qs.first()
            if not invoice:
                return False, "Target invoice not found in this business vault.", None
            try:
                credit_amt = Decimal(str(meta.get('invoice_credit_amount') or ghs_paid)).quantize(Decimal('0.01'))
            except Exception:
                credit_amt = ghs_paid
            tx = PaystackTransaction.objects.create(
                invoice=invoice,
                reference=ref,
                invoice_currency=invoice.currency or 'GHS',
                invoice_credit_amount=credit_amt,
                ghs_charge_amount=ghs_paid,
                platform_fee_ghs=Decimal('0.00'),
                subaccount_code=None,
                exchange_rate_used=Decimal(str(meta.get('exchange_rate_used') or '1.0000')),
            )

        had_existing_payment = Payment.objects.filter(invoice=invoice).exists()

        payment_obj = Payment(
            invoice=invoice,
            amount=credit_amt,
            date=timezone.localdate(verified_paid_dt),
            method=mapped_method,
            reference=ref,
        )
        payment_obj._custom_method_label = instrument_display
        payment_obj._custom_log_dt = verified_paid_dt
        payment_obj.save()
        payment_obj = Payment.objects.filter(invoice=invoice).order_by('-id').first() or payment_obj
        invoice.refresh_from_db()

        if invoice.grand_total > Decimal('0.00') and invoice.balance_due <= Decimal('0.00') and not invoice.is_paid:
            Invoice.objects.filter(pk=invoice.pk).update(is_paid=True)
            invoice.is_paid = True

        platform_fee_ghs = (tx.platform_fee_ghs or Decimal('0.00')).quantize(Decimal('0.01'))
        net_settlement_ghs = max(Decimal('0.00'), ghs_paid - paystack_fee_ghs - platform_fee_ghs).quantize(Decimal('0.01'))

        tx.ghs_charge_amount = ghs_paid
        tx.paystack_fee_ghs = paystack_fee_ghs
        tx.net_settlement_ghs = net_settlement_ghs
        tx.channel = raw_channel
        tx.payment_instrument = instrument_display
        tx.status = 'SUCCESS'
        tx.processed = True
        tx.verified_at = timezone.now()
        tx.save()

        if invoice.workspace_id:
            config = invoice.workspace
        tx_details = _build_paystack_email_tx_details(
            data=data,
            tx=tx,
            config=config,
            method_display=method_display,
            instrument_display=instrument_display,
        )

        log_actor = invoice.user or User.objects.filter(is_superuser=True).first()
        if log_actor and had_existing_payment:
            ActivityLog.objects.create(
                workspace=invoice.workspace,
                user=log_actor,
                category='FINANCE',
                action=f"Online Paystack Installment ({invoice.currency} {credit_amt:,.2f} via {instrument_display}) on {payment_obj.receipt_number} for {invoice.invoice_number}"[:255]
            )

        newly_processed = True

    if newly_processed and invoice and payment_obj:
        dispatch_smart_payment_notifications(
            payment_obj,
            amount_just_paid=credit_amt,
            method_label=method_display,
            source_label="Paystack Online Link",
            request=request,
            user=invoice.user,
            tx_details=tx_details,
            force_send_both=True,
        )

    return True, "Payment verified and applied successfully.", payment_obj

def pay_invoice_view(request, token):
    import uuid
    from decimal import ROUND_HALF_UP
    from django.core import signing
    from django.urls import reverse

    try:
        payload = signing.loads(token, salt='nanabill-pay-link-v1', max_age=60 * 60 * 24 * 365)
    except signing.SignatureExpired:
        return HttpResponse('This payment link has expired. Please request an updated invoice link.', status=410)
    except signing.BadSignature:
        return HttpResponse('Invalid payment link.', status=403)

    if payload.get('t') != 'pay' or not payload.get('id'):
        return HttpResponse('Invalid payment link.', status=403)

    invoice = get_object_or_404(Invoice.objects.select_related('student', 'user', 'workspace'), id=payload['id'])
    if request.method == 'GET' and _reconcile_pending_paystack_transactions(invoice=invoice, request=request, max_checks=2):
        invoice.refresh_from_db()
    config = invoice.workspace or SystemConfiguration.objects.order_by('id').first()

    dual = _get_invoice_dual_currency_metrics(invoice, config)
    total_billed = dual['disp_total_billed']
    total_paid = dual['disp_total_paid']
    balance_due = dual['disp_balance_due']
    is_paid = invoice.is_paid or (total_billed > Decimal('0.00') and balance_due <= Decimal('0.00'))
    status_label = get_invoice_status_label(invoice)

    inv_curr = (invoice.currency or 'GHS').strip().upper()
    symbols = {'GHS': 'GH₵', 'USD': '$', 'EUR': '€', 'GBP': '£'}
    currency_symbol = symbols.get(inv_curr, inv_curr)

    fx_rate = dual['fx_rate']
    needs_fx_conversion = dual['is_foreign_currency']
    ghs_full_equivalent = dual['ghs_balance_due']
    online_enabled = can_accept_online_payment(invoice, config)

    latest_payment = invoice.payments.order_by('-id').first()
    public_invoice_url = build_public_pdf_url(request, 'public_invoice_pdf', 'inv', invoice.id)
    public_receipt_url = (
        build_public_pdf_url(request, 'public_receipt_pdf', 'rec', latest_payment.id)
        if (latest_payment and is_paid) else ""
    )

    checkout_error = request.GET.get('error', '').strip()
    just_paid = request.GET.get('paid') == '1'

    if request.method == 'POST':
        if is_paid:
            return redirect(reverse('pay_invoice', kwargs={'token': token}))
        if not online_enabled:
            checkout_error = "Online payment is currently unavailable for this invoice. Please use the bank or Mobile Money details below."
        else:
            # Clients can always pay in full or in flexible installments regardless of automation toggles
            allow_partial = True
            pay_mode = request.POST.get('payment_mode', 'full')
            credit_amount = balance_due

            if allow_partial and pay_mode == 'partial':
                raw_amt = (request.POST.get('custom_amount') or '').replace(',', '').strip()
                try:
                    raw_dec = Decimal(raw_amt)
                    if not raw_dec.is_finite():
                        raise ValueError("Non-finite decimal")
                    parsed_amt = raw_dec.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                except Exception:
                    parsed_amt = Decimal('0.00')

                if parsed_amt <= Decimal('0.00'):
                    checkout_error = f"Please enter a valid installment amount in {inv_curr}."
                elif parsed_amt > balance_due:
                    checkout_error = f"Amount cannot exceed the remaining balance ({inv_curr} {balance_due:,.2f})."
                else:
                    if (balance_due - parsed_amt) <= Decimal('0.01'):
                        credit_amount = balance_due
                    else:
                        credit_amount = parsed_amt

            if not checkout_error:
                ghs_base = (credit_amount * fx_rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                pass_fee = bool(getattr(config, 'pass_gateway_fee_to_client', False))
                if pass_fee:
                    ghs_charge = (ghs_base / Decimal('0.9805')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    convenience_fee_ghs = max(Decimal('0.00'), ghs_charge - ghs_base).quantize(Decimal('0.01'))
                else:
                    ghs_charge = ghs_base
                    convenience_fee_ghs = Decimal('0.00')
                min_ghs = Decimal('1.00')

                if ghs_charge < min_ghs:
                    checkout_error = f"Minimum online checkout amount is GHS {min_ghs:,.2f}."
                else:
                    ref = f"NB-INV{invoice.id}-{uuid.uuid4().hex[:10].upper()}"
                    payer_email = (
                        (invoice.student.email.strip() if (invoice.student and invoice.student.email) else '')
                        or (config.institution_email.strip() if (config and config.institution_email) else '')
                        or 'billing@nanabill.com'
                    )
                    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
                    verify_path = reverse('pay_invoice_verify', kwargs={'token': token})
                    callback_url = f"{site_url}{verify_path}" if site_url else request.build_absolute_uri(verify_path)

                    # 100% Direct BYO Paystack: zero platform charge, zero subaccount split
                    init_payload = {
                        'email': payer_email,
                        'amount': int((ghs_charge * 100).to_integral_value(rounding=ROUND_HALF_UP)),
                        'currency': 'GHS',
                        'reference': ref,
                        'callback_url': callback_url,
                        'channels': ['mobile_money', 'card', 'bank', 'bank_transfer'],
                        'metadata': {
                            'invoice_id': invoice.id,
                            'invoice_number': invoice.invoice_number,
                            'invoice_currency': inv_curr,
                            'invoice_credit_amount': str(credit_amount),
                            'ghs_charge_amount': str(ghs_charge),
                            'convenience_fee_ghs': str(convenience_fee_ghs),
                            'platform_fee_ghs': '0.00',
                            'exchange_rate_used': str(fx_rate),
                            'client_name': invoice.student.full_name if invoice.student else 'Client',
                        },
                    }

                    _, secret_key = get_active_paystack_keys(config)
                    init_resp = _paystack_api_request('POST', '/transaction/initialize', secret_key, init_payload)
                    auth_url = (init_resp.get('data') or {}).get('authorization_url') if init_resp.get('status') else None

                    if auth_url:
                        PaystackTransaction.objects.create(
                            invoice=invoice,
                            reference=ref,
                            invoice_currency=inv_curr,
                            invoice_credit_amount=credit_amount,
                            ghs_charge_amount=ghs_charge,
                            convenience_fee_ghs=convenience_fee_ghs,
                            platform_fee_ghs=Decimal('0.00'),
                            subaccount_code=None,
                            exchange_rate_used=fx_rate,
                            status='PENDING',
                        )
                        return redirect(auth_url)
                    checkout_error = init_resp.get('message') or "Could not connect to Paystack right now. Please try again."

    og_site_name = _sanitize_header_text(
        config.institution_name if (config and config.institution_name) else "NanaBill",
        fallback="NanaBill",
    )
    og_title = (
        f"Invoice #{invoice.invoice_number} (Paid in Full) — {og_site_name}"
        if is_paid
        else f"Pay Invoice #{invoice.invoice_number} — {og_site_name}"
    )
    og_description = (
        f"Official settled invoice record from {og_site_name}. View or download your verified stamped receipt and invoice PDF."
        if is_paid
        else f"Official secure checkout from {og_site_name}. Pay in full or in flexible installments via Mobile Money or Visa/Mastercard."
    )
    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    pay_path = reverse('pay_invoice', kwargs={'token': token})
    og_url = f"{site_url}{pay_path}" if site_url else request.build_absolute_uri(pay_path)
    _, og_digest = _get_og_brand_card_asset(config)
    ws_q = f"ws={config.pk}" if (config and getattr(config, 'pk', None)) else ""
    v_q = f"v={og_digest}" if og_digest else ""
    og_qs = "&".join(p for p in (ws_q, v_q) if p)
    og_img_path = reverse('public_og_brand_card') + (f"?{og_qs}" if og_qs else "")
    og_image_url = f"{site_url}{og_img_path}" if site_url else request.build_absolute_uri(og_img_path)

    pass_gateway_fee = bool(getattr(config, 'pass_gateway_fee_to_client', False))
    if pass_gateway_fee and ghs_full_equivalent > Decimal('0.00'):
        ghs_checkout_full = (ghs_full_equivalent / Decimal('0.9805')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        ghs_convenience_fee_full = max(Decimal('0.00'), ghs_checkout_full - ghs_full_equivalent).quantize(Decimal('0.01'))
    else:
        ghs_checkout_full = ghs_full_equivalent
        ghs_convenience_fee_full = Decimal('0.00')

    return render(request, 'invoices/pay_invoice.html', {
        'invoice': invoice,
        'config': config,
        'token': token,
        'total_billed': total_billed,
        'total_paid': total_paid,
        'balance_due': balance_due,
        'is_paid': is_paid,
        'status_label': status_label,
        'currency_code': inv_curr,
        'currency_symbol': currency_symbol,
        'fx_rate': fx_rate,
        'needs_fx_conversion': needs_fx_conversion,
        'ghs_full_equivalent': ghs_full_equivalent,
        'pass_gateway_fee_to_client': pass_gateway_fee,
        'ghs_checkout_full': ghs_checkout_full,
        'ghs_convenience_fee_full': ghs_convenience_fee_full,
        'online_enabled': online_enabled,
        'allow_partial': True,
        'latest_payment': latest_payment,
        'public_invoice_url': public_invoice_url,
        'public_receipt_url': public_receipt_url,
        'checkout_error': checkout_error,
        'just_paid': just_paid,
        'og_site_name': og_site_name,
        'og_title': og_title,
        'og_description': og_description,
        'og_url': og_url,
        'og_image_url': og_image_url,
        **dual,
        **get_brand_theme(config),
    })


def pay_invoice_verify_view(request, token):
    from urllib.parse import urlencode
    from django.urls import reverse

    reference = (request.GET.get('reference') or request.GET.get('trxref') or '').strip()
    base_pay_url = reverse('pay_invoice', kwargs={'token': token})
    if not reference:
        return redirect(f"{base_pay_url}?{urlencode({'error': 'Payment was cancelled before completion.'})}")

    ok, msg, _ = reconcile_paystack_reference(reference, request=request)
    if ok:
        return redirect(f"{base_pay_url}?{urlencode({'paid': '1', 'ref': reference})}")
    return redirect(f"{base_pay_url}?{urlencode({'error': msg})}")


from django.views.decorators.csrf import csrf_exempt

@csrf_exempt
def paystack_webhook_view(request, webhook_token=None):
    """
    Per-Vault Signed BYO Paystack Webhook Receiver (Fail-Closed).
    Requires the workspace's opaque webhook_token, verifies X-Paystack-Signature
    (HMAC-SHA512) strictly against THAT vault's decrypted Paystack Secret Key,
    and locks reconciliation strictly to invoices owned by that workspace.
    """
    import hmac
    import hashlib

    if request.method != 'POST':
        return HttpResponse(status=405)

    clean_token = (webhook_token or '').strip()
    if not clean_token or not re.match(r'^[A-Za-z0-9_-]{16,64}$', clean_token):
        return HttpResponse('Invalid webhook endpoint', status=404)

    config = SystemConfiguration.objects.filter(paystack_webhook_token=clean_token).first()
    if not config:
        return HttpResponse('Invalid webhook endpoint', status=404)

    _, secret_key = get_active_paystack_keys(config)
    if not secret_key:
        return HttpResponse('Gateway not configured', status=400)

    signature = (request.META.get('HTTP_X_PAYSTACK_SIGNATURE') or '').strip()
    computed = hmac.new(secret_key.encode('utf-8'), request.body, hashlib.sha512).hexdigest()
    if not signature or not hmac.compare_digest(computed, signature):
        return HttpResponse('Invalid signature', status=401)

    try:
        event_payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponse('Invalid JSON', status=400)

    event_name = (event_payload.get('event') or '').strip().lower()
    event_data = event_payload.get('data') or {}

    if event_name == 'charge.success':
        ref = event_data.get('reference')
        if ref:
            reconcile_paystack_reference(ref, request=request, expected_workspace=config)
    elif event_name in ('transfer.success', 'transfer.failed', 'transfer.reversed'):
        from .payroll_engine import handle_paystack_transfer_webhook
        handle_paystack_transfer_webhook(event_name, event_data, workspace=config)

    return HttpResponse('OK', status=200)


def _send_byo_whatsapp_security_notice(config, actor, action_label, raw_ip, detail_line):
    """
    Sends a clean, link-free Security Notice exclusively to the business owner whenever
    their BYO Meta WhatsApp Cloud API credentials or webhook tokens change.
    """
    actor_username = actor.username if actor else "Unknown"
    actor_email = _extract_valid_email(getattr(actor, 'email', '')) if actor else ""
    cfg_pk = config.pk if config else None
    when_str = timezone.localtime(timezone.now()).strftime('%d %b %Y, %I:%M %p')

    def _worker():
        from django.db import close_old_connections

        close_old_connections()
        try:
            live_cfg = SystemConfiguration.objects.filter(pk=cfg_pk).first() if cfg_pk else None
            if not live_cfg:
                return
            connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(live_cfg)
            biz_name = _sanitize_header_text(live_cfg.institution_name, fallback=sender_name)
            biz_email_clean = _extract_valid_email(live_cfg.institution_email)

            owner_recipients = []
            seen = set()
            for cand in (biz_email_clean, actor_email):
                if cand and cand.lower() != 'billing@nanabill.com' and cand.lower() not in seen:
                    seen.add(cand.lower())
                    owner_recipients.append(cand)
            if not owner_recipients:
                return

            rows = [
                ("Security Event", action_label),
                ("Business / Portal", biz_name),
                ("Authorized By", f"{actor_username}" + (f" ({actor_email})" if actor_email else "")),
                ("Details", detail_line),
                ("IP Address", raw_ip or "Unknown"),
                ("Timestamp", when_str),
            ]
            closing = (
                "Your Meta System User Access Token and App Secret are Fernet-encrypted at rest and never exposed in plain text. "
                "If you did NOT authorize this change, revoke your Meta System User token and change your portal password immediately."
            )
            plain_body = (
                f"Hello {biz_name} Team,\n\n"
                f"A WhatsApp Cloud API credential change was authorized via Owner Verification:\n\n"
                + "\n".join(f"• {k}: {v}" for k, v in rows)
                + f"\n\n{closing}\n\nKind regards,\n{sender_name}"
            )
            owner_email = _build_transactional_email(
                subject=f"Security Notice — {action_label}: {biz_name}"[:255],
                text_body=plain_body,
                from_email=from_email,
                to_emails=owner_recipients,
                reply_to=[reply_email],
                connection=connection,
                config=live_cfg,
                sender_name=sender_name,
                heading=f"WhatsApp API Security Notice — {action_label}",
                greeting=f"Hello {biz_name} Team,",
                intro_paragraphs=[f"{actor_username} completed Owner Verification and performed: {action_label}."],
                summary_rows=rows,
                closing_note=closing,
                doc_badge="WhatsApp Security Notice",
                footer_note="Automated link-free security notice triggered whenever Meta WhatsApp Cloud API credentials change.",
                sign_off_name=sender_name,
            )
            _send_email_with_fresh_connection(owner_email, label="BYO WHATSAPP SECURITY NOTICE")
        except Exception as err:
            print(f"BYO WHATSAPP SECURITY NOTICE NOTE: {err}")
        finally:
            close_old_connections()

    threading.Thread(target=_worker, daemon=True, name="nanabill-byo-whatsapp-notice").start()


@login_required
@require_POST
def whatsapp_test_keys_view(request):
    """
    Owner-only, rate-limited endpoint to verify a business's own Meta Phone Number ID,
    Permanent Access Token, and WABA Utility Template approval statuses live.
    """
    from django.core.cache import cache

    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse(
            {'ok': False, 'message': 'Workspace Owner clearance is required to test Meta WhatsApp API credentials.'},
            status=403,
        )

    rate_key = f"nb_wa_test_keys_{request.user.id}"
    if cache.get(rate_key):
        return JsonResponse({'ok': False, 'message': 'Please wait a few seconds before testing again.'}, status=429)
    cache.set(rate_key, 1, timeout=4)

    posted_pid = (request.POST.get('whatsapp_phone_number_id') or '').strip()
    posted_waba = (request.POST.get('whatsapp_business_account_id') or '').strip()
    posted_tok = (request.POST.get('whatsapp_access_token') or '').strip()

    effective_pid = posted_pid or (workspace.whatsapp_phone_number_id or '').strip()
    effective_waba = posted_waba or (workspace.whatsapp_business_account_id or '').strip()
    effective_tok = posted_tok or decrypt_whatsapp_token(workspace.whatsapp_access_token_encrypted)

    if not effective_pid or not effective_tok:
        return JsonResponse(
            {'ok': False, 'message': 'Enter both your Meta Phone Number ID and Permanent System User Access Token first.'},
            status=400,
        )

    tpls = get_vault_whatsapp_templates(workspace)
    tpl_check = {
        'invoice': sanitize_meta_template_name(request.POST.get('whatsapp_template_invoice'), tpls['invoice']),
        'partial': sanitize_meta_template_name(request.POST.get('whatsapp_template_partial'), tpls['partial']),
        'receipt': sanitize_meta_template_name(request.POST.get('whatsapp_template_receipt'), tpls['receipt']),
        'reminder': sanitize_meta_template_name(request.POST.get('whatsapp_template_reminder'), tpls['reminder']),
    }

    ok, data = test_whatsapp_credentials_and_templates(
        effective_pid,
        effective_tok,
        waba_id=effective_waba,
        template_names=tpl_check,
    )
    if not ok:
        return JsonResponse({'ok': False, 'message': data.get('message') or 'Meta API verification failed.'}, status=400)

    return JsonResponse({
        'ok': True,
        'display_phone_number': data.get('display_phone_number', ''),
        'verified_name': data.get('verified_name', ''),
        'quality_rating': data.get('quality_rating', 'UNKNOWN'),
        'discovered_waba_id': data.get('discovered_waba_id', ''),
        'waba_checked': data.get('waba_checked', False),
        'waba_note': data.get('waba_note', ''),
        'has_pay_button_flag': bool(getattr(settings, 'WHATSAPP_TEMPLATE_HAS_PAY_BUTTON', False)),
        'templates': data.get('templates', []),
        'message': (
            f"Connected to {data.get('verified_name') or 'your Meta WhatsApp Business account'} "
            f"({data.get('display_phone_number') or effective_pid}) — Quality: {data.get('quality_rating', 'UNKNOWN')}."
        ),
    })


@login_required
@require_POST
def whatsapp_auto_provision_view(request):
    """
    Owner-only, rate-limited 1-Click Option 2 Provisioner:
    Auto-discovers WABA ID & display number, uploads a minimal sample PDF via Meta's
    Resumable Upload API, submits all missing Utility PDF templates to Meta, and
    subscribes the Business Vault's webhook automatically.
    """
    from django.core.cache import cache

    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse(
            {'ok': False, 'message': 'Workspace Owner clearance is required to auto-provision Meta WhatsApp templates.'},
            status=403,
        )

    rate_key = f"nb_wa_autoprovision_{request.user.id}"
    if cache.get(rate_key):
        return JsonResponse(
            {'ok': False, 'message': 'Please wait 10 seconds before running Auto-Setup again.'},
            status=429,
        )
    cache.set(rate_key, 1, timeout=10)

    posted_pid = re.sub(r'[^0-9]+', '', (request.POST.get('whatsapp_phone_number_id') or '').strip())
    posted_waba = re.sub(r'[^0-9]+', '', (request.POST.get('whatsapp_business_account_id') or '').strip())
    posted_tok = (request.POST.get('whatsapp_access_token') or '').strip()

    effective_pid = posted_pid or (workspace.whatsapp_phone_number_id or '').strip()
    effective_waba = posted_waba or (workspace.whatsapp_business_account_id or '').strip()
    effective_tok = posted_tok or decrypt_whatsapp_token(workspace.whatsapp_access_token_encrypted)

    if not effective_pid or not effective_tok:
        return JsonResponse(
            {'ok': False, 'message': 'Enter both your Meta Phone Number ID and Permanent System User Access Token first.'},
            status=400,
        )

    tpls = get_vault_whatsapp_templates(workspace)
    tpl_map = {
        'invoice': sanitize_meta_template_name(request.POST.get('whatsapp_template_invoice'), tpls['invoice']),
        'partial': sanitize_meta_template_name(request.POST.get('whatsapp_template_partial'), tpls['partial']),
        'receipt': sanitize_meta_template_name(request.POST.get('whatsapp_template_receipt'), tpls['receipt']),
        'reminder': sanitize_meta_template_name(request.POST.get('whatsapp_template_reminder'), tpls['reminder']),
    }
    raw_lang = re.sub(r'[^A-Za-z0-9_-]+', '', (request.POST.get('whatsapp_template_language') or '').strip())
    lang_code = (raw_lang or tpls['language'] or 'en_US')[:20]

    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    wa_wh_path = f"/webhooks/whatsapp/{workspace.whatsapp_webhook_token}/" if workspace.whatsapp_webhook_token else ""
    callback_url = f"{site_url}{wa_wh_path}" if (site_url and wa_wh_path) else ""

    ok, data = auto_provision_whatsapp_templates_and_webhook(
        phone_number_id=effective_pid,
        access_token=effective_tok,
        waba_id=effective_waba,
        template_names=tpl_map,
        language_code=lang_code,
        callback_url=callback_url,
        verify_token=workspace.whatsapp_verify_token or '',
    )
    if not ok:
        return JsonResponse({'ok': False, 'message': data.get('message') or 'Auto-Setup failed.'}, status=400)

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=(
            f"Ran 1-Click Meta WhatsApp Auto-Setup "
            f"(Created {data.get('created_count', 0)}, Existing {data.get('existing_count', 0)}, "
            f"Webhook {'OK' if data.get('webhook_subscribed') else 'Pending'})"
        )[:255],
    )
    return JsonResponse({'ok': True, **data})


@csrf_exempt
def whatsapp_webhook_view(request, webhook_token=None):
    """
    Per-Vault Signed BYO Meta WhatsApp Cloud API Webhook Receiver (Fail-Closed):
    - GET: Verifies Meta subscription handshake strictly against THIS vault's verify token.
    - POST: Verifies X-Hub-Signature-256 (HMAC-SHA256) strictly against THIS vault's
      decrypted Meta App Secret and updates WhatsAppLog strictly inside this Business Vault.
    """
    import hmac

    clean_token = (webhook_token or '').strip()
    if not clean_token or not re.match(r'^[A-Za-z0-9_-]{16,64}$', clean_token):
        return HttpResponse('Invalid webhook endpoint', status=404)

    config = SystemConfiguration.objects.filter(whatsapp_webhook_token=clean_token).first()
    if not config:
        return HttpResponse('Invalid webhook endpoint', status=404)

    if request.method == 'GET':
        mode = (request.GET.get('hub.mode') or '').strip()
        verify_token = (request.GET.get('hub.verify_token') or '').strip()
        challenge = (request.GET.get('hub.challenge') or '').strip()
        expected_token = (config.whatsapp_verify_token or '').strip()

        if (
            mode == 'subscribe'
            and expected_token
            and verify_token
            and hmac.compare_digest(verify_token, expected_token)
            and re.match(r'^[A-Za-z0-9_-]{1,128}$', challenge)
        ):
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return HttpResponse('Verification failed', status=403)

    if request.method != 'POST':
        return HttpResponse(status=405)

    app_secret = decrypt_whatsapp_app_secret(config.whatsapp_app_secret_encrypted)
    signature_header = (request.META.get('HTTP_X_HUB_SIGNATURE_256') or '').strip()
    if not verify_meta_webhook_signature(request.body, signature_header, app_secret=app_secret):
        return HttpResponse('Invalid signature', status=401)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponse('Invalid JSON', status=400)

    if payload.get('object') == 'whatsapp_business_account':
        process_whatsapp_webhook_payload(payload, workspace=config)

    return HttpResponse('EVENT_RECEIVED', status=200)


@login_required
def delete_invoice(request, invoice_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    invoice = get_object_or_404(
        scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
        id=invoice_id,
    )
    if is_invoice_cleared(invoice):
        messages.warning(request, f"Invoice #{invoice.invoice_number} is Paid in Full and read-only.")
        return redirect('dashboard')
    if request.method == 'POST':
        from django.db import transaction

        invoice_num = invoice.invoice_number
        try:
            with transaction.atomic():
                old_qty_by_item = {}
                for it in invoice.items.all():
                    if it.inventory_item_id:
                        old_qty_by_item[it.inventory_item_id] = (
                            old_qty_by_item.get(it.inventory_item_id, 0) + int(it.quantity or 0)
                        )
                if old_qty_by_item:
                    sync_invoice_inventory_deductions(
                        invoice,
                        old_qty_by_item_id=old_qty_by_item,
                        new_qty_by_item_id={},
                        user=request.user,
                    )
                invoice.delete()
        except ValidationError as lock_err:
            messages.warning(request, lock_err.messages[0] if lock_err.messages else f"Invoice #{invoice_num} is Paid in Full and read-only.")
            return redirect('dashboard')
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            action=f"Deleted Invoice {invoice_num}"
        )
        messages.success(request, f"Invoice {invoice_num} deleted successfully.")
    return redirect('dashboard')

def _incomplete_student_q():
    return (
        Q(location__isnull=True) | Q(location__exact='') |
        Q(email__isnull=True) | Q(email__exact='') |
        Q(phone__isnull=True) | Q(phone__exact='')
    )


def _build_incomplete_students_json(workspace=None, branch=None):
    from django.urls import reverse

    incomplete_qs = scope_queryset_for_tenant(
        Student.objects.filter(_incomplete_student_q()),
        workspace,
        branch,
    ).order_by(Lower('full_name'), 'id')
    payload = {}
    for stu in incomplete_qs:
        missing = stu.missing_important_fields
        if missing:
            payload[str(stu.id)] = {
                'name': stu.full_name,
                'code': stu.index_number,
                'missing': missing,
                'edit_url': reverse('edit_student', args=[stu.id]),
            }
    return json.dumps(payload)


def _build_open_invoices_json(exclude_invoice_id=None, workspace=None, branch=None):
    """
    Maps every Student ID strictly inside this Business Vault & Branch that is blocked
    from receiving a second open invoice while an unpaid balance still exists.
    """
    from urllib.parse import quote
    from django.urls import reverse

    open_qs = (
        scope_queryset_for_tenant(Invoice.objects.filter(is_paid=False), workspace, branch)
        .select_related('student')
        .prefetch_related('items', 'payments')
        .order_by('-date_created', '-id')
    )
    if exclude_invoice_id:
        open_qs = open_qs.exclude(pk=exclude_invoice_id)

    open_by_student_id = {}
    open_by_name_norm = {}
    for inv in open_qs:
        if inv.is_paid_in_full or not inv.student:
            continue
        bal = max(Decimal('0.00'), inv.balance_due)
        info = {
            'student_name': inv.student.full_name,
            'invoice_id': inv.id,
            'invoice_number': inv.invoice_number,
            'currency': inv.currency or 'GHS',
            'balance_due': f"{bal:,.2f}",
            'status': 'PARTIALLY PAID' if inv.total_paid > Decimal('0.00') else 'UNPAID',
            'record_payment_url': reverse('record_payment', args=[inv.id]),
            'dashboard_url': f"{reverse('dashboard')}?q={quote(inv.invoice_number)}",
        }
        open_by_student_id.setdefault(inv.student_id, info)
        norm_name = Invoice._normalize_client_name(inv.student.full_name)
        if norm_name:
            open_by_name_norm.setdefault(norm_name, info)

    if not open_by_student_id and not open_by_name_norm:
        return json.dumps({})

    payload = {}
    for stu in scope_queryset_for_tenant(Student.objects.all(), workspace, branch).only('id', 'full_name'):
        matched = open_by_student_id.get(stu.id)
        if not matched:
            norm_name = Invoice._normalize_client_name(stu.full_name)
            matched = open_by_name_norm.get(norm_name) if norm_name else None
        if matched:
            payload[str(stu.id)] = matched

    return json.dumps(payload)


def _sanitize_spreadsheet_cell(raw_val, max_len=200, is_phone=False):
    """
    Neutralizes CSV/Excel formula injection (=, +, -, @, tab, CR) and control
    characters while preserving legitimate international phone prefixes (+233...).
    """
    text = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(raw_val if raw_val is not None else '')).strip()
    if not text:
        return ''
    if is_phone:
        # Preserve valid international '+' prefix only when followed strictly by phone characters
        if text.startswith('+') and re.match(r'^\+[0-9\s\-()]{6,22}$', text):
            return re.sub(r'\s{2,}', ' ', text)[:max_len]
        text = text.lstrip("=+-@\t\r")
        return re.sub(r'[^0-9+\s\-()]', '', text).strip()[:max_len]

    while text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        text = text[1:].lstrip()
    return re.sub(r'\s{2,}', ' ', text).strip()[:max_len]


def _normalize_import_header(raw_header):
    h = re.sub(r'[^a-z0-9]+', ' ', str(raw_header or '').lower()).strip()
    if not h:
        return None
    if any(k in h for k in ('full name', 'business name', 'client name', 'student name', 'user name', 'customer name')) or h in ('name', 'client', 'student', 'user', 'business'):
        return 'full_name'
    if any(k in h for k in ('email', 'e mail', 'mail')):
        return 'email'
    if any(k in h for k in ('phone', 'whatsapp', 'mobile', 'tel', 'contact')):
        return 'phone'
    if any(k in h for k in ('location', 'address', 'city', 'town', 'region')):
        return 'location'
    if any(k in h for k in ('occupation', 'program', 'programme', 'profession', 'role', 'job', 'category', 'department')):
        return 'program'
    if any(k in h for k in ('index', 'user id', 'client id', 'ref', 'code')):
        return 'ignored_id'
    return None


@login_required
def student_list(request):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    query = (request.GET.get('q') or '').strip()
    active_filter = (request.GET.get('filter') or '').strip().lower()

    base_qs = scope_queryset_for_tenant(Student.objects.all(), workspace, active_branch)
    total_users_count = base_qs.count()
    incomplete_count = base_qs.filter(_incomplete_student_q()).count()

    students_qs = base_qs.order_by(Lower('full_name'), 'id')
    if active_filter == 'incomplete':
        students_qs = students_qs.filter(_incomplete_student_q())

    if query:
        students_qs = students_qs.filter(
            Q(full_name__icontains=query) |
            Q(index_number__icontains=query) |
            Q(email__icontains=query) |
            Q(phone__icontains=query) |
            Q(program__icontains=query) |
            Q(location__icontains=query)
        ).distinct()

    paginator = Paginator(students_qs, 25)
    page_number = request.GET.get('page')
    students = paginator.get_page(page_number)

    return render(request, 'invoices/student_list.html', {
        'students': students,
        'query': query,
        'active_filter': active_filter,
        'student_count': paginator.count,
        'total_users_count': total_users_count,
        'incomplete_count': incomplete_count,
        'open_import': request.GET.get('open_import') == '1',
    })


@login_required
def download_bulk_student_template(request):
    """
    Generates a clean, ready-to-fill Excel (.xlsx) or CSV (.csv) template for
    bulk importing users. User ID / Reference Code is intentionally omitted
    because NanaBill auto-generates it for every imported row.
    """
    import csv

    fmt = (request.GET.get('format') or 'xlsx').strip().lower()
    headers = [
        'Full Name / Business Name *',
        'Location *',
        'Email Address *',
        'Phone / WhatsApp Number *',
        'Occupation (Optional)',
    ]
    sample_rows = [
        ['Ama Mensah', 'East Legon, Accra', 'ama.mensah@example.com', '+233241234567', 'Fashion Designer'],
        ['Kwame Boateng Ventures', 'Adum, Kumasi', '', '', 'Importer'],
    ]

    if fmt == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="NanaBill_Bulk_Users_Template.csv"'
        response.write('\ufeff')
        writer = csv.writer(response)
        writer.writerow(headers)
        for row in sample_rows:
            writer.writerow(row)
        return response

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Users Import'

    header_fill = PatternFill(start_color='002147', end_color='002147', fill_type='solid')
    header_font = Font(color='F7E29C', bold=True, size=11)

    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='left', vertical='center')

    for row in sample_rows:
        ws.append(row)

    widths = [32, 26, 30, 26, 26]
    for idx, width in enumerate(widths, start=1):
        col_letter = openpyxl.utils.get_column_letter(idx)
        ws.column_dimensions[col_letter].width = width

    ws.row_dimensions[1].height = 24
    ws.freeze_panes = 'A2'

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="NanaBill_Bulk_Users_Template.xlsx"'
    return response


@login_required
@require_POST
def bulk_import_students(request):
    """
    Security-hardened bulk user importer supporting .xlsx and .csv files up to
    10,000 rows per upload:
    - Magic-byte, macro, zip-bomb & XXE DTD verification on Excel files
    - Formula-injection sanitization on every cell
    - Auto-generates unique User ID / Reference Codes in batch
    - Sorts imported records strictly A-Z (alphabetical)
    - Flags rows missing (*) Important fields with a clear pre-invoice warning
    """
    import csv
    import zipfile
    from django.core.cache import cache
    from django.db import transaction

    throttle_key = f"nb_bulk_import_user_{request.user.id}"
    if cache.get(throttle_key):
        messages.warning(request, "Please wait a few seconds before starting another bulk import.")
        return redirect('student_list')
    cache.set(throttle_key, 1, timeout=5)

    uploaded = request.FILES.get('import_file')
    if not uploaded:
        messages.error(request, "Please choose a CSV or Excel (.xlsx) file to upload.")
        return redirect('student_list')

    max_bytes = 5 * 1024 * 1024  # 5 MB hard cap
    max_rows = 10000
    if uploaded.size > max_bytes:
        messages.error(request, "File is too large. Maximum allowed size is 5 MB (up to 10,000 rows per upload).")
        return redirect('student_list')

    filename = (uploaded.name or '').strip()
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ('.csv', '.xlsx'):
        messages.error(request, "Unsupported file format. Please upload a .xlsx (Excel) or .csv file only (macro .xlsm files are blocked for security).")
        return redirect('student_list')

    raw_bytes = uploaded.read()
    raw_rows = []

    if ext == '.xlsx':
        # 1. Magic-byte & archive safety checks (block disguised files, macros, zip bombs & XXE)
        if not raw_bytes.startswith(b'PK\x03\x04'):
            messages.error(request, "Invalid Excel file signature. Please upload a genuine .xlsx workbook.")
            return redirect('student_list')

        buf = BytesIO(raw_bytes)
        try:
            with zipfile.ZipFile(buf, 'r') as zf:
                total_uncompressed = 0
                for info in zf.infolist():
                    lower_name = info.filename.lower()
                    if 'vbaproject' in lower_name or lower_name.endswith('.bin'):
                        messages.error(request, "Macro-enabled spreadsheets are blocked for security. Save as a standard .xlsx or .csv file.")
                        return redirect('student_list')
                    total_uncompressed += info.file_size
                    if total_uncompressed > 30 * 1024 * 1024:
                        messages.error(request, "Spreadsheet exceeds safe uncompressed size limit (30 MB).")
                        return redirect('student_list')
                    if lower_name.endswith('.xml') or lower_name.endswith('.rels'):
                        head_chunk = zf.read(info.filename)[:4096]
                        if b'<!DOCTYPE' in head_chunk.upper() or b'<!ENTITY' in head_chunk.upper():
                            messages.error(request, "Blocked potentially unsafe XML declarations inside spreadsheet.")
                            return redirect('student_list')
        except zipfile.BadZipFile:
            messages.error(request, "Corrupted .xlsx file. Please re-save and upload again.")
            return redirect('student_list')

        import openpyxl

        buf.seek(0)
        wb = None
        try:
            wb = openpyxl.load_workbook(buf, read_only=True, data_only=True)
            ws = wb.active
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx > max_rows + 1:
                    messages.error(request, f"File exceeds the {max_rows:,}-row safety limit per upload. Split into batches of {max_rows:,} rows.")
                    return redirect('student_list')
                raw_rows.append(list(row))
        except Exception:
            messages.error(request, "Could not read this Excel workbook. Please download the sample template and try again.")
            return redirect('student_list')
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass
    else:
        # CSV decode (UTF-8 BOM / UTF-8 / Latin-1 fallback)
        decoded = None
        for encoding in ('utf-8-sig', 'utf-8', 'latin-1'):
            try:
                decoded = raw_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if decoded is None:
            messages.error(request, "Could not decode CSV file text. Save as UTF-8 CSV and retry.")
            return redirect('student_list')

        sample_chunk = decoded[:4096]
        delimiter = ';' if (sample_chunk.count(';') > sample_chunk.count(',') and ',' not in sample_chunk.splitlines()[0]) else ','
        reader = csv.reader(decoded.splitlines(), delimiter=delimiter)
        for idx, row in enumerate(reader):
            if idx > max_rows + 1:
                messages.error(request, f"File exceeds the {max_rows:,}-row safety limit per upload. Split into batches of {max_rows:,} rows.")
                return redirect('student_list')
            raw_rows.append(row)

    # Strip completely empty rows
    non_empty_rows = [
        r for r in raw_rows
        if any(str(cell or '').strip() for cell in r)
    ]
    if not non_empty_rows:
        messages.error(request, "The uploaded file contains no user rows.")
        return redirect('student_list')

    # Smart header detection (supports full template OR plain 1-column list of names!)
    first_row = non_empty_rows[0]
    col_map = {}
    for col_idx, cell_val in enumerate(first_row):
        mapped = _normalize_import_header(cell_val)
        if mapped and mapped not in col_map:
            col_map[mapped] = col_idx

    if 'full_name' in col_map:
        data_rows = non_empty_rows[1:]
    else:
        # No recognized header row — treat as positional columns (Name, Location, Email, Phone, Occupation)
        col_map = {'full_name': 0, 'location': 1, 'email': 2, 'phone': 3, 'program': 4}
        data_rows = non_empty_rows

    if not data_rows:
        messages.error(request, "Your file only had column headers and no user rows below them.")
        return redirect('student_list')

    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "Your account is not linked to an active Business Vault.")
        return redirect('student_list')
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    branch_students_qs = scope_queryset_for_tenant(Student.objects.all(), workspace, active_branch)
    existing_emails = {
        e.strip().lower()
        for e in branch_students_qs.exclude(email='').values_list('email', flat=True)
        if e and e.strip()
    }
    existing_name_phone = {
        ((n or '').strip().lower(), (p or '').strip())
        for n, p in branch_students_qs.values_list('full_name', 'phone')
        if (n or '').strip()
    }

    parsed_records = []
    skipped_blank = 0
    skipped_duplicates = 0
    invalid_email_cleared = 0
    seen_batch_emails = set()
    seen_batch_name_phone = set()

    def _cell(row_vals, key):
        idx = col_map.get(key)
        if idx is None or idx >= len(row_vals):
            return ''
        return row_vals[idx]

    for row_vals in data_rows:
        full_name = _sanitize_spreadsheet_cell(_cell(row_vals, 'full_name'), max_len=200)
        if not full_name:
            skipped_blank += 1
            continue

        location = _sanitize_spreadsheet_cell(_cell(row_vals, 'location'), max_len=255)
        raw_email = _sanitize_spreadsheet_cell(_cell(row_vals, 'email'), max_len=254)
        phone = _sanitize_spreadsheet_cell(_cell(row_vals, 'phone'), max_len=20, is_phone=True)
        program = _sanitize_spreadsheet_cell(_cell(row_vals, 'program'), max_len=200)

        clean_email = ''
        if raw_email:
            valid_addr = _extract_valid_email(raw_email)
            if valid_addr:
                clean_email = valid_addr
            else:
                invalid_email_cleared += 1

        email_low = clean_email.lower()
        name_phone_key = (full_name.lower(), phone)

        if email_low and (email_low in existing_emails or email_low in seen_batch_emails):
            skipped_duplicates += 1
            continue
        if name_phone_key in existing_name_phone or name_phone_key in seen_batch_name_phone:
            skipped_duplicates += 1
            continue

        if email_low:
            seen_batch_emails.add(email_low)
        seen_batch_name_phone.add(name_phone_key)

        parsed_records.append({
            'full_name': full_name,
            'location': location or None,
            'email': clean_email,
            'phone': phone,
            'program': program or None,
        })

    if not parsed_records:
        messages.warning(
            request,
            f"No new users were added ({skipped_duplicates} duplicate(s) skipped, {skipped_blank} blank row(s) ignored)."
        )
        return redirect('student_list')

    # Sort strictly A-Z alphabetically before assigning auto-generated IDs and inserting
    parsed_records.sort(key=lambda r: r['full_name'].lower())
    generated_codes = StudentForm.generate_bulk_client_codes(len(parsed_records), workspace=workspace)

    objects_to_create = []
    incomplete_imported = 0
    for rec, ref_code in zip(parsed_records, generated_codes):
        if not rec['location'] or not rec['email'] or not rec['phone']:
            incomplete_imported += 1
        objects_to_create.append(Student(
            workspace=workspace,
            branch=active_branch,
            index_number=ref_code,
            full_name=rec['full_name'],
            location=rec['location'],
            email=rec['email'],
            phone=rec['phone'],
            program=rec['program'],
            whatsapp_opt_in=True,
        ))

    with transaction.atomic():
        Student.objects.bulk_create(objects_to_create, batch_size=500)
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='CREATE',
            action=(
                f"Bulk imported {len(objects_to_create):,} users alphabetically "
                f"({incomplete_imported:,} missing * important details)"
            )[:255],
        )

    extras = []
    if skipped_duplicates:
        extras.append(f"{skipped_duplicates:,} duplicate(s) skipped")
    if invalid_email_cleared:
        extras.append(f"{invalid_email_cleared:,} invalid email(s) left blank to review")
    extras_note = f" ({'; '.join(extras)})" if extras else ""

    if incomplete_imported > 0:
        messages.warning(
            request,
            f"Successfully added {len(objects_to_create):,} user(s) in A–Z order with auto-generated User IDs{extras_note}. "
            f"IMPORTANT: {incomplete_imported:,} user(s) still have blank (*) Important fields (Location, Email, or Phone/WhatsApp) — "
            f"please fill in all fields marked with an asterisk (*) before sending an invoice."
        )
    else:
        messages.success(
            request,
            f"Successfully added {len(objects_to_create):,} user(s) in A–Z order with auto-generated User IDs{extras_note}! "
            f"Please review all (*) Important details before sending invoices."
        )

    return redirect('student_list')

@login_required
def add_student(request):
    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "Your account is not linked to an active Business Vault.")
        return redirect('student_list')
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    if request.method == 'POST':
        form = StudentForm(request.POST, request.FILES, workspace=workspace)
        if form.is_valid():
            student = form.save(commit=False)
            student.workspace = workspace
            if active_branch is not None:
                student.branch = active_branch
            student.save()
            ActivityLog.objects.create(workspace=workspace, user=request.user, action=f"Added User: {student.full_name}")
            messages.success(request, "User added successfully.")
            return redirect('student_list')
    else:
        form = StudentForm(workspace=workspace)
    return render(request, 'invoices/add_student.html', {'form': form})

@login_required
def edit_student(request, student_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    student = get_object_or_404(
        scope_queryset_for_tenant(Student.objects.all(), workspace, active_branch),
        id=student_id,
    )
    if request.method == 'POST':
        form = StudentForm(request.POST, request.FILES, instance=student, workspace=workspace)
        if form.is_valid():
            form.save()
            ActivityLog.objects.create(workspace=workspace, user=request.user, action=f"Edited details for User: {student.full_name}")
            messages.success(request, "User updated successfully.")
            return redirect('student_list')
    else:
        form = StudentForm(instance=student, workspace=workspace)
    return render(request, 'invoices/add_student.html', {'form': form, 'edit_mode': True, 'student': student})

@login_required
def delete_student(request, student_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    student = get_object_or_404(
        scope_queryset_for_tenant(Student.objects.all(), workspace, active_branch),
        id=student_id,
    )
    if request.method == 'POST':
        student_name = student.full_name
        student.delete()
        ActivityLog.objects.create(workspace=workspace, user=request.user, action=f"Deleted User: {student_name}")
        messages.success(request, "User deleted successfully.")
    return redirect('student_list')

@login_required
def student_detail(request, student_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    student = get_object_or_404(
        scope_queryset_for_tenant(Student.objects.all(), workspace, active_branch),
        id=student_id,
    )
    
    # 1. Define the master list of currencies you support
    all_supported_currencies = ['GHS', 'USD', 'EUR', 'GBP']
    
    # 2. Capture selected currency (default to GHS)
    selected_currency = request.GET.get('currency', 'GHS')
    if selected_currency not in all_supported_currencies:
        selected_currency = 'GHS'
    
    # 3. Pre-calculate summaries for ALL supported currencies for instant switching
    currency_summaries = []
    for curr in all_supported_currencies:
        c_inv_qs = student.invoices.filter(currency=curr).prefetch_related('items')
        c_payments_qs = Payment.objects.filter(
            invoice__student=student,
            invoice__currency=curr
        )
        c_billed_items = sum(
            (item.quantity or 0) * (item.rate or 0)
            for inv in c_inv_qs
            for item in inv.items.all()
        )
        c_billed_fees = c_inv_qs.aggregate(
            f=Sum(F('application_fee') + F('tuition_fee'))
        )['f'] or Decimal('0.00')
        c_billed = Decimal(str(c_billed_items)) + c_billed_fees
        c_paid = c_payments_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        c_balance = c_billed - c_paid
        c_has_data = c_inv_qs.exists() or c_payments_qs.exists()

        currency_summaries.append({
            'currency': curr,
            'total_billed': c_billed,
            'total_paid': c_paid,
            'balance_due': c_balance,
            'has_data': c_has_data,
        })

    active_summary = next((s for s in currency_summaries if s['currency'] == selected_currency), currency_summaries[0])

    inv_qs = student.invoices.filter(currency=selected_currency).prefetch_related('items')
    payments_qs = Payment.objects.filter(
        invoice__student=student, 
        invoice__currency=selected_currency
    ).order_by('-date')

    invoices = inv_qs.order_by('-date_created')
    payments_with_logs = []
    for pmt in payments_qs:
        payments_with_logs.append({'payment': pmt, 'log': pmt.payment_log or ""})

    return render(request, 'invoices/student_detail.html', {
        'student': student,
        'total_billed': active_summary['total_billed'],
        'total_paid': active_summary['total_paid'],
        'balance_due': active_summary['balance_due'],
        'invoices': invoices,
        'payments_with_logs': payments_with_logs,
        'selected_currency': selected_currency,
        'all_supported_currencies': all_supported_currencies,
        'currency_summaries': currency_summaries,
        'has_data': active_summary['has_data'],
    })

def _parse_positive_rate(raw_val, fallback):
    try:
        val = Decimal(str(raw_val or '').strip())
        if val > Decimal('0'):
            return val
    except Exception:
        pass
    return fallback


@login_required
def settings_view(request):
    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "Your account is not linked to an active Business Vault.")
        return redirect('dashboard')
    if not can_view_settings(request.user):
        messages.error(
            request,
            "Access restricted: Settings have been blocked for your login by the Workspace Owner. Use 'My 2FA Security' in the sidebar to manage your 2FA app."
        )
        return redirect('dashboard')
    config = workspace

    if request.method == 'POST':
        if request.POST.get('action') == 'toggle_wai_shield':
            if not request.user.is_superuser:
                messages.error(request, "Superuser clearance is required to modify Wolvatarr Active Intercept.")
                return redirect(f"{request.path}?tab=account")

            if not getattr(settings, 'WOLVATARR_ACTIVE_INTERCEPT_ENABLED', True):
                messages.warning(
                    request,
                    "Wolvatarr Active Intercept is currently forced OFF by WOLVATARR_ACTIVE_INTERCEPT_ENABLED in your environment variables."
                )
                return redirect(f"{request.path}?tab=account")

            new_state = request.POST.get('enable_active_intercept') == '1'
            config.enable_active_intercept = new_state
            config.save()
            SystemConfiguration.objects.exclude(pk=config.pk).update(enable_active_intercept=new_state)

            from django.core.cache import cache
            cache.delete('wai_master_enabled_v1')

            ActivityLog.objects.create(
                user=request.user,
                category='AUTH',
                action=f"{'Armed' if new_state else 'Disarmed'} Wolvatarr Active Intercept master shield from Settings",
            )
            if new_state:
                messages.success(request, "Wolvatarr Active Intercept is now ARMED (full server + client shield ON).")
            else:
                messages.warning(request, "Wolvatarr Active Intercept is now DISARMED (entire shield turned OFF).")
            return redirect(f"{request.path}?tab=account")

        # Hard RBAC Gate: Only Owners or users explicitly granted Settings access may update general business config
        # (Paystack API keys & Payout Settlement Accounts remain strictly Workspace Owner-only below)
        if not can_view_settings(request.user):
            messages.error(request, "Access restricted: You do not have permission to modify portal settings.")
            return redirect('dashboard')

        posted_inst_email = (request.POST.get('institution_email') or '').strip()
        if posted_inst_email and not _extract_valid_email(posted_inst_email):
            messages.error(request, "Please enter a valid Business Email Address (e.g. billing@yourbusiness.com).")
            return redirect('settings_view')

        config.institution_name = _sanitize_header_text(request.POST.get('institution_name'), fallback='NanaBill')
        config.institution_email = _extract_valid_email(posted_inst_email)
        config.institution_address = (request.POST.get('institution_address') or '').strip()
        config.tax_id_number = re.sub(r'[^A-Za-z0-9\-/]+', '', (request.POST.get('tax_id_number') or '').strip()).upper()[:50]

        posted_tax_scheme = (request.POST.get('default_tax_scheme') or 'EXEMPT').strip().upper()
        config.default_tax_scheme = posted_tax_scheme if posted_tax_scheme in ('EXEMPT', 'GH_VAT_2026', 'CUSTOM') else 'EXEMPT'

        posted_tax_mode = (request.POST.get('default_tax_mode') or 'EXCLUSIVE').strip().upper()
        config.default_tax_mode = posted_tax_mode if posted_tax_mode in ('EXCLUSIVE', 'INCLUSIVE') else 'EXCLUSIVE'

        config.custom_tax_label = _sanitize_header_text(request.POST.get('custom_tax_label'), fallback='VAT / Levy')[:40]
        try:
            posted_tax_rate = Decimal(str(request.POST.get('custom_tax_rate') or '0').strip())
            if posted_tax_rate < Decimal('0.00') or posted_tax_rate > Decimal('50.00'):
                posted_tax_rate = Decimal('0.00')
        except Exception:
            posted_tax_rate = Decimal('0.00')
        config.custom_tax_rate = posted_tax_rate

        posted_curr = (request.POST.get('base_currency') or 'GHS').strip().upper()
        config.base_currency = posted_curr if posted_curr in ('GHS', 'USD', 'EUR', 'GBP') else 'GHS'

        config.default_payment_instructions = (request.POST.get('default_payment_instructions') or '').strip()
        config.auto_generate_ledger = 'auto_ledger' in request.POST
        config.enable_inventory = 'enable_inventory' in request.POST
        config.allow_negative_stock = 'allow_negative_stock' in request.POST
        config.auto_send_email_invoices = 'auto_invoice' in request.POST
        config.auto_send_email_receipts = 'auto_receipt' in request.POST
        config.auto_send_payment_reminders = 'auto_reminders' in request.POST

        # Pure BYO WhatsApp automation toggles & white-label template names (credentials guarded by Owner + 2FA below)
        config.whatsapp_sender_mode = 'CUSTOM'
        config.auto_send_whatsapp_invoices = 'auto_wa_invoice' in request.POST
        config.auto_send_whatsapp_receipts = 'auto_wa_receipt' in request.POST
        config.auto_send_whatsapp_reminders = 'auto_wa_reminders' in request.POST

        if 'whatsapp_template_invoice' in request.POST:
            config.whatsapp_template_invoice = sanitize_meta_template_name(
                request.POST.get('whatsapp_template_invoice'), 'invoice_issued'
            )
        if 'whatsapp_template_partial' in request.POST:
            config.whatsapp_template_partial = sanitize_meta_template_name(
                request.POST.get('whatsapp_template_partial'), 'installment_update'
            )
        if 'whatsapp_template_receipt' in request.POST:
            config.whatsapp_template_receipt = sanitize_meta_template_name(
                request.POST.get('whatsapp_template_receipt'), 'official_receipt'
            )
        if 'whatsapp_template_reminder' in request.POST:
            config.whatsapp_template_reminder = sanitize_meta_template_name(
                request.POST.get('whatsapp_template_reminder'), 'payment_reminder'
            )
        if 'whatsapp_template_language' in request.POST:
            raw_lang = re.sub(r'[^A-Za-z0-9_-]+', '', (request.POST.get('whatsapp_template_language') or '').strip())
            config.whatsapp_template_language = (raw_lang or 'en_US')[:20]

        try:
            posted_interval = int(request.POST.get('reminder_interval_days', 3))
        except (TypeError, ValueError):
            posted_interval = 3
        config.reminder_interval_days = posted_interval if posted_interval in (3, 5, 7, 14) else 3

        try:
            posted_pause_after = int(request.POST.get('reminder_pause_after', 8))
        except (TypeError, ValueError):
            posted_pause_after = 8
        config.reminder_pause_after = posted_pause_after if posted_pause_after in (0, 3, 5, 8, 10, 12, 15) else 8
        config.reminder_pause_days = 2

        config.enable_online_payments = 'enable_online_payments' in request.POST
        config.allow_partial_online_payments = True
        config.convert_foreign_to_ghs = 'convert_foreign_to_ghs' in request.POST
        config.pass_gateway_fee_to_client = 'pass_gateway_fee_to_client' in request.POST
        # --- OWNER-ONLY PASSWORD + 2FA STEP-UP LOCK FOR BYO PAYSTACK API KEYS ---
        byo_paystack_alert = None
        want_clear_keys = request.POST.get('clear_paystack_keys') == 'on'
        posted_pk = (request.POST.get('paystack_public_key') or '').strip()
        posted_sk = (request.POST.get('paystack_secret_key') or '').strip()

        saved_pk, saved_sk = get_active_paystack_keys(config)
        has_existing_keys = bool(saved_pk or saved_sk)
        is_disconnect_keys = bool(want_clear_keys and has_existing_keys)
        is_update_keys = bool(
            not want_clear_keys
            and (
                (posted_pk and posted_pk != saved_pk)
                or bool(posted_sk)
            )
        )
        paystack_key_change_requested = is_disconnect_keys or is_update_keys

        if paystack_key_change_requested:
            from django.core.cache import cache
            from .middleware import get_wai_client_ip, hash_wai_identifier, record_wai_strike
            from .paystack_vault import (
                encrypt_paystack_secret,
                mask_paystack_secret,
                validate_paystack_key_pair,
            )

            raw_ip = get_wai_client_ip(request)
            ip_hash = hash_wai_identifier(raw_ip, 'ip')
            is_local_dev = bool(getattr(settings, 'DEBUG', False) and raw_ip in ('127.0.0.1', '::1', 'localhost'))

            # Layer 1: Hard Workspace Owner-Only Gate
            if not is_workspace_owner(request.user):
                if not is_local_dev:
                    record_wai_strike(ip_hash, reason='non_owner_paystack_tamper', path=request.path, escalate_ban=True)
                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='AUTH',
                    action="BLOCKED unauthorized Paystack API key edit attempt by staff login",
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                messages.error(
                    request,
                    "Owner-Only Security Lock: Only the Workspace Owner or Administrator can connect, rotate, or disconnect Paystack API keys."
                )
                return redirect(f"{request.path}?tab=online-payments")

            # Layer 2: Step-Up Brute-Force Rate Limit (5 failures / 15 min -> Wolvatarr Strike)
            stepup_fail_key = f"wai_payout_stepup_fail_{ip_hash}_{request.user.id}"
            fail_count = int(cache.get(stepup_fail_key) or 0)
            if fail_count >= 5:
                messages.error(
                    request,
                    "Gateway security verification is temporarily locked for 15 minutes after repeated failed attempts."
                )
                return redirect(f"{request.path}?tab=online-payments")

            # Layer 3: Fresh Owner Password + Live 2FA OTP Verification
            stepup_password = request.POST.get('payout_stepup_password') or ''
            stepup_otp = re.sub(r'[\s-]+', '', (request.POST.get('payout_stepup_otp') or '').strip())
            confirmed_otp_devices = _get_user_confirmed_otp_devices(request.user)
            require_2fa_strict = bool(getattr(settings, 'NANABILL_REQUIRE_2FA_FOR_PAYOUTS', False))

            if require_2fa_strict and not confirmed_otp_devices:
                messages.error(
                    request,
                    "2FA Required: Enroll a 2FA authenticator app on your owner account before modifying Paystack API keys."
                )
                return redirect(f"{request.path}?tab=online-payments")

            password_ok = bool(stepup_password) and request.user.check_password(stepup_password)
            otp_ok = True
            if confirmed_otp_devices:
                otp_ok = bool(stepup_otp) and any(dev.verify_token(stepup_otp) for dev in confirmed_otp_devices)

            if not password_ok or not otp_ok:
                new_fails = fail_count + 1
                cache.set(stepup_fail_key, new_fails, timeout=900)
                reason_tag = "invalid_password" if not password_ok else "invalid_2fa_code"
                if not is_local_dev and new_fails >= 3:
                    record_wai_strike(
                        ip_hash,
                        reason=f"paystack_stepup_{reason_tag}",
                        path=request.path,
                        escalate_ban=(new_fails >= 5),
                    )
                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='AUTH',
                    action=f"Failed Owner Paystack Step-Up Verification ({reason_tag}, attempt {new_fails}/5)",
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                err_msg = (
                    "Incorrect owner password. Paystack API keys were NOT modified."
                    if not password_ok
                    else "Invalid or expired 6-digit 2FA code. Paystack API keys were NOT modified."
                )
                messages.error(request, err_msg)
                return redirect(f"{request.path}?tab=online-payments")

            cache.delete(stepup_fail_key)

            if is_disconnect_keys:
                config.paystack_public_key = None
                config.paystack_secret_key = None
                config.paystack_secret_key_encrypted = None
                config.paystack_secret_key_last4 = ''
                config.paystack_subaccount_code = None
                config.enable_online_payments = False
                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='FINANCE',
                    action="Authorized & disconnected BYO Paystack API keys",
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                byo_paystack_alert = {
                    'action_label': 'Paystack Keys Disconnected',
                    'raw_ip': raw_ip,
                    'detail_line': 'BYO Paystack keys removed and online checkout turned OFF.',
                }
            else:
                final_pk = posted_pk or saved_pk
                final_sk = posted_sk or saved_sk
                valid_ok, mode_tag, val_err = validate_paystack_key_pair(final_pk, final_sk)
                if not valid_ok:
                    messages.error(request, val_err)
                    return redirect(f"{request.path}?tab=online-payments")

                live_ok, live_err = _test_paystack_secret_key_live(final_sk)
                if not live_ok:
                    messages.error(request, f"Could not verify your Paystack keys: {live_err}")
                    return redirect(f"{request.path}?tab=online-payments")

                try:
                    encrypted_sk = encrypt_paystack_secret(final_sk)
                except RuntimeError as enc_err:
                    messages.error(request, str(enc_err))
                    return redirect(f"{request.path}?tab=online-payments")

                action_lbl = f"Paystack {mode_tag} Keys Rotated" if has_existing_keys else f"Paystack {mode_tag} Keys Connected"
                masked_sk = mask_paystack_secret(final_sk)

                config.paystack_public_key = final_pk
                config.paystack_secret_key = None  # Never store plaintext
                config.paystack_secret_key_encrypted = encrypted_sk
                config.paystack_secret_key_last4 = masked_sk
                config.paystack_subaccount_code = None  # Retire legacy split subaccount
                if not has_existing_keys:
                    config.enable_online_payments = True

                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='FINANCE',
                    action=f"Authorized {action_lbl} ({masked_sk})"[:255],
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                byo_paystack_alert = {
                    'action_label': action_lbl,
                    'raw_ip': raw_ip,
                    'detail_line': f"Mode: {mode_tag} • Secret Key: {masked_sk} (Encrypted at rest, 0% NanaBill fee)",
                }

        # Hard Guard: Online Payment Links cannot stay ON unless valid BYO Paystack keys are connected
        tried_enable_online = 'enable_online_payments' in request.POST
        if not config.has_byo_paystack_keys:
            config.enable_online_payments = False
            if tried_enable_online and not is_disconnect_keys:
                messages.warning(
                    request,
                    "Mandatory Setup Required: Connect and save your Paystack Public & Secret Keys first before enabling Online Payment Links."
                )

        # --- OWNER-ONLY PASSWORD + 2FA STEP-UP LOCK FOR BYO META WHATSAPP CLOUD API ---
        byo_whatsapp_alert = None
        want_clear_wa = request.POST.get('clear_whatsapp_keys') == 'on'
        want_rotate_wa_webhook = request.POST.get('rotate_whatsapp_webhook') == 'on'
        posted_wa_pid = re.sub(r'[^0-9]+', '', (request.POST.get('whatsapp_phone_number_id') or '').strip())
        posted_wa_waba = re.sub(r'[^0-9]+', '', (request.POST.get('whatsapp_business_account_id') or '').strip())
        posted_wa_display = _sanitize_header_text(request.POST.get('whatsapp_display_number'))[:30]
        posted_wa_tok = (request.POST.get('whatsapp_access_token') or '').strip()
        posted_wa_secret = (request.POST.get('whatsapp_app_secret') or '').strip()

        old_wa_pid = (config.whatsapp_phone_number_id or '').strip()
        old_wa_waba = (config.whatsapp_business_account_id or '').strip()
        old_wa_display = (config.whatsapp_display_number or '').strip()
        has_existing_wa = config.has_byo_whatsapp_keys

        is_disconnect_wa = bool(want_clear_wa and (has_existing_wa or old_wa_pid or config.has_whatsapp_app_secret))
        is_update_wa = bool(
            not want_clear_wa
            and (
                (posted_wa_pid and posted_wa_pid != old_wa_pid)
                or (posted_wa_waba and posted_wa_waba != old_wa_waba)
                or (posted_wa_display and posted_wa_display != old_wa_display)
                or bool(posted_wa_tok)
                or bool(posted_wa_secret)
                or want_rotate_wa_webhook
            )
        )
        wa_key_change_requested = is_disconnect_wa or is_update_wa

        if wa_key_change_requested:
            import secrets
            from django.core.cache import cache
            from .middleware import get_wai_client_ip, hash_wai_identifier, record_wai_strike

            raw_ip = get_wai_client_ip(request)
            ip_hash = hash_wai_identifier(raw_ip, 'ip')
            is_local_dev = bool(getattr(settings, 'DEBUG', False) and raw_ip in ('127.0.0.1', '::1', 'localhost'))

            if not is_workspace_owner(request.user):
                if not is_local_dev:
                    record_wai_strike(ip_hash, reason='non_owner_whatsapp_tamper', path=request.path, escalate_ban=True)
                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='AUTH',
                    action="BLOCKED unauthorized Meta WhatsApp API key edit attempt by staff login",
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                messages.error(
                    request,
                    "Owner-Only Security Lock: Only the Workspace Owner or Administrator can connect, rotate, or disconnect Meta WhatsApp Cloud API credentials."
                )
                return redirect(f"{request.path}?tab=whatsapp")

            # Reuse already-verified step-up if Paystack keys were authorized in the same request; otherwise verify now
            if not paystack_key_change_requested:
                stepup_fail_key = f"wai_payout_stepup_fail_{ip_hash}_{request.user.id}"
                fail_count = int(cache.get(stepup_fail_key) or 0)
                if fail_count >= 5:
                    messages.error(
                        request,
                        "Gateway security verification is temporarily locked for 15 minutes after repeated failed attempts."
                    )
                    return redirect(f"{request.path}?tab=whatsapp")

                stepup_password = request.POST.get('payout_stepup_password') or ''
                stepup_otp = re.sub(r'[\s-]+', '', (request.POST.get('payout_stepup_otp') or '').strip())
                confirmed_otp_devices = _get_user_confirmed_otp_devices(request.user)
                require_2fa_strict = bool(getattr(settings, 'NANABILL_REQUIRE_2FA_FOR_PAYOUTS', False))

                if require_2fa_strict and not confirmed_otp_devices:
                    messages.error(
                        request,
                        "2FA Required: Enroll a 2FA authenticator app on your owner account before modifying Meta WhatsApp API keys."
                    )
                    return redirect(f"{request.path}?tab=whatsapp")

                password_ok = bool(stepup_password) and request.user.check_password(stepup_password)
                otp_ok = True
                if confirmed_otp_devices:
                    otp_ok = bool(stepup_otp) and any(dev.verify_token(stepup_otp) for dev in confirmed_otp_devices)

                if not password_ok or not otp_ok:
                    new_fails = fail_count + 1
                    cache.set(stepup_fail_key, new_fails, timeout=900)
                    reason_tag = "invalid_password" if not password_ok else "invalid_2fa_code"
                    if not is_local_dev and new_fails >= 3:
                        record_wai_strike(
                            ip_hash,
                            reason=f"whatsapp_stepup_{reason_tag}",
                            path=request.path,
                            escalate_ban=(new_fails >= 5),
                        )
                    ActivityLog.objects.create(
                        workspace=workspace,
                        user=request.user,
                        category='AUTH',
                        action=f"Failed Owner WhatsApp API Step-Up Verification ({reason_tag}, attempt {new_fails}/5)",
                        ip_address=raw_ip if raw_ip != 'unknown' else None,
                        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                    )
                    err_msg = (
                        "Incorrect owner password. Meta WhatsApp API credentials were NOT modified."
                        if not password_ok
                        else "Invalid or expired 6-digit 2FA code. Meta WhatsApp API credentials were NOT modified."
                    )
                    messages.error(request, err_msg)
                    return redirect(f"{request.path}?tab=whatsapp")

                cache.delete(stepup_fail_key)

            if is_disconnect_wa:
                config.whatsapp_phone_number_id = None
                config.whatsapp_business_account_id = None
                config.whatsapp_display_number = None
                config.whatsapp_access_token_encrypted = None
                config.whatsapp_token_last4 = ''
                config.whatsapp_app_secret_encrypted = None
                config.whatsapp_app_secret_last4 = ''
                config.auto_send_whatsapp_invoices = False
                config.auto_send_whatsapp_receipts = False
                config.auto_send_whatsapp_reminders = False
                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='FINANCE',
                    action="Authorized & disconnected BYO Meta WhatsApp Cloud API credentials",
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                byo_whatsapp_alert = {
                    'action_label': 'WhatsApp Cloud API Disconnected',
                    'raw_ip': raw_ip,
                    'detail_line': 'BYO Meta WhatsApp credentials removed and automated WhatsApp toggles turned OFF.',
                }
            else:
                final_pid = posted_wa_pid or old_wa_pid
                final_waba = posted_wa_waba or old_wa_waba
                final_tok = posted_wa_tok or decrypt_whatsapp_token(config.whatsapp_access_token_encrypted)

                if posted_wa_tok or (posted_wa_pid and posted_wa_pid != old_wa_pid):
                    if not final_pid or not final_tok:
                        messages.error(
                            request,
                            "Provide both your Meta Phone Number ID and Permanent System User Access Token to connect WhatsApp Cloud API."
                        )
                        return redirect(f"{request.path}?tab=whatsapp")
                    live_ok, live_data = test_whatsapp_credentials_and_templates(final_pid, final_tok, waba_id=final_waba)
                    if not live_ok:
                        messages.error(request, live_data.get('message') or "Could not verify Meta WhatsApp credentials.")
                        return redirect(f"{request.path}?tab=whatsapp")
                    if not posted_wa_display and live_data.get('display_phone_number'):
                        posted_wa_display = live_data['display_phone_number'][:30]
                    if not posted_wa_waba and live_data.get('discovered_waba_id'):
                        posted_wa_waba = live_data['discovered_waba_id']

                if posted_wa_pid:
                    config.whatsapp_phone_number_id = posted_wa_pid
                if posted_wa_waba:
                    config.whatsapp_business_account_id = posted_wa_waba
                if posted_wa_display:
                    config.whatsapp_display_number = posted_wa_display

                # Automatically subscribe WABA webhook on save when WABA ID & Token are ready
                effective_saved_waba = posted_wa_waba or old_wa_waba
                if effective_saved_waba and final_tok:
                    live_site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
                    wa_cb_url = (
                        f"{live_site_url}/webhooks/whatsapp/{config.whatsapp_webhook_token}/"
                        if (live_site_url and config.whatsapp_webhook_token)
                        else ""
                    )
                    subscribe_waba_webhook(
                        effective_saved_waba,
                        final_tok,
                        callback_url=wa_cb_url,
                        verify_token=config.whatsapp_verify_token or '',
                    )

                if posted_wa_tok:
                    try:
                        config.whatsapp_access_token_encrypted = encrypt_whatsapp_token(posted_wa_tok)
                        config.whatsapp_token_last4 = mask_whatsapp_credential(posted_wa_tok, prefix_len=4)
                    except RuntimeError as enc_err:
                        messages.error(request, str(enc_err))
                        return redirect(f"{request.path}?tab=whatsapp")

                if posted_wa_secret:
                    if len(posted_wa_secret) < 16:
                        messages.error(request, "Meta App Secret looks too short. Copy the full App Secret from Meta App Settings -> Basic.")
                        return redirect(f"{request.path}?tab=whatsapp")
                    try:
                        config.whatsapp_app_secret_encrypted = encrypt_whatsapp_app_secret(posted_wa_secret)
                        config.whatsapp_app_secret_last4 = mask_whatsapp_credential(posted_wa_secret, prefix_len=4)
                    except RuntimeError as enc_err:
                        messages.error(request, str(enc_err))
                        return redirect(f"{request.path}?tab=whatsapp")

                if want_rotate_wa_webhook:
                    config.whatsapp_webhook_token = secrets.token_urlsafe(24)
                    config.whatsapp_verify_token = f"wa_verify_{secrets.token_urlsafe(18)}"

                action_lbl = "WhatsApp Cloud API Updated" if has_existing_wa else "WhatsApp Cloud API Connected"
                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='FINANCE',
                    action=f"Authorized {action_lbl} (Phone ID: {config.whatsapp_phone_number_id or 'N/A'})"[:255],
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                byo_whatsapp_alert = {
                    'action_label': action_lbl,
                    'raw_ip': raw_ip,
                    'detail_line': (
                        f"Phone ID: {config.whatsapp_phone_number_id or 'N/A'} • "
                        f"Display: {config.whatsapp_display_number or 'Verified'} • "
                        f"Token: {config.whatsapp_token_last4 or 'Encrypted'}"
                    ),
                }

        # Hard Guard 2: Automated WhatsApp toggles cannot stay ON unless valid BYO Meta WhatsApp credentials are connected
        tried_enable_wa = any(k in request.POST for k in ('auto_wa_invoice', 'auto_wa_receipt', 'auto_wa_reminders'))
        if not config.has_byo_whatsapp_keys:
            config.auto_send_whatsapp_invoices = False
            config.auto_send_whatsapp_receipts = False
            config.auto_send_whatsapp_reminders = False
            if tried_enable_wa and not is_disconnect_wa:
                messages.warning(
                    request,
                    "Meta WhatsApp API Required: Connect and save your Meta Phone Number ID and Permanent Access Token before turning on automated WhatsApp delivery."
                )

        config.usd_to_ghs_rate = _parse_positive_rate(
            request.POST.get('usd_to_ghs_rate'),
            config.usd_to_ghs_rate or Decimal('15.5000')
        )
        config.eur_to_ghs_rate = _parse_positive_rate(
            request.POST.get('eur_to_ghs_rate'),
            config.eur_to_ghs_rate or Decimal('16.8000')
        )
        config.gbp_to_ghs_rate = _parse_positive_rate(
            request.POST.get('gbp_to_ghs_rate'),
            config.gbp_to_ghs_rate or Decimal('19.8000')
        )

        if request.POST.get('reset_colors') == 'on':
            config.primary_color = '#002147'
            config.secondary_color = '#D4AF37'
        else:
            config.primary_color = _normalize_hex(request.POST.get('primary_color'), config.primary_color or '#002147')
            config.secondary_color = _normalize_hex(request.POST.get('secondary_color'), config.secondary_color or '#D4AF37')
        from django.core.files.base import ContentFile

        if request.POST.get('remove_logo') == 'on':
            config.logo = None
            config.original_logo = None
        elif request.POST.get('restore_original_logo') == '1' and config.original_logo:
            try:
                with config.original_logo.open('rb') as orig_f:
                    orig_bytes = orig_f.read()
                orig_name = os.path.basename(config.original_logo.name)
                config.logo.save(f"restored_{orig_name}", ContentFile(orig_bytes), save=False)
            except Exception as e:
                print(f"--- RESTORE ORIGINAL LOGO NOTE: {e} ---")
        else:
            if 'original_logo' in request.FILES:
                config.original_logo = request.FILES['original_logo']
            if 'logo' in request.FILES:
                uploaded_logo = request.FILES['logo']
                logo_was_edited = request.POST.get('logo_was_edited') == '1'
                if logo_was_edited and not config.original_logo and 'original_logo' not in request.FILES and config.logo:
                    try:
                        with config.logo.open('rb') as existing_f:
                            existing_bytes = existing_f.read()
                        existing_name = os.path.basename(config.logo.name)
                        config.original_logo.save(f"orig_{existing_name}", ContentFile(existing_bytes), save=False)
                    except Exception as e:
                        print(f"--- BACKUP ORIGINAL LOGO NOTE: {e} ---")
                elif not logo_was_edited and 'original_logo' not in request.FILES:
                    uploaded_logo.seek(0)
                    raw_bytes = uploaded_logo.read()
                    uploaded_logo.seek(0)
                    config.original_logo.save(f"orig_{os.path.basename(uploaded_logo.name)}", ContentFile(raw_bytes), save=False)
                config.logo = uploaded_logo

        # --- OWNER-ONLY PASSWORD + 2FA STEP-UP LOCK FOR OFFICIAL STAMP SIGNATURE ---
        signature_alert = None
        want_remove_sig = request.POST.get('remove_signature') == 'on'
        has_new_sig_file = 'signature' in request.FILES

        old_sig_scale = Decimal(str(getattr(config, 'signature_scale', Decimal('1.00')) or '1.00')).quantize(Decimal('0.01'))
        old_sig_x = int(getattr(config, 'signature_offset_x', 0) or 0)
        old_sig_y = int(getattr(config, 'signature_offset_y', 0) or 0)

        try:
            posted_sig_scale = Decimal(str(request.POST.get('signature_scale', old_sig_scale)).strip()).quantize(Decimal('0.01'))
        except Exception:
            posted_sig_scale = old_sig_scale
        posted_sig_scale = max(Decimal('0.50'), min(Decimal('3.50'), posted_sig_scale))

        try:
            posted_sig_x = int(float(request.POST.get('signature_offset_x', old_sig_x)))
        except (TypeError, ValueError):
            posted_sig_x = old_sig_x
        posted_sig_x = max(-250, min(250, posted_sig_x))

        try:
            posted_sig_y = int(float(request.POST.get('signature_offset_y', old_sig_y)))
        except (TypeError, ValueError):
            posted_sig_y = old_sig_y
        posted_sig_y = max(-180, min(180, posted_sig_y))

        sig_layout_changed = bool(
            config.signature
            and (posted_sig_scale != old_sig_scale or posted_sig_x != old_sig_x or posted_sig_y != old_sig_y)
        )
        sig_change_requested = bool(
            (want_remove_sig and config.signature)
            or has_new_sig_file
            or sig_layout_changed
        )

        if sig_change_requested:
            from django.core.cache import cache
            from PIL import Image
            from .middleware import get_wai_client_ip, hash_wai_identifier, record_wai_strike

            raw_ip = get_wai_client_ip(request)
            ip_hash = hash_wai_identifier(raw_ip, 'ip')
            is_local_dev = bool(getattr(settings, 'DEBUG', False) and raw_ip in ('127.0.0.1', '::1', 'localhost'))

            # Layer 1: Hard Workspace Owner-Only Gate
            if not is_workspace_owner(request.user):
                if not is_local_dev:
                    record_wai_strike(ip_hash, reason='non_owner_signature_tamper', path=request.path, escalate_ban=True)
                ActivityLog.objects.create(
                    workspace=workspace,
                    user=request.user,
                    category='AUTH',
                    action="BLOCKED unauthorized official signature edit attempt by staff login",
                    ip_address=raw_ip if raw_ip != 'unknown' else None,
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )
                messages.error(
                    request,
                    "Owner-Only Security Lock: Only the Workspace Owner can upload, edit, reposition, or remove the official stamp signature."
                )
                return redirect(f"{request.path}?tab=general")

            # Layer 2 & 3: Owner Password + 6-Digit 2FA Step-Up (reuses verification if already passed this request)
            if not paystack_key_change_requested and not wa_key_change_requested:
                stepup_fail_key = f"wai_payout_stepup_fail_{ip_hash}_{request.user.id}"
                fail_count = int(cache.get(stepup_fail_key) or 0)
                if fail_count >= 5:
                    messages.error(
                        request,
                        "Owner security verification is temporarily locked for 15 minutes after repeated failed attempts."
                    )
                    return redirect(f"{request.path}?tab=general")

                stepup_password = (
                    request.POST.get('sig_stepup_password')
                    or request.POST.get('payout_stepup_password')
                    or ''
                )
                stepup_otp = re.sub(
                    r'[\s-]+',
                    '',
                    (request.POST.get('sig_stepup_otp') or request.POST.get('payout_stepup_otp') or '').strip(),
                )
                confirmed_otp_devices = _get_user_confirmed_otp_devices(request.user)
                require_2fa_strict = bool(getattr(settings, 'NANABILL_REQUIRE_2FA_FOR_PAYOUTS', False))

                if require_2fa_strict and not confirmed_otp_devices:
                    messages.error(
                        request,
                        "2FA Required: Enroll a 2FA authenticator app on your owner account before modifying the official stamp signature."
                    )
                    return redirect(f"{request.path}?tab=general")

                password_ok = bool(stepup_password) and request.user.check_password(stepup_password)
                otp_ok = True
                if confirmed_otp_devices:
                    otp_ok = bool(stepup_otp) and any(dev.verify_token(stepup_otp) for dev in confirmed_otp_devices)

                if not password_ok or not otp_ok:
                    new_fails = fail_count + 1
                    cache.set(stepup_fail_key, new_fails, timeout=900)
                    reason_tag = "invalid_password" if not password_ok else "invalid_2fa_code"
                    if not is_local_dev and new_fails >= 3:
                        record_wai_strike(
                            ip_hash,
                            reason=f"signature_stepup_{reason_tag}",
                            path=request.path,
                            escalate_ban=(new_fails >= 5),
                        )
                    ActivityLog.objects.create(
                        workspace=workspace,
                        user=request.user,
                        category='AUTH',
                        action=f"Failed Owner Signature Step-Up Verification ({reason_tag}, attempt {new_fails}/5)",
                        ip_address=raw_ip if raw_ip != 'unknown' else None,
                        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                    )
                    err_msg = (
                        "Incorrect owner password. Official stamp signature was NOT modified."
                        if not password_ok
                        else "Invalid or expired 6-digit 2FA code. Official stamp signature was NOT modified."
                    )
                    messages.error(request, err_msg)
                    return redirect(f"{request.path}?tab=general")

                cache.delete(stepup_fail_key)

            if want_remove_sig:
                config.signature = None
                config.signature_scale = Decimal('1.00')
                config.signature_offset_x = 0
                config.signature_offset_y = 0
                sig_action_lbl = "Official Stamp Signature Removed"
                sig_detail_line = "The authorized ink signature was removed from all future PDFs."
            else:
                if has_new_sig_file:
                    uploaded_sig = request.FILES['signature']
                    if getattr(uploaded_sig, 'size', 0) > 5 * 1024 * 1024:
                        messages.error(request, "Signature image exceeds the 5 MB safety limit.")
                        return redirect(f"{request.path}?tab=general")
                    raw_sig_bytes = uploaded_sig.read()
                    try:
                        with Image.open(BytesIO(raw_sig_bytes)) as check_img:
                            check_img.verify()
                        with Image.open(BytesIO(raw_sig_bytes)) as clean_img:
                            rgba_sig = clean_img.convert("RGBA")
                            rgba_sig.thumbnail((1400, 700), Image.Resampling.LANCZOS)
                            bbox = rgba_sig.getbbox()
                            if bbox:
                                rgba_sig = rgba_sig.crop(bbox)
                            out_sig_buf = BytesIO()
                            rgba_sig.save(out_sig_buf, format="PNG", optimize=True)
                            config.signature.save(
                                f"sig_w{workspace.pk}_{int(timezone.now().timestamp())}.png",
                                ContentFile(out_sig_buf.getvalue()),
                                save=False,
                            )
                    except Exception:
                        messages.error(request, "Invalid signature image file. Please save a clean PNG signature.")
                        return redirect(f"{request.path}?tab=general")
                    sig_action_lbl = "Official Stamp Signature Updated"
                    sig_detail_line = f"New ink signature locked (Zoom {int(posted_sig_scale * 100)}%, X {posted_sig_x}px, Y {posted_sig_y}px)."
                else:
                    sig_action_lbl = "Official Stamp Signature Placement Updated"
                    sig_detail_line = f"Signature placement updated (Zoom {int(posted_sig_scale * 100)}%, X {posted_sig_x}px, Y {posted_sig_y}px)."

                config.signature_scale = posted_sig_scale
                config.signature_offset_x = posted_sig_x
                config.signature_offset_y = posted_sig_y

            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                category='FINANCE',
                action=f"Authorized {sig_action_lbl} ({sig_detail_line})"[:255],
                ip_address=raw_ip if raw_ip != 'unknown' else None,
                browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
            )
            signature_alert = {
                'action_label': sig_action_lbl,
                'raw_ip': raw_ip,
                'detail_line': sig_detail_line,
            }

        config.save()
        ActivityLog.objects.create(workspace=workspace, user=request.user, action="Updated System Settings")
        if signature_alert:
            _send_byo_paystack_security_notice(
                config=config,
                actor=request.user,
                **signature_alert,
            )
            messages.success(
                request,
                f"{signature_alert['action_label']}! Every Invoice & Receipt PDF will now stamp with this exact signature placement."
            )
        if byo_paystack_alert:
            _send_byo_paystack_security_notice(
                config=config,
                actor=request.user,
                **byo_paystack_alert,
            )
            messages.success(
                request,
                f"{byo_paystack_alert['action_label']}! Your Paystack Secret Key is encrypted at rest and a security notice has been emailed."
            )
        if byo_whatsapp_alert:
            _send_byo_whatsapp_security_notice(
                config=config,
                actor=request.user,
                **byo_whatsapp_alert,
            )
            messages.success(
                request,
                f"{byo_whatsapp_alert['action_label']}! Your Meta API credentials are encrypted at rest and a security notice has been emailed."
            )
        if byo_whatsapp_alert and not byo_paystack_alert:
            return redirect(f"{request.path}?tab=whatsapp")
        if byo_paystack_alert:
            return redirect(f"{request.path}?tab=online-payments")

        messages.success(request, "Settings updated successfully.")
        return redirect('settings_view')

    allowed_tabs = {'general', 'financial', 'online-payments', 'whatsapp', 'account'}
    requested_tab = (request.GET.get('tab') or '').strip().lower()
    requested_focus = (request.GET.get('focus') or '').strip().lower()

    focus_target = requested_focus if requested_focus in {'auto_invoice'} else ''
    if focus_target == 'auto_invoice':
        active_tab = 'financial'
    elif requested_tab in allowed_tabs:
        active_tab = requested_tab
    else:
        active_tab = ''

    _sync_live_ghs_fx_rates(config)

    # Ensure every Business Vault has its own cryptographically opaque Paystack & WhatsApp webhook tokens
    vault_token_updates = {}
    if not (config.paystack_webhook_token or '').strip():
        from .paystack_vault import generate_vault_webhook_token
        config.paystack_webhook_token = generate_vault_webhook_token()
        vault_token_updates['paystack_webhook_token'] = config.paystack_webhook_token
    if not (config.whatsapp_webhook_token or '').strip():
        import secrets
        config.whatsapp_webhook_token = secrets.token_urlsafe(24)
        vault_token_updates['whatsapp_webhook_token'] = config.whatsapp_webhook_token
    if not (config.whatsapp_verify_token or '').strip():
        import secrets
        config.whatsapp_verify_token = f"wa_verify_{secrets.token_urlsafe(18)}"
        vault_token_updates['whatsapp_verify_token'] = config.whatsapp_verify_token
    if vault_token_updates:
        SystemConfiguration.objects.filter(pk=config.pk).update(**vault_token_updates)

    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    wh_path = f"/webhooks/paystack/{config.paystack_webhook_token}/"
    paystack_webhook_url = f"{site_url}{wh_path}" if site_url else request.build_absolute_uri(wh_path)
    wa_wh_path = f"/webhooks/whatsapp/{config.whatsapp_webhook_token}/"
    whatsapp_webhook_url = f"{site_url}{wa_wh_path}" if site_url else request.build_absolute_uri(wa_wh_path)

    wai_env_enabled = bool(getattr(settings, 'WOLVATARR_ACTIVE_INTERCEPT_ENABLED', True))
    wai_effective_active = bool(wai_env_enabled and getattr(config, 'enable_active_intercept', True))

    user_has_2fa = bool(_get_user_confirmed_otp_devices(request.user))
    owner_has_2fa = bool(is_workspace_owner(request.user) and user_has_2fa)
    payout_2fa_required = bool(getattr(settings, 'NANABILL_REQUIRE_2FA_FOR_PAYOUTS', False))

    two_factor_setup_url = ""
    try:
        from django.urls import reverse
        two_factor_setup_url = reverse('two_factor:profile') if user_has_2fa else reverse('two_factor:setup')
    except Exception:
        two_factor_setup_url = ""

    return render(request, 'invoices/settings.html', {
        'config': config,
        'paystack_webhook_url': paystack_webhook_url,
        'whatsapp_webhook_url': whatsapp_webhook_url,
        'whatsapp_verify_token': config.whatsapp_verify_token,
        'whatsapp_feature_live': is_whatsapp_live(config),
        'whatsapp_connected': config.has_byo_whatsapp_keys,
        'whatsapp_has_app_secret': config.has_whatsapp_app_secret,
        'whatsapp_token_masked': config.whatsapp_token_last4 or ('Encrypted Token Stored' if config.has_custom_whatsapp_token else ''),
        'whatsapp_app_secret_masked': config.whatsapp_app_secret_last4 or ('Encrypted Secret Stored' if config.has_whatsapp_app_secret else ''),
        'whatsapp_templates': get_vault_whatsapp_templates(config),
        'whatsapp_diag': build_whatsapp_diagnostics(config) if is_workspace_owner(request.user) else None,
        'active_tab': active_tab,
        'focus_target': focus_target,
        'wai_env_enabled': wai_env_enabled,
        'wai_effective_active': wai_effective_active,
        'paystack_connected': config.has_byo_paystack_keys,
        'paystack_mode': config.paystack_mode,
        'paystack_secret_masked': config.paystack_secret_key_last4 or ('Encrypted Key Stored' if config.has_byo_paystack_keys else ''),
        'user_has_2fa': user_has_2fa,
        'owner_has_2fa': owner_has_2fa,
        'payout_2fa_required': payout_2fa_required,
        'two_factor_setup_url': two_factor_setup_url,
    })


def _format_tx_detail_extras(tx_details):
    """Returns (rows, plain_lines) for verified online transaction metadata shown to both client & owner."""
    if not tx_details:
        return [], ""
    rows = [
        ("Transaction Reference", tx_details['reference']),
        ("Payment Channel", tx_details['instrument_display']),
        ("Payment Date & Time", tx_details['paid_at_display']),
    ]
    if tx_details.get('fx_display'):
        rows.append(("Checkout Charge (GHS)", tx_details['fx_display']))
    plain_lines = "\n".join(f"• {k}: {v}" for k, v in rows) + "\n"
    return rows, plain_lines


def _format_owner_settlement_extras(tx_details):
    """Returns (rows, plain_block) for private owner-only Paystack settlement breakdown (0% platform fee)."""
    if not tx_details:
        return [], ""
    rows = [
        ("Gross Charged (Paystack)", f"GHS {tx_details['ghs_paid']:,.2f}"),
        ("Paystack Gateway Fee", f"- GHS {tx_details['paystack_fee_ghs']:,.2f}"),
        ("Estimated Net Settlement", f"GHS {tx_details['net_settlement_ghs']:,.2f}"),
        ("Settlement Account", tx_details['settlement_destination']),
    ]
    plain_block = (
        "\nPaystack Settlement Breakdown (Owner Only):\n"
        + "\n".join(f"• {k}: {v}" for k, v in rows)
        + "\n• Settlement Timeline: Settled directly by Paystack Ghana per your payout schedule.\n"
    )
    return rows, plain_block


def dispatch_stamped_invoice_email(
    invoice,
    request=None,
    user=None,
    amount_just_paid=None,
    method_label=None,
    source_label=None,
    notify_owner=False,
    tx_details=None,
):
    """
    Renders the official stamped Invoice PDF once and emails it to the client.
    When notify_owner=True (automatic invoice creation or partial payment),
    also sends a tailored executive alert with the same PDF attached to the
    business owner / invoice creator.
    """
    try:
        if not invoice:
            return False

        invoice.refresh_from_db()
        config = invoice.workspace or SystemConfiguration.objects.order_by('id').first()
        connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(config)
        logo_path, watermark_path = get_brand_assets(config)
        stamp_signature_path = get_invoice_stamp_asset(invoice, config)
        invoice_status_label = get_invoice_status_label(invoice)

        symbols = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}
        curr_code = invoice.currency or 'GHS'
        curr_symbol = symbols.get(curr_code, 'GHS')

        dual = _get_invoice_dual_currency_metrics(invoice, config)
        payment_url = build_invoice_payment_url(request, invoice, config)
        payment_timeline = get_invoice_payment_timeline(invoice)
        payment_methods_display = get_invoice_payment_methods_display(invoice)
        accepted_methods_display = get_accepted_payment_methods_display(invoice, config, payment_url)

        template = get_template('invoices/pdf_template.html')
        html = template.render({
            'invoice': invoice,
            'logo_path': logo_path,
            'watermark_path': watermark_path,
            'stamp_signature_path': stamp_signature_path,
            'invoice_status_label': invoice_status_label,
            'config': config,
            'generated_at': timezone.now(),
            'user': user or invoice.user,
            'currency_symbol': curr_symbol,
            'exchange_rate': Decimal('1.0'),
            'payment_instructions': invoice.payment_instructions,
            'payment_url': payment_url,
            'payment_methods_display': payment_methods_display,
            'payment_timeline': payment_timeline,
            'accepted_methods_display': accepted_methods_display,
            'tax_breakdown': invoice.tax_breakdown,
            **dual,
            **get_brand_theme(config),
        })
        pdf_output = BytesIO()
        pisa_status = pisa.CreatePDF(html, dest=pdf_output, link_callback=link_callback)
        if pisa_status.err:
            return False
        pdf_bytes = pdf_output.getvalue()

        client_name = invoice.student.full_name if (invoice.student and invoice.student.full_name) else "Client"
        due_str = invoice.due_date.strftime('%d %b, %Y') if invoice.due_date else "Upon Receipt"
        bal_due = max(Decimal('0.00'), invoice.balance_due)
        safe_pay_url = _get_email_safe_url(payment_url)
        safe_pdf_url = _get_email_safe_url(build_public_pdf_url(request, 'public_invoice_pdf', 'inv', invoice.id))
        pay_link_line = f"\nPay Online (Mobile Money / Card): {safe_pay_url}" if safe_pay_url else ""
        pdf_link_line = f"\nView Stamped PDF Online: {safe_pdf_url}" if safe_pdf_url else ""
        links_block = f"{pay_link_line}{pdf_link_line}\n" if (pay_link_line or pdf_link_line) else ""
        attach_filename = f"Invoice_{invoice.invoice_number}.pdf"
        method_text = method_label or payment_methods_display or "Recorded Payment"

        tx_rows, tx_plain_lines = _format_tx_detail_extras(tx_details)
        owner_settlement_rows, owner_settlement_plain = _format_owner_settlement_extras(tx_details)

        if amount_just_paid is not None:
            client_subject = f"Payment Confirmation: Invoice #{invoice.invoice_number} from {sender_name}" if tx_details else f"Payment Update: Invoice #{invoice.invoice_number} from {sender_name}"
            client_heading = f"Installment Confirmed — Invoice #{invoice.invoice_number}" if tx_details else f"Installment Received — Invoice #{invoice.invoice_number}"
            client_badge = "Payment Confirmation" if tx_details else "Payment Update"
            client_intro = [
                f"We have received your installment payment of {curr_code} {amount_just_paid:,.2f} via {method_text} towards Invoice #{invoice.invoice_number}."
            ]
            client_rows = [
                ("Installment Received", f"{curr_code} {amount_just_paid:,.2f} ({method_text})"),
                *tx_rows,
                ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
                ("Paid to Date", f"{curr_code} {invoice.total_paid:,.2f}"),
                ("Remaining Balance", f"{curr_code} {bal_due:,.2f}"),
                ("Due Date", due_str),
                ("Status", invoice_status_label),
            ]
            client_closing = "Your updated Invoice PDF is attached. Your official stamped receipt will be issued automatically once the remaining balance is cleared in full."
            client_body = (
                f"Hello {client_name},\n\n"
                f"{client_intro[0]}\n\n"
                f"Updated Account Summary:\n"
                f"• Installment Received: {curr_code} {amount_just_paid:,.2f} ({method_text})\n"
                f"{tx_plain_lines}"
                f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
                f"• Paid to Date: {curr_code} {invoice.total_paid:,.2f}\n"
                f"• Remaining Balance: {curr_code} {bal_due:,.2f}\n"
                f"• Due Date: {due_str}\n"
                f"• Status: {invoice_status_label}\n"
                f"{links_block}\n"
                f"{client_closing}\n\n"
                f"Kind regards,\n{sender_name}"
            )
        else:
            client_subject = f"Invoice #{invoice.invoice_number} from {sender_name}"
            client_heading = f"Invoice #{invoice.invoice_number}"
            client_badge = "Official Invoice"
            client_intro = [
                f"Please find attached your official Invoice #{invoice.invoice_number} from {sender_name}."
            ]
            client_rows = [
                ("Invoice Number", f"#{invoice.invoice_number}"),
                ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
                ("Paid to Date", f"{curr_code} {invoice.total_paid:,.2f}"),
                ("Balance Due", f"{curr_code} {bal_due:,.2f}"),
                ("Accepted Methods", accepted_methods_display),
                ("Due Date", due_str),
                ("Status", invoice_status_label),
            ]
            client_closing = "Your stamped Invoice PDF is attached to this email for your records."
            client_body = (
                f"Hello {client_name},\n\n"
                f"{client_intro[0]}\n\n"
                f"Invoice Summary:\n"
                f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
                f"• Paid to Date: {curr_code} {invoice.total_paid:,.2f}\n"
                f"• Balance Due: {curr_code} {bal_due:,.2f}\n"
                f"• Accepted Methods: {accepted_methods_display}\n"
                f"• Due Date: {due_str}\n"
                f"• Status: {invoice_status_label}\n"
                f"{links_block}\n"
                f"{client_closing}\n\n"
                f"Kind regards,\n{sender_name}"
            )

        client_sent = False
        if invoice.student and invoice.student.email:
            email = _build_transactional_email(
                subject=client_subject,
                text_body=client_body,
                from_email=from_email,
                to_emails=[invoice.student.email],
                reply_to=[reply_email],
                connection=connection,
                config=config,
                sender_name=sender_name,
                heading=client_heading,
                greeting=f"Hello {client_name},",
                intro_paragraphs=client_intro,
                summary_rows=client_rows,
                cta_url=safe_pay_url,
                cta_label="Pay Invoice Online",
                secondary_url=safe_pdf_url,
                secondary_label="View Stamped Invoice PDF Online",
                closing_note=client_closing,
                doc_badge=client_badge,
                entity_ref=f"inv-{invoice.invoice_number}-client",
            )
            email.attach(attach_filename, pdf_bytes, 'application/pdf')
            email.send(fail_silently=False)
            client_sent = True

            if not invoice.mail_sent:
                invoice.mail_sent = True
                invoice.save(update_fields=['mail_sent'])

            EmailLog.objects.create(
                student=invoice.student,
                subject=client_subject,
                message=client_body,
                email_type='INVOICE',
                attachment_name=attach_filename,
                status="Sent",
            )

        owner_sent = False
        if notify_owner:
            owner_emails = _get_owner_notification_emails(invoice, config, actor=user)
            if not owner_emails:
                print(f"[OWNER INVOICE ALERT SKIPPED] No valid owner email configured for Invoice #{invoice.invoice_number}")
            else:
                source_note = source_label or "Portal"
                client_email_disp = invoice.student.email if (invoice.student and invoice.student.email) else "No client email"
                if amount_just_paid is not None:
                    owner_subject = (
                        f"Payment Confirmation: {curr_code} {amount_just_paid:,.2f} from {client_name} "
                        f"— Invoice #{invoice.invoice_number}"
                    )
                    owner_heading = (
                        f"Installment Confirmed — Invoice #{invoice.invoice_number}"
                        if tx_details
                        else f"Installment Recorded — Invoice #{invoice.invoice_number}"
                    )
                    owner_badge = "Owner Payment Confirmation" if tx_details else "Owner Billing Copy"
                    owner_intro = [
                        f"You have received an installment payment of {curr_code} {amount_just_paid:,.2f} via {method_text} from {client_name} ({source_note}) towards Invoice #{invoice.invoice_number}."
                    ]
                    owner_rows = [
                        ("Client", f"{client_name} ({client_email_disp})"),
                        ("Invoice Number", f"#{invoice.invoice_number}"),
                        ("Installment Received", f"{curr_code} {amount_just_paid:,.2f} ({method_text})"),
                        *tx_rows,
                        ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
                        ("Paid to Date", f"{curr_code} {invoice.total_paid:,.2f}"),
                        ("Remaining Balance", f"{curr_code} {bal_due:,.2f}"),
                        ("Due Date", due_str),
                        ("Status", invoice_status_label),
                    ]
                    owner_closing = (
                        f"The client's balance has been updated automatically. Official receipt remains locked until the remaining balance reaches {curr_code} 0.00. "
                        f"An updated copy of the stamped Invoice PDF (without payment links) is attached for your records."
                    )
                    owner_body = (
                        f"Hello {sender_name} Team,\n\n"
                        f"{owner_intro[0]}\n\n"
                        f"Updated Account Summary:\n"
                        f"• Client: {client_name} ({client_email_disp})\n"
                        f"• Invoice Number: #{invoice.invoice_number}\n"
                        f"• Installment Received: {curr_code} {amount_just_paid:,.2f} ({method_text})\n"
                        f"{tx_plain_lines}"
                        f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
                        f"• Paid to Date: {curr_code} {invoice.total_paid:,.2f}\n"
                        f"• Remaining Balance: {curr_code} {bal_due:,.2f}\n"
                        f"• Due Date: {due_str}\n"
                        f"• Status: {invoice_status_label}\n"
                        f"{owner_settlement_plain}\n"
                        f"{owner_closing}\n\n"
                        f"Kind regards,\nWolvatarr - Developers of NanaBill"
                    )
                else:
                    owner_subject = (
                        f"Invoice #{invoice.invoice_number} Issued for {client_name} "
                        f"({curr_code} {invoice.grand_total:,.2f})"
                    )
                    owner_heading = f"Invoice Copy — #{invoice.invoice_number}"
                    owner_badge = "Owner Billing Copy"
                    owner_intro = [
                        f"A new invoice has been issued and emailed to {client_name}."
                    ]
                    owner_rows = [
                        ("Client", f"{client_name} ({client_email_disp})"),
                        ("Invoice Number", f"#{invoice.invoice_number}"),
                        ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
                        ("Due Date", due_str),
                        ("Accepted Methods", accepted_methods_display),
                        ("Status", invoice_status_label),
                    ]
                    owner_closing = "A copy of the stamped Invoice PDF sent to your client is attached for your records. Use the direct button above whenever you want to start a clean email thread with your client."
                    owner_body = (
                        f"Hello {sender_name} Team,\n\n"
                        f"{owner_intro[0]}\n\n"
                        f"• Client: {client_name} ({client_email_disp})\n"
                        f"• Invoice Number: #{invoice.invoice_number}\n"
                        f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
                        f"• Due Date: {due_str}\n"
                        f"• Accepted Methods: {accepted_methods_display}\n\n"
                        f"{owner_closing}\n\n"
                        f"Kind regards,\nWolvatarr - Developers of NanaBill"
                    )
                client_contact_mailto = _build_safe_mailto_url(
                    invoice.student.email if invoice.student else "",
                    subject=f"Regarding Invoice #{invoice.invoice_number} — {sender_name}",
                )
                # Render owner's record PDF strictly without any client payment checkout button/link
                owner_pdf_bytes = pdf_bytes
                if payment_url:
                    owner_html = template.render({
                        'invoice': invoice,
                        'logo_path': logo_path,
                        'watermark_path': watermark_path,
                        'stamp_signature_path': stamp_signature_path,
                        'invoice_status_label': invoice_status_label,
                        'config': config,
                        'generated_at': timezone.now(),
                        'user': user or invoice.user,
                        'currency_symbol': curr_symbol,
                        'exchange_rate': Decimal('1.0'),
                        'payment_instructions': invoice.payment_instructions,
                        'payment_url': '',
                        'payment_methods_display': payment_methods_display,
                        'payment_timeline': payment_timeline,
                        'accepted_methods_display': accepted_methods_display,
                        **dual,
                        **get_brand_theme(config),
                    })
                    owner_pdf_out = BytesIO()
                    owner_pisa = pisa.CreatePDF(owner_html, dest=owner_pdf_out, link_callback=link_callback)
                    if not owner_pisa.err:
                        owner_pdf_bytes = owner_pdf_out.getvalue()

                try:
                    owner_email = _build_transactional_email(
                        subject=owner_subject,
                        text_body=owner_body,
                        from_email=from_email,
                        to_emails=owner_emails,
                        reply_to=[reply_email],
                        connection=connection,
                        config=config,
                        sender_name=sender_name,
                        heading=owner_heading,
                        greeting=f"Hello {sender_name} Team,",
                        intro_paragraphs=owner_intro,
                        summary_rows=owner_rows,
                        settlement_title="Paystack Settlement Breakdown (Owner Only)" if owner_settlement_rows else "",
                        settlement_rows=owner_settlement_rows if amount_just_paid is not None else None,
                        settlement_note="Automatic next-working-day (T+1) settlement via Paystack Ghana." if owner_settlement_rows else "",
                        cta_url="",
                        secondary_url="",
                        contact_url=client_contact_mailto,
                        contact_label=f"Email {client_name} Directly",
                        closing_note=owner_closing,
                        doc_badge=owner_badge,
                        footer_note="Internal owner record copy. Use 'Email Client Directly' above to message your client in a fresh thread.",
                        sign_off_name="Wolvatarr - Developers of NanaBill",
                    )
                    owner_email.attach(attach_filename, owner_pdf_bytes, 'application/pdf')
                    _send_email_with_fresh_connection(owner_email, label="OWNER INVOICE ALERT")
                    owner_sent = True
                except Exception as owner_err:
                    print(f"OWNER INVOICE ALERT ERROR: {owner_err}")

        wa_sent = False
        if is_whatsapp_live(config):
            from decimal import ROUND_HALF_UP

            ghs_paid_this = None
            if amount_just_paid is not None and dual['is_foreign_currency']:
                if tx_details and tx_details.get('ghs_paid') is not None:
                    ghs_paid_this = tx_details['ghs_paid']
                else:
                    ghs_paid_this = (Decimal(amount_just_paid) * dual['fx_rate']).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP
                    )
            wa_res = dispatch_whatsapp_invoice_document(
                invoice,
                pdf_bytes=pdf_bytes,
                config=config,
                amount_just_paid=amount_just_paid,
                method_label=method_text,
                pay_token=build_invoice_payment_token(invoice, config),
                ghs_amount_paid=ghs_paid_this,
                ghs_balance_due=dual['ghs_balance_due'] if dual['is_foreign_currency'] else None,
            )
            wa_sent = bool(wa_res.get('sent'))

        return bool(client_sent or owner_sent or wa_sent)
    except Exception as e:
        print(f"INVOICE EMAIL ERROR: {e}")
        return False


def dispatch_stamped_receipt_email(
    payment,
    amount_just_paid=None,
    request=None,
    user=None,
    method_label=None,
    source_label=None,
    notify_owner=False,
    tx_details=None,
):
    """
    Renders the official stamped PAID Receipt PDF once and emails it to the client
    ONLY when the invoice is cleared in full (balance_due <= 0.00).
    When notify_owner=True, also sends a tailored [PAID IN FULL] executive alert
    with the same Official Receipt PDF attached to the business owner / creator.
    """
    try:
        if not payment or not payment.invoice:
            return False

        invoice = payment.invoice
        invoice.refresh_from_db()
        payment.refresh_from_db()

        if not is_invoice_cleared(invoice):
            return False

        config = invoice.workspace or SystemConfiguration.objects.order_by('id').first()
        connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(config)
        logo_path, watermark_path = get_brand_assets(config)
        stamp_signature_path = get_receipt_stamp_asset(payment, invoice, config)

        symbols = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}
        curr_code = invoice.currency or 'GHS'
        curr_symbol = symbols.get(curr_code, curr_code)
        payment_methods_display = get_invoice_payment_methods_display(invoice, payment)

        template = get_template('invoices/receipt_pdf_template.html')
        html = template.render({
            'payment': payment,
            'invoice': invoice,
            'logo_path': logo_path,
            'watermark_path': watermark_path,
            'stamp_signature_path': stamp_signature_path,
            'config': config,
            'generated_at': timezone.now(),
            'user': user or invoice.user,
            'currency_symbol': curr_symbol,
            'exchange_rate': Decimal('1.0'),
            'payment_methods_display': payment_methods_display,
            'payment_timeline': get_invoice_payment_timeline(invoice, payment),
            'tax_breakdown': invoice.tax_breakdown,
            **get_brand_theme(config),
        })
        pdf_output = BytesIO()
        pisa_status = pisa.CreatePDF(html, dest=pdf_output, link_callback=link_callback)
        if pisa_status.err:
            return False
        pdf_bytes = pdf_output.getvalue()

        receipt_no = payment.receipt_number or "N/A"
        client_name = invoice.student.full_name if (invoice.student and invoice.student.full_name) else "Client"
        bal_due = max(Decimal('0.00'), invoice.balance_due)
        this_payment = amount_just_paid if amount_just_paid is not None else payment.amount
        latest_method = method_label or payment_methods_display or payment.get_method_display()
        safe_pdf_url = _get_email_safe_url(build_public_pdf_url(request, 'public_receipt_pdf', 'rec', payment.id))
        pdf_link_line = f"\nView Stamped Receipt Online: {safe_pdf_url}\n" if safe_pdf_url else ""
        attach_filename = f"Receipt_{receipt_no}.pdf"

        tx_rows, tx_plain_lines = _format_tx_detail_extras(tx_details)
        owner_settlement_rows, owner_settlement_plain = _format_owner_settlement_extras(tx_details)

        client_subject = f"Payment Receipt #{receipt_no} — Invoice #{invoice.invoice_number} from {sender_name}"
        client_intro = [
            f"Thank you. We have received your payment of {curr_code} {this_payment:,.2f} via {latest_method} towards Invoice #{invoice.invoice_number}. Your account is now paid in full."
        ]
        client_rows = [
            ("Receipt Number", f"#{receipt_no}"),
            ("Invoice Number", f"#{invoice.invoice_number}"),
            *tx_rows,
            ("Payment Method(s)", payment_methods_display or latest_method),
            ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
            ("Total Paid", f"{curr_code} {payment.amount:,.2f}"),
            ("Remaining Balance", f"{curr_code} {bal_due:,.2f}"),
            ("Status", "Paid in Full"),
        ]
        client_closing = "Your official stamped PDF receipt is attached to this email for your records."
        client_body = (
            f"Hello {client_name},\n\n"
            f"{client_intro[0]}\n\n"
            f"Official Receipt Summary:\n"
            f"• Receipt Number: #{receipt_no}\n"
            f"• Invoice Number: #{invoice.invoice_number}\n"
            f"{tx_plain_lines}"
            f"• Payment Method(s): {payment_methods_display or latest_method}\n"
            f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
            f"• Total Paid: {curr_code} {payment.amount:,.2f}\n"
            f"• Remaining Balance: {curr_code} {bal_due:,.2f}\n"
            f"• Status: Paid in Full\n"
            f"{pdf_link_line}\n"
            f"{client_closing}\n\n"
            f"Kind regards,\n{sender_name}"
        )

        client_sent = False
        if invoice.student and invoice.student.email:
            email = _build_transactional_email(
                subject=client_subject,
                text_body=client_body,
                from_email=from_email,
                to_emails=[invoice.student.email],
                reply_to=[reply_email],
                connection=connection,
                config=config,
                sender_name=sender_name,
                heading=f"Official Payment Receipt #{receipt_no}",
                greeting=f"Hello {client_name},",
                intro_paragraphs=client_intro,
                summary_rows=client_rows,
                secondary_url=safe_pdf_url,
                secondary_label="View Stamped Receipt PDF Online",
                closing_note=client_closing,
                doc_badge="Official Receipt",
                entity_ref=f"rec-{receipt_no}-client",
            )
            email.attach(attach_filename, pdf_bytes, 'application/pdf')
            email.send(fail_silently=False)
            client_sent = True

            EmailLog.objects.create(
                student=invoice.student,
                subject=client_subject,
                message=client_body,
                email_type='RECEIPT',
                attachment_name=attach_filename,
                status="Sent",
            )

        owner_sent = False
        if notify_owner:
            owner_emails = _get_owner_notification_emails(invoice, config, actor=user)
            if not owner_emails:
                print(f"[OWNER RECEIPT ALERT SKIPPED] No valid owner email configured for Receipt #{receipt_no}")
            else:
                source_note = source_label or "Portal"
                client_email_disp = invoice.student.email if (invoice.student and invoice.student.email) else "No client email"
                owner_subject = (
                    f"Payment Cleared: Receipt #{receipt_no} — {client_name} "
                    f"({curr_code} {this_payment:,.2f})"
                )
                owner_intro = [
                    f"Invoice #{invoice.invoice_number} for {client_name} has been settled in full via {latest_method} ({source_note})."
                ]
                owner_rows = [
                    ("Client", f"{client_name} ({client_email_disp})"),
                    ("Receipt Number", f"#{receipt_no}"),
                    ("Invoice Number", f"#{invoice.invoice_number}"),
                    ("Final Payment", f"{curr_code} {this_payment:,.2f} ({latest_method})"),
                    *tx_rows,
                    ("Payment Method(s)", payment_methods_display or latest_method),
                    ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
                    ("Total Collected", f"{curr_code} {payment.amount:,.2f}"),
                    ("Remaining Balance", f"{curr_code} 0.00 (Cleared)"),
                    ("Status", "Paid in Full"),
                ]
                owner_closing = "The official stamped receipt PDF has been unlocked, emailed to your client, and attached here for your records."
                owner_body = (
                    f"Hello {sender_name} Team,\n\n"
                    f"{owner_intro[0]}\n\n"
                    f"Official Receipt Summary:\n"
                    f"• Client: {client_name} ({client_email_disp})\n"
                    f"• Receipt Number: #{receipt_no}\n"
                    f"• Invoice Number: #{invoice.invoice_number}\n"
                    f"• Final Payment Received: {curr_code} {this_payment:,.2f} ({latest_method})\n"
                    f"{tx_plain_lines}"
                    f"• Payment Method(s) Used: {payment_methods_display or latest_method}\n"
                    f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
                    f"• Total Collected: {curr_code} {payment.amount:,.2f}\n"
                    f"• Remaining Balance: {curr_code} 0.00 (Cleared)\n"
                    f"• Status: Paid in Full\n"
                    f"{owner_settlement_plain}\n"
                    f"{owner_closing}\n\n"
                    f"Kind regards,\nWolvatarr - Developers of NanaBill"
                )
                client_contact_mailto = _build_safe_mailto_url(
                    invoice.student.email if invoice.student else "",
                    subject=f"Regarding Payment Receipt #{receipt_no} — {sender_name}",
                )
                try:
                    owner_email = _build_transactional_email(
                        subject=owner_subject,
                        text_body=owner_body,
                        from_email=from_email,
                        to_emails=owner_emails,
                        reply_to=[reply_email],
                        connection=connection,
                        config=config,
                        sender_name=sender_name,
                        heading=f"Invoice Cleared — Receipt #{receipt_no}",
                        greeting=f"Hello {sender_name} Team,",
                        intro_paragraphs=owner_intro,
                        summary_rows=owner_rows,
                        settlement_title="Paystack Settlement Breakdown (Owner Only)" if owner_settlement_rows else "",
                        settlement_rows=owner_settlement_rows,
                        settlement_note="Automatic next-working-day (T+1) settlement via Paystack Ghana." if owner_settlement_rows else "",
                        cta_url="",
                        secondary_url="",
                        contact_url=client_contact_mailto,
                        contact_label=f"Email {client_name} Directly",
                        closing_note=owner_closing,
                        doc_badge="Owner Receipt Copy",
                        footer_note="Internal owner receipt copy. Use 'Email Client Directly' above to message your client in a fresh thread.",
                        sign_off_name="Wolvatarr - Developers of NanaBill",
                    )
                    owner_email.attach(attach_filename, pdf_bytes, 'application/pdf')
                    _send_email_with_fresh_connection(owner_email, label="OWNER RECEIPT ALERT")
                    owner_sent = True
                except Exception as owner_err:
                    print(f"OWNER RECEIPT ALERT ERROR: {owner_err}")

        wa_sent = False
        if is_whatsapp_live(config):
            dual = _get_invoice_dual_currency_metrics(invoice, config)
            wa_res = dispatch_whatsapp_receipt_document(
                payment,
                pdf_bytes=pdf_bytes,
                config=config,
                ghs_total_paid=dual['ghs_total_paid'] if dual['is_foreign_currency'] else None,
            )
            wa_sent = bool(wa_res.get('sent'))

        return bool(client_sent or owner_sent or wa_sent)
    except Exception as e:
        print(f"RECEIPT EMAIL ERROR: {e}")
        return False


def dispatch_smart_payment_notifications(
    payment,
    amount_just_paid=None,
    method_label=None,
    source_label="Manual Record",
    request=None,
    user=None,
    force_receipt_email=False,
    tx_details=None,
    force_send_both=False,
):
    """
    Intelligent payment notification router:
    - If invoice is cleared (balance_due <= 0.00): sends Official PAID Receipt PDF
      to BOTH client and business owner/creator when Auto-Receipts is ON (or forced,
      such as every verified Paystack online payment).
    - If invoice still has a balance (partial installment): locks Official Receipt and
      sends updated PARTIALLY PAID Invoice PDF to BOTH client and business owner/creator
      when Auto-Invoices is ON (or forced on verified Paystack online payments).
    """
    if not payment or not payment.invoice:
        return {'cleared': False, 'dispatched': False, 'doc_type': None}

    invoice = payment.invoice
    invoice.refresh_from_db()
    payment.refresh_from_db()
    config = invoice.workspace or SystemConfiguration.objects.order_by('id').first()
    cleared = is_invoice_cleared(invoice)

    if cleared:
        should_send_receipt = force_send_both or force_receipt_email or bool(config and config.auto_send_email_receipts)
        if should_send_receipt:
            sent = dispatch_stamped_receipt_email(
                payment,
                amount_just_paid=amount_just_paid,
                request=request,
                user=user,
                method_label=method_label,
                source_label=source_label,
                notify_owner=True,
                tx_details=tx_details,
            )
            return {'cleared': True, 'dispatched': sent, 'doc_type': 'RECEIPT'}
        return {'cleared': True, 'dispatched': False, 'doc_type': 'RECEIPT'}

    should_send_partial_invoice = force_send_both or bool(config and config.auto_send_email_invoices)
    if should_send_partial_invoice:
        sent = dispatch_stamped_invoice_email(
            invoice,
            request=request,
            user=user,
            amount_just_paid=amount_just_paid,
            method_label=method_label,
            source_label=source_label,
            notify_owner=True,
            tx_details=tx_details,
        )
        return {'cleared': False, 'dispatched': sent, 'doc_type': 'INVOICE'}

    return {'cleared': False, 'dispatched': False, 'doc_type': None}


def send_invoice_email(invoice, request=None, user=None):
    return dispatch_stamped_invoice_email(
        invoice,
        request=request,
        user=user,
        notify_owner=True,
    )


def get_invoice_reminder_state(invoice, config, now=None):
    """
    Dynamically evaluates whether an unpaid invoice is due for a payment reminder.
    Counts from invoice.date_created initially, then from invoice.last_reminder_sent_at.
    Changing interval_days (3, 5, 7, 14) or reminder_pause_after takes effect immediately.
    """
    if now is None:
        now = timezone.now()

    if not invoice or not config:
        return {'eligible': False, 'is_due': False, 'in_cooldown': False, 'next_due_at': None, 'wait_days': 0}

    if is_invoice_cleared(invoice) or invoice.grand_total <= Decimal('0.00'):
        return {'eligible': False, 'is_due': False, 'in_cooldown': False, 'next_due_at': None, 'wait_days': 0}

    if not invoice.student or not (invoice.student.email or '').strip():
        return {'eligible': False, 'is_due': False, 'in_cooldown': False, 'next_due_at': None, 'wait_days': 0}

    interval_days = int(getattr(config, 'reminder_interval_days', 3) or 3)
    if interval_days not in (3, 5, 7, 14):
        interval_days = 3

    pause_after = int(getattr(config, 'reminder_pause_after', 8) or 0)
    pause_days = int(getattr(config, 'reminder_pause_days', 2) or 2)

    anchor_time = invoice.last_reminder_sent_at or invoice.date_created
    if not anchor_time:
        return {'eligible': False, 'is_due': False, 'in_cooldown': False, 'next_due_at': None, 'wait_days': interval_days}

    cycle_count = int(getattr(invoice, 'reminder_cycle_count', 0) or 0)
    in_cooldown = bool(pause_after > 0 and cycle_count >= pause_after)
    wait_days = interval_days + (pause_days if in_cooldown else 0)
    next_due_at = anchor_time + timedelta(days=wait_days)

    return {
        'eligible': True,
        'is_due': now >= next_due_at,
        'in_cooldown': in_cooldown,
        'next_due_at': next_due_at,
        'wait_days': wait_days,
        'interval_days': interval_days,
        'pause_after': pause_after,
        'pause_days': pause_days,
    }


def get_reminder_queue_counts(config=None, workspace=None, active_branch=None):
    """
    Returns (due_now_count, cooldown_count) across unpaid invoices strictly inside
    this Business Vault (and active Corporate Branch, if selected).
    """
    target_ws = workspace or config
    if target_ws is None:
        return 0, 0

    now = timezone.now()
    due_now = 0
    in_cooldown_waiting = 0
    candidates = (
        scope_queryset_for_tenant(Invoice.objects.filter(is_paid=False), target_ws, active_branch)
        .select_related('student')
        .prefetch_related('items', 'payments')
    )
    for inv in candidates:
        state = get_invoice_reminder_state(inv, config, now=now)
        if not state['eligible']:
            continue
        if state['is_due']:
            due_now += 1
        elif state['in_cooldown']:
            in_cooldown_waiting += 1
    return due_now, in_cooldown_waiting


def dispatch_payment_reminder_email(
    invoice,
    reminder_number,
    next_wait_days,
    entering_cooldown=False,
    pause_days=2,
    request=None,
    base_url=None,
    actor=None,
):
    """
    Renders a fresh stamped Invoice PDF (with live balance, payment methods & Paystack link)
    and emails a tailored Payment Reminder to BOTH the client and the business owner/creator.
    """
    try:
        if not invoice or is_invoice_cleared(invoice):
            return False

        config = invoice.workspace or SystemConfiguration.objects.order_by('id').first()
        connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(config)
        logo_path, watermark_path = get_brand_assets(config)
        stamp_signature_path = get_invoice_stamp_asset(invoice, config)
        invoice_status_label = get_invoice_status_label(invoice)

        symbols = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}
        curr_code = invoice.currency or 'GHS'
        curr_symbol = symbols.get(curr_code, 'GHS')

        dual = _get_invoice_dual_currency_metrics(invoice, config)
        payment_url = build_invoice_payment_url(request, invoice, config, base_url=base_url)
        payment_timeline = get_invoice_payment_timeline(invoice)
        payment_methods_display = get_invoice_payment_methods_display(invoice)
        accepted_methods_display = get_accepted_payment_methods_display(invoice, config, payment_url)

        template = get_template('invoices/pdf_template.html')
        html = template.render({
            'invoice': invoice,
            'logo_path': logo_path,
            'watermark_path': watermark_path,
            'stamp_signature_path': stamp_signature_path,
            'invoice_status_label': invoice_status_label,
            'config': config,
            'generated_at': timezone.now(),
            'user': actor or invoice.user,
            'currency_symbol': curr_symbol,
            'exchange_rate': Decimal('1.0'),
            'payment_instructions': invoice.payment_instructions,
            'payment_url': payment_url,
            'payment_methods_display': payment_methods_display,
            'payment_timeline': payment_timeline,
            'accepted_methods_display': accepted_methods_display,
            'tax_breakdown': invoice.tax_breakdown,
            **dual,
            **get_brand_theme(config),
        })
        pdf_output = BytesIO()
        pisa_status = pisa.CreatePDF(html, dest=pdf_output, link_callback=link_callback)
        if pisa_status.err:
            return False
        pdf_bytes = pdf_output.getvalue()

        client_name = invoice.student.full_name if (invoice.student and invoice.student.full_name) else "Client"
        due_str = invoice.due_date.strftime('%d %b, %Y') if invoice.due_date else "Upon Receipt"
        bal_due = max(Decimal('0.00'), invoice.balance_due)
        is_overdue = (invoice_status_label == 'OVERDUE')
        is_partial = (invoice.total_paid > Decimal('0.00'))

        safe_pay_url = _get_email_safe_url(payment_url)
        safe_pdf_url = _get_email_safe_url(build_public_pdf_url(request, 'public_invoice_pdf', 'inv', invoice.id, base_url=base_url))
        pay_link_line = f"\nPay Online (Full or Installment — MoMo / Card): {safe_pay_url}" if safe_pay_url else ""
        pdf_link_line = f"\nView Stamped Invoice PDF Online: {safe_pdf_url}" if safe_pdf_url else ""
        links_block = f"{pay_link_line}{pdf_link_line}\n" if (pay_link_line or pdf_link_line) else ""
        attach_filename = f"Invoice_{invoice.invoice_number}.pdf"

        if is_overdue:
            client_subject = f"Overdue Payment Reminder (#{reminder_number}) — Invoice #{invoice.invoice_number} from {sender_name}"[:255]
            client_badge = "Overdue Payment Reminder"
            opening_line = (
                f"This is a polite reminder that your Invoice #{invoice.invoice_number} with {sender_name} "
                f"is currently past its due date ({due_str}) with a remaining balance of {curr_code} {bal_due:,.2f}."
            )
        elif is_partial:
            client_subject = f"Balance Reminder (#{reminder_number}) — Invoice #{invoice.invoice_number} from {sender_name}"[:255]
            client_badge = "Balance Payment Reminder"
            opening_line = (
                f"Thank you for your previous payment(s) towards Invoice #{invoice.invoice_number} with {sender_name}. "
                f"This is a friendly reminder that a remaining balance of {curr_code} {bal_due:,.2f} is still open."
            )
        else:
            client_subject = f"Payment Reminder (#{reminder_number}) — Invoice #{invoice.invoice_number} from {sender_name}"[:255]
            client_badge = "Payment Reminder"
            opening_line = (
                f"This is a friendly reminder that your Invoice #{invoice.invoice_number} from {sender_name} "
                f"has a pending balance of {curr_code} {bal_due:,.2f}."
            )

        client_rows = [
            ("Invoice Number", f"#{invoice.invoice_number}"),
            ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
            ("Paid to Date", f"{curr_code} {invoice.total_paid:,.2f}"),
            ("Remaining Balance", f"{curr_code} {bal_due:,.2f}"),
            ("Due Date", due_str),
            ("Status", invoice_status_label),
            ("Accepted Methods", accepted_methods_display),
        ]
        client_closing = f"You may settle the balance in full or in installments. Your official stamped receipt will be sent automatically once the balance reaches {curr_code} 0.00."
        client_body = (
            f"Hello {client_name},\n\n"
            f"{opening_line}\n\n"
            f"Account Summary:\n"
            f"• Invoice Number: #{invoice.invoice_number}\n"
            f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
            f"• Paid to Date: {curr_code} {invoice.total_paid:,.2f}\n"
            f"• Remaining Balance Due: {curr_code} {bal_due:,.2f}\n"
            f"• Due Date: {due_str}\n"
            f"• Status: {invoice_status_label}\n"
            f"• Accepted Methods: {accepted_methods_display}\n"
            f"{links_block}\n"
            f"{client_closing}\n\n"
            f"Kind regards,\n{sender_name}"
        )

        client_sent = False
        if invoice.student and invoice.student.email:
            email = _build_transactional_email(
                subject=client_subject,
                text_body=client_body,
                from_email=from_email,
                to_emails=[invoice.student.email],
                reply_to=[reply_email],
                connection=connection,
                config=config,
                sender_name=sender_name,
                heading=f"Payment Reminder #{reminder_number} — Invoice #{invoice.invoice_number}",
                greeting=f"Hello {client_name},",
                intro_paragraphs=[opening_line],
                summary_rows=client_rows,
                cta_url=safe_pay_url,
                cta_label="Pay Balance Online",
                secondary_url=safe_pdf_url,
                secondary_label="View Stamped Invoice PDF Online",
                closing_note=client_closing,
                doc_badge=client_badge,
                entity_ref=f"rem-{invoice.invoice_number}-{reminder_number}-client",
            )
            email.attach(attach_filename, pdf_bytes, 'application/pdf')
            email.send(fail_silently=False)
            client_sent = True

            EmailLog.objects.create(
                student=invoice.student,
                subject=client_subject,
                message=client_body,
                email_type='REMINDER',
                attachment_name=attach_filename,
                status="Sent",
            )

        owner_sent = False
        owner_emails = _get_owner_notification_emails(invoice, config, actor=actor)
        if owner_emails:
            client_email_disp = invoice.student.email if (invoice.student and invoice.student.email) else "No email"
            cooldown_note = (
                f"Auto-Pause Activated: Because {reminder_number} reminder(s) completed this cycle, "
                f"an extra {pause_days}-day cool-down pause has been added (next reminder in {next_wait_days} days unless settled sooner)."
                if entering_cooldown
                else f"Next scheduled reminder: in {next_wait_days} days (automatically stops the moment balance hits {curr_code} 0.00)."
            )
            owner_subject = (
                f"Reminder #{reminder_number} Sent: {client_name} — Invoice #{invoice.invoice_number} "
                f"({curr_code} {bal_due:,.2f} owed)"
            )[:255]
            owner_intro = [
                f"Payment Reminder #{reminder_number} has been dispatched to {client_name} for Invoice #{invoice.invoice_number}."
            ]
            owner_rows = [
                ("Client", f"{client_name} ({client_email_disp})"),
                ("Invoice Number", f"#{invoice.invoice_number}"),
                ("Total Billed", f"{curr_code} {invoice.grand_total:,.2f}"),
                ("Paid to Date", f"{curr_code} {invoice.total_paid:,.2f}"),
                ("Remaining Balance", f"{curr_code} {bal_due:,.2f}"),
                ("Due Date", due_str),
                ("Live Status", invoice_status_label),
            ]
            owner_closing = f"{cooldown_note} A copy of the updated stamped Invoice PDF sent to your client is attached."
            owner_body = (
                f"Hello {sender_name} Team,\n\n"
                f"{owner_intro[0]}\n\n"
                f"• Client: {client_name} ({client_email_disp})\n"
                f"• Invoice Number: #{invoice.invoice_number}\n"
                f"• Total Billed: {curr_code} {invoice.grand_total:,.2f}\n"
                f"• Paid to Date: {curr_code} {invoice.total_paid:,.2f}\n"
                f"• Remaining Balance Due: {curr_code} {bal_due:,.2f}\n"
                f"• Due Date: {due_str}\n"
                f"• Live Status: {invoice_status_label}\n\n"
                f"{owner_closing}\n\n"
                f"Kind regards,\nWolvatarr - Developers of NanaBill"
            )
            client_contact_mailto = _build_safe_mailto_url(
                invoice.student.email if invoice.student else "",
                subject=f"Follow-up on Invoice #{invoice.invoice_number} — {sender_name}",
            )
            # Render owner's record PDF without any client payment checkout button/link
            owner_pdf_bytes = pdf_bytes
            if payment_url:
                owner_html = template.render({
                    'invoice': invoice,
                    'logo_path': logo_path,
                    'watermark_path': watermark_path,
                    'stamp_signature_path': stamp_signature_path,
                    'invoice_status_label': invoice_status_label,
                    'config': config,
                    'generated_at': timezone.now(),
                    'user': actor or invoice.user,
                    'currency_symbol': curr_symbol,
                    'exchange_rate': Decimal('1.0'),
                    'payment_instructions': invoice.payment_instructions,
                    'payment_url': '',
                    'payment_methods_display': payment_methods_display,
                    'payment_timeline': payment_timeline,
                    'accepted_methods_display': accepted_methods_display,
                    **dual,
                    **get_brand_theme(config),
                })
                owner_pdf_out = BytesIO()
                owner_pisa = pisa.CreatePDF(owner_html, dest=owner_pdf_out, link_callback=link_callback)
                if not owner_pisa.err:
                    owner_pdf_bytes = owner_pdf_out.getvalue()

            try:
                owner_email = _build_transactional_email(
                    subject=owner_subject,
                    text_body=owner_body,
                    from_email=from_email,
                    to_emails=owner_emails,
                    reply_to=[reply_email],
                    connection=connection,
                    config=config,
                    sender_name=sender_name,
                    heading=f"Reminder #{reminder_number} Sent — #{invoice.invoice_number}",
                    greeting=f"Hello {sender_name} Team,",
                    intro_paragraphs=owner_intro,
                    summary_rows=owner_rows,
                    contact_url=client_contact_mailto,
                    contact_label=f"Email {client_name} Directly",
                    closing_note=owner_closing,
                    doc_badge="Owner Reminder Copy",
                    footer_note="Internal owner reminder copy. Use 'Email Client Directly' above to message your client in a fresh thread.",
                    sign_off_name="Wolvatarr - Developers of NanaBill",
                )
                owner_email.attach(attach_filename, owner_pdf_bytes, 'application/pdf')
                owner_email.send(fail_silently=False)
                owner_sent = True
            except Exception as owner_err:
                print(f"OWNER REMINDER ALERT ERROR: {owner_err}")

        wa_sent = False
        if is_whatsapp_live(config):
            wa_res = dispatch_whatsapp_reminder_document(
                invoice,
                pdf_bytes=pdf_bytes,
                reminder_number=reminder_number,
                config=config,
                pay_token=build_invoice_payment_token(invoice, config),
                ghs_balance_due=dual['ghs_balance_due'] if dual['is_foreign_currency'] else None,
            )
            wa_sent = bool(wa_res.get('sent'))

        return bool(client_sent or owner_sent or wa_sent)
    except Exception as e:
        print(f"PAYMENT REMINDER ERROR (Invoice {getattr(invoice, 'invoice_number', 'N/A')}): {e}")
        return False


def process_due_payment_reminders(request=None, base_url=None, actor=None, force_enabled=False, dry_run=False, workspace=None):
    """
    Atomically scans unpaid invoices, claims due reminders with PostgreSQL row locks
    (preventing duplicate emails across concurrent workers/cron/dashboard hits),
    sends dual-party reminders, and applies the configurable 2-day cool-down pause.
    Scoped strictly to `workspace` when provided, or iterates each Business Vault cleanly.
    """
    from django.db import transaction
    from django.contrib.auth.models import User

    if workspace is None and request is not None:
        workspace = get_request_workspace(request)

    config = workspace or SystemConfiguration.objects.order_by('id').first()
    summary = {
        'enabled': bool(config and config.auto_send_payment_reminders),
        'checked': 0,
        'due': 0,
        'sent': 0,
        'failed': 0,
        'in_cooldown': 0,
        'details': [],
    }
    if not config:
        return summary
    if not config.auto_send_payment_reminders and not force_enabled:
        return summary

    now = timezone.now()
    unpaid_ids = list(
        Invoice.objects.filter(workspace=config, is_paid=False)
        .order_by('date_created', 'id')
        .values_list('id', flat=True)
    )
    fallback_admin = actor or User.objects.filter(is_superuser=True).first()

    for inv_id in unpaid_ids:
        summary['checked'] += 1

        if dry_run:
            inv = (
                Invoice.objects.select_related('student', 'user')
                .prefetch_related('items', 'payments')
                .filter(pk=inv_id)
                .first()
            )
            if not inv:
                continue
            state = get_invoice_reminder_state(inv, config, now=now)
            if not state['eligible']:
                continue
            if state['is_due']:
                summary['due'] += 1
                summary['details'].append(
                    f"DUE: Invoice #{inv.invoice_number} ({inv.student.full_name}) — Balance {inv.currency} {inv.balance_due:,.2f}"
                )
            elif state['in_cooldown']:
                summary['in_cooldown'] += 1
            continue

        # Step 1: Atomically lock and claim the reminder slot in milliseconds (no lock held during SMTP)
        claimed_inv = None
        prev_last_sent = None
        prev_count = 0
        prev_cycle = 0
        new_count = 0
        entering_cooldown = False
        next_wait_days = int(config.reminder_interval_days or 3)
        pause_days = int(config.reminder_pause_days or 2)

        with transaction.atomic():
            inv = (
                Invoice.objects.select_for_update(skip_locked=True)
                .filter(pk=inv_id, is_paid=False)
                .first()
            )
            if not inv:
                continue

            # Auto-heal is_paid if balance already cleared
            if is_invoice_cleared(inv):
                Invoice.objects.filter(pk=inv.pk).update(is_paid=True)
                continue

            state = get_invoice_reminder_state(inv, config, now=now)
            if not state['eligible']:
                continue
            if not state['is_due']:
                if state['in_cooldown']:
                    summary['in_cooldown'] += 1
                continue

            summary['due'] += 1
            prev_last_sent = inv.last_reminder_sent_at
            prev_count = int(inv.reminder_count or 0)
            prev_cycle = int(inv.reminder_cycle_count or 0)

            new_count = prev_count + 1
            # If we just completed a 2-day cool-down pause, start a fresh cycle at 1; otherwise increment cycle
            new_cycle = 1 if state['in_cooldown'] else (prev_cycle + 1)
            pause_after = state['pause_after']
            entering_cooldown = bool(pause_after > 0 and new_cycle >= pause_after)
            next_wait_days = state['interval_days'] + (pause_days if entering_cooldown else 0)

            Invoice.objects.filter(pk=inv.pk).update(
                last_reminder_sent_at=now,
                reminder_count=new_count,
                reminder_cycle_count=new_cycle,
            )
            inv.last_reminder_sent_at = now
            inv.reminder_count = new_count
            inv.reminder_cycle_count = new_cycle
            claimed_inv = inv

        if not claimed_inv:
            continue

        # Step 2: Send dual-party reminder emails outside the DB transaction
        sent_ok = dispatch_payment_reminder_email(
            claimed_inv,
            reminder_number=new_count,
            next_wait_days=next_wait_days,
            entering_cooldown=entering_cooldown,
            pause_days=pause_days,
            request=request,
            base_url=base_url,
            actor=actor or claimed_inv.user,
        )

        if sent_ok:
            summary['sent'] += 1
            summary['details'].append(
                f"SENT #{new_count}: Invoice #{claimed_inv.invoice_number} ({claimed_inv.student.full_name})"
            )
            log_actor = actor or claimed_inv.user or fallback_admin
            if log_actor:
                ActivityLog.objects.create(
                    user=log_actor,
                    category='FINANCE',
                    action=(
                        f"Sent Payment Reminder #{new_count} for Invoice {claimed_inv.invoice_number} "
                        f"to {claimed_inv.student.full_name} & business owner"
                    )[:255],
                )
        else:
            # Roll back claimed slot if SMTP failed so the invoice retries on the next run
            Invoice.objects.filter(pk=claimed_inv.pk, last_reminder_sent_at=now).update(
                last_reminder_sent_at=prev_last_sent,
                reminder_count=prev_count,
                reminder_cycle_count=prev_cycle,
            )
            summary['failed'] += 1

    if not dry_run:
        SystemConfiguration.objects.filter(pk=config.pk).update(last_reminder_sweep_at=now)

    return summary


def trigger_throttled_dashboard_reminders(request, config, throttle_minutes=30):
    """
    Runs a lightweight, non-blocking background reminder check at most once every
    30 minutes when an authenticated user visits the Dashboard.
    """
    if not config or not getattr(config, 'auto_send_payment_reminders', False):
        return

    now = timezone.now()
    cutoff = now - timedelta(minutes=throttle_minutes)

    # Atomic DB claim prevents overlapping threads on rapid page refreshes
    claimed = SystemConfiguration.objects.filter(
        pk=config.pk,
        auto_send_payment_reminders=True,
    ).filter(
        Q(last_reminder_sweep_at__isnull=True) | Q(last_reminder_sweep_at__lte=cutoff)
    ).update(last_reminder_sweep_at=now)

    if not claimed:
        return

    captured_base_url = request.build_absolute_uri('/').rstrip('/') if request is not None else None
    actor_id = request.user.id if (request and request.user and request.user.is_authenticated) else None
    workspace_id = config.pk

    def _bg_worker():
        from django.db import close_old_connections
        from django.contrib.auth.models import User

        close_old_connections()
        try:
            actor_obj = User.objects.filter(pk=actor_id).first() if actor_id else None
            ws_obj = SystemConfiguration.objects.filter(pk=workspace_id).first()
            if ws_obj:
                process_due_payment_reminders(
                    request=None,
                    base_url=captured_base_url,
                    actor=actor_obj,
                    force_enabled=False,
                    dry_run=False,
                    workspace=ws_obj,
                )
        except Exception as bg_err:
            print(f"BACKGROUND REMINDER SWEEP ERROR: {bg_err}")
        finally:
            close_old_connections()

    threading.Thread(target=_bg_worker, daemon=True, name="nanabill-reminder-sweep").start()


def _resolve_receipt_log_clearance(log_obj, payments_by_code=None, invoices_by_code=None):
    """
    Checks whether an EmailLog entry is a Receipt email and verifies that its
    linked invoice is currently Paid in Full (balance_due <= 0.00).
    Returns (is_receipt_log, can_resend, pay_obj, lock_reason).
    """
    subj = log_obj.subject or ''
    att = log_obj.attachment_name or ''
    msg = log_obj.message or ''
    combined = f"{att} {subj} {msg}"

    rec_match = re.search(
        r'(?<![A-Z0-9-])(?:[A-Z0-9]{1,6}-R[A-Z0-9]{4,10}|REC-[A-Z0-9]+)',
        combined,
        re.IGNORECASE,
    )
    email_type_upper = (log_obj.email_type or '').upper()
    if email_type_upper in ('INVOICE', 'REMINDER'):
        return False, True, None, ""

    is_receipt_log = (
        email_type_upper == 'RECEIPT'
        or 'receipt' in subj.lower()
        or 'receipt' in att.lower()
        or bool(rec_match)
    )
    if not is_receipt_log:
        return False, True, None, ""

    pay_obj = None
    if rec_match:
        rec_code = rec_match.group(0).upper()
        if payments_by_code is not None:
            pay_obj = payments_by_code.get(rec_code)
        else:
            pay_obj = (
                Payment.objects.select_related('invoice')
                .prefetch_related('invoice__items', 'invoice__payments')
                .filter(receipt_number__iexact=rec_code)
                .first()
            )

    if not pay_obj:
        inv_match = re.search(r'(?<![A-Z0-9-])(?!REC-)[A-Z0-9]{1,6}-\d{4,}', combined, re.IGNORECASE)
        if inv_match:
            inv_code = inv_match.group(0).upper()
            inv_obj = (
                invoices_by_code.get(inv_code)
                if invoices_by_code is not None
                else Invoice.objects.prefetch_related('items', 'payments').filter(invoice_number__iexact=inv_code).first()
            )
            if inv_obj:
                pay_obj = next(iter(inv_obj.payments.all()), None)
                if not is_invoice_cleared(inv_obj):
                    return True, False, pay_obj, (
                        f"Resend blocked: Invoice #{inv_obj.invoice_number} still has an unpaid balance of "
                        f"{inv_obj.currency} {inv_obj.balance_due:,.2f}."
                    )

    if not pay_obj or not pay_obj.invoice:
        return True, False, None, "Resend blocked: Linked receipt or invoice is not cleared in full."

    if not is_invoice_cleared(pay_obj.invoice):
        inv = pay_obj.invoice
        return True, False, pay_obj, (
            f"Resend blocked: Invoice #{inv.invoice_number} still has an unpaid balance of "
            f"{inv.currency} {inv.balance_due:,.2f}."
        )

    return True, True, pay_obj, ""


class _CountableLogList(list):
    def count(self):
        return len(self)


@login_required
def mailing_view(request):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)

    delete_id = request.GET.get('delete_pending')
    if delete_id:
        pending_inv = get_object_or_404(
            scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
            id=delete_id,
        )
        pending_inv.mail_sent = True
        pending_inv.save()
        messages.success(request, "Message removed from Pending Dispatch.")
        return redirect('mailing_center')

    resend_id = request.GET.get('resend_log')
    if resend_id:
        log_entry = get_object_or_404(
            scope_queryset_for_tenant(
                EmailLog.objects.all(),
                workspace,
                active_branch,
                workspace_field='student__workspace',
                branch_field='student__branch',
            ),
            id=resend_id,
        )
        student = log_entry.student
        if not student or not student.email:
            messages.error(request, "Recipient has no valid email address.")
            return redirect('mailing_center')

        is_rec_log, can_resend_rec, matched_pay, lock_msg = _resolve_receipt_log_clearance(log_entry)
        if is_rec_log and not can_resend_rec:
            messages.warning(request, lock_msg)
            return redirect('mailing_center')

        config = workspace
        connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(config)
        logo_path, watermark_path = get_brand_assets(config)
        symbols = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}

        subject = _sanitize_header_text(log_entry.subject, fallback=f"Billing Notice from {sender_name}")
        body = log_entry.message or (
            f"Hello {student.full_name},\n\n"
            f"Please find your attached document from {sender_name}.\n\n"
            f"Kind regards,\n{sender_name}"
        )
        # Strip stale historical localhost URLs from old log text before rebuilding live links
        body = re.sub(r'https?://(?:127\.0\.0\.1|localhost)(?::\d+)?\S*', '', body).strip()

        pdf_bytes = None
        attach_filename = None
        cta_url = ""
        cta_label = ""
        secondary_url = ""
        secondary_label = ""
        doc_badge = "Billing Document"

        search_text = f"{log_entry.attachment_name or ''} {log_entry.subject or ''}"
        inv_match = re.search(r'(?<![A-Z0-9-])(?!REC-)[A-Z0-9]{1,6}-\d{4,}', search_text)

        if is_rec_log and matched_pay and matched_pay.invoice:
            curr_symbol = symbols.get(matched_pay.invoice.currency, 'GHS')
            stamp_signature_path = get_receipt_stamp_asset(matched_pay, matched_pay.invoice, config)
            template = get_template('invoices/receipt_pdf_template.html')
            html = template.render({
                'payment': matched_pay,
                'invoice': matched_pay.invoice,
                'logo_path': logo_path,
                'watermark_path': watermark_path,
                'stamp_signature_path': stamp_signature_path,
                'config': config,
                'generated_at': timezone.now(),
                'currency_symbol': curr_symbol,
                'exchange_rate': Decimal('1.0'),
                'user': request.user,
                'payment_methods_display': get_invoice_payment_methods_display(matched_pay.invoice, matched_pay),
                'payment_timeline': get_invoice_payment_timeline(matched_pay.invoice, matched_pay),
                **get_brand_theme(config),
            })
            pdf_output = BytesIO()
            pisa.CreatePDF(html, dest=pdf_output, link_callback=link_callback)
            pdf_bytes = pdf_output.getvalue()
            attach_filename = f"Receipt_{matched_pay.receipt_number}.pdf"
            secondary_url = _get_email_safe_url(build_public_pdf_url(request, 'public_receipt_pdf', 'rec', matched_pay.id))
            secondary_label = "View Stamped Receipt PDF Online"
            doc_badge = "Official Receipt"
        elif inv_match:
            inv_obj = Invoice.objects.filter(invoice_number=inv_match.group(0)).first()
            if inv_obj:
                curr_symbol = symbols.get(inv_obj.currency, 'GHS')
                stamp_signature_path = get_invoice_stamp_asset(inv_obj, config)
                invoice_status_label = get_invoice_status_label(inv_obj)
                inv_pay_url = build_invoice_payment_url(request, inv_obj, config)
                template = get_template('invoices/pdf_template.html')
                html = template.render({
                    'invoice': inv_obj,
                    'logo_path': logo_path,
                    'watermark_path': watermark_path,
                    'stamp_signature_path': stamp_signature_path,
                    'invoice_status_label': invoice_status_label,
                    'config': config,
                    'generated_at': timezone.now(),
                    'user': request.user,
                    'currency_symbol': curr_symbol,
                    'exchange_rate': Decimal('1.0'),
                    'payment_instructions': inv_obj.payment_instructions,
                    'payment_url': inv_pay_url,
                    'payment_methods_display': get_invoice_payment_methods_display(inv_obj),
                    'payment_timeline': get_invoice_payment_timeline(inv_obj),
                    'accepted_methods_display': get_accepted_payment_methods_display(inv_obj, config, inv_pay_url),
                    **_get_invoice_dual_currency_metrics(inv_obj, config),
                    **get_brand_theme(config),
                })
                pdf_output = BytesIO()
                pisa.CreatePDF(html, dest=pdf_output, link_callback=link_callback)
                pdf_bytes = pdf_output.getvalue()
                attach_filename = f"Invoice_{inv_obj.invoice_number}.pdf"
                cta_url = _get_email_safe_url(inv_pay_url)
                cta_label = "Pay Invoice Online"
                secondary_url = _get_email_safe_url(build_public_pdf_url(request, 'public_invoice_pdf', 'inv', inv_obj.id))
                secondary_label = "View Stamped Invoice PDF Online"
                doc_badge = "Official Invoice"

        resend_paragraphs = [p.strip() for p in body.split('\n\n') if p.strip()]
        if cta_url and cta_url not in body:
            body = f"{body}\n\nPay Online (Mobile Money / Card): {cta_url}"
        if secondary_url and secondary_url not in body:
            body = f"{body}\nView Stamped PDF Online: {secondary_url}"

        email = _build_transactional_email(
            subject=subject,
            text_body=body,
            from_email=from_email,
            to_emails=[student.email],
            reply_to=[reply_email],
            connection=connection,
            config=config,
            sender_name=sender_name,
            heading=subject,
            intro_paragraphs=resend_paragraphs,
            cta_url=cta_url,
            cta_label=cta_label,
            secondary_url=secondary_url,
            secondary_label=secondary_label,
            doc_badge=doc_badge,
            entity_ref=f"resend-{log_entry.id}",
        )
        if pdf_bytes and attach_filename:
            email.attach(attach_filename, pdf_bytes, 'application/pdf')

        try:
            email.send(fail_silently=False)
            EmailLog.objects.create(
                student=student,
                subject=subject,
                message=body,
                email_type=log_entry.email_type,
                attachment_name=log_entry.attachment_name,
                status="Sent",
            )
            ActivityLog.objects.create(user=request.user, action=f"Resent email ({subject}) to {student.full_name}")
            messages.success(request, f"Resent '{subject}' to {student.email}!")
        except Exception as e:
            messages.error(request, f"Resend failed: {e}")
        return redirect('mailing_center')

    if request.GET.get('send_all') == 'true':
        pending = scope_queryset_for_tenant(Invoice.objects.filter(mail_sent=False), workspace, active_branch)
        sent_count = 0
        for inv in pending:
            if send_invoice_email(inv, request=request, user=request.user):
                inv.mail_sent = True
                inv.save()
                sent_count += 1
        messages.success(request, f"Batch complete. {sent_count} invoice(s) emailed to clients & business owner.")
        return redirect('mailing_center')

    send_id = request.GET.get('send_invoice')
    if send_id:
        invoice_to_send = get_object_or_404(
            scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
            id=send_id,
        )
        if send_invoice_email(invoice_to_send, request=request, user=request.user):
            invoice_to_send.mail_sent = True
            invoice_to_send.save()
            messages.success(request, f"Invoice emailed to {invoice_to_send.student.full_name} & business owner.")
        else:
            messages.error(request, "Failed to send email.")
        return redirect('mailing_center')

    pending_invoices = (
        scope_queryset_for_tenant(Invoice.objects.filter(mail_sent=False), workspace, active_branch)
        .select_related('student')
        .order_by('-date_created')
    )
    raw_logs = list(
        scope_queryset_for_tenant(
            EmailLog.objects.all(),
            workspace,
            active_branch,
            workspace_field='student__workspace',
            branch_field='student__branch',
        )
        .select_related('student')
        .order_by('-date_sent')
    )

    all_payments = (
        scope_queryset_for_tenant(
            Payment.objects.all(),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        )
        .select_related('invoice')
        .prefetch_related('invoice__items', 'invoice__payments')
    )
    payments_by_code = {
        p.receipt_number.upper(): p for p in all_payments if p.receipt_number
    }
    all_invoices = scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch).prefetch_related('items', 'payments')
    invoices_by_code = {
        inv.invoice_number.upper(): inv for inv in all_invoices if inv.invoice_number
    }

    for log in raw_logs:
        is_rec, can_resend, _, lock_reason = _resolve_receipt_log_clearance(
            log,
            payments_by_code=payments_by_code,
            invoices_by_code=invoices_by_code,
        )
        log.is_receipt_locked = bool(is_rec and not can_resend)
        log.receipt_lock_reason = lock_reason

    email_history = _CountableLogList(raw_logs)
    students = scope_queryset_for_tenant(Student.objects.all(), workspace, active_branch).order_by('full_name')
    all_currencies = ['GHS', 'USD', 'EUR', 'GBP']
    config = workspace
    due_reminders_count, cooldown_reminders_count = get_reminder_queue_counts(
        config=workspace,
        workspace=workspace,
        active_branch=active_branch,
    )

    whatsapp_logs = (
        scope_queryset_for_tenant(
            WhatsAppLog.objects.all(),
            workspace,
            active_branch,
            workspace_field='student__workspace',
            branch_field='student__branch',
        )
        .select_related('student', 'invoice', 'payment')[:20]
    )

    return render(request, 'invoices/mailing.html', {
        'pending_invoices': pending_invoices,
        'email_history': email_history,
        'whatsapp_logs': whatsapp_logs,
        'whatsapp_feature_live': is_whatsapp_live(workspace),
        'students': students,
        'all_currencies': all_currencies,
        'config': config,
        'due_reminders_count': due_reminders_count,
        'cooldown_reminders_count': cooldown_reminders_count,
    })


@login_required
@require_POST
def run_payment_reminders_view(request):
    """
    CSRF-protected manual trigger from Mailing Center to process all currently
    due payment reminders strictly inside THIS Business Vault.
    """
    workspace = get_request_workspace(request)
    result = process_due_payment_reminders(
        request=request,
        base_url=request.build_absolute_uri('/').rstrip('/'),
        actor=request.user,
        force_enabled=True,
        dry_run=False,
        workspace=workspace,
    )
    if result['sent'] > 0:
        messages.success(
            request,
            f"Dispatched {result['sent']} payment reminder(s) to both clients and your business inbox!"
        )
    elif result['failed'] > 0:
        messages.error(
            request,
            f"Attempted {result['due']} due reminder(s), but {result['failed']} failed to send. Check your terminal log."
        )
    elif result['in_cooldown'] > 0:
        messages.info(
            request,
            f"No reminders due right now ({result['in_cooldown']} unpaid invoice(s) currently in 2-day cool-down pause)."
        )
    else:
        messages.info(request, "All caught up! No unpaid invoices are due for a reminder right now.")

    return redirect('mailing_center')

@login_required
def delete_email_log(request, log_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    log = get_object_or_404(
        scope_queryset_for_tenant(
            EmailLog.objects.all(),
            workspace,
            active_branch,
            workspace_field='student__workspace',
            branch_field='student__branch',
        ),
        id=log_id,
    )
    if request.method == 'POST':
        log.delete()
        messages.success(request, "Email record deleted.")
    return redirect('mailing_center')

@login_required
def bulk_delete_invoices(request):
    if request.method == 'POST':
        workspace = get_request_workspace(request)
        active_branch, _, _ = get_effective_branch_scope(request, workspace)
        invoice_ids = request.POST.getlist('invoice_ids')
        if invoice_ids:
            selected_invoices = list(
                scope_queryset_for_tenant(Invoice.objects.filter(id__in=invoice_ids), workspace, active_branch)
                .prefetch_related('items', 'payments')
            )
            deletable = [inv for inv in selected_invoices if not is_invoice_cleared(inv)]
            locked = [inv for inv in selected_invoices if is_invoice_cleared(inv)]

            if deletable:
                from django.db import transaction

                deletable_ids = [inv.id for inv in deletable]
                invoice_numbers = [inv.invoice_number for inv in deletable]
                count = len(invoice_numbers)

                with transaction.atomic():
                    for d_inv in deletable:
                        old_qty = {}
                        for it in d_inv.items.all():
                            if it.inventory_item_id:
                                old_qty[it.inventory_item_id] = (
                                    old_qty.get(it.inventory_item_id, 0) + int(it.quantity or 0)
                                )
                        if old_qty:
                            sync_invoice_inventory_deductions(
                                d_inv,
                                old_qty_by_item_id=old_qty,
                                new_qty_by_item_id={},
                                user=request.user,
                            )
                    Invoice.objects.filter(id__in=deletable_ids).delete()

                details = ", ".join(invoice_numbers[:5])
                if count > 5:
                    details += "..."

                ActivityLog.objects.create(
                    user=request.user,
                    action=f"Bulk deleted {count} invoices: {details}"
                )
                messages.success(request, f"Successfully deleted {count} selected invoice(s).")

            if locked:
                messages.warning(
                    request,
                    f"Skipped {len(locked)} Paid in Full invoice(s) (read-only)."
                )
    return redirect('dashboard')

@login_required
def clear_all_logs(request):
    if request.method == 'POST':
        workspace = get_request_workspace(request)
        active_branch, _, _ = get_effective_branch_scope(request, workspace)
        scope_queryset_for_tenant(
            EmailLog.objects.all(),
            workspace,
            active_branch,
            workspace_field='student__workspace',
            branch_field='student__branch',
        ).delete()
        messages.success(request, "Mailing history cleared.")
    return redirect('mailing_center')

@login_required
def bulk_delete_students(request):
    if request.method == 'POST':
        workspace = get_request_workspace(request)
        active_branch, _, _ = get_effective_branch_scope(request, workspace)
        student_ids = request.POST.getlist('student_ids')
        if student_ids:
            scoped_students = scope_queryset_for_tenant(Student.objects.filter(id__in=student_ids), workspace, active_branch)
            count = scoped_students.count()
            scoped_students.delete()
            
            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                category='DELETE',
                action=f"Bulk deleted {count} users"
            )
            messages.success(request, f"Successfully deleted {count} users.")
        else:
            messages.warning(request, "No users were selected for deletion.")
            
    return redirect('student_list')

@login_required
def bulk_delete_logs(request):
    if request.method == 'POST':
        if not is_workspace_owner(request.user):
            return redirect('dashboard')
        workspace = get_request_workspace(request)
        log_ids = request.POST.getlist('log_ids')
        if log_ids:
            logs_to_delete = scope_queryset_by_workspace(ActivityLog.objects.filter(id__in=log_ids), workspace)
            count = logs_to_delete.count()
            logs_to_delete.delete()
            
            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                action=f"Bulk deleted {count} activity log entries."
            )
            
            messages.success(request, f"Successfully deleted {count} log entries.")
    return redirect('activity_log') # Redirect back to the pulse page

PORTAL_PASS_PLANS = {
    'INDIVIDUAL_30D': {
        'tier': 'INDIVIDUAL',
        'cycle': 'MONTHLY_PASS',
        'amount_ghs': Decimal('200.00'),
        'days': 30,
        'label': 'Individual 30-Day Mobile Money Pass (GH₵ 200 / 30 days)',
    },
    'CORPORATE_30D': {
        'tier': 'CORPORATE',
        'cycle': 'MONTHLY_PASS',
        'amount_ghs': Decimal('300.00'),
        'days': 30,
        'label': 'Corporate 30-Day Mobile Money Pass (GH₵ 300 / 30 days)',
    },
    'INDIVIDUAL_ANNUAL': {
        'tier': 'INDIVIDUAL',
        'cycle': 'ANNUAL',
        'amount_ghs': Decimal('2000.00'),
        'days': 365,
        'label': 'Individual Annual License (GH₵ 2,000 / year)',
    },
    'CORPORATE_ANNUAL': {
        'tier': 'CORPORATE',
        'cycle': 'ANNUAL',
        'amount_ghs': Decimal('3000.00'),
        'days': 365,
        'label': 'Corporate Annual License (GH₵ 3,000 / year)',
    },
}


@login_required
@require_POST
def portal_subscription_checkout_view(request):
    """
    Owner-only Paystack checkout for activating or extending a NanaBill license
    via either a self-renewing 30-Day Mobile Money Pass or an Annual License.
    """
    import uuid
    from decimal import ROUND_HALF_UP
    from django.urls import reverse
    from .models import PortalSubscriptionPayment

    workspace = get_request_workspace(request)
    if not workspace or not is_workspace_owner(request.user):
        return JsonResponse({'ok': False, 'message': 'Workspace Owner clearance is required to manage portal billing.'}, status=403)

    plan_code = (request.POST.get('plan_code') or 'INDIVIDUAL_30D').strip().upper()
    plan = PORTAL_PASS_PLANS.get(plan_code)
    if not plan:
        return JsonResponse({'ok': False, 'message': 'Invalid subscription plan selected.'}, status=400)

    platform_sk = (getattr(settings, 'PAYSTACK_SECRET_KEY', '') or os.getenv('PAYSTACK_SECRET_KEY', '') or '').strip()
    if not platform_sk:
        return JsonResponse({
            'ok': False,
            'message': 'Direct online license checkout is initializing. Message @Wolvatarr (+233 56 070 8067) to activate your 30-Day MoMo Pass immediately.',
        }, status=400)

    ref = f"NBPASS-W{workspace.id}-{uuid.uuid4().hex[:10].upper()}"
    payer_email = _extract_valid_email(workspace.institution_email) or _extract_valid_email(request.user.email) or 'billing@wolvatarr.com'
    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    verify_path = reverse('portal_subscription_verify')
    callback_url = f"{site_url}{verify_path}" if site_url else request.build_absolute_uri(verify_path)

    init_payload = {
        'email': payer_email,
        'amount': int((plan['amount_ghs'] * 100).to_integral_value(rounding=ROUND_HALF_UP)),
        'currency': 'GHS',
        'reference': ref,
        'callback_url': callback_url,
        'channels': ['mobile_money', 'card', 'bank_transfer'],
        'metadata': {
            'workspace_id': workspace.id,
            'plan_code': plan_code,
            'days_granted': plan['days'],
        },
    }
    resp = _paystack_api_request('POST', '/transaction/initialize', platform_sk, init_payload)
    auth_url = (resp.get('data') or {}).get('authorization_url') if resp.get('status') else None
    if not auth_url:
        return JsonResponse({'ok': False, 'message': resp.get('message') or 'Could not initialize Paystack checkout.'}, status=400)

    PortalSubscriptionPayment.objects.create(
        workspace=workspace,
        initiated_by=request.user,
        reference=ref,
        plan_code=plan_code,
        amount_ghs=plan['amount_ghs'],
        days_granted=plan['days'],
        status='PENDING',
    )
    return JsonResponse({'ok': True, 'authorization_url': auth_url, 'reference': ref})


@login_required
def portal_subscription_verify_view(request):
    """
    Verifies a completed 30-Day Mobile Money Pass or Annual License payment and
    extends the workspace's active license window atomically.
    """
    from urllib.parse import quote
    from django.db import transaction
    from .models import PortalSubscriptionPayment

    workspace = get_request_workspace(request)
    ref = (request.GET.get('reference') or request.GET.get('trxref') or '').strip()
    platform_sk = (getattr(settings, 'PAYSTACK_SECRET_KEY', '') or os.getenv('PAYSTACK_SECRET_KEY', '') or '').strip()

    if not workspace or not ref or not platform_sk:
        messages.error(request, "Could not verify license payment reference.")
        return redirect('team_management')

    verify_resp = _paystack_api_request('GET', f"/transaction/verify/{quote(ref)}", platform_sk)
    data = verify_resp.get('data') if (verify_resp.get('status') and isinstance(verify_resp.get('data'), dict)) else {}
    if (data.get('status') or '').lower() != 'success':
        PortalSubscriptionPayment.objects.filter(workspace=workspace, reference=ref, processed=False).update(status='FAILED')
        messages.error(request, "License payment was not completed.")
        return redirect('team_management')

    with transaction.atomic():
        sub_tx = (
            PortalSubscriptionPayment.objects.select_for_update()
            .filter(workspace=workspace, reference=ref)
            .first()
        )
        if not sub_tx:
            messages.error(request, "Subscription transaction not found for this workspace.")
            return redirect('team_management')
        if sub_tx.processed:
            messages.info(request, "This license pass has already been applied.")
            return redirect('team_management')

        plan = PORTAL_PASS_PLANS.get(sub_tx.plan_code) or PORTAL_PASS_PLANS['INDIVIDUAL_30D']
        now = timezone.now()
        base_dt = workspace.subscription_expires_at if (workspace.subscription_expires_at and workspace.subscription_expires_at > now) else now
        new_expiry = base_dt + timedelta(days=plan['days'])

        workspace.license_tier = plan['tier']
        workspace.subscription_cycle = plan['cycle']
        workspace.subscription_expires_at = new_expiry
        workspace.save(update_fields=['license_tier', 'subscription_cycle', 'subscription_expires_at'])

        sub_tx.channel = (data.get('channel') or 'mobile_money')[:50]
        sub_tx.status = 'SUCCESS'
        sub_tx.processed = True
        sub_tx.verified_at = now
        sub_tx.save()

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='FINANCE',
        action=f"Activated {plan['label']} (Valid through {new_expiry.strftime('%d %b %Y')})"[:255],
    )
    messages.success(request, f"{plan['label']} activated! Valid through {new_expiry.strftime('%d %b %Y')}.")
    return redirect('team_management')


@login_required
def compose_email(request, student_id=None):
    # Support both URL parameter and POST data for student_id
    if request.method == 'POST' and not student_id:
        student_id = request.POST.get('student_id')
        
    if not student_id:
        messages.error(request, "No student selected.")
        return redirect('mailing_center')

    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    student = get_object_or_404(
        scope_queryset_for_tenant(Student.objects.all(), workspace, active_branch),
        id=student_id,
    )
    config = workspace
    logo_path, watermark_path = get_brand_assets(config)

    if request.method == 'POST':
        subject = _sanitize_header_text(request.POST.get('subject'), fallback='Message from NanaBill')
        message_body = request.POST.get('message') or ''
        attach_type = request.POST.get('attachment_type')
        raw_cc = (request.POST.get('cc_email') or '').strip()
        clean_cc = _extract_valid_email(raw_cc) if raw_cc else ""
        if raw_cc and not clean_cc:
            messages.error(request, "Invalid CC email address provided.")
            return redirect('mailing_center')

        # NEW: Capture selected currency from the dropdown
        selected_currency = request.POST.get('currency', 'GHS')

        connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(config)

        cc_list = [clean_cc] if clean_cc else []
        log_type, attach_name = 'MANUAL', None
        attached_invoice = None
        pdf_bytes = None
        cta_url = ""
        cta_label = ""
        secondary_url = ""
        secondary_label = ""
        doc_badge = "Direct Message"
        symbols = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}
        curr_symbol = symbols.get(selected_currency, 'GHS')

        # Validation Logic for Invoices
        if attach_type == 'invoice':
            latest_inv = student.invoices.filter(currency=selected_currency).order_by('-date_created').first()
            if not latest_inv:
                messages.error(request, f"This student has no invoices in {selected_currency}.")
                return redirect('mailing_center')

            stamp_signature_path = get_invoice_stamp_asset(latest_inv, config)
            invoice_status_label = get_invoice_status_label(latest_inv)
            inv_pay_url = build_invoice_payment_url(request, latest_inv, config)
            template = get_template('invoices/pdf_template.html')
            html = template.render({
                'invoice': latest_inv,
                'logo_path': logo_path,
                'watermark_path': watermark_path,
                'stamp_signature_path': stamp_signature_path,
                'invoice_status_label': invoice_status_label,
                'config': config,
                'generated_at': timezone.now(),
                'user': request.user,
                'currency_symbol': curr_symbol,
                'exchange_rate': Decimal('1.0'),
                'payment_instructions': latest_inv.payment_instructions,
                'payment_url': inv_pay_url,
                'payment_methods_display': get_invoice_payment_methods_display(latest_inv),
                'payment_timeline': get_invoice_payment_timeline(latest_inv),
                'accepted_methods_display': get_accepted_payment_methods_display(latest_inv, config, inv_pay_url),
                **_get_invoice_dual_currency_metrics(latest_inv, config),
                **get_brand_theme(config),
            })
            pdf_output = BytesIO()
            pisa.CreatePDF(html, dest=pdf_output, link_callback=link_callback)
            pdf_bytes = pdf_output.getvalue()
            log_type, attach_name = 'INVOICE', f"Invoice_{latest_inv.invoice_number}.pdf"
            attached_invoice = latest_inv
            cta_url = _get_email_safe_url(inv_pay_url)
            cta_label = "Pay Invoice Online"
            secondary_url = _get_email_safe_url(build_public_pdf_url(request, 'public_invoice_pdf', 'inv', latest_inv.id))
            secondary_label = "View Stamped Invoice PDF Online"
            doc_badge = "Official Invoice"

        # Validation Logic for Receipts (Only Fully Cleared Invoices Eligible)
        elif attach_type == 'receipt':
            candidate_payments = (
                Payment.objects.filter(invoice__student=student, invoice__currency=selected_currency)
                .select_related('invoice')
                .prefetch_related('invoice__items', 'invoice__payments')
                .order_by('-date', '-id')
            )
            if not candidate_payments.exists():
                messages.error(request, f"This client has no payments recorded in {selected_currency}.")
                return redirect('mailing_center')

            latest_pay = next((p for p in candidate_payments if is_invoice_cleared(p.invoice)), None)
            if not latest_pay:
                messages.error(
                    request,
                    f"Receipt locked: {student.full_name} has no fully cleared invoices in {selected_currency} yet."
                )
                return redirect('mailing_center')

            pay_symbol = symbols.get(selected_currency, curr_symbol)
            stamp_signature_path = get_receipt_stamp_asset(latest_pay, latest_pay.invoice, config)
            template = get_template('invoices/receipt_pdf_template.html')
            html = template.render({
                'payment': latest_pay,
                'invoice': latest_pay.invoice,
                'logo_path': logo_path,
                'watermark_path': watermark_path,
                'stamp_signature_path': stamp_signature_path,
                'config': config,
                'generated_at': timezone.now(),
                'user': request.user,
                'currency_symbol': pay_symbol,
                'exchange_rate': Decimal('1.0'),
                'payment_methods_display': get_invoice_payment_methods_display(latest_pay.invoice, latest_pay),
                'payment_timeline': get_invoice_payment_timeline(latest_pay.invoice, latest_pay),
                **get_brand_theme(config),
            })
            pdf_output = BytesIO()
            pisa.CreatePDF(html, dest=pdf_output, link_callback=link_callback)
            pdf_bytes = pdf_output.getvalue()
            receipt_no = latest_pay.receipt_number or "N/A"
            log_type, attach_name = 'RECEIPT', f"Receipt_{receipt_no}.pdf"
            secondary_url = _get_email_safe_url(build_public_pdf_url(request, 'public_receipt_pdf', 'rec', latest_pay.id))
            secondary_label = "View Stamped Receipt PDF Online"
            doc_badge = "Official Receipt"

        compose_paragraphs = [p.strip() for p in message_body.split('\n\n') if p.strip()] or [message_body]
        plain_body = message_body
        if cta_url:
            plain_body = f"{plain_body}\n\nPay Online (Mobile Money / Card): {cta_url}"
        if secondary_url:
            plain_body = f"{plain_body}\nView Stamped PDF Online: {secondary_url}"

        email = _build_transactional_email(
            subject=subject,
            text_body=plain_body,
            from_email=from_email,
            to_emails=[student.email],
            cc=cc_list,
            reply_to=[reply_email],
            connection=connection,
            config=config,
            sender_name=sender_name,
            heading=subject,
            greeting=f"Hello {student.full_name},",
            intro_paragraphs=compose_paragraphs,
            cta_url=cta_url,
            cta_label=cta_label,
            secondary_url=secondary_url,
            secondary_label=secondary_label,
            doc_badge=doc_badge,
            entity_ref=f"manual-{student.id}-{int(timezone.now().timestamp())}",
        )
        if pdf_bytes and attach_name:
            email.attach(attach_name, pdf_bytes, 'application/pdf')

        try:
            email.send()
            if attached_invoice and not attached_invoice.mail_sent:
                attached_invoice.mail_sent = True
                attached_invoice.save(update_fields=['mail_sent'])
            EmailLog.objects.create(
                student=student, 
                subject=subject, 
                message=message_body, 
                email_type=log_type, 
                attachment_name=attach_name, 
                status="Sent"
            )
            ActivityLog.objects.create(user=request.user, action=f"Sent Custom Email to {student.full_name}")
            messages.success(request, f"Email sent successfully to {student.email}.")
        except Exception as e:
            messages.error(request, f"Failed to send email: {e}")
        return redirect('mailing_center')
        
    return render(request, 'invoices/compose_email.html', {'student': student})

@login_required
def send_invoice_pdf_email(request, invoice_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    invoice = get_object_or_404(
        scope_queryset_for_tenant(Invoice.objects.all(), workspace, active_branch),
        id=invoice_id,
    )
    if not invoice.student or not invoice.student.email:
        messages.error(request, "Client has no email address.")
        if request.META.get('HTTP_SEC_FETCH_DEST') == 'empty':
            return HttpResponse("Client has no email address.", status=400)
        return redirect('mailing_center')

    if dispatch_stamped_invoice_email(invoice, request=request, user=request.user, notify_owner=True):
        messages.success(
            request,
            f"Invoice #{invoice.invoice_number} PDF sent to {invoice.student.email} & business owner!"
        )
    else:
        messages.error(request, f"Failed to send Invoice #{invoice.invoice_number} email.")
        if request.META.get('HTTP_SEC_FETCH_DEST') == 'empty':
            return HttpResponse("Email dispatch failed.", status=500)

    return redirect('mailing_center')

@login_required
def send_receipt_pdf_email(request, payment_id):
    workspace = get_request_workspace(request)
    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    payment = get_object_or_404(
        scope_queryset_for_tenant(
            Payment.objects.all(),
            workspace,
            active_branch,
            workspace_field='invoice__workspace',
            branch_field='invoice__branch',
        ),
        id=payment_id,
    )
    if not payment.invoice or not payment.invoice.student or not payment.invoice.student.email:
        messages.error(request, "Client email not found.")
        if request.META.get('HTTP_SEC_FETCH_DEST') == 'empty':
            return HttpResponse("Client email not found.", status=400)
        return redirect('mailing_center')

    if not is_invoice_cleared(payment.invoice):
        messages.warning(
            request,
            f"Receipt locked: Invoice #{payment.invoice.invoice_number} must be cleared in full before sending a receipt."
        )
        if request.META.get('HTTP_SEC_FETCH_DEST') == 'empty':
            return HttpResponse("Invoice not yet cleared in full.", status=403)
        return redirect('mailing_center')

    receipt_no = payment.receipt_number or "N/A"
    if dispatch_stamped_receipt_email(
        payment,
        request=request,
        user=request.user,
        source_label="Manual Dispatch",
        notify_owner=True,
    ):
        messages.success(
            request,
            f"Official Receipt #{receipt_no} PDF sent to {payment.invoice.student.email} & business owner!"
        )
    else:
        messages.error(request, f"Failed to send Official Receipt #{receipt_no} email.")
        if request.META.get('HTTP_SEC_FETCH_DEST') == 'empty':
            return HttpResponse("Receipt email dispatch failed.", status=500)

    return redirect('mailing_center')


@login_required
def export_report_pdf(request):
    from .ai_reports_engine import (
        AI_LEGAL_DISCLAIMER,
        build_annual_financial_intelligence,
        render_annual_pdf_charts,
    )

    if not can_view_reports(request.user):
        messages.error(request, "Access restricted: Executive Report exports are blocked for your login.")
        return redirect('dashboard')
    workspace = get_request_workspace(request)
    config = workspace
    logo_path, watermark_path = get_brand_assets(config)

    raw_currency = (request.GET.get('currency') or 'GHS').strip().upper()
    selected_currency = raw_currency if raw_currency in REPORT_ALLOWED_CURRENCIES else 'GHS'

    raw_period = (request.GET.get('period') or 'all').strip().lower()
    selected_period = raw_period if raw_period in REPORT_PERIOD_LABELS else 'all'

    raw_fy = (request.GET.get('fy') or '').strip()
    selected_fy = int(raw_fy) if raw_fy.isdigit() else timezone.localdate().year

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    matrix, _ = _build_executive_reports_matrix(
        currencies=(selected_currency,),
        periods=(selected_period,),
        workspace=workspace,
        active_branch=active_branch,
    )
    report = matrix[selected_currency][selected_period]
    report['velocity_days_abs'] = abs(float(report.get('velocity_days') or 0))

    annual = build_annual_financial_intelligence(
        workspace=workspace,
        currency=selected_currency,
        fiscal_year=selected_fy,
        active_branch=active_branch,
        user=request.user,
    )
    charts = render_annual_pdf_charts(annual, config)

    sig_path = None
    if config and getattr(config, 'signature', None):
        try:
            if config.signature.path and os.path.isfile(config.signature.path):
                sig_path = os.path.abspath(config.signature.path)
        except Exception:
            sig_path = None

    branch_slug = f"{active_branch.code}_" if active_branch else ""
    context = {
        'report': report,
        'annual': annual,
        'income_statement': annual['income_statement'],
        'quarterly': annual['quarterly'],
        'audit_position': annual['audit_position'],
        'yoy': annual['yoy'],
        'ai_diagnostics': annual['ai_diagnostics'],
        'ai_disclaimer': AI_LEGAL_DISCLAIMER,
        'branch_ranking': annual['branch_ranking'],
        'monthly_chart_path': charts['monthly_chart_path'],
        'aging_chart_path': charts['aging_chart_path'],
        'signature_path': sig_path,
        'selected_fy': selected_fy,
        'total_billed': annual['total_billed'],
        'total_collected': annual['total_collected'],
        'outstanding': annual['outstanding_total'],
        'efficiency': annual['efficiency'],
        'top_clients': annual['top_clients'],
        'service_stats': annual['service_stats'],
        'payment_modes': annual['payment_modes'],
        'paystack_summary': annual['paystack_summary'],
        'aging_buckets': annual['aging'],
        'config': config,
        'logo_path': logo_path,
        'watermark_path': watermark_path,
        'generated_at': timezone.now(),
        'user': request.user,
        'selected_currency': selected_currency,
        'selected_period_label': f"FY {selected_fy} Annual Statement",
        **get_brand_theme(config),
    }

    filename = f"Annual_Financial_Report_{branch_slug}FY{selected_fy}_{selected_currency}_{timezone.localdate()}.pdf"
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'

    template = get_template('invoices/report_pdf_template.html')
    html = template.render(context)
    pisa_status = pisa.CreatePDF(html, dest=response, link_callback=link_callback)

    if pisa_status.err:
        return HttpResponse('Error generating Report PDF', status=500)
    return response

## --- CORRECTED ACTIVITY LOG VIEW ---
@login_required
def activity_log_view(request):
    if not is_workspace_owner(request.user):
        messages.error(request, "Sorry you do not have clearance to view this page, visit the dashboard to see all activity logs.")
        return redirect('dashboard')

    workspace = get_request_workspace(request)

    # 1. Capture and clean the query
    query = request.GET.get('q', '').strip()
    
    # 2. Start with the Business Vault-isolated queryset
    activities_list = (
        scope_queryset_by_workspace(ActivityLog.objects.all(), workspace)
        .select_related('user')
        .order_by('-timestamp')
    )

    # 3. Apply Filtering Logic
    if query:
        # Basic Text Filters (User, Email, Action)
        filters = Q(user__username__icontains=query) | \
                  Q(user__first_name__icontains=query) | \
                  Q(user__last_name__icontains=query) | \
                  Q(user__email__icontains=query) | \
                  Q(action__icontains=query)

        # Month Filtering (e.g., "March")
        month_names = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
        if query.lower() in month_names:
            filters |= Q(timestamp__month=month_names[query.lower()])

        # Day of Week Filtering (e.g., "Monday")
        day_names = {name.lower(): i for i, name in enumerate(calendar.day_name) if name}
        if query.lower() in day_names:
            django_day = (list(calendar.day_name).index(query.capitalize()) + 2) % 7
            if django_day == 0: django_day = 7
            filters |= Q(timestamp__week_day=django_day)

        # Numeric Filtering (Year, Day of Month, or Hour)
        if query.isdigit():
            val = int(query)
            if 1 <= val <= 31: 
                filters |= Q(timestamp__day=val)
            if 2000 <= val <= 2100: 
                filters |= Q(timestamp__year=val)
            if 0 <= val <= 23: 
                filters |= Q(timestamp__hour=val)

        # Apply all filters at once
        activities_list = activities_list.filter(filters).distinct()

    # 4. Pagination
    paginator = Paginator(activities_list, 20)
    page_number = request.GET.get('page')
    activities = paginator.get_page(page_number)
    
    # 5. Return with search context
    return render(request, 'invoices/activity_log.html', {
        'activities': activities,
        'query': query,
        'results_count': activities_list.count() # Useful for the UI
    })

@require_POST
def wai_tamper_beacon(request):
    """
    Site-wide CSRF-protected telemetry receiver for Wolvatarr Active Intercept.
    Applies equally to all visitors (logged in or logged out) on every page,
    logging tamper attempts to ActivityLog and escalating an IP lockout after
    3 confirmed triggers inside 10 minutes.
    """
    from django.contrib.auth.models import User
    from django.core.cache import cache
    from .middleware import (
        is_active_intercept_enabled,
        get_wai_client_ip,
        hash_wai_identifier,
        record_wai_strike,
    )

    if not is_active_intercept_enabled():
        return JsonResponse({'ok': True})

    raw_ip = get_wai_client_ip(request)
    is_local_dev = bool(getattr(settings, 'DEBUG', False) and raw_ip in ('127.0.0.1', '::1', 'localhost'))

    reason = re.sub(r'[^a-zA-Z0-9_-]+', '', str(request.POST.get('reason') or 'tamper'))[:40] or 'tamper'
    path = re.sub(r'[\r\n]+', '', str(request.POST.get('path') or '/'))[:140]
    ip_hash = hash_wai_identifier(raw_ip, 'ip')

    if not is_local_dev:
        # Escalate IP ban after 3 confirmed tamper triggers inside 10 minutes (site-wide, all users & guests)
        window_key = f"wai_client_tamper_{ip_hash}"
        tamper_hits = int(cache.get(window_key) or 0) + 1
        cache.set(window_key, tamper_hits, timeout=600)

        record_wai_strike(
            ip_hash,
            reason=f"client_{reason}",
            path=path,
            escalate_ban=(tamper_hits >= 3),
        )

    is_authed = bool(request.user and request.user.is_authenticated)
    log_user = request.user if is_authed else User.objects.filter(is_superuser=True).order_by('id').first()
    actor_tag = request.user.username if is_authed else "Anonymous Visitor"

    if log_user:
        ActivityLog.objects.create(
            user=log_user,
            category='AUTH',
            action=f"Wolvatarr Intercept [{actor_tag}] flagged {reason} on {path}"[:255],
            ip_address=raw_ip if raw_ip != 'unknown' else None,
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )

    return JsonResponse({'ok': True})


@login_required
def two_factor_setup_view(request):
    """
    Database-backed, rate-limited 2FA TOTP pairing view.
    Eliminates SessionWizardView key desyncs and labels Google Authenticator / Authy
    with the active business/NanaBill brand name instead of localhost:8000.
    """
    import base64
    from urllib.parse import quote
    import qrcode
    import django_otp
    from django.core.cache import cache
    from django_otp.plugins.otp_totp.models import TOTPDevice

    # Already paired? Send straight to 2FA management profile
    if TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
        return redirect('two_factor:profile')

    config = get_request_workspace(request) or SystemConfiguration.objects.order_by('id').first()
    issuer_name = _sanitize_header_text(
        (config.institution_name if config and config.institution_name else None)
        or getattr(settings, 'OTP_TOTP_ISSUER', 'NanaBill'),
        fallback='NanaBill',
    )[:60]

    # Allow user to intentionally rotate an unconfirmed key via ?reset=1
    if request.GET.get('reset') == '1':
        TOTPDevice.objects.filter(user=request.user, confirmed=False).delete()
        return redirect('two_factor:setup')

    device = TOTPDevice.objects.filter(user=request.user, confirmed=False).order_by('-id').first()
    if not device:
        device = TOTPDevice.objects.create(
            user=request.user,
            name='default',
            confirmed=False,
            step=30,
            digits=6,
            tolerance=1,
        )

    error_message = ""
    if request.method == 'POST':
        rate_key = f"nb_2fa_setup_fail_{request.user.id}"
        fails = int(cache.get(rate_key) or 0)
        if fails >= 5:
            error_message = "Too many invalid attempts. Please wait 10 minutes before trying again."
        else:
            raw_token = request.POST.get('token') or ''
            clean_token = re.sub(r'\D+', '', raw_token)

            if len(clean_token) != 6:
                error_message = "Please enter a valid 6-digit code from your authenticator app."
            else:
                # Allow +/- 60s drift during initial pairing to auto-calibrate phone offset
                device.tolerance = 2
                if device.verify_token(clean_token):
                    device.confirmed = True
                    device.tolerance = int(getattr(settings, 'OTP_TOTP_TOLERANCE', 1))
                    device.save(update_fields=['confirmed', 'tolerance', 'drift', 'last_t'])
                    TOTPDevice.objects.filter(user=request.user, confirmed=False).exclude(pk=device.pk).delete()
                    cache.delete(rate_key)

                    # Mark current session OTP-verified immediately
                    try:
                        django_otp.login(request, device)
                    except Exception:
                        pass

                    ActivityLog.objects.create(
                        user=request.user,
                        category='AUTH',
                        action="Enabled Two-Factor Authentication (2FA) via Authenticator App",
                    )
                    return redirect('two_factor:setup_complete')
                else:
                    cache.set(rate_key, fails + 1, timeout=600)
                    error_message = "Code did not match. Wait for a fresh 6-digit code in your app and try again."

    secret_b32 = base64.b32encode(device.bin_key).decode('ascii').rstrip('=')
    label = f"{quote(issuer_name)}:{quote(request.user.username)}"
    otpauth_uri = (
        f"otpauth://totp/{label}"
        f"?secret={secret_b32}"
        f"&issuer={quote(issuer_name)}"
        f"&algorithm=SHA1&digits=6&period=30"
    )

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=7,
        border=3,
    )
    qr.add_data(otpauth_uri)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#000000", back_color="#FFFFFF")
    qr_buf = BytesIO()
    qr_img.save(qr_buf, format='PNG')
    qr_data_uri = "data:image/png;base64," + base64.b64encode(qr_buf.getvalue()).decode('ascii')

    return render(request, 'two_factor/core/setup.html', {
        'qr_data_uri': qr_data_uri,
        'secret_key': secret_b32,
        'issuer_name': issuer_name,
        'error_message': error_message,
    })


# Keep this helper at the very bottom
def get_daisy_alert_class(level):
    if level == messages.SUCCESS: return "alert-success"
    if level == messages.ERROR: return "alert-error"
    if level == messages.WARNING: return "alert-warning"
    return "alert-info"

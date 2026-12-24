import base64
import hashlib
import json
import os
import re
import time as time_mod
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from types import SimpleNamespace

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from PIL import Image, ImageDraw, ImageEnhance
from xhtml2pdf import pisa

from .models import QuickDocument
from .views import (
    _enhance_signature_ink_clarity,
    _ensure_contrast,
    _extract_valid_email,
    _fit_stamp_text,
    _get_hashed_client_ip,
    _hex_to_rgb,
    _load_stamp_font,
    _normalize_hex,
    _paystack_api_request,
    _sanitize_header_text,
    get_brand_theme,
    link_callback,
)

ALLOWED_CURRENCIES = ('GHS', 'USD', 'EUR', 'GBP')
CURRENCY_SYMBOLS = {'GHS': 'GHS', 'USD': '$', 'EUR': '€', 'GBP': '£'}
ALLOWED_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp'}
MAX_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MB hard cap
SIGNING_SALT = 'nanabill-quick-doc-v1'


def _get_quick_doc_price():
    try:
        val = Decimal(str(getattr(settings, 'QUICK_DOC_PRICE_GHS', '20.00') or '20.00')).quantize(Decimal('0.01'))
        if val > Decimal('0.00'):
            return val
    except Exception:
        pass
    return Decimal('20.00')


def _get_platform_paystack_keys():
    pk = (getattr(settings, 'PLATFORM_PAYSTACK_PUBLIC_KEY', '') or '').strip()
    sk = (getattr(settings, 'PLATFORM_PAYSTACK_SECRET_KEY', '') or '').strip()
    return pk, sk


def _clean_text(raw, fallback='', max_len=160):
    cleaned = re.sub(r'[\x00-\x1f\x7f<>]+', ' ', str(raw or ''))
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    return (cleaned or fallback)[:max_len]


def _parse_money(raw, fallback=Decimal('0.00')):
    try:
        val = Decimal(str(raw or '').replace(',', '').strip())
        if not val.is_finite() or val < Decimal('0.00'):
            return fallback
        return val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except Exception:
        return fallback


def _parse_iso_date(raw, fallback=None):
    txt = str(raw or '').strip()[:10]
    try:
        return datetime.strptime(txt, '%Y-%m-%d').date()
    except ValueError:
        return fallback or timezone.localdate()


def _sanitize_uploaded_image_to_png_bytes(uploaded_file, max_side=900):
    """
    Validates, strips metadata, and re-encodes an uploaded logo or signature
    strictly in RAM (BytesIO). Returns PNG bytes or None.
    """
    if not uploaded_file:
        return None
    if getattr(uploaded_file, 'size', 0) <= 0 or uploaded_file.size > MAX_IMAGE_BYTES:
        raise ValueError('Image must be 2 MB or smaller.')

    name = (uploaded_file.name or '').lower()
    ext = os.path.splitext(name)[1]
    if ext not in ALLOWED_IMAGE_EXTS:
        raise ValueError('Only PNG, JPG, or WEBP images are allowed.')

    raw = uploaded_file.read()
    try:
        with Image.open(BytesIO(raw)) as verify_img:
            verify_img.verify()
        with Image.open(BytesIO(raw)) as img:
            rgba = img.convert('RGBA')
            rgba.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            buf = BytesIO()
            rgba.save(buf, format='PNG', optimize=True)
            return buf.getvalue()
    except Exception as exc:
        raise ValueError('Invalid or corrupted image file.') from exc


def _sanitize_signature_data_url_to_png_bytes(data_url):
    raw = str(data_url or '').strip()
    if not raw or not raw.startswith('data:image/png;base64,'):
        return None
    b64 = raw.split(',', 1)[1].strip()
    if len(b64) > 3 * 1024 * 1024:
        raise ValueError('Signature image is too large.')
    try:
        decoded = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise ValueError('Invalid signature image data.') from exc
    if len(decoded) > MAX_IMAGE_BYTES:
        raise ValueError('Signature image must be 2 MB or smaller.')
    try:
        with Image.open(BytesIO(decoded)) as verify_img:
            verify_img.verify()
        with Image.open(BytesIO(decoded)) as img:
            rgba = img.convert('RGBA')
            rgba.thumbnail((1200, 500), Image.Resampling.LANCZOS)
            bbox = rgba.getbbox()
            if bbox:
                rgba = rgba.crop(bbox)
            buf = BytesIO()
            rgba.save(buf, format='PNG', optimize=True)
            return buf.getvalue()
    except Exception as exc:
        raise ValueError('Invalid on-screen signature image.') from exc


def _bytes_to_data_uri(png_bytes):
    if not png_bytes:
        return None
    return 'data:image/png;base64,' + base64.b64encode(png_bytes).decode('ascii')


def _build_quick_watermark_data_uri(logo_png_bytes=None, is_sample=False):
    """
    Generates an A4/A5-proportioned PNG watermark strictly in RAM.
    When is_sample=True, stamps a bold diagonal 'SAMPLE — PAY GH₵ 20 TO UNLOCK' overlay.
    """
    cw, ch = 1200, 1697
    canvas = Image.new('RGBA', (cw, ch), (255, 255, 255, 255))

    if logo_png_bytes:
        try:
            with Image.open(BytesIO(logo_png_bytes)) as src:
                logo = src.convert('RGBA')
                target_w = 780
                aspect = logo.height / float(logo.width or 1)
                target_h = int(target_w * aspect)
                if target_h > 920:
                    target_h = 920
                    target_w = int(target_h / (aspect or 1))
                logo = logo.resize((target_w, target_h), Image.Resampling.LANCZOS)
                r, g, b, a = logo.split()
                a = a.point(lambda p: int(p * 0.075))
                faint = Image.merge('RGBA', (r, g, b, a))
                canvas.alpha_composite(faint, ((cw - target_w) // 2, (ch - target_h) // 2))
        except Exception:
            pass

    if is_sample:
        overlay = Image.new('RGBA', (cw, ch), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font_big = _load_stamp_font(62, bold=True)
        font_sub = _load_stamp_font(28, bold=True)
        label = 'SAMPLE • UNPAID PREVIEW'
        sub = 'PAY GH₵ 20 ON NANABILL TO UNLOCK CLEAN PDF'
        for y_pos in (320, 840, 1360):
            bbox = draw.textbbox((0, 0), label, font=font_big)
            tw = bbox[2] - bbox[0]
            draw.text(((cw - tw) // 2, y_pos), label, font=font_big, fill=(185, 28, 28, 62))
            sb = draw.textbbox((0, 0), sub, font=font_sub)
            sw = sb[2] - sb[0]
            draw.text(((cw - sw) // 2, y_pos + 74), sub, font=font_sub, fill=(0, 33, 71, 52))
        rotated = overlay.rotate(28, resample=Image.Resampling.BICUBIC, expand=False)
        canvas.alpha_composite(rotated)

    out = BytesIO()
    canvas.convert('RGB').save(out, format='PNG', optimize=True)
    return _bytes_to_data_uri(out.getvalue())


def _build_quick_stamp_data_uri(data, sig_png_bytes=None):
    """
    Renders the exact same 1200x430 tilted rubber stamp + clarity-boosted
    Authorized Signature block used by subscribed NanaBill portals, purely in RAM.
    """
    config = SimpleNamespace(
        institution_name=data['business_name'],
        primary_color=data['primary_color'],
        secondary_color=data['secondary_color'],
    )
    theme = get_brand_theme(config)
    primary_rgb = _hex_to_rgb(theme['brand_primary_ink'], (0, 33, 71))
    secondary_rgb = _hex_to_rgb(_ensure_contrast(theme['brand_secondary'], '#FFFFFF', 4.0), (158, 114, 30))

    inst_name = data['business_name'].upper()
    is_receipt = data['doc_type'] == 'RECEIPT'
    status_label = 'PAID' if is_receipt else data['invoice_status']
    is_overdue = (status_label == 'OVERDUE')
    is_partial = (status_label == 'PARTIALLY PAID')
    is_fully_paid = (status_label == 'PAID')

    if is_receipt:
        meta_line = f"{data['issue_date_label'].upper()}  •  {data['doc_number'].upper()}"
    else:
        meta_line = f"DUE {data['due_date_label'].upper()}  •  #{data['doc_number'].upper()}"

    sw, sh = 560, 232
    stamp = Image.new('RGBA', (sw, sh), (255, 255, 255, 0))
    sdraw = ImageDraw.Draw(stamp)

    p_ink = primary_rgb + (232,)
    s_ink = secondary_rgb + (235,)
    crimson_fill = (185, 28, 28, 242)

    sdraw.rounded_rectangle((6, 6, sw - 6, sh - 6), radius=14, outline=p_ink, width=7)
    sdraw.rounded_rectangle((19, 19, sw - 19, sh - 19), radius=8, outline=s_ink, width=3)

    top_text, top_font = _fit_stamp_text(sdraw, inst_name, sw - 76, start_size=26, min_size=14, bold=True)
    tb = sdraw.textbbox((0, 0), top_text, font=top_font)
    sdraw.text(((sw - (tb[2] - tb[0])) // 2 - tb[0], 45 - (tb[3] - tb[1]) // 2 - tb[1]), top_text, font=top_font, fill=p_ink)

    sdraw.line((32, 74, sw - 32, 74), fill=s_ink, width=2)

    if is_overdue:
        sdraw.rounded_rectangle((36, 86, sw - 36, 152), radius=8, fill=crimson_fill)
        status_text, status_font = _fit_stamp_text(sdraw, status_label, sw - 96, start_size=48, min_size=24, bold=True)
        sb = sdraw.textbbox((0, 0), status_text, font=status_font)
        sdraw.text(((sw - (sb[2] - sb[0])) // 2 - sb[0], 119 - (sb[3] - sb[1]) // 2 - sb[1]), status_text, font=status_font, fill=(255, 255, 255, 255))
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
            start_size=54 if is_fully_paid else (42 if is_partial else 52),
            min_size=24,
            bold=True,
        )
        sb = sdraw.textbbox((0, 0), status_text, font=status_font)
        sdraw.text(((sw - (sb[2] - sb[0])) // 2 - sb[0], 119 - (sb[3] - sb[1]) // 2 - sb[1]), status_text, font=status_font, fill=p_ink)

    sdraw.line((32, 164, sw - 32, 164), fill=s_ink, width=2)

    bot_text, bot_font = _fit_stamp_text(sdraw, meta_line, sw - 76, start_size=20, min_size=13, bold=True)
    bb = sdraw.textbbox((0, 0), bot_text, font=bot_font)
    sdraw.text(((sw - (bb[2] - bb[0])) // 2 - bb[0], 188 - (bb[3] - bb[1]) // 2 - bb[1]), bot_text, font=bot_font, fill=p_ink)

    stamp_rot = stamp.rotate(6.5, resample=Image.Resampling.BICUBIC, expand=True)

    cw, ch = 1200, 430
    canvas = Image.new('RGBA', (cw, ch), (255, 255, 255, 0))
    cdraw = ImageDraw.Draw(canvas)

    stamp_y = max(12, ch - stamp_rot.height - 28)
    canvas.alpha_composite(stamp_rot, (16, stamp_y))

    line_x1, line_x2, line_y = 530, 1180, 344
    cdraw.line((line_x1, line_y, line_x2, line_y), fill=primary_rgb + (235,), width=3)

    sig_center_x = (line_x1 + line_x2) // 2
    lbl_font = _load_stamp_font(22, bold=True)
    lbl_text = 'AUTHORIZED SIGNATURE'
    lb = cdraw.textbbox((0, 0), lbl_text, font=lbl_font)
    cdraw.text((sig_center_x - (lb[2] - lb[0]) // 2 - lb[0], line_y + 14 - lb[1]), lbl_text, font=lbl_font, fill=primary_rgb + (245,))

    sub_text, sub_font = _fit_stamp_text(cdraw, f"OFFICIAL SEAL • {inst_name}", (line_x2 - line_x1), start_size=15, min_size=11, bold=False)
    sb2 = cdraw.textbbox((0, 0), sub_text, font=sub_font)
    cdraw.text((sig_center_x - (sb2[2] - sb2[0]) // 2 - sb2[0], line_y + 44 - sb2[1]), sub_text, font=sub_font, fill=(71, 85, 105, 235))

    sig_scale_val = max(0.50, min(3.50, float(data.get('sig_scale') or 1.00)))
    sig_off_x = max(-250, min(250, int(data.get('sig_offset_x') or 0)))
    sig_off_y = max(-180, min(180, int(data.get('sig_offset_y') or 0)))

    if sig_png_bytes:
        try:
            with Image.open(BytesIO(sig_png_bytes)) as raw_sig:
                sig_img = _enhance_signature_ink_clarity(raw_sig)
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
        except Exception:
            pass

    out = BytesIO()
    canvas.save(out, format='PNG', optimize=True)
    return _bytes_to_data_uri(out.getvalue())


def _compute_tax_breakdown(raw_sub, scheme, mode, custom_label, custom_rate, tin):
    if scheme == 'GH_VAT_2026' and raw_sub > Decimal('0.00'):
        if mode == 'INCLUSIVE':
            base = (raw_sub / Decimal('1.20')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            nhil = (base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            getfund = (base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            vat = max(Decimal('0.00'), raw_sub - base - nhil - getfund).quantize(Decimal('0.01'))
            grand = raw_sub
        else:
            base = raw_sub
            nhil = (base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            getfund = (base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            vat = (base * Decimal('0.15')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            grand = base + nhil + getfund + vat
        return {
            'has_tax': True, 'scheme': 'GH_VAT_2026', 'mode': mode, 'seller_tin': tin,
            'subtotal_excl_tax': base, 'nhil_amount': nhil, 'getfund_amount': getfund, 'vat_amount': vat,
            'custom_label': '', 'custom_rate': Decimal('0.00'), 'custom_amount': Decimal('0.00'),
            'tax_total': nhil + getfund + vat, 'grand_total': grand,
        }

    if scheme == 'CUSTOM' and raw_sub > Decimal('0.00') and custom_rate > Decimal('0.00'):
        rate_dec = custom_rate / Decimal('100')
        if mode == 'INCLUSIVE':
            base = (raw_sub / (Decimal('1.00') + rate_dec)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            c_amt = max(Decimal('0.00'), raw_sub - base).quantize(Decimal('0.01'))
            grand = raw_sub
        else:
            base = raw_sub
            c_amt = (base * rate_dec).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            grand = base + c_amt
        return {
            'has_tax': True, 'scheme': 'CUSTOM', 'mode': mode, 'seller_tin': tin,
            'subtotal_excl_tax': base, 'nhil_amount': Decimal('0.00'), 'getfund_amount': Decimal('0.00'),
            'vat_amount': Decimal('0.00'), 'custom_label': custom_label, 'custom_rate': custom_rate,
            'custom_amount': c_amt, 'tax_total': c_amt, 'grand_total': grand,
        }

    return {
        'has_tax': False, 'scheme': 'EXEMPT', 'mode': mode, 'seller_tin': tin,
        'subtotal_excl_tax': raw_sub, 'nhil_amount': Decimal('0.00'), 'getfund_amount': Decimal('0.00'),
        'vat_amount': Decimal('0.00'), 'custom_label': '', 'custom_rate': Decimal('0.00'),
        'custom_amount': Decimal('0.00'), 'tax_total': Decimal('0.00'), 'grand_total': raw_sub,
    }


def _parse_quick_form_payload(request):
    doc_type = 'RECEIPT' if (request.POST.get('doc_type') or '').upper() == 'RECEIPT' else 'INVOICE'
    business_name = _clean_text(request.POST.get('business_name'), max_len=120)
    if len(business_name) < 2:
        raise ValueError('Please enter your Business Name.')

    business_email = _extract_valid_email(request.POST.get('business_email'))
    business_address = _clean_text(request.POST.get('business_address'), max_len=240)
    seller_tin = re.sub(r'[^A-Za-z0-9\-/]+', '', (request.POST.get('tax_id_number') or '').strip()).upper()[:50]

    primary_color = _normalize_hex(request.POST.get('primary_color'), '#002147')
    secondary_color = _normalize_hex(request.POST.get('secondary_color'), '#D4AF37')

    client_name = _clean_text(request.POST.get('client_name'), max_len=140)
    if len(client_name) < 2:
        raise ValueError('Please enter the Client / Customer Name.')

    client_email = _extract_valid_email(request.POST.get('client_email'))
    client_location = _clean_text(request.POST.get('client_location'), max_len=160)
    client_role = _clean_text(request.POST.get('client_role'), max_len=120)

    curr = (request.POST.get('currency') or 'GHS').strip().upper()
    currency = curr if curr in ALLOWED_CURRENCIES else 'GHS'

    issue_date = _parse_iso_date(request.POST.get('issue_date'))
    due_date = _parse_iso_date(request.POST.get('due_date'), fallback=issue_date + timedelta(days=7))

    prefix = ''.join(w[0].upper() for w in business_name.replace('-', ' ').split() if w)[:3] or 'INV'
    default_num = f"{prefix}-R{uuid.uuid4().hex[:5].upper()}" if doc_type == 'RECEIPT' else f"{prefix}-{uuid.uuid4().hex[:6].upper()}"
    doc_number = re.sub(r'[^A-Za-z0-9\-]+', '', (request.POST.get('doc_number') or '').strip()).upper()[:36] or default_num
    doc_title = _clean_text(request.POST.get('doc_title'), fallback='Services Rendered' if doc_type == 'RECEIPT' else 'Statement of Account', max_len=80)
    payment_method = _clean_text(request.POST.get('payment_method'), fallback='Mobile Money (MoMo)', max_len=60)
    payment_ref = _clean_text(request.POST.get('payment_reference'), fallback=f"REF-{uuid.uuid4().hex[:6].upper()}", max_len=60)
    payment_instructions = _clean_text(request.POST.get('payment_instructions'), max_len=360)

    tax_scheme = (request.POST.get('tax_scheme') or 'EXEMPT').strip().upper()
    if tax_scheme not in ('EXEMPT', 'GH_VAT_2026', 'CUSTOM'):
        tax_scheme = 'EXEMPT'
    tax_mode = 'INCLUSIVE' if (request.POST.get('tax_mode') or '').upper() == 'INCLUSIVE' else 'EXCLUSIVE'
    custom_tax_label = _clean_text(request.POST.get('custom_tax_label'), fallback='VAT / Levy', max_len=40)
    custom_tax_rate = min(Decimal('50.00'), _parse_money(request.POST.get('custom_tax_rate')))

    # Parse dynamic line items (cap at 25 items)
    descs = request.POST.getlist('item_description[]')
    qtys = request.POST.getlist('item_qty[]')
    rates = request.POST.getlist('item_rate[]')
    items = []
    for idx in range(min(25, len(descs))):
        d = _clean_text(descs[idx], max_len=180)
        if not d:
            continue
        try:
            q = max(1, min(100000, int(qtys[idx])))
        except (IndexError, TypeError, ValueError):
            q = 1
        r = _parse_money(rates[idx] if idx < len(rates) else '0')
        items.append({'description': d, 'quantity': q, 'rate': str(r)})

    if doc_type == 'INVOICE' and not items:
        raise ValueError('Please add at least one line item.')
    if doc_type == 'RECEIPT' and not items:
        paid_fallback = _parse_money(request.POST.get('amount_paid'))
        if paid_fallback <= Decimal('0.00'):
            raise ValueError('Please enter a valid Amount Paid for this receipt.')
        items.append({'description': doc_title, 'quantity': 1, 'rate': str(paid_fallback)})

    raw_sub = sum((Decimal(i['rate']) * i['quantity'] for i in items), Decimal('0.00')).quantize(Decimal('0.01'))
    tax_info = _compute_tax_breakdown(raw_sub, tax_scheme, tax_mode, custom_tax_label, custom_tax_rate, seller_tin)
    grand_total = tax_info['grand_total']

    amount_paid = _parse_money(request.POST.get('amount_paid'))
    if doc_type == 'RECEIPT':
        if amount_paid <= Decimal('0.00'):
            amount_paid = grand_total
        amount_paid = min(amount_paid, grand_total)
    else:
        amount_paid = min(amount_paid, grand_total)

    balance_due = max(Decimal('0.00'), grand_total - amount_paid).quantize(Decimal('0.01'))
    if grand_total > Decimal('0.00') and balance_due <= Decimal('0.00'):
        inv_status = 'PAID'
    elif due_date < timezone.localdate():
        inv_status = 'OVERDUE'
    elif amount_paid > Decimal('0.00'):
        inv_status = 'PARTIALLY PAID'
    else:
        inv_status = 'ISSUED'

    logo_bytes = _sanitize_uploaded_image_to_png_bytes(request.FILES.get('logo'), max_side=800)
    sig_bytes = _sanitize_signature_data_url_to_png_bytes(request.POST.get('signature_data_url'))
    if not sig_bytes and request.FILES.get('signature_file'):
        sig_bytes = _sanitize_uploaded_image_to_png_bytes(request.FILES.get('signature_file'), max_side=1000)

    try:
        sig_scale = max(0.50, min(3.50, float(request.POST.get('sig_scale') or 1.00)))
    except (TypeError, ValueError):
        sig_scale = 1.00
    try:
        sig_offset_x = max(-250, min(250, int(float(request.POST.get('sig_offset_x') or 0))))
    except (TypeError, ValueError):
        sig_offset_x = 0
    try:
        sig_offset_y = max(-180, min(180, int(float(request.POST.get('sig_offset_y') or 0))))
    except (TypeError, ValueError):
        sig_offset_y = 0

    payload = {
        'doc_type': doc_type,
        'business_name': business_name,
        'business_email': business_email,
        'business_address': business_address,
        'seller_tin': seller_tin,
        'primary_color': primary_color,
        'secondary_color': secondary_color,
        'client_name': client_name,
        'client_email': client_email,
        'client_location': client_location,
        'client_role': client_role,
        'currency': currency,
        'issue_date': issue_date.isoformat(),
        'issue_date_label': issue_date.strftime('%d %b %Y'),
        'due_date': due_date.isoformat(),
        'due_date_label': due_date.strftime('%d %b %Y'),
        'doc_number': doc_number,
        'doc_title': doc_title,
        'payment_method': payment_method,
        'payment_reference': payment_ref,
        'payment_instructions': payment_instructions,
        'tax_scheme': tax_scheme,
        'tax_mode': tax_mode,
        'custom_tax_label': custom_tax_label,
        'custom_tax_rate': str(custom_tax_rate),
        'items': items,
        'amount_paid': str(amount_paid),
        'balance_due': str(balance_due),
        'grand_total': str(grand_total),
        'invoice_status': inv_status,
        'issued_by': _clean_text(request.POST.get('issued_by'), fallback=business_name, max_len=80),
        'sig_scale': round(sig_scale, 2),
        'sig_offset_x': sig_offset_x,
        'sig_offset_y': sig_offset_y,
    }
    return payload, logo_bytes, sig_bytes


def _render_quick_pdf_bytes(data, logo_png_bytes=None, sig_png_bytes=None, is_sample=False):
    """
    Renders the exact subscribed-tier Invoice (pdf_template.html) or Receipt
    (receipt_pdf_template.html) PDF entirely in memory.
    """
    config = SimpleNamespace(
        institution_name=data['business_name'],
        institution_email=data['business_email'],
        institution_address=data['business_address'],
        tax_id_number=data['seller_tin'],
        primary_color=data['primary_color'],
        secondary_color=data['secondary_color'],
    )
    items_objs = [
        SimpleNamespace(
            description=it['description'],
            quantity=int(it['quantity']),
            rate=Decimal(it['rate']),
            total=(Decimal(it['rate']) * int(it['quantity'])).quantize(Decimal('0.01')),
        )
        for it in data['items']
    ]
    raw_sub = sum((it.total for it in items_objs), Decimal('0.00')).quantize(Decimal('0.01'))
    tax_breakdown = _compute_tax_breakdown(
        raw_sub,
        data['tax_scheme'],
        data['tax_mode'],
        data['custom_tax_label'],
        Decimal(data['custom_tax_rate']),
        data['seller_tin'],
    )
    issue_dt = _parse_iso_date(data['issue_date'])
    due_dt = _parse_iso_date(data['due_date'])
    amount_paid = Decimal(data['amount_paid'])
    balance_due = Decimal(data['balance_due'])
    grand_total = tax_breakdown['grand_total']

    student_obj = SimpleNamespace(
        full_name=data['client_name'],
        program=data['client_role'],
        location=data['client_location'],
        email=data['client_email'],
        index_number=f"QUICK-{data['doc_number'][-6:]}" if len(data['doc_number']) >= 6 else 'QUICK',
    )
    invoice_obj = SimpleNamespace(
        invoice_number=data['doc_number'],
        invoice_type=data['doc_title'],
        student=student_obj,
        date_created=issue_dt,
        due_date=due_dt,
        currency=data['currency'],
        items=SimpleNamespace(all=lambda: items_objs),
        application_fee=Decimal('0.00'),
        tuition_fee=Decimal('0.00'),
        grand_total=grand_total,
        total_paid=amount_paid,
        balance_due=balance_due,
        is_paid=(data['invoice_status'] == 'PAID'),
        account_name='',
    )
    timeline = []
    if amount_paid > Decimal('0.00'):
        timeline.append({
            'day_time': issue_dt.strftime('%a, %d %b %Y'),
            'method': data['payment_method'],
            'currency': data['currency'],
            'amount_fmt': f"{amount_paid:,.2f}",
        })

    logo_path = _bytes_to_data_uri(logo_png_bytes)
    watermark_path = _build_quick_watermark_data_uri(logo_png_bytes, is_sample=is_sample)
    stamp_signature_path = _build_quick_stamp_data_uri(data, sig_png_bytes=sig_png_bytes)
    user_obj = SimpleNamespace(
        username=data.get('issued_by') or data['business_name'],
        get_full_name=lambda: data.get('issued_by') or data['business_name'],
    )

    common = {
        'invoice': invoice_obj,
        'logo_path': logo_path,
        'watermark_path': watermark_path,
        'stamp_signature_path': stamp_signature_path,
        'config': config,
        'generated_at': timezone.now(),
        'user': user_obj,
        'exchange_rate': Decimal('1.0'),
        'currency_symbol': CURRENCY_SYMBOLS.get(data['currency'], data['currency']),
        'payment_methods_display': data['payment_method'] if amount_paid > 0 else '',
        'payment_timeline': timeline,
        'tax_breakdown': tax_breakdown,
        **get_brand_theme(config),
    }

    if data['doc_type'] == 'RECEIPT':
        payment_obj = SimpleNamespace(
            receipt_number=data['doc_number'],
            date=issue_dt,
            reference=data['payment_reference'],
            amount=amount_paid,
            get_method_display=lambda: data['payment_method'],
        )
        html = get_template('invoices/receipt_pdf_template.html').render({**common, 'payment': payment_obj})
    else:
        html = get_template('invoices/pdf_template.html').render({
            **common,
            'invoice_status_label': data['invoice_status'],
            'payment_instructions': data['payment_instructions'],
            'payment_url': '',  # Online Paystack link is strictly reserved for subscribers
            'accepted_methods_display': 'Mobile Money (MoMo) • Bank Transfer • Cash',
            'is_foreign_currency': False,
        })

    out = BytesIO()
    status = pisa.CreatePDF(html, dest=out, link_callback=link_callback)
    if status.err:
        raise RuntimeError('PDF rendering failed.')
    return out.getvalue()


def _check_rate_limit(request, bucket, max_hits, window_seconds):
    ip_hash = _get_hashed_client_ip(request)
    key = f"nb_qdoc_{bucket}_{ip_hash}"
    hits = int(cache.get(key) or 0)
    if hits >= max_hits:
        return False, ip_hash
    cache.set(key, hits + 1, timeout=window_seconds)
    return True, ip_hash


def quick_generator_view(request):
    pk, sk = _get_platform_paystack_keys()
    return render(request, 'invoices/quick_generator.html', {
        'quick_price_ghs': _get_quick_doc_price(),
        'max_downloads': int(getattr(settings, 'QUICK_DOC_MAX_DOWNLOADS', 2)),
        'window_minutes': int(getattr(settings, 'QUICK_DOC_DOWNLOAD_WINDOW_MINUTES', 30)),
        'platform_paystack_ready': bool(pk and sk),
        'today_iso': timezone.localdate().isoformat(),
        'due_iso': (timezone.localdate() + timedelta(days=7)).isoformat(),
    })


@require_POST
def quick_preview_pdf_view(request):
    if (request.POST.get('website_url') or '').strip():
        return HttpResponse('Blocked.', status=403)
    ok_rate, _ = _check_rate_limit(request, 'preview', max_hits=12, window_seconds=300)
    if not ok_rate:
        return HttpResponse('Too many preview requests. Please wait a few minutes and try again.', status=429)

    try:
        payload, logo_bytes, sig_bytes = _parse_quick_form_payload(request)
        pdf_bytes = _render_quick_pdf_bytes(payload, logo_png_bytes=logo_bytes, sig_png_bytes=sig_bytes, is_sample=True)
    except ValueError as err:
        return HttpResponse(str(err), status=400)
    except Exception:
        return HttpResponse('Could not generate preview PDF right now.', status=500)

    resp = HttpResponse(pdf_bytes, content_type='application/pdf')
    resp['Content-Disposition'] = 'inline; filename="NanaBill_Sample_Preview.pdf"'
    resp['Cache-Control'] = 'no-store'
    resp['X-Content-Type-Options'] = 'nosniff'
    return resp


@require_POST
def quick_checkout_view(request):
    if (request.POST.get('website_url') or '').strip():
        return JsonResponse({'ok': False, 'message': 'Blocked.'}, status=403)

    ok_rate, ip_hash = _check_rate_limit(request, 'checkout', max_hits=10, window_seconds=600)
    if not ok_rate:
        return JsonResponse({'ok': False, 'message': 'Too many checkout attempts. Please wait a few minutes.'}, status=429)

    pk, sk = _get_platform_paystack_keys()
    if not pk or not sk:
        return JsonResponse({'ok': False, 'message': 'Fast document checkout is temporarily unavailable. Please try again soon.'}, status=503)

    payer_email = _extract_valid_email(request.POST.get('payer_email') or request.POST.get('business_email'))
    if not payer_email:
        return JsonResponse({'ok': False, 'message': 'Please enter a valid email address for your Paystack receipt.'}, status=400)

    try:
        payload, logo_bytes, sig_bytes = _parse_quick_form_payload(request)
    except ValueError as err:
        return JsonResponse({'ok': False, 'message': str(err)}, status=400)

    price_ghs = _get_quick_doc_price()
    q_ref = f"QDOC-{uuid.uuid4().hex[:12].upper()}"
    ps_ref = f"NB-QDOC-{uuid.uuid4().hex[:12].upper()}"
    max_dl = int(getattr(settings, 'QUICK_DOC_MAX_DOWNLOADS', 2))

    qdoc = QuickDocument.objects.create(
        reference=q_ref,
        doc_type=payload['doc_type'],
        doc_number=payload['doc_number'],
        currency=payload['currency'],
        payload_json=json.dumps(payload),
        logo_png=logo_bytes,
        signature_png=sig_bytes,
        amount_ghs=price_ghs,
        paystack_reference=ps_ref,
        payer_email=payer_email,
        status='PENDING',
        max_downloads=max_dl,
        ip_hash=ip_hash,
    )

    site_url = (getattr(settings, 'SITE_URL', '') or '').strip().rstrip('/')
    verify_path = reverse('quick_verify')
    if getattr(settings, 'DEBUG', False):
        callback_url = request.build_absolute_uri(verify_path)
    else:
        callback_url = f"{site_url}{verify_path}" if site_url else request.build_absolute_uri(verify_path)

    init_payload = {
        'email': payer_email,
        'amount': int((price_ghs * 100).to_integral_value(rounding=ROUND_HALF_UP)),
        'currency': 'GHS',
        'reference': ps_ref,
        'callback_url': callback_url,
        'channels': ['mobile_money', 'card', 'bank', 'bank_transfer'],
        'metadata': {
            'quick_doc_ref': qdoc.reference,
            'doc_type': qdoc.doc_type,
            'business_name': payload['business_name'],
        },
    }
    resp = _paystack_api_request('POST', '/transaction/initialize', sk, init_payload)
    auth_url = (resp.get('data') or {}).get('authorization_url') if resp.get('status') else None
    if not auth_url:
        qdoc.status = 'FAILED'
        qdoc.save(update_fields=['status'])
        return JsonResponse({'ok': False, 'message': resp.get('message') or 'Could not reach Paystack right now.'}, status=502)

    return JsonResponse({'ok': True, 'authorization_url': auth_url})


def quick_verify_view(request):
    ps_ref = (request.GET.get('reference') or request.GET.get('trxref') or '').strip()
    if not ps_ref:
        return redirect(f"{reverse('quick_generator')}?error=cancelled")

    _, sk = _get_platform_paystack_keys()
    if not sk:
        return redirect(f"{reverse('quick_generator')}?error=unavailable")

    qdoc = QuickDocument.objects.filter(paystack_reference=ps_ref).first()
    if not qdoc:
        return redirect(f"{reverse('quick_generator')}?error=not_found")

    window_mins = int(getattr(settings, 'QUICK_DOC_DOWNLOAD_WINDOW_MINUTES', 30))
    if qdoc.status != 'PAID':
        verify = _paystack_api_request('GET', f"/transaction/verify/{ps_ref}", sk)
        data = verify.get('data') if verify.get('status') else None
        paid_pesewas = int((data or {}).get('amount') or 0)
        expected_pesewas = int((qdoc.amount_ghs * 100).to_integral_value(rounding=ROUND_HALF_UP))
        if not data or (data.get('status') or '').lower() != 'success' or paid_pesewas < expected_pesewas:
            QuickDocument.objects.filter(pk=qdoc.pk, status='PENDING').update(status='FAILED')
            return redirect(f"{reverse('quick_generator')}?error=unpaid")

        with transaction.atomic():
            locked = QuickDocument.objects.select_for_update().filter(pk=qdoc.pk).first()
            if locked and locked.status != 'PAID':
                now = timezone.now()
                locked.status = 'PAID'
                locked.paid_at = now
                locked.expires_at = now + timedelta(minutes=window_mins)
                locked.save(update_fields=['status', 'paid_at', 'expires_at'])

    token = signing.dumps({'r': qdoc.reference}, salt=SIGNING_SALT)
    return redirect(reverse('quick_ready', kwargs={'token': token}))


def _load_paid_quick_doc_from_token(token):
    try:
        payload = signing.loads(token, salt=SIGNING_SALT, max_age=60 * 60 * 24)
    except Exception:
        return None
    ref = payload.get('r')
    if not ref:
        return None
    return QuickDocument.objects.filter(reference=ref, status='PAID').first()


def quick_ready_view(request, token):
    qdoc = _load_paid_quick_doc_from_token(token)
    if not qdoc:
        return HttpResponse('Invalid or expired download link.', status=403)
    data = json.loads(qdoc.payload_json or '{}')
    return render(request, 'invoices/quick_ready.html', {
        'qdoc': qdoc,
        'token': token,
        'business_name': data.get('business_name', 'Your Business'),
        'doc_number': qdoc.doc_number,
        'doc_type_label': 'Official Payment Receipt' if qdoc.doc_type == 'RECEIPT' else 'Official Invoice',
        'price_ghs': qdoc.amount_ghs,
        'downloads_remaining': qdoc.downloads_remaining,
        'expires_at': qdoc.expires_at,
    })


def quick_download_pdf_view(request, token):
    with transaction.atomic():
        qdoc_lookup = _load_paid_quick_doc_from_token(token)
        if not qdoc_lookup:
            return HttpResponse('Invalid or expired download link.', status=403)

        qdoc = QuickDocument.objects.select_for_update().filter(pk=qdoc_lookup.pk).first()
        if not qdoc or not qdoc.is_download_active:
            return HttpResponse('This download link has expired or reached its 2-download limit.', status=410)

        data = json.loads(qdoc.payload_json or '{}')
        logo_bytes = bytes(qdoc.logo_png) if qdoc.logo_png else None
        sig_bytes = bytes(qdoc.signature_png) if qdoc.signature_png else None
        pdf_bytes = _render_quick_pdf_bytes(data, logo_png_bytes=logo_bytes, sig_png_bytes=sig_bytes, is_sample=False)

        qdoc.download_count = int(qdoc.download_count or 0) + 1
        # Wipe raw uploaded image binaries once the final allowed download completes
        if qdoc.download_count >= int(qdoc.max_downloads or 2):
            qdoc.logo_png = None
            qdoc.signature_png = None
            qdoc.save(update_fields=['download_count', 'logo_png', 'signature_png'])
        else:
            qdoc.save(update_fields=['download_count'])

    prefix = 'Receipt' if qdoc.doc_type == 'RECEIPT' else 'Invoice'
    safe_no = re.sub(r'[^A-Za-z0-9\-_]+', '_', qdoc.doc_number or qdoc.reference)
    resp = HttpResponse(pdf_bytes, content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="{prefix}_{safe_no}.pdf"'
    resp['Cache-Control'] = 'no-store'
    resp['X-Content-Type-Options'] = 'nosniff'
    return resp
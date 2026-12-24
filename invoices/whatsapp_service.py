import base64
import hashlib
import hmac
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import SystemConfiguration, WhatsAppLog


STATUS_RANK = {
    'QUEUED': 0,
    'SENT': 1,
    'DELIVERED': 2,
    'READ': 3,
    'FAILED': 4,
}


def is_whatsapp_live(config=None):
    """
    Pure Bring-Your-Own (BYO) Meta Cloud API readiness check.
    - When `config` is passed: True ONLY if this Business Vault has connected its own
      Meta Phone Number ID and Fernet-encrypted Permanent Access Token.
    - When `config` is None: True (BYO WhatsApp API is globally available to configure per vault).
    """
    if config is not None:
        return bool(getattr(config, 'has_byo_whatsapp_keys', False))
    return True


def _get_fernet_cipher(purpose_salt=b"nanabill-whatsapp-token-v1:"):
    """
    Returns an authenticated Fernet cipher derived from WHATSAPP_TOKEN_ENCRYPTION_KEY
    or Django's SECRET_KEY with a dedicated purpose salt. Fails closed if cryptography is absent.
    """
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError(
            "The 'cryptography' package is required to encrypt WhatsApp API credentials. "
            "Install it with: pip install cryptography"
        ) from exc

    explicit_key = (getattr(settings, 'WHATSAPP_TOKEN_ENCRYPTION_KEY', '') or '').strip()
    if explicit_key and purpose_salt == b"nanabill-whatsapp-token-v1:":
        return Fernet(explicit_key.encode('utf-8'))

    base_material = (explicit_key or getattr(settings, 'SECRET_KEY', '') or '').encode('utf-8')
    if not base_material:
        raise RuntimeError("DJANGO_SECRET_KEY must be set to encrypt WhatsApp credentials.")

    derived_32 = hashlib.sha256(purpose_salt + base_material).digest()
    fernet_key = base64.urlsafe_b64encode(derived_32)
    return Fernet(fernet_key)


def encrypt_whatsapp_token(raw_token):
    token = (raw_token or '').strip()
    if not token:
        return None
    cipher = _get_fernet_cipher(b"nanabill-whatsapp-token-v1:")
    return cipher.encrypt(token.encode('utf-8')).decode('utf-8')


def decrypt_whatsapp_token(encrypted_token):
    blob = (encrypted_token or '').strip()
    if not blob:
        return ""
    try:
        cipher = _get_fernet_cipher(b"nanabill-whatsapp-token-v1:")
        return cipher.decrypt(blob.encode('utf-8')).decode('utf-8')
    except Exception:
        return ""


def encrypt_whatsapp_app_secret(raw_secret):
    secret = (raw_secret or '').strip()
    if not secret:
        return None
    cipher = _get_fernet_cipher(b"nanabill-whatsapp-app-secret-v1:")
    return cipher.encrypt(secret.encode('utf-8')).decode('utf-8')


def decrypt_whatsapp_app_secret(encrypted_secret):
    blob = (encrypted_secret or '').strip()
    if not blob:
        return ""
    try:
        cipher = _get_fernet_cipher(b"nanabill-whatsapp-app-secret-v1:")
        return cipher.decrypt(blob.encode('utf-8')).decode('utf-8')
    except Exception:
        return ""


def mask_whatsapp_credential(raw_value, prefix_len=4):
    clean = (raw_value or '').strip()
    if len(clean) < 8:
        return ''
    return f"{clean[:prefix_len]}••••{clean[-4:]}"


def sanitize_meta_template_name(raw_name, fallback):
    clean = re.sub(r'[^a-z0-9_]+', '_', str(raw_name or '').strip().lower()).strip('_')
    return (clean or fallback)[:100]


def get_vault_whatsapp_templates(config):
    return {
        'invoice': sanitize_meta_template_name(
            getattr(config, 'whatsapp_template_invoice', '') if config else '',
            getattr(settings, 'WHATSAPP_TEMPLATE_INVOICE', 'invoice_issued'),
        ),
        'partial': sanitize_meta_template_name(
            getattr(config, 'whatsapp_template_partial', '') if config else '',
            getattr(settings, 'WHATSAPP_TEMPLATE_PARTIAL', 'installment_update'),
        ),
        'receipt': sanitize_meta_template_name(
            getattr(config, 'whatsapp_template_receipt', '') if config else '',
            getattr(settings, 'WHATSAPP_TEMPLATE_RECEIPT', 'official_receipt'),
        ),
        'reminder': sanitize_meta_template_name(
            getattr(config, 'whatsapp_template_reminder', '') if config else '',
            getattr(settings, 'WHATSAPP_TEMPLATE_REMINDER', 'payment_reminder'),
        ),
        'language': (
            (getattr(config, 'whatsapp_template_language', '') if config else '').strip()
            or getattr(settings, 'WHATSAPP_TEMPLATE_LANGUAGE', 'en_US')
        )[:20],
    }


def _scrub_secret_from_error(raw_err, secret_val):
    msg = str(raw_err or '')
    sec = (secret_val or '').strip()
    if sec:
        msg = msg.replace(sec, '***')
    return msg


def _meta_graph_get(path, access_token):
    api_ver = getattr(settings, 'WHATSAPP_GRAPH_API_VERSION', 'v26.0')
    timeout = int(getattr(settings, 'WHATSAPP_API_TIMEOUT', 20))
    url = f"https://graph.facebook.com/{api_ver}/{path.lstrip('/')}"
    req = urllib.request.Request(
        url,
        method='GET',
        headers={
            'Authorization': f'Bearer {access_token}',
            'Accept': 'application/json',
            'User-Agent': 'NanaBill-WhatsApp-Engine/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode('utf-8')), ""
    except urllib.error.HTTPError as http_err:
        try:
            err_json = json.loads(http_err.read().decode('utf-8'))
            err_msg = err_json.get('error', {}).get('message') or f"Meta HTTP {http_err.code}"
        except Exception:
            err_msg = f"Meta HTTP {http_err.code}"
        return False, {}, _scrub_secret_from_error(err_msg, access_token)
    except Exception as exc:
        return False, {}, _scrub_secret_from_error(exc, access_token)


def _meta_graph_post_json(path, access_token, payload=None):
    api_ver = getattr(settings, 'WHATSAPP_GRAPH_API_VERSION', 'v26.0')
    timeout = int(getattr(settings, 'WHATSAPP_API_TIMEOUT', 20))
    url = f"https://graph.facebook.com/{api_ver}/{path.lstrip('/')}"
    data_bytes = json.dumps(payload).encode('utf-8') if payload is not None else b'{}'
    req = urllib.request.Request(
        url,
        data=data_bytes,
        method='POST',
        headers={
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'NanaBill-WhatsApp-Engine/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode('utf-8')), ""
    except urllib.error.HTTPError as http_err:
        try:
            err_json = json.loads(http_err.read().decode('utf-8'))
            err_obj = err_json.get('error') or {}
            err_msg = (
                err_obj.get('error_user_msg')
                or err_obj.get('message')
                or f"Meta HTTP {http_err.code}"
            )
        except Exception:
            err_msg = f"Meta HTTP {http_err.code}"
        return False, {}, _scrub_secret_from_error(err_msg, access_token)
    except Exception as exc:
        return False, {}, _scrub_secret_from_error(exc, access_token)


def _meta_discover_app_and_waba(access_token):
    """
    Auto-discovers the Meta App ID and WABA ID associated with a System User Access Token
    using read-only /app and /debug_token calls so business owners never hunt for App IDs.
    """
    app_id = ''
    waba_id = ''

    app_ok, app_data, _ = _meta_graph_get("app?fields=id", access_token)
    if app_ok and app_data.get('id'):
        app_id = re.sub(r'[^0-9]+', '', str(app_data.get('id')))

    q_tok = urllib.parse.quote(access_token, safe='')
    dbg_ok, dbg_data, _ = _meta_graph_get(f"debug_token?input_token={q_tok}", access_token)
    if dbg_ok and isinstance(dbg_data.get('data'), dict):
        d = dbg_data['data']
        if not app_id and d.get('app_id'):
            app_id = re.sub(r'[^0-9]+', '', str(d.get('app_id')))
        for scope_entry in d.get('granular_scopes') or []:
            scope_name = str(scope_entry.get('scope') or '')
            if scope_name in ('whatsapp_business_management', 'whatsapp_business_messaging'):
                targets = scope_entry.get('target_ids') or []
                for tid in targets:
                    clean_tid = re.sub(r'[^0-9]+', '', str(tid))
                    if clean_tid:
                        waba_id = clean_tid
                        break
            if waba_id:
                break

    return app_id, waba_id


def _build_minimal_sample_pdf_bytes():
    """
    Builds a tiny, standards-compliant 1-page PDF in RAM solely for Meta's
    template-creation DOCUMENT header sample (zero disk writes, zero PII).
    """
    stream = b"BT /F1 12 Tf 48 720 Td (Official Billing Document Sample) Tj ET"
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode('ascii')
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_start = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode('ascii'))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode('ascii'))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n".encode('ascii')
    )
    return bytes(out)


def _meta_upload_template_sample_pdf(app_id, access_token):
    """
    Uses Meta's 2-step Resumable Upload API to generate the `header_handle`
    required when programmatically creating Utility templates with a PDF DOCUMENT header.
    """
    clean_app_id = re.sub(r'[^0-9]+', '', str(app_id or '').strip())
    if not clean_app_id:
        return False, "", "Could not resolve Meta App ID from this access token."

    sample_pdf = _build_minimal_sample_pdf_bytes()
    api_ver = getattr(settings, 'WHATSAPP_GRAPH_API_VERSION', 'v26.0')
    timeout = int(getattr(settings, 'WHATSAPP_API_TIMEOUT', 20))

    # Step 1: Create upload session
    qs = urllib.parse.urlencode({
        'file_name': 'official_document_sample.pdf',
        'file_length': str(len(sample_pdf)),
        'file_type': 'application/pdf',
    })
    sess_ok, sess_data, sess_err = _meta_graph_post_json(
        f"{clean_app_id}/uploads?{qs}",
        access_token,
        payload={},
    )
    upload_id = (sess_data.get('id') or '').strip() if sess_ok else ''
    if not upload_id:
        return False, "", f"Could not start Meta sample PDF upload session: {sess_err}"

    # Step 2: Upload raw PDF bytes to obtain the header handle (`h`)
    upload_url = f"https://graph.facebook.com/{api_ver}/{upload_id.lstrip('/')}"
    req = urllib.request.Request(
        upload_url,
        data=sample_pdf,
        method='POST',
        headers={
            'Authorization': f'OAuth {access_token}',
            'file_offset': '0',
            'Content-Type': 'application/pdf',
            'Accept': 'application/json',
            'User-Agent': 'NanaBill-WhatsApp-Engine/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            up_data = json.loads(resp.read().decode('utf-8'))
        handle = (up_data.get('h') or '').strip()
        if handle:
            return True, handle, ""
        return False, "", "Meta Resumable Upload returned no header handle."
    except urllib.error.HTTPError as http_err:
        try:
            err_json = json.loads(http_err.read().decode('utf-8'))
            err_msg = err_json.get('error', {}).get('message') or f"Meta Upload HTTP {http_err.code}"
        except Exception:
            err_msg = f"Meta Upload HTTP {http_err.code}"
        return False, "", _scrub_secret_from_error(err_msg, access_token)
    except Exception as exc:
        return False, "", _scrub_secret_from_error(exc, access_token)


def _is_public_https_callback(url):
    clean = (url or '').strip()
    if not clean.startswith('https://'):
        return False
    try:
        host = (urllib.parse.urlparse(clean).hostname or '').lower()
    except Exception:
        return False
    if not host or host in ('localhost', '127.0.0.1', '0.0.0.0', '::1') or host.endswith('.local'):
        return False
    if re.match(r'^\d{1,3}(?:\.\d{1,3}){3}$', host):
        return False
    return True


def _get_public_pay_button_base_url():
    """
    Returns a validated public HTTPS SITE_URL base (e.g. 'https://nanabill.com')
    for Meta dynamic URL buttons, or '' if missing, localhost, raw IP, or non-HTTPS.
    """
    raw_site = (getattr(settings, 'SITE_URL', '') or '').strip().rstrip('/')
    if not _is_public_https_callback(raw_site):
        return ""
    parsed = urllib.parse.urlparse(raw_site)
    if parsed.scheme.lower() != 'https' or not parsed.netloc:
        return ""
    clean_path = parsed.path.rstrip('/')
    return f"https://{parsed.netloc}{clean_path}"


def _inspect_meta_url_button(components, tpl_key, pay_btn_flag):
    """
    Inspects a Meta template's components list for a dynamic HTTPS URL button at index 0.
    Returns (has_url_btn, url_is_dynamic, url_is_https, button_state).
    """
    has_url_btn = False
    url_is_dynamic = False
    url_is_https = False
    for comp in components or []:
        if str(comp.get('type') or '').upper() != 'BUTTONS':
            continue
        buttons = comp.get('buttons') or []
        if buttons and isinstance(buttons[0], dict):
            b0 = buttons[0]
            if str(b0.get('type') or '').upper() == 'URL':
                raw_btn_url = str(b0.get('url') or '').strip()
                has_url_btn = True
                url_is_dynamic = '{{1}}' in raw_btn_url
                url_is_https = raw_btn_url.lower().startswith('https://')
                break

    button_state = 'none'
    if tpl_key != 'receipt':
        if has_url_btn and url_is_dynamic and url_is_https:
            button_state = 'ok' if pay_btn_flag else 'flag_off'
        elif has_url_btn and not url_is_dynamic:
            button_state = 'static'
        elif has_url_btn and not url_is_https:
            button_state = 'non_https'
        else:
            button_state = 'missing_while_flag_on' if pay_btn_flag else 'missing'
    return has_url_btn, url_is_dynamic, url_is_https, button_state


def subscribe_waba_webhook(waba_id, access_token, callback_url="", verify_token=""):
    """
    Subscribes the Business Vault's WABA to Meta webhook events via
    POST /{waba_id}/subscribed_apps. Automatically sends per-vault
    override_callback_uri + verify_token when running on a live HTTPS domain.
    """
    clean_waba = re.sub(r'[^0-9]+', '', str(waba_id or '').strip())
    clean_tok = (access_token or '').strip()
    if not clean_waba or len(clean_tok) < 20:
        return False, "WABA ID and Access Token are required to subscribe webhooks."

    if _is_public_https_callback(callback_url) and (verify_token or '').strip():
        ov_ok, _, ov_err = _meta_graph_post_json(
            f"{clean_waba}/subscribed_apps",
            clean_tok,
            payload={
                'override_callback_uri': callback_url.strip(),
                'verify_token': verify_token.strip(),
            },
        )
        if ov_ok:
            return True, "Webhook subscribed & pointed directly to your private vault URL."
        # Graceful fallback to standard app-level subscription if Meta rejects override
        base_ok, _, base_err = _meta_graph_post_json(f"{clean_waba}/subscribed_apps", clean_tok, payload={})
        if base_ok:
            return True, f"WABA subscribed to app webhook (vault URL override note: {ov_err})."
        return False, f"Webhook subscription failed: {base_err}"

    base_ok, _, base_err = _meta_graph_post_json(f"{clean_waba}/subscribed_apps", clean_tok, payload={})
    if base_ok:
        return True, "WABA webhook subscribed (private HTTPS callback override applies automatically once live on HTTPS)."
    return False, f"Webhook subscription failed: {base_err}"


DEFAULT_UTILITY_TEMPLATE_BLUEPRINTS = (
    (
        'invoice',
        'New Invoice PDF',
        'Hello {{1}}, your official invoice #{{3}} from {{2}} is attached. Balance due: {{4}}. Due date: {{5}}. Thank you for your business.',
        ['Ama Mensah', 'Acme Supplies Ltd', 'INV-104821', 'GHS 1,250.00', '30 Dec 2026'],
    ),
    (
        'partial',
        'Installment Update',
        'Hello {{1}}, {{2}} received your installment of {{4}} towards invoice #{{3}}. Remaining balance: {{5}}. Your updated invoice PDF is attached.',
        ['Ama Mensah', 'Acme Supplies Ltd', 'INV-104821', 'GHS 500.00', 'GHS 750.00'],
    ),
    (
        'receipt',
        'Official PAID Receipt',
        'Hello {{1}}, thank you for settling invoice #{{4}} with {{2}}. Your official PAID receipt #{{3}} for {{5}} is attached.',
        ['Ama Mensah', 'Acme Supplies Ltd', 'REC-882410', 'INV-104821', 'GHS 1,250.00'],
    ),
    (
        'reminder',
        'Payment Reminder',
        'Hello {{1}}, friendly reminder from {{2}} regarding invoice #{{3}} with a remaining balance of {{4}} (due {{5}}). Updated PDF attached.',
        ['Ama Mensah', 'Acme Supplies Ltd', 'INV-104821', 'GHS 750.00', '30 Dec 2026'],
    ),
)

PAY_BUTTON_LABELS = {
    'invoice': 'Pay Invoice Online',
    'partial': 'Pay Balance Online',
    'reminder': 'Pay Balance Online',
}


def test_whatsapp_credentials_and_templates(phone_number_id, access_token, waba_id="", template_names=None):
    """
    Live read-only verification against Meta Graph API:
    1) Verifies Phone Number ID + Permanent System User Access Token and retrieves
       display_phone_number, verified_name, and quality_rating.
    2) Auto-discovers WABA ID from token scopes if omitted.
    3) Inspects approved/pending/missing status for all 4 required Utility templates.
    """
    clean_pid = re.sub(r'[^0-9]+', '', str(phone_number_id or '').strip())
    clean_tok = (access_token or '').strip()
    clean_waba = re.sub(r'[^0-9]+', '', str(waba_id or '').strip())

    if not clean_pid:
        return False, {'message': 'Enter a valid numeric Meta Phone Number ID first.'}
    if len(clean_tok) < 20:
        return False, {'message': 'Enter a valid Meta Permanent System User Access Token.'}

    ok, phone_data, err = _meta_graph_get(
        f"{clean_pid}?fields=display_phone_number,verified_name,quality_rating",
        clean_tok,
    )
    if not ok:
        return False, {'message': f"Meta rejected these credentials: {err}"}

    discovered_waba = ''
    if not clean_waba:
        _, discovered_waba = _meta_discover_app_and_waba(clean_tok)
        if discovered_waba:
            clean_waba = discovered_waba

    result = {
        'display_phone_number': phone_data.get('display_phone_number') or '',
        'verified_name': phone_data.get('verified_name') or '',
        'quality_rating': phone_data.get('quality_rating') or 'UNKNOWN',
        'discovered_waba_id': clean_waba,
        'templates': [],
        'waba_checked': False,
    }

    if clean_waba and isinstance(template_names, dict):
        t_ok, t_data, t_err = _meta_graph_get(
            f"{clean_waba}/message_templates?fields=name,status,language,category,components&limit=100",
            clean_tok,
        )
        if t_ok and isinstance(t_data.get('data'), list):
            result['waba_checked'] = True
            by_name = {}
            for entry in t_data['data']:
                nm = str(entry.get('name') or '').strip().lower()
                st = str(entry.get('status') or 'UNKNOWN').upper()
                if nm and (nm not in by_name or st == 'APPROVED'):
                    by_name[nm] = {
                        'status': st,
                        'language': entry.get('language') or '',
                        'category': entry.get('category') or '',
                        'components': entry.get('components') if isinstance(entry.get('components'), list) else [],
                    }

            pay_btn_flag = bool(getattr(settings, 'WHATSAPP_TEMPLATE_HAS_PAY_BUTTON', False))
            for key, label, _, _ in DEFAULT_UTILITY_TEMPLATE_BLUEPRINTS:
                expected_name = str(template_names.get(key) or '').strip().lower()
                matched = by_name.get(expected_name)
                has_url_btn = False
                url_is_dynamic = False
                url_is_https = False
                if matched:
                    for comp in matched.get('components') or []:
                        if str(comp.get('type') or '').upper() != 'BUTTONS':
                            continue
                        buttons = comp.get('buttons') or []
                        if buttons and isinstance(buttons[0], dict):
                            b0 = buttons[0]
                            if str(b0.get('type') or '').upper() == 'URL':
                                raw_btn_url = str(b0.get('url') or '').strip()
                                has_url_btn = True
                                url_is_dynamic = '{{1}}' in raw_btn_url
                                url_is_https = raw_btn_url.lower().startswith('https://')
                                break

                button_state = 'none'
                if key != 'receipt' and matched:
                    if has_url_btn and url_is_dynamic and url_is_https:
                        button_state = 'ok' if pay_btn_flag else 'flag_off'
                    elif has_url_btn and not url_is_dynamic:
                        button_state = 'static'
                    elif has_url_btn and not url_is_https:
                        button_state = 'non_https'
                    else:
                        button_state = 'missing_while_flag_on' if pay_btn_flag else 'missing'

                result['templates'].append({
                    'key': key,
                    'label': label,
                    'name': expected_name,
                    'status': matched['status'] if matched else 'MISSING',
                    'language': matched['language'] if matched else '',
                    'has_url_button': has_url_btn,
                    'url_is_dynamic': url_is_dynamic,
                    'url_is_https': url_is_https,
                    'button_state': button_state,
                })
        else:
            result['waba_note'] = f"Phone verified, but could not list templates for WABA {clean_waba}: {t_err}"
    elif not clean_waba:
        result['waba_note'] = "Phone verified! Enter your WABA ID to inspect or auto-create the 4 Utility PDF templates."

    return True, result


def build_whatsapp_diagnostics(config):
    """
    Strictly read-only, secret-free, Owner-only diagnostic snapshot covering
    SITE_URL HTTPS readiness, Paystack link availability, Meta URL-button flag
    parity, and the latest 5 masked WhatsAppLog dispatches inside this vault.
    """
    if not config:
        return None

    site_url = (getattr(settings, 'SITE_URL', '') or '').strip().rstrip('/')
    site_https_public = _is_public_https_callback(site_url)
    allow_local = bool(getattr(settings, 'ALLOW_LOCAL_EMAIL_LINKS', False))
    has_pay_btn_flag = bool(getattr(settings, 'WHATSAPP_TEMPLATE_HAS_PAY_BUTTON', False))
    graph_ver = (getattr(settings, 'WHATSAPP_GRAPH_API_VERSION', 'v26.0') or 'v26.0').strip()

    parsed_host = ''
    if site_url:
        try:
            parsed_host = (urllib.parse.urlparse(site_url).hostname or '').strip()
        except Exception:
            parsed_host = ''

    has_byo_wa = bool(getattr(config, 'has_byo_whatsapp_keys', False))
    has_app_secret = bool(getattr(config, 'has_whatsapp_app_secret', False))
    has_paystack = bool(getattr(config, 'has_byo_paystack_keys', False))
    online_pay_on = bool(getattr(config, 'enable_online_payments', False) and has_paystack)
    raw_tok = decrypt_whatsapp_token(getattr(config, 'whatsapp_access_token_encrypted', ''))
    raw_secret = decrypt_whatsapp_app_secret(getattr(config, 'whatsapp_app_secret_encrypted', ''))

    if not has_paystack:
        manual_state, manual_label = 'bad', 'Paystack Keys Missing'
    elif not online_pay_on:
        manual_state, manual_label = 'warn', 'Online Links Switch OFF'
    elif site_https_public:
        manual_state, manual_label = 'ok', 'Ready (Tappable HTTPS)'
    elif allow_local:
        manual_state, manual_label = 'warn', 'Local Override (Unclickable)'
    else:
        manual_state, manual_label = 'warn', 'Hidden on Localhost'

    if not has_byo_wa:
        meta_btn_state, meta_btn_label = 'bad', 'Meta API Not Connected'
    elif not online_pay_on:
        meta_btn_state, meta_btn_label = 'warn', 'Online Paystack Link OFF'
    elif not site_https_public:
        meta_btn_state, meta_btn_label = 'warn', 'Needs HTTPS SITE_URL'
    elif not has_pay_btn_flag:
        meta_btn_state, meta_btn_label = 'warn', 'Pay-Button Flag OFF'
    else:
        meta_btn_state, meta_btn_label = 'ok', 'Flag ON (Verify WABA)'

    recent_logs = []
    log_qs = (
        WhatsAppLog.objects.filter(student__workspace=config)
        .select_related('invoice')
        .order_by('-sent_at', '-id')[:5]
    )
    for row in log_qs:
        digits = re.sub(r'\D+', '', str(row.phone_number or ''))
        masked_phone = f"•••• {digits[-4:]}" if len(digits) >= 4 else 'Masked'
        err_clean = _scrub_secret_from_error(row.error_message or '', raw_tok)
        err_clean = _scrub_secret_from_error(err_clean, raw_secret)[:180]
        recent_logs.append({
            'doc_ref': f"#{row.invoice.invoice_number}" if (row.invoice_id and row.invoice) else 'N/A',
            'message_type': row.message_type,
            'template_name': row.template_name or '-',
            'phone_masked': masked_phone,
            'status': row.status,
            'error_summary': err_clean,
            'sent_at_str': timezone.localtime(row.sent_at).strftime('%d %b %Y, %I:%M %p') if row.sent_at else '-',
        })

    checks = [
        {
            'title': 'Public HTTPS Domain (SITE_URL)',
            'state': 'ok' if site_https_public else 'warn',
            'badge': f"HTTPS: {parsed_host}" if site_https_public else ('Local Override ON' if allow_local else 'Not Public HTTPS'),
            'detail': (
                f"Links resolve over https://{parsed_host} so WhatsApp clients render clickable URLs and Meta accepts webhook overrides."
                if site_https_public
                else "SITE_URL is blank or points to localhost. Use a Cloudflare Quick Tunnel for local testing or your live HTTPS domain in production."
            ),
        },
        {
            'title': 'Paystack Online Checkout Rail',
            'state': 'ok' if online_pay_on else ('bad' if not has_paystack else 'warn'),
            'badge': 'Live & Enabled' if online_pay_on else ('Keys Missing' if not has_paystack else 'Toggle OFF'),
            'detail': (
                "Invoices generate signed payment links connected directly to your own Paystack account."
                if online_pay_on
                else "Connect Paystack keys and switch ON Online Payment Links inside Online Payments."
            ),
        },
        {
            'title': 'Manual WhatsApp Share Link',
            'state': manual_state,
            'badge': manual_label,
            'detail': (
                "Prefilled WhatsApp messages include a tappable HTTPS payment link."
                if manual_state == 'ok'
                else "Loopback URLs (127.0.0.1:8000) are not tappable in WhatsApp. Set SITE_URL to an HTTPS host to send clickable links."
            ),
        },
        {
            'title': 'Meta API Dynamic Pay Button',
            'state': meta_btn_state,
            'badge': meta_btn_label,
            'detail': (
                "Set WHATSAPP_TEMPLATE_HAS_PAY_BUTTON=True in .env only after your approved Meta template has a dynamic URL button at index 0."
                if not has_pay_btn_flag
                else "Run Test Keys & Check Templates above to confirm every invoice/reminder template on Meta has a dynamic {{1}} HTTPS URL button."
            ),
        },
        {
            'title': 'Webhook & Delivery Receipts',
            'state': 'ok' if (has_byo_wa and has_app_secret) else 'warn',
            'badge': 'HMAC-SHA256 Active' if (has_byo_wa and has_app_secret) else 'App Secret Missing',
            'detail': (
                f"Graph API {graph_ver} active with per-vault HMAC-SHA256 webhook verification for Delivered/Read status updates."
                if (has_byo_wa and has_app_secret)
                else f"Graph API {graph_ver} active. Paste your Meta App Secret in Card 1 to verify Delivered, Read, and Failed webhook callbacks."
            ),
        },
    ]

    return {
        'graph_version': graph_ver,
        'site_https_public': site_https_public,
        'has_pay_button_flag': has_pay_btn_flag,
        'checks': checks,
        'recent_logs': recent_logs,
    }


def auto_provision_whatsapp_templates_and_webhook(
    phone_number_id,
    access_token,
    waba_id="",
    template_names=None,
    language_code="en_US",
    callback_url="",
    verify_token="",
):
    """
    1-Click Option 2 Provisioner directly from Settings -> WhatsApp API:
    1) Verifies Phone Number ID + Permanent Token and auto-discovers App ID & WABA ID.
    2) Checks existing templates on Meta and creates ONLY the missing Utility PDF templates
       automatically via Resumable Upload API + POST /{waba_id}/message_templates.
    3) Subscribes the WABA webhook automatically via POST /{waba_id}/subscribed_apps.
    """
    clean_pid = re.sub(r'[^0-9]+', '', str(phone_number_id or '').strip())
    clean_tok = (access_token or '').strip()
    clean_waba = re.sub(r'[^0-9]+', '', str(waba_id or '').strip())
    clean_lang = re.sub(r'[^A-Za-z0-9_-]+', '', str(language_code or 'en_US').strip()) or 'en_US'

    if not clean_pid or len(clean_tok) < 20:
        return False, {'message': 'Enter both your Meta Phone Number ID and Permanent System User Access Token first.'}

    ok, phone_data, err = _meta_graph_get(
        f"{clean_pid}?fields=display_phone_number,verified_name,quality_rating",
        clean_tok,
    )
    if not ok:
        return False, {'message': f"Meta rejected these credentials: {err}"}

    app_id, discovered_waba = _meta_discover_app_and_waba(clean_tok)
    if not clean_waba and discovered_waba:
        clean_waba = discovered_waba

    if not clean_waba:
        return False, {
            'message': 'Phone verified, but Meta did not return your WABA ID automatically. Paste your WhatsApp Business Account (WABA) ID above and click Auto-Setup again.',
            'display_phone_number': phone_data.get('display_phone_number') or '',
        }

    # Check which templates already exist (including BUTTONS metadata)
    t_ok, t_data, t_err = _meta_graph_get(
        f"{clean_waba}/message_templates?fields=name,status,language,category,components&limit=100",
        clean_tok,
    )
    if not t_ok:
        return False, {'message': f"Could not access templates on WABA {clean_waba}: {t_err}"}

    existing_map = {}
    for entry in t_data.get('data') or []:
        nm = str(entry.get('name') or '').strip().lower()
        st = str(entry.get('status') or 'UNKNOWN').upper()
        comps = entry.get('components') if isinstance(entry.get('components'), list) else []
        if nm and (nm not in existing_map or st == 'APPROVED'):
            existing_map[nm] = {'status': st, 'components': comps}

    pay_button_base = _get_public_pay_button_base_url()
    pay_btn_flag = bool(getattr(settings, 'WHATSAPP_TEMPLATE_HAS_PAY_BUTTON', False))

    tpl_names = template_names if isinstance(template_names, dict) else {}
    missing_specs = []
    for key, label, body_text, sample_vals in DEFAULT_UTILITY_TEMPLATE_BLUEPRINTS:
        target_name = sanitize_meta_template_name(tpl_names.get(key), key)
        existing_entry = existing_map.get(target_name)
        if not existing_entry or existing_entry['status'] == 'REJECTED':
            missing_specs.append((key, label, target_name, body_text, sample_vals))

    header_handle = ''
    upload_err = ''
    if missing_specs:
        up_ok, header_handle, upload_err = _meta_upload_template_sample_pdf(app_id, clean_tok)
        if not up_ok:
            header_handle = ''

    created_count = 0
    existing_count = 0
    existing_missing_btn_count = 0
    created_with_btn_count = 0
    failed_notes = []
    final_templates = []

    for key, label, body_text, sample_vals in DEFAULT_UTILITY_TEMPLATE_BLUEPRINTS:
        target_name = sanitize_meta_template_name(tpl_names.get(key), key)
        existing_entry = existing_map.get(target_name)
        cur_status = existing_entry['status'] if existing_entry else ''

        if existing_entry and cur_status != 'REJECTED':
            existing_count += 1
            has_btn, is_dyn, is_https, btn_state = _inspect_meta_url_button(
                existing_entry['components'],
                key,
                pay_btn_flag,
            )
            if key != 'receipt' and not (has_btn and is_dyn and is_https):
                existing_missing_btn_count += 1
            final_templates.append({
                'key': key,
                'label': label,
                'name': target_name,
                'status': cur_status,
                'action': 'existing',
                'has_url_button': has_btn,
                'url_is_dynamic': is_dyn,
                'url_is_https': is_https,
                'button_state': btn_state,
            })
            continue

        if not header_handle:
            failed_notes.append(f"{target_name}: {upload_err or 'Sample PDF upload failed'}")
            final_templates.append({
                'key': key,
                'label': label,
                'name': target_name,
                'status': 'MISSING',
                'action': 'failed',
                'button_state': 'none',
            })
            continue

        components = [
            {
                'type': 'HEADER',
                'format': 'DOCUMENT',
                'example': {'header_handle': [header_handle]},
            },
            {
                'type': 'BODY',
                'text': body_text,
                'example': {'body_text': [sample_vals]},
            },
        ]
        btn_label = PAY_BUTTON_LABELS.get(key)
        attached_btn = False
        if btn_label and pay_button_base:
            components.append({
                'type': 'BUTTONS',
                'buttons': [
                    {
                        'type': 'URL',
                        'text': btn_label,
                        'url': f"{pay_button_base}/pay/{{{{1}}}}",
                        'example': [f"{pay_button_base}/pay/sample-invoice-token"],
                    }
                ],
            })
            attached_btn = True

        create_payload = {
            'name': target_name,
            'language': clean_lang,
            'category': 'UTILITY',
            'components': components,
        }
        c_ok, c_data, c_err = _meta_graph_post_json(
            f"{clean_waba}/message_templates",
            clean_tok,
            payload=create_payload,
        )
        if c_ok:
            created_count += 1
            if attached_btn:
                created_with_btn_count += 1
            new_st = str(c_data.get('status') or 'PENDING').upper()
            new_btn_state = (
                ('ok' if pay_btn_flag else 'flag_off')
                if attached_btn
                else ('none' if key == 'receipt' else ('missing_while_flag_on' if pay_btn_flag else 'missing'))
            )
            final_templates.append({
                'key': key,
                'label': label,
                'name': target_name,
                'status': new_st,
                'action': 'created',
                'has_url_button': attached_btn,
                'url_is_dynamic': attached_btn,
                'url_is_https': attached_btn,
                'button_state': new_btn_state,
            })
        else:
            failed_notes.append(f"{target_name}: {c_err}")
            final_templates.append({
                'key': key,
                'label': label,
                'name': target_name,
                'status': 'MISSING',
                'action': 'failed',
                'button_state': 'none',
            })

    wh_ok, wh_msg = subscribe_waba_webhook(
        clean_waba,
        clean_tok,
        callback_url=callback_url,
        verify_token=verify_token,
    )

    summary_bits = []
    if created_count:
        btn_suffix = (
            f" ({created_with_btn_count} with dynamic Pay button on {pay_button_base})"
            if created_with_btn_count
            else ""
        )
        summary_bits.append(f"Created & submitted {created_count} Utility template(s) to Meta{btn_suffix}")
    if existing_count:
        summary_bits.append(f"{existing_count} template(s) already on Meta")
    if existing_missing_btn_count:
        summary_bits.append(
            f"{existing_missing_btn_count} existing payment template(s) lack a dynamic HTTPS Pay button — switch them to _v2 names under Custom Overrides and re-run"
        )
    if created_count and not pay_button_base:
        summary_bits.append("SITE_URL is not public HTTPS yet, so no Pay button was attached")
    if failed_notes:
        summary_bits.append(f"{len(failed_notes)} failed ({failed_notes[0]})")
    summary_bits.append(wh_msg)

    return True, {
        'display_phone_number': phone_data.get('display_phone_number') or '',
        'verified_name': phone_data.get('verified_name') or '',
        'quality_rating': phone_data.get('quality_rating') or 'UNKNOWN',
        'discovered_waba_id': clean_waba,
        'created_count': created_count,
        'existing_count': existing_count,
        'failed_notes': failed_notes,
        'webhook_subscribed': wh_ok,
        'webhook_message': wh_msg,
        'templates': final_templates,
        'message': " • ".join(summary_bits),
    }


def normalize_whatsapp_phone(raw_phone, default_country_code="233"):
    """
    Normalizes Ghanaian & international phone numbers into Meta's required
    digits-only E.164 format (e.g. '024 123 4567' -> '233241234567').
    Returns empty string if invalid.
    """
    if not raw_phone:
        return ""
    digits = re.sub(r'\D+', '', str(raw_phone))
    if not digits:
        return ""

    if digits.startswith('00'):
        digits = digits[2:]
    elif digits.startswith('0') and len(digits) == 10:
        digits = f"{default_country_code}{digits[1:]}"
    elif len(digits) == 9 and digits[0] in ('2', '3', '5'):
        digits = f"{default_country_code}{digits}"

    if not (10 <= len(digits) <= 15):
        return ""
    return digits


def _sanitize_template_param(value, max_len=120, fallback="-"):
    """Meta rejects template parameters containing newlines, tabs, or >4 consecutive spaces."""
    cleaned = re.sub(r'[\r\n\t]+', ' ', str(value or '')).strip()
    cleaned = re.sub(r' {2,}', ' ', cleaned)
    if not cleaned:
        return fallback
    return cleaned[:max_len]


def _validate_cta_token_suffix(raw_token):
    """
    Strictly validates a signed URL token suffix before attaching it to a Meta
    dynamic CTA URL button (blocks slashes, query strings, path traversal, or
    arbitrary URL injection).
    """
    token = str(raw_token or '').strip()
    if not token:
        return ""
    if re.match(r'^[A-Za-z0-9:_-]{8,256}$', token):
        return token
    return ""


def _format_wa_dual_amount(amount, currency, ghs_amount=None):
    """Formats native currency with optional live GHS equivalent for foreign invoices."""
    curr = (currency or 'GHS').strip().upper()
    base = f"{curr} {Decimal(amount or 0):,.2f}"
    if curr != 'GHS' and ghs_amount is not None:
        return f"{base} (≈ GHS {Decimal(ghs_amount):,.2f})"
    return base


def resolve_whatsapp_credentials(config):
    """
    Pure Bring-Your-Own (BYO) Meta Cloud API Resolver:
    Resolves ONLY this Business Vault's own Meta Phone Number ID and Fernet-decrypted
    Permanent System User Access Token. Zero central sender fallback, zero credit billing.
    """
    if not config:
        return {'ready': False, 'mode': 'CUSTOM', 'reason': 'Business vault configuration missing.'}

    pid = (getattr(config, 'whatsapp_phone_number_id', '') or '').strip()
    tok = decrypt_whatsapp_token(getattr(config, 'whatsapp_access_token_encrypted', ''))
    if pid and tok:
        return {
            'ready': True,
            'mode': 'CUSTOM',
            'phone_number_id': pid,
            'access_token': tok,
            'requires_credit': False,
            'reason': '',
        }
    return {
        'ready': False,
        'mode': 'CUSTOM',
        'reason': 'Connect your Meta Phone Number ID and Permanent Access Token in Settings -> WhatsApp API.',
    }


def _meta_upload_pdf_media(phone_number_id, access_token, pdf_bytes, filename):
    """
    Uploads PDF bytes directly to Meta Graph API v26.0 /{phone_number_id}/media.
    Works seamlessly both in production and from local 127.0.0.1 testing.
    """
    api_ver = getattr(settings, 'WHATSAPP_GRAPH_API_VERSION', 'v26.0')
    timeout = int(getattr(settings, 'WHATSAPP_API_TIMEOUT', 20))
    url = f"https://graph.facebook.com/{api_ver}/{phone_number_id}/media"

    safe_filename = re.sub(r'[^A-Za-z0-9._-]', '_', filename or 'Document.pdf')
    if not safe_filename.lower().endswith('.pdf'):
        safe_filename += '.pdf'

    boundary = f"----NanaBillBoundary{uuid.uuid4().hex}"
    body_parts = [
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="messaging_product"\r\n\r\n'
        f"whatsapp\r\n".encode('utf-8'),
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="type"\r\n\r\n'
        f"application/pdf\r\n".encode('utf-8'),
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_filename}"\r\n'
            f"Content-Type: application/pdf\r\n\r\n"
        ).encode('utf-8')
        + pdf_bytes
        + b"\r\n",
        f"--{boundary}--\r\n".encode('utf-8'),
    ]
    payload = b"".join(body_parts)

    req = urllib.request.Request(
        url,
        data=payload,
        method='POST',
        headers={
            'Authorization': f'Bearer {access_token}',
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Accept': 'application/json',
            'User-Agent': 'NanaBill-WhatsApp-Engine/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            media_id = data.get('id')
            if media_id:
                return True, media_id, ""
            return False, None, data.get('error', {}).get('message') or "Meta media upload returned no ID."
    except urllib.error.HTTPError as http_err:
        try:
            err_json = json.loads(http_err.read().decode('utf-8'))
            err_msg = err_json.get('error', {}).get('message') or f"HTTP {http_err.code}"
        except Exception:
            err_msg = f"Meta Media HTTP {http_err.code}"
        return False, None, err_msg
    except Exception as exc:
        return False, None, str(exc)


def _meta_send_document_template(
    phone_number_id,
    access_token,
    to_phone,
    template_name,
    language_code,
    media_id,
    filename,
    body_params,
    cta_url_token="",
):
    """
    Sends an approved Meta Utility template with a PDF document header (via uploaded media_id),
    sanitized body parameters, and an optional cryptographically signed dynamic CTA URL button.
    """
    api_ver = getattr(settings, 'WHATSAPP_GRAPH_API_VERSION', 'v26.0')
    timeout = int(getattr(settings, 'WHATSAPP_API_TIMEOUT', 20))
    url = f"https://graph.facebook.com/{api_ver}/{phone_number_id}/messages"

    components = [
        {
            'type': 'header',
            'parameters': [
                {
                    'type': 'document',
                    'document': {
                        'id': media_id,
                        'filename': filename,
                    },
                }
            ],
        },
        {
            'type': 'body',
            'parameters': [
                {'type': 'text', 'text': _sanitize_template_param(val)}
                for val in (body_params or [])
            ],
        },
    ]

    safe_cta_token = _validate_cta_token_suffix(cta_url_token)
    site_url = (getattr(settings, 'SITE_URL', '') or '').strip().rstrip('/')
    cta_reachable = _is_public_https_callback(site_url) or bool(getattr(settings, 'ALLOW_LOCAL_EMAIL_LINKS', False))
    if safe_cta_token and cta_reachable and bool(getattr(settings, 'WHATSAPP_TEMPLATE_HAS_PAY_BUTTON', False)):
        components.append({
            'type': 'button',
            'sub_type': 'url',
            'index': '0',
            'parameters': [
                {'type': 'text', 'text': safe_cta_token},
            ],
        })

    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': to_phone,
        'type': 'template',
        'template': {
            'name': template_name,
            'language': {'code': language_code},
            'components': components,
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        method='POST',
        headers={
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'NanaBill-WhatsApp-Engine/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            messages_list = data.get('messages') or []
            wamid = messages_list[0].get('id') if messages_list else None
            if wamid:
                return True, wamid, ""
            return False, None, data.get('error', {}).get('message') or "Meta API returned no message ID."
    except urllib.error.HTTPError as http_err:
        try:
            err_json = json.loads(http_err.read().decode('utf-8'))
            err_msg = err_json.get('error', {}).get('message') or f"HTTP {http_err.code}"
        except Exception:
            err_msg = f"Meta Messages HTTP {http_err.code}"
        return False, None, err_msg
    except Exception as exc:
        return False, None, str(exc)


def _scrub_sensitive_values(raw_err, secrets_iter=None):
    msg = str(raw_err or '')
    for val in (secrets_iter or ()):
        s = str(val or '').strip()
        if s and len(s) >= 3:
            msg = msg.replace(s, '***')
    return msg


def _meta_send_text_template(
    phone_number_id,
    access_token,
    to_phone,
    template_name,
    language_code,
    body_params,
):
    """
    Sends an approved text-only Meta template (no PDF header).
    Scrubs access token and all parameter values from any returned error text.
    """
    api_ver = getattr(settings, 'WHATSAPP_GRAPH_API_VERSION', 'v26.0')
    timeout = int(getattr(settings, 'WHATSAPP_API_TIMEOUT', 20))
    url = f"https://graph.facebook.com/{api_ver}/{phone_number_id}/messages"
    scrub_list = [access_token, *(body_params or ())]

    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': to_phone,
        'type': 'template',
        'template': {
            'name': template_name,
            'language': {'code': language_code},
            'components': [
                {
                    'type': 'body',
                    'parameters': [
                        {'type': 'text', 'text': _sanitize_template_param(val)}
                        for val in (body_params or [])
                    ],
                }
            ],
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        method='POST',
        headers={
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'NanaBill-WhatsApp-Engine/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            messages_list = data.get('messages') or []
            wamid = messages_list[0].get('id') if messages_list else None
            if wamid:
                return True, wamid, ""
            err_msg = data.get('error', {}).get('message') or "Meta API returned no message ID."
            return False, None, _scrub_sensitive_values(err_msg, scrub_list)
    except urllib.error.HTTPError as http_err:
        try:
            err_json = json.loads(http_err.read().decode('utf-8'))
            err_msg = err_json.get('error', {}).get('message') or f"HTTP {http_err.code}"
        except Exception:
            err_msg = f"Meta Messages HTTP {http_err.code}"
        return False, None, _scrub_sensitive_values(err_msg, scrub_list)
    except Exception as exc:
        return False, None, _scrub_sensitive_values(exc, scrub_list)


def dispatch_whatsapp_staff_template(config, raw_phone, body_params):
    """
    Optional BYO Meta Cloud API dispatcher for staff login notices.
    Only sends when the vault has BYO Meta keys AND WHATSAPP_TEMPLATE_STAFF_ACCESS
    is explicitly configured in settings/.env. Never writes credentials to WhatsAppLog.
    Returns skipped=True so callers fall back to the 1-Click WhatsApp Handoff modal.
    """
    template_name = sanitize_meta_template_name(
        getattr(settings, 'WHATSAPP_TEMPLATE_STAFF_ACCESS', ''),
        '',
    )
    if not template_name:
        return {'sent': False, 'skipped': True, 'reason': 'No staff access Meta template configured.'}

    if not config or not is_whatsapp_live(config):
        return {'sent': False, 'skipped': True, 'reason': 'BYO Meta WhatsApp Cloud API is not connected.'}

    to_phone = normalize_whatsapp_phone(raw_phone)
    if not to_phone or not re.match(r'^[0-9]{10,15}$', to_phone):
        return {'sent': False, 'skipped': True, 'reason': 'Invalid WhatsApp phone number.'}

    creds = resolve_whatsapp_credentials(config)
    if not creds['ready']:
        return {'sent': False, 'skipped': True, 'reason': creds['reason']}

    lang_code = get_vault_whatsapp_templates(config)['language']
    send_ok, wamid, send_err = _meta_send_text_template(
        creds['phone_number_id'],
        creds['access_token'],
        to_phone,
        template_name,
        lang_code,
        body_params,
    )
    if send_ok and wamid:
        return {'sent': True, 'skipped': False, 'wamid': wamid}
    return {'sent': False, 'skipped': False, 'reason': send_err}


def _atomic_reserve_credit(config_pk):
    """PostgreSQL-safe single-table row lock to deduct 1 WhatsApp credit atomically."""
    with transaction.atomic():
        cfg = (
            SystemConfiguration.objects.select_for_update()
            .filter(pk=config_pk)
            .first()
        )
        if not cfg or (cfg.whatsapp_credits or 0) < 1:
            return False
        SystemConfiguration.objects.filter(pk=cfg.pk).update(
            whatsapp_credits=F('whatsapp_credits') - 1
        )
        return True


def _atomic_refund_credit(config_pk):
    SystemConfiguration.objects.filter(pk=config_pk).update(
        whatsapp_credits=F('whatsapp_credits') + 1
    )


def dispatch_whatsapp_document(
    student,
    pdf_bytes,
    filename,
    message_type,
    template_name,
    body_params,
    invoice=None,
    payment=None,
    config=None,
    force_check_toggle=True,
    cta_url_token="",
):
    """
    Core Hybrid WhatsApp Cloud API dispatcher.
    Strictly no-ops when WHATSAPP_FEATURE_LIVE is False (Coming Soon mode).
    Reuses already-rendered PDF bytes, enforces client opt-in, atomically manages
    credits in MANAGED mode (refunding on failure), and logs every dispatch in WhatsAppLog.
    """
    if not student or not pdf_bytes:
        return {'sent': False, 'skipped': True, 'reason': 'Missing client or PDF bytes.'}

    if not getattr(student, 'whatsapp_opt_in', True):
        return {'sent': False, 'skipped': True, 'reason': 'Client has opted out of WhatsApp alerts.'}

    if config is None:
        if invoice is not None and getattr(invoice, 'workspace_id', None):
            config = invoice.workspace
        elif student is not None and getattr(student, 'workspace_id', None):
            config = student.workspace
        else:
            return {'sent': False, 'skipped': True, 'reason': 'Business vault missing.'}
    if not config or not is_whatsapp_live(config):
        return {'sent': False, 'skipped': True, 'reason': 'BYO Meta WhatsApp Cloud API is not connected for this vault.'}

    if force_check_toggle:
        if message_type in ('INVOICE', 'PARTIAL') and not config.auto_send_whatsapp_invoices:
            return {'sent': False, 'skipped': True, 'reason': 'Auto-Send WhatsApp Invoices is OFF.'}
        if message_type == 'RECEIPT' and not config.auto_send_whatsapp_receipts:
            return {'sent': False, 'skipped': True, 'reason': 'Auto-Send WhatsApp Receipts is OFF.'}
        if message_type == 'REMINDER' and not config.auto_send_whatsapp_reminders:
            return {'sent': False, 'skipped': True, 'reason': 'Auto-Send WhatsApp Reminders is OFF.'}

    to_phone = normalize_whatsapp_phone(student.phone)
    if not to_phone:
        return {'sent': False, 'skipped': True, 'reason': 'Client has no valid WhatsApp phone number.'}

    creds = resolve_whatsapp_credentials(config)
    if not creds['ready']:
        return {'sent': False, 'skipped': True, 'reason': creds['reason']}

    credit_reserved = False
    if creds['requires_credit']:
        credit_reserved = _atomic_reserve_credit(config.pk)
        if not credit_reserved:
            WhatsAppLog.objects.create(
                student=student,
                invoice=invoice,
                payment=payment,
                phone_number=to_phone,
                message_type=message_type,
                template_name=template_name,
                sender_mode=creds['mode'],
                attachment_name=filename,
                status='FAILED',
                error_message="Insufficient WhatsApp credits. Top up credits in Settings.",
                credit_deducted=False,
            )
            return {'sent': False, 'skipped': False, 'reason': 'Insufficient WhatsApp credits.'}

    log_entry = WhatsAppLog.objects.create(
        student=student,
        invoice=invoice,
        payment=payment,
        phone_number=to_phone,
        message_type=message_type,
        template_name=template_name,
        sender_mode=creds['mode'],
        attachment_name=filename,
        status='QUEUED',
        credit_deducted=credit_reserved,
    )

    upload_ok, media_id, upload_err = _meta_upload_pdf_media(
        creds['phone_number_id'],
        creds['access_token'],
        pdf_bytes,
        filename,
    )
    if not upload_ok or not media_id:
        if credit_reserved:
            _atomic_refund_credit(config.pk)
        log_entry.status = 'FAILED'
        log_entry.error_message = f"Media upload failed: {upload_err}"
        log_entry.credit_deducted = False
        log_entry.save(update_fields=['status', 'error_message', 'credit_deducted', 'updated_at'])
        return {'sent': False, 'skipped': False, 'reason': log_entry.error_message}

    lang_code = get_vault_whatsapp_templates(config)['language']
    send_ok, wamid, send_err = _meta_send_document_template(
        creds['phone_number_id'],
        creds['access_token'],
        to_phone,
        template_name,
        lang_code,
        media_id,
        filename,
        body_params,
        cta_url_token=cta_url_token,
    )
    if not send_ok or not wamid:
        if credit_reserved:
            _atomic_refund_credit(config.pk)
        log_entry.status = 'FAILED'
        log_entry.error_message = f"Message dispatch failed: {send_err}"
        log_entry.credit_deducted = False
        log_entry.save(update_fields=['status', 'error_message', 'credit_deducted', 'updated_at'])
        return {'sent': False, 'skipped': False, 'reason': log_entry.error_message}

    log_entry.provider_message_id = wamid
    log_entry.status = 'SENT'
    log_entry.save(update_fields=['provider_message_id', 'status', 'updated_at'])
    return {'sent': True, 'skipped': False, 'wamid': wamid, 'log_id': log_entry.id}


def dispatch_whatsapp_invoice_document(
    invoice,
    pdf_bytes,
    config=None,
    amount_just_paid=None,
    method_label="",
    pay_token="",
    ghs_amount_paid=None,
    ghs_balance_due=None,
):
    if not invoice or not invoice.student:
        return {'sent': False, 'skipped': True, 'reason': 'No invoice/client.'}

    sender_name = (config.institution_name.strip() if config and config.institution_name else "NanaBill")
    curr = (invoice.currency or 'GHS').strip().upper()
    bal_due = max(Decimal('0.00'), invoice.balance_due)
    due_str = invoice.due_date.strftime('%d %b %Y') if invoice.due_date else "Upon Receipt"
    filename = f"Invoice_{invoice.invoice_number}.pdf"
    safe_cta_token = "" if bal_due <= Decimal('0.00') else _validate_cta_token_suffix(pay_token)

    tpls = get_vault_whatsapp_templates(config)
    if amount_just_paid is not None:
        return dispatch_whatsapp_document(
            student=invoice.student,
            pdf_bytes=pdf_bytes,
            filename=filename,
            message_type='PARTIAL',
            template_name=tpls['partial'],
            body_params=[
                invoice.student.full_name,
                sender_name,
                invoice.invoice_number,
                _format_wa_dual_amount(amount_just_paid, curr, ghs_amount_paid),
                _format_wa_dual_amount(bal_due, curr, ghs_balance_due),
            ],
            invoice=invoice,
            config=config,
            cta_url_token=safe_cta_token,
        )

    return dispatch_whatsapp_document(
        student=invoice.student,
        pdf_bytes=pdf_bytes,
        filename=filename,
        message_type='INVOICE',
        template_name=tpls['invoice'],
        body_params=[
            invoice.student.full_name,
            sender_name,
            invoice.invoice_number,
            _format_wa_dual_amount(bal_due, curr, ghs_balance_due),
            due_str,
        ],
        invoice=invoice,
        config=config,
        cta_url_token=safe_cta_token,
    )


def dispatch_whatsapp_receipt_document(payment, pdf_bytes, config=None, ghs_total_paid=None):
    if not payment or not payment.invoice or not payment.invoice.student:
        return {'sent': False, 'skipped': True, 'reason': 'No payment/client.'}

    invoice = payment.invoice
    sender_name = (config.institution_name.strip() if config and config.institution_name else "NanaBill")
    curr = (invoice.currency or 'GHS').strip().upper()
    receipt_no = payment.receipt_number or "N/A"
    filename = f"Receipt_{receipt_no}.pdf"
    tpls = get_vault_whatsapp_templates(config)

    return dispatch_whatsapp_document(
        student=invoice.student,
        pdf_bytes=pdf_bytes,
        filename=filename,
        message_type='RECEIPT',
        template_name=tpls['receipt'],
        body_params=[
            invoice.student.full_name,
            sender_name,
            receipt_no,
            invoice.invoice_number,
            _format_wa_dual_amount(payment.amount, curr, ghs_total_paid),
        ],
        invoice=invoice,
        payment=payment,
        config=config,
        cta_url_token="",
    )


def dispatch_whatsapp_reminder_document(
    invoice,
    pdf_bytes,
    reminder_number,
    config=None,
    pay_token="",
    ghs_balance_due=None,
):
    if not invoice or not invoice.student:
        return {'sent': False, 'skipped': True, 'reason': 'No invoice/client.'}

    sender_name = (config.institution_name.strip() if config and config.institution_name else "NanaBill")
    curr = (invoice.currency or 'GHS').strip().upper()
    bal_due = max(Decimal('0.00'), invoice.balance_due)
    due_str = invoice.due_date.strftime('%d %b %Y') if invoice.due_date else "Upon Receipt"
    filename = f"Invoice_{invoice.invoice_number}.pdf"
    safe_cta_token = "" if bal_due <= Decimal('0.00') else _validate_cta_token_suffix(pay_token)
    tpls = get_vault_whatsapp_templates(config)

    return dispatch_whatsapp_document(
        student=invoice.student,
        pdf_bytes=pdf_bytes,
        filename=filename,
        message_type='REMINDER',
        template_name=tpls['reminder'],
        body_params=[
            invoice.student.full_name,
            sender_name,
            invoice.invoice_number,
            _format_wa_dual_amount(bal_due, curr, ghs_balance_due),
            due_str,
        ],
        invoice=invoice,
        config=config,
        cta_url_token=safe_cta_token,
    )


def verify_meta_webhook_signature(raw_body, signature_header, app_secret=None):
    """
    Cryptographically validates Meta's X-Hub-Signature-256 header using HMAC-SHA256
    strictly against THIS Business Vault's decrypted Meta App Secret (fail-closed).
    """
    secret = (app_secret or '').strip()
    if not secret or not signature_header:
        return False
    if not signature_header.startswith('sha256='):
        return False

    received_sig = signature_header.split('=', 1)[1].strip()
    expected_sig = hmac.new(
        secret.encode('utf-8'),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_sig, received_sig)


def process_whatsapp_webhook_payload(payload, workspace=None):
    """
    Processes Meta delivery status callbacks (sent -> delivered -> read / failed)
    strictly scoped to `workspace` so one vault's webhook can never touch another vault's logs.
    """
    if workspace is None:
        return 0
    updated = 0
    now = timezone.now()

    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            value = change.get('value') or {}
            for st in value.get('statuses') or []:
                wamid = (st.get('id') or '').strip()
                raw_status = (st.get('status') or '').strip().upper()
                if not wamid or raw_status not in STATUS_RANK:
                    continue

                log_obj = (
                    WhatsAppLog.objects.filter(
                        provider_message_id=wamid,
                        student__workspace=workspace,
                    ).first()
                )
                if not log_obj:
                    continue

                current_rank = STATUS_RANK.get(log_obj.status, 0)
                new_rank = STATUS_RANK.get(raw_status, 0)

                update_fields = []
                if raw_status == 'FAILED':
                    errs = st.get('errors') or []
                    err_txt = "; ".join(
                        f"{e.get('code', '')}: {e.get('title', e.get('message', 'Delivery failed'))}"
                        for e in errs
                    ).strip() or "WhatsApp delivery failed."
                    log_obj.status = 'FAILED'
                    log_obj.error_message = err_txt[:1000]
                    update_fields.extend(['status', 'error_message'])

                    # Refund managed credit strictly to the Business Vault that sent the message
                    if log_obj.credit_deducted and log_obj.sender_mode == 'MANAGED':
                        cfg = None
                        if log_obj.invoice_id and getattr(log_obj.invoice, 'workspace_id', None):
                            cfg = log_obj.invoice.workspace
                        elif log_obj.student_id and getattr(log_obj.student, 'workspace_id', None):
                            cfg = log_obj.student.workspace
                        if cfg is None:
                            cfg = SystemConfiguration.objects.order_by('id').first()
                        if cfg:
                            _atomic_refund_credit(cfg.pk)
                        log_obj.credit_deducted = False
                        update_fields.append('credit_deducted')
                elif new_rank > current_rank and log_obj.status != 'FAILED':
                    log_obj.status = raw_status
                    update_fields.append('status')
                    if raw_status == 'DELIVERED' and not log_obj.delivered_at:
                        log_obj.delivered_at = now
                        update_fields.append('delivered_at')
                    elif raw_status == 'READ':
                        if not log_obj.delivered_at:
                            log_obj.delivered_at = now
                            update_fields.append('delivered_at')
                        if not log_obj.read_at:
                            log_obj.read_at = now
                            update_fields.append('read_at')

                if update_fields:
                    update_fields.append('updated_at')
                    log_obj.save(update_fields=update_fields)
                    updated += 1

    return updated
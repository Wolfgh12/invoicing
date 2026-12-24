import hashlib
import json
import logging
import os
import re
from django.conf import settings
from django.contrib.auth import logout
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
logger = logging.getLogger('wolvatarr.intercept')

WAI_MASTER_CACHE_KEY = 'wai_master_enabled_v1'
WAI_BAN_TIERS = (900, 7200, 86400)  # 15 min -> 2 hours -> 24 hours


def is_active_intercept_enabled():
    """
    Master kill-switch for Wolvatarr Active Intercept (server + client shield).
    1) If WOLVATARR_ACTIVE_INTERCEPT_ENABLED=False in .env/Coolify, forces OFF immediately.
    2) Otherwise reads the cached SystemConfiguration.enable_active_intercept toggle.
    """
    if not getattr(settings, 'WOLVATARR_ACTIVE_INTERCEPT_ENABLED', True):
        return False

    cached = cache.get(WAI_MASTER_CACHE_KEY)
    if cached is not None:
        return bool(cached)

    enabled = True
    try:
        from invoices.models import SystemConfiguration

        val = (
            SystemConfiguration.objects.order_by('id')
            .values_list('enable_active_intercept', flat=True)
            .first()
        )
        if val is not None:
            enabled = bool(val)
    except Exception:
        # Fail closed during initial migrations before the column exists
        enabled = True

    cache.set(WAI_MASTER_CACHE_KEY, enabled, timeout=60)
    return enabled


def _get_wai_brand_name(request=None):
    try:
        if request is not None:
            ws = getattr(request, '_nb_workspace_resolved', None)
            if ws is None:
                user = getattr(request, 'user', None)
                if user and getattr(user, 'is_authenticated', False):
                    from invoices.licensing import get_request_workspace
                    ws = get_request_workspace(request)
            if ws and getattr(ws, 'institution_name', None) and ws.institution_name.strip():
                return ws.institution_name.strip()
    except Exception:
        pass

    cached = cache.get('wai_brand_name_v1')
    if cached:
        return str(cached)
    brand = 'NanaBill'
    try:
        from invoices.models import SystemConfiguration

        name = (
            SystemConfiguration.objects.order_by('id')
            .values_list('institution_name', flat=True)
            .first()
        )
        if name and name.strip():
            brand = name.strip()
    except Exception:
        brand = 'NanaBill'
    cache.set('wai_brand_name_v1', brand, timeout=300)
    return brand


_WAI_JS_MEM_CACHE = {'path': None, 'mtime': None, 'code': None}

_WAI_FALLBACK_JS = (
    "(function(){'use strict';if(window.__WAI_SHIELD_MOUNTED__)return;window.__WAI_SHIELD_MOUNTED__=true;"
    "var blk=function(e){e.preventDefault();e.stopPropagation();return false;};"
    "window.addEventListener('contextmenu',blk,true);document.addEventListener('contextmenu',blk,true);"
    "document.oncontextmenu=function(){return false;};"
    "window.addEventListener('keydown',function(e){var k=(e.key||'').toLowerCase(),c=e.keyCode||0,m=e.ctrlKey||e.metaKey;"
    "if(k==='f12'||c===123||(m&&e.shiftKey&&'ijckem'.indexOf(k)>-1)||(m&&!e.shiftKey&&(k==='u'||k==='s'))){"
    "e.preventDefault();e.stopPropagation();return false;}},true);})();"
)


def _load_wai_client_js():
    """
    Reads wolvatarr_intercept.js directly on the server (auto-reloading if edited)
    so the shield works on every page without ever depending on /static/ 404s or collectstatic.
    """
    base_dir = getattr(settings, 'BASE_DIR', '')
    candidates = [
        os.path.join(base_dir, 'invoices', 'static', 'js', 'wolvatarr_intercept.js'),
        os.path.join(base_dir, 'invoices', 'static', 'wolvatarr_intercept.js'),
        os.path.join(getattr(settings, 'STATIC_ROOT', ''), 'js', 'wolvatarr_intercept.js'),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            try:
                mtime = os.path.getmtime(candidate)
                if (
                    _WAI_JS_MEM_CACHE['path'] == candidate
                    and _WAI_JS_MEM_CACHE['mtime'] == mtime
                    and _WAI_JS_MEM_CACHE['code']
                ):
                    return _WAI_JS_MEM_CACHE['code']
                with open(candidate, 'r', encoding='utf-8') as f:
                    code = f.read()
                if code.strip():
                    safe_code = code.replace('</script', '<\\/script')
                    _WAI_JS_MEM_CACHE.update({'path': candidate, 'mtime': mtime, 'code': safe_code})
                    return safe_code
            except Exception:
                continue
    return _WAI_FALLBACK_JS


def _safe_js_json(obj):
    return (
        json.dumps(obj)
        .replace('<', '\\u003c')
        .replace('>', '\\u003e')
        .replace('&', '\\u0026')
    )


def get_wai_client_ip(request):
    cf_ip = (request.META.get('HTTP_CF_CONNECTING_IP') or '').strip()
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').split(',')[0].strip()
    return cf_ip or xff or (request.META.get('REMOTE_ADDR') or 'unknown').strip()


def hash_wai_identifier(value, purpose='ip'):
    secret = (getattr(settings, 'SECRET_KEY', '') or 'wolvatarr').encode('utf-8')
    return hashlib.sha256(
        f"wai-v2:{purpose}:".encode('utf-8') + secret + b":" + str(value).encode('utf-8')
    ).hexdigest()[:32]


def record_wai_strike(ip_hash, reason, path, escalate_ban=True):
    strike_key = f"wai_strikes_{ip_hash}"
    strikes = int(cache.get(strike_key) or 0) + 1
    cache.set(strike_key, strikes, timeout=86400)
    ban_seconds = 0
    if escalate_ban:
        tier_idx = min(strikes - 1, len(WAI_BAN_TIERS) - 1)
        ban_seconds = WAI_BAN_TIERS[tier_idx]
        cache.set(f"wai_ban_{ip_hash}", reason, timeout=ban_seconds)
    logger.warning(
        "[WOLVATARR INTERCEPT] ip_hash=%s reason=%s strikes=%d ban=%ds path=%s",
        ip_hash, reason, strikes, ban_seconds, str(path or '')[:160],
    )
    return strikes, ban_seconds


class WolvatarrActiveInterceptMiddleware:
    """
    Wolvatarr Active Intercept — High-Security Perimeter & Anti-Copycat Armor.
    Controlled in its entirety (server-side + client-side) by the master toggle
    in SystemConfiguration / WOLVATARR_ACTIVE_INTERCEPT_ENABLED.
    """

    DISALLOWED_METHODS = frozenset({'TRACE', 'TRACK', 'CONNECT'})

    WEBHOOK_PREFIXES = (
        '/webhooks/paystack/',
        '/webhooks/whatsapp/',
    )

    LOGIN_PATHS = frozenset({
        '/account/login/',
        '/admin/login/',
    })

    # Legitimate link-preview crawlers allowed to read Open Graph cards
    ALLOWED_PREVIEW_BOTS = (
        'whatsapp',
        'facebookexternalhit',
        'facebot',
        'twitterbot',
        'linkedinbot',
        'slackbot',
        'telegrambot',
    )

    # Site cloners, rippers, and automated offensive scanners
    BLOCKED_AGENT_SIGNATURES = (
        'httrack',
        'webcopier',
        'sitesucker',
        'offline explorer',
        'teleport pro',
        'webstripper',
        'webzip',
        'blackwidow',
        'scrapy',
        'sqlmap',
        'nikto',
        'nmap',
        'masscan',
        'nuclei',
        'gobuster',
        'dirbuster',
        'ffuf',
        'wfuzz',
        'wpscan',
        'acunetix',
        'netsparker',
        'burpsuite',
        'zgrab',
        'nessus',
        'openvas',
        'python-requests',
        'go-http-client',
        'curl/',
        'wget/',
        'libwww-perl',
    )

    # High-confidence exploit & credential-harvesting path probes
    EXPLOIT_PATH_RE = re.compile(
        r'(?:'
        r'(?:^|/)\.env(?:\.|$|/)|'
        r'(?:^|/)\.git(?:/|$)|'
        r'(?:^|/)\.svn(?:/|$)|'
        r'(?:^|/)\.htaccess|'
        r'(?:^|/)\.DS_Store|'
        r'wp-admin|wp-login\.php|wp-content|wp-includes|xmlrpc\.php|'
        r'phpmyadmin|pma/|adminer\.php|'
        r'cgi-bin/|/etc/passwd|/proc/self|'
        r'\.\./|\.\.%2f|%2e%2e/|'
        r'\.(?:php|asp|aspx|jsp|cgi|sql|bak|old|orig|swp|tar|gz|zip|rar|7z|ini|conf)$'
        r')',
        re.IGNORECASE,
    )

    # High-confidence SQLi / XSS / command-injection query probes
    ATTACK_QUERY_RE = re.compile(
        r'(?:'
        r'union\s+(?:all\s+)?select\b|'
        r'information_schema\b|'
        r'(?:sleep|benchmark|pg_sleep|waitfor\s+delay)\s*\(|'
        r'<\s*script\b|javascript\s*:|onerror\s*=|onload\s*=|'
        r'(?:base64_decode|eval|exec|system|passthru)\s*\(|'
        r'\.\./\.\./'
        r')',
        re.IGNORECASE,
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_localhost(self, ip):
        return ip in ('127.0.0.1', '::1', 'localhost')

    def _deny(self, status=403, retry_after=None, message="Access denied."):
        resp = HttpResponse(message, status=status, content_type='text/plain; charset=utf-8')
        if retry_after:
            resp['Retry-After'] = str(retry_after)
        resp['Cache-Control'] = 'no-store'
        resp['X-Content-Type-Options'] = 'nosniff'
        resp['X-Protected-By'] = 'Wolvatarr-Active-Intercept'
        return resp

    def _is_webhook(self, path):
        return any(path.startswith(prefix) for prefix in self.WEBHOOK_PREFIXES)

    def _is_static_or_media(self, path):
        static_url = getattr(settings, 'STATIC_URL', '/static/') or '/static/'
        media_url = getattr(settings, 'MEDIA_URL', '/media/') or '/media/'
        if not static_url.startswith('/'):
            static_url = '/' + static_url
        if not media_url.startswith('/'):
            media_url = '/' + media_url
        return path.startswith(static_url) or path.startswith(media_url)

    def __call__(self, request):
        shield_enabled = is_active_intercept_enabled()
        request.wai_active = shield_enabled

        # Master toggle OFF: bypass the entire shield cleanly (server + client)
        if not shield_enabled:
            return self.get_response(request)

        path = request.path or '/'
        method = (request.method or 'GET').upper()

        # 1. Block dangerous HTTP methods immediately
        if method in self.DISALLOWED_METHODS:
            return self._deny(status=405, message="Method not allowed.")

        # Webhooks verify cryptographic HMAC signatures directly inside their views
        if self._is_webhook(path):
            response = self.get_response(request)
            return self._harden_response_headers(request, response, is_webhook=True)

        raw_ip = get_wai_client_ip(request)
        ip_hash = hash_wai_identifier(raw_ip, 'ip')
        is_local_dev = bool(getattr(settings, 'DEBUG', False) and self._is_localhost(raw_ip))

        # 2. Enforce active IP ban before touching sessions or PostgreSQL
        if not is_local_dev and cache.get(f"wai_ban_{ip_hash}"):
            return self._deny(status=403, message="Access temporarily restricted by security perimeter.")

        # 3. Anti-Copycat & Scanner User-Agent Inspection
        user_agent = (request.META.get('HTTP_USER_AGENT') or '').strip()
        ua_lower = user_agent.lower()

        if not self._is_static_or_media(path) and not is_local_dev:
            is_preview_bot = any(bot in ua_lower for bot in self.ALLOWED_PREVIEW_BOTS)
            if not is_preview_bot:
                if not ua_lower or any(sig in ua_lower for sig in self.BLOCKED_AGENT_SIGNATURES):
                    record_wai_strike(ip_hash, 'blocked_agent', path, escalate_ban=True)
                    return self._deny(status=403)

        # 4. Exploit Path & Query Probe Interception
        if self.EXPLOIT_PATH_RE.search(path):
            if not is_local_dev:
                record_wai_strike(ip_hash, 'exploit_path', path, escalate_ban=True)
            return self._deny(status=403)

        query_string = request.META.get('QUERY_STRING') or ''
        if query_string and self.ATTACK_QUERY_RE.search(query_string):
            if not is_local_dev:
                record_wai_strike(ip_hash, 'attack_query', path, escalate_ban=True)
            return self._deny(status=403)

        # 5. Reject abnormally huge non-multipart POST payloads (greater than 2 MB)
        if method in ('POST', 'PUT', 'PATCH'):
            content_type = (request.META.get('CONTENT_TYPE') or '').lower()
            if 'multipart/form-data' not in content_type:
                try:
                    content_len = int(request.META.get('CONTENT_LENGTH') or 0)
                except (TypeError, ValueError):
                    content_len = 0
                if content_len > 2 * 1024 * 1024:
                    return self._deny(status=413, message="Request payload too large.")

        # 6. Brute-Force Login Rate Limiter (Origin Shield)
        is_login_post = (method == 'POST' and path in self.LOGIN_PATHS)
        login_ip_key = f"wai_login_ip_{ip_hash}"
        login_user_key = None

        if is_login_post:
            max_attempts = int(getattr(settings, 'WOLVATARR_LOGIN_MAX_ATTEMPTS', 6))
            lockout_secs = int(getattr(settings, 'WOLVATARR_LOGIN_LOCKOUT_SECONDS', 900))
            if int(cache.get(login_ip_key) or 0) >= max_attempts:
                return self._deny(
                    status=429,
                    retry_after=lockout_secs,
                    message="Too many login attempts. Please wait 15 minutes before trying again.",
                )

            raw_username = (request.POST.get('username') or request.POST.get('auth-username') or '').strip().lower()
            if raw_username:
                user_hash = hash_wai_identifier(raw_username, 'user')
                login_user_key = f"wai_login_user_{user_hash}"
                if int(cache.get(login_user_key) or 0) >= max_attempts:
                    return self._deny(
                        status=429,
                        retry_after=lockout_secs,
                        message="Too many failed login attempts for this account. Please wait 15 minutes.",
                    )

        response = self.get_response(request)

        # Track failed vs. successful logins cleanly (2FA Step 1 -> Step 2 aware + OTP brute-force protection)
        if is_login_post:
            lockout_secs = int(getattr(settings, 'WOLVATARR_LOGIN_LOCKOUT_SECONDS', 900))
            user_obj = getattr(request, 'user', None)
            submitted_step = (request.POST.get('login_view-current_step') or '').strip().lower()
            advanced_to_otp_step = False
            if submitted_step == 'auth' and response.status_code == 200 and not getattr(response, 'streaming', False):
                try:
                    body_bytes = response.content or b''
                    advanced_to_otp_step = (
                        b'name="login_view-current_step" value="token"' in body_bytes
                        or b'name="login_view-current_step" value="backup"' in body_bytes
                        or b'value="token" name="login_view-current_step"' in body_bytes
                        or b'value="backup" name="login_view-current_step"' in body_bytes
                    )
                except Exception:
                    advanced_to_otp_step = False

            login_succeeded = bool(user_obj and user_obj.is_authenticated) or response.status_code == 302
            if login_succeeded:
                cache.delete(login_ip_key)
                if login_user_key:
                    cache.delete(login_user_key)
            elif not advanced_to_otp_step:
                ip_fails = int(cache.get(login_ip_key) or 0) + 1
                cache.set(login_ip_key, ip_fails, timeout=lockout_secs)
                if login_user_key:
                    u_fails = int(cache.get(login_user_key) or 0) + 1
                    cache.set(login_user_key, u_fails, timeout=lockout_secs)

        return self._harden_response_headers(request, response)

    def _harden_response_headers(self, request, response, is_webhook=False):
        for header in ('Server', 'X-Powered-By'):
            if header in response:
                del response[header]

        response['X-Content-Type-Options'] = 'nosniff'
        response['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        response['X-Permitted-Cross-Domain-Policies'] = 'none'
        response['Permissions-Policy'] = (
            'accelerometer=(), autoplay=(self), camera=(), geolocation=(), '
            'gyroscope=(), magnetometer=(), microphone=(self), usb=()'
        )
        response['Cross-Origin-Opener-Policy'] = 'same-origin-allow-popups'
        response['X-Protected-By'] = 'Wolvatarr-Active-Intercept'

        if is_webhook:
            return response

        path = request.path or '/'
        is_pdf_preview = (
            request.GET.get('preview') == '1'
            and (path.startswith('/pdf/') or path.startswith('/receipt/pdf/'))
        )
        if is_pdf_preview:
            response['Content-Security-Policy'] = "frame-ancestors 'self'"
        else:
            response.setdefault('X-Frame-Options', 'DENY')

        content_type_lower = (response.get('Content-Type') or '').lower()
        if ('text/html' in content_type_lower or (getattr(request, 'user', None) and request.user.is_authenticated)) and not self._is_static_or_media(path) and not is_pdf_preview:
            response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0, private'
            response['Pragma'] = 'no-cache'

        return self._inject_client_shield(request, response)

    def _inject_client_shield(self, request, response):
        """
        Inlines the Wolvatarr Active Intercept shield directly into EVERY text/html
        page across the entire site (logged in or logged out: landing, login, 2FA,
        public Paystack checkout, portal, admin, and error pages) whenever ARMED.
        Immune to /static/ 404s, WhiteNoise manifest mismatches, and browser cache.
        """
        if getattr(response, 'streaming', False):
            return response
        if response.has_header('Content-Encoding'):
            return response

        content_type = (response.get('Content-Type') or '').lower()
        if 'text/html' not in content_type:
            return response

        try:
            content = response.content
        except Exception:
            return response

        if not content or b'data-wai-inline="1"' in content or b'wolvatarr-lockdown-shield' in content:
            return response

        # Remove any legacy external wolvatarr_intercept.js <script> tag to avoid duplicates/404s
        content = re.sub(
            rb'<script\b[^>]*wolvatarr_intercept\.js[^>]*>\s*</script\s*>',
            b'',
            content,
            flags=re.IGNORECASE,
        )

        anchor_match = re.search(rb'</head\s*>', content, re.IGNORECASE) or re.search(rb'</body\s*>', content, re.IGNORECASE)
        if not anchor_match:
            return response

        from django.urls import reverse

        try:
            beacon_url = reverse('wai_tamper_beacon')
        except Exception:
            beacon_url = '/api/wai/beacon/'

        cfg_json = _safe_js_json({
            'beacon': beacon_url,
            'brand': _get_wai_brand_name(request),
        })
        shield_js = _load_wai_client_js()
        inline_tag = (
            f'\n<script data-wai-inline="1">'
            f'window.__WAI_CFG__={cfg_json};\n{shield_js}\n'
            f'</script>\n'
        )

        charset = getattr(response, 'charset', None) or 'utf-8'
        try:
            tag_bytes = inline_tag.encode(charset)
        except Exception:
            tag_bytes = inline_tag.encode('utf-8')

        insert_pos = anchor_match.start()
        new_content = content[:insert_pos] + tag_bytes + content[insert_pos:]
        response.content = new_content
        if response.has_header('Content-Length'):
            response['Content-Length'] = str(len(new_content))
        return response


class PayrollOnlyGuardMiddleware:
    """
    Fail-closed session guard for Non-Desk Staff (Payroll-Only) accounts.
    Must be placed AFTER SessionMiddleware and AuthenticationMiddleware (and
    OTPMiddleware if used) in settings.MIDDLEWARE. Runs independently of the
    Wolvatarr Active Intercept toggle so disarming the shield never lets a
    Payroll-Only account hold an active portal session.
    """

    EXEMPT_PREFIXES = (
        '/webhooks/paystack/',
        '/webhooks/whatsapp/',
        '/webhooks/paystack-approve/',
        '/account/logout/',
        '/logout/',
    )

    PASSWORD_CHANGE_PATH = '/account/force-password-change/'
    PASSWORD_CHANGE_ALLOWED_PREFIXES = (
        '/account/force-password-change/',
        '/api/wai/beacon/',
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_exempt(self, path):
        static_url = getattr(settings, 'STATIC_URL', '/static/') or '/static/'
        media_url = getattr(settings, 'MEDIA_URL', '/media/') or '/media/'
        if not static_url.startswith('/'):
            static_url = '/' + static_url
        if not media_url.startswith('/'):
            media_url = '/' + media_url
        if path.startswith(static_url) or path.startswith(media_url):
            return True
        return any(path.startswith(prefix) for prefix in self.EXEMPT_PREFIXES)

    def _is_ajax_request(self, request, path):
        accept = (request.META.get('HTTP_ACCEPT') or '').lower()
        return (
            request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or 'application/json' in accept
            or '/api/' in path
        )

    def __call__(self, request):
        path = request.path or '/'
        if not self._is_exempt(path):
            user = getattr(request, 'user', None)
            if user and getattr(user, 'is_authenticated', False) and not user.is_superuser:
                from invoices.licensing import get_or_create_user_profile, revoke_user_sessions

                profile = get_or_create_user_profile(user)
                if profile and profile.is_payroll_only:
                    uid = user.pk
                    logout(request)
                    try:
                        revoke_user_sessions(uid)
                    except Exception:
                        pass

                    if self._is_ajax_request(request, path):
                        return JsonResponse(
                            {
                                'ok': False,
                                'message': 'This account is Non-Desk (Payroll-Only) and does not have portal login access.',
                            },
                            status=403,
                        )
                    return redirect('/account/login/?payroll_only=1')

                if profile and getattr(profile, 'must_change_password', False):
                    if not any(path.startswith(prefix) for prefix in self.PASSWORD_CHANGE_ALLOWED_PREFIXES):
                        if self._is_ajax_request(request, path):
                            return JsonResponse(
                                {
                                    'ok': False,
                                    'message': 'Password change required before accessing this resource.',
                                    'redirect_url': self.PASSWORD_CHANGE_PATH,
                                },
                                status=403,
                            )
                        return redirect(self.PASSWORD_CHANGE_PATH)

        return self.get_response(request)
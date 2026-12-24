"""
NanaBill White-Label Progressive Web App (PWA) Views.

Serves:
- /manifest.webmanifest  (per-vault dynamic name, colors, start_url, and icons)
- /sw.js                 (security-first service worker; offline navigation fallback only)
- /offline/              (zero-Bootstrap, zero-CDN branded offline screen)
- /pwa/icon/<size>/<purpose>/  (dynamically padded PNG icons for Android & iOS)
"""
import base64
import hashlib
import hmac
import html
import io
import json
import os
import re

from django.conf import settings
from django.core.cache import cache
from django.http import Http404, HttpResponse
from django.views.decorators.http import require_GET

from .licensing import (
    get_request_workspace,
    is_payroll_only_user,
)
from .models import SystemConfiguration

DEFAULT_APP_NAME = 'NanaBill'
DEFAULT_PRIMARY_COLOR = '#002147'
DEFAULT_SECONDARY_COLOR = '#D4AF37'
DEFAULT_LOGO_REL_PATH = os.path.join('invoices', 'static', 'NanaBill_fintech_logo.jpg')

ALLOWED_ICON_SIZES = frozenset({180, 192, 512})
ALLOWED_ICON_PURPOSES = frozenset({'any', 'maskable'})
MAX_ICON_SOURCE_PIXELS = 25_000_000
ICON_CACHE_TTL_SECONDS = 3600

_HEX_COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')
_BRAND_TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{4,32}\.[A-Za-z0-9_-]{22}$')
_UNSET = object()


def _get_brand_signing_key():
    secret = (getattr(settings, 'SECRET_KEY', '') or '').encode('utf-8')
    return hashlib.sha256(b'nb-pwa-brand-key-v1:' + secret).digest()


def make_brand_token(workspace_id):
    """Returns a stable, URL-safe, HMAC-signed opaque token for public branding only."""
    try:
        pk = int(workspace_id)
    except (TypeError, ValueError):
        return ''
    if pk <= 0:
        return ''
    payload = base64.urlsafe_b64encode(f'v1:{pk}'.encode('ascii')).rstrip(b'=').decode('ascii')
    sig = base64.urlsafe_b64encode(
        hmac.new(_get_brand_signing_key(), payload.encode('ascii'), hashlib.sha256).digest()[:16]
    ).rstrip(b'=').decode('ascii')
    return f'{payload}.{sig}'


def parse_brand_token(raw_token):
    """Validates a signed brand token and returns its integer workspace PK, or None."""
    token = str(raw_token or '').strip()
    if not token or not _BRAND_TOKEN_RE.fullmatch(token):
        return None
    payload, sig = token.split('.', 1)
    expected_sig = base64.urlsafe_b64encode(
        hmac.new(_get_brand_signing_key(), payload.encode('ascii'), hashlib.sha256).digest()[:16]
    ).rstrip(b'=').decode('ascii')
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        padded = payload + ('=' * (-len(payload) % 4))
        decoded = base64.urlsafe_b64decode(padded.encode('ascii')).decode('ascii')
        if not decoded.startswith('v1:'):
            return None
        pk = int(decoded[3:])
        return pk if pk > 0 else None
    except Exception:
        return None


def get_workspace_from_brand_token(raw_token):
    """
    Loads strictly public visual branding fields for a validly signed brand token.
    Never queries API keys, secrets, or financial records.
    """
    pk = parse_brand_token(raw_token)
    if not pk:
        return None
    try:
        return (
            SystemConfiguration.objects
            .only('id', 'institution_name', 'primary_color', 'secondary_color', 'logo')
            .filter(pk=pk)
            .first()
        )
    except Exception:
        return None


def _safe_hex_color(value, default=DEFAULT_PRIMARY_COLOR):
    raw = str(value or '').strip()
    if _HEX_COLOR_RE.fullmatch(raw):
        return raw.upper()
    return default


def _hex_to_rgb(hex_color):
    clean = hex_color.lstrip('#')
    return (int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16))


def _relative_luminance(rgb):
    channels = []
    for c in rgb:
        s = c / 255.0
        channels.append(s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _make_short_name(name):
    cleaned = ' '.join(str(name or '').split()).strip()
    if not cleaned:
        return DEFAULT_APP_NAME
    if len(cleaned) <= 12:
        return cleaned
    first_word = cleaned.split(' ')[0]
    if 2 <= len(first_word) <= 12:
        return first_word
    return cleaned[:12].rstrip()


def _resolve_pwa_config(request, allow_query_token=False):
    """
    Resolves the active Business Vault for PWA metadata/icons without exposing
    another tenant's vault. Anonymous visitors, Payroll-Only accounts, and
    unassigned non-superusers fail closed to None (default NanaBill branding)
    unless a validly signed ?b= brand token is explicitly allowed.
    """
    user = getattr(request, 'user', None)
    if user and getattr(user, 'is_authenticated', False):
        if is_payroll_only_user(user):
            return None
        return get_request_workspace(request)
    if allow_query_token and request is not None and 'b' in request.GET:
        return get_workspace_from_brand_token(request.GET.get('b'))
    return None


def _resolve_request_config(request):
    """
    Resolves config for /manifest.webmanifest, /pwa/icon/, and /offline/.
    When ?b= is explicitly supplied (installed PWA), it takes precedence and fails
    closed to None if invalid so another browser session cannot overwrite an
    installed app's icon or manifest.
    """
    if request is not None and 'b' in request.GET:
        return get_workspace_from_brand_token(request.GET.get('b'))
    return _resolve_pwa_config(request, allow_query_token=False)


def _get_default_logo_path():
    base_dir = str(getattr(settings, 'BASE_DIR', '') or '')
    candidate = os.path.join(base_dir, DEFAULT_LOGO_REL_PATH)
    if candidate and os.path.isfile(candidate):
        return candidate
    static_root = str(getattr(settings, 'STATIC_ROOT', '') or '')
    fallback = os.path.join(static_root, 'NanaBill_fintech_logo.jpg')
    if fallback and os.path.isfile(fallback):
        return fallback
    return ''


def _get_safe_logo_path(config):
    """
    Returns a verified filesystem path for config.logo strictly inside MEDIA_ROOT,
    or falls back to the bundled default NanaBill logo.
    """
    if config is not None and getattr(config, 'logo', None):
        try:
            raw_path = config.logo.path
            media_root = str(getattr(settings, 'MEDIA_ROOT', '') or '')
            if raw_path and media_root:
                real_media = os.path.realpath(media_root)
                real_logo = os.path.realpath(raw_path)
                if os.path.commonpath([real_media, real_logo]) == real_media and os.path.isfile(real_logo):
                    return real_logo
        except Exception:
            pass
    return _get_default_logo_path()


def _build_version_token(config, logo_path, name, primary_color, secondary_color):
    mtime = '0'
    fsize = '0'
    if logo_path:
        try:
            st = os.stat(logo_path)
            mtime = str(int(st.st_mtime))
            fsize = str(st.st_size)
        except OSError:
            pass
    cfg_pk = str(getattr(config, 'pk', '') or 'default')
    raw = f'nb-pwa-v1|{cfg_pk}|{os.path.basename(logo_path)}|{mtime}|{fsize}|{name}|{primary_color}|{secondary_color}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]


def _has_custom_branding(config, logo_path, name, primary_color, secondary_color):
    if config is None:
        return False
    default_logo = _get_default_logo_path()
    has_custom_logo = bool(
        logo_path
        and (not default_logo or os.path.realpath(logo_path) != os.path.realpath(default_logo))
    )
    has_custom_name = bool(name and name.lower() != DEFAULT_APP_NAME.lower())
    has_custom_colors = (
        primary_color != DEFAULT_PRIMARY_COLOR
        or secondary_color not in (DEFAULT_SECONDARY_COLOR, '#C59B27')
    )
    return has_custom_logo or has_custom_name or has_custom_colors


def get_pwa_meta(request, config=_UNSET, allow_query_token=False):
    """
    Builds consistent PWA metadata for templates and manifest_view.
    Uses _UNSET so passing config=None explicitly forces default NanaBill branding.
    Keeps manifest_url stable (no ?v=) while cache-busting icon URLs with ?v=.
    """
    cfg = _resolve_pwa_config(request, allow_query_token=allow_query_token) if config is _UNSET else config
    name = (getattr(cfg, 'institution_name', None) or '').strip() if cfg else ''
    if not name:
        name = DEFAULT_APP_NAME
    primary_color = _safe_hex_color(getattr(cfg, 'primary_color', None) if cfg else '', DEFAULT_PRIMARY_COLOR)
    secondary_color = _safe_hex_color(getattr(cfg, 'secondary_color', None) if cfg else '', DEFAULT_SECONDARY_COLOR)
    logo_path = _get_safe_logo_path(cfg)
    version = _build_version_token(cfg, logo_path, name, primary_color, secondary_color)

    has_custom = _has_custom_branding(cfg, logo_path, name, primary_color, secondary_color)
    brand_token = make_brand_token(cfg.pk) if (has_custom and getattr(cfg, 'pk', None)) else ''

    if brand_token:
        app_id = f'/?b={brand_token}'
        start_url = f'/account/login/?source=pwa&b={brand_token}'
        manifest_url = f'/manifest.webmanifest?b={brand_token}'
        icon_query = f'?b={brand_token}&v={version}'
    else:
        app_id = '/'
        start_url = '/account/login/?source=pwa'
        manifest_url = '/manifest.webmanifest'
        icon_query = f'?v={version}'

    return {
        'name': name,
        'short_name': _make_short_name(name),
        'theme_color': primary_color,
        'background_color': primary_color,
        'secondary_color': secondary_color,
        'version': version,
        'logo_path': logo_path,
        'has_custom_branding': has_custom,
        'brand_token': brand_token,
        'app_id': app_id,
        'start_url': start_url,
        'manifest_url': manifest_url,
        'icon_180_url': f'/pwa/icon/180/any/{icon_query}',
        'icon_192_url': f'/pwa/icon/192/any/{icon_query}',
        'icon_512_url': f'/pwa/icon/512/any/{icon_query}',
        'icon_192_maskable_url': f'/pwa/icon/192/maskable/{icon_query}',
        'icon_512_maskable_url': f'/pwa/icon/512/maskable/{icon_query}',
    }


def _choose_background_rgb(rgba_img, primary_color):
    """
    Returns (bg_rgb, has_opaque_border):
    - If the logo's outer edge pixels are opaque, sample the border color so padding blends naturally.
    - If the logo is transparent (e.g. from AI Remove BG), use primary_color—unless both
      the logo ink and primary_color are dark, in which case fall back to crisp white.
    """
    w, h = rgba_img.size
    mx = max(0, w - 1)
    my = max(0, h - 1)
    sample_coords = [
        (0, 0), (mx, 0), (0, my), (mx, my),
        (mx // 2, 0), (mx // 2, my), (0, my // 2), (mx, my // 2),
    ]
    opaque_border = []
    for x, y in sample_coords:
        r, g, b, a = rgba_img.getpixel((x, y))
        if a >= 240:
            opaque_border.append((r, g, b))

    if len(opaque_border) >= 6:
        avg_r = round(sum(p[0] for p in opaque_border) / len(opaque_border))
        avg_g = round(sum(p[1] for p in opaque_border) / len(opaque_border))
        avg_b = round(sum(p[2] for p in opaque_border) / len(opaque_border))
        return (avg_r, avg_g, avg_b), True

    primary_rgb = _hex_to_rgb(primary_color)
    thumb = rgba_img.copy()
    thumb.thumbnail((48, 48))
    vis_lums = []
    for r, g, b, a in thumb.getdata():
        if a >= 120:
            vis_lums.append(_relative_luminance((r, g, b)))
    if vis_lums:
        avg_lum = sum(vis_lums) / len(vis_lums)
        primary_lum = _relative_luminance(primary_rgb)
        if avg_lum < 0.22 and primary_lum < 0.22:
            return (255, 255, 255), False
        if avg_lum > 0.78 and primary_lum > 0.78:
            return _hex_to_rgb(DEFAULT_PRIMARY_COLOR), False

    return primary_rgb, False


def _render_icon_png(logo_path, size, purpose, primary_color):
    from PIL import Image

    resampling = getattr(Image, 'Resampling', Image).LANCZOS
    with Image.open(logo_path) as src:
        if (src.width * src.height) > MAX_ICON_SOURCE_PIXELS:
            raise ValueError('Source logo exceeds maximum allowed pixel dimensions.')
        rgba = src.convert('RGBA')

    bg_rgb, has_opaque_border = _choose_background_rgb(rgba, primary_color)

    if not has_opaque_border:
        bbox = rgba.getbbox()
        if bbox:
            rgba = rgba.crop(bbox)

    force_opaque = (purpose == 'maskable') or (size == 180)
    if purpose == 'maskable':
        fill_ratio = 0.78  # Safely inside Android's 80% adaptive mask circle
    elif size == 180:
        fill_ratio = 0.90 if has_opaque_border else 0.84
    else:
        fill_ratio = 0.92 if has_opaque_border else 0.90

    target_box = max(16, int(round(size * fill_ratio)))
    rgba.thumbnail((target_box, target_box), resampling)

    offset_x = (size - rgba.width) // 2
    offset_y = (size - rgba.height) // 2

    if force_opaque or has_opaque_border:
        canvas = Image.new('RGB', (size, size), bg_rgb)
        canvas.paste(rgba, (offset_x, offset_y), rgba)
    else:
        canvas = Image.new('RGBA', (size, size), (0, 0, 0, 0))
        canvas.paste(rgba, (offset_x, offset_y), rgba)

    out = io.BytesIO()
    canvas.save(out, format='PNG', optimize=True)
    return out.getvalue()


@require_GET
def manifest_view(request):
    cfg = _resolve_request_config(request)
    meta = get_pwa_meta(request, config=cfg)
    payload = {
        'id': meta['app_id'],
        'name': meta['name'],
        'short_name': meta['short_name'],
        'description': f"{meta['name']} — Invoicing, Tax, Payroll, Inventory & Accounting Suite",
        'start_url': meta['start_url'],
        'scope': '/',
        'display': 'standalone',
        'orientation': 'portrait-primary',
        'theme_color': meta['theme_color'],
        'background_color': meta['background_color'],
        'icons': [
            {
                'src': meta['icon_192_url'],
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': meta['icon_512_url'],
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': meta['icon_192_maskable_url'],
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'maskable',
            },
            {
                'src': meta['icon_512_maskable_url'],
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'maskable',
            },
        ],
    }
    response = HttpResponse(
        json.dumps(payload, ensure_ascii=False),
        content_type='application/manifest+json; charset=utf-8',
    )
    response['Cache-Control'] = 'no-cache, private, max-age=0'
    response['Vary'] = 'Cookie'
    return response


@require_GET
def pwa_icon_view(request, size, purpose):
    if size not in ALLOWED_ICON_SIZES or purpose not in ALLOWED_ICON_PURPOSES:
        raise Http404('Invalid icon specification.')

    cfg = _resolve_request_config(request)
    meta = get_pwa_meta(request, config=cfg)
    logo_path = meta['logo_path']
    if not logo_path:
        raise Http404('Logo asset not found.')

    cache_key = f"nb_pwa_icon_v1:{meta['version']}:{size}:{purpose}"
    png_bytes = cache.get(cache_key)
    if png_bytes is None:
        try:
            png_bytes = _render_icon_png(logo_path, size, purpose, meta['theme_color'])
        except Exception:
            fallback_path = _get_default_logo_path()
            if fallback_path and fallback_path != logo_path:
                try:
                    png_bytes = _render_icon_png(fallback_path, size, purpose, meta['theme_color'])
                except Exception:
                    png_bytes = None
            if png_bytes is None:
                try:
                    with open(logo_path, 'rb') as fh:
                        raw_bytes = fh.read()
                    content_type = 'image/png' if logo_path.lower().endswith('.png') else 'image/jpeg'
                    resp = HttpResponse(raw_bytes, content_type=content_type)
                    resp['Cache-Control'] = 'private, max-age=3600'
                    resp['Vary'] = 'Cookie'
                    return resp
                except OSError:
                    raise Http404('Unable to read logo asset.')
        if png_bytes is not None:
            cache.set(cache_key, png_bytes, timeout=ICON_CACHE_TTL_SECONDS)

    response = HttpResponse(png_bytes, content_type='image/png')
    response['Cache-Control'] = 'private, max-age=86400'
    response['Vary'] = 'Cookie'
    return response


@require_GET
def service_worker_view(request):
    """
    Security-first service worker: never caches authenticated HTML, APIs, PDFs,
    form submissions, or CSRF tokens. Only pre-caches /offline/ for offline
    navigation fallback.
    """
    sw_js = """'use strict';
const CACHE_NAME = 'nanabill-offline-v1';
const OFFLINE_URL = '/offline/';

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.add(new Request(OFFLINE_URL, { credentials: 'same-origin' })))
      .catch(() => {})
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys
          .filter((key) => key.startsWith('nanabill-offline-') && key !== CACHE_NAME)
          .map((key) => caches.delete(key))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (!req || req.method !== 'GET') return;

  let url;
  try {
    url = new URL(req.url);
  } catch (e) {
    return;
  }
  if (url.origin !== self.location.origin) return;

  // Never intercept or cache APIs, admin, webhooks, PDFs, or auth posts
  if (req.mode !== 'navigate') return;

  event.respondWith(
    fetch(req).catch(() => caches.match(OFFLINE_URL).then((cached) => {
      if (cached) return cached;
      return new Response(
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        + '<title>Offline</title><body style="font-family:sans-serif;text-align:center;padding:3rem;background:#06142a;color:#f8fafc;">'
        + '<h2>You are offline</h2><p>Reconnect to the internet and reload.</p>'
        + '<button onclick="location.reload()" style="padding:10px 20px;border-radius:10px;border:none;background:#d4af37;color:#030a17;font-weight:800;">Try Again</button></body>',
        { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
      );
    }))
  );
});
"""
    response = HttpResponse(sw_js, content_type='application/javascript; charset=utf-8')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
    return response


@require_GET
def offline_view(request):
    """
    Self-contained, zero-Bootstrap, zero-CDN offline screen cached by /sw.js.
    Contains no sensitive or financial data.
    """
    cfg = _resolve_request_config(request)
    meta = get_pwa_meta(request, config=cfg)
    safe_name = html.escape(meta['name'])
    primary = meta['theme_color']
    secondary = meta['secondary_color']

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="{primary}">
<title>{safe_name} — Offline</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    min-height: 100vh;
    min-height: 100dvh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 1.5rem;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: linear-gradient(155deg, {primary} 0%, #030a17 100%);
    color: #f8fafc;
  }}
  .nb-off-card {{
    width: 100%;
    max-width: 420px;
    padding: 2.25rem 1.75rem;
    border-radius: 24px;
    background: rgba(6, 18, 38, 0.92);
    border: 1.5px solid {secondary};
    box-shadow: 0 28px 65px rgba(0, 0, 0, 0.55);
    text-align: center;
  }}
  .nb-off-icon {{
    width: 64px;
    height: 64px;
    margin: 0 auto 1.2rem;
    border-radius: 18px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid {secondary};
    color: {secondary};
  }}
  h1 {{
    font-size: 1.3rem;
    font-weight: 800;
    margin-bottom: 0.55rem;
    letter-spacing: -0.02em;
  }}
  .nb-off-brand {{
    font-size: 0.7rem;
    font-weight: 800;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: {secondary};
    margin-bottom: 0.5rem;
  }}
  p {{
    font-size: 0.88rem;
    line-height: 1.58;
    color: #cbd5e1;
    margin-bottom: 1.5rem;
  }}
  button {{
    width: 100%;
    padding: 0.85rem 1.25rem;
    border: none;
    border-radius: 12px;
    background: {secondary};
    color: #030a17;
    font-size: 0.86rem;
    font-weight: 800;
    letter-spacing: 0.03em;
    cursor: pointer;
  }}
  button:active {{ transform: scale(0.98); }}
</style>
</head>
<body>
  <main class="nb-off-card">
    <div class="nb-off-icon" aria-hidden="true">
      <svg width="30" height="30" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
        <line x1="2" y1="2" x2="22" y2="22"></line>
        <path d="M8.5 16.5a5 5 0 0 1 7 0"></path>
        <path d="M2 8.82a15 15 0 0 1 4.17-2.65"></path>
        <path d="M10.66 5c4.01-.36 8.14.9 11.34 3.76"></path>
        <path d="M16.85 11.25a10 10 0 0 1 2.22 1.68"></path>
        <path d="M5 13a10 10 0 0 1 5.24-2.76"></path>
        <line x1="12" y1="20" x2="12.01" y2="20"></line>
      </svg>
    </div>
    <div class="nb-off-brand">{safe_name}</div>
    <h1>No Internet Connection</h1>
    <p>For the security of your financial records, live data requires an active connection. Reconnect and tap below to reload.</p>
    <button type="button" onclick="window.location.reload()">Try Again</button>
  </main>
</body>
</html>
"""
    response = HttpResponse(doc, content_type='text/html; charset=utf-8')
    response['Cache-Control'] = 'no-cache, private, max-age=0'
    response['Vary'] = 'Cookie'
    return response
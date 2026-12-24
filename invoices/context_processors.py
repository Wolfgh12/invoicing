import os
import time

from django.conf import settings

from .ai_copilot_engine import (
    can_access_ai_page_context,
    get_page_copilot_ui_meta,
    resolve_page_context_from_url_name,
)
from .ai_reports_engine import AI_LEGAL_DISCLAIMER
from .pwa_views import get_pwa_meta
from .licensing import (
    can_audit_inventory,
    can_manage_branches,
    can_manage_inventory,
    can_manage_team,
    can_view_cost_price,
    can_view_inventory,
    can_view_ledger,
    can_view_payroll,
    can_view_reports,
    can_view_settings,
    get_effective_branch_scope,
    get_license_status,
    get_or_create_user_profile,
    get_primary_system_config,
    get_request_workspace,
    is_accountant,
    is_platform_architect,
    is_workspace_owner,
)


def system_config(request):
    """
    Provides the authenticated user's isolated Business Vault (`config`),
    that vault's live License seat capacity, strict least-privilege RBAC flags,
    Corporate Branch Account scope, and Page-Aware AskNanaBill AI Copilot metadata.
    """
    user = getattr(request, 'user', None)
    is_authed = bool(user and getattr(user, 'is_authenticated', False))

    if is_authed:
        workspace = get_request_workspace(request)
        config = workspace
    else:
        workspace = None
        config = get_primary_system_config()

    license_info = get_license_status(workspace if is_authed else config)
    user_profile = get_or_create_user_profile(user) if is_authed else None
    active_branch, can_switch_branch, available_branches = get_effective_branch_scope(request, workspace)
    must_change_password = bool(
        is_authed
        and not user.is_superuser
        and user_profile is not None
        and getattr(user_profile, 'must_change_password', False)
    )

    ai_copilot_meta = None
    if is_authed and workspace is not None and not must_change_password and getattr(settings, 'ASK_NANABILL_AI_ENABLED', True):
        resolver = getattr(request, 'resolver_match', None)
        url_name = getattr(resolver, 'url_name', '') if resolver else ''
        page_ctx = resolve_page_context_from_url_name(url_name)
        if page_ctx and can_access_ai_page_context(user, page_ctx):
            meta = get_page_copilot_ui_meta(page_ctx, config=workspace)
            if meta:
                ai_copilot_meta = dict(meta)
                ai_copilot_meta['disclaimer'] = AI_LEGAL_DISCLAIMER
                ai_copilot_meta['hybrid_live'] = any(
                    bool((val or '').strip())
                    for val in (
                        getattr(settings, 'GEMINI_API_KEY', ''),
                        os.getenv('GROQ_API_KEY', ''),
                        os.getenv('OPENROUTER_API_KEY', ''),
                        os.getenv('MISTRAL_API_KEY', ''),
                        os.getenv('CF_AI_TOKEN', ''),
                        os.getenv('CEREBRAS_API_KEY', ''),
                    )
                )

    low_stock_count = 0
    inventory_enabled = bool(is_authed and workspace and not must_change_password and getattr(workspace, 'enable_inventory', False))
    if inventory_enabled:
        try:
            from .inventory_engine import get_low_stock_alert_count
            low_stock_count = get_low_stock_alert_count(workspace, active_branch)
        except Exception:
            low_stock_count = 0

    wa_handoff_payload = None
    if is_authed and workspace is not None and not must_change_password and hasattr(request, 'session'):
        is_html_get = (
            getattr(request, 'method', '') == 'GET'
            and request.headers.get('X-Requested-With') != 'XMLHttpRequest'
            and request.META.get('HTTP_SEC_FETCH_DEST') not in ('empty', 'image', 'script', 'style', 'font')
            and 'text/html' in (request.META.get('HTTP_ACCEPT') or 'text/html')
        )
        if is_html_get and 'nb_wa_handoff_v1' in request.session:
            raw_handoff = request.session.pop('nb_wa_handoff_v1', None)
            if isinstance(raw_handoff, dict):
                age_sec = time.time() - float(raw_handoff.get('created_ts') or 0)
                if (
                    raw_handoff.get('workspace_id') == workspace.id
                    and raw_handoff.get('user_id') == user.id
                    and 0 <= age_sec <= 180
                ):
                    wa_handoff_payload = {
                        'doc_type': str(raw_handoff.get('doc_type') or 'INVOICE'),
                        'badge_label': str(raw_handoff.get('badge_label') or 'Ready for WhatsApp'),
                        'title': str(raw_handoff.get('title') or 'Send via WhatsApp'),
                        'subtitle': str(raw_handoff.get('subtitle') or ''),
                        'client_name': str(raw_handoff.get('client_name') or 'Client'),
                        'client_phone_display': str(raw_handoff.get('client_phone_display') or ''),
                        'wa_phone': str(raw_handoff.get('wa_phone') or ''),
                        'has_phone': bool(raw_handoff.get('has_phone')),
                        'edit_client_url': str(raw_handoff.get('edit_client_url') or ''),
                        'has_pay_link': bool(raw_handoff.get('has_pay_link')),
                        'doc_number': str(raw_handoff.get('doc_number') or ''),
                        'amount_summary': str(raw_handoff.get('amount_summary') or ''),
                        'message_text': str(raw_handoff.get('message_text') or ''),
                    }

    is_payroll_only = bool(
        is_authed
        and not user.is_superuser
        and user_profile is not None
        and getattr(user_profile, 'is_payroll_only', False)
    )
    pwa_meta = None
    try:
        req_path = (getattr(request, 'path', '') or '').rstrip('/')
        is_login_route = (req_path == '/account/login')
        if is_authed:
            raw_pwa = get_pwa_meta(request, config=None if is_payroll_only else workspace)
            from_token = False
        elif is_login_route and 'b' in request.GET:
            raw_pwa = get_pwa_meta(request, allow_query_token=True)
            from_token = bool(isinstance(raw_pwa, dict) and raw_pwa.get('has_custom_branding'))
        else:
            raw_pwa = get_pwa_meta(request, config=None)
            from_token = False

        if isinstance(raw_pwa, dict):
            raw_pwa.pop('logo_path', None)
            raw_pwa['from_brand_token'] = from_token
            pwa_meta = raw_pwa
    except Exception:
        pwa_meta = None

    return {
        'config': config,
        'workspace': workspace,
        'license_info': license_info,
        'user_profile': user_profile,
        'is_platform_architect': is_platform_architect(user),
        'is_workspace_owner': is_workspace_owner(user),
        'is_accountant': is_accountant(user),
        'can_view_reports': can_view_reports(user),
        'can_view_ledger': can_view_ledger(user),
        'can_view_payroll': can_view_payroll(user),
        'can_view_settings': can_view_settings(user),
        'can_view_inventory': can_view_inventory(user, workspace),
        'can_manage_inventory': can_manage_inventory(user, workspace),
        'can_audit_inventory': can_audit_inventory(user, workspace),
        'can_view_cost_price': can_view_cost_price(user),
        'inventory_enabled': inventory_enabled,
        'low_stock_count': low_stock_count,
        'can_manage_team': can_manage_team(user),
        'can_manage_branches': can_manage_branches(user, workspace),
        'active_branch': active_branch,
        'can_switch_branch': can_switch_branch,
        'available_branches': available_branches,
        'must_change_password': must_change_password,
        'ai_copilot_meta': ai_copilot_meta,
        'wa_handoff_payload': wa_handoff_payload,
        'pwa_meta': pwa_meta,
    }
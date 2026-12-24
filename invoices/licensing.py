"""
NanaBill Multi-Tenant Business Vault Isolation, Atomic License Seat Enforcement,
3-Tier Role Boundary & Corporate Branch Accounts Engine.

Security guarantees (Fail-Closed by Default):
1. Every business onboarded in Admin gets its own sealed SystemConfiguration vault.
2. Every database query (clients, invoices, payments, receipts, expenses, ledgers,
   reports, emails, WhatsApp, branches, team members, activity logs) is strictly
   filtered by the authenticated user's Business Vault (workspace).
3. Non-superusers without a valid workspace fail CLOSED (queryset.none()) — they
   can never fall back to another business's vault.
4. Seat limits are enforced atomically per Business Vault via select_for_update()
   so concurrent or scripted requests cannot bypass an Individual vault's 6-login cap.
5. On Corporate vaults, Branch Managers & Staff are strictly locked server-side to
   their assigned Branch Account inside their Business Vault.
6. Deactivating/revoking any user immediately purges all of their active server sessions.
"""
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from .models import Branch, PortalUserProfile, SystemConfiguration

ACTIVE_BRANCH_SESSION_KEY = 'nb_active_branch_id_v1'


def get_primary_system_config():
    """Returns the primary platform vault (ID #1) used for public landing & global superuser fallback."""
    config = SystemConfiguration.objects.order_by('id').first()
    if not config:
        config = SystemConfiguration.objects.create(id=1, institution_name='NanaBill')
    return config


def get_or_create_user_profile(user):
    """
    Safely retrieves a PortalUserProfile for any authenticated user.
    Superusers without a profile auto-link to the primary platform vault;
    non-superusers without a profile remain unassigned (workspace=None -> fail closed)
    until explicitly placed into a Business Vault by the Platform Architect or Owner.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    try:
        return user.portal_profile
    except PortalUserProfile.DoesNotExist:
        if user.is_superuser:
            profile, _ = PortalUserProfile.objects.get_or_create(
                user=user,
                defaults={
                    'role': 'OWNER',
                    'workspace': get_primary_system_config(),
                },
            )
            return profile
        profile, _ = PortalUserProfile.objects.get_or_create(
            user=user,
            defaults={'role': 'STAFF', 'workspace': None},
        )
        return profile
    except Exception:
        return None


def get_user_workspace(user):
    """
    Resolves the strict Business Vault (SystemConfiguration) for a given User.
    - Authenticated user with profile.workspace -> returns that exact vault.
    - Superuser with no profile.workspace -> falls back to the primary platform vault.
    - Non-superuser with no profile.workspace -> returns None (FAILS CLOSED).
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    profile = get_or_create_user_profile(user)
    if profile and profile.workspace_id:
        return profile.workspace
    if user.is_superuser:
        primary = get_primary_system_config()
        if profile and not profile.workspace_id:
            profile.workspace = primary
            profile.save(update_fields=['workspace', 'updated_at'])
        return primary
    return None


def get_request_workspace(request):
    """
    Returns (and caches on the request object) the active Business Vault for
    authenticated requests, or None for anonymous/unassigned requests.
    """
    if request is None:
        return None
    if hasattr(request, '_nb_workspace_resolved'):
        return request._nb_workspace_resolved

    user = getattr(request, 'user', None)
    ws = get_user_workspace(user) if (user and getattr(user, 'is_authenticated', False)) else None
    request._nb_workspace_resolved = ws
    return ws


def get_system_config(request=None, workspace=None):
    """
    Resolves the active Business Vault configuration:
    1) Explicit workspace argument if provided.
    2) Authenticated user's Business Vault from request.
    3) Primary platform config only for unauthenticated public pages (landing/login).
    """
    if workspace is not None:
        return workspace
    if request is not None:
        user = getattr(request, 'user', None)
        if user and getattr(user, 'is_authenticated', False):
            return get_request_workspace(request)
    return get_primary_system_config()


def is_platform_architect(user):
    """True strictly for Django Superusers (Platform Architect / Wolvatarr Admin)."""
    return bool(user and getattr(user, 'is_authenticated', False) and user.is_superuser)


def is_payroll_only_user(user):
    """
    True for active or inactive Non-Desk Staff (Payroll-Only) records that are
    never allowed to authenticate into or use the web portal.
    """
    if not user or not getattr(user, 'is_authenticated', False) or user.is_superuser:
        return False
    profile = get_or_create_user_profile(user)
    return bool(profile and profile.is_payroll_only)


def is_workspace_owner(user):
    """
    True for Platform Architects (Superusers) and designated Client Workspace Owners
    who belong to a valid Business Vault.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if user.is_superuser:
        return True
    if is_payroll_only_user(user):
        return False
    profile = get_or_create_user_profile(user)
    return bool(profile and profile.workspace_id and profile.role == 'OWNER')


def is_accountant(user):
    """True for designated Accountant logins belonging to a valid Business Vault."""
    if not user or not getattr(user, 'is_authenticated', False) or is_payroll_only_user(user):
        return False
    profile = get_or_create_user_profile(user)
    return bool(profile and profile.workspace_id and profile.role == 'ACCOUNTANT')


def is_branch_manager(user):
    """True for designated Branch Manager logins belonging to a valid Business Vault."""
    if not user or not getattr(user, 'is_authenticated', False) or is_payroll_only_user(user):
        return False
    profile = get_or_create_user_profile(user)
    return bool(profile and profile.workspace_id and profile.role == 'BRANCH_MANAGER')


def can_view_reports(user):
    """
    Fail-closed server-side permission guard for Executive Reports & PDF exports.
    - Owners / Platform Architects: always allowed.
    - Accountants: priority access (always allowed).
    - Branch Managers & Invoicing Staff: strictly controlled by Owner toggle (can_access_reports).
    """
    if not user or not getattr(user, 'is_authenticated', False) or is_payroll_only_user(user):
        return False
    if is_workspace_owner(user):
        return True
    profile = get_or_create_user_profile(user)
    if not profile or not profile.workspace_id:
        return False
    if profile.role == 'ACCOUNTANT':
        return True
    return bool(profile.can_access_reports)


def can_view_ledger(user):
    """
    Fail-closed server-side permission guard for General Ledger, Cashbook,
    Trial Balance, expense posting, reconciliation, and ledger exports.
    - Owners / Platform Architects: always allowed.
    - Accountants: priority access (always allowed).
    - Branch Managers & Invoicing Staff: strictly controlled by Owner toggle (can_access_ledger).
    """
    if not user or not getattr(user, 'is_authenticated', False) or is_payroll_only_user(user):
        return False
    if is_workspace_owner(user):
        return True
    profile = get_or_create_user_profile(user)
    if not profile or not profile.workspace_id:
        return False
    if profile.role == 'ACCOUNTANT':
        return True
    return bool(profile.can_access_ledger)


def can_view_settings(user):
    """
    Fail-closed server-side permission guard for Business Settings (Branding,
    Automation, Currencies). Note: Paystack Payouts, Team Management, and
    Wolvatarr Active Intercept ALWAYS remain locked strictly to Owners / Superusers.
    """
    if not user or not getattr(user, 'is_authenticated', False) or is_payroll_only_user(user):
        return False
    if is_workspace_owner(user):
        return True
    profile = get_or_create_user_profile(user)
    if not profile or not profile.workspace_id:
        return False
    return bool(profile.can_access_settings)


def can_view_inventory(user, config=None):
    """
    Fail-closed guard for viewing the Inventory & Stock module.
    Visible only when the Business Vault has enabled Inventory in Settings.
    """
    if not user or not getattr(user, 'is_authenticated', False) or is_payroll_only_user(user):
        return False
    cfg = config or get_user_workspace(user)
    if not cfg or not getattr(cfg, 'enable_inventory', False):
        return False
    return True


def can_manage_inventory(user, config=None):
    """
    Allows adding catalog items, logging restocks, and executing branch transfers:
    - Owners / Platform Architects: always allowed when Inventory is ON.
    - Accountants & Branch Managers: allowed when Inventory is ON.
    - Invoicing Staff: strictly controlled by Owner toggle (can_manage_inventory).
    """
    if not can_view_inventory(user, config=config):
        return False
    if is_workspace_owner(user):
        return True
    profile = get_or_create_user_profile(user)
    if not profile or not profile.workspace_id:
        return False
    if profile.role in ('ACCOUNTANT', 'BRANCH_MANAGER'):
        return True
    return bool(profile.can_manage_inventory)


def can_audit_inventory(user, config=None):
    """
    Only Workspace Owners / Platform Architects can post Stock-Take Audit adjustments
    (missing/lost/damaged write-offs) so staff can never cover up missing stock.
    """
    if not can_view_inventory(user, config=config):
        return False
    return is_workspace_owner(user)


def can_view_cost_price(user):
    """
    Protects wholesale buying prices and profit margins strictly for Owners & Accountants.
    Standard sales/invoicing staff see selling prices and stock levels only.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if is_workspace_owner(user) or is_accountant(user):
        return True
    return False


def can_manage_team(user):
    return is_workspace_owner(user)


def can_view_payroll(user):
    """
    Payroll & Salary figures are strictly confidential: restricted to Workspace Owners,
    Accountants, and Branch Managers (branch-isolated) inside the same Business Vault.
    Regular Invoicing Staff are strictly blocked (HTTP 403 / hidden menu).
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    return is_workspace_owner(user) or is_accountant(user) or is_branch_manager(user)


def can_manage_payroll(user):
    """Allows Workspace Owners and Accountants to maintain employees and draft payroll runs."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    return is_workspace_owner(user) or is_accountant(user)


def can_disburse_payroll(user):
    """
    Hard Maker-Checker Boundary: ONLY the Workspace Owner / Platform Architect may
    approve and seal payroll runs (always paired with fresh password + 2FA).
    """
    return is_workspace_owner(user)


def can_manage_branches(user, config=None):
    cfg = config or get_user_workspace(user)
    return bool(cfg and cfg.is_corporate_license and is_workspace_owner(user))


def count_occupied_seats(workspace=None):
    """
    Counts every active Desk and Non-Desk staff member consuming a license seat
    strictly inside `workspace`. Fails closed (returns 0) when workspace is None.
    Excludes only accounts flagged is_platform_architect=True (Wolvatarr maintenance logins).
    """
    if not workspace:
        return 0
    return (
        PortalUserProfile.objects.filter(
            workspace=workspace,
            user__is_active=True,
            is_platform_architect=False,
        )
        .count()
    )


def get_license_status(config=None):
    cfg = config
    if not cfg:
        return {
            'tier': 'INDIVIDUAL',
            'tier_label': 'Individual License',
            'tier_price_label': 'GH₵ 2,000 / year',
            'is_corporate': False,
            'seat_limit': 6,
            'used_seats': 0,
            'desk_seats': 0,
            'non_desk_seats': 0,
            'remaining_seats': 0,
            'can_add_seat': False,
            'active_branches_count': 0,
        }

    is_corp = bool(cfg.is_corporate_license)
    seat_limit = cfg.effective_seat_limit  # None on Corporate, int (default 6) on Individual
    seat_counts = PortalUserProfile.objects.filter(
        workspace=cfg,
        user__is_active=True,
        is_platform_architect=False,
    ).aggregate(
        total=Count('id'),
        non_desk=Count('id', filter=Q(staff_type='NON_DESK')),
    )
    used_seats = int(seat_counts.get('total') or 0)
    non_desk_seats = int(seat_counts.get('non_desk') or 0)
    desk_seats = max(0, used_seats - non_desk_seats)
    remaining_seats = None if is_corp else max(0, seat_limit - used_seats)
    can_add_seat = True if is_corp else (used_seats < seat_limit)
    active_branches_count = Branch.objects.filter(workspace=cfg, is_active=True).count()

    return {
        'tier': cfg.license_tier or 'INDIVIDUAL',
        'tier_label': 'Corporate License' if is_corp else 'Individual License',
        'tier_price_label': 'GH₵ 3,000 / year' if is_corp else 'GH₵ 2,000 / year',
        'is_corporate': is_corp,
        'seat_limit': seat_limit,
        'used_seats': used_seats,
        'desk_seats': desk_seats,
        'non_desk_seats': non_desk_seats,
        'remaining_seats': remaining_seats,
        'can_add_seat': can_add_seat,
        'active_branches_count': active_branches_count,
    }


def enforce_seat_limit_atomic(workspace=None, additional_seats=1, exclude_user_id=None):
    """
    Row-locked server-side seat guard scoped strictly to ONE Business Vault.
    Prevents concurrent or scripted requests from bypassing that business's 6-login cap.
    """
    if workspace is None:
        raise ValidationError("A valid Business Vault is required to issue a licensed login.")

    ws_id = workspace.pk if hasattr(workspace, 'pk') else workspace
    with transaction.atomic():
        cfg = SystemConfiguration.objects.select_for_update().filter(pk=ws_id).first()
        if not cfg:
            raise ValidationError("Selected Business Vault does not exist.")

        if cfg.is_corporate_license:
            return cfg

        limit = cfg.effective_seat_limit or 6
        qs = PortalUserProfile.objects.filter(
            workspace=cfg,
            user__is_active=True,
            is_platform_architect=False,
        )
        if exclude_user_id:
            qs = qs.exclude(user_id=exclude_user_id)

        current_used = qs.count()
        if (current_used + additional_seats) > limit:
            raise ValidationError(
                f"Individual License seat limit reached for {cfg.institution_name} ({current_used} of {limit} active seats used across Desk & Non-Desk staff). "
                f"Suspend an unused staff member or upgrade to the Corporate License (GH₵ 3,000/year) for unlimited seats and Branch Accounts."
            )
        return cfg


def revoke_user_sessions(user_id):
    """
    Immediately deletes every active Django session belonging to user_id
    so a suspended or revoked team member is booted out on their very next request.
    """
    if not user_id:
        return 0
    target_uid = str(user_id)
    removed = 0
    now = timezone.now()
    for sess in Session.objects.filter(expire_date__gte=now).iterator():
        try:
            data = sess.get_decoded()
        except Exception:
            continue
        if str(data.get('_auth_user_id') or '') == target_uid:
            sess.delete()
            removed += 1
    return removed


def get_effective_branch_scope(request, config=None):
    """
    Determines the active Branch Account scope strictly INSIDE the caller's Business Vault:
    - Unassigned / Individual Vault: returns (None, False, []).
    - Corporate Vault + Branch Staff/Manager with assigned branch in this vault:
        STRICTLY locked to their assigned branch (ignores URL/session tampering).
    - Corporate Vault + Owner / Head Office:
        Can switch freely between Consolidated (All Branches of THIS vault) or any Branch in THIS vault.
    Returns tuple: (active_branch, can_switch_branch, active_branches_list)
    """
    cfg = config if config is not None else get_request_workspace(request)
    if not cfg or not cfg.is_corporate_license:
        return None, False, []

    active_branches = list(
        Branch.objects.filter(workspace=cfg, is_active=True)
        .order_by('-is_head_office', 'name')
    )
    if not active_branches:
        return None, False, []

    user = getattr(request, 'user', None)
    if not user or not getattr(user, 'is_authenticated', False):
        return None, False, active_branches

    profile = get_or_create_user_profile(user)

    # Non-owner assigned to a specific branch is strictly locked to that branch (must belong to same vault)
    if not is_workspace_owner(user) and profile and profile.branch_id:
        locked_branch = next((b for b in active_branches if b.id == profile.branch_id), None)
        if locked_branch is None and profile.branch and profile.branch.workspace_id == cfg.id:
            locked_branch = profile.branch
        return locked_branch, False, [locked_branch] if locked_branch else []

    # Only Owners and Company-Wide Accountants (no forced branch) may switch across branches
    can_switch_all = is_workspace_owner(user) or bool(profile and profile.role == 'ACCOUNTANT' and not profile.branch_id)
    if not can_switch_all:
        request.session.pop(ACTIVE_BRANCH_SESSION_KEY, None)
        return None, False, []

    # Owners & Company-Wide Accountants can switch freely between Consolidated (All) or any Branch in THIS vault
    selected_id = request.session.get(ACTIVE_BRANCH_SESSION_KEY)
    if selected_id:
        matched = next((b for b in active_branches if str(b.id) == str(selected_id)), None)
        if matched:
            return matched, True, active_branches
        # Clean stale or cross-vault branch ID from session immediately
        request.session.pop(ACTIVE_BRANCH_SESSION_KEY, None)

    return None, True, active_branches


def scope_queryset_by_workspace(queryset, workspace, field_name='workspace'):
    """
    Hard tenant boundary. Fails CLOSED (returns queryset.none()) if workspace is None
    so unlinked accounts can never read any business's records.
    """
    if workspace is None:
        return queryset.none()
    return queryset.filter(**{field_name: workspace})


def scope_queryset_by_branch(queryset, active_branch, field_name='branch'):
    """Applies strict branch isolation to any queryset when a branch scope is active."""
    if active_branch is None:
        return queryset
    return queryset.filter(**{field_name: active_branch})


def scope_queryset_for_tenant(
    queryset,
    workspace,
    active_branch=None,
    workspace_field='workspace',
    branch_field='branch',
):
    """
    Single-call defense-in-depth helper: locks EVERY queryset first to the caller's
    Business Vault (fail-closed) and then to their active Corporate Branch (if any).
    """
    scoped = scope_queryset_by_workspace(queryset, workspace, field_name=workspace_field)
    if active_branch is not None:
        scoped = scoped.filter(**{branch_field: active_branch})
    return scoped
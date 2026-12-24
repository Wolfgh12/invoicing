"""
NanaBill Multi-Tenant Team Licensing & Corporate Branch Accounts Controller.

Security invariants:
- Strictly scoped to the authenticated user's Business Vault (`request` workspace).
- Cross-tenant Anti-IDOR: an Owner in Business A can never view, suspend, reset,
  or alter a user or branch belonging to Business B (returns HTTP 404/403).
- Atomic PostgreSQL row-locked seat enforcement per Business Vault
  (Individual = 6 seats; Corporate = Unlimited).
- Zero privilege escalation: portal UI can never create or modify Django Superusers,
  alter license_tier/license_seat_limit, or bypass Wolvatarr Active Intercept.
- Suspending/revoking a login immediately terminates all of that user's live sessions.
"""
import re
import secrets
import threading
import time as time_mod

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Count
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from .forms import (
    BranchAccountForm,
    ForcePasswordChangeForm,
    TeamMemberCreateForm,
    TeamMemberPasswordResetForm,
)
from .licensing import (
    ACTIVE_BRANCH_SESSION_KEY,
    can_manage_branches,
    can_manage_team,
    enforce_seat_limit_atomic,
    get_effective_branch_scope,
    get_license_status,
    get_or_create_user_profile,
    get_request_workspace,
    is_platform_architect,
    revoke_user_sessions,
)
from .models import ActivityLog, Branch, PortalUserProfile, SystemConfiguration
from .whatsapp_service import dispatch_whatsapp_staff_template, normalize_whatsapp_phone


def _safe_next_redirect(request, fallback='dashboard'):
    next_url = (request.POST.get('next') or request.META.get('HTTP_REFERER') or '').strip()
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(fallback)


def _generate_nondesk_username(first_name, last_name=''):
    base = re.sub(r'[^a-z0-9]+', '', f"{first_name}{last_name}".lower())[:14] or 'staff'
    while True:
        candidate = f"nd-{base}-{secrets.token_hex(3)}"[:30]
        if not User.objects.filter(username=candidate).exists():
            return candidate


def _get_portal_login_url(request):
    path = reverse('login')
    if getattr(settings, 'DEBUG', False) and request is not None:
        return request.build_absolute_uri(path)
    site_url = (getattr(settings, 'SITE_URL', '') or '').strip().rstrip('/')
    if site_url:
        return f"{site_url}{path}"
    if request is not None:
        return request.build_absolute_uri(path)
    return ""


def _send_staff_login_email_async(
    workspace,
    to_email,
    full_name,
    username,
    temp_password,
    role_label,
    branch_label,
    login_url,
    is_reset=False,
):
    """
    Dispatches Desk Staff temporary login credentials asynchronously over SMTP.
    Scrubs the temporary password from any exception logs.
    """
    from .views import _extract_valid_email

    clean_to = _extract_valid_email(to_email)
    if not clean_to or not workspace:
        return False

    ws_id = workspace.pk
    safe_name = (full_name or username or 'Team Member').strip()[:120]

    def _worker():
        from django.db import close_old_connections
        from .views import (
            _build_transactional_email,
            _get_email_safe_url,
            _send_email_with_fresh_connection,
            get_dynamic_mail_setup,
        )

        close_old_connections()
        try:
            cfg = SystemConfiguration.objects.filter(pk=ws_id).first()
            if not cfg:
                return
            connection, from_email, reply_email, sender_name = get_dynamic_mail_setup(cfg)
            safe_login_url = _get_email_safe_url(login_url)

            if is_reset:
                subject = f"Your {sender_name} Portal Password Has Been Reset"[:255]
                heading = "Password Reset — Action Required"
                badge = "Password Reset"
                intro = [
                    f"An administrator at {sender_name} reset your portal password. Use the temporary credentials below to sign back in."
                ]
            else:
                subject = f"Your {sender_name} Portal Login Access"[:255]
                heading = f"Welcome to {sender_name}"
                badge = "Portal Login Access"
                intro = [
                    f"Your {sender_name} portal account is ready. Use the temporary credentials below to sign in."
                ]

            rows = [
                ("Role", role_label or "Staff"),
                ("Branch", branch_label or "Main Desk / All Branches"),
                ("Username", username),
                ("Temporary Password", temp_password),
                ("Required Next Step", "Change password immediately on sign-in"),
            ]
            closing = (
                "For your security, you will be required to set a new personal password immediately after signing in. "
                "Never share your credentials, delete this email once you have updated your password, and set up 2FA for extra protection."
            )
            url_line = f"\nSign In URL: {safe_login_url}\n" if safe_login_url else "\nSign In URL: Ask your administrator for the portal link.\n"
            plain_body = (
                f"Hello {safe_name},\n\n"
                f"{intro[0]}\n\n"
                + "\n".join(f"• {k}: {v}" for k, v in rows)
                + url_line
                + f"\n{closing}\n\nKind regards,\n{sender_name}"
            )
            msg = _build_transactional_email(
                subject=subject,
                text_body=plain_body,
                from_email=from_email,
                to_emails=[clean_to],
                reply_to=[reply_email],
                connection=connection,
                config=cfg,
                sender_name=sender_name,
                heading=heading,
                greeting=f"Hello {safe_name},",
                intro_paragraphs=intro,
                summary_rows=rows,
                cta_url=safe_login_url,
                cta_label="Sign In & Change Password" if safe_login_url else "",
                closing_note=closing,
                doc_badge=badge,
                footer_note="Confidential staff login notice. If you did not expect this email, contact your administrator immediately.",
                sign_off_name=sender_name,
            )
            _send_email_with_fresh_connection(msg, label="STAFF LOGIN EMAIL")
        except Exception as err:
            safe_err = str(err).replace(str(temp_password or ''), '***') if temp_password else str(err)
            print(f"STAFF LOGIN EMAIL NOTE: {safe_err[:200]}")
        finally:
            close_old_connections()

    threading.Thread(target=_worker, daemon=True, name="nanabill-staff-login-email").start()
    return True


def _queue_staff_whatsapp_handoff(
    request,
    workspace,
    full_name,
    raw_phone,
    username,
    temp_password,
    role_label,
    branch_label,
    login_url,
    is_reset=False,
):
    """
    Queues a one-time, owner-bound WhatsApp Handoff popup carrying Desk Staff
    temporary login credentials (reusing base.html's #nbWaHandoffModal).
    """
    from .views import _get_email_safe_url

    wa_digits = normalize_whatsapp_phone(raw_phone)
    if not wa_digits or not re.match(r'^[0-9]{10,15}$', wa_digits):
        return False

    biz_name = (workspace.institution_name.strip() if (workspace and workspace.institution_name) else "NanaBill")
    safe_name = (full_name or username or "Team Member").strip()[:80]
    formatted_phone = f"+{wa_digits}"
    safe_login_url = _get_email_safe_url(login_url)
    divider = "────────────────────"

    if is_reset:
        subtitle_line = "Password Reset — Action Required"
        intro_line = f"Your *{biz_name}* portal password has been reset. Use these temporary credentials to sign in:"
        badge_label = "Password Reset Ready"
        modal_title = f"Send New Password to {safe_name}"
        modal_sub = "Tap below to send their updated temporary password on WhatsApp. They will be forced to change it on next sign-in."
    else:
        subtitle_line = "Official Portal Login Access"
        intro_line = f"Welcome to *{biz_name}*! Your portal account is ready. Use these temporary credentials to sign in:"
        badge_label = "Login Access Ready"
        modal_title = f"Send Login Access to {safe_name}"
        modal_sub = "Tap below to send their username and temporary password on WhatsApp. They will be forced to change it on first sign-in."

    lines = [
        f"*{biz_name.upper()}*",
        f"_{subtitle_line}_",
        divider,
        f"Hello *{safe_name}*,",
        "",
        intro_line,
        "",
        f"> *Role:* {role_label or 'Staff'}",
        f"> *Branch:* {branch_label or 'Main Desk / All Branches'}",
        f"> *Username:* `{username}`",
        f"> *Temporary Password:* `{temp_password}`",
    ]
    if safe_login_url:
        lines.extend(["", "*Sign In Here:*", safe_login_url])
    lines.extend([
        "",
        "⚠️ *Security Notice:* You will be required to change this temporary password immediately when you sign in. Please delete this message after changing it and set up 2FA.",
        divider,
    ])

    request.session['nb_wa_handoff_v1'] = {
        'workspace_id': workspace.id,
        'user_id': request.user.id,
        'created_ts': time_mod.time(),
        'doc_type': 'STAFF_ACCESS',
        'badge_label': badge_label,
        'title': modal_title,
        'subtitle': modal_sub,
        'client_name': safe_name,
        'client_phone_display': formatted_phone,
        'wa_phone': wa_digits,
        'has_phone': True,
        'edit_client_url': reverse('team_management'),
        'has_pay_link': False,
        'doc_number': f"@{username}",
        'amount_summary': "Must Change Password",
        'message_text': "\n".join(lines),
    }
    return True


def _deliver_staff_login_access(request, workspace, user_obj, profile, temp_password, is_reset=False):
    """
    Sends Desk Staff temporary credentials to Email and WhatsApp (API template if
    configured, otherwise 1-Click WhatsApp Handoff modal). Returns (email_queued, wa_mode).
    wa_mode is one of: 'api', 'handoff', 'none'.
    """
    full_label = (user_obj.get_full_name() or '').strip() or user_obj.username
    role_label = profile.get_role_display() if profile else 'Staff'
    branch_label = f"{profile.branch.name} ({profile.branch.code})" if (profile and profile.branch_id) else "Main Desk / All Branches"
    login_url = _get_portal_login_url(request)

    email_queued = False
    if (user_obj.email or '').strip():
        email_queued = _send_staff_login_email_async(
            workspace=workspace,
            to_email=user_obj.email,
            full_name=full_label,
            username=user_obj.username,
            temp_password=temp_password,
            role_label=role_label,
            branch_label=branch_label,
            login_url=login_url,
            is_reset=is_reset,
        )

    wa_mode = 'none'
    saved_phone = (profile.phone if profile else '') or ''
    if saved_phone:
        from .views import _get_email_safe_url

        biz_name = (workspace.institution_name.strip() if (workspace and workspace.institution_name) else "NanaBill")
        safe_url = _get_email_safe_url(login_url) or biz_name
        api_res = dispatch_whatsapp_staff_template(
            config=workspace,
            raw_phone=saved_phone,
            body_params=[full_label, biz_name, user_obj.username, temp_password, safe_url],
        )
        if api_res.get('sent'):
            wa_mode = 'api'
        elif _queue_staff_whatsapp_handoff(
            request=request,
            workspace=workspace,
            full_name=full_label,
            raw_phone=saved_phone,
            username=user_obj.username,
            temp_password=temp_password,
            role_label=role_label,
            branch_label=branch_label,
            login_url=login_url,
            is_reset=is_reset,
        ):
            wa_mode = 'handoff'

    return email_queued, wa_mode


@login_required
def team_management_view(request):
    """
    Executive Team & License Seat Manager + Corporate Branch Accounts console.
    Strictly isolated to the signed-in Owner's own Business Vault.
    """
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_team(request.user):
        messages.error(request, "Only the Workspace Owner or Administrator can manage licensed logins and branches.")
        return redirect('dashboard')

    license_info = get_license_status(workspace)

    # Strictly list ONLY users belonging to THIS Business Vault
    vault_users = list(
        User.objects.filter(portal_profile__workspace=workspace)
        .select_related('portal_profile', 'portal_profile__branch')
        .order_by('-is_active', '-is_superuser', 'username')
    )
    member_rows = []
    for u in vault_users:
        profile = get_or_create_user_profile(u)
        if profile and profile.is_platform_architect and not is_platform_architect(request.user):
            # Keep internal Wolvatarr maintenance accounts invisible to client owners
            continue
        member_rows.append({
            'user': u,
            'profile': profile,
            'is_self': u.pk == request.user.pk,
            'can_modify': (
                u.pk != request.user.pk
                and (is_platform_architect(request.user) or not u.is_superuser)
            ),
        })

    branches = list(
        Branch.objects.filter(workspace=workspace)
        .annotate(
            staff_count=Count('staff_profiles', distinct=True),
            client_count=Count('clients', distinct=True),
            invoice_count=Count('invoices', distinct=True),
        )
        .order_by('-is_head_office', '-is_active', 'name')
    )

    create_form = TeamMemberCreateForm(workspace=workspace, is_corporate=license_info['is_corporate'])
    branch_form = BranchAccountForm(workspace=workspace)
    reset_form = TeamMemberPasswordResetForm()

    return render(request, 'invoices/team_management.html', {
        'config': workspace,
        'license_info': license_info,
        'member_rows': member_rows,
        'branches': branches,
        'create_form': create_form,
        'branch_form': branch_form,
        'reset_form': reset_form,
        'role_choices': (
            [
                ('STAFF', 'Invoicing Staff'),
                ('BRANCH_MANAGER', 'Branch Manager'),
                ('ACCOUNTANT', 'Accountant (Finance & Audit)'),
                ('OWNER', 'Workspace Owner (Client Admin)'),
            ]
            if license_info['is_corporate']
            else [
                ('STAFF', 'Invoicing Staff'),
                ('ACCOUNTANT', 'Accountant (Finance & Audit)'),
                ('OWNER', 'Workspace Owner (Client Admin)'),
            ]
        ),
    })


@sensitive_post_parameters('password1', 'password2')
@login_required
@require_POST
def team_create_member_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_team(request.user):
        return HttpResponseForbidden("Owner clearance required.")

    staff_type = (request.POST.get('staff_type') or 'DESK').strip().upper()
    if staff_type == 'NON_DESK':
        first_name = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', str(request.POST.get('first_name') or '')).strip()[:60]
        last_name = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', str(request.POST.get('last_name') or '')).strip()[:60]
        raw_email = (request.POST.get('email') or '').strip().lower()[:254]
        raw_phone = (request.POST.get('phone') or '').strip()
        confirm_contact = str(request.POST.get('confirm_contact_active') or '').strip().lower() in ('on', 'true', '1', 'yes')

        if len(first_name) < 2:
            messages.error(request, "Enter a first name (at least 2 characters) for the Non-Desk staff member.")
            return redirect('team_management')

        phone_digits = normalize_whatsapp_phone(raw_phone)
        if not phone_digits or not re.match(r'^[0-9]{10,15}$', str(phone_digits)):
            messages.error(
                request,
                "Enter a valid WhatsApp phone number (e.g. 0241234567 or +233241234567) for this Non-Desk staff member."
            )
            return redirect('team_management')
        formatted_phone = f"+{phone_digits}"

        if raw_email:
            try:
                validate_email(raw_email)
            except ValidationError:
                messages.error(request, "Enter a valid email address or leave it blank.")
                return redirect('team_management')

        if not confirm_contact:
            messages.error(
                request,
                "Confirm that this WhatsApp number is active on WhatsApp before adding this staff member."
            )
            return redirect('team_management')

        branch = None
        if workspace.is_corporate_license:
            raw_branch = (request.POST.get('branch') or '').strip()
            if raw_branch:
                if not raw_branch.isdigit():
                    return HttpResponseForbidden("Invalid branch assignment.")
                branch = Branch.objects.filter(
                    pk=int(raw_branch),
                    workspace=workspace,
                    is_active=True,
                ).first()
                if branch is None:
                    return HttpResponseForbidden("Invalid branch assignment.")

        try:
            with transaction.atomic():
                enforce_seat_limit_atomic(workspace=workspace, additional_seats=1)
                internal_username = _generate_nondesk_username(first_name, last_name)
                new_user = User.objects.create_user(
                    username=internal_username,
                    email=raw_email,
                    password=None,
                    first_name=first_name,
                    last_name=last_name,
                    is_active=True,
                    is_staff=False,
                    is_superuser=False,
                )
                PortalUserProfile.objects.update_or_create(
                    user=new_user,
                    defaults={
                        'workspace': workspace,
                        'staff_type': 'NON_DESK',
                        'role': 'STAFF',
                        'branch': branch,
                        'phone': formatted_phone,
                        'must_change_password': False,
                        'can_access_reports': False,
                        'can_access_ledger': False,
                        'can_access_settings': False,
                        'can_manage_inventory': False,
                        'is_platform_architect': False,
                        'created_by': request.user,
                        'revoked_at': None,
                    },
                )
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
            return redirect('team_management')

        full_label = f"{first_name} {last_name}".strip()
        branch_note = f" [{branch.name} ({branch.code})]" if branch else ""
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='CREATE',
            action=f"Added Non-Desk (Payroll-Only) staff '{full_label}' ({internal_username}){branch_note}"[:255],
            ip_address=request.META.get('REMOTE_ADDR'),
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )
        messages.success(
            request,
            f"'{full_label}' added as Non-Desk Staff (Payroll-Only, no portal login){branch_note}. "
            f"WhatsApp {formatted_phone} saved. They now appear in the Payroll & Salaries dropdown ready for enrollment."
        )
        return redirect('team_management')

    form = TeamMemberCreateForm(request.POST, workspace=workspace, is_corporate=workspace.is_corporate_license)
    if not form.is_valid():
        for _, errs in form.errors.items():
            for err in errs:
                messages.error(request, f"{err}")
        return redirect('team_management')

    data = form.cleaned_data
    role = data['role']
    temp_password = data['password1']
    clean_email = data['email']
    formatted_phone = data['phone']
    branch = data.get('branch') if workspace.is_corporate_license else None
    if role == 'OWNER':
        branch = None
    if branch is not None and branch.workspace_id != workspace.id:
        return HttpResponseForbidden("Invalid branch assignment.")

    can_reports = True if role in ('OWNER', 'ACCOUNTANT') else bool(data.get('can_access_reports'))
    can_ledger = True if role in ('OWNER', 'ACCOUNTANT') else bool(data.get('can_access_ledger'))
    can_settings = True if role == 'OWNER' else bool(data.get('can_access_settings'))

    try:
        with transaction.atomic():
            enforce_seat_limit_atomic(workspace=workspace, additional_seats=1)
            new_user = User.objects.create_user(
                username=data['username'],
                email=clean_email,
                password=temp_password,
                first_name=(data.get('first_name') or '').strip(),
                last_name=(data.get('last_name') or '').strip(),
                is_active=True,
                is_staff=False,
                is_superuser=False,
            )
            profile, _ = PortalUserProfile.objects.update_or_create(
                user=new_user,
                defaults={
                    'workspace': workspace,
                    'staff_type': 'DESK',
                    'role': role,
                    'branch': branch,
                    'phone': formatted_phone,
                    'must_change_password': True,
                    'can_access_reports': can_reports,
                    'can_access_ledger': can_ledger,
                    'can_access_settings': can_settings,
                    'is_platform_architect': False,
                    'created_by': request.user,
                    'revoked_at': None,
                },
            )
    except ValidationError as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        messages.error(request, msg)
        return redirect('team_management')

    email_queued, wa_mode = _deliver_staff_login_access(
        request=request,
        workspace=workspace,
        user_obj=new_user,
        profile=profile,
        temp_password=temp_password,
        is_reset=False,
    )

    branch_note = f" [{branch.name} ({branch.code})]" if branch else ""
    perm_flags = [
        lbl for flag, lbl in (
            (can_reports, 'Reports'),
            (can_ledger, 'Ledgers'),
            (can_settings, 'Settings'),
        ) if flag
    ]
    perm_note = f" (Allowed: {', '.join(perm_flags)})" if perm_flags else " (Reports/Ledgers/Settings Blocked)"
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='CREATE',
        action=f"Issued licensed login '{new_user.username}' as {role}{branch_note}{perm_note} [must change password]"[:255],
        ip_address=request.META.get('REMOTE_ADDR'),
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )

    delivery_bits = []
    if email_queued:
        delivery_bits.append(f"emailed to {clean_email}")
    if wa_mode == 'api':
        delivery_bits.append(f"sent via WhatsApp API to {formatted_phone}")
    elif wa_mode == 'handoff':
        delivery_bits.append("queued for the WhatsApp popup below")
    delivery_note = f" Login access was {' and '.join(delivery_bits)}." if delivery_bits else ""

    messages.success(
        request,
        f"Login '{new_user.username}' created successfully{branch_note}.{delivery_note} "
        f"They will be required to change their temporary password on first sign-in."
    )
    return redirect('team_management')


@login_required
@require_POST
def team_toggle_member_view(request, user_id):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_team(request.user):
        return HttpResponseForbidden("Owner clearance required.")

    # Anti-IDOR: target user MUST belong to the caller's own Business Vault
    target = get_object_or_404(User, pk=user_id, portal_profile__workspace=workspace)
    if target.pk == request.user.pk:
        messages.error(request, "You cannot suspend your own active account.")
        return redirect('team_management')
    if target.is_superuser and not is_platform_architect(request.user):
        return HttpResponseForbidden("Cannot modify a Platform Architect account.")

    profile = get_or_create_user_profile(target)

    if target.is_active:
        target.is_active = False
        target.save(update_fields=['is_active'])
        if profile:
            profile.revoked_at = timezone.now()
            profile.save(update_fields=['revoked_at', 'updated_at'])
        kicked = revoke_user_sessions(target.pk)
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='AUTH',
            action=f"Suspended login '{target.username}' (terminated {kicked} active session(s))"[:255],
            ip_address=request.META.get('REMOTE_ADDR'),
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )
        messages.warning(
            request,
            f"Login '{target.username}' has been suspended and immediately signed out."
        )
    else:
        try:
            with transaction.atomic():
                if not (profile and profile.is_platform_architect):
                    enforce_seat_limit_atomic(workspace=workspace, additional_seats=1, exclude_user_id=target.pk)
                target.is_active = True
                target.save(update_fields=['is_active'])
                if profile:
                    profile.revoked_at = None
                    profile.save(update_fields=['revoked_at', 'updated_at'])
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
            return redirect('team_management')

        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='AUTH',
            action=f"Reactivated licensed login '{target.username}'"[:255],
            ip_address=request.META.get('REMOTE_ADDR'),
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )
        messages.success(request, f"Login '{target.username}' is now active again.")

    return redirect('team_management')


@login_required
@require_POST
def team_update_member_view(request, user_id):
    """
    Updates a team member's role, Corporate Branch Account, and granular
    Reports / General Ledger / Settings access permissions inside this vault.
    """
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_team(request.user):
        return HttpResponseForbidden("Owner clearance required.")

    target = get_object_or_404(User, pk=user_id, portal_profile__workspace=workspace)
    if target.pk == request.user.pk:
        messages.error(request, "You cannot change your own role from this panel.")
        return redirect('team_management')
    if target.is_superuser and not is_platform_architect(request.user):
        return HttpResponseForbidden("Cannot modify a Platform Architect account.")

    profile = get_or_create_user_profile(target)
    was_payroll_only = bool(profile and profile.is_payroll_only)
    raw_staff_type = (request.POST.get('staff_type') or (profile.staff_type if profile else 'DESK')).strip().upper()
    new_staff_type = 'NON_DESK' if raw_staff_type == 'NON_DESK' else 'DESK'

    if new_staff_type == 'NON_DESK':
        if target.is_superuser:
            messages.error(request, "Platform Architect accounts cannot be set to Non-Desk (Payroll-Only).")
            return redirect('team_management')
        if profile and profile.role == 'OWNER':
            messages.error(request, "Change this Workspace Owner's role to Staff first before switching them to Non-Desk (Payroll-Only).")
            return redirect('team_management')

        new_branch = None
        if workspace.is_corporate_license:
            raw_branch_id = (request.POST.get('branch_id') or '').strip()
            if raw_branch_id.isdigit():
                new_branch = Branch.objects.filter(
                    pk=int(raw_branch_id),
                    workspace=workspace,
                    is_active=True,
                ).first()

        profile.staff_type = 'NON_DESK'
        profile.role = 'STAFF'
        profile.branch = new_branch
        profile.can_access_reports = False
        profile.can_access_ledger = False
        profile.can_access_settings = False
        profile.can_manage_inventory = False
        try:
            profile.save(update_fields=[
                'staff_type', 'role', 'branch',
                'can_access_reports', 'can_access_ledger', 'can_access_settings',
                'can_manage_inventory', 'updated_at',
            ])
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
            return redirect('team_management')

        branch_note = f" -> {new_branch.name} ({new_branch.code})" if new_branch else " -> Head Office / All"
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='UPDATE',
            action=f"Set '{target.username}' to Non-Desk (Payroll-Only){branch_note}"[:255],
            ip_address=request.META.get('REMOTE_ADDR'),
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )
        messages.success(
            request,
            f"Updated '{target.get_full_name() or target.username}' to Non-Desk (Payroll-Only). "
            f"Portal login is disabled and any active sessions have been closed."
        )
        return redirect('team_management')

    allowed_roles = (
        {'OWNER', 'ACCOUNTANT', 'BRANCH_MANAGER', 'STAFF'}
        if workspace.is_corporate_license
        else {'OWNER', 'ACCOUNTANT', 'STAFF'}
    )
    new_role = (request.POST.get('role') or 'STAFF').strip().upper()
    if new_role not in allowed_roles:
        new_role = 'STAFF'

    new_branch = None
    if workspace.is_corporate_license and new_role != 'OWNER':
        raw_branch_id = (request.POST.get('branch_id') or '').strip()
        if raw_branch_id.isdigit():
            new_branch = Branch.objects.filter(
                pk=int(raw_branch_id),
                workspace=workspace,
                is_active=True,
            ).first()
        # Staff & Branch Managers require an active branch when branches exist; Accountants may stay on All Branches
        if new_role in ('STAFF', 'BRANCH_MANAGER') and Branch.objects.filter(workspace=workspace, is_active=True).exists() and new_branch is None:
            messages.error(request, "Invoicing Staff and Branch Managers must be assigned to an active Branch Account.")
            return redirect('team_management')

    perm_reports = request.POST.get('can_access_reports') == '1'
    perm_ledger = request.POST.get('can_access_ledger') == '1'
    perm_settings = request.POST.get('can_access_settings') == '1'

    if new_role == 'OWNER':
        perm_reports = True
        perm_ledger = True
        perm_settings = True
    elif new_role == 'ACCOUNTANT':
        # Accountants always keep priority Reports & General Ledger access
        perm_reports = True
        perm_ledger = True

    profile.staff_type = 'DESK'
    profile.role = new_role
    profile.branch = new_branch
    profile.can_access_reports = perm_reports
    profile.can_access_ledger = perm_ledger
    profile.can_access_settings = perm_settings
    profile.save(update_fields=[
        'staff_type', 'role', 'branch',
        'can_access_reports', 'can_access_ledger', 'can_access_settings',
        'updated_at',
    ])

    branch_note = f" -> {new_branch.name} ({new_branch.code})" if new_branch else " -> All Branches"
    allowed_list = [
        lbl for flag, lbl in (
            (perm_reports, 'Reports'),
            (perm_ledger, 'Ledgers'),
            (perm_settings, 'Settings'),
        ) if flag
    ]
    perm_summary = ", ".join(allowed_list) if allowed_list else "Blocked: Reports/Ledgers/Settings"
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='UPDATE',
        action=f"Updated access for '{target.username}': DESK / {new_role}{branch_note} [{perm_summary}]"[:255],
        ip_address=request.META.get('REMOTE_ADDR'),
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )
    if was_payroll_only and not target.has_usable_password():
        messages.warning(
            request,
            f"Switched '{target.get_full_name() or target.username}' to Desk Staff (username: {target.username}). "
            f"Click the key icon to set a password before they can sign in."
        )
    else:
        messages.success(request, f"Updated role, branch & permissions for '{target.username}'.")
    return redirect('team_management')


@sensitive_post_parameters('new_password1', 'new_password2')
@login_required
@require_POST
def team_reset_password_view(request, user_id):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_team(request.user):
        return HttpResponseForbidden("Owner clearance required.")

    target = get_object_or_404(User, pk=user_id, portal_profile__workspace=workspace)
    if target.pk == request.user.pk:
        messages.error(request, "Change your own password from Settings -> Account & Security.")
        return redirect('team_management')
    if target.is_superuser and not is_platform_architect(request.user):
        return HttpResponseForbidden("Cannot reset a Platform Architect password.")

    profile = get_or_create_user_profile(target)
    if profile and profile.is_payroll_only:
        messages.error(
            request,
            "Non-Desk (Payroll-Only) staff cannot have a portal password. Switch them to Desk Staff first if they need login access."
        )
        return redirect('team_management')

    form = TeamMemberPasswordResetForm(request.POST)
    if not form.is_valid():
        for _, errs in form.errors.items():
            for err in errs:
                messages.error(request, f"{err}")
        return redirect('team_management')

    new_temp_password = form.cleaned_data['new_password1']
    with transaction.atomic():
        target.set_password(new_temp_password)
        target.save(update_fields=['password'])
        if profile:
            profile.must_change_password = True
            profile.save(update_fields=['must_change_password', 'updated_at'])
    revoke_user_sessions(target.pk)

    email_queued, wa_mode = _deliver_staff_login_access(
        request=request,
        workspace=workspace,
        user_obj=target,
        profile=profile,
        temp_password=new_temp_password,
        is_reset=True,
    )

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='AUTH',
        action=f"Reset password and invalidated sessions for '{target.username}' [must change password]"[:255],
        ip_address=request.META.get('REMOTE_ADDR'),
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )

    delivery_bits = []
    if email_queued:
        delivery_bits.append(f"emailed to {target.email}")
    if wa_mode == 'api':
        delivery_bits.append("sent via WhatsApp API")
    elif wa_mode == 'handoff':
        delivery_bits.append("ready in the WhatsApp popup")
    delivery_note = f" New temporary password was {' and '.join(delivery_bits)}." if delivery_bits else ""

    messages.success(
        request,
        f"Password reset for '{target.username}' and existing sessions signed out.{delivery_note} "
        f"They must change it on their next sign-in."
    )
    return redirect('team_management')


@sensitive_post_parameters('current_password', 'new_password1', 'new_password2')
@never_cache
@login_required
def force_password_change_view(request):
    """
    Mandatory first-login / post-reset password change screen for Desk Staff.
    Guards against Non-Desk accounts, rate-limits wrong temporary password attempts,
    and updates the session auth hash so other sessions with the old password expire.
    """
    if request.user.is_superuser:
        return redirect('dashboard')

    profile = get_or_create_user_profile(request.user)
    if not profile:
        logout(request)
        return redirect('login')
    if profile.is_payroll_only:
        uid = request.user.pk
        logout(request)
        revoke_user_sessions(uid)
        return redirect('/account/login/?payroll_only=1')
    if not profile.must_change_password:
        return redirect('dashboard')

    workspace = get_request_workspace(request)
    fail_key = f"nb_fpw_fail_{request.user.pk}"

    if request.method == 'POST':
        fails = int(cache.get(fail_key) or 0)
        if fails >= 5:
            messages.error(
                request,
                "Too many incorrect temporary password attempts. Please wait 15 minutes or ask your administrator to reset your password."
            )
            form = ForcePasswordChangeForm(request.user)
            resp = render(request, 'invoices/force_password_change.html', {
                'form': form,
                'config': workspace,
                'profile': profile,
            })
            resp['Cache-Control'] = 'no-store'
            return resp

        form = ForcePasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            cache.delete(fail_key)
            with transaction.atomic():
                request.user.set_password(form.cleaned_data['new_password1'])
                request.user.save(update_fields=['password'])
                profile.must_change_password = False
                profile.save(update_fields=['must_change_password', 'updated_at'])

            # Keeps this browser signed in while invalidating any other sessions using the old password hash
            update_session_auth_hash(request, request.user)
            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                category='AUTH',
                action="Completed mandatory temporary password change"[:255],
                ip_address=request.META.get('REMOTE_ADDR'),
                browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
            )
            messages.success(
                request,
                "Your password has been updated! For extra protection, set up a 2FA authenticator app from your security menu."
            )
            return redirect('dashboard')

        if 'current_password' in form.errors:
            cache.set(fail_key, fails + 1, timeout=900)
    else:
        form = ForcePasswordChangeForm(request.user)

    resp = render(request, 'invoices/force_password_change.html', {
        'form': form,
        'config': workspace,
        'profile': profile,
    })
    resp['Cache-Control'] = 'no-store'
    return resp


@login_required
@require_POST
def branch_create_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_branches(request.user, workspace):
        messages.error(request, "Branch Accounts require an active Corporate License (GH₵ 3,000/year).")
        return redirect('team_management')

    form = BranchAccountForm(request.POST, workspace=workspace)
    if not form.is_valid():
        for _, errs in form.errors.items():
            for err in errs:
                messages.error(request, f"{err}")
        return redirect('team_management')

    branch = form.save(commit=False)
    branch.workspace = workspace
    branch.created_by = request.user
    branch.save()

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='CREATE',
        action=f"Created Corporate Branch Account: {branch.name} ({branch.code})"[:255],
        ip_address=request.META.get('REMOTE_ADDR'),
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )
    messages.success(
        request,
        f"Branch Account '{branch.name} ({branch.code})' is now live. Invoices issued here will carry code {branch.code} and stay completely isolated."
    )
    return redirect('team_management')


@login_required
@require_POST
def branch_toggle_view(request, branch_id):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_branches(request.user, workspace):
        return HttpResponseForbidden("Corporate License & Owner clearance required.")

    branch = get_object_or_404(Branch, pk=branch_id, workspace=workspace)
    branch.is_active = not branch.is_active
    branch.save(update_fields=['is_active'])

    if not branch.is_active and str(request.session.get(ACTIVE_BRANCH_SESSION_KEY) or '') == str(branch.id):
        request.session.pop(ACTIVE_BRANCH_SESSION_KEY, None)

    state_word = "Activated" if branch.is_active else "Deactivated"
    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='UPDATE',
        action=f"{state_word} Branch Account: {branch.name} ({branch.code})"[:255],
        ip_address=request.META.get('REMOTE_ADDR'),
        browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
    )
    messages.info(request, f"{state_word} branch '{branch.name} ({branch.code})'.")
    return redirect('team_management')


@login_required
@require_POST
def switch_branch_view(request):
    """
    Head Office / Workspace Owner Branch Switcher scoped strictly inside their Business Vault.
    Branch-locked staff receive HTTP 403 and can never switch outside their branch.
    """
    workspace = get_request_workspace(request)
    if not workspace:
        return HttpResponseForbidden("No active Business Vault assigned.")

    _, can_switch, active_branches = get_effective_branch_scope(request, workspace)
    if not can_switch:
        return HttpResponseForbidden("Your login is locked to its assigned Branch Account.")

    raw_branch = (request.POST.get('branch_id') or '').strip()
    if not raw_branch or raw_branch.lower() == 'all':
        request.session.pop(ACTIVE_BRANCH_SESSION_KEY, None)
        messages.info(request, "Switched view to All Branches (Consolidated Head Office).")
        return _safe_next_redirect(request, 'dashboard')

    matched = next((b for b in active_branches if str(b.id) == raw_branch), None)
    if not matched:
        messages.error(request, "Selected Branch Account is unavailable.")
        return _safe_next_redirect(request, 'dashboard')

    request.session[ACTIVE_BRANCH_SESSION_KEY] = matched.id
    messages.success(request, f"Active workspace switched to {matched.name} ({matched.code}).")
    return _safe_next_redirect(request, 'dashboard')
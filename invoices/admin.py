from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import AdminUserCreationForm, UserChangeForm
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect, render, get_object_or_404
from django.urls import reverse, path
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.db.models import Sum, F, Count, Max
from django.http import HttpResponse
from django.template import engines
from .models import (
    Invoice, Student, Service, InvoiceItem, EmailLog, WhatsAppLog,
    SystemConfiguration, Branch, PortalUserProfile, Payment, Ledger, FinancialReport,
    Receipt, ActivityLog, PortalInquiry,
    AccountingPeriodLock, LedgerExpense, LedgerReconciliation,
    InventoryItem, BranchStock, StockMovement,
    Employee, PayrollRun, PayrollPayoutLine,
    AskAiThread, AskAiMessage, AiChatUserMonitor,
)
from .licensing import (
    enforce_seat_limit_atomic,
    get_license_status,
    get_primary_system_config,
    get_system_config,
    get_user_workspace,
    revoke_user_sessions,
)

# --- GLOBAL SITE CUSTOMIZATION ---
admin.site.site_header = "NanaBill Financial Portal"
admin.site.site_title = "NanaBill Admin"
admin.site.index_title = "Finance & Invoice Management"

# --- SIDEBAR REMOVAL CSS ---
SIDEBAR_CSS = """
    <style>
        #nav-sidebar, .nav-sidebar-toggler { display: none !important; }
        #main { margin-left: 0 !important; }
        .main.shifted { margin-left: 0 !important; }
        #content { padding: 20px !important; }
    </style>
"""

# Base class to apply the sidebar removal to all models automatically
class BaseAdmin(admin.ModelAdmin):
    class Media:
        css = {'all': ('admin/css/custom_admin.css',)}
        js = ('admin/js/admin_actions_fix.js',)

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context['sidebar_removal'] = mark_safe(SIDEBAR_CSS)
        return super().changelist_view(request, extra_context=extra_context)

    def render_change_form(self, request, context, *args, **kwargs):
        context['sidebar_removal'] = mark_safe(SIDEBAR_CSS)
        return super().render_change_form(request, context, *args, **kwargs)

@admin.register(Service)
class ServiceAdmin(BaseAdmin):
    pass

class InvoiceItemInline(admin.TabularInline):
    model = InvoiceItem
    extra = 1

    def has_add_permission(self, request, obj=None):
        if obj and obj.is_paid_in_full:
            return False
        return super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj and obj.is_paid_in_full:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.is_paid_in_full:
            return False
        return super().has_delete_permission(request, obj)

@admin.register(Ledger)
class LedgerAdmin(BaseAdmin):
    def changelist_view(self, request, extra_context=None):
        return redirect(reverse('ledger_list'))

@admin.register(FinancialReport)
class FinancialReportAdmin(BaseAdmin):
    def changelist_view(self, request, extra_context=None):
        return redirect(reverse('reports_view'))

class MailingCenter(EmailLog):
    class Meta:
        proxy = True
        verbose_name = "Mailing Center"
        verbose_name_plural = "Mailing Center"

@admin.register(MailingCenter)
class MailingCenterAdmin(BaseAdmin):
    def changelist_view(self, request, extra_context=None):
        return redirect(reverse('mailing_center'))

@admin.register(SystemConfiguration)
class SystemConfigurationAdmin(BaseAdmin):
    list_display = ('id', 'institution_name', 'license_badge_summary', 'byo_paystack_summary', 'byo_whatsapp_summary', 'active_intercept_status', 'enable_online_payments')
    search_fields = ('institution_name', 'institution_email')
    list_filter = ('license_tier', 'enable_online_payments', 'enable_active_intercept')
    exclude = (
        'smtp_password',
        'paystack_secret_key',
        'paystack_secret_key_encrypted',
        'paystack_approval_token',
        'paystack_subaccount_code',
        'payout_account_type',
        'payout_bank_code',
        'payout_bank_name',
        'payout_account_number',
        'payout_account_name',
        'whatsapp_access_token_encrypted',
        'whatsapp_app_secret_encrypted',
        'whatsapp_credits',
    )
    readonly_fields = (
        'license_badge_summary',
        'byo_paystack_summary',
        'paystack_secret_key_last4',
        'paystack_webhook_token',
        'byo_whatsapp_summary',
        'whatsapp_token_last4',
        'whatsapp_app_secret_last4',
        'whatsapp_webhook_token',
        'whatsapp_verify_token',
        'active_intercept_status',
    )
    actions = ['arm_active_intercept', 'disarm_active_intercept']

    def license_badge_summary(self, obj):
        status = get_license_status(obj)
        if status['is_corporate']:
            return format_html(
                '<span style="background:#002147;color:#f3d478;border:1px solid #d4af37;padding:4px 10px;border-radius:999px;font-weight:800;font-size:10px;">'
                'CORPORATE &bull; {} LOGINS (UNLIMITED) &bull; {} BRANCHES</span>',
                status['used_seats'],
                status['active_branches_count'],
            )
        bg = '#b91c1c' if not status['can_add_seat'] else '#15803d'
        return format_html(
            '<span style="background:{};color:#ffffff;padding:4px 10px;border-radius:999px;font-weight:800;font-size:10px;">'
            'INDIVIDUAL &bull; {} / {} LOGINS USED</span>',
            bg,
            status['used_seats'],
            status['seat_limit'],
        )
    license_badge_summary.short_description = "Active License & Seats"

    def byo_paystack_summary(self, obj):
        if obj and obj.has_byo_paystack_keys:
            mode = obj.paystack_mode
            bg = '#15803d' if mode == 'LIVE' else '#b45309'
            masked = obj.paystack_secret_key_last4 or 'Encrypted'
            return format_html(
                '<span style="background:{};color:#ffffff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
                'BYO PAYSTACK {} &bull; {}</span>',
                bg,
                mode,
                masked,
            )
        return mark_safe(
            '<span style="color:#64748b;font-weight:700;font-size:11px;">Not Connected (Configure in Settings &rarr; Online Payments)</span>'
        )
    byo_paystack_summary.short_description = "Direct BYO Paystack (0% Fee)"

    def byo_whatsapp_summary(self, obj):
        if obj and obj.has_byo_whatsapp_keys:
            disp = obj.whatsapp_display_number or obj.whatsapp_phone_number_id or 'Connected'
            return format_html(
                '<span style="background:#15803d;color:#ffffff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
                'META API LIVE &bull; {}</span>',
                disp,
            )
        return mark_safe(
            '<span style="color:#64748b;font-weight:700;font-size:11px;">Manual Share Only</span>'
        )
    byo_whatsapp_summary.short_description = "Direct BYO WhatsApp API"

    def _apply_site_wide_intercept(self, request, new_state):
        from django.conf import settings as dj_settings
        from django.core.cache import cache

        changelist_url = reverse('admin:invoices_systemconfiguration_changelist')

        if not request.user.is_superuser:
            self.message_user(
                request,
                "Superuser clearance is required to toggle Wolvatarr Active Intercept.",
                level='ERROR',
            )
            return redirect(changelist_url)

        if not getattr(dj_settings, 'WOLVATARR_ACTIVE_INTERCEPT_ENABLED', True):
            self.message_user(
                request,
                "Wolvatarr Active Intercept is forced OFF by WOLVATARR_ACTIVE_INTERCEPT_ENABLED in your environment variables.",
                level='WARNING',
            )
            return redirect(changelist_url)

        if SystemConfiguration.objects.exists():
            SystemConfiguration.objects.all().update(enable_active_intercept=new_state)
        else:
            SystemConfiguration.objects.create(enable_active_intercept=new_state)

        cache.delete('wai_master_enabled_v1')

        ActivityLog.objects.create(
            user=request.user,
            category='AUTH',
            action=f"{'Armed' if new_state else 'Disarmed'} Wolvatarr Active Intercept site-wide in Admin",
            ip_address=request.META.get('REMOTE_ADDR'),
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )

        if new_state:
            self.message_user(
                request,
                "SITE-WIDE: Wolvatarr Active Intercept is now ARMED across the entire platform (server perimeter + client shield ON).",
            )
        else:
            self.message_user(
                request,
                "SITE-WIDE: Wolvatarr Active Intercept is now DISARMED across the entire platform (full shield OFF).",
                level='WARNING',
            )
        return redirect(changelist_url)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<int:object_id>/toggle-intercept/',
                self.admin_site.admin_view(self.toggle_active_intercept),
                name='invoices_systemconfiguration_toggle_intercept',
            ),
            path(
                'toggle-site-intercept/',
                self.admin_site.admin_view(self.toggle_site_wide_intercept),
                name='invoices_systemconfiguration_toggle_site_intercept',
            ),
        ]
        return custom_urls + urls

    def changelist_view(self, request, extra_context=None):
        # Allow ARM / DISARM via the RUN button site-wide even when 0 individual rows are ticked
        if request.method == 'POST' and request.POST.get('action') in (
            'arm_active_intercept',
            'disarm_active_intercept',
        ):
            target_state = request.POST.get('action') == 'arm_active_intercept'
            return self._apply_site_wide_intercept(request, target_state)
        return super().changelist_view(request, extra_context=extra_context)

    def toggle_active_intercept(self, request, object_id):
        from django.http import HttpResponseNotAllowed

        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])

        obj = get_object_or_404(SystemConfiguration, pk=object_id)
        return self._apply_site_wide_intercept(request, not bool(obj.enable_active_intercept))

    def toggle_site_wide_intercept(self, request):
        from django.http import HttpResponseNotAllowed

        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])

        current = (
            SystemConfiguration.objects.order_by('id')
            .values_list('enable_active_intercept', flat=True)
            .first()
        )
        new_state = not bool(True if current is None else current)
        return self._apply_site_wide_intercept(request, new_state)

    def active_intercept_status(self, obj):
        from django.conf import settings as dj_settings

        env_enabled = getattr(dj_settings, 'WOLVATARR_ACTIVE_INTERCEPT_ENABLED', True)
        if not env_enabled:
            return mark_safe(
                '<span style="background:#64748b;color:#fff;padding:4px 10px;border-radius:999px;font-weight:800;font-size:10px;">'
                'SITE-WIDE ENV OVERRIDE: OFF</span>'
            )

        toggle_url = reverse('admin:invoices_systemconfiguration_toggle_site_intercept')

        if obj and obj.enable_active_intercept:
            return format_html(
                '<div style="display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;">'
                '<span style="background:#15803d;color:#fff;padding:4px 10px;border-radius:999px;font-weight:800;font-size:10px;">'
                'SITE-WIDE: ARMED (FULL SHIELD ON)</span>'
                '<button type="submit" formaction="{}" formmethod="post" formnovalidate '
                'style="background:#dc2626;color:#fff;border:none;padding:4px 11px;border-radius:999px;font-weight:800;font-size:10px;cursor:pointer;">'
                'Disarm Site-Wide</button>'
                '</div>',
                toggle_url,
            )

        return format_html(
            '<div style="display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;">'
            '<span style="background:#d97706;color:#fff;padding:4px 10px;border-radius:999px;font-weight:800;font-size:10px;">'
            'SITE-WIDE: DISARMED (SHIELD OFF)</span>'
            '<button type="submit" formaction="{}" formmethod="post" formnovalidate '
            'style="background:#15803d;color:#fff;border:none;padding:4px 11px;border-radius:999px;font-weight:800;font-size:10px;cursor:pointer;">'
            'Arm Site-Wide</button>'
            '</div>',
            toggle_url,
        )
    active_intercept_status.short_description = "Wolvatarr Active Intercept (Site-Wide)"

    def arm_active_intercept(self, request, queryset):
        return self._apply_site_wide_intercept(request, True)
    arm_active_intercept.short_description = "ARM Wolvatarr Active Intercept (Site-Wide — Enable Full Shield)"

    def disarm_active_intercept(self, request, queryset):
        return self._apply_site_wide_intercept(request, False)
    disarm_active_intercept.short_description = "DISARM Wolvatarr Active Intercept (Site-Wide — Disable Full Shield)"

    def has_add_permission(self, request):
        return bool(request.user and request.user.is_superuser)

@admin.register(Invoice)
class InvoiceAdmin(BaseAdmin):
    list_display = ('invoice_number', 'get_student_name', 'date_created', 'payment_status', 'mail_sent', 'download_pdf')
    list_filter = ('is_paid', 'date_created', 'mail_sent')
    search_fields = ('invoice_number', 'student__full_name')
    inlines = [InvoiceItemInline]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'student':
            from django.db.models.functions import Lower
            kwargs['queryset'] = Student.objects.all().order_by(Lower('full_name'), 'id')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def payment_status(self, obj):
        if obj.is_paid_in_full:
            return format_html(
                '<span style="background:#dcfce7;color:#166534;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
                '<i class="fa-solid fa-lock" style="margin-right:4px;"></i>PAID IN FULL</span>'
            )
        if obj.total_paid > 0:
            return format_html(
                '<span style="background:#fef3c7;color:#92400e;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">PARTIALLY PAID</span>'
            )
        return format_html(
            '<span style="background:#fee2e2;color:#b91c1c;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">UNPAID</span>'
        )
    payment_status.short_description = "Status"

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.is_paid_in_full:
            return tuple(f.name for f in self.model._meta.fields)
        return super().get_readonly_fields(request, obj)

    def has_change_permission(self, request, obj=None):
        if obj and obj.is_paid_in_full:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.is_paid_in_full:
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        locked_count = 0
        deletable_ids = []
        for inv in queryset.prefetch_related('items', 'payments'):
            if inv.is_paid_in_full:
                locked_count += 1
            else:
                deletable_ids.append(inv.id)
        if deletable_ids:
            Invoice.objects.filter(id__in=deletable_ids).delete()
        if locked_count:
            self.message_user(
                request,
                f"Skipped {locked_count} Paid in Full invoice(s) (read-only).",
                level='WARNING',
            )

    def get_student_name(self, obj):
        return obj.student.full_name if obj.student else mark_safe('<span style="color: red;">Unassigned</span>')
    get_student_name.short_description = "Student"

    def download_pdf(self, obj):
        url = reverse('generate_pdf', args=[obj.id])
        return format_html(
            '<a class="btn btn-primary btn-xs text-white" href="{}" target="_blank">'
            '<i class="fa-solid fa-file-pdf mr-1"></i> Download PDF</a>', 
            url
        )
    download_pdf.short_description = "Actions"

@admin.register(Student)
class StudentAdmin(BaseAdmin):
    list_display = ('full_name', 'index_number', 'whatsapp_opt_in', 'date_joined', 'program', 'level', 'view_profile_button')
    search_fields = ('full_name', 'index_number', 'email', 'phone')
    list_filter = ('whatsapp_opt_in', 'level', 'date_joined')

    readonly_fields = ('date_joined', 'image_preview')
    fields = ('full_name', 'index_number', 'email', 'phone', 'whatsapp_opt_in', 'program', 'level', 'profile_image', 'image_preview', 'date_joined')

    def image_preview(self, obj):
        if obj.profile_image:
            return format_html(
                '<div class="avatar"><div class="w-12 rounded-full ring ring-primary ring-offset-base-100 ring-offset-2">'
                '<img src="{}" /></div></div>', obj.profile_image.url
            )
        return format_html('<span class="badge badge-ghost">No Photo</span>')
    image_preview.short_description = "Current Photo"

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('<path:object_id>/profile/', self.admin_site.admin_view(self.student_profile), name='student-profile'),
        ]
        return custom_urls + urls

    def view_profile_button(self, obj):
        url = reverse('admin:student-profile', args=[obj.pk])
        return format_html(
            '<a class="btn btn-accent btn-xs text-slate-900" href="{}">'
            '<i class="fa-solid fa-user-gear mr-1"></i> View Profile</a>', 
            url
        )
    view_profile_button.short_description = "Profile"

    def student_profile(self, request, object_id):
        student = get_object_or_404(Student, pk=object_id)
        invoices = Invoice.objects.filter(student=student)
        
        total_billed = InvoiceItem.objects.filter(
            invoice__in=invoices
        ).aggregate(
            total=Sum(F('quantity') * F('rate'))
        )['total'] or 0
        
        total_paid = Payment.objects.filter(invoice__in=invoices).aggregate(Sum('amount'))['amount__sum'] or 0
        balance_due = total_billed - total_paid

        context = {
            **self.admin_site.each_context(request),
            'student': student,
            'total_billed': total_billed,
            'total_paid': total_paid,
            'balance_due': balance_due,
            'title': f"Student Profile: {student.full_name}",
            'sidebar_removal': mark_safe(SIDEBAR_CSS),
        }
        return render(request, 'admin/student_profile.html', context)

@admin.register(EmailLog)
class EmailLogAdmin(BaseAdmin):
    list_display = ('get_student_name', 'subject', 'email_type', 'attachment_name', 'date_sent', 'status')
    list_filter = ('date_sent', 'status', 'email_type')
    search_fields = ('student__full_name', 'subject', 'attachment_name')
    readonly_fields = ('date_sent',)

    def get_student_name(self, obj):
        return obj.student.full_name if obj.student else "Unknown"
    get_student_name.short_description = "Student"


@admin.register(WhatsAppLog)
class WhatsAppLogAdmin(BaseAdmin):
    list_display = (
        'get_student_name', 'phone_number', 'message_type',
        'sender_mode', 'colored_status', 'credit_deducted', 'sent_at'
    )
    list_filter = ('status', 'message_type', 'sender_mode', 'credit_deducted', 'sent_at')
    search_fields = (
        'student__full_name', 'phone_number', 'provider_message_id',
        'attachment_name', 'invoice__invoice_number'
    )
    readonly_fields = (
        'student', 'invoice', 'payment', 'phone_number', 'message_type',
        'template_name', 'sender_mode', 'provider_message_id', 'attachment_name',
        'status', 'error_message', 'credit_deducted', 'sent_at',
        'delivered_at', 'read_at', 'updated_at'
    )

    def get_student_name(self, obj):
        return obj.student.full_name if obj.student else "Unknown"
    get_student_name.short_description = "Client"

    def colored_status(self, obj):
        colors = {
            'QUEUED': '#64748b',
            'SENT': '#0284c7',
            'DELIVERED': '#0d9488',
            'READ': '#15803d',
            'FAILED': '#dc2626',
        }
        color = colors.get(obj.status, '#64748b')
        return format_html(
            '<span style="background: {}; color: white; padding: 2px 8px; border-radius: 4px; font-weight: bold; font-size: 10px;">{}</span>',
            color, obj.get_status_display()
        )
    colored_status.short_description = "Delivery Status"

    def has_add_permission(self, request):
        return False


@admin.register(Payment)
class PaymentAdmin(BaseAdmin):
    list_display = ('get_invoice_no', 'formatted_amount', 'date', 'method', 'reference')
    list_filter = ('date', 'method')
    search_fields = ('invoice__invoice_number', 'reference', 'invoice__student__full_name')

    def has_change_permission(self, request, obj=None):
        if obj and obj.invoice and obj.invoice.is_paid_in_full:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.invoice and obj.invoice.is_paid_in_full:
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        deletable_ids = []
        locked_count = 0
        for pay in queryset.select_related('invoice').prefetch_related('invoice__items', 'invoice__payments'):
            if pay.invoice and pay.invoice.is_paid_in_full:
                locked_count += 1
            else:
                deletable_ids.append(pay.id)
        if deletable_ids:
            Payment.objects.filter(id__in=deletable_ids).delete()
        if locked_count:
            self.message_user(
                request,
                f"Skipped {locked_count} payment(s) linked to Paid in Full invoices (read-only).",
                level='WARNING',
            )

    def formatted_amount(self, obj):
        amount_str = "{:,.2f}".format(obj.amount)
        curr = obj.invoice.currency if obj.invoice else "GHS"
        return format_html('<b style="color: #2e7d32;">{} {}</b>', curr, amount_str)
    formatted_amount.short_description = "Amount Paid"

    def get_invoice_no(self, obj):
        return obj.invoice.invoice_number if obj.invoice else "N/A"
    get_invoice_no.short_description = "Invoice"

@admin.register(Receipt)
class ReceiptAdmin(BaseAdmin):
    list_display = ('get_receipt_no', 'get_student', 'formatted_amount', 'date', 'download_receipt')
    list_filter = ('date',)
    search_fields = ('receipt_number', 'invoice__student__full_name')
    
    readonly_fields = ('receipt_number', 'date', 'payment_history_timeline')
    fields = ('receipt_number', 'invoice', 'amount', 'date', 'payment_history_timeline')

    def has_change_permission(self, request, obj=None):
        if obj and obj.invoice and obj.invoice.is_paid_in_full:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.invoice and obj.invoice.is_paid_in_full:
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        deletable_ids = []
        locked_count = 0
        for pay in queryset.select_related('invoice').prefetch_related('invoice__items', 'invoice__payments'):
            if pay.invoice and pay.invoice.is_paid_in_full:
                locked_count += 1
            else:
                deletable_ids.append(pay.id)
        if deletable_ids:
            Payment.objects.filter(id__in=deletable_ids).delete()
        if locked_count:
            self.message_user(
                request,
                f"Skipped {locked_count} receipt(s) linked to Paid in Full invoices (read-only).",
                level='WARNING',
            )

    def formatted_amount(self, obj):
        amount_str = "{:,.2f}".format(obj.amount)
        curr = obj.invoice.currency if obj.invoice else "GHS"
        return format_html('<b>{} {}</b>', curr, amount_str)
    formatted_amount.short_description = "Amount"

    def get_receipt_no(self, obj):
        return obj.receipt_number or f"PAY-{obj.id}"
    get_receipt_no.short_description = "Receipt No"

    def get_student(self, obj):
        if obj.invoice and obj.invoice.student:
            return obj.invoice.student.full_name
        return mark_safe('<span class="badge badge-outline">N/A</span>')
    get_student.short_description = "Student"

    def payment_history_timeline(self, obj):
        if not obj.invoice:
            return mark_safe('<span class="badge badge-error">No Invoice Linked</span>')
        
        payments = Payment.objects.filter(invoice=obj.invoice).order_by('date')
        curr = obj.invoice.currency if obj.invoice else "GHS"
        
        if not payments.exists():
            return mark_safe('<div class="alert alert-warning py-2">No history recorded yet</div>')
        
        total_so_far = payments.aggregate(Sum('amount'))['amount__sum'] or 0
        
        html = '<div class="payment-timeline-wrapper" style="max-width: 450px; background: #f8fafc; padding: 15px; border-radius: 12px; border: 1px solid #e2e8f0;">'
        html += '<ul class="steps steps-vertical w-full">'
        
        for p in payments:
            date_str = p.date.strftime("%d %b, %Y") if p.date else "No Date"
            method_display = (p.get_method_display() if hasattr(p, "get_method_display") else str(p.method)).upper()
            
            html += f'''
            <li class="step step-primary mb-4">
                <div class="flex flex-col items-start text-left ml-4">
                    <span class="text-[10px] uppercase font-bold text-slate-400 tracking-wider">{date_str}</span>
                    <div class="flex items-center gap-2">
                        <span class="font-black text-slate-700">{curr} {p.amount:,.2f}</span>
                        <span class="badge badge-ghost badge-sm text-[9px]">{method_display}</span>
                    </div>
                </div>
            </li>
            '''
        
        html += '</ul>'
        
        html += f'''
        <div class="mt-4 pt-3 border-t border-dashed border-slate-300 flex justify-between items-center">
            <span class="text-xs font-bold text-slate-500 uppercase">Total Collected</span>
            <span class="badge badge-success font-bold text-white">{curr} {total_so_far:,.2f}</span>
        </div>
        '''
        html += '</div>'
        
        return mark_safe(html)
    payment_history_timeline.short_description = "Payment Installment Timeline"

    def download_receipt(self, obj):
        url = reverse('generate_receipt_pdf', args=[obj.id])
        return format_html(
            '<a class="btn btn-secondary btn-xs" href="{}" target="_blank">'
            '<i class="fa-solid fa-print mr-1"></i> Print Receipt</a>', 
            url
        )
    download_receipt.short_description = "Actions"

# --- NEW: SYSTEM ACTIVITY LOG ADMIN ---
@admin.register(ActivityLog)
class ActivityLogAdmin(BaseAdmin):
    list_display = ('timestamp', 'user', 'colored_category', 'action', 'ip_address')
    list_filter = ('category', 'timestamp', 'user')
    search_fields = ('action', 'user__username', 'ip_address')
    readonly_fields = ('user', 'category', 'action', 'timestamp', 'ip_address', 'browser')
    actions = ['delete_selected', 'clear_all_logs']

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not (request.user and request.user.is_superuser):
            actions.pop('delete_selected', None)
            actions.pop('clear_all_logs', None)
        return actions

    def colored_category(self, obj):
        colors = {
            'CREATE': '#2e7d32', # Green
            'UPDATE': '#ed6c02', # Orange
            'DELETE': '#d32f2f', # Red
            'AUTH': '#0288d1',   # Blue
            'FINANCE': '#7b1fa2' # Purple
        }
        color = colors.get(obj.category, '#757575')
        return format_html(
            '<span style="background: {}; color: white; padding: 2px 8px; border-radius: 4px; font-weight: bold; font-size: 10px;">{}</span>',
            color, obj.get_category_display()
        )
    colored_category.short_description = "Category"

    def has_add_permission(self, request):
        return False # Logs cannot be manually created

    def has_delete_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def delete_queryset(self, request, queryset):
        if not (request.user and request.user.is_superuser):
            raise PermissionDenied("Superuser clearance is required to delete activity logs.")
        super().delete_queryset(request, queryset)

    def clear_all_logs(self, request, queryset):
        """Action to wipe every log entry in the table (Superuser only)"""
        if not (request.user and request.user.is_superuser):
            raise PermissionDenied("Superuser clearance is required to clear activity logs.")
        ActivityLog.objects.all().delete()
        self.message_user(request, "All activity logs have been successfully cleared.")
    clear_all_logs.short_description = "Clear ALL activity logs"


@admin.register(PortalInquiry)
class PortalInquiryAdmin(BaseAdmin):
    list_display = (
        'business_name', 'full_name', 'whatsapp_phone', 'email',
        'custom_domain', 'plan_choice', 'colored_status', 'created_at', 'whatsapp_reply_btn'
    )
    list_filter = ('status', 'plan_choice', 'industry', 'created_at')
    search_fields = ('business_name', 'full_name', 'whatsapp_phone', 'email', 'custom_domain', 'notes')
    readonly_fields = ('ip_hash', 'created_at', 'updated_at')
    actions = ['mark_trial_active', 'mark_contacted', 'mark_converted', 'mark_archived']

    def colored_status(self, obj):
        colors = {
            'NEW': '#d97706',
            'TRIAL_ACTIVE': '#7c3aed',
            'CONTACTED': '#0284c7',
            'CONVERTED': '#15803d',
            'ARCHIVED': '#64748b',
        }
        color = colors.get(obj.status, '#64748b')
        return format_html(
            '<span style="background: {}; color: white; padding: 3px 9px; border-radius: 999px; font-weight: 800; font-size: 10px;">{}</span>',
            color, obj.get_status_display()
        )
    colored_status.short_description = "Lead Status"

    def whatsapp_reply_btn(self, obj):
        import re
        from urllib.parse import quote

        digits = re.sub(r'\D+', '', str(obj.whatsapp_phone or ''))
        if not digits:
            return "-"
        msg = quote(
            f"Hello {obj.full_name}, thank you for requesting a branded NanaBill portal for {obj.business_name}. "
            f"When is a good time for a quick 5-minute walkthrough?"
        )
        return format_html(
            '<a class="btn btn-success btn-xs text-white" href="https://wa.me/{}?text={}" target="_blank" rel="noopener noreferrer">'
            '<i class="fa-brands fa-whatsapp mr-1"></i> Reply</a>',
            digits, msg
        )
    whatsapp_reply_btn.short_description = "Quick Action"

    def mark_trial_active(self, request, queryset):
        updated = queryset.update(status='TRIAL_ACTIVE')
        self.message_user(request, f"Marked {updated} inquiry(ies) as 30-Day Trial Active.")
    mark_trial_active.short_description = "Mark selected leads as 30-Day Trial Active"

    def mark_contacted(self, request, queryset):
        updated = queryset.update(status='CONTACTED')
        self.message_user(request, f"Marked {updated} inquiry(ies) as Contacted.")
    mark_contacted.short_description = "Mark selected leads as Contacted"

    def mark_converted(self, request, queryset):
        updated = queryset.update(status='CONVERTED')
        self.message_user(request, f"Marked {updated} inquiry(ies) as Converted.")
    mark_converted.short_description = "Mark selected leads as Converted"

    def mark_archived(self, request, queryset):
        updated = queryset.update(status='ARCHIVED')
        self.message_user(request, f"Archived {updated} inquiry(ies).")
    mark_archived.short_description = "Archive selected leads"


@admin.register(LedgerExpense)
class LedgerExpenseAdmin(BaseAdmin):
    list_display = ('reference', 'date', 'account_code', 'vendor_name', 'currency', 'amount', 'payment_method', 'is_reversal', 'created_by')
    list_filter = ('currency', 'account_code', 'payment_method', 'is_reversal', 'date')
    search_fields = ('reference', 'vendor_name', 'description', 'external_reference')
    readonly_fields = (
        'reference', 'date', 'currency', 'account_code', 'vendor_name', 'description',
        'amount', 'payment_method', 'external_reference', 'receipt_file',
        'is_reversal', 'reversed_expense', 'reversal_reason', 'created_by', 'created_at',
    )

    def has_change_permission(self, request, obj=None):
        return False if obj else super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(LedgerReconciliation)
class LedgerReconciliationAdmin(BaseAdmin):
    list_display = ('entry_key', 'currency', 'entry_date', 'reconciled', 'reconciled_by', 'reconciled_at')
    list_filter = ('currency', 'reconciled', 'entry_date')
    search_fields = ('entry_key',)
    readonly_fields = ('entry_key', 'currency', 'entry_date', 'reconciled_by', 'reconciled_at')


@admin.register(AccountingPeriodLock)
class AccountingPeriodLockAdmin(BaseAdmin):
    list_display = ('lock_through_date', 'is_active', 'reason', 'locked_by', 'locked_at', 'unlocked_by', 'unlocked_at')
    list_filter = ('is_active', 'lock_through_date')
    readonly_fields = ('locked_by', 'locked_at', 'unlocked_by', 'unlocked_at')


@admin.register(Branch)
class BranchAdmin(BaseAdmin):
    list_display = ('name', 'code', 'workspace', 'location', 'is_head_office', 'is_active', 'created_at')
    list_filter = ('workspace', 'is_active', 'is_head_office')
    search_fields = ('name', 'code', 'location', 'email', 'workspace__institution_name')
    readonly_fields = ('created_by', 'created_at')

    def save_model(self, request, obj, form, change):
        if not change and not obj.created_by_id:
            obj.created_by = request.user
        if not obj.workspace_id:
            obj.workspace = get_user_workspace(request.user) or get_primary_system_config()
        super().save_model(request, obj, form, change)


@admin.register(InventoryItem)
class InventoryItemAdmin(BaseAdmin):
    list_display = ('sku', 'name', 'workspace', 'category', 'unit', 'currency', 'cost_price', 'selling_price', 'low_stock_threshold', 'is_active')
    list_filter = ('workspace', 'currency', 'category', 'is_active')
    search_fields = ('sku', 'name', 'category')
    readonly_fields = ('created_by', 'created_at', 'updated_at')


@admin.register(BranchStock)
class BranchStockAdmin(BaseAdmin):
    list_display = ('item', 'workspace', 'branch', 'quantity_on_hand', 'updated_at')
    list_filter = ('workspace', 'branch')
    search_fields = ('item__sku', 'item__name')
    readonly_fields = ('workspace', 'branch', 'item', 'quantity_on_hand', 'updated_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StockMovement)
class StockMovementAdmin(BaseAdmin):
    list_display = ('reference', 'created_at', 'workspace', 'branch', 'item', 'movement_type', 'quantity_delta', 'balance_before', 'balance_after', 'total_cost_impact', 'created_by')
    list_filter = ('workspace', 'movement_type', 'created_at')
    search_fields = ('reference', 'item__sku', 'item__name', 'reason')
    readonly_fields = (
        'reference', 'workspace', 'branch', 'item', 'invoice', 'movement_type',
        'quantity_delta', 'balance_before', 'balance_after', 'unit_cost',
        'total_cost_impact', 'reason', 'created_by', 'created_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PortalUserProfileInline(admin.StackedInline):
    model = PortalUserProfile
    fk_name = 'user'
    can_delete = False
    extra = 0
    fields = (
        'workspace', 'role', 'branch',
        'can_access_reports', 'can_access_ledger', 'can_access_settings', 'can_manage_inventory',
        'is_platform_architect', 'created_by', 'revoked_at',
    )
    readonly_fields = ('created_by', 'revoked_at')


class NanaBillUserCreationForm(AdminUserCreationForm):
    """
    One-screen Multi-Tenant Client Onboarding inside Django Admin -> Users -> Add User.
    - NEW_BUSINESS: Provisions a brand-new, 100% empty isolated Business Vault
      (Individual 6-seat or Corporate Unlimited + Branches) and makes this user its Owner.
    - EXISTING_BUSINESS: Adds a licensed login strictly inside an existing Business Vault
      and enforces that specific business's seat cap.
    """
    ONBOARDING_MODE_CHOICES = [
        ('NEW_BUSINESS', 'Create a Brand-New Isolated Business Vault (User #1)'),
        ('EXISTING_BUSINESS', 'Add Login to an Existing Business Vault'),
    ]

    onboarding_mode = forms.ChoiceField(
        choices=ONBOARDING_MODE_CHOICES,
        initial='NEW_BUSINESS',
        label="Onboarding Mode",
        help_text="Choose 'Brand-New Isolated Business Vault' for a new paying client so they start 100% clean and never see any other business's data.",
    )
    business_name = forms.CharField(
        max_length=255,
        required=False,
        label="New Business / Organization Name (For Brand-New Vault)",
        help_text="Required when creating a brand-new Business Vault (e.g. 'Apex Logistics Ltd' or 'Ama Creative Studio').",
    )
    workspace_license_tier = forms.ChoiceField(
        choices=SystemConfiguration.LICENSE_TIER_CHOICES,
        initial='INDIVIDUAL',
        label="License Plan (For Brand-New Vault)",
        help_text="Individual = 6 total logins (Owner + 5 staff, all features). Corporate = Unlimited logins + Isolated Branch Accounts.",
    )
    existing_workspace = forms.ModelChoiceField(
        queryset=SystemConfiguration.objects.all().order_by('id'),
        required=False,
        empty_label="--- Select Existing Business Vault ---",
        label="Existing Business Vault (Only if Adding to Existing)",
        help_text="Select which business this staff login belongs to when Onboarding Mode is 'Add to Existing Business Vault'.",
    )
    portal_role = forms.ChoiceField(
        choices=PortalUserProfile.ROLE_CHOICES,
        initial='OWNER',
        label="Portal Role",
        help_text="Keep 'Workspace Owner (Client Admin)' for User #1 of a new business; use 'Invoicing Staff' or 'Branch Manager' for staff.",
    )
    assigned_branch = forms.ModelChoiceField(
        queryset=Branch.objects.filter(is_active=True).select_related('workspace').order_by('workspace__institution_name', '-is_head_office', 'name'),
        required=False,
        empty_label="All Branches / Main Desk",
        label="Assigned Branch Account (Existing Corporate Vault Only)",
        help_text="Optional: lock a Corporate staff login to one specific branch inside their existing Business Vault.",
    )
    is_platform_architect = forms.BooleanField(
        required=False,
        initial=False,
        label="Wolvatarr Platform Architect (Exempt from Seat Cap)",
        help_text="Tick ONLY for Wolvatarr engineering maintenance logins so they never consume a client's license seat.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['existing_workspace'].queryset = SystemConfiguration.objects.all().order_by('id')
        self.fields['assigned_branch'].queryset = (
            Branch.objects.filter(is_active=True)
            .select_related('workspace')
            .order_by('workspace__institution_name', '-is_head_office', 'name')
        )

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get('onboarding_mode') or 'NEW_BUSINESS'
        biz_name = (cleaned.get('business_name') or '').strip()
        existing_ws = cleaned.get('existing_workspace')
        branch = cleaned.get('assigned_branch')

        if mode == 'NEW_BUSINESS':
            if len(biz_name) < 2:
                self.add_error(
                    'business_name',
                    "Enter the new client's Business or Organization Name to create their isolated vault.",
                )
            cleaned['existing_workspace'] = None
            cleaned['assigned_branch'] = None
        else:
            if not existing_ws:
                self.add_error(
                    'existing_workspace',
                    "Select which Existing Business Vault this login belongs to.",
                )
            elif branch and branch.workspace_id != existing_ws.id:
                self.add_error(
                    'assigned_branch',
                    f"Branch '{branch.name}' belongs to a different business vault ({branch.workspace.institution_name}).",
                )
        return cleaned


class NanaBillUserChangeForm(UserChangeForm):
    """
    Allows Platform Architects (Superusers) to upgrade or switch THIS SPECIFIC USER'S
    Business Vault between Individual (6 logins) and Corporate (Unlimited + Branches)
    without affecting any other business on the platform.
    """
    workspace_license_tier = forms.ChoiceField(
        choices=SystemConfiguration.LICENSE_TIER_CHOICES,
        required=False,
        label="This Business Vault's License Plan",
        help_text="Upgrades or switches ONLY this user's Business Vault between Individual (6 seats) and Corporate (Unlimited + Branches).",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user_ws = None
        if self.instance and self.instance.pk:
            prof = PortalUserProfile.objects.filter(user_id=self.instance.pk).select_related('workspace').first()
            if prof and prof.workspace:
                user_ws = prof.workspace
        cfg = user_ws or get_primary_system_config()
        self.fields['workspace_license_tier'].initial = cfg.license_tier or 'INDIVIDUAL'


class NanaBillUserAdmin(BaseAdmin, BaseUserAdmin):
    add_form = NanaBillUserCreationForm
    form = NanaBillUserChangeForm
    inlines = (PortalUserProfileInline,)
    actions = ['delete_selected']
    list_display = (
        'username', 'workspace_name_display', 'portal_role_badge',
        'assigned_branch_display', 'workspace_license_badge',
        'is_active', 'is_superuser',
    )
    list_filter = (
        'portal_profile__workspace',
        'portal_profile__role',
        'portal_profile__branch',
        'is_active',
        'is_superuser',
    )

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not (request.user and request.user.is_superuser):
            actions.pop('delete_selected', None)
        return actions

    add_fieldsets = BaseUserAdmin.add_fieldsets + (
        (
            'NanaBill Multi-Business Vault & License Onboarding',
            {
                'classes': ('wide',),
                'fields': (
                    'first_name',
                    'last_name',
                    'email',
                    'onboarding_mode',
                    'business_name',
                    'workspace_license_tier',
                    'existing_workspace',
                    'portal_role',
                    'assigned_branch',
                    'is_platform_architect',
                ),
            },
        ),
    )

    def get_inlines(self, request, obj=None):
        if obj is None:
            return ()
        return super().get_inlines(request, obj)

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return self.add_fieldsets
        base_sets = super().get_fieldsets(request, obj)
        if request.user.is_superuser:
            return base_sets + (
                (
                    'Business Vault License Plan (Platform Architect Control)',
                    {'fields': ('workspace_license_tier',)},
                ),
            )
        return base_sets

    def workspace_name_display(self, obj):
        profile = getattr(obj, 'portal_profile', None)
        if profile and profile.workspace:
            return format_html(
                '<strong style="color:#002147;">{}</strong> <span style="color:#64748b;font-size:10px;">(#{})</span>',
                profile.workspace.institution_name,
                profile.workspace_id,
            )
        return mark_safe('<span style="color:#dc2626;font-weight:700;">Unassigned Vault</span>')
    workspace_name_display.short_description = "Business Vault"

    def workspace_license_badge(self, obj):
        profile = getattr(obj, 'portal_profile', None)
        ws = profile.workspace if (profile and profile.workspace_id) else None
        if not ws:
            return mark_safe('<span style="background:#64748b;color:#fff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">NO VAULT</span>')
        status = get_license_status(ws)
        if status['is_corporate']:
            return format_html(
                '<span style="background:#002147;color:#f3d478;border:1px solid #d4af37;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
                'CORPORATE &bull; &infin; ({} Active)</span>',
                status['used_seats'],
            )
        bg = '#b91c1c' if not status['can_add_seat'] else '#15803d'
        return format_html(
            '<span style="background:{};color:#ffffff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
            'INDIVIDUAL &bull; {}/{} SEATS</span>',
            bg,
            status['used_seats'],
            status['seat_limit'],
        )
    workspace_license_badge.short_description = "Vault License"

    def portal_role_badge(self, obj):
        if obj.is_superuser:
            return mark_safe('<span style="background:#002147;color:#f3d478;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">PLATFORM ARCHITECT</span>')
        profile = getattr(obj, 'portal_profile', None)
        role_code = profile.role if profile else 'STAFF'
        colors = {
            'OWNER': ('#0f766e', '#ffffff', 'WORKSPACE OWNER'),
            'ACCOUNTANT': ('#7c3aed', '#ffffff', 'ACCOUNTANT'),
            'BRANCH_MANAGER': ('#1d4ed8', '#ffffff', 'BRANCH MANAGER'),
            'STAFF': ('#475569', '#ffffff', 'INVOICING STAFF'),
        }
        bg, fg, lbl = colors.get(role_code, ('#475569', '#ffffff', role_code))
        return format_html(
            '<span style="background:{};color:{};padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">{}</span>',
            bg, fg, lbl,
        )
    portal_role_badge.short_description = "Portal Role"

    def assigned_branch_display(self, obj):
        profile = getattr(obj, 'portal_profile', None)
        if profile and profile.branch:
            return f"{profile.branch.name} ({profile.branch.code})"
        return "All Branches / Main Desk"
    assigned_branch_display.short_description = "Branch Account"

    def has_delete_permission(self, request, obj=None):
        if not (request.user and request.user.is_superuser):
            return False
        if obj is not None and obj.pk == request.user.pk:
            return False
        return True

    def delete_model(self, request, obj):
        if obj.pk == request.user.pk:
            raise PermissionDenied("You cannot delete your own active superuser account.")
        if Invoice.objects.filter(user=obj, is_paid=True).exists():
            self.message_user(
                request,
                f"Cannot delete '{obj.username}' because they have Paid in Full invoices attached. Suspend (uncheck 'Active') instead to preserve audit records.",
                level='ERROR',
            )
            return
        ActivityLog.objects.filter(user=obj).delete()
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        if not (request.user and request.user.is_superuser):
            raise PermissionDenied("Superuser clearance is required.")
        deleted = 0
        skipped = 0
        for u in queryset:
            if u.pk == request.user.pk or Invoice.objects.filter(user=u, is_paid=True).exists():
                skipped += 1
                continue
            ActivityLog.objects.filter(user=u).delete()
            u.delete()
            deleted += 1
        if deleted:
            self.message_user(request, f"Deleted {deleted} user(s) cleanly.")
        if skipped:
            self.message_user(
                request,
                f"Skipped {skipped} user(s) (either your own account or linked to Paid in Full invoices — deactivate instead).",
                level='WARNING',
            )

    def save_model(self, request, obj, form, change):
        from .middleware import is_active_intercept_enabled

        cleaned = form.cleaned_data if (form and hasattr(form, 'cleaned_data')) else {}

        # --- CASE 1: ADDING A BRAND-NEW USER ---
        if not change:
            mode = cleaned.get('onboarding_mode') or 'NEW_BUSINESS'
            is_arch = bool(cleaned.get('is_platform_architect', False))
            role = cleaned.get('portal_role') or ('OWNER' if mode == 'NEW_BUSINESS' else 'STAFF')

            if mode == 'NEW_BUSINESS':
                biz_name = (cleaned.get('business_name') or '').strip() or f"{obj.username} Business"
                selected_tier = (cleaned.get('workspace_license_tier') or 'INDIVIDUAL').strip().upper()
                if selected_tier not in ('INDIVIDUAL', 'CORPORATE'):
                    selected_tier = 'INDIVIDUAL'

                # Provision a brand-new, 100% isolated Business Vault (SystemConfiguration row)
                target_ws = SystemConfiguration.objects.create(
                    institution_name=biz_name[:255],
                    institution_email=(obj.email or 'billing@nanabill.com').strip(),
                    license_tier=selected_tier,
                    license_seat_limit=6,
                    enable_active_intercept=is_active_intercept_enabled(),
                )
                assigned_branch = None
            else:
                target_ws = cleaned.get('existing_workspace') or get_primary_system_config()
                assigned_branch = cleaned.get('assigned_branch')
                if assigned_branch and (not target_ws.is_corporate_license or assigned_branch.workspace_id != target_ws.id or role == 'OWNER'):
                    assigned_branch = None

                # Enforce THIS SPECIFIC Business Vault's seat cap atomically
                if obj.is_active and not is_arch:
                    try:
                        enforce_seat_limit_atomic(workspace=target_ws, additional_seats=1)
                    except ValidationError as exc:
                        self.message_user(request, exc.messages[0], level='ERROR')
                        obj.is_active = False

            super().save_model(request, obj, form, change)

            PortalUserProfile.objects.update_or_create(
                user=obj,
                defaults={
                    'workspace': target_ws,
                    'role': role,
                    'branch': assigned_branch,
                    'can_access_reports': role in ('OWNER', 'ACCOUNTANT'),
                    'can_access_ledger': role in ('OWNER', 'ACCOUNTANT'),
                    'can_access_settings': role == 'OWNER',
                    'is_platform_architect': is_arch,
                    'created_by': request.user,
                    'revoked_at': None,
                },
            )

            ActivityLog.objects.create(
                workspace=target_ws,
                user=request.user,
                category='CREATE',
                action=(
                    f"Provisioned {'new Business Vault ' if mode == 'NEW_BUSINESS' else 'login in '}"
                    f"'{target_ws.institution_name}' ({target_ws.license_tier}) for '{obj.username}' as {role}"
                )[:255],
                ip_address=request.META.get('REMOTE_ADDR'),
                browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
            )

            status = get_license_status(target_ws)
            if mode == 'NEW_BUSINESS':
                if status['is_corporate']:
                    self.message_user(
                        request,
                        f"Created brand-new isolated Business Vault '{target_ws.institution_name}' (Corporate • Unlimited logins + Branch Accounts) for '{obj.username}'. Their dashboard starts 100% empty.",
                    )
                else:
                    self.message_user(
                        request,
                        f"Created brand-new isolated Business Vault '{target_ws.institution_name}' (Individual • {status['used_seats']}/{status['seat_limit']} seats used, {status['remaining_seats']} remaining) for '{obj.username}'. Their dashboard starts 100% empty.",
                    )
            else:
                if status['is_corporate']:
                    self.message_user(
                        request,
                        f"Added '{obj.username}' to '{target_ws.institution_name}' (Corporate • {status['used_seats']} active logins).",
                    )
                else:
                    self.message_user(
                        request,
                        f"Added '{obj.username}' to '{target_ws.institution_name}' (Individual • {status['used_seats']}/{status['seat_limit']} seats used).",
                    )

            if not obj.is_active:
                revoke_user_sessions(obj.pk)
            return

        # --- CASE 2: EDITING AN EXISTING USER ---
        existing_profile = PortalUserProfile.objects.filter(user_id=obj.pk).select_related('workspace').first()
        target_ws = existing_profile.workspace if (existing_profile and existing_profile.workspace_id) else None

        # Superuser license upgrade/switch affects ONLY THIS user's Business Vault (never other businesses)
        if request.user.is_superuser and target_ws is not None:
            selected_tier = (cleaned.get('workspace_license_tier') or '').strip().upper()
            if selected_tier in ('INDIVIDUAL', 'CORPORATE') and selected_tier != target_ws.license_tier:
                old_tier = target_ws.license_tier
                target_ws.license_tier = selected_tier
                target_ws.save(update_fields=['license_tier'])
                ActivityLog.objects.create(
                    workspace=target_ws,
                    user=request.user,
                    category='AUTH',
                    action=f"Changed License for '{target_ws.institution_name}' from {old_tier} to {selected_tier}"[:255],
                    ip_address=request.META.get('REMOTE_ADDR'),
                    browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
                )

        was_active = bool(User.objects.filter(pk=obj.pk, is_active=True).exists())
        is_arch = bool(existing_profile and existing_profile.is_platform_architect)

        if obj.is_active and not was_active and not is_arch and target_ws is not None:
            try:
                enforce_seat_limit_atomic(workspace=target_ws, additional_seats=1, exclude_user_id=obj.pk)
            except ValidationError as exc:
                self.message_user(request, exc.messages[0], level='ERROR')
                obj.is_active = False

        super().save_model(request, obj, form, change)

        if not obj.is_active:
            revoke_user_sessions(obj.pk)


@admin.register(AiChatUserMonitor)
class AiChatUserMonitorAdmin(BaseAdmin):
    """
    Superuser-Only Platform Creator Audit Hub ('AI Chat').
    - Lists every user across all Business Vaults with thread/message counts and last activity.
    - Clicking any user opens a strictly read-only, XSS-escaped two-pane transcript inspector
      so the platform creator can diagnose issues or review conversations if disputes arise.
    - Strictly locked to `request.user.is_superuser`; Workspace Owners and staff have ZERO access.
    """
    list_display = (
        'user_identity_link',
        'vault_display',
        'role_display',
        'currencies_used_display',
        'thread_count_badge',
        'message_count_display',
        'last_ai_activity_display',
        'inspect_chats_btn',
    )
    list_display_links = None
    search_fields = ('username', 'first_name', 'last_name', 'email', 'portal_profile__workspace__institution_name')
    list_filter = ('portal_profile__workspace', 'portal_profile__role', 'is_active')
    actions = None

    def has_module_permission(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not (request.user and request.user.is_superuser):
            return qs.none()
        return (
            qs.select_related('portal_profile__workspace', 'portal_profile__branch')
            .annotate(
                ai_thread_count=Count('ai_threads', distinct=True),
                ai_message_count=Count('ai_threads__messages', distinct=True),
                last_ai_at=Max('ai_threads__updated_at'),
            )
            .order_by(F('last_ai_at').desc(nulls_last=True), 'username')
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<int:user_id>/inspect/',
                self.admin_site.admin_view(self.inspect_user_chats_view),
                name='aichat_user_inspect',
            ),
        ]
        return custom_urls + urls

    def user_identity_link(self, obj):
        url = reverse('admin:aichat_user_inspect', args=[obj.pk])
        full = f" ({obj.get_full_name()})" if obj.get_full_name() else ""
        return format_html(
            '<a href="{}" style="font-weight:800;color:#002147;text-decoration:none;">{}{}</a>',
            url,
            obj.username,
            full,
        )
    user_identity_link.short_description = "User"

    def vault_display(self, obj):
        prof = getattr(obj, 'portal_profile', None)
        if prof and prof.workspace:
            return format_html(
                '<strong>{}</strong> <span style="color:#64748b;font-size:10px;">(#{})</span>',
                prof.workspace.institution_name,
                prof.workspace_id,
            )
        return mark_safe('<span style="color:#94a3b8;">Unassigned</span>')
    vault_display.short_description = "Business Vault"

    def role_display(self, obj):
        if obj.is_superuser:
            return mark_safe('<span style="background:#002147;color:#f3d478;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">CREATOR / SUPERUSER</span>')
        prof = getattr(obj, 'portal_profile', None)
        role_lbl = prof.get_role_display() if prof else 'Staff'
        return format_html(
            '<span style="background:#f1f5f9;color:#0f172a;padding:3px 9px;border-radius:999px;font-weight:700;font-size:10px;">{}</span>',
            role_lbl,
        )
    role_display.short_description = "Role"

    def currencies_used_display(self, obj):
        currs = list(
            AskAiThread.objects.filter(user_id=obj.pk)
            .values_list('currency', flat=True)
            .distinct()
            .order_by('currency')
        )
        if not currs:
            return mark_safe('<span style="color:#94a3b8;font-size:11px;">—</span>')
        return format_html(
            '<span style="font-weight:800;color:#9e721e;font-size:11px;">{}</span>',
            " • ".join(currs),
        )
    currencies_used_display.short_description = "Currencies"

    def thread_count_badge(self, obj):
        cnt = getattr(obj, 'ai_thread_count', 0) or 0
        bg = '#002147' if cnt > 0 else '#e2e8f0'
        fg = '#f3d478' if cnt > 0 else '#64748b'
        return format_html(
            '<span style="background:{};color:{};padding:3px 10px;border-radius:999px;font-weight:800;font-size:11px;">{} thread{}</span>',
            bg, fg, cnt, '' if cnt == 1 else 's',
        )
    thread_count_badge.short_description = "Chat Threads"

    def message_count_display(self, obj):
        cnt = getattr(obj, 'ai_message_count', 0) or 0
        return format_html('<strong>{}</strong>', cnt)
    message_count_display.short_description = "Messages"

    def last_ai_activity_display(self, obj):
        dt = getattr(obj, 'last_ai_at', None)
        if not dt:
            return mark_safe('<span style="color:#94a3b8;font-size:11px;">No chats yet</span>')
        from django.utils import timezone as _tz
        return _tz.localtime(dt).strftime('%d %b %Y, %I:%M %p')
    last_ai_activity_display.short_description = "Last Chat Activity"

    def inspect_chats_btn(self, obj):
        url = reverse('admin:aichat_user_inspect', args=[obj.pk])
        return format_html(
            '<a href="{}" style="display:inline-block;background:#002147;color:#f3d478;border:1px solid #d4af37;'
            'padding:5px 12px;border-radius:999px;font-weight:800;font-size:11px;text-decoration:none;">'
            'Inspect Chats &rarr;</a>',
            url,
        )
    inspect_chats_btn.short_description = "Audit"

    def inspect_user_chats_view(self, request, user_id):
        if not (request.user and request.user.is_superuser):
            raise PermissionDenied("Superuser clearance is required to audit AI chats.")

        target_user = get_object_or_404(
            User.objects.select_related('portal_profile__workspace', 'portal_profile__branch'),
            pk=user_id,
        )
        raw_curr = (request.GET.get('currency') or 'ALL').strip().upper()
        selected_curr = raw_curr if raw_curr in ('ALL', 'GHS', 'USD', 'EUR', 'GBP') else 'ALL'

        valid_pages = [code for code, _ in AskAiThread.PAGE_CONTEXT_CHOICES]
        raw_page = (request.GET.get('page') or 'all').strip().lower()
        selected_page = raw_page if raw_page in valid_pages else 'all'

        threads_qs = (
            AskAiThread.objects.filter(user=target_user)
            .select_related('workspace', 'branch')
            .annotate(msg_count=Count('messages'))
            .order_by('-is_pinned', '-updated_at', '-id')
        )
        if selected_curr != 'ALL':
            threads_qs = threads_qs.filter(currency=selected_curr)
        if selected_page != 'all':
            threads_qs = threads_qs.filter(page_context=selected_page)

        threads = list(threads_qs)
        raw_tid = (request.GET.get('thread') or '').strip()
        active_thread = None
        if raw_tid.isdigit():
            active_thread = next((t for t in threads if t.id == int(raw_tid)), None)
        if active_thread is None and threads:
            active_thread = threads[0]

        thread_messages = (
            list(active_thread.messages.all().order_by('created_at', 'id'))
            if active_thread
            else []
        )

        # Log superuser audit view for complete governance accountability
        ActivityLog.objects.create(
            workspace=getattr(getattr(target_user, 'portal_profile', None), 'workspace', None),
            user=request.user,
            category='AUTH',
            action=f"Superuser audited AI Chat history for user '{target_user.username}'"[:255],
            ip_address=request.META.get('REMOTE_ADDR'),
            browser=(request.META.get('HTTP_USER_AGENT') or '')[:255],
        )

        # Auto-escaped Django template rendered directly inside Admin base_site.html (zero XSS risk)
        tpl_source = """{% extends "admin/base_site.html" %}
{% block content %}
{{ sidebar_removal }}
<div style="max-width:1280px;margin:0 auto;font-family:Inter,system-ui,sans-serif;">
  <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;margin-bottom:18px;padding:18px 22px;border-radius:16px;background:linear-gradient(135deg,#001a3a 0%,#030b18 100%);border:1.5px solid #d4af37;color:#f8fafc;">
    <div>
      <div style="font-size:11px;font-weight:800;letter-spacing:1.4px;text-transform:uppercase;color:#f3d478;margin-bottom:4px;">
        SUPERUSER COMPLIANCE &amp; SUPPORT INSPECTOR (READ-ONLY)
      </div>
      <h2 style="margin:0;color:#ffffff;font-size:20px;font-weight:900;">
        AI Chat Vault — {{ target_user.username }}{% if target_user.get_full_name %} ({{ target_user.get_full_name }}){% endif %}
      </h2>
      <div style="font-size:12px;color:#cbd5e1;margin-top:4px;">
        Business Vault: <strong style="color:#fef08a;">{{ vault_name }}</strong>
        &bull; Threads Shown: <strong>{{ threads|length }}</strong>
      </div>
    </div>
    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">
      {% for c in currency_filters %}
      <a href="?currency={{ c }}&page={{ selected_page }}"
         style="padding:6px 12px;border-radius:999px;font-size:11px;font-weight:800;text-decoration:none;
                {% if selected_curr == c %}background:#d4af37;color:#00142c;{% else %}background:rgba(255,255,255,0.08);color:#e2e8f0;border:1px solid rgba(255,255,255,0.16);{% endif %}">
        {{ c }}
      </a>
      {% endfor %}
      <a href="{{ back_url }}"
         style="padding:7px 14px;border-radius:999px;font-size:11px;font-weight:800;text-decoration:none;background:rgba(255,255,255,0.12);color:#ffffff;border:1px solid rgba(255,255,255,0.25);">
        &larr; All Users
      </a>
    </div>
  </div>

  <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-bottom:14px;">
    <a href="?currency={{ selected_curr }}&page=all"
       style="padding:4px 11px;border-radius:999px;font-size:11px;font-weight:800;text-decoration:none;
              {% if selected_page == 'all' %}background:#002147;color:#fef08a;border:1px solid #d4af37;{% else %}background:#0f172a;color:#cbd5e1;border:1px solid #334155;{% endif %}">
      All Pages
    </a>
    {% for p_code, p_label in page_filters %}
    <a href="?currency={{ selected_curr }}&page={{ p_code }}"
       style="padding:4px 11px;border-radius:999px;font-size:11px;font-weight:700;text-decoration:none;
              {% if selected_page == p_code %}background:#002147;color:#fef08a;border:1px solid #d4af37;{% else %}background:#0f172a;color:#cbd5e1;border:1px solid #334155;{% endif %}">
      {{ p_label }}
    </a>
    {% endfor %}
  </div>

  <div style="display:grid;grid-template-columns:340px minmax(0,1fr);gap:18px;align-items:start;">
    <div style="background:#0f172a;border:1px solid #334155;border-radius:16px;padding:14px;max-height:74vh;overflow-y:auto;">
      <div style="font-size:11px;font-weight:800;text-transform:uppercase;letter-spacing:1px;color:#f3d478;margin-bottom:10px;">
        Saved Chat Threads ({{ threads|length }})
      </div>
      {% if threads %}
        {% for th in threads %}
        <a href="?currency={{ selected_curr }}&page={{ selected_page }}&thread={{ th.id }}"
           style="display:block;padding:11px 12px;margin-bottom:8px;border-radius:12px;text-decoration:none;
                  {% if active_thread and active_thread.id == th.id %}background:rgba(212,175,55,0.2);border:1.5px solid #d4af37;{% else %}background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.08);{% endif %}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:4px;flex-wrap:wrap;">
            <span style="font-size:10px;font-weight:800;padding:2px 7px;border-radius:999px;background:#002147;color:#f3d478;">
              {{ th.get_page_context_display }} &bull; {{ th.currency }}
            </span>
            <span style="font-size:10px;color:#94a3b8;">
              {% if th.is_pinned %}[PINNED] {% endif %}{{ th.msg_count }} msg{{ th.msg_count|pluralize }}
            </span>
          </div>
          <div style="font-size:13px;font-weight:800;color:#ffffff;line-height:1.35;">{{ th.title }}</div>
          <div style="font-size:11px;color:#94a3b8;margin-top:4px;">FY {{ th.fiscal_year }} &bull; Updated {{ th.updated_at|date:"d M Y, h:i A" }}</div>
        </a>
        {% endfor %}
      {% else %}
        <div style="padding:24px 12px;text-align:center;color:#94a3b8;font-size:13px;">
          No AI chat threads recorded for this filter yet.
        </div>
      {% endif %}
    </div>

    <div style="background:#0b1220;border:1px solid #334155;border-radius:16px;padding:18px 20px;min-height:460px;max-height:74vh;overflow-y:auto;">
      {% if active_thread %}
        <div style="padding-bottom:12px;margin-bottom:16px;border-bottom:1px solid rgba(255,255,255,0.1);display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;">
          <div>
            <div style="font-size:16px;font-weight:900;color:#ffffff;">{{ active_thread.title }}</div>
            <div style="font-size:11px;color:#94a3b8;margin-top:2px;">
              Thread #{{ active_thread.id }} &bull; Page: <strong style="color:#fef08a;">{{ active_thread.get_page_context_display }}</strong>
              &bull; {{ active_thread.currency }} &bull; FY {{ active_thread.fiscal_year }}
              {% if active_thread.branch %} &bull; Branch: {{ active_thread.branch.name }}{% endif %}
              &bull; Started {{ active_thread.created_at|date:"d M Y, h:i A" }}
            </div>
          </div>
        </div>

        {% if thread_messages %}
          <div style="display:flex;flex-direction:column;gap:14px;">
            {% for m in thread_messages %}
            <div style="max-width:88%;padding:12px 15px;border-radius:14px;line-height:1.6;font-size:13px;white-space:pre-wrap;
                        {% if m.role == 'user' %}align-self:flex-end;background:linear-gradient(135deg,#f7e29c,#d4af37);color:#030a17;font-weight:600;{% else %}align-self:flex-start;background:#162033;border:1px solid rgba(255,255,255,0.1);color:#f1f5f9;{% endif %}">
              <div style="font-size:10px;font-weight:800;letter-spacing:0.6px;text-transform:uppercase;margin-bottom:5px;opacity:0.8;">
                {% if m.role == 'user' %}{{ target_user.username }}{% else %}AskNanaBill AI{% if m.engine_mode %} ({{ m.engine_mode }}){% endif %}{% endif %}
                &bull; {{ m.created_at|date:"d M Y, h:i A" }}
              </div>
              {% if m.attachment_name %}
              <div style="display:inline-block;margin-bottom:6px;padding:3px 9px;border-radius:8px;background:rgba(0,0,0,0.18);font-size:11px;font-weight:800;">
                [{{ m.attachment_kind|default:"FILE" }}] {{ m.attachment_name }} ({{ m.attachment_size_kb }} KB)
              </div>
              {% endif %}
              {{ m.content }}
            </div>
            {% endfor %}
          </div>
        {% else %}
          <div style="padding:36px 12px;text-align:center;color:#94a3b8;font-size:13px;">This thread has no messages yet.</div>
        {% endif %}
      {% else %}
        <div style="padding:54px 16px;text-align:center;color:#94a3b8;font-size:14px;">
          Select a thread on the left to inspect the full conversation transcript.
        </div>
      {% endif %}
    </div>
  </div>
</div>
{% endblock %}"""

        prof = getattr(target_user, 'portal_profile', None)
        vault_name = prof.workspace.institution_name if (prof and prof.workspace) else "Unassigned"
        context = {
            **self.admin_site.each_context(request),
            'title': f"AI Chat — {target_user.username}",
            'sidebar_removal': mark_safe(SIDEBAR_CSS),
            'target_user': target_user,
            'vault_name': vault_name,
            'threads': threads,
            'active_thread': active_thread,
            'thread_messages': thread_messages,
            'selected_curr': selected_curr,
            'currency_filters': ['ALL', 'GHS', 'USD', 'EUR', 'GBP'],
            'selected_page': selected_page,
            'page_filters': list(AskAiThread.PAGE_CONTEXT_CHOICES),
            'back_url': reverse('admin:invoices_aichatusermonitor_changelist'),
        }
        rendered = engines['django'].from_string(tpl_source).render(context, request=request)
        return HttpResponse(rendered)


try:
    admin.site.unregister(User)
except admin.sites.NotRegistered:
    pass
admin.site.register(User, NanaBillUserAdmin)


@admin.register(Employee)
class EmployeeAdmin(BaseAdmin):
    list_display = (
        'employee_code', 'full_name', 'workspace', 'branch', 'tax_profile',
        'basic_salary', 'payout_channel', 'masked_account_display',
        'recipient_verified_badge', 'is_active',
    )
    list_filter = ('workspace', 'tax_profile', 'payout_channel', 'is_active')
    search_fields = ('employee_code', 'full_name', 'email', 'phone', 'ghana_card_or_tin', 'ssnit_number')
    exclude = ('account_number',)
    readonly_fields = (
        'employee_code', 'masked_account_display', 'paystack_recipient_code',
        'created_by', 'created_at', 'updated_at',
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('workspace', 'branch')

    def has_module_permission(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def has_add_permission(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_change_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        if not (request.user and request.user.is_superuser):
            return False
        if obj is not None and PayrollPayoutLine.objects.filter(employee_id=obj.pk).exists():
            return False
        return True

    def delete_queryset(self, request, queryset):
        if not (request.user and request.user.is_superuser):
            raise PermissionDenied("Superuser clearance is required.")
        blocked = 0
        deletable_ids = []
        for emp in queryset:
            if PayrollPayoutLine.objects.filter(employee_id=emp.pk).exists():
                blocked += 1
            else:
                deletable_ids.append(emp.pk)
        if deletable_ids:
            Employee.objects.filter(id__in=deletable_ids).delete()
        if blocked:
            self.message_user(
                request,
                f"Skipped {blocked} employee(s) linked to payroll history (deactivate instead).",
                level='WARNING',
            )

    def save_model(self, request, obj, form, change):
        if not change and not obj.created_by_id:
            obj.created_by = request.user
        if not obj.workspace_id:
            obj.workspace = get_user_workspace(request.user) or get_primary_system_config()
        super().save_model(request, obj, form, change)

    @admin.display(description='Payout Account')
    def masked_account_display(self, obj):
        return f"{obj.bank_name or obj.payout_channel} ({obj.masked_account_number})"

    @admin.display(description='Paystack Recipient')
    def recipient_verified_badge(self, obj):
        if obj.paystack_recipient_code:
            return mark_safe(
                '<span style="background:#15803d;color:#ffffff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
                'VERIFIED</span>'
            )
        return mark_safe(
            '<span style="background:#d97706;color:#ffffff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
            'UNVERIFIED</span>'
        )


class PayrollPayoutLineInline(admin.TabularInline):
    model = PayrollPayoutLine
    extra = 0
    can_delete = False
    fields = (
        'employee_code_snapshot', 'employee_name_snapshot', 'tax_profile_snapshot',
        'gross_pay', 'employee_ssnit', 'total_tax_withheld', 'net_pay',
        'account_number_masked', 'transfer_status', 'transfer_reference',
        'approval_verified_at', 'paid_at',
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PayrollRun)
class PayrollRunAdmin(BaseAdmin):
    list_display = (
        'run_code', 'workspace', 'branch', 'period_display', 'status_badge',
        'total_gross_pay', 'total_paye_tax', 'total_net_pay',
        'seal_badge', 'scheduled_for', 'paye_remitted', 'ssnit_remitted',
    )
    list_filter = ('workspace', 'status', 'pay_year', 'pay_month', 'paye_remitted', 'ssnit_remitted')
    search_fields = ('run_code', 'notes', 'paye_remittance_ref', 'ssnit_remittance_ref')
    exclude = ('authorization_seal',)
    readonly_fields = (
        'run_code', 'workspace', 'branch', 'pay_year', 'pay_month', 'pay_date',
        'currency', 'status', 'scheduled_for', 'seal_badge',
        'authorized_by', 'authorized_at',
        'total_gross_pay', 'total_employee_ssnit', 'total_employer_ssnit',
        'total_tier1_ssnit', 'total_tier2_trustee', 'total_tier3_provident',
        'total_paye_tax', 'total_other_deductions', 'total_net_pay',
        'total_transfer_fees', 'total_employer_cost',
        'paye_remitted', 'paye_remitted_at', 'paye_remittance_ref',
        'ssnit_remitted', 'ssnit_remitted_at', 'ssnit_remittance_ref',
        'created_by', 'created_at', 'updated_at',
    )
    inlines = [PayrollPayoutLineInline]
    actions = None

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('workspace', 'branch', 'authorized_by')

    def has_module_permission(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.status != 'DRAFT':
            return False
        return bool(request.user and request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description='Pay Period')
    def period_display(self, obj):
        return obj.period_label

    @admin.display(description='Status')
    def status_badge(self, obj):
        colors = {
            'DRAFT': '#0284c7',
            'SCHEDULED': '#7c3aed',
            'PROCESSING': '#d97706',
            'COMPLETED': '#15803d',
            'PARTIAL': '#ea580c',
            'FAILED': '#dc2626',
        }
        bg = colors.get(obj.status, '#475569')
        return format_html(
            '<span style="background:{};color:#ffffff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">{}</span>',
            bg, obj.get_status_display(),
        )

    @admin.display(description='Batch Seal')
    def seal_badge(self, obj):
        if obj and obj.authorization_seal:
            return mark_safe(
                '<span style="background:#002147;color:#f3d478;border:1px solid #d4af37;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
                'HMAC SEALED</span>'
            )
        return mark_safe(
            '<span style="background:#64748b;color:#ffffff;padding:3px 9px;border-radius:999px;font-weight:800;font-size:10px;">'
            'UNSEALED</span>'
        )


@admin.register(PayrollPayoutLine)
class PayrollPayoutLineAdmin(BaseAdmin):
    list_display = (
        'payroll_run', 'employee_name_snapshot', 'workspace', 'gross_pay',
        'total_tax_withheld', 'net_pay', 'transfer_status', 'transfer_reference',
        'approval_verified_at', 'paid_at',
    )
    list_filter = ('workspace', 'transfer_status', 'tax_profile_snapshot', 'payout_channel_snapshot')
    search_fields = ('employee_name_snapshot', 'employee_code_snapshot', 'transfer_reference', 'paystack_transfer_code')
    exclude = ('approval_seal',)
    actions = None

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('payroll_run', 'workspace', 'branch')

    def get_readonly_fields(self, request, obj=None):
        return tuple(f.name for f in PayrollPayoutLine._meta.fields if f.name != 'approval_seal')

    def has_module_permission(self, request):
        return bool(request.user and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user and request.user.is_superuser)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False 
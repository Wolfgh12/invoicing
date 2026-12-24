import random
import re
from decimal import Decimal
from django.db import models
from django.contrib.auth.models import User
from django.db.models import Sum, F
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from django.templatetags.static import static 
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.conf import settings
from django.utils import timezone
from django.contrib.auth.signals import user_logged_in

class SystemConfiguration(models.Model):
    """
    Stores global settings for the portal (Singleton Pattern).
    Ensures the 'Financial Preferences' toggles actually save data.
    """
    institution_name = models.CharField(max_length=255, default="NanaBill")
    institution_email = models.EmailField(default="billing@nanabill.com")
    smtp_password = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="16-character Email App Password so outgoing emails send directly from this address"
    )
    institution_address = models.TextField(default="P.O. Box 123, Accra, Ghana")
    tax_id_number = models.CharField(
        max_length=50,
        blank=True,
        default='',
        help_text="Business GRA Taxpayer Identification Number (TIN) printed on tax invoices and receipts"
    )
    DEFAULT_TAX_SCHEME_CHOICES = [
        ('EXEMPT', 'Non-VAT / Tax-Exempt (0%)'),
        ('GH_VAT_2026', 'Ghana Standard VAT 2026 (15% VAT + 2.5% NHIL + 2.5% GETFund = 20%)'),
        ('CUSTOM', 'Custom Tax / Levy Rate'),
    ]
    DEFAULT_TAX_MODE_CHOICES = [
        ('EXCLUSIVE', 'Tax-Exclusive (Add tax on top of unit prices)'),
        ('INCLUSIVE', 'Tax-Inclusive (Unit prices already include tax)'),
    ]
    default_tax_scheme = models.CharField(
        max_length=20,
        choices=DEFAULT_TAX_SCHEME_CHOICES,
        default='EXEMPT',
        help_text="Default tax regime pre-selected when creating new invoices"
    )
    default_tax_mode = models.CharField(
        max_length=12,
        choices=DEFAULT_TAX_MODE_CHOICES,
        default='EXCLUSIVE',
        help_text="Whether unit rates are quoted before tax (Exclusive) or already include tax (Inclusive)"
    )
    custom_tax_label = models.CharField(
        max_length=40,
        blank=True,
        default='VAT / Levy',
        help_text="Label printed when Custom Tax is chosen (e.g. CST 5% or Tourism Levy)"
    )
    custom_tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Custom tax percentage (0.00 to 50.00)"
    )
    base_currency = models.CharField(max_length=10, default="GHS")
    logo = models.ImageField(
        upload_to='brand_logos/',
        blank=True,
        null=True,
        help_text="White-label business logo displayed on all invoices, receipts, and watermarks"
    )
    original_logo = models.ImageField(
        upload_to='brand_logos/originals/',
        blank=True,
        null=True,
        help_text="Untouched original logo preserved for restoring or manual touch-up"
    )
    signature = models.ImageField(
        upload_to='brand_signatures/',
        blank=True,
        null=True,
        help_text="Extracted transparent ink signature stamped onto official receipts"
    )
    signature_scale = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        default=Decimal('1.00'),
        help_text="Saved zoom multiplier (0.50 to 2.50) for the official stamp signature across all PDFs"
    )
    signature_offset_x = models.SmallIntegerField(
        default=0,
        help_text="Horizontal position offset (-250 to +250 px) on the Authorized Signature line"
    )
    signature_offset_y = models.SmallIntegerField(
        default=0,
        help_text="Vertical position offset (-120 to +120 px) on the Authorized Signature line"
    )
    primary_color = models.CharField(
        max_length=7,
        default="#002147",
        help_text="Primary brand color extracted from logo or chosen in Settings"
    )
    secondary_color = models.CharField(
        max_length=7,
        default="#D4AF37",
        help_text="Secondary accent color extracted from logo or chosen in Settings"
    )
    
    default_payment_instructions = models.TextField(
        blank=True,
        null=True,
        help_text="Default bank details shown on invoices (e.g. ABSA account info)"
    )

    REMINDER_INTERVAL_CHOICES = [
        (3, 'Every 3 Days'),
        (5, 'Every 5 Days'),
        (7, 'Every 7 Days (1 Week)'),
        (14, 'Every 14 Days (2 Weeks)'),
    ]

    auto_generate_ledger = models.BooleanField(default=True)
    enable_inventory = models.BooleanField(
        default=False,
        help_text="Enable Inventory & Stock Accountability (product catalog, branch stock tracking, auto-deduction & anti-theft movement log)"
    )
    allow_negative_stock = models.BooleanField(
        default=False,
        help_text="When OFF (recommended), blocks staff from invoicing more units than are physically in stock at that branch"
    )
    auto_send_email_invoices = models.BooleanField(
        default=False,
        help_text="Automatically email stamped Invoice PDFs to clients when an invoice is created"
    )
    auto_send_email_receipts = models.BooleanField(
        default=False,
        help_text="Automatically email stamped Receipt PDFs to clients whenever a payment is recorded"
    )
    auto_send_payment_reminders = models.BooleanField(
        default=True,
        help_text="Automatically email payment reminders to both client and business owner for unpaid invoices"
    )
    reminder_interval_days = models.PositiveSmallIntegerField(
        choices=REMINDER_INTERVAL_CHOICES,
        default=3,
        help_text="Number of days between automatic reminders starting from invoice creation date"
    )
    reminder_pause_after = models.PositiveSmallIntegerField(
        default=8,
        help_text="Number of reminders sent in a cycle before triggering a 2-day cool-down pause (0 disables pause)"
    )
    reminder_pause_days = models.PositiveSmallIntegerField(
        default=2,
        help_text="Extra cool-down pause duration in days after reaching the cycle reminder cap"
    )
    last_reminder_sweep_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Last timestamp an automatic background reminder check ran"
    )

    enable_online_payments = models.BooleanField(
        default=False,
        help_text="Enable Paystack online payment links on invoices, emails, and WhatsApp"
    )
    allow_partial_online_payments = models.BooleanField(
        default=True,
        help_text="Allow clients to pay custom installment amounts online"
    )
    convert_foreign_to_ghs = models.BooleanField(
        default=True,
        help_text="Convert USD, EUR, and GBP balances to GHS at Paystack checkout"
    )
    pass_gateway_fee_to_client = models.BooleanField(
        default=False,
        help_text="When ON, adds Paystack's 1.95% processing fee transparently at online checkout so the business receives 100% of its invoiced balance"
    )
    PAYOUT_ACCOUNT_TYPES = [
        ('MOMO', 'Mobile Money (MTN / Telecel / AirtelTigo)'),
        ('BANK', 'Ghanaian Bank Account'),
    ]

    paystack_public_key = models.CharField(max_length=255, blank=True, null=True)
    paystack_secret_key = models.CharField(max_length=255, blank=True, null=True)
    paystack_secret_key_encrypted = models.TextField(
        blank=True,
        null=True,
        help_text="Fernet-encrypted Paystack Secret Key (never stored in plaintext or exposed to templates)"
    )
    paystack_secret_key_last4 = models.CharField(
        max_length=24,
        blank=True,
        default='',
        help_text="Safe masked preview of the connected Paystack Secret Key (e.g. sk_live_••••1234)"
    )
    paystack_webhook_token = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
        null=True,
        db_index=True,
        help_text="Opaque cryptographically random per-vault webhook token for Paystack callbacks"
    )
    paystack_approval_token = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
        null=True,
        db_index=True,
        help_text="Separate opaque per-vault token for Paystack Server Transfer Approval URL"
    )
    paystack_subaccount_code = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Paystack Subaccount code (ACCT_...) where business payouts settle automatically"
    )
    payout_account_type = models.CharField(
        max_length=10,
        choices=PAYOUT_ACCOUNT_TYPES,
        default='MOMO',
        help_text="Settlement destination type (Mobile Money wallet or Ghanaian Bank Account)"
    )
    payout_bank_code = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        help_text="Paystack settlement_bank code for the business's bank or MoMo network"
    )
    payout_bank_name = models.CharField(
        max_length=120,
        blank=True,
        null=True,
        help_text="Human-readable bank or Mobile Money network name"
    )
    payout_account_number = models.CharField(
        max_length=30,
        blank=True,
        null=True,
        help_text="Business bank account number or Mobile Money wallet number"
    )
    payout_account_name = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Verified account holder name returned by Paystack"
    )
    usd_to_ghs_rate = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('15.5000'))
    eur_to_ghs_rate = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('16.8000'))
    gbp_to_ghs_rate = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('19.8000'))

    # --- BRING-YOUR-OWN (BYO) META WHATSAPP CLOUD API (100% WHITE-LABEL) ---
    WHATSAPP_SENDER_MODES = [
        ('MANAGED', 'Legacy Managed Mode'),
        ('CUSTOM', 'Bring Your Own Meta Cloud API Number'),
    ]

    auto_send_whatsapp_invoices = models.BooleanField(
        default=False,
        help_text="Automatically send stamped Invoice PDFs via your own Meta WhatsApp Cloud API on creation & partial payments"
    )
    auto_send_whatsapp_receipts = models.BooleanField(
        default=False,
        help_text="Automatically send official PAID Receipt PDFs via your own Meta WhatsApp Cloud API upon full clearance"
    )
    auto_send_whatsapp_reminders = models.BooleanField(
        default=False,
        help_text="Automatically send payment reminders via your own Meta WhatsApp Cloud API for unpaid balances"
    )
    whatsapp_sender_mode = models.CharField(
        max_length=16,
        choices=WHATSAPP_SENDER_MODES,
        default='CUSTOM',
        help_text="Direct Bring-Your-Own Meta WhatsApp Business Cloud API"
    )
    whatsapp_credits = models.PositiveIntegerField(
        default=0,
        help_text="Legacy field retained for migration safety (0% NanaBill WhatsApp markup in BYO mode)"
    )
    whatsapp_phone_number_id = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Business's own Meta WhatsApp Phone Number ID"
    )
    whatsapp_business_account_id = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Business's own Meta WhatsApp Business Account (WABA) ID"
    )
    whatsapp_access_token_encrypted = models.TextField(
        blank=True,
        null=True,
        help_text="Fernet-encrypted permanent Meta System User access token (never exposed to templates)"
    )
    whatsapp_token_last4 = models.CharField(
        max_length=32,
        blank=True,
        default='',
        help_text="Safe masked preview of the saved Meta permanent access token"
    )
    whatsapp_app_secret_encrypted = models.TextField(
        blank=True,
        null=True,
        help_text="Fernet-encrypted Meta App Secret used strictly for HMAC-SHA256 webhook verification"
    )
    whatsapp_app_secret_last4 = models.CharField(
        max_length=32,
        blank=True,
        default='',
        help_text="Safe masked preview of the saved Meta App Secret"
    )
    whatsapp_webhook_token = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
        null=True,
        db_index=True,
        help_text="Opaque cryptographically random per-vault webhook token for Meta delivery/read callbacks"
    )
    whatsapp_verify_token = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text="Per-vault verify token pasted into Meta App Dashboard -> Webhooks for GET handshake"
    )
    whatsapp_display_number = models.CharField(
        max_length=30,
        blank=True,
        null=True,
        help_text="Human-readable WhatsApp Business phone number (e.g. +233 24 000 0000)"
    )
    whatsapp_template_invoice = models.CharField(
        max_length=120,
        blank=True,
        default='invoice_issued',
        help_text="Approved Meta Utility template name for new invoices"
    )
    whatsapp_template_partial = models.CharField(
        max_length=120,
        blank=True,
        default='installment_update',
        help_text="Approved Meta Utility template name for partial installment updates"
    )
    whatsapp_template_receipt = models.CharField(
        max_length=120,
        blank=True,
        default='official_receipt',
        help_text="Approved Meta Utility template name for fully paid official receipts"
    )
    whatsapp_template_reminder = models.CharField(
        max_length=120,
        blank=True,
        default='payment_reminder',
        help_text="Approved Meta Utility template name for payment reminders"
    )
    whatsapp_template_language = models.CharField(
        max_length=20,
        blank=True,
        default='en_US',
        help_text="Meta template language code (e.g. en_US, en_GB, en)"
    )

    # --- NANABILL LICENSE TIER & SEAT CAPACITY (PLATFORM ARCHITECT CONTROLLED) ---
    LICENSE_TIER_CHOICES = [
        ('INDIVIDUAL', 'Individual License — 6 Logins (GH₵ 2,000/yr)'),
        ('CORPORATE', 'Corporate License — Unlimited Logins + Branch Accounts (GH₵ 3,000/yr)'),
    ]

    license_tier = models.CharField(
        max_length=20,
        choices=LICENSE_TIER_CHOICES,
        default='INDIVIDUAL',
        help_text="Active workspace license. Individual caps active logins at 6; Corporate unlocks unlimited logins and isolated Branch Accounts."
    )
    license_seat_limit = models.PositiveIntegerField(
        default=6,
        help_text="Maximum active logins allowed under the Individual License (default: 6). Ignored on Corporate (unlimited)."
    )
    SUBSCRIPTION_CYCLE_CHOICES = [
        ('TRIAL', '30-Day Free Trial'),
        ('MONTHLY_PASS', '30-Day Mobile Money / Card Pass'),
        ('ANNUAL', 'Annual License (12 Months)'),
    ]
    subscription_cycle = models.CharField(
        max_length=16,
        choices=SUBSCRIPTION_CYCLE_CHOICES,
        default='TRIAL',
        help_text="Active billing cycle (30-Day Free Trial, self-renewing 30-Day MoMo Pass, or Annual License)"
    )
    subscription_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Expiration timestamp for the active 30-Day Pass or Annual License"
    )

    # --- WOLVATARR ACTIVE INTERCEPT MASTER KILL-SWITCH ---
    enable_active_intercept = models.BooleanField(
        default=True,
        help_text="Master ON/OFF switch for Wolvatarr Active Intercept (server-side perimeter + client-side anti-DevTools/Inspect/Console shield)"
    )

    def save(self, *args, **kwargs):
        import secrets
        from django.core.cache import cache
        from .paystack_vault import generate_vault_webhook_token

        if self.license_seat_limit is None or self.license_seat_limit < 1:
            self.license_seat_limit = 6
        if not (self.paystack_webhook_token or '').strip():
            self.paystack_webhook_token = generate_vault_webhook_token()
        if not (self.paystack_approval_token or '').strip():
            self.paystack_approval_token = generate_vault_webhook_token()
        if not (self.whatsapp_webhook_token or '').strip():
            self.whatsapp_webhook_token = secrets.token_urlsafe(24)
        if not (self.whatsapp_verify_token or '').strip():
            self.whatsapp_verify_token = f"wa_verify_{secrets.token_urlsafe(18)}"
        super().save(*args, **kwargs)
        # Immediately reflect master shield toggle across all workers
        cache.delete('wai_master_enabled_v1')

    @property
    def is_corporate_license(self):
        return (self.license_tier or 'INDIVIDUAL').upper() == 'CORPORATE'

    @property
    def effective_seat_limit(self):
        """Returns None (unlimited) for Corporate, or integer cap (default 6) for Individual."""
        if self.is_corporate_license:
            return None
        return max(1, int(self.license_seat_limit or 6))

    @property
    def has_custom_whatsapp_token(self):
        return bool((self.whatsapp_access_token_encrypted or '').strip())

    @property
    def has_whatsapp_app_secret(self):
        return bool((self.whatsapp_app_secret_encrypted or '').strip())

    @property
    def has_byo_whatsapp_keys(self):
        return bool(
            (self.whatsapp_phone_number_id or '').strip()
            and (self.whatsapp_access_token_encrypted or '').strip()
        )

    @property
    def has_byo_paystack_keys(self):
        has_pk = bool((self.paystack_public_key or '').strip())
        has_sk = bool((self.paystack_secret_key_encrypted or '').strip() or (self.paystack_secret_key or '').strip())
        return has_pk and has_sk

    @property
    def paystack_mode(self):
        pk = (self.paystack_public_key or '').strip()
        if not self.has_byo_paystack_keys:
            return 'UNCONFIGURED'
        if pk.startswith('pk_live_'):
            return 'LIVE'
        if pk.startswith('pk_test_'):
            return 'TEST'
        return 'UNCONFIGURED'

    def __str__(self):
        tier_tag = "Corporate • Unlimited" if self.is_corporate_license else f"Individual • {self.effective_seat_limit} Seats"
        return f"{self.institution_name or 'NanaBill'} [{tier_tag}]"

    class Meta:
        verbose_name = "Business Vault / Configuration"
        verbose_name_plural = "Business Vaults / Configurations"


class Branch(models.Model):
    """
    Isolated Branch Account inside a Corporate License Business Vault.
    Each branch maintains its own invoices, clients, receipts, staff logins,
    and ledger lane so multi-branch billing never conflicts — and two different
    businesses can both have an 'ACC' or 'Head Office' branch without colliding.
    """
    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='branches',
        help_text="Business Vault that owns this Branch Account"
    )
    name = models.CharField(max_length=120)
    code = models.CharField(
        max_length=10,
        help_text="Short unique branch code stamped onto branch invoices (e.g. ACC, KUM, TKD, HQ)"
    )
    location = models.CharField(max_length=255, blank=True, default='')
    phone = models.CharField(max_length=30, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    is_head_office = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='branches_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-is_head_office', 'name']
        verbose_name = "Branch Account"
        verbose_name_plural = "Branch Accounts"
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'name'], name='uniq_branch_name_per_workspace'),
            models.UniqueConstraint(fields=['workspace', 'code'], name='uniq_branch_code_per_workspace'),
        ]

    def save(self, *args, **kwargs):
        clean_code = re.sub(r'[^A-Za-z0-9]+', '', (self.code or '')).upper()[:8]
        if not clean_code:
            words = [w for w in re.split(r'[\s\-_]+', (self.name or 'BR')) if w]
            clean_code = ("".join(w[0].upper() for w in words[:3]) if len(words) >= 2 else re.sub(r'[^A-Za-z0-9]+', '', self.name or 'BR').upper()[:4]) or 'BR'
        self.code = clean_code
        super().save(*args, **kwargs)

    def __str__(self):
        biz_tag = f"{self.workspace.institution_name} — " if self.workspace_id else ""
        return f"{biz_tag}{self.name} ({self.code})"


class PortalUserProfile(models.Model):
    """
    Enforces strict Multi-Tenant Business Vault isolation + 4-role Least-Privilege RBAC:
    - workspace: locks every user strictly inside their own Business Vault.
    - Platform Architect (Django Superuser): controls global shield & client vaults.
    - Workspace Owner (OWNER): full business control, payouts, team seats & branches.
    - Accountant (ACCOUNTANT): priority access to Reports & General Ledger + full operations
      and multi-branch oversight (or single-branch if assigned), without payout/team control.
    - Branch Manager (BRANCH_MANAGER): runs assigned Corporate branch; Reports/Ledgers/Settings
      are explicitly controlled by the Workspace Owner.
    - Invoicing Staff (STAFF): daily operations only; Reports/Ledgers/Settings blocked by default
      unless explicitly granted by the Workspace Owner.
    """
    ROLE_CHOICES = [
        ('OWNER', 'Workspace Owner (Client Admin)'),
        ('ACCOUNTANT', 'Accountant (Finance & Audit)'),
        ('BRANCH_MANAGER', 'Branch Manager'),
        ('STAFF', 'Invoicing Staff'),
    ]
    STAFF_TYPE_CHOICES = [
        ('DESK', 'Desk Staff (Portal Login + Payroll)'),
        ('NON_DESK', 'Non-Desk Staff (Payroll-Only — No Portal Login)'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='portal_profile')
    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='member_profiles',
        help_text="Business Vault this login belongs to. Strictly isolates all data from every other business."
    )
    staff_type = models.CharField(
        max_length=12,
        choices=STAFF_TYPE_CHOICES,
        default='DESK',
        db_index=True,
        help_text="Desk Staff can log into the portal and join Payroll. Non-Desk Staff are Payroll-Only (cannot log in) and still consume a license seat while active."
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='STAFF', db_index=True)
    branch = models.ForeignKey(
        Branch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='staff_profiles',
        help_text="Assigned Branch Account (Corporate tier). Leave blank for Head Office / Owner / Company-Wide Accountant access."
    )
    can_access_reports = models.BooleanField(
        default=False,
        help_text="Allow this user to view Executive Reports, debt breakdowns, and PDF report exports."
    )
    can_access_ledger = models.BooleanField(
        default=False,
        help_text="Allow this user to view the General Ledger, Cashbook, Trial Balance, expenses, and exports."
    )
    can_access_settings = models.BooleanField(
        default=False,
        help_text="Allow this user to open Business Settings (Paystack Payouts & Team Controls always remain Owner-only)."
    )
    can_manage_inventory = models.BooleanField(
        default=False,
        help_text="Allow this user to add catalog products, restock, and log branch transfers (Stock-Take loss/audit adjustments always remain Owner-only)."
    )
    is_platform_architect = models.BooleanField(
        default=False,
        help_text="Tick ONLY for Wolvatarr engineering superuser accounts so they do not consume one of the client's licensed seats."
    )
    phone = models.CharField(
        max_length=24,
        blank=True,
        default='',
        db_index=True,
        help_text="Active WhatsApp number in international format (e.g. +233241234567) for delivering login access and payroll notices."
    )
    must_change_password = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Forces this Desk Staff member to change their temporary password on login before accessing any portal page."
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='issued_portal_profiles',
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['workspace_id', 'role', 'user__username']
        verbose_name = "Portal User License"
        verbose_name_plural = "Portal User Licenses"

    @property
    def is_payroll_only(self):
        return (self.staff_type or 'DESK').upper() == 'NON_DESK'

    def save(self, *args, **kwargs):
        normalized_type = (self.staff_type or 'DESK').strip().upper()
        self.staff_type = 'NON_DESK' if normalized_type == 'NON_DESK' else 'DESK'

        if self.staff_type == 'NON_DESK':
            if self.user_id and User.objects.filter(pk=self.user_id, is_superuser=True).exists():
                raise ValidationError("Platform Architect (superuser) accounts cannot be set to Non-Desk (Payroll-Only).")
            is_existing_owner = bool(
                self.pk and PortalUserProfile.objects.filter(pk=self.pk, role='OWNER').exists()
            )
            if self.role == 'OWNER' or is_existing_owner:
                raise ValidationError("Workspace Owners cannot be set to Non-Desk (Payroll-Only). Change their role first.")

            # Strip all portal privileges so a Non-Desk record can never hold elevated flags in the DB
            self.role = 'STAFF'
            self.can_access_reports = False
            self.can_access_ledger = False
            self.can_access_settings = False
            self.can_manage_inventory = False
            self.is_platform_architect = False
            self.must_change_password = False

            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = list(
                    set(update_fields)
                    | {
                        'staff_type',
                        'role',
                        'can_access_reports',
                        'can_access_ledger',
                        'can_access_settings',
                        'can_manage_inventory',
                        'is_platform_architect',
                        'must_change_password',
                    }
                )

        super().save(*args, **kwargs)

        # Lock out password and kill active sessions whenever a profile is Non-Desk (Payroll-Only)
        if self.staff_type == 'NON_DESK' and self.user_id:
            linked_user = User.objects.filter(pk=self.user_id).only('id', 'password').first()
            if linked_user and linked_user.has_usable_password():
                linked_user.set_unusable_password()
                User.objects.filter(pk=linked_user.pk).update(password=linked_user.password)
            try:
                from .licensing import revoke_user_sessions
                revoke_user_sessions(self.user_id)
            except Exception:
                pass

    def __str__(self):
        biz_tag = f"{self.workspace.institution_name} • " if self.workspace_id else ""
        branch_tag = f" • {self.branch.code}" if self.branch else ""
        type_tag = " • Payroll-Only" if self.is_payroll_only else ""
        return f"{self.user.username} [{biz_tag}{self.get_role_display()}{branch_tag}{type_tag}]"

class Student(models.Model):
    LEVEL_CHOICES = [
        ('100', 'Level 100'),
        ('200', 'Level 200'),
        ('300', 'Level 300'),
        ('400', 'Level 400'),
        ('PG', 'Post-Graduate'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='clients',
        help_text="Business Vault that owns this client profile"
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='clients',
        help_text="Assigned Branch Account for Corporate multi-branch isolation"
    )
    index_number = models.CharField(max_length=50, unique=True)
    full_name = models.CharField(max_length=200)
    program = models.CharField(max_length=200, blank=True, null=True)
    location = models.CharField(max_length=255, blank=True, null=True)
    # UPDATE: Made level optional (blank=True, null=True) so it can be left out of forms
    level = models.CharField(max_length=10, choices=LEVEL_CHOICES, default='100', blank=True, null=True)
    email = models.EmailField(blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    whatsapp_opt_in = models.BooleanField(
        default=True,
        help_text="Client consented to receive invoices, receipts, and payment reminders on WhatsApp"
    )
    profile_image = models.ImageField(upload_to='profile_pics/', null=True, blank=True)
    date_joined = models.DateTimeField(auto_now_add=True, null=True)

    def __str__(self):
        return f"{self.index_number} - {self.full_name}"

    @property
    def get_photo_url(self):
        if self.profile_image and hasattr(self.profile_image, 'url'):
            return self.profile_image.url
        return static('images/default-avatar.png')

    @property
    def available_currencies(self):
        """Returns a list of unique currencies used in this student's invoices."""
        return self.invoices.values_list('currency', flat=True).distinct()

    @property
    def missing_important_fields(self):
        """
        Returns a list of required (*) Important fields that are still blank
        (typically after a fast bulk import of names).
        """
        missing = []
        if not (self.full_name or '').strip():
            missing.append('Full Name / Business Name')
        if not (self.index_number or '').strip():
            missing.append('User ID / Reference Code')
        if not (self.location or '').strip():
            missing.append('Location')
        if not (self.email or '').strip():
            missing.append('Email Address')
        if not (self.phone or '').strip():
            missing.append('Phone / WhatsApp Number')
        return missing

    @property
    def is_profile_incomplete(self):
        return bool(self.missing_important_fields)

class Service(models.Model):
    CATEGORY_CHOICES = [
        ('TUITION', 'Tuition Fees'),
        ('ACCOMMODATION', 'Accommodation'),
        ('ADMIN', 'Administrative Fees'),
        ('OTHER', 'Other Services'),
    ]
    name = models.CharField(max_length=255)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='TUITION')
    default_rate = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        return f"{self.name} (GHS {self.default_rate})"

class InvoiceQuerySet(models.QuerySet):
    def delete(self):
        for inv in self.prefetch_related('items', 'payments'):
            if inv.is_paid_in_full:
                raise ValidationError(
                    f"Invoice #{inv.invoice_number} is Paid in Full and read-only."
                )
        return super().delete()


class InvoiceManager(models.Manager.from_queryset(InvoiceQuerySet)):
    pass


class InvoiceItemQuerySet(models.QuerySet):
    def delete(self):
        for item in self.select_related('invoice').prefetch_related('invoice__items', 'invoice__payments'):
            if item.invoice and item.invoice.is_paid_in_full:
                raise ValidationError(
                    f"Invoice #{item.invoice.invoice_number} is Paid in Full and read-only."
                )
        return super().delete()


class InvoiceItemManager(models.Manager.from_queryset(InvoiceItemQuerySet)):
    pass


class PaymentQuerySet(models.QuerySet):
    def delete(self):
        for pay in self.select_related('invoice').prefetch_related('invoice__items', 'invoice__payments'):
            if pay.invoice and pay.invoice.is_paid_in_full:
                raise ValidationError(
                    f"Invoice #{pay.invoice.invoice_number} is Paid in Full and read-only."
                )
        return super().delete()


class PaymentManager(models.Manager.from_queryset(PaymentQuerySet)):
    pass


class Invoice(models.Model):
    CURRENCY_CHOICES = [
        ('GHS', 'Ghana Cedi (GHS)'),
        ('USD', 'US Dollar ($)'),
        ('EUR', 'Euro (€)'),
        ('GBP', 'British Pound (£)'),
    ]
    TAX_SCHEME_CHOICES = [
        ('EXEMPT', 'Non-VAT / Tax-Exempt (0%)'),
        ('GH_VAT_2026', 'Ghana Standard VAT 2026 (15% VAT + 2.5% NHIL + 2.5% GETFund)'),
        ('CUSTOM', 'Custom Tax / Levy'),
    ]
    TAX_MODE_CHOICES = [
        ('EXCLUSIVE', 'Tax-Exclusive (Added to subtotal)'),
        ('INCLUSIVE', 'Tax-Inclusive (Included in total)'),
    ]

    MUTABLE_AFTER_PAID_FIELDS = frozenset({
        'mail_sent',
        'last_reminder_sent_at',
        'reminder_count',
        'reminder_cycle_count',
    })

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="invoices")
    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="invoices",
        help_text="Business Vault that owns this invoice"
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invoices",
        help_text="Originating Branch Account so branch billings never conflict"
    )
    student = models.ForeignKey(Student, on_delete=models.SET_NULL, null=True, related_name="invoices")
    invoice_number = models.CharField(max_length=50, unique=True)
    date_created = models.DateTimeField(auto_now_add=True)
    due_date = models.DateField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default='GHS')
    invoice_type = models.CharField(max_length=50, default="Fees")
    payment_instructions = models.TextField(blank=True, null=True)

    account_name = models.CharField(max_length=255, blank=True, null=True)
    account_number = models.CharField(max_length=100, blank=True, null=True)
    bank_name = models.CharField(max_length=255, blank=True, null=True)
    branch_name = models.CharField(max_length=255, blank=True, null=True)
    
    application_fee = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)
    tuition_fee = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)

    tax_scheme = models.CharField(max_length=20, choices=TAX_SCHEME_CHOICES, default='EXEMPT')
    tax_mode = models.CharField(max_length=12, choices=TAX_MODE_CHOICES, default='EXCLUSIVE')
    custom_tax_label = models.CharField(max_length=40, blank=True, default='')
    custom_tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    seller_tin_snapshot = models.CharField(max_length=50, blank=True, default='')

    expected_payment_date = models.DateField(null=True, blank=True)
    is_paid = models.BooleanField(default=False)
    mail_sent = models.BooleanField(default=False)
    last_reminder_sent_at = models.DateTimeField(null=True, blank=True)
    reminder_count = models.PositiveIntegerField(default=0)
    reminder_cycle_count = models.PositiveSmallIntegerField(default=0)

    objects = InvoiceManager()

    @staticmethod
    def _normalize_client_name(name):
        return re.sub(r'\s+', ' ', str(name or '').strip()).lower()

    @classmethod
    def find_open_invoice_for_student(cls, student, exclude_pk=None):
        """
        Returns the first unpaid/open Invoice belonging to this Student OR any
        other Student record sharing the same normalized person/institution name.
        Returns None once all prior invoices for that name are Paid in Full.
        """
        if not student:
            return None

        target_name_norm = cls._normalize_client_name(getattr(student, 'full_name', ''))
        candidates = (
            cls.objects.filter(is_paid=False)
            .select_related('student')
            .prefetch_related('items', 'payments')
            .order_by('-date_created', '-id')
        )
        # Scope open-invoice checks strictly to the same Business Vault & Branch
        if getattr(student, 'workspace_id', None):
            candidates = candidates.filter(workspace_id=student.workspace_id)
        if getattr(student, 'branch_id', None):
            candidates = candidates.filter(branch_id=student.branch_id)
        if exclude_pk:
            candidates = candidates.exclude(pk=exclude_pk)

        for inv in candidates:
            if inv.is_paid_in_full:
                continue
            if inv.student_id and student.pk and inv.student_id == student.pk:
                return inv
            if target_name_norm and inv.student:
                if cls._normalize_client_name(inv.student.full_name) == target_name_norm:
                    return inv
        return None

    @classmethod
    def build_duplicate_open_invoice_message(cls, open_invoice, client_name=None):
        target_name = (
            (client_name or '').strip()
            or (open_invoice.student.full_name if open_invoice and open_invoice.student else 'this person or business')
        )
        curr = (open_invoice.currency or 'GHS') if open_invoice else 'GHS'
        bal = max(Decimal('0.00'), open_invoice.balance_due) if open_invoice else Decimal('0.00')
        inv_no = open_invoice.invoice_number if open_invoice else 'N/A'
        return (
            f"Cannot create a second invoice for {target_name}: issuing another open invoice under the same "
            f"person or institution can cause catastrophic anomalies (split balances, payment tracking confusion, "
            f"and receipt errors). Invoice #{inv_no} still has an unpaid balance of {curr} {bal:,.2f}. "
            f"Please encourage the client to complete payment on Invoice #{inv_no} first so you can issue "
            f"another invoice for {target_name}."
        )

    def clean(self):
        super().clean()
        if not self.student_id:
            return

        check_duplicate = not self.pk
        if self.pk:
            db_student_id = (
                Invoice.objects.filter(pk=self.pk)
                .values_list('student_id', flat=True)
                .first()
            )
            if db_student_id != self.student_id:
                check_duplicate = True

        if check_duplicate:
            open_inv = self.find_open_invoice_for_student(self.student, exclude_pk=self.pk)
            if open_inv:
                raise ValidationError({
                    'student': self.build_duplicate_open_invoice_message(open_inv, self.student.full_name)
                })

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        db_inv = None

        if self.pk:
            db_inv = (
                Invoice.objects.prefetch_related('items', 'payments')
                .filter(pk=self.pk)
                .first()
            )
            if db_inv and db_inv.is_paid_in_full:
                if not (update_fields and set(update_fields).issubset(self.MUTABLE_AFTER_PAID_FIELDS)):
                    for field in self._meta.fields:
                        if field.primary_key or field.name in self.MUTABLE_AFTER_PAID_FIELDS:
                            continue
                        if field.name == 'is_paid':
                            if db_inv.is_paid and not self.is_paid:
                                raise ValidationError(
                                    f"Invoice #{db_inv.invoice_number} is Paid in Full and read-only."
                                )
                            continue
                        if getattr(self, field.attname) != getattr(db_inv, field.attname):
                            raise ValidationError(
                                f"Invoice #{db_inv.invoice_number} is Paid in Full and read-only."
                            )

        # Hard model-level guard against creating a second open invoice for the same person/business
        is_metadata_only = bool(update_fields and set(update_fields).issubset(self.MUTABLE_AFTER_PAID_FIELDS | {'is_paid'}))
        if not is_metadata_only and self.student_id:
            should_check_open = (not self.pk) or (db_inv is not None and db_inv.student_id != self.student_id)
            if should_check_open:
                open_inv = self.find_open_invoice_for_student(self.student, exclude_pk=self.pk)
                if open_inv:
                    raise ValidationError(
                        self.build_duplicate_open_invoice_message(open_inv, self.student.full_name)
                    )

        if not self.branch_id and self.student_id and getattr(self.student, 'branch_id', None):
            self.branch_id = self.student.branch_id

        if not self.workspace_id:
            if self.branch_id and getattr(self.branch, 'workspace_id', None):
                self.workspace_id = self.branch.workspace_id
            elif self.student_id and getattr(self.student, 'workspace_id', None):
                self.workspace_id = self.student.workspace_id
            elif self.user_id:
                prof = PortalUserProfile.objects.filter(user_id=self.user_id).only('workspace_id').first()
                if prof and prof.workspace_id:
                    self.workspace_id = prof.workspace_id

        if not self.invoice_number:
            config = (
                self.workspace
                if self.workspace_id
                else SystemConfiguration.objects.order_by('id').first()
            )
            inst_name = config.institution_name.strip() if config and config.institution_name else "Invoice"
            # Extract up to 3 initials from the business name (e.g., "Linx Machinery" -> "LM")
            prefix = "".join(word[0].upper() for word in inst_name.replace('-', ' ').split() if word)[:3]
            if not prefix:
                prefix = "INV"
            branch_tag = f"-{self.branch.code}" if (self.branch_id and getattr(self.branch, 'code', None)) else ""

            while True:
                random_suffix = random.randint(100000, 999999)
                new_number = f"{prefix}{branch_tag}-{random_suffix}"
                if not Invoice.objects.filter(invoice_number=new_number).exists():
                    self.invoice_number = new_number
                    break
        
        if not (self.seller_tin_snapshot or '').strip() and self.workspace_id:
            ws_tin = (getattr(self.workspace, 'tax_id_number', '') or '').strip()
            if ws_tin:
                self.seller_tin_snapshot = ws_tin

        if not self.expected_payment_date:
            self.expected_payment_date = self.due_date
        
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        db_inv = (
            Invoice.objects.select_related('workspace')
            .prefetch_related('items', 'payments')
            .filter(pk=self.pk)
            .first()
        )
        if db_inv and db_inv.is_paid_in_full:
            raise ValidationError(
                f"Invoice #{db_inv.invoice_number} is Paid in Full and read-only."
            )
        if db_inv and db_inv.date_created:
            AccountingPeriodLock.assert_date_unlocked(
                timezone.localdate(db_inv.date_created),
                action_label=f"delete Invoice #{db_inv.invoice_number}",
                workspace=db_inv.workspace,
            )
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.invoice_number} - {self.student.full_name if self.student else 'No Student'}"

    @property
    def raw_items_subtotal(self):
        app_fee = self.application_fee or Decimal('0.00')
        tui_fee = self.tuition_fee or Decimal('0.00')
        item_total = sum((item.total for item in self.items.all()), Decimal('0.00'))
        return (app_fee + tui_fee + item_total).quantize(Decimal('0.01'))

    @property
    def tax_breakdown(self):
        """
        Computes exact banker-rounded statutory taxes under Ghana's 2026 VAT Act 1151
        (2.5% NHIL + 2.5% GETFund + 15% VAT = 20% combined on the same taxable base),
        Custom Flat Tax, or Tax-Exempt (0%).
        """
        from decimal import ROUND_HALF_UP

        raw_sub = self.raw_items_subtotal
        scheme = (self.tax_scheme or 'EXEMPT').strip().upper()
        mode = (self.tax_mode or 'EXCLUSIVE').strip().upper()
        tin = (self.seller_tin_snapshot or (getattr(self.workspace, 'tax_id_number', '') if self.workspace_id else '') or '').strip()

        if scheme == 'GH_VAT_2026' and raw_sub > Decimal('0.00'):
            if mode == 'INCLUSIVE':
                taxable_base = (raw_sub / Decimal('1.20')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                nhil = (taxable_base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                getfund = (taxable_base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                vat = max(Decimal('0.00'), raw_sub - taxable_base - nhil - getfund).quantize(Decimal('0.01'))
                tax_total = nhil + getfund + vat
                grand_total = raw_sub
            else:
                taxable_base = raw_sub
                nhil = (taxable_base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                getfund = (taxable_base * Decimal('0.025')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                vat = (taxable_base * Decimal('0.15')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                tax_total = nhil + getfund + vat
                grand_total = taxable_base + tax_total

            return {
                'has_tax': True,
                'scheme': 'GH_VAT_2026',
                'mode': mode,
                'seller_tin': tin,
                'subtotal_excl_tax': taxable_base,
                'nhil_amount': nhil,
                'getfund_amount': getfund,
                'vat_amount': vat,
                'custom_label': '',
                'custom_rate': Decimal('0.00'),
                'custom_amount': Decimal('0.00'),
                'tax_total': tax_total,
                'grand_total': grand_total,
            }

        if scheme == 'CUSTOM' and raw_sub > Decimal('0.00'):
            rate_pct = max(Decimal('0.00'), min(Decimal('50.00'), Decimal(self.custom_tax_rate or 0)))
            rate_dec = rate_pct / Decimal('100')
            lbl = (self.custom_tax_label or 'Tax / Levy').strip()[:40] or 'Tax / Levy'
            if rate_dec > Decimal('0.00'):
                if mode == 'INCLUSIVE':
                    taxable_base = (raw_sub / (Decimal('1.00') + rate_dec)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    custom_amt = max(Decimal('0.00'), raw_sub - taxable_base).quantize(Decimal('0.01'))
                    grand_total = raw_sub
                else:
                    taxable_base = raw_sub
                    custom_amt = (taxable_base * rate_dec).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    grand_total = taxable_base + custom_amt

                return {
                    'has_tax': True,
                    'scheme': 'CUSTOM',
                    'mode': mode,
                    'seller_tin': tin,
                    'subtotal_excl_tax': taxable_base,
                    'nhil_amount': Decimal('0.00'),
                    'getfund_amount': Decimal('0.00'),
                    'vat_amount': Decimal('0.00'),
                    'custom_label': lbl,
                    'custom_rate': rate_pct,
                    'custom_amount': custom_amt,
                    'tax_total': custom_amt,
                    'grand_total': grand_total,
                }

        return {
            'has_tax': False,
            'scheme': 'EXEMPT',
            'mode': mode,
            'seller_tin': tin,
            'subtotal_excl_tax': raw_sub,
            'nhil_amount': Decimal('0.00'),
            'getfund_amount': Decimal('0.00'),
            'vat_amount': Decimal('0.00'),
            'custom_label': '',
            'custom_rate': Decimal('0.00'),
            'custom_amount': Decimal('0.00'),
            'tax_total': Decimal('0.00'),
            'grand_total': raw_sub,
        }

    @property
    def subtotal_excl_tax(self):
        return self.tax_breakdown['subtotal_excl_tax']

    @property
    def tax_total(self):
        return self.tax_breakdown['tax_total']

    @property
    def grand_total(self):
        return self.tax_breakdown['grand_total']

    @property
    def total_paid(self):
        payments = self.payments.all()
        return sum((p.amount for p in payments if p.amount is not None), Decimal('0.00'))

    @property
    def balance_due(self):
        return self.grand_total - self.total_paid

    @property
    def is_paid_in_full(self):
        return bool(self.is_paid or (self.grand_total > Decimal('0.00') and self.balance_due <= Decimal('0.00')))


class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")
    inventory_item = models.ForeignKey(
        'InventoryItem',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invoice_items",
        help_text="Optional catalog product for automatic stock deduction and gross profit tracking"
    )
    description = models.CharField(max_length=255)
    quantity = models.PositiveIntegerField(default=1)
    rate = models.DecimalField(max_digits=10, decimal_places=2)
    unit_cost_snapshot = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Buying cost per unit locked at the moment of invoicing for accurate gross profit reporting"
    )
    is_recurring = models.BooleanField(default=False)

    objects = InvoiceItemManager()

    def save(self, *args, **kwargs):
        if self.invoice_id:
            db_inv = (
                Invoice.objects.prefetch_related('items', 'payments')
                .filter(pk=self.invoice_id)
                .first()
            )
            if db_inv and db_inv.is_paid_in_full:
                raise ValidationError(
                    f"Invoice #{db_inv.invoice_number} is Paid in Full and read-only."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.invoice_id:
            db_inv = (
                Invoice.objects.prefetch_related('items', 'payments')
                .filter(pk=self.invoice_id)
                .first()
            )
            if db_inv and db_inv.is_paid_in_full:
                raise ValidationError(
                    f"Invoice #{db_inv.invoice_number} is Paid in Full and read-only."
                )
        return super().delete(*args, **kwargs)

    @property
    def total(self):
        return self.quantity * self.rate


class Payment(models.Model):
    METHOD_CHOICES = [
        ('momo', 'Mobile Money'),
        ('card', 'Card'),
        ('bank', 'Bank Transfer'),
        ('cash', 'Cash'),
    ]

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    receipt_number = models.CharField(max_length=50, unique=True, editable=False, null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    date = models.DateField()
    method = models.CharField(max_length=20, choices=METHOD_CHOICES)
    reference = models.CharField(max_length=100, blank=True, null=True)
    payment_log = models.TextField(blank=True, null=True, editable=False)

    objects = PaymentManager()

    @classmethod
    def generate_receipt_number(cls, workspace=None):
        config = workspace or SystemConfiguration.objects.order_by('id').first()
        inst_name = config.institution_name.strip() if config and config.institution_name else "Receipt"
        prefix = "".join(word[0].upper() for word in inst_name.replace('-', ' ').split() if word)[:3]
        if not prefix:
            prefix = "REC"

        letters = "ABCDEFGHJKLMNPQRSTUVWXYZ"
        digits = "23456789"
        pool = letters + digits

        while True:
            chars = (
                random.sample(letters, 2)
                + random.sample(digits, 2)
                + [random.choice(pool)]
            )
            random.shuffle(chars)
            candidate = f"{prefix}-R{''.join(chars)}"
            if not cls.objects.filter(receipt_number=candidate).exists():
                return candidate

    def save(self, *args, **kwargs):
        inv_workspace = self.invoice.workspace if (self.invoice_id and getattr(self.invoice, 'workspace_id', None)) else None
        if self.date:
            AccountingPeriodLock.assert_date_unlocked(
                self.date,
                action_label="post a payment inside a closed accounting period",
                workspace=inv_workspace,
            )
        if self.invoice_id:
            db_inv = (
                Invoice.objects.prefetch_related('items', 'payments')
                .filter(pk=self.invoice_id)
                .first()
            )
            if db_inv and db_inv.is_paid_in_full:
                raise ValidationError(
                    f"Invoice #{db_inv.invoice_number} is already Paid in Full and read-only."
                )

        custom_label = (getattr(self, '_custom_method_label', '') or '').strip()
        if custom_label:
            # Keep masked instrument clean without nested parentheses or control chars
            method_display = custom_label.replace('(', '').replace(')', '').replace('\r', ' ').replace('\n', ' ').strip()[:120]
        else:
            method_display = self.get_method_display() or self.method

        curr = self.invoice.currency if self.invoice else "GHS"
        log_dt = getattr(self, '_custom_log_dt', None) or timezone.now()
        if timezone.is_naive(log_dt):
            log_dt = timezone.make_aware(log_dt, timezone.get_current_timezone())
        time_str = timezone.localtime(log_dt).strftime("%I:%M:%S %p")
        new_log_entry = f"{self.date} {time_str}: {curr} {self.amount} ({method_display})"

        if not self.pk:
            # Automatic unique reference generation
            if not self.reference:
                while True:
                    ref_suffix = random.randint(100000, 999999)
                    new_ref = f"REF-{ref_suffix}"
                    if not Payment.objects.filter(reference=new_ref).exists():
                        self.reference = new_ref
                        break

            existing_payment = Payment.objects.filter(invoice=self.invoice).first()
            if existing_payment:
                new_amount = existing_payment.amount + self.amount
                new_reference = f"Multiple: {self.reference}"
                current_log = existing_payment.payment_log or ""
                new_log = f"{current_log}\n{new_log_entry}".strip()

                Payment.objects.filter(pk=existing_payment.pk).update(
                    amount=new_amount,
                    date=self.date,
                    method=self.method,
                    reference=new_reference,
                    payment_log=new_log
                )

                inv = existing_payment.invoice
                if inv.balance_due <= 0:
                    Invoice.objects.filter(pk=inv.pk).update(is_paid=True)

                self.pk = existing_payment.pk
                self.receipt_number = existing_payment.receipt_number
                return

        if not self.payment_log:
            self.payment_log = new_log_entry

        if not self.receipt_number:
            self.receipt_number = self.generate_receipt_number(workspace=inv_workspace)

        super().save(*args, **kwargs)

        inv = self.invoice
        if inv.balance_due <= 0:
            Invoice.objects.filter(pk=inv.pk).update(is_paid=True)

    def delete(self, *args, **kwargs):
        if self.invoice_id:
            db_inv = (
                Invoice.objects.prefetch_related('items', 'payments')
                .filter(pk=self.invoice_id)
                .first()
            )
            if db_inv and db_inv.is_paid_in_full:
                raise ValidationError(
                    f"Invoice #{db_inv.invoice_number} is Paid in Full and read-only."
                )
        return super().delete(*args, **kwargs)

    def __str__(self):
        receipt_id = self.receipt_number if self.receipt_number else "New Payment"
        curr = self.invoice.currency if self.invoice else "GHS"
        return f"{receipt_id} - {curr} {self.amount}"
class EmailLog(models.Model):
    TYPE_CHOICES = [
        ('MANUAL', 'Manual Email'),
        ('INVOICE', 'Invoice PDF'),
        ('RECEIPT', 'Receipt PDF'),
        ('REMINDER', 'Payment Reminder'),
    ]

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="email_logs")
    subject = models.CharField(max_length=255)
    message = models.TextField()
    email_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='MANUAL')
    attachment_name = models.CharField(max_length=255, blank=True, null=True) 
    date_sent = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=50, default="Sent")

    def __str__(self):
        name = self.student.full_name if self.student else 'Unknown'
        return f"{name} - {self.subject} ({self.date_sent.date()})"


class WhatsAppLog(models.Model):
    TYPE_CHOICES = [
        ('INVOICE', 'Invoice PDF'),
        ('PARTIAL', 'Installment Update'),
        ('RECEIPT', 'Official Receipt PDF'),
        ('REMINDER', 'Payment Reminder'),
    ]
    STATUS_CHOICES = [
        ('QUEUED', 'Queued'),
        ('SENT', 'Sent'),
        ('DELIVERED', 'Delivered'),
        ('READ', 'Read'),
        ('FAILED', 'Failed'),
    ]
    SENDER_MODE_CHOICES = [
        ('MANAGED', 'NanaBill Managed'),
        ('CUSTOM', 'Custom Business API'),
    ]

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="whatsapp_logs")
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="whatsapp_logs")
    payment = models.ForeignKey(Payment, on_delete=models.SET_NULL, null=True, blank=True, related_name="whatsapp_logs")
    phone_number = models.CharField(max_length=30)
    message_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='INVOICE')
    template_name = models.CharField(max_length=120, blank=True, null=True)
    sender_mode = models.CharField(max_length=16, choices=SENDER_MODE_CHOICES, default='MANAGED')
    provider_message_id = models.CharField(max_length=180, blank=True, null=True, db_index=True)
    attachment_name = models.CharField(max_length=255, blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='QUEUED')
    error_message = models.TextField(blank=True, null=True)
    credit_deducted = models.BooleanField(default=False)
    sent_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(blank=True, null=True)
    read_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-sent_at']

    def __str__(self):
        name = self.student.full_name if self.student else 'Unknown'
        return f"{name} ({self.phone_number}) - {self.message_type} [{self.status}]"


class PaystackTransaction(models.Model):
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('SUCCESS', 'Success'),
        ('FAILED', 'Failed'),
    ]

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="paystack_transactions")
    reference = models.CharField(max_length=120, unique=True)
    invoice_currency = models.CharField(max_length=10, default="GHS")
    invoice_credit_amount = models.DecimalField(max_digits=12, decimal_places=2)
    ghs_charge_amount = models.DecimalField(max_digits=12, decimal_places=2)
    convenience_fee_ghs = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    paystack_fee_ghs = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    platform_fee_ghs = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    net_settlement_ghs = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    subaccount_code = models.CharField(max_length=100, blank=True, null=True)
    exchange_rate_used = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal('1.0000'))
    channel = models.CharField(max_length=50, blank=True, null=True)
    payment_instrument = models.CharField(max_length=120, blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')
    processed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.reference} - {self.invoice.invoice_number} ({self.status})"


class AccountingPeriodLock(models.Model):
    """
    Owner-controlled Month-End / Period Close lock scoped strictly per Business Vault.
    Prevents backdating, editing, reversing, or altering reconciliation on any
    transaction dated on or before lock_through_date inside that vault.
    """
    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="period_locks",
        help_text="Business Vault whose accounting books are locked"
    )
    lock_through_date = models.DateField(db_index=True)
    reason = models.CharField(max_length=255, default="Month-End Close")
    is_active = models.BooleanField(default=True, db_index=True)
    locked_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="period_locks_created",
    )
    locked_at = models.DateTimeField(auto_now_add=True)
    unlocked_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="period_locks_released",
    )
    unlocked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-locked_at']
        verbose_name = "Accounting Period Lock"
        verbose_name_plural = "Accounting Period Locks"

    @classmethod
    def get_active_lock_date(cls, workspace=None):
        try:
            qs = cls.objects.filter(is_active=True)
            if workspace is not None:
                ws_id = workspace.pk if hasattr(workspace, 'pk') else workspace
                qs = qs.filter(workspace_id=ws_id)
            else:
                return None
            return (
                qs.order_by('-lock_through_date', '-id')
                .values_list('lock_through_date', flat=True)
                .first()
            )
        except Exception:
            return None

    @classmethod
    def assert_date_unlocked(cls, target_date, action_label="post or modify records", workspace=None):
        if not target_date or workspace is None:
            return
        if isinstance(target_date, str):
            from datetime import datetime as _dt
            try:
                target_date = _dt.strptime(target_date.strip()[:10], '%Y-%m-%d').date()
            except ValueError:
                return
        active_lock = cls.get_active_lock_date(workspace=workspace)
        if active_lock and target_date <= active_lock:
            raise ValidationError(
                f"Accounting books are closed and locked through {active_lock.strftime('%d %b %Y')}. "
                f"Cannot {action_label} for {target_date.strftime('%d %b %Y')}."
            )

    def __str__(self):
        state = "LOCKED" if self.is_active else "RELEASED"
        biz = f"{self.workspace.institution_name} — " if self.workspace_id else ""
        return f"{biz}Closed through {self.lock_through_date} [{state}]"


class LedgerExpenseQuerySet(models.QuerySet):
    def delete(self):
        raise ValidationError(
            "Posted ledger expenses are immutable and cannot be deleted. Issue a formal Reversal entry instead."
        )


class LedgerExpenseManager(models.Manager.from_queryset(LedgerExpenseQuerySet)):
    pass


class LedgerExpense(models.Model):
    """
    Immutable operating expense, Director's Loan / Owner Equity movement (2300),
    and formal contra reversal postings mapped to the Chart of Accounts.
    """
    CURRENCY_CHOICES = Invoice.CURRENCY_CHOICES
    METHOD_CHOICES = Payment.METHOD_CHOICES
    FLOW_DIRECTION_CHOICES = [
        ('OUTFLOW', 'Cash Outflow (Expense / Owner Drawing)'),
        ('INFLOW', 'Cash Inflow (Director Loan / Capital Injection)'),
    ]
    ACCOUNT_CHOICES = [
        ('2210', '2210 - PAYE Tax Payable (GRA Remittance)'),
        ('2220', '2220 - SSNIT & Tier 2 Pension Payable'),
        ('2300', "2300 - Director's Loan & Owner Equity"),
        ('5200', '5200 - General Operating Expenses'),
        ('5210', '5210 - Salaries, Wages & Allowances'),
        ('5220', '5220 - Rent & Office Space'),
        ('5230', '5230 - Utilities, Internet & Airtime'),
        ('5240', '5240 - Supplies, Equipment & Inventory'),
        ('5250', '5250 - Marketing & Advertising'),
        ('5260', '5260 - Transport, Fuel & Logistics'),
        ('5270', '5270 - Professional Services & Legal'),
        ('5280', '5280 - Taxes, Levies & Compliance'),
        ('5290', '5290 - Software & Subscriptions'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='ledger_expenses',
        help_text="Business Vault that owns this operating expense"
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ledger_expenses',
        help_text="Assigned Branch Account for Corporate per-branch cashbooks"
    )
    reference = models.CharField(max_length=40, unique=True, editable=False)
    date = models.DateField(db_index=True)
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default='GHS', db_index=True)
    account_code = models.CharField(max_length=10, choices=ACCOUNT_CHOICES, default='5200', db_index=True)
    vendor_name = models.CharField(max_length=160)
    description = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default='momo')
    external_reference = models.CharField(max_length=120, blank=True, default='')
    receipt_file = models.FileField(upload_to='expense_receipts/', blank=True, null=True)
    flow_direction = models.CharField(
        max_length=10,
        choices=FLOW_DIRECTION_CHOICES,
        default='OUTFLOW',
        help_text="OUTFLOW reduces Cashbook; INFLOW increases Cashbook (used for Director's Loan / Owner Capital injections under 2300)"
    )
    is_reversal = models.BooleanField(default=False)
    reversed_expense = models.ForeignKey(
        'self',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='reversals',
    )
    reversal_reason = models.CharField(max_length=255, blank=True, default='')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='ledger_expenses')
    created_at = models.DateTimeField(auto_now_add=True)

    objects = LedgerExpenseManager()

    class Meta:
        ordering = ['-date', '-id']
        verbose_name = "Ledger Expense"
        verbose_name_plural = "Ledger Expenses"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError(
                f"Expense {self.reference} is immutable once posted. Issue a formal Reversal entry instead."
            )
        if self.amount is None or Decimal(self.amount) <= Decimal('0.00'):
            raise ValidationError("Expense amount must be greater than zero.")

        if not self.workspace_id:
            if self.branch_id and getattr(self.branch, 'workspace_id', None):
                self.workspace_id = self.branch.workspace_id
            elif self.created_by_id:
                prof = PortalUserProfile.objects.filter(user_id=self.created_by_id).only('workspace_id').first()
                if prof and prof.workspace_id:
                    self.workspace_id = prof.workspace_id

        AccountingPeriodLock.assert_date_unlocked(
            self.date,
            action_label="post an expense",
            workspace=self.workspace if self.workspace_id else None,
        )

        if not self.reference:
            prefix = "REV" if self.is_reversal else "EXP"
            while True:
                candidate = f"{prefix}-{random.randint(100000, 999999)}"
                if not LedgerExpense.objects.filter(reference=candidate).exists():
                    self.reference = candidate
                    break

        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            f"Expense {self.reference} cannot be deleted. Issue a formal Reversal entry to preserve the audit trail."
        )

    def __str__(self):
        tag = "REVERSAL" if self.is_reversal else self.account_code
        return f"{self.reference} [{tag}] {self.currency} {self.amount} - {self.vendor_name}"


class LedgerReconciliation(models.Model):
    """
    Tracks Bank & Mobile Money statement reconciliation status per ledger posting.
    """
    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='ledger_reconciliations',
    )
    entry_key = models.CharField(max_length=100, unique=True)
    currency = models.CharField(max_length=10, default='GHS', db_index=True)
    entry_date = models.DateField(null=True, blank=True)
    reconciled = models.BooleanField(default=True, db_index=True)
    reconciled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    reconciled_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-reconciled_at']
        verbose_name = "Ledger Reconciliation"
        verbose_name_plural = "Ledger Reconciliations"

    def __str__(self):
        return f"{self.entry_key} ({'Reconciled' if self.reconciled else 'Pending'})"


class InventoryItem(models.Model):
    """
    Master product / SKU catalog isolated strictly per Business Vault.
    Supports optional buying cost_price (hidden from standard invoicing staff)
    so Owners & Accountants see true gross profit and exact missing-stock losses.
    """
    CURRENCY_CHOICES = Invoice.CURRENCY_CHOICES

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        related_name='inventory_items',
        help_text="Business Vault that owns this product"
    )
    sku = models.CharField(
        max_length=40,
        blank=True,
        help_text="Unique product code / barcode / SKU inside this Business Vault"
    )
    name = models.CharField(max_length=200)
    category = models.CharField(max_length=100, blank=True, default='General')
    unit = models.CharField(max_length=30, default='pcs', help_text="e.g. pcs, boxes, cartons, kg, packs")
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default='GHS')
    cost_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Wholesale / buying cost per unit (visible strictly to Owner & Accountant)"
    )
    selling_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Default selling price auto-filled onto invoices"
    )
    low_stock_threshold = models.PositiveIntegerField(
        default=5,
        help_text="Trigger a low-stock alert when branch quantity drops to or below this level"
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='inventory_items_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']
        verbose_name = "Inventory Product"
        verbose_name_plural = "Inventory Products"
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'sku'], name='uniq_inventory_sku_per_workspace'),
        ]

    def save(self, *args, **kwargs):
        clean_sku = re.sub(r'[^A-Za-z0-9_-]+', '', (self.sku or '')).upper()[:36]
        if not clean_sku:
            prefix = re.sub(r'[^A-Za-z0-9]+', '', (self.name or 'SKU'))[:4].upper() or 'SKU'
            while True:
                candidate = f"{prefix}-{random.randint(10000, 99999)}"
                if not InventoryItem.objects.filter(workspace_id=self.workspace_id, sku=candidate).exists():
                    clean_sku = candidate
                    break
        self.sku = clean_sku
        if self.cost_price is None or Decimal(self.cost_price) < Decimal('0.00'):
            self.cost_price = Decimal('0.00')
        if self.selling_price is None or Decimal(self.selling_price) < Decimal('0.00'):
            self.selling_price = Decimal('0.00')
        super().save(*args, **kwargs)

    @property
    def unit_profit(self):
        return Decimal(self.selling_price or 0) - Decimal(self.cost_price or 0)

    def __str__(self):
        return f"[{self.sku}] {self.name} ({self.currency} {self.selling_price:,.2f})"


class BranchStock(models.Model):
    """
    Live on-hand stock quantity per (Business Vault, Branch, InventoryItem).
    branch=None represents the Main Warehouse / Single-Desk stock (Individual tier or Head Office).
    Never edited directly by staff — mutated exclusively inside row-locked StockMovement transactions.
    """
    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        related_name='branch_stocks',
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='branch_stocks',
        help_text="Leave blank for Main Warehouse / Individual single-desk stock"
    )
    item = models.ForeignKey(
        InventoryItem,
        on_delete=models.CASCADE,
        related_name='branch_stocks',
    )
    quantity_on_hand = models.IntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['item__name', 'branch__name']
        verbose_name = "Branch Stock Level"
        verbose_name_plural = "Branch Stock Levels"
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'branch', 'item'],
                condition=models.Q(branch__isnull=False),
                name='uniq_branch_stock_per_branch_item',
            ),
            models.UniqueConstraint(
                fields=['workspace', 'item'],
                condition=models.Q(branch__isnull=True),
                name='uniq_main_stock_per_workspace_item',
            ),
        ]

    @property
    def is_low_stock(self):
        return self.quantity_on_hand <= int(self.item.low_stock_threshold or 0)

    @property
    def stock_cost_value(self):
        return Decimal(max(0, self.quantity_on_hand)) * Decimal(self.item.cost_price or 0)

    @property
    def stock_retail_value(self):
        return Decimal(max(0, self.quantity_on_hand)) * Decimal(self.item.selling_price or 0)

    def __str__(self):
        loc = self.branch.code if self.branch_id else "MAIN"
        return f"{self.item.sku} @ {loc}: {self.quantity_on_hand} {self.item.unit}"


class StockMovementQuerySet(models.QuerySet):
    def delete(self):
        raise ValidationError(
            "Stock movement audit records are permanently immutable and cannot be deleted."
        )


class StockMovementManager(models.Manager.from_queryset(StockMovementQuerySet)):
    pass


class StockMovement(models.Model):
    """
    Strictly Immutable Anti-Theft Stock Movement Audit Log.
    Every restock, invoiced sale, unpaid invoice reversal, branch transfer,
    damaged write-off, or missing-stock audit variance is permanently recorded
    with before/after balances and exact cost impact. Cannot be edited or deleted.
    """
    MOVEMENT_TYPE_CHOICES = [
        ('RESTOCK', 'Stock In / Restock'),
        ('SALE', 'Invoiced Sale (Auto-Deduct)'),
        ('SALE_REVERSAL', 'Invoice Edit / Deletion Restock'),
        ('TRANSFER_OUT', 'Branch Transfer Out'),
        ('TRANSFER_IN', 'Branch Transfer In'),
        ('AUDIT_SURPLUS', 'Stock-Take Audit Surplus (+)'),
        ('AUDIT_SHORTAGE', 'Stock-Take Missing / Loss (-)'),
        ('DAMAGED', 'Damaged / Expired Write-Off (-)'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        related_name='stock_movements',
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='stock_movements',
    )
    item = models.ForeignKey(
        InventoryItem,
        on_delete=models.PROTECT,
        related_name='movements',
    )
    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='stock_movements',
    )
    reference = models.CharField(max_length=40, unique=True, editable=False)
    movement_type = models.CharField(max_length=24, choices=MOVEMENT_TYPE_CHOICES, db_index=True)
    quantity_delta = models.IntegerField(help_text="Positive for stock added, negative for stock deducted/lost")
    balance_before = models.IntegerField(default=0)
    balance_after = models.IntegerField(default=0)
    unit_cost = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_cost_impact = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    reason = models.CharField(max_length=255, blank=True, default='')
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='stock_movements_logged',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    objects = StockMovementManager()

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = "Stock Movement (Audit Log)"
        verbose_name_plural = "Stock Movements (Audit Log)"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError(
                f"Stock movement {self.reference} is permanently immutable and cannot be modified."
            )
        if not self.reference:
            while True:
                candidate = f"STK-{random.randint(100000, 999999)}"
                if not StockMovement.objects.filter(reference=candidate).exists():
                    self.reference = candidate
                    break
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            f"Stock movement {self.reference} is permanently immutable and cannot be deleted."
        )

    def __str__(self):
        sign = "+" if self.quantity_delta > 0 else ""
        return f"{self.reference} | {self.item.sku} ({sign}{self.quantity_delta}) -> {self.balance_after}"


class Ledger(Invoice):
    class Meta:
        proxy = True
        verbose_name = "General Ledger"
        verbose_name_plural = "General Ledger"

class FinancialReport(Invoice):
    class Meta:
        proxy = True
        verbose_name = "Financial Intelligence"
        verbose_name_plural = "Financial Intelligence"

class Receipt(Payment):
    class Meta:
        proxy = True
        verbose_name = "Consolidated Receipt"
        verbose_name_plural = "Consolidated Receipts"

class ActivityLog(models.Model):
    CATEGORY_CHOICES = [
        ('CREATE', 'Creation'),
        ('UPDATE', 'Update'),
        ('DELETE', 'Deletion'),
        ('AUTH', 'Authentication'),
        ('FINANCE', 'Financial Action'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='activity_logs',
        help_text="Business Vault this audit log entry belongs to"
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='UPDATE')
    action = models.CharField(max_length=255)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    browser = models.CharField(max_length=255, null=True, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-timestamp']

    def save(self, *args, **kwargs):
        # Auto-attach workspace from the acting user's Business Vault whenever omitted
        if not self.workspace_id and self.user_id:
            prof = PortalUserProfile.objects.filter(user_id=self.user_id).only('workspace_id').first()
            if prof and prof.workspace_id:
                self.workspace_id = prof.workspace_id
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username}: {self.action} at {self.timestamp}"


class PortalInquiry(models.Model):
    STATUS_CHOICES = [
        ('NEW', 'New Lead'),
        ('TRIAL_ACTIVE', '30-Day Trial Active'),
        ('CONTACTED', 'Contacted'),
        ('CONVERTED', 'Converted'),
        ('ARCHIVED', 'Archived'),
    ]

    full_name = models.CharField(max_length=100)
    business_name = models.CharField(max_length=120)
    whatsapp_phone = models.CharField(max_length=24, db_index=True)
    email = models.EmailField(blank=True, default='')
    custom_domain = models.CharField(max_length=150, blank=True, default='')
    industry = models.CharField(max_length=80, default='Other Business')
    plan_choice = models.CharField(max_length=100, default='Individual License — 6 Logins (₵2,000/yr)')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='NEW', db_index=True)
    notes = models.TextField(blank=True, null=True)
    ip_hash = models.CharField(max_length=64, blank=True, default='', editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Portal Inquiry"
        verbose_name_plural = "Portal Inquiries"

    def __str__(self):
        return f"{self.business_name} ({self.full_name}) [{self.status}]"


class AskAiThread(models.Model):
    """
    Strictly isolated per-user, per-workspace, per-page, per-currency AskNanaBill AI thread.
    - Enforces zero cross-user bleed: even Workspace Owners cannot read employee threads.
    - Enforces zero cross-currency bleed: GHS, USD, EUR, and GBP threads stay strictly separate.
    - Enforces zero cross-page bleed: each portal screen keeps its own tailored chat workspace.
    - Memory is strictly scoped to messages inside this single thread.
    """
    PAGE_CONTEXT_CHOICES = [
        ('reports', 'Reports'),
        ('dashboard', 'Dashboard'),
        ('create_invoice', 'Create Invoice'),
        ('clients', 'Clients'),
        ('mailing', 'Mailing'),
        ('payments', 'Payments'),
        ('receipts', 'Receipts'),
        ('ledgers', 'Ledgers'),
        ('payroll', 'Payroll & Salaries'),
        ('inventory', 'Inventory & Stock'),
        ('team', 'Team & Licenses'),
        ('settings', 'Settings'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        related_name='ai_threads',
        help_text="Business Vault that owns this private chat thread"
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='ai_threads',
        help_text="Strict owner of this private AI conversation"
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_threads',
        help_text="Active Corporate Branch when this thread was started (null = All Branches / Head Office)"
    )
    page_context = models.CharField(
        max_length=24,
        choices=PAGE_CONTEXT_CHOICES,
        default='reports',
        db_index=True,
        help_text="Portal screen where this conversation lives (strictly isolated per page)"
    )
    currency = models.CharField(
        max_length=3,
        choices=Invoice.CURRENCY_CHOICES,
        default='GHS',
        db_index=True,
    )
    fiscal_year = models.PositiveSmallIntegerField(default=2026, db_index=True)
    title = models.CharField(max_length=120, default="New Conversation")
    is_pinned = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ['-is_pinned', '-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'user', 'page_context', 'currency', '-is_pinned', '-updated_at']),
        ]
        verbose_name = "AI Chat Thread"
        verbose_name_plural = "AI Chat Threads"

    def __str__(self):
        return f"{self.user.username} [{self.get_page_context_display()} • {self.currency} FY{self.fiscal_year}] — {self.title}"


class AskAiMessage(models.Model):
    """
    Individual user or AskNanaBill AI turn stored strictly inside a single AskAiThread.
    """
    ROLE_CHOICES = [
        ('user', 'User'),
        ('model', 'AskNanaBill AI'),
    ]

    thread = models.ForeignKey(
        AskAiThread,
        on_delete=models.CASCADE,
        related_name='messages',
    )
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    content = models.TextField()
    attachment_name = models.CharField(max_length=180, blank=True, default='')
    attachment_kind = models.CharField(max_length=20, blank=True, default='')
    attachment_size_kb = models.PositiveIntegerField(default=0)
    engine_mode = models.CharField(max_length=32, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name = "AI Chat Message"
        verbose_name_plural = "AI Chat Messages"

    def __str__(self):
        return f"[{self.role}] Thread #{self.thread_id} @ {self.created_at:%Y-%m-%d %H:%M}"


class AiChatUserMonitor(User):
    """
    Platform-Creator / Superuser-Only Django Admin proxy.
    Appears as 'AI Chat' in Django Admin listing every user with clickable thread inspection
    for troubleshooting and compliance auditing. Strictly invisible to non-superusers.
    """
    class Meta:
        proxy = True
        verbose_name = "AI Chat"
        verbose_name_plural = "AI Chat"


class PortalSubscriptionPayment(models.Model):
    """
    Records verified NanaBill license activations & renewals (both Annual Licenses
    and self-renewing 30-Day Mobile Money / Card Passes) strictly separated from
    client invoice ledgers.
    """
    PASS_CHOICES = [
        ('INDIVIDUAL_30D', 'Individual 30-Day Mobile Money Pass (GH₵ 200 / 30 days)'),
        ('CORPORATE_30D', 'Corporate 30-Day Mobile Money Pass (GH₵ 300 / 30 days)'),
        ('INDIVIDUAL_ANNUAL', 'Individual Annual License (GH₵ 2,000 / year)'),
        ('CORPORATE_ANNUAL', 'Corporate Annual License (GH₵ 3,000 / year)'),
    ]
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('SUCCESS', 'Success'),
        ('FAILED', 'Failed'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        related_name='subscription_payments',
    )
    initiated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='subscription_payments',
    )
    reference = models.CharField(max_length=120, unique=True)
    plan_code = models.CharField(max_length=24, choices=PASS_CHOICES, default='INDIVIDUAL_30D')
    amount_ghs = models.DecimalField(max_digits=10, decimal_places=2)
    days_granted = models.PositiveIntegerField(default=30)
    channel = models.CharField(max_length=50, blank=True, default='')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='PENDING')
    processed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Portal Subscription / MoMo Pass"
        verbose_name_plural = "Portal Subscriptions & MoMo Passes"

    def __str__(self):
        return f"{self.reference} — {self.get_plan_code_display()} [{self.status}]"


class Employee(models.Model):
    """
    Staff & Contractor Payroll Profile strictly isolated per Business Vault & Branch.
    Payout destination is verified against Paystack's Account Resolution API and locked
    to an immutable Paystack recipient_code (RCP_...) for mobile_money or ghipss transfers.
    """
    TAX_PROFILE_CHOICES = [
        ('STATUTORY', 'Full Statutory Staff (Ghana 2026 PAYE + SSNIT 5.5% / 13%)'),
        ('NON_RESIDENT', 'Non-Resident Staff (25% Flat PAYE • 20% Bonus/Overtime)'),
        ('CASUAL_5PCT', 'Casual / Daily Worker (5% Final Withholding • No SSNIT)'),
        ('NET_ONLY', 'Direct Net Payout (Exempt / Consultant — 0% Tax & SSNIT)'),
    ]
    PAYOUT_CHANNEL_CHOICES = [
        ('mobile_money', 'Mobile Money (MTN / Telecel / AT — GH₵ 1 fee)'),
        ('ghipss', 'Ghanaian Bank Account (GHIPSS — GH₵ 8 fee)'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        related_name='employees',
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='employees',
    )
    portal_profile = models.OneToOneField(
        'PortalUserProfile',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payroll_employee',
        help_text="Linked Team & Licenses member profile (required for all new payroll enrollments)",
    )
    employee_code = models.CharField(max_length=32, blank=True)
    full_name = models.CharField(max_length=180)
    job_title = models.CharField(max_length=120, blank=True, default='')
    department = models.CharField(max_length=100, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    phone = models.CharField(max_length=24, blank=True, default='')
    ghana_card_or_tin = models.CharField(
        max_length=40,
        blank=True,
        default='',
        help_text="Employee Ghana Card PIN / GRA TIN for monthly PAYE filings",
    )
    ssnit_number = models.CharField(
        max_length=40,
        blank=True,
        default='',
        help_text="Employee SSNIT / Nia Social Security Number",
    )

    tax_profile = models.CharField(
        max_length=20,
        choices=TAX_PROFILE_CHOICES,
        default='STATUTORY',
        db_index=True,
    )
    is_junior_staff = models.BooleanField(
        default=False,
        help_text="Qualifying junior staff (annual employment income <= GH₵ 18,000) receive 5%/10% overtime rates",
    )

    # Monthly Compensation Components (GHS)
    basic_salary = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    transport_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    housing_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_allowance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    # Voluntary Tier 3 Provident Fund (Tax-exempt up to 16.5% combined of basic salary)
    tier3_employee_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))
    tier3_employer_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'))

    # GRA Statutory Personal Tax Reliefs (Annual amounts prorated monthly)
    relief_marriage = models.BooleanField(default=False, help_text="GH₵ 1,200/yr (GH₵ 100/mo)")
    relief_old_age = models.BooleanField(default=False, help_text="Age 60+: GH₵ 1,500/yr (GH₵ 125/mo)")
    relief_education = models.BooleanField(default=False, help_text="Training/Education: GH₵ 2,000/yr")
    relief_disability = models.BooleanField(default=False, help_text="25% of assessable employment income")
    relief_child_count = models.PositiveSmallIntegerField(default=0, help_text="0–3 children (GH₵ 600/child/yr)")
    relief_aged_dependents = models.PositiveSmallIntegerField(default=0, help_text="0–2 aged dependents (GH₵ 1,000/relative/yr)")
    monthly_mortgage_interest = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    default_other_deduction = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Recurring monthly salary advance / staff loan recovery",
    )

    # Verified Paystack Transfer Destination
    payout_channel = models.CharField(max_length=20, choices=PAYOUT_CHANNEL_CHOICES, default='mobile_money')
    bank_code = models.CharField(max_length=40, blank=True, default='')
    bank_name = models.CharField(max_length=120, blank=True, default='')
    account_number = models.CharField(max_length=32, blank=True, default='')
    account_name = models.CharField(max_length=180, blank=True, default='')
    paystack_recipient_code = models.CharField(max_length=80, blank=True, default='', db_index=True)

    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['full_name', 'id']
        verbose_name = "Payroll Employee"
        verbose_name_plural = "Payroll Employees"
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'employee_code'], name='uniq_employee_code_per_workspace'),
        ]

    def save(self, *args, **kwargs):
        if self.portal_profile_id:
            prof = (
                PortalUserProfile.objects.filter(pk=self.portal_profile_id)
                .only('id', 'workspace_id', 'branch_id', 'is_platform_architect')
                .first()
            )
            if not prof:
                raise ValidationError("Selected Team & Licenses member does not exist.")
            if prof.is_platform_architect:
                raise ValidationError("Platform Architect accounts cannot be enrolled in client payroll.")
            if self.workspace_id and prof.workspace_id != self.workspace_id:
                raise ValidationError("Selected Team & Licenses member belongs to a different Business Vault.")
            if not self.workspace_id and prof.workspace_id:
                self.workspace_id = prof.workspace_id
            if not self.branch_id and prof.branch_id:
                self.branch_id = prof.branch_id

        clean_code = re.sub(r'[^A-Za-z0-9_-]+', '', (self.employee_code or '')).upper()[:28]
        if not clean_code:
            while True:
                cand = f"EMP-{random.randint(10000, 99999)}"
                if not Employee.objects.filter(workspace_id=self.workspace_id, employee_code=cand).exists():
                    clean_code = cand
                    break
        self.employee_code = clean_code
        self.relief_child_count = max(0, min(3, int(self.relief_child_count or 0)))
        self.relief_aged_dependents = max(0, min(2, int(self.relief_aged_dependents or 0)))
        super().save(*args, **kwargs)

    @property
    def masked_account_number(self):
        digits = re.sub(r'\D+', '', str(self.account_number or ''))
        if len(digits) >= 4:
            return f"•••• {digits[-4:]}"
        return "Not linked"

    @property
    def total_allowances(self):
        return (
            Decimal(self.transport_allowance or 0)
            + Decimal(self.housing_allowance or 0)
            + Decimal(self.other_allowance or 0)
        ).quantize(Decimal('0.01'))

    def __str__(self):
        return f"[{self.employee_code}] {self.full_name}"


class PayrollRunQuerySet(models.QuerySet):
    def delete(self):
        for run in self:
            if run.status != 'DRAFT':
                raise ValidationError(
                    f"Payroll Run {run.run_code} has already been authorized/disbursed and is permanently immutable."
                )
        return super().delete()


class PayrollRunManager(models.Manager.from_queryset(PayrollRunQuerySet)):
    pass


class PayrollRun(models.Model):
    """
    Monthly Payroll Batch strictly scoped to a Business Vault & optional Branch.
    Immutable once disbursement begins so GRA PAYE, SSNIT, and employee payslip
    audit trails can never be silently altered.
    """
    STATUS_CHOICES = [
        ('DRAFT', 'Draft (Awaiting Owner Authorization)'),
        ('SCHEDULED', 'Scheduled (Owner 2FA Pre-Authorized)'),
        ('PROCESSING', 'Disbursing via Paystack'),
        ('COMPLETED', 'Completed (All Salaries Paid)'),
        ('PARTIAL', 'Partially Paid (Review Failed Lines)'),
        ('FAILED', 'Failed (No Transfers Succeeded)'),
    ]

    workspace = models.ForeignKey(
        SystemConfiguration,
        on_delete=models.CASCADE,
        related_name='payroll_runs',
    )
    branch = models.ForeignKey(
        'Branch',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payroll_runs',
    )
    run_code = models.CharField(max_length=40, unique=True, editable=False)
    pay_year = models.PositiveSmallIntegerField(db_index=True)
    pay_month = models.PositiveSmallIntegerField(db_index=True)
    pay_date = models.DateField()
    currency = models.CharField(max_length=3, default='GHS')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='DRAFT', db_index=True)

    # Aggregated Statutory Totals (GHS)
    total_gross_pay = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_employee_ssnit = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_employer_ssnit = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_tier1_ssnit = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_tier2_trustee = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_tier3_provident = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_paye_tax = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_other_deductions = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_net_pay = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    total_transfer_fees = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_employer_cost = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))

    # Statutory Remittance Compliance Tracking (GRA due 15th • SSNIT due 14th)
    paye_remitted = models.BooleanField(default=False)
    paye_remitted_at = models.DateTimeField(null=True, blank=True)
    paye_remittance_ref = models.CharField(max_length=120, blank=True, default='')
    ssnit_remitted = models.BooleanField(default=False)
    ssnit_remitted_at = models.DateTimeField(null=True, blank=True)
    ssnit_remittance_ref = models.CharField(max_length=120, blank=True, default='')

    scheduled_for = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Future timestamp when this Owner-2FA-sealed payroll batch auto-disburses via Paystack",
    )
    authorization_seal = models.CharField(
        max_length=64,
        blank=True,
        default='',
        editable=False,
        help_text="HMAC-SHA256 tamper-evident seal over every line's recipient and exact pesewa payout",
    )
    notes = models.CharField(max_length=255, blank=True, default='')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='payroll_runs_created')
    authorized_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='payroll_runs_authorized')
    authorized_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = PayrollRunManager()

    class Meta:
        ordering = ['-pay_year', '-pay_month', '-id']
        verbose_name = "Payroll Run"
        verbose_name_plural = "Payroll Runs"

    def save(self, *args, **kwargs):
        if not self.run_code:
            ym = f"{int(self.pay_year):04d}{int(self.pay_month):02d}"
            while True:
                cand = f"PAY-{ym}-{random.randint(100000, 999999)}"
                if not PayrollRun.objects.filter(run_code=cand).exists():
                    self.run_code = cand
                    break
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.status != 'DRAFT':
            raise ValidationError(
                f"Payroll Run {self.run_code} is locked ({self.status}) and cannot be deleted."
            )
        return super().delete(*args, **kwargs)

    @property
    def period_label(self):
        import calendar as _cal
        m = max(1, min(12, int(self.pay_month or 1)))
        return f"{_cal.month_name[m]} {self.pay_year}"

    def __str__(self):
        return f"{self.run_code} ({self.period_label}) — {self.status}"


class PayrollPayoutLineQuerySet(models.QuerySet):
    def delete(self):
        for line in self:
            if line.transfer_status in ('PROCESSING', 'SUCCESS', 'OTP_REQUIRED'):
                raise ValidationError(
                    f"Payroll payout line {line.transfer_reference or line.pk} is immutable once submitted to Paystack."
                )
        return super().delete()


class PayrollPayoutLineManager(models.Manager.from_queryset(PayrollPayoutLineQuerySet)):
    pass


class PayrollPayoutLine(models.Model):
    """
    Per-employee immutable payroll snapshot & Paystack Transfer state machine.
    Every calculation field is frozen at payroll creation/disbursement so historical
    payslips and statutory returns never drift when an employee's salary changes later.
    """
    TRANSFER_STATUS_CHOICES = [
        ('PENDING', 'Draft / Pending'),
        ('PROCESSING', 'Submitted to Paystack'),
        ('OTP_REQUIRED', 'Awaiting Paystack OTP Approval'),
        ('SUCCESS', 'Paid (Verified)'),
        ('FAILED', 'Failed (Can Retry)'),
        ('REVERSED', 'Reversed by Paystack'),
    ]

    payroll_run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name='lines')
    employee = models.ForeignKey(Employee, on_delete=models.SET_NULL, null=True, blank=True, related_name='payout_lines')
    workspace = models.ForeignKey(SystemConfiguration, on_delete=models.CASCADE, related_name='payroll_lines')
    branch = models.ForeignKey('Branch', on_delete=models.SET_NULL, null=True, blank=True, related_name='payroll_lines')

    # Frozen Employee & Destination Snapshots
    employee_name_snapshot = models.CharField(max_length=180)
    employee_code_snapshot = models.CharField(max_length=32, blank=True, default='')
    job_title_snapshot = models.CharField(max_length=120, blank=True, default='')
    email_snapshot = models.EmailField(blank=True, default='')
    phone_snapshot = models.CharField(max_length=24, blank=True, default='')
    tin_snapshot = models.CharField(max_length=40, blank=True, default='')
    ssnit_number_snapshot = models.CharField(max_length=40, blank=True, default='')
    tax_profile_snapshot = models.CharField(max_length=20, default='STATUTORY')
    payout_channel_snapshot = models.CharField(max_length=20, default='mobile_money')
    bank_name_snapshot = models.CharField(max_length=120, blank=True, default='')
    account_number_masked = models.CharField(max_length=32, blank=True, default='')
    recipient_code_snapshot = models.CharField(max_length=80, blank=True, default='')

    # Frozen Ghana 2026 Statutory Figures (GHS)
    basic_salary = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    allowances_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    bonus_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    gross_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    employee_ssnit = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    employer_ssnit = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    tier1_ssnit = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    tier2_trustee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    tier3_employee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    tier3_employer = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    personal_reliefs_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    chargeable_income = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    paye_tax = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    bonus_tax = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    overtime_tax = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_tax_withheld = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    other_deductions = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    net_pay = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    transfer_fee_ghs = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('1.00'))

    calculation_breakdown_json = models.TextField(blank=True, default='{}')

    # Paystack Transfer Idempotency & Webhook Reconciliation
    transfer_reference = models.CharField(max_length=50, unique=True, null=True, blank=True, db_index=True)
    paystack_transfer_code = models.CharField(max_length=80, blank=True, default='', db_index=True)
    transfer_status = models.CharField(max_length=16, choices=TRANSFER_STATUS_CHOICES, default='PENDING', db_index=True)
    approval_seal = models.CharField(
        max_length=64,
        blank=True,
        default='',
        editable=False,
        help_text="Per-line HMAC-SHA256 verified by the Paystack Transfer Approval URL before funds leave",
    )
    approval_verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Single-use timestamp set when Paystack Transfer Approval URL approves this transfer",
    )
    retry_count = models.PositiveSmallIntegerField(default=0)
    failure_reason = models.CharField(max_length=255, blank=True, default='')

    ledger_expense = models.ForeignKey(
        LedgerExpense,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payroll_payout_lines',
    )
    payslip_emailed_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = PayrollPayoutLineManager()

    class Meta:
        ordering = ['employee_name_snapshot', 'id']
        verbose_name = "Payroll Payout Line"
        verbose_name_plural = "Payroll Payout Lines"

    def delete(self, *args, **kwargs):
        if self.transfer_status in ('PROCESSING', 'SUCCESS', 'OTP_REQUIRED'):
            raise ValidationError("Cannot delete a salary payout line already submitted to Paystack.")
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.employee_name_snapshot} — GHS {self.net_pay:,.2f} [{self.transfer_status}]"


@receiver(user_logged_in)
def log_user_login(sender, request, user, **kwargs):
    ActivityLog.objects.create(
        user=user, 
        category='AUTH',
        action="Logged into the dashboard",
        ip_address=request.META.get('REMOTE_ADDR'),
        browser=request.META.get('HTTP_USER_AGENT')
    )

@receiver(post_save, sender=Invoice)
def log_invoice_save(sender, instance, created, **kwargs):
    if instance.user:
        ActivityLog.objects.create(
            workspace_id=instance.workspace_id,
            user=instance.user,
            category='CREATE' if created else 'UPDATE',
            action=f"{'Created' if created else 'Updated'} Invoice {instance.invoice_number}"
        )

@receiver(post_delete, sender=Invoice)
def log_invoice_delete(sender, instance, **kwargs):
    origin = kwargs.get('origin')
    if origin is not None:
        origin_model = getattr(origin, 'model', type(origin))
        if isinstance(origin_model, type) and issubclass(origin_model, (User, SystemConfiguration)):
            return

    log_user = User.objects.filter(pk=instance.user_id).first() if instance.user_id else None
    if log_user is None:
        log_user = User.objects.filter(is_superuser=True).first()
    if log_user:
        ws_id = (
            instance.workspace_id
            if (
                instance.workspace_id
                and SystemConfiguration.objects.filter(pk=instance.workspace_id).exists()
            )
            else None
        )
        ActivityLog.objects.create(
            workspace_id=ws_id,
            user=log_user,
            category='DELETE',
            action=f"Deleted Invoice {instance.invoice_number}"
        )

@receiver(post_save, sender=Payment)
def log_payment_save(sender, instance, created, **kwargs):
    if created and instance.invoice and instance.invoice.user:
        ActivityLog.objects.create(
            workspace_id=instance.invoice.workspace_id,
            user=instance.invoice.user,
            category='FINANCE',
            action=f"Recorded Payment {instance.receipt_number} for {instance.invoice.invoice_number}"
        )

@receiver(post_save, sender=Student)
def log_student_save(sender, instance, created, **kwargs):
    action_text = f"{'Registered' if created else 'Updated'} User: {instance.full_name}"
    owner_prof = (
        PortalUserProfile.objects.filter(workspace_id=instance.workspace_id, role='OWNER')
        .select_related('user')
        .first()
        if instance.workspace_id
        else None
    )
    actor = (owner_prof.user if owner_prof else None) or User.objects.filter(is_superuser=True).first()
    if actor:
        ActivityLog.objects.create(
            workspace_id=instance.workspace_id,
            user=actor,
            category='CREATE' if created else 'UPDATE',
            action=action_text
        )

@receiver(post_delete, sender=Student)
def log_student_delete(sender, instance, **kwargs):
    """Logs when a user record is removed from the system."""
    owner_prof = (
        PortalUserProfile.objects.filter(workspace_id=instance.workspace_id, role='OWNER')
        .select_related('user')
        .first()
        if instance.workspace_id
        else None
    )
    actor = (owner_prof.user if owner_prof else None) or User.objects.filter(is_superuser=True).first()
    if actor:
        ActivityLog.objects.create(
            workspace_id=instance.workspace_id,
            user=actor,
            category='DELETE',
            action=f"Deleted User: {instance.full_name} ({instance.index_number})"
        )


class QuickDocument(models.Model):
    """
    Isolated GH₵ 20 Fast Invoice & Receipt Generator record.
    Never touches tenant vaults, Invoice, Payment, or Student tables.
    """
    DOC_TYPE_CHOICES = [
        ('INVOICE', 'Official Invoice (A4)'),
        ('RECEIPT', 'Official Payment Receipt (A5)'),
    ]
    STATUS_CHOICES = [
        ('DRAFT', 'Draft / Previewed'),
        ('PENDING', 'Awaiting Paystack Payment'),
        ('PAID', 'Paid & Unlocked'),
        ('FAILED', 'Payment Failed'),
    ]

    reference = models.CharField(max_length=80, unique=True, db_index=True)
    doc_type = models.CharField(max_length=10, choices=DOC_TYPE_CHOICES, default='INVOICE')
    doc_number = models.CharField(max_length=40)
    currency = models.CharField(max_length=3, default='GHS')
    payload_json = models.TextField(default='{}')

    # RAM-sanitized PNG binaries (stripped of EXIF/metadata, never exposed in /media/)
    logo_png = models.BinaryField(null=True, blank=True)
    signature_png = models.BinaryField(null=True, blank=True)

    # Platform Paystack GH₵ 20 checkout state
    amount_ghs = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('20.00'))
    paystack_reference = models.CharField(max_length=120, unique=True, null=True, blank=True, db_index=True)
    payer_email = models.EmailField(blank=True, default='')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='DRAFT', db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    # Single-purchase download guard (2 downloads within 30 minutes)
    download_count = models.PositiveSmallIntegerField(default=0)
    max_downloads = models.PositiveSmallIntegerField(default=2)
    expires_at = models.DateTimeField(null=True, blank=True)

    ip_hash = models.CharField(max_length=64, blank=True, default='', editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Quick Document (GH₵ 20 Generator)"
        verbose_name_plural = "Quick Documents (GH₵ 20 Generator)"

    @property
    def downloads_remaining(self):
        return max(0, int(self.max_downloads or 2) - int(self.download_count or 0))

    @property
    def is_download_active(self):
        if self.status != 'PAID':
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return self.downloads_remaining > 0

    def __str__(self):
        return f"{self.reference} [{self.doc_type} • {self.status}]"


@receiver(post_save, sender=User)
def revoke_sessions_on_user_deactivation(sender, instance, **kwargs):
    """
    Immediately terminates all live Django sessions whenever a licensed user
    is deactivated/revoked from either the Portal UI or Django Admin.
    """
    if not instance.is_active:
        try:
            from .licensing import revoke_user_sessions
            revoke_user_sessions(instance.pk)
        except Exception:
            pass
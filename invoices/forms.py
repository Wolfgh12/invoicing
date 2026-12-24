import random
import re
from django import forms
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db.models.functions import Lower
from .models import Branch, InventoryItem, Invoice, InvoiceItem, PortalUserProfile, Student, SystemConfiguration

class StudentForm(forms.ModelForm):
    class Meta:
        model = Student
        fields = ['full_name', 'index_number', 'program', 'location', 'email', 'phone', 'whatsapp_opt_in', 'profile_image']
        widgets = {
            'full_name': forms.TextInput(attrs={'class': 'form-control', 'required': 'required', 'placeholder': 'Enter Full Name or Business Name'}),
            'index_number': forms.TextInput(attrs={
                'class': 'form-control',
                'readonly': 'readonly',
                'placeholder': 'Auto-generated Client Code'
            }),
            'program': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Software Developer, Trader, Consultant (Optional)'}),
            'location': forms.TextInput(attrs={'class': 'form-control', 'required': 'required', 'placeholder': 'e.g. East Legon, Accra'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'required': 'required', 'placeholder': 'email@example.com'}),
            'phone': forms.TextInput(attrs={'class': 'form-control', 'required': 'required', 'placeholder': 'e.g. +233... (Phone / WhatsApp)'}),
            'whatsapp_opt_in': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'profile_image': forms.FileInput(attrs={'class': 'form-control'}),
        }

    @staticmethod
    def get_client_code_prefix(workspace=None):
        config = workspace or SystemConfiguration.objects.order_by('id').first()
        inst_name = (config.institution_name.strip() if config and config.institution_name else "User")
        words = [w for w in re.split(r'[\s\-_]+', inst_name) if w]
        if len(words) >= 2:
            return "".join(w[0].upper() for w in words[:3])
        if len(words) == 1:
            word = re.sub(r'[^A-Za-z0-9]', '', words[0]).upper()
            # Split CamelCase (e.g., "NanaBill" -> "NB") or take first 3 letters
            caps = [c for c in words[0] if c.isupper()]
            return "".join(caps[:3]) if len(caps) >= 2 else (word[:3] or "USR")
        return "USR"

    @classmethod
    def generate_client_code(cls, workspace=None):
        prefix = cls.get_client_code_prefix(workspace=workspace)
        while True:
            code = f"{prefix}-{random.randint(10000, 99999)}"
            if not Student.objects.filter(index_number=code).exists():
                return code

    @classmethod
    def generate_bulk_client_codes(cls, count, workspace=None):
        """
        Generates `count` unique auto-filled User ID / Reference Codes in memory
        using the exact business prefix (zero per-row DB queries for 1,000s of rows).
        """
        if count <= 0:
            return []
        prefix = cls.get_client_code_prefix(workspace=workspace)
        existing = set(Student.objects.values_list('index_number', flat=True))
        codes = []
        upper_bound = 99999 if (len(existing) + count) < 60000 else 999999
        lower_bound = 10000 if upper_bound == 99999 else 100000
        while len(codes) < count:
            candidate = f"{prefix}-{random.randint(lower_bound, upper_bound)}"
            if candidate not in existing:
                existing.add(candidate)
                codes.append(candidate)
        return codes

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        self.fields['full_name'].required = True
        self.fields['location'].required = True
        self.fields['email'].required = True
        self.fields['phone'].required = True
        self.fields['program'].required = False
        self.fields['whatsapp_opt_in'].required = False
        self.fields['profile_image'].required = False
        self.fields['index_number'].required = False
        if not self.instance.pk and not self.initial.get('index_number'):
            self.initial['index_number'] = self.generate_client_code(workspace=workspace)

    def clean_index_number(self):
        if self.instance and self.instance.pk:
            return self.instance.index_number
        code = (self.cleaned_data.get('index_number') or '').strip()
        if not code or Student.objects.filter(index_number=code).exists():
            code = self.generate_client_code(workspace=self.workspace)
        return code

class InvoiceForm(forms.ModelForm):
    class Meta:
        model = Invoice
        # UPDATED: Added bank details, fee fields, and Ghana 2026 statutory tax fields
        fields = [
            'student', 'invoice_number', 'due_date', 'currency', 'invoice_type', 
            'payment_instructions', 'account_name', 'account_number', 'bank_name', 
            'branch_name', 'application_fee', 'tuition_fee',
            'tax_scheme', 'tax_mode', 'custom_tax_label', 'custom_tax_rate',
            'is_paid'
        ]
        widgets = {
            'due_date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'student': forms.Select(attrs={'class': 'form-select'}),
            'invoice_number': forms.TextInput(attrs={
                'class': 'form-control', 
                'readonly': 'readonly', 
                'placeholder': 'Auto-generated on user selection'
            }),
            'currency': forms.Select(attrs={'class': 'form-select'}),
            'is_paid': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'payment_instructions': forms.Textarea(attrs={
                'class': 'form-control', 
                'placeholder': 'Enter bank details or payment instructions here...',
                'rows': 3
            }),
            'invoice_type': forms.HiddenInput(),
            'account_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Account Name'}),
            'account_number': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Account Number'}),
            'bank_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Bank Name'}),
            'branch_name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Branch'}),
            'application_fee': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'placeholder': '0.00'}),
            'tuition_fee': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'placeholder': '0.00'}),
            'tax_scheme': forms.Select(attrs={'class': 'form-select', 'id': 'id_tax_scheme'}),
            'tax_mode': forms.Select(attrs={'class': 'form-select', 'id': 'id_tax_mode'}),
            'custom_tax_label': forms.TextInput(attrs={'class': 'form-control', 'id': 'id_custom_tax_label', 'placeholder': 'e.g. CST / Tourism Levy', 'maxlength': '40'}),
            'custom_tax_rate': forms.NumberInput(attrs={'class': 'form-control', 'id': 'id_custom_tax_rate', 'step': '0.01', 'min': '0', 'max': '50', 'placeholder': '0.00'}),
        }

    def clean(self):
        """
        Final Validation: Enforces strict Business Vault & Branch isolation on the
        selected client and ensures optional priority fees override line-item totals.
        """
        cleaned_data = super().clean()
        selected_student = cleaned_data.get('student')
        if self.workspace is not None and selected_student is not None:
            if selected_student.workspace_id != self.workspace.id:
                self.add_error(
                    'student',
                    "Selected client does not belong to your Business Vault."
                )
        if self.active_branch is not None and selected_student is not None:
            if selected_student.branch_id != self.active_branch.id:
                self.add_error(
                    'student',
                    f"Selected client does not belong to {self.active_branch.name} ({self.active_branch.code})."
                )

        app_fee = cleaned_data.get('application_fee')
        tui_fee = cleaned_data.get('tuition_fee')

        # Logic: If any optional fee is present, the line items should 
        # effectively contribute 0 to the grand total in the database.
        if (app_fee and app_fee > 0) or (tui_fee and tui_fee > 0):
            # We communicate this state to the view using a custom attribute
            self.has_priority_fees = True
        else:
            self.has_priority_fees = False
            
        return cleaned_data

    def clean_custom_tax_rate(self):
        from decimal import Decimal
        rate = self.cleaned_data.get('custom_tax_rate')
        if rate is None:
            return Decimal('0.00')
        if rate < Decimal('0.00') or rate > Decimal('50.00'):
            raise ValidationError("Custom tax rate must be between 0.00% and 50.00%.")
        return rate

    def __init__(self, *args, workspace=None, branch=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        self.active_branch = branch
        self.fields['tax_scheme'].required = False
        self.fields['tax_mode'].required = False
        self.fields['custom_tax_label'].required = False
        self.fields['custom_tax_rate'].required = False

        if not self.instance.pk and workspace is not None:
            self.initial.setdefault('tax_scheme', getattr(workspace, 'default_tax_scheme', 'EXEMPT') or 'EXEMPT')
            self.initial.setdefault('tax_mode', getattr(workspace, 'default_tax_mode', 'EXCLUSIVE') or 'EXCLUSIVE')
            self.initial.setdefault('custom_tax_label', getattr(workspace, 'custom_tax_label', '') or '')
            self.initial.setdefault('custom_tax_rate', getattr(workspace, 'custom_tax_rate', 0) or 0)

        # Keep the client picker strictly alphabetical (A-Z) and isolated to this Business Vault + Branch
        qs = Student.objects.filter(workspace=workspace) if workspace is not None else Student.objects.none()
        if branch is not None:
            qs = qs.filter(branch=branch)
        self.fields['student'].queryset = qs.order_by(Lower('full_name'), 'id')

class InvoiceItemForm(forms.ModelForm):
    class Meta:
        model = InvoiceItem
        fields = ['inventory_item', 'description', 'quantity', 'rate']
        widgets = {
            'inventory_item': forms.Select(attrs={'class': 'form-select form-select-sm inventory-item-select'}),
            'description': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Item description'}),
            'quantity': forms.NumberInput(attrs={'class': 'form-control', 'min': '1'}),
            'rate': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        }

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        self.fields['rate'].required = False
        self.fields['inventory_item'].required = False
        self.fields['inventory_item'].empty_label = "Custom / Service Item (No Stock Deduct)"
        if workspace is not None and getattr(workspace, 'enable_inventory', False):
            self.fields['inventory_item'].queryset = InventoryItem.objects.filter(
                workspace=workspace,
                is_active=True,
            ).order_by(Lower('name'), 'id')
        else:
            self.fields['inventory_item'].queryset = InventoryItem.objects.none()

    def clean_inventory_item(self):
        inv_item = self.cleaned_data.get('inventory_item')
        if inv_item is not None and self.workspace is not None:
            if inv_item.workspace_id != self.workspace.id:
                raise ValidationError("Selected product does not belong to your Business Vault.")
        return inv_item

# FormSet for handling multiple line items per invoice
InvoiceItemFormSet = forms.inlineformset_factory(
    Invoice, 
    InvoiceItem, 
    form=InvoiceItemForm, 
    extra=1, 
    can_delete=True
)


class TeamMemberCreateForm(forms.Form):
    """
    Issues a new licensed Desk Staff login inside the portal UI with strict input
    sanitization, verified active email + WhatsApp number, Django password validation,
    and zero privilege escalation. (Non-Desk Payroll-Only creation is handled separately
    in team_create_member_view.)
    """
    username = forms.CharField(
        max_length=40,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. ama.accounts',
            'autocomplete': 'off',
            'required': 'required',
        }),
    )
    first_name = forms.CharField(
        max_length=60,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'First name',
            'required': 'required',
        }),
    )
    last_name = forms.CharField(
        max_length=60,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Last name',
        }),
    )
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={
            'class': 'form-control',
            'id': 'id_create_email',
            'placeholder': 'active.email@example.com',
            'required': 'required',
        }),
    )
    phone = forms.CharField(
        max_length=24,
        required=True,
        label="WhatsApp Number",
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'id': 'id_create_phone',
            'type': 'tel',
            'inputmode': 'tel',
            'placeholder': 'e.g. 0241234567 or +233241234567',
            'required': 'required',
        }),
    )
    role = forms.ChoiceField(
        choices=PortalUserProfile.ROLE_CHOICES,
        initial='STAFF',
        widget=forms.Select(attrs={
            'class': 'form-select',
            'id': 'id_create_role',
        }),
    )
    branch = forms.ModelChoiceField(
        queryset=Branch.objects.none(),
        required=False,
        empty_label="All Branches / Main Desk",
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    can_access_reports = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(attrs={
            'class': 'form-check-input',
            'id': 'id_create_can_reports',
        }),
    )
    can_access_ledger = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(attrs={
            'class': 'form-check-input',
            'id': 'id_create_can_ledger',
        }),
    )
    can_access_settings = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(attrs={
            'class': 'form-check-input',
            'id': 'id_create_can_settings',
        }),
    )
    password1 = forms.CharField(
        label="Temporary Password",
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Minimum 8 strong characters',
            'autocomplete': 'new-password',
            'required': 'required',
        }),
    )
    password2 = forms.CharField(
        label="Confirm Password",
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Repeat password',
            'autocomplete': 'new-password',
            'required': 'required',
        }),
    )
    confirm_contact_active = forms.BooleanField(
        required=True,
        widget=forms.CheckboxInput(attrs={
            'class': 'form-check-input',
            'id': 'id_create_confirm_contact',
            'required': 'required',
        }),
        error_messages={
            'required': "Confirm that the WhatsApp number is active on WhatsApp and the email address is valid and in use."
        },
    )

    def __init__(self, *args, workspace=None, is_corporate=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        self.is_corporate = bool(is_corporate)
        if self.is_corporate and self.workspace is not None:
            self.fields['branch'].queryset = Branch.objects.filter(
                workspace=self.workspace,
                is_active=True,
            ).order_by('-is_head_office', 'name')
            self.fields['role'].choices = [
                ('STAFF', 'Invoicing Staff'),
                ('BRANCH_MANAGER', 'Branch Manager'),
                ('ACCOUNTANT', 'Accountant (Finance & Audit)'),
                ('OWNER', 'Workspace Owner (Client Admin)'),
            ]
        else:
            self.fields['branch'].queryset = Branch.objects.none()
            self.fields['role'].choices = [
                ('STAFF', 'Invoicing Staff'),
                ('ACCOUNTANT', 'Accountant (Finance & Audit)'),
                ('OWNER', 'Workspace Owner (Client Admin)'),
            ]

    def clean_username(self):
        raw = (self.cleaned_data.get('username') or '').strip()
        if not re.match(r'^[A-Za-z0-9._-]{3,40}$', raw):
            raise ValidationError("Username must be 3–40 characters using only letters, numbers, dots, underscores, or hyphens.")
        if User.objects.filter(username__iexact=raw).exists():
            raise ValidationError("That username is already taken. Please choose another.")
        return raw

    def clean_email(self):
        raw = (self.cleaned_data.get('email') or '').strip().lower()
        if not raw:
            raise ValidationError("Enter an active email address — login access will be sent there.")
        return raw

    def clean_phone(self):
        from .whatsapp_service import normalize_whatsapp_phone

        raw = (self.cleaned_data.get('phone') or '').strip()
        digits = normalize_whatsapp_phone(raw)
        if not digits or not re.match(r'^[0-9]{10,15}$', str(digits)):
            raise ValidationError(
                "Enter a valid WhatsApp phone number (e.g. 0241234567 or +233241234567) that is active on WhatsApp."
            )
        return f"+{digits}"

    def clean(self):
        cleaned = super().clean()
        pw1 = cleaned.get('password1') or ''
        pw2 = cleaned.get('password2') or ''
        if pw1 and pw2 and pw1 != pw2:
            self.add_error('password2', "Passwords do not match.")
        elif pw1:
            candidate_user = User(
                username=cleaned.get('username') or '',
                first_name=cleaned.get('first_name') or '',
                last_name=cleaned.get('last_name') or '',
                email=cleaned.get('email') or '',
            )
            try:
                validate_password(pw1, user=candidate_user)
            except ValidationError as exc:
                self.add_error('password1', exc)

        role = cleaned.get('role')
        branch = cleaned.get('branch')
        if self.is_corporate and self.workspace is not None:
            has_branches = Branch.objects.filter(workspace=self.workspace, is_active=True).exists()
            if role in ('STAFF', 'BRANCH_MANAGER') and has_branches and not branch:
                self.add_error('branch', "Assign this staff member to a specific Branch Account so branch billings stay isolated.")
            if branch and branch.workspace_id != self.workspace.id:
                self.add_error('branch', "Selected Branch Account does not belong to your Business Vault.")
        else:
            cleaned['branch'] = None
        return cleaned


class TeamMemberPasswordResetForm(forms.Form):
    new_password1 = forms.CharField(
        label="New Password",
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Enter strong new password',
            'autocomplete': 'new-password',
            'required': 'required',
        }),
    )
    new_password2 = forms.CharField(
        label="Confirm New Password",
        widget=forms.PasswordInput(attrs={
            'class': 'form-control',
            'placeholder': 'Repeat new password',
            'autocomplete': 'new-password',
            'required': 'required',
        }),
    )

    def clean(self):
        cleaned = super().clean()
        pw1 = cleaned.get('new_password1') or ''
        pw2 = cleaned.get('new_password2') or ''
        if pw1 != pw2:
            self.add_error('new_password2', "Passwords do not match.")
        elif pw1:
            try:
                validate_password(pw1)
            except ValidationError as exc:
                self.add_error('new_password1', exc)
        return cleaned


class ForcePasswordChangeForm(forms.Form):
    """
    Zero-Bootstrap password change form enforced on first login (or after an
    Owner password reset). Verifies the current temporary password, rejects
    reusing it, and enforces Django's full password validators against the user.
    """
    current_password = forms.CharField(
        label="Current (Temporary) Password",
        widget=forms.PasswordInput(attrs={
            'class': 'nb-pw-input',
            'id': 'id_current_password',
            'placeholder': 'Enter your temporary password',
            'autocomplete': 'current-password',
            'required': 'required',
        }),
    )
    new_password1 = forms.CharField(
        label="New Password",
        widget=forms.PasswordInput(attrs={
            'class': 'nb-pw-input',
            'id': 'id_new_password1',
            'placeholder': 'Minimum 8 strong characters',
            'autocomplete': 'new-password',
            'required': 'required',
        }),
    )
    new_password2 = forms.CharField(
        label="Confirm New Password",
        widget=forms.PasswordInput(attrs={
            'class': 'nb-pw-input',
            'id': 'id_new_password2',
            'placeholder': 'Repeat your new password',
            'autocomplete': 'new-password',
            'required': 'required',
        }),
    )

    def __init__(self, user, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_current_password(self):
        current = self.cleaned_data.get('current_password') or ''
        if not self.user or not self.user.check_password(current):
            raise ValidationError("Your current temporary password is incorrect.")
        return current

    def clean(self):
        cleaned = super().clean()
        pw1 = cleaned.get('new_password1') or ''
        pw2 = cleaned.get('new_password2') or ''
        if pw1 and pw2 and pw1 != pw2:
            self.add_error('new_password2', "New passwords do not match.")
        elif pw1:
            if self.user and self.user.check_password(pw1):
                self.add_error('new_password1', "Your new password must be different from your temporary password.")
            else:
                try:
                    validate_password(pw1, user=self.user)
                except ValidationError as exc:
                    self.add_error('new_password1', exc)
        return cleaned


class BranchAccountForm(forms.ModelForm):
    class Meta:
        model = Branch
        fields = ['name', 'code', 'location', 'phone', 'email', 'is_head_office']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Kumasi Adum Branch', 'required': 'required'}),
            'code': forms.TextInput(attrs={'class': 'form-control text-uppercase', 'placeholder': 'e.g. KUM (max 8 chars)', 'maxlength': '8'}),
            'location': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. Adum, Kumasi'}),
            'phone': forms.TextInput(attrs={'class': 'form-control', 'placeholder': '+233 ...'}),
            'email': forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'kumasi@yourbusiness.com'}),
            'is_head_office': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace

    def clean_name(self):
        raw = (self.cleaned_data.get('name') or '').strip()
        if raw and self.workspace is not None:
            if Branch.objects.filter(workspace=self.workspace, name__iexact=raw).exclude(pk=self.instance.pk).exists():
                raise ValidationError("Your business already has a branch with this name.")
        return raw

    def clean_code(self):
        raw = re.sub(r'[^A-Za-z0-9]+', '', (self.cleaned_data.get('code') or '')).upper()[:8]
        if raw and self.workspace is not None:
            if Branch.objects.filter(workspace=self.workspace, code__iexact=raw).exclude(pk=self.instance.pk).exists():
                raise ValidationError("Your business already has a branch with this code.")
        return raw 
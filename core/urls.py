"""
URL configuration for core project.
"""
from django.contrib import admin
from django.urls import path, include 
from django.contrib.auth import views as auth_views
from django.conf import settings 
from django.conf.urls.static import static 
from invoices import views, team_views, public_ai_engine, public_voice_engine, payroll_engine, quick_generator, pwa_views 
from two_factor.urls import urlpatterns as tf_urls 
from two_factor.views import LoginView as TwoFactorLoginView 

urlpatterns = [
# 1. ADMIN ROUTE 
    # This will now use the default Django login because of the settings change
    path('admin/', admin.site.urls),

    # 1B. WHITE-LABEL PWA ROUTES (MANIFEST, SERVICE WORKER, OFFLINE & DYNAMIC ICONS)
    path('manifest.webmanifest', pwa_views.manifest_view, name='pwa_manifest'),
    path('sw.js', pwa_views.service_worker_view, name='pwa_service_worker'),
    path('offline/', pwa_views.offline_view, name='pwa_offline'),
    path('pwa/icon/<int:size>/<str:purpose>/', pwa_views.pwa_icon_view, name='pwa_icon'),

    # 2. PUBLIC LANDING PAGE & GH₵ 20 FAST GENERATOR
    path('', views.landing_view, name='landing'),
    path('quick-invoice/', quick_generator.quick_generator_view, name='quick_generator'),
    path('quick-invoice/preview/', quick_generator.quick_preview_pdf_view, name='quick_preview_pdf'),
    path('quick-invoice/checkout/', quick_generator.quick_checkout_view, name='quick_checkout'),
    path('quick-invoice/verify/', quick_generator.quick_verify_view, name='quick_verify'),
    path('quick-invoice/ready/<str:token>/', quick_generator.quick_ready_view, name='quick_ready'),
    path('quick-invoice/download/<str:token>/', quick_generator.quick_download_pdf_view, name='quick_download_pdf'),
    path('api/portal-inquiry/', views.submit_portal_inquiry, name='submit_portal_inquiry'),
    path('api/public-ask-ai/', public_ai_engine.public_ask_ai_view, name='public_ask_ai'),
    path('api/public-tts/', public_voice_engine.public_tts_view, name='public_tts'),
    path('api/public-stt/', public_voice_engine.public_stt_view, name='public_stt'),
    path('api/wai/beacon/', views.wai_tamper_beacon, name='wai_tamper_beacon'),
    # 3. AUTHENTICATION ROUTES (2FA-Enforced — Zero Login Bypass)
    # Preserves {% url 'login' %} everywhere while enforcing the 6-digit OTP challenge
    path('account/login/', TwoFactorLoginView.as_view(), name='login'),
    path('account/two_factor/setup/', views.two_factor_setup_view, name='two_factor_setup_custom'),
    path('account/force-password-change/', team_views.force_password_change_view, name='force_password_change'),
    
    # Full 2FA routes (profile, backup codes, disable, setup_complete, two_factor:login)
    path('', include(tf_urls)), 
    
    path('logout/', auth_views.LogoutView.as_view(next_page='login'), name='logout'),

    # 4. INVOICE MANAGEMENT ROUTES
    path('dashboard/', views.dashboard, name='dashboard'), 
    # UPDATED: Added trailing slash to ensure POST requests finalize correctly
    path('create/', views.create_invoice, name='create_invoice'),
    path('edit/<int:invoice_id>/', views.edit_invoice, name='edit_invoice'),
    
    # NEW: Added route for AJAX auto-generation of invoice numbers
    path('generate-invoice-number/', views.generate_invoice_number, name='generate_invoice_number'),
    
    path('payment/<int:invoice_id>/', views.record_payment, name='record_payment'),
    path('payments/history/', views.payment_list, name='payment_list'),
    path('receipts/', views.receipt_list, name='receipt_list'),
    path('pdf/<int:invoice_id>/', views.generate_pdf, name='generate_pdf'),
    
    path('receipt/pdf/<int:payment_id>/', views.generate_receipt_pdf, name='generate_receipt_pdf'),

    # Cryptographically signed public PDF links & WhatsApp Open Graph brand card
    path('share/invoice/<str:token>/', views.public_invoice_pdf, name='public_invoice_pdf'),
    path('share/receipt/<str:token>/', views.public_receipt_pdf, name='public_receipt_pdf'),
    path('share/og-card.png', views.public_og_brand_card, name='public_og_brand_card'),

    # Branded Online Invoice Checkout & Paystack Auto-Reconciliation
    path('pay/<str:token>/', views.pay_invoice_view, name='pay_invoice'),
    path('pay/<str:token>/verify/', views.pay_invoice_verify_view, name='pay_invoice_verify'),
    path('webhooks/paystack/<str:webhook_token>/', views.paystack_webhook_view, name='paystack_webhook_vault'),
    path('webhooks/paystack-approve/<str:approval_token>/', payroll_engine.paystack_transfer_approval_view, name='paystack_transfer_approval_vault'),
    path('api/paystack/test-keys/', views.paystack_test_keys_view, name='paystack_test_keys'),

    # Per-Vault Signed BYO Meta WhatsApp Cloud API Webhook, Verifier & 1-Click Auto-Provisioner
    path('webhooks/whatsapp/<str:webhook_token>/', views.whatsapp_webhook_view, name='whatsapp_webhook_vault'),
    path('api/whatsapp/test-keys/', views.whatsapp_test_keys_view, name='whatsapp_test_keys'),
    path('api/whatsapp/auto-provision/', views.whatsapp_auto_provision_view, name='whatsapp_auto_provision'),
    
    # UPDATED: Confirmed deletion route mapping to the robust delete_invoice view
    path('delete/<int:invoice_id>/', views.delete_invoice, name='delete_invoice'),
    path('bulk-delete/', views.bulk_delete_invoices, name='bulk_delete_invoices'),
    
    # --- CONFIG & ANALYTICS ROUTES ---
    path('ledger/', views.ledger_list, name='ledger_list'),
    path('ledger/api/', views.ledger_data_api, name='ledger_data_api'),
    path('ledger/expense/create/', views.create_ledger_expense, name='create_ledger_expense'),
    path('ledger/expense/ocr-scan/', views.scan_ledger_expense_receipt, name='scan_ledger_expense_receipt'),
    path('ledger/expense/<int:expense_id>/reverse/', views.reverse_ledger_expense, name='reverse_ledger_expense'),
    path('ledger/reconcile/', views.toggle_ledger_reconciliation, name='toggle_ledger_reconciliation'),
    path('ledger/reconcile/statement/', views.auto_reconcile_statement_view, name='auto_reconcile_statement'),
    path('ledger/period-lock/', views.manage_period_lock, name='manage_period_lock'),
    path('ledger/export-pdf/', views.export_ledger_pdf, name='export_ledger_pdf'),
    path('ledger/export-csv/', views.export_ledger_csv, name='export_ledger_csv'),

    # --- GHANA 2026 STATUTORY PAYROLL & DIRECT PAYSTACK SALARY PAYOUTS ---
    path('payroll/', payroll_engine.payroll_dashboard_view, name='payroll_dashboard'),
    path('payroll/api/banks/', payroll_engine.payroll_paystack_banks_api, name='payroll_paystack_banks'),
    path('payroll/api/resolve-account/', payroll_engine.payroll_resolve_account_api, name='payroll_resolve_account'),
    path('payroll/api/balance/', payroll_engine.payroll_paystack_balance_api, name='payroll_paystack_balance'),
    path('payroll/api/preview-math/', payroll_engine.payroll_preview_math_api, name='payroll_preview_math'),
    path('payroll/api/employees/', payroll_engine.payroll_employees_api, name='payroll_employees_api'),
    path('payroll/employee/save/', payroll_engine.payroll_save_employee_view, name='payroll_save_employee'),
    path('payroll/employee/<int:employee_id>/toggle/', payroll_engine.payroll_toggle_employee_view, name='payroll_toggle_employee'),
    path('payroll/run/create/', payroll_engine.payroll_create_run_view, name='payroll_create_run'),
    path('payroll/run/<int:run_id>/disburse/', payroll_engine.payroll_disburse_run_view, name='payroll_disburse_run'),
    path('payroll/run/<int:run_id>/schedule/', payroll_engine.payroll_schedule_run_view, name='payroll_schedule_run'),
    path('payroll/run/<int:run_id>/cancel-schedule/', payroll_engine.payroll_cancel_schedule_view, name='payroll_cancel_schedule'),
    path('payroll/run/<int:run_id>/sync/', payroll_engine.payroll_sync_run_status_view, name='payroll_sync_run'),
    path('payroll/run/<int:run_id>/remit/', payroll_engine.payroll_mark_statutory_remitted_view, name='payroll_mark_remitted'),
    path('payroll/run/<int:run_id>/export/', payroll_engine.payroll_export_schedule_csv_view, name='payroll_export_schedule'),
    path('payroll/payslip/<int:line_id>/pdf/', payroll_engine.payroll_payslip_pdf_view, name='payroll_payslip_pdf'),
    path('payroll/payslip/<int:line_id>/email/', payroll_engine.payroll_email_payslip_view, name='payroll_email_payslip'),

    # --- TAMPER-PROOF INVENTORY & STOCK ACCOUNTABILITY ROUTES ---
    path('inventory/', views.inventory_dashboard_view, name='inventory_dashboard'),
    path('inventory/item/create/', views.inventory_create_item_view, name='inventory_create_item'),
    path('inventory/item/<int:item_id>/edit/', views.inventory_edit_item_view, name='inventory_edit_item'),
    path('inventory/restock/', views.inventory_restock_view, name='inventory_restock'),
    path('inventory/transfer/', views.inventory_transfer_view, name='inventory_transfer'),
    path('inventory/audit/', views.inventory_audit_adjust_view, name='inventory_audit_adjust'),
    path('inventory/export-csv/', views.inventory_export_csv_view, name='inventory_export_csv'),

    path('reports/', views.reports_view, name='reports_view'),
    path('reports/debt-detail/', views.debt_detail_json, name='debt_detail_json'),
    path('reports/ask-ai/', views.ask_nanabill_ai_view, name='ask_nanabill_ai'),
    path('reports/ask-ai/threads/', views.ask_nanabill_threads_list_view, name='ask_nanabill_threads_list'),
    path('reports/ask-ai/threads/<int:thread_id>/', views.ask_nanabill_thread_detail_view, name='ask_nanabill_thread_detail'),
    path('reports/ask-ai/threads/<int:thread_id>/update/', views.ask_nanabill_thread_update_view, name='ask_nanabill_thread_update'),
    path('reports/ask-ai/threads/<int:thread_id>/delete/', views.ask_nanabill_thread_delete_view, name='ask_nanabill_thread_delete'),

    # Site-wide Page-Aware AskNanaBill AI Copilot API aliases (shared across all portal screens)
    path('api/ask-ai/', views.ask_nanabill_ai_view, name='ask_nanabill_copilot_api'),
    path('api/ask-ai/tts/', public_voice_engine.portal_tts_view, name='ask_nanabill_copilot_tts'),
    path('api/ask-ai/stt/', public_voice_engine.portal_stt_view, name='ask_nanabill_copilot_stt'),
    path('api/ask-ai/threads/', views.ask_nanabill_threads_list_view, name='ask_nanabill_copilot_threads'),
    path('api/ask-ai/threads/<int:thread_id>/', views.ask_nanabill_thread_detail_view, name='ask_nanabill_copilot_thread_detail'),
    path('api/ask-ai/threads/<int:thread_id>/update/', views.ask_nanabill_thread_update_view, name='ask_nanabill_copilot_thread_update'),
    path('api/ask-ai/threads/<int:thread_id>/delete/', views.ask_nanabill_thread_delete_view, name='ask_nanabill_copilot_thread_delete'),
    
    # This path handles the Annual & Executive PDF export (?currency=&period=&fy=)
    path('reports/export-pdf/', views.export_report_pdf, name='export_report_pdf'),
    
    # --- SETTINGS ROUTES ---
    path('settings/', views.settings_view, name='settings_view'),
    path('settings/update/', views.settings_view, name='settings_update'),
    
    # --- MAILING & COMMUNICATION ROUTES ---
    path('mailing/', views.mailing_view, name='mailing_center'),
    path('mailing/compose/', views.compose_email, name='compose_email'),
    path('mailing/compose/<int:student_id>/', views.compose_email, name='compose_email_direct'),
    
    path('mailing/send-invoice-pdf/<int:invoice_id>/', views.send_invoice_pdf_email, name='send_invoice_pdf_email'),
    path('mailing/send-receipt-pdf/<int:payment_id>/', views.send_receipt_pdf_email, name='send_receipt_pdf_email'),
    
    path('mailing/delete-log/<int:log_id>/', views.delete_email_log, name='delete_email_log'),
    path('mailing/clear-history/', views.clear_all_logs, name='clear_all_logs'),
    path('mailing/run-reminders/', views.run_payment_reminders_view, name='run_payment_reminders'),

    # 5. STUDENT MANAGEMENT ROUTES
    path('students/', views.student_list, name='student_list'),
    # UPDATED: Added trailing slash to student addition
    path('students/add/', views.add_student, name='add_student'),
    path('students/bulk-import/', views.bulk_import_students, name='bulk_import_students'),
    path('students/bulk-import/template/', views.download_bulk_student_template, name='download_bulk_student_template'),
    path('students/<int:student_id>/', views.student_detail, name='student_detail'),
    path('students/edit/<int:student_id>/', views.edit_student, name='edit_student'),
    path('students/delete/<int:student_id>/', views.delete_student, name='delete_student'),

    # --- TEAM LICENSING & CORPORATE BRANCH ACCOUNT ROUTES ---
    path('team/', team_views.team_management_view, name='team_management'),
    path('team/create/', team_views.team_create_member_view, name='team_create_member'),
    path('team/<int:user_id>/toggle/', team_views.team_toggle_member_view, name='team_toggle_member'),
    path('team/<int:user_id>/update/', team_views.team_update_member_view, name='team_update_member'),
    path('team/<int:user_id>/reset-password/', team_views.team_reset_password_view, name='team_reset_password'),
    path('branches/create/', team_views.branch_create_view, name='branch_create'),
    path('branches/<int:branch_id>/toggle/', team_views.branch_toggle_view, name='branch_toggle'),
    path('branches/switch/', team_views.switch_branch_view, name='switch_branch'),

    # --- PORTAL SUBSCRIPTION & 30-DAY MOBILE MONEY PASS ROUTES ---
    path('billing/pass/checkout/', views.portal_subscription_checkout_view, name='portal_subscription_checkout'),
    path('billing/pass/verify/', views.portal_subscription_verify_view, name='portal_subscription_verify'),

    # --- ACTIVITY LOG ROUTES ---
    # NEW: Link to the full history view
    path('activity-log/', views.activity_log_view, name='activity_log'),

    path('students/bulk-delete/', views.bulk_delete_students, name='bulk_delete_students'),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
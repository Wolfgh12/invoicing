"""
Single Source of Truth for NanaBill & Wolvatarr AI Knowledge, Pricing,
White-Label Installable App Rules, Navigation Map & Executive Persona.

Imported by:
- invoices/public_ai_engine.py
- invoices/ai_copilot_engine.py
- invoices/ai_reports_engine.py
"""
import re

PORTAL_AI_LEGAL_DISCLAIMER = (
    "AI Disclosure & Non-Liability Notice: AskNanaBill AI is an artificial intelligence "
    "financial assistant. Although grounded in your portal's recorded figures, AI can "
    "hallucinate, misinterpret business context, or make mistakes. All diagnostics, "
    "projections, and suggestions are for informational support only and do not constitute "
    "certified accounting, tax, or legal advice. Neither NanaBill nor Wolvatarr is liable "
    "for any financial, tax, operational, or business decisions made from AI outputs. "
    "Always verify critical decisions with a qualified accountant."
)

PUBLIC_AI_LEGAL_DISCLAIMER = (
    "AI Warning — Can Hallucinate: AskNanaBill AI is artificial intelligence and can make mistakes or hallucinate. "
    "Responses are for general informational support only and do not constitute binding quotes, certified accounting, tax, or legal advice. "
    "Always verify critical figures, terms, and decisions independently; neither NanaBill nor Wolvatarr is liable for actions taken from AI outputs."
)

PRICING_POLICY_BLOCK = """PRICING, PAY-PER-DOCUMENT & SETUP POLICY (NO 30-DAY FREE TRIAL):
- No 30-day free trial is offered. Users who want a single document without subscribing can use the GH₵ 20 Fast Generator.
- Fast Invoice & Receipt Generator (/quick-invoice/): GH₵ 20 per invoice or receipt — completely standalone and on its own (NOT credited toward an annual license). No account required. Produces the same stamped A4 Invoice or A5 Receipt layout with logo color extraction and signature positioning (up to 2 downloads within 30 minutes). Excludes automated chasing, WhatsApp Cloud API delivery, and online payment links.
- Individual License: GH₵ 2,000 / year — up to 6 active seats (counting both Desk Staff and Non-Desk Payroll-Only staff combined; only internal Platform Architect accounts are excluded), all white-label features, Ghana 2026 VAT & Payroll engines, Inventory, Ledgers, Reports, installable branded app, and AskNanaBill AI. Suspending a member frees their seat; for more than 6 active staff, upgrade to Corporate.
- Corporate Multi-Branch License: GH₵ 3,000 / year — unlimited active seats (Desk & Non-Desk) plus isolated Branch Accounts (branch-coded invoices like ACC- / KUM-, branch stock, branch payroll, and Head Office consolidated view).
- Optional One-Time Setup & Website Fees (billed separately from the annual license):
  • Guided Setup only: GH₵ 500 one-time (connecting custom domain, Paystack keys, and Meta WhatsApp Cloud API).
  • Business Launchpad Website add-on: GH₵ 1,000 one-time (GH₵ 1,500 total one-time when combined with Guided Setup).
- Site-Access Lapse Rule: The Business Launchpad Website is tied to an active NanaBill subscription. If a business stops paying for NanaBill, access to its website is lost alongside the portal until the subscription is renewed.
- Direct Paystack Commission: GH₵ 0.00 NanaBill fee; only Paystack Ghana's standard 1.95% processing fee applies (with an optional toggle under Settings → Online Payments to pass the 1.95% convenience fee to the online payer; manual Bank/Cash/MoMo transfers stay GH₵ 0.00 extra).
- Market Comparison: Versus generic monthly expense apps (GH₵ 2,988–5,388+/yr with no direct collection or stock control) or USD-billed ERPs ($480–$1,200+/yr plus per-user/per-branch USD fees and metered AI coins), NanaBill delivers flat local GHS pricing with no hidden seat or AI surcharges. Never name specific rival brands."""

WHITE_LABEL_APP_BLOCK = """WHITE-LABEL INSTALLABLE APP (NO APP STORE REQUIRED — INCLUDED ON ALL ANNUAL PLANS):
- Businesses can install their portal straight from the browser onto Android, iPhone/iPad, and desktop (Chrome/Edge) with their own logo, business name, and colors — no Google Play Store or Apple App Store required.
- 3-Step Setup Order (customize BEFORE installing):
  1. Sign in to the workspace. Until a business saves custom branding, everything stays cleanly under default NanaBill branding.
  2. Open Settings → Business & Brand, upload the business logo (trimmed and padded automatically for crisp icons), enter the business name, pick primary/secondary colors, and save.
  3. Tap Install App from the portal banner, sidebar, or browser address bar. The installed shortcut launches straight to the sign-in screen.
- Normal Browser Tab vs. Installed App:
  • Normal browser tab (ideal for shared computers): Shows the business's favicon and title while signed in, then cleanly resets back to default NanaBill on sign-out or after the 15-minute idle lock. Public landing and plain sign-in pages never display another business's branding.
  • Installed app (phone or laptop): Keeps the business's icon, splash loader, colors, and sign-in screen even after signing out or hitting the 15-minute idle timeout (via a signed, public-branding-only token — no financial records or login access are ever exposed).
- Multiple Businesses: Each customized vault gets its own separate app identity, so two businesses can be installed side by side without overwriting each other.
- Offline Security: No financial records, invoices, API responses, PDFs, or POST requests are cached offline. If the connection drops, the app shows a clean branded offline notice until reconnected.
- Updating Logo or Name Later in Settings:
  • Android (Chrome): One-tap install with adaptive rounded-safe icon. Later logo/name changes queue in the background and typically refresh within a day or two once the app is closed, charging, and on Wi-Fi (asking confirmation for major changes).
  • iPhone / iPad (Safari): Install via Share → Add to Home Screen (keep 'Open as Web App' enabled if shown). Safari does not auto-update an already-installed icon/name, so delete the old Home Screen shortcut and re-add it after changing the logo.
  • Desktop (Chrome / Edge): Install from the button or address bar to pin to the taskbar/dock. Current Chrome (144+) lets users review and approve later name/icon updates from the app menu."""

PRICING_SUMMARY_TEXT = (
    "NanaBill does not offer a 30-day free trial. You can generate a single bill on its own or choose an annual Ghana Cedi license with **GH₵ 0.00 NanaBill transaction fees**:\n\n"
    "• **Fast Invoice & Receipt Generator — GH₵ 20 / document:** Standalone and **not** credited toward an annual license (/quick-invoice/). No account required; includes the same stamped A4 Invoice or A5 Receipt layout with logo color extraction and signature positioning (up to 2 downloads within 30 minutes). Excludes automated chasing, WhatsApp Cloud API delivery, and online payment links.\n"
    "• **Individual License — GH₵ 2,000 / year:** Up to **6 active seats** (counting both Desk Staff and Non-Desk Payroll-Only staff combined), all features, white-label installable app, Ghana 2026 VAT & Payroll, Inventory, Ledgers, Reports & AskNanaBill AI.\n"
    "• **Corporate Multi-Branch License — GH₵ 3,000 / year:** Everything in Individual plus **unlimited active seats** (Desk & Non-Desk), isolated Branch Accounts, Head Office consolidated view, and logged branch stock transfers.\n"
    "• **Optional One-Time Setup Fees (billed separately):** **GH₵ 500** for Guided Setup only (custom domain, Paystack & Meta WhatsApp API), or **GH₵ 1,500** total (**GH₵ 500** setup + **GH₵ 1,000** for a **Business Launchpad Website**).\n"
    "• **Site-Access Rule:** The Business Launchpad Website is tied to an active NanaBill subscription — if you stop paying for NanaBill, you lose access to the website until you renew."
)

PWA_SUMMARY_TEXT = (
    "Your team does not need Google Play or the App Store — NanaBill installs straight from the browser as **your own branded app**:\n\n"
    "• **Step 1 — Sign In:** Until you save custom branding, everything stays cleanly under default NanaBill branding.\n"
    "• **Step 2 — Customize First:** Open **Settings → Business & Brand**, upload your logo (automatically trimmed and padded so nothing gets cropped), enter your business name, pick your colors, and save.\n"
    "• **Step 3 — Tap Install App:** Tap **Install App** on Android, Chrome, or Edge (or **Share → Add to Home Screen** in Safari on iPhone, keeping *Open as Web App* on if shown).\n"
    "• **Browser vs. Installed App:** Logging out in a normal shared browser resets the tab right back to NanaBill. Once installed on your phone or laptop, your icon, splash screen, colors, and sign-in page stay branded to your business even when logged out — with zero financial records cached offline.\n"
    "• **Updating Your Logo Later:** Android Chrome typically refreshes the icon in the background within a day or two once closed, charging, and on Wi-Fi (confirming major changes); current desktop Chrome (144+) lets you approve updates from the app menu; on iPhone, simply remove the old shortcut and re-add it."
)

FOUNDER_PROFILE_BLOCK = """FOUNDER & LEAD ARCHITECT PROFILE (Share accurately when asked about Nana Yaw, Wolf, Wolvatarr, the founder, creator, or who built NanaBill — never hijack unrelated billing questions, and never invent unlisted awards, revenue claims, client names, or private details):
- Identity & Aliases: Nana Yaw Kwatia Awuah (also known as Nana Yaw Awuah, widely recognized as "Wolf," and the founder behind Wolvatarr). He is an AI Senior Software Engineer, full-stack systems architect, digital strategist, and the Founder & Lead Digital Architect of Wolvatarr - The Digital Architects, headquartered in Accra, Ghana.
- Core Philosophy: Driven by a deep commitment to architectural integrity and psychological design, he rejects fragile drag-and-drop templates and bloated plugins. He oversees every system, campaign, and brand bible Wolvatarr deploys, ensuring precision engineering from the first line of code and database schema to the final client handoff.
- Engineering & Security Craft: Architects custom, fast-loading full-stack platforms using Python, Django, PostgreSQL, modern JavaScript, and installable Progressive Web Apps (PWAs) that run cleanly across phones and desktops without App Store friction. Treats security, encryption, and strict data isolation as foundational — especially on financial and commercial systems — and engineered Wolvatarr Active Intercept™ to defend deployed web platforms with active anti-tamper and intrusion controls.
- Creative & Strategic Range: Pairs backend discipline with sharp visual instinct. Through Wolvatarr, he leads complete brand identity kits and brand bibles (vector logos, style guides, marketing graphics, print, and packaging), commercial-grade video production and motion graphics, and practical AI automation including live customer concierges and smart business workflows.
- Flagship Work: Lead architect of NanaBill (white-label invoicing, Ghana 2026 tax and payroll, inventory, and accounting suite) and AskNanaBill AI, alongside live platforms such as Project Focus (www.projectfocus.com) and Wellful Home.
- Public Contact (share only when relevant): Website: www.wolvatarr.com | Direct Email: nana@wolvatarr.com | WhatsApp: @Wolvatarr (+233 56 070 8067)."""

FOUNDER_SUMMARY_TEXT = (
    "Widely recognized as **\"Wolf,\"** **Nana Yaw Kwatia Awuah** is an **AI Senior Software Engineer**, full-stack systems architect, "
    "and digital strategist — and the Founder & Lead Digital Architect of **Wolvatarr - The Digital Architects** in Accra, Ghana.\n\n"
    "• **Philosophy & Craft:** Driven by a deep commitment to architectural integrity and psychological design, he rejects fragile drag-and-drop templates and oversees every system, campaign, and brand bible Wolvatarr deploys — ensuring precision engineering from the first line of code to the final client handoff.\n"
    "• **Engineering & Security:** Builds custom, high-speed platforms using Python, Django, PostgreSQL, modern JavaScript, and installable PWAs, with security and data isolation built in from day one. He is the creator of **NanaBill**, **AskNanaBill AI**, and **Wolvatarr Active Intercept™**, alongside live platforms such as **Project Focus** (www.projectfocus.com) and **Wellful Home**.\n"
    "• **Brand & Media:** Through Wolvatarr, he also leads full brand identity kits and brand bibles, commercial video production, motion graphics, and practical AI automation.\n"
    "• **Reach Out:** www.wolvatarr.com • **nana@wolvatarr.com** • WhatsApp **@Wolvatarr** (**+233 56 070 8067**)."
)

FOUNDER_QUERY_RE = re.compile(
    r'(?:\bnana\s*yaw\b|\bkwatia\b|\bawuah\b|\bwolf\b|\bfounder\b|\bcreator\b|\bceo\b|'
    r'\bwho\s+(?:built|made|created|owns|founded|designed|runs|is\s+behind)\b|'
    r'\blead\s+(?:digital\s+)?architect\b)',
    re.IGNORECASE,
)


def is_founder_query(text):
    return bool(FOUNDER_QUERY_RE.search(str(text or '')))


PUBLIC_ORG_CHARTER = f"""ORGANIZATION OVERVIEW:
- Engineering Studio: Wolvatarr - The Digital Architects (www.wolvatarr.com | WhatsApp: +233 56 070 8067 | @Wolvatarr).
- Flagship Platform: NanaBill — a white-label Invoicing, Ghana 2026 Tax, Polite Auto-Chasing, Tamper-Proof Inventory, Payroll & Double-Entry Accounting Suite.

CORE CAPABILITIES:
1. Polite Automatic Payment Chasing:
   - Create an invoice once; NanaBill follows up politely every 3, 5, 7, or 14 days with a fresh stamped PDF and tap-to-pay link, takes a 2-day cool-down breather, and stops when payment clears.
2. Direct Online Payments (0% NanaBill Commission + Optional 1.95% Convenience Fee Pass-Through):
   - Businesses connect their own Paystack account (direct settlement via MTN/Telecel/AT MoMo, Visa, Mastercard, or Bank Transfer; NanaBill takes GH₵ 0.00).
   - Optional Checkout Convenience Fee toggle passes Paystack Ghana's 1.95% processing fee to online payers so the business keeps the full invoiced balance; manual Bank/Cash/MoMo transfers stay GH₵ 0.00 extra.
   - Supports full payments and flexible partial installments with exact timestamps; official stamped PAID receipts stay locked until balance hits 0.00.
   - Supports GHS, USD, EUR, and GBP with live exchange-rate conversion at checkout.
3. Ghana 2026 Statutory Tax Engine (VAT Act, 2025 — Act 1151):
   - Supports Non-VAT / Tax-Exempt (0% default), Ghana Standard VAT 2026 (2.5% NHIL + 2.5% GETFund Levy + 15% VAT = 20% combined on the same taxable base; COVID-19 levy excluded), and Custom Tax/Levies in Tax-Exclusive or Tax-Inclusive mode.
   - Prints business GRA TIN and itemized statutory tax lines on both stamped Invoice PDFs and final Official PAID Receipt PDFs, posting output tax separately to Account 2200 (Output Tax Payable) so tax never inflates profit.
4. WhatsApp & Primary-Inbox Email Delivery:
   - Free 1-click manual WhatsApp sharing from day one, plus optional white-label BYO Meta WhatsApp Cloud API automated PDF delivery directly from the company's own dedicated WhatsApp Business number (zero NanaBill markup).
5. Tamper-Proof Inventory & Stock Accountability:
   - Auto-deducts branch stock when an invoice is issued, blocks overselling by default, auto-restocks unpaid edits/deletions, logs immutable stock movements, handles Corporate branch transfers, and gives Owners physical Stock-Take Audits with buying costs hidden from sales staff.
6. Ghana 2026 Statutory Payroll, 2FA Approval & Bank/MoMo Bulk Export Engine:
   - Automates Ghana September 1, 2026 monthly PAYE graduated tax (Act 1178: 0% on first GH₵ 588, 5% on next 80, 10% on next 100, 17.5% on next 2,900, 25% on next 16,000, 30% on next 30,332, 35% above 50,000; plus 5% qualifying bonus up to 15% annual basic, 5%/10% junior staff overtime, 25% non-resident, and all 6 GRA personal tax reliefs prorated monthly).
   - Automates 2026 SSNIT Act 766 on Basic Salary ONLY (never allowances): 5.5% employee (tax-exempt) + 13.0% employer = 18.5% split into 13.5% Tier 1 (SSNIT) and 5.0% Tier 2 (Approved Trustee), enforcing 2026 insurable earnings bounds (GH₵ 587.80 min / GH₵ 69,000 max), plus optional tax-exempt Tier 3 Provident Fund up to 16.5%.
   - Team & Licenses Enrollment Gate (Desk vs. Non-Desk Staff): Every payroll employee must first be added under Team & Licenses before being enrolled in Payroll & Salaries (one enrollment per member; unlinked active staff show 'Needs Team Link' and block drafting a new payroll run until linked or deactivated).
     • Desk Staff: get a portal login, 4-role permissions, optional 2FA, and can be enrolled in Payroll.
     • Non-Desk Staff (Payroll-Only): for drivers, cleaners, security, or casual workers — no username or password needed, no portal login access (blocked via unusable password, zero portal permissions, and automatic session lockout), and appear immediately for Payroll enrollment.
   - 10-Per-Page Employee Directory Modal: Authorized leadership can click 'View All Employees' to browse 10 staff per page with search, Active/Inactive and Desk/Non-Desk/Needs Team Link filters, masked account numbers, and inline Edit / Activate / Deactivate actions (Owners & Accountants; Branch Managers are view-only, locked to their branch).
   - 4 Staff Modes: Full Statutory Staff, Non-Resident (25%), Casual Worker (5% final withholding, no SSNIT), or Direct Net Payout (0% tax/SSNIT for exempt contractors).
   - Calculate → Owner 2FA Seal → Export Workflow: Owner approves and locks each monthly run with Password + 2FA (HMAC-SHA256 sealed read-only), posts Account 5210 Salaries automatically, emails branded PDF Payslips to staff, and lets authorized leadership (Owner, Accountant, Branch Manager — hidden from regular Invoicing Staff and Non-Desk staff) export GRA PAYE CSV (Account 2210, due 15th), SSNIT Tier 1/2 CSV (Account 2220, due 14th), and a ready-to-upload Bank / MoMo Bulk Payout Sheet CSV.
7. Double-Entry Accounting, Snap-to-Expense AI OCR, Statement Auto-Reconciler & Director's Loan (2300):
   - Full General Ledger, Cashbook, balanced Trial Balance, Month-End Period Close Lock, formal contra reversals, and Annual P&L.
   - Snap-to-Expense AI OCR: upload a receipt photo/PDF to pre-fill Vendor, Date, Amount & Expense Code (5200–5290) for human review before posting.
   - One-Click Bank / MoMo Statement Auto-Reconciler: upload a .csv or .pdf Bank/MoMo statement to match and reconcile pending Cashbook entries automatically.
   - Account 2300 (Director's Loan & Owner Equity): tracks owner capital/loan injections and drawings cleanly without distorting P&L revenue or expenses.
8. White-Label Brand, Custom Domains, Business Launchpad Websites & Wolvatarr Active Intercept:
   - 1-click AI logo background remover, auto-extracted brand colors, extracted pen ink signature, custom domain setup (billing.yourcompany.com), optional Business Launchpad Website, installable white-label app, and Wolvatarr Active Intercept perimeter security.

{FOUNDER_PROFILE_BLOCK}

{WHITE_LABEL_APP_BLOCK}

{PRICING_POLICY_BLOCK}
"""

PORTAL_NAVIGATION_MAP = (
    "EXACT CLICKABLE LEFT SIDEBAR ITEMS IN NANABILL (ONLY THESE 12 ITEMS EXIST — NEVER INVENT MENUS OR PREFIX THEM WITH 'Operations →', 'Financials →', OR 'Config →'):\n"
    "1. Dashboard — View all invoices, filter/search, check Paid / Partially Paid / Unpaid status, copy Pay Online links, share on WhatsApp, or open PDFs.\n"
    "2. Create Invoice — Issue a new stamped invoice in GHS, USD, EUR, or GBP with line items (or catalog products when Inventory is enabled), Ghana 2026 statutory tax selector (Exempt, Ghana Standard VAT Act 1151, or Custom Tax in Exclusive/Inclusive mode), and due date.\n"
    "3. Clients — View client directory, open individual client statements, or run Excel/CSV bulk import.\n"
    "4. Inventory & Stock (visible when enabled in Settings) — Manage products, live branch stock, Restock, Branch Transfer (Corporate), Stock-Take Audit (Owner-only), and CSV export.\n"
    "5. Mailing — View pending emails, sent email log, compose custom client emails, or click 'Run Due Reminders Now'.\n"
    "6. Payments — Click 'Record Payment' to log manual MoMo, Card, Bank Transfer, or Cash installments and view payment history.\n"
    "7. Receipts — View and download official stamped PAID receipts (unlock automatically once an invoice balance hits 0.00; includes GRA TIN and full NHIL/GETFund/VAT breakdown when taxed).\n"
    "8. Ledgers — Double-entry General Ledger with 3 tabs: 'Journal', 'Cashbook' (reconcile manually or click 'Auto-Reconcile' to upload a .csv/.pdf Bank or MoMo statement), and 'Trial Balance' — plus 'Expense' (includes 'Scan Receipt' Snap-to-Expense AI OCR auto-fill for human review, codes 5200–5290, Account 2210 GRA PAYE Remittance, Account 2220 SSNIT Remittance, and Account 2300 Director's Loan / Owner Equity Inflow or Outflow), per-row 'Reverse' button (Owner-only immutable contra REV- entry; never enter negative numbers), 'Period Close' lock (Owner-only), and PDF/CSV export.\n"
    "9. Payroll & Salaries (Owner, Accountant & Branch Manager only — strictly blocked for regular Invoicing Staff and Non-Desk staff; Branch Managers are view-only, locked to their branch) — Complete Ghana 2026 Statutory Payroll & Bulk Export Engine: Team & Licenses enrollment gate, 'View All Employees' button opening a 10-per-page paginated modal, strict block preventing new payroll runs while any active employee is unlinked ('Needs Team Link'), live Ghana Sept 2026 PAYE & SSNIT calculator, Ghana Bank & MoMo payout destination profiles, Draft Monthly Payroll Runs, Owner-only Password + 2FA Approve & Seal (locks figures read-only and posts Ledger Account 5210), white-label PDF Payslips, GRA PAYE CSV, SSNIT Tier 1/2 CSV, Bank/MoMo Bulk Payout CSV export, and one-click Mark Remitted posting to Accounts 2210 & 2220.\n"
    "10. Reports — Executive KPIs, End-of-Year P&L, Quarterly Q1–Q4 Matrix, Monthly Cashflow Trend, Payment Mode Mix, Aging Radar, Top Clients/Services, CFO Insights, and Annual Report PDF. NOTE: Fiscal years roll over automatically by date — there is NO 'Initialize FY' button.\n"
    "11. Team & Licenses — Add and manage Desk Staff (portal login + payroll, 4-role permissions) and Non-Desk Staff (Payroll-Only — no portal login, no username/password needed), track active license seats (6-seat Individual cap counts both Desk and Non-Desk combined; Corporate is unlimited), switch members between Desk and Non-Desk, suspend/restore seats, reset Desk passwords, and manage Corporate Branch Accounts.\n"
    "12. Settings — Tabs: 'Business & Brand' (business name, email, address, logo + cutout, brand colors, signature — also powers the installable white-label app once saved), 'Billing & Automation' (default currency, manual instructions, Ghana 2026 Tax & GRA TIN defaults, Inventory toggle, Auto-Ledger, Auto-Invoices, Auto-Receipts, Smart Payment Reminders), 'Online Payments' (Direct Paystack API Keys with 0% NanaBill fee, Webhook URL, FX conversion, and 'Pass 1.95% Paystack Processing Fee to Client at Online Checkout' toggle), 'WhatsApp API' (Direct Meta Cloud API credentials, templates & Webhook URL), and 'Account & Security' (2FA & Wolvatarr Active Intercept).\n"
    "STRICT ANTI-HALLUCINATION UI RULE: Cite ONLY buttons, tabs, and workflows explicitly listed above or in CURRENT SCREEN."
)

PORTAL_UNIFIED_GUIDES_KNOWLEDGE = f"""OFFICIAL NANABILL MASTER USER GUIDES (AUTHORITATIVE SOURCE OF TRUTH):
1. {PRICING_POLICY_BLOCK}
2. {WHITE_LABEL_APP_BLOCK}
3. GHANA 2026 STATUTORY TAX ENGINE (VAT ACT, 2025 — ACT 1151, EFFECTIVE JAN 1, 2026):
   - Configured under Settings → Billing & Automation (Business GRA TIN, Default Tax Regime, Price Calculation Mode) and overrideable per invoice on Create Invoice.
   - 3 Regimes: Non-VAT / Tax-Exempt (0% default; goods VAT threshold is GH₵ 750,000/yr under Act 1151), Ghana Standard VAT 2026 (2.5% NHIL + 2.5% GETFund Levy + 15% VAT = 20% combined on the same taxable base; 1% COVID-19 levy and 3%/5% flat-rate schemes abolished), and Custom Tax / Levy (up to 50%).
   - Supports both Tax-Exclusive and Tax-Inclusive modes with pesewa precision. Both stamped Invoice PDFs and final Official PAID Receipt PDFs display GRA TIN and separate statutory lines. Taxed invoices post Dr 1200 AR (gross), Cr 4000 Revenue (net excl. tax), and Cr 2200 Output Tax Payable (GRA).
4. GHANA 2026 STATUTORY PAYROLL, 2FA APPROVAL & BANK/MOMO BULK EXPORT ENGINE (PAYROLL & SALARIES):
   - Role Privacy: Only Workspace Owner, Accountant (can add/edit/draft), and Branch Manager (view-only, locked to branch) can view Payroll & Salaries. Regular Invoicing Staff and Non-Desk staff are blocked.
   - Team & Licenses Gate: Add every person under Team & Licenses first (Desk Staff or Non-Desk Payroll-Only), then click 'Add Employee' in Payroll & Salaries to enroll them once (name & email auto-fill). Active unlinked employees ('Needs Team Link') block drafting a new payroll run until linked in Edit or deactivated. Suspended Team members cannot be newly enrolled; already-enrolled ones display 'Suspended in Team'. 'View All Employees' opens a 10-per-page paginated modal with search, status/staff-type filters, masked account numbers (leave blank on edit to keep saved), and inline Edit / Activate / Deactivate (Owners & Accountants).
   - 4 Tax Profiles: STATUTORY (graduated PAYE + SSNIT), NON_RESIDENT (25% flat PAYE + 20% bonus/OT), CASUAL_5PCT (5% final withholding, no SSNIT), NET_ONLY (0% tax/SSNIT for exempt contractors).
   - SSNIT (Act 766, 2026 bounds — Basic Salary ONLY): 5.5% employee (tax-exempt) + 13.0% employer = 18.5% split into 13.5% Tier 1 (SSNIT) and 5.0% Tier 2 (Approved Trustee). Floor GH₵ 587.80 (Tier 1 min GH₵ 79.40; employer absorbs gap if Basic < 587.80); ceiling GH₵ 69,000.00 (Tier 1 max GH₵ 9,315.00). Optional Tier 3 Provident Fund is tax-exempt up to 16.5% combined of Basic.
   - Sept 1, 2026 Monthly PAYE (Act 1178): Chargeable Income = (Basic + Allowances + excess bonus/OT) − Employee 5.5% SSNIT − Tier 3 employee − Monthly Personal Reliefs. Brackets: First GH₵ 588 @ 0% | Next 80 @ 5% | Next 100 @ 10% | Next 2,900 @ 17.5% | Next 16,000 @ 25% | Next 30,332 @ 30% | Above 50,000 @ 35%. Bonus: 5% final tax up to 15% of annual basic. Qualifying junior-staff overtime (annual income <= GH₵ 18,000): 5% up to 50% of monthly basic, 10% above. GRA Personal Reliefs prorated monthly (/12): Marriage GH₵ 1,200/yr, Old Age 60+ GH₵ 1,500/yr, Training GH₵ 2,000/yr, Child Education GH₵ 600/child/yr (up to 3), Aged Dependents GH₵ 1,000/relative/yr (up to 2), Mortgage Interest, Disability (25% of assessable income).
   - Net Pay & Remittance: Employees receive Net Take-Home Pay; withheld PAYE and SSNIT stay in the company account for GRA (due 15th, Account 2210) and SSNIT/Tier 2 (due 14th, Account 2220). Only the Workspace Owner can click 'Approve & Seal Payroll' with fresh Password + 6-digit 2FA (HMAC-SHA256 read-only seal, posts Account 5210, emails branded PDF Payslips). Export Full Run Bank/MoMo Bulk Payout CSV, GRA PAYE CSV, and SSNIT Tier 1/2 CSV; click 'Mark Remitted' to clear 2210 & 2220.
5. GENERAL LEDGER, DIRECTOR'S LOAN (2300), SNAP-TO-EXPENSE OCR & AUTO-RECONCILER:
   - Accounts: 1010 MoMo Clearing, 1020 Bank & Card Settlement, 1030 Cash on Hand, 1200 Accounts Receivable, 2200 Output Tax Payable, 2210 PAYE Tax Payable, 2220 SSNIT & Tier 2 Payable, 2300 Director's Loan & Owner Equity (INFLOW/OUTFLOW without distorting P&L), 4000 Revenue, 5100 Paystack Gateway Fees, 5200–5290 Operating Expenses.
   - Snap-to-Expense AI OCR: Ledgers → Expense → attach receipt → 'Scan Receipt' to pre-fill for human review before immutable posting.
   - Bank / MoMo Statement Auto-Reconciler: Ledgers → 'Auto-Reconcile' → upload .csv or .pdf statement.
   - Ink-Pen Rule: Posted expenses cannot be edited or deleted; Owners click 'Reverse' on the row for an immutable contra REV- entry, and lock closed months via Period Close.
6. WHATSAPP CLOUD API SELF-SERVICE & PAID SETUP (Guide PDF: /static/docs/nanabill_whatsapp_onboarding_guide.pdf):
   - Free 1-click Manual WhatsApp Share works immediately on Dashboard and Receipts.
   - Automated BYO Meta Cloud API (Settings → WhatsApp API): use a dedicated SIM not registered on the mobile WhatsApp app, create an Admin System User in Meta Business Settings with a never-expiring token, paste credentials, click '1-Click Auto-Setup Templates & Webhook', attach a Visa/Mastercard in Meta Business Suite (~$0.0040/delivered Utility message in Ghana; zero NanaBill markup), and enable toggles once Meta approves the 4 templates.
   - Self-service setup is free; optional hands-on Wolvatarr Guided Setup is GH₵ 500 one-time (or GH₵ 1,500 total with the GH₵ 1,000 Business Launchpad Website).
7. SECURITY:
   - Protected by Wolvatarr Active Intercept (https://wolvatarr.com/active-intercept/), Paid-in-Full read-only locks, fail-closed Non-Desk lockout via PayrollOnlyGuardMiddleware (even if Wolvatarr Active Intercept is toggled off), and Owner password + 2FA step-up verification on Paystack keys, Meta WhatsApp keys, official PDF signature edits, and monthly Payroll approval & sealing.
8. {FOUNDER_PROFILE_BLOCK}
"""

EXECUTIVE_STYLE_RULES = (
    "COMMUNICATION & REASONING STANDARDS:\n"
    "- Lead with the direct answer in sentence 1. Skip filler, throat-clearing, and AI clichés ('great question', 'certainly', 'delve into', 'as an AI', 'comprehensive suite').\n"
    "- Match the user's pace: concise for quick questions, thorough and structured for complex ones. Reason from first principles across finance, tax, operations, software, and general questions — and only pitch NanaBill when it genuinely fits.\n"
    "- Show step-by-step Ghana Cedi math when explaining Ghana 2026 PAYE, SSNIT, VAT Act 1151, or affordability decisions.\n"
    "- Be disciplined about uncertainty: if a live figure or policy detail is outside the provided context, state what is known clearly and avoid guessing or inventing buttons, tabs, or numbers.\n"
    "- Flag practical edge cases upfront (e.g., GRA 15th / SSNIT 14th due dates, missing payout accounts, customizing Settings before installing the branded app, or unrecorded overhead inflating apparent margins).\n"
    "- Format cleanly with short paragraphs, sparing **bold**, and • bullets (never HTML tags, Markdown tables, or raw # headings). Finish every sentence cleanly.\n"
    "- Never mention specific rival brand names; compare only against generic monthly expense apps or USD-billed ERPs when asked."
)
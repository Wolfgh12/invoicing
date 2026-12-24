"""
NanaBill Tamper-Proof Inventory & Stock Accountability Engine.

Security & Accounting Guarantees:
1. Strict Multi-Tenant & Corporate Branch isolation (fail-closed).
2. Row-level PostgreSQL locking (`select_for_update`) on every stock deduction,
   restock, branch transfer, and audit adjustment — zero race-condition oversells.
3. Immutable StockMovement audit ledger: staff can never silently overwrite stock counts.
4. Wholesale `cost_price` and Gross Profit margins hidden from regular Invoicing Staff.
5. Formula-injection sanitized CSV export.
"""
import csv
import re
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.models.functions import Lower
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .licensing import (
    can_audit_inventory,
    can_manage_inventory,
    can_view_cost_price,
    can_view_inventory,
    get_effective_branch_scope,
    get_request_workspace,
    is_workspace_owner,
)
from .models import (
    ActivityLog,
    Branch,
    BranchStock,
    InventoryItem,
    StockMovement,
)


def _clean_text(raw, max_len=200, fallback=""):
    cleaned = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', str(raw or ''))
    cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
    return (cleaned or fallback)[:max_len]


def _parse_decimal(raw, default=Decimal('0.00')):
    try:
        val = Decimal(str(raw or '').replace(',', '').strip())
        return val.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _parse_int(raw, default=0):
    try:
        return int(str(raw or '').strip())
    except (ValueError, TypeError):
        return default


def _csv_safe_cell(val):
    s = str(val if val is not None else '').replace('\r', ' ').replace('\n', ' ').strip()
    if s and s[0] in ('=', '+', '-', '@', '\t'):
        return "'" + s
    return s


def _get_or_create_branch_stock_locked(workspace, branch, item):
    """
    Fetches and row-locks the exact BranchStock row inside an active atomic() block.
    Clears default Meta.ordering and locks strictly 'self' so PostgreSQL never
    attempts FOR UPDATE across the nullable branch LEFT OUTER JOIN.
    """
    qs = (
        BranchStock.objects.select_for_update(of=('self',))
        .order_by('id')
        .filter(workspace=workspace, item=item)
    )
    if branch is not None:
        stock = qs.filter(branch=branch).first()
    else:
        stock = qs.filter(branch__isnull=True).first()

    if stock is None:
        stock = BranchStock.objects.create(
            workspace=workspace,
            branch=branch,
            item=item,
            quantity_on_hand=0,
        )
        return (
            BranchStock.objects.select_for_update(of=('self',))
            .order_by('id')
            .get(pk=stock.pk)
        )
    return stock


def apply_stock_movement(
    *,
    workspace,
    branch,
    item,
    movement_type,
    quantity_delta,
    user=None,
    invoice=None,
    reason="",
    unit_cost_override=None,
    enforce_stock_floor=True,
):
    """
    Single atomic gateway for EVERY inventory quantity change across the platform.
    Must be called inside or wraps its own `transaction.atomic()`.
    """
    delta = int(quantity_delta or 0)
    if delta == 0:
        return None
    if item.workspace_id != workspace.id:
        raise ValidationError("Cross-tenant inventory item access blocked.")
    if branch is not None and branch.workspace_id != workspace.id:
        raise ValidationError("Cross-tenant branch stock access blocked.")

    with transaction.atomic():
        stock = _get_or_create_branch_stock_locked(workspace, branch, item)
        before_qty = int(stock.quantity_on_hand or 0)
        after_qty = before_qty + delta

        if (
            enforce_stock_floor
            and delta < 0
            and after_qty < 0
            and not getattr(workspace, 'allow_negative_stock', False)
        ):
            loc_label = f"{branch.name} ({branch.code})" if branch else "Main Stock"
            raise ValidationError(
                f"Insufficient stock for '{item.name}' ({item.sku}) at {loc_label}: "
                f"only {before_qty} {item.unit} available, cannot deduct {abs(delta)}."
            )

        stock.quantity_on_hand = after_qty
        stock.save(update_fields=['quantity_on_hand', 'updated_at'])

        unit_cost = (
            Decimal(unit_cost_override)
            if unit_cost_override is not None
            else Decimal(item.cost_price or 0)
        ).quantize(Decimal('0.01'))
        total_cost = (Decimal(delta) * unit_cost).quantize(Decimal('0.01'))

        movement = StockMovement.objects.create(
            workspace=workspace,
            branch=branch,
            item=item,
            invoice=invoice,
            movement_type=movement_type,
            quantity_delta=delta,
            balance_before=before_qty,
            balance_after=after_qty,
            unit_cost=unit_cost,
            total_cost_impact=total_cost,
            reason=_clean_text(reason, max_len=255),
            created_by=user,
        )
        return movement


def sync_invoice_inventory_deductions(invoice, old_qty_by_item_id=None, new_qty_by_item_id=None, user=None):
    """
    Atomically reconciles stock deltas when an invoice is created, edited, or deleted.
    - Create: old={}, new={item_id: qty} -> deducts `qty` as SALE.
    - Edit: computes exact delta (new - old) per item -> deducts extra or restocks reduction.
    - Delete (unpaid): old={item_id: qty}, new={} -> restocks full `qty` as SALE_REVERSAL.
    """
    workspace = invoice.workspace
    if not workspace or not getattr(workspace, 'enable_inventory', False):
        return

    old_map = old_qty_by_item_id or {}
    new_map = new_qty_by_item_id or {}
    all_item_ids = sorted(set(old_map.keys()) | set(new_map.keys()))
    if not all_item_ids:
        return

    items_by_id = {
        obj.id: obj
        for obj in InventoryItem.objects.filter(workspace=workspace, id__in=all_item_ids)
    }
    target_branch = invoice.branch

    for item_id in all_item_ids:
        item = items_by_id.get(item_id)
        if not item:
            continue
        old_q = int(old_map.get(item_id, 0) or 0)
        new_q = int(new_map.get(item_id, 0) or 0)
        diff = new_q - old_q
        if diff == 0:
            continue

        if diff > 0:
            apply_stock_movement(
                workspace=workspace,
                branch=target_branch,
                item=item,
                movement_type='SALE',
                quantity_delta=-diff,
                user=user,
                invoice=invoice,
                reason=f"Auto-deducted for Invoice #{invoice.invoice_number}",
                enforce_stock_floor=True,
            )
        else:
            apply_stock_movement(
                workspace=workspace,
                branch=target_branch,
                item=item,
                movement_type='SALE_REVERSAL',
                quantity_delta=abs(diff),
                user=user,
                invoice=invoice if invoice.pk else None,
                reason=f"Restocked from Invoice #{invoice.invoice_number} edit/cancellation",
                enforce_stock_floor=False,
            )


def build_invoice_catalog_json(workspace, active_branch=None):
    """
    Builds a safe, zero-cost-price JSON catalog payload for Create/Edit Invoice
    so staff can pick products, auto-fill description & rate, and see live branch stock.
    """
    import json

    if not workspace or not getattr(workspace, 'enable_inventory', False):
        return "{}"

    items = list(
        InventoryItem.objects.filter(workspace=workspace, is_active=True)
        .order_by(Lower('name'), 'id')
    )
    if not items:
        return "{}"

    stock_qs = BranchStock.objects.filter(workspace=workspace, item__in=items)
    if active_branch is not None:
        stock_qs = stock_qs.filter(branch=active_branch)
    else:
        stock_qs = stock_qs.filter(branch__isnull=True)

    stock_map = {s.item_id: int(s.quantity_on_hand or 0) for s in stock_qs}

    payload = {}
    for it in items:
        qty_avail = stock_map.get(it.id, 0)
        payload[str(it.id)] = {
            'id': it.id,
            'sku': it.sku,
            'name': it.name,
            'unit': it.unit,
            'currency': it.currency,
            'selling_price': f"{Decimal(it.selling_price or 0):.2f}",
            'stock_available': qty_avail,
            'low_stock': qty_avail <= int(it.low_stock_threshold or 0),
        }
    return json.dumps(payload)


def get_low_stock_alert_count(workspace, active_branch=None):
    if not workspace or not getattr(workspace, 'enable_inventory', False):
        return 0
    qs = BranchStock.objects.filter(
        workspace=workspace,
        item__is_active=True,
        quantity_on_hand__lte=F('item__low_stock_threshold'),
    )
    if active_branch is not None:
        qs = qs.filter(branch=active_branch)
    elif not workspace.is_corporate_license:
        qs = qs.filter(branch__isnull=True)
    return qs.count()


@login_required
def inventory_dashboard_view(request):
    workspace = get_request_workspace(request)
    if not workspace:
        messages.error(request, "No Business Vault assigned to your login.")
        return redirect('dashboard')
    if not getattr(workspace, 'enable_inventory', False):
        messages.info(
            request,
            "Inventory & Stock Accountability is currently OFF. Enable it in Settings -> Billing & Automation."
        )
        return redirect('settings_view')

    active_branch, _, available_branches = get_effective_branch_scope(request, workspace)
    can_manage = can_manage_inventory(request.user, workspace)
    can_audit = can_audit_inventory(request.user, workspace)
    show_cost = can_view_cost_price(request.user)

    q = (request.GET.get('q') or '').strip()
    filter_mode = (request.GET.get('filter') or 'all').strip().lower()

    items_qs = InventoryItem.objects.filter(workspace=workspace, is_active=True).order_by(Lower('name'), 'id')
    if q:
        items_qs = items_qs.filter(
            Q(name__icontains=q) | Q(sku__icontains=q) | Q(category__icontains=q)
        )
    items_list = list(items_qs)

    # Fetch live stock rows scoped to branch (or consolidated across all branches for Head Office)
    stock_qs = BranchStock.objects.filter(workspace=workspace, item__in=items_list).select_related('branch')
    if active_branch is not None:
        stock_qs = stock_qs.filter(branch=active_branch)
    elif not workspace.is_corporate_license:
        stock_qs = stock_qs.filter(branch__isnull=True)

    stock_by_item = {}
    branch_breakdown_by_item = {}
    for s in stock_qs:
        stock_by_item[s.item_id] = stock_by_item.get(s.item_id, 0) + int(s.quantity_on_hand or 0)
        loc_lbl = s.branch.code if s.branch_id else "MAIN"
        branch_breakdown_by_item.setdefault(s.item_id, []).append((loc_lbl, int(s.quantity_on_hand or 0)))

    base_curr = (workspace.base_currency or 'GHS').strip().upper()
    total_units = 0
    low_stock_count = 0
    out_of_stock_count = 0
    total_cost_value = Decimal('0.00')
    total_retail_value = Decimal('0.00')

    catalog_rows = []
    for it in items_list:
        qty = stock_by_item.get(it.id, 0)
        is_out = qty <= 0
        is_low = qty <= int(it.low_stock_threshold or 0)
        cost_val = Decimal(max(0, qty)) * Decimal(it.cost_price or 0)
        retail_val = Decimal(max(0, qty)) * Decimal(it.selling_price or 0)

        total_units += max(0, qty)
        if is_out:
            out_of_stock_count += 1
        if is_low:
            low_stock_count += 1
        if it.currency == base_curr:
            total_cost_value += cost_val
            total_retail_value += retail_val

        if filter_mode == 'low' and not is_low:
            continue
        if filter_mode == 'out' and not is_out:
            continue

        catalog_rows.append({
            'item': it,
            'qty': qty,
            'is_low': is_low,
            'is_out': is_out,
            'cost_value': cost_val,
            'retail_value': retail_val,
            'margin_pct': (
                round(float(((it.selling_price - it.cost_price) / it.selling_price) * 100), 1)
                if it.selling_price and it.selling_price > Decimal('0.00')
                else 0.0
            ),
            'branch_breakdown': branch_breakdown_by_item.get(it.id, []),
        })

    # Recent immutable stock movements + 30-day shortage/loss monitor
    mov_qs = StockMovement.objects.filter(workspace=workspace).select_related('item', 'branch', 'invoice', 'created_by')
    if active_branch is not None:
        mov_qs = mov_qs.filter(branch=active_branch)
    recent_movements = list(mov_qs[:40])

    cutoff_30d = timezone.now() - timezone.timedelta(days=30)
    loss_agg = mov_qs.filter(
        created_at__gte=cutoff_30d,
        movement_type__in=('AUDIT_SHORTAGE', 'DAMAGED'),
    ).aggregate(
        units_lost=Sum('quantity_delta'),
        cost_lost=Sum('total_cost_impact'),
    )
    units_lost_30d = abs(int(loss_agg['units_lost'] or 0))
    cost_lost_30d = abs(Decimal(loss_agg['cost_lost'] or 0))

    return render(request, 'invoices/inventory_dashboard.html', {
        'catalog_rows': catalog_rows,
        'all_items_count': len(items_list),
        'total_units': total_units,
        'low_stock_count': low_stock_count,
        'out_of_stock_count': out_of_stock_count,
        'total_cost_value': total_cost_value,
        'total_retail_value': total_retail_value,
        'projected_gross_profit': max(Decimal('0.00'), total_retail_value - total_cost_value),
        'units_lost_30d': units_lost_30d,
        'cost_lost_30d': cost_lost_30d,
        'base_currency': base_curr,
        'recent_movements': recent_movements,
        'can_manage_inv': can_manage,
        'can_audit_inv': can_audit,
        'show_cost_price': show_cost,
        'active_branch': active_branch,
        'available_branches': available_branches,
        'q': q,
        'filter_mode': filter_mode,
        'all_currencies': ('GHS', 'USD', 'EUR', 'GBP'),
    })


@login_required
@require_POST
def inventory_create_item_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_inventory(request.user, workspace):
        messages.error(request, "Access restricted: You do not have clearance to add inventory products.")
        return redirect('inventory_dashboard')

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    name = _clean_text(request.POST.get('name'), max_len=200)
    sku = _clean_text(request.POST.get('sku'), max_len=36)
    category = _clean_text(request.POST.get('category'), max_len=100, fallback='General')
    unit = _clean_text(request.POST.get('unit'), max_len=30, fallback='pcs')
    currency = (request.POST.get('currency') or workspace.base_currency or 'GHS').strip().upper()
    if currency not in ('GHS', 'USD', 'EUR', 'GBP'):
        currency = 'GHS'

    cost_price = max(Decimal('0.00'), _parse_decimal(request.POST.get('cost_price')))
    selling_price = max(Decimal('0.00'), _parse_decimal(request.POST.get('selling_price')))
    low_thresh = max(0, _parse_int(request.POST.get('low_stock_threshold'), default=5))
    opening_qty = max(0, _parse_int(request.POST.get('opening_stock'), default=0))

    if len(name) < 2:
        messages.error(request, "Please enter a product name (at least 2 characters).")
        return redirect('inventory_dashboard')

    # Target branch for opening stock
    target_branch = active_branch
    if target_branch is None and workspace.is_corporate_license:
        raw_bid = (request.POST.get('branch_id') or '').strip()
        if raw_bid.isdigit():
            target_branch = Branch.objects.filter(pk=int(raw_bid), workspace=workspace, is_active=True).first()

    try:
        with transaction.atomic():
            if sku and InventoryItem.objects.filter(workspace=workspace, sku__iexact=sku).exists():
                raise ValidationError(f"SKU '{sku.upper()}' already exists in your catalog.")

            item = InventoryItem.objects.create(
                workspace=workspace,
                sku=sku,
                name=name,
                category=category,
                unit=unit,
                currency=currency,
                cost_price=cost_price,
                selling_price=selling_price,
                low_stock_threshold=low_thresh,
                created_by=request.user,
            )
            if opening_qty > 0:
                apply_stock_movement(
                    workspace=workspace,
                    branch=target_branch,
                    item=item,
                    movement_type='RESTOCK',
                    quantity_delta=opening_qty,
                    user=request.user,
                    reason="Opening stock on catalog creation",
                    enforce_stock_floor=False,
                )
            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                category='CREATE',
                action=f"Added inventory item '{item.name}' ({item.sku}) with opening stock {opening_qty} {item.unit}"[:255],
            )
        messages.success(request, f"Added '{item.name}' ({item.sku}) to your Inventory Catalog!")
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
    return redirect('inventory_dashboard')


@login_required
@require_POST
def inventory_edit_item_view(request, item_id):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_inventory(request.user, workspace):
        messages.error(request, "Access restricted: You cannot edit inventory products.")
        return redirect('inventory_dashboard')

    item = get_object_or_404(InventoryItem, pk=item_id, workspace=workspace)
    name = _clean_text(request.POST.get('name'), max_len=200)
    if len(name) < 2:
        messages.error(request, "Product name must be at least 2 characters.")
        return redirect('inventory_dashboard')

    item.name = name
    item.category = _clean_text(request.POST.get('category'), max_len=100, fallback=item.category)
    item.unit = _clean_text(request.POST.get('unit'), max_len=30, fallback=item.unit)
    item.selling_price = max(Decimal('0.00'), _parse_decimal(request.POST.get('selling_price'), default=item.selling_price))
    item.low_stock_threshold = max(0, _parse_int(request.POST.get('low_stock_threshold'), default=item.low_stock_threshold))
    if can_view_cost_price(request.user):
        item.cost_price = max(Decimal('0.00'), _parse_decimal(request.POST.get('cost_price'), default=item.cost_price))
    item.save()

    ActivityLog.objects.create(
        workspace=workspace,
        user=request.user,
        category='UPDATE',
        action=f"Updated inventory product '{item.name}' ({item.sku}) — Selling: {item.currency} {item.selling_price:,.2f}"[:255],
    )
    messages.success(request, f"Updated '{item.name}' ({item.sku}). Stock quantities remain audit-locked.")
    return redirect('inventory_dashboard')


@login_required
@require_POST
def inventory_restock_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not can_manage_inventory(request.user, workspace):
        messages.error(request, "Access restricted: You do not have clearance to log stock arrivals.")
        return redirect('inventory_dashboard')

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    item_id = (request.POST.get('item_id') or '').strip()
    qty = _parse_int(request.POST.get('quantity'), default=0)
    note = _clean_text(request.POST.get('reason'), max_len=220, fallback="Supplier restock")

    if not item_id.isdigit() or qty <= 0:
        messages.error(request, "Select a valid product and enter a restock quantity greater than 0.")
        return redirect('inventory_dashboard')

    item = get_object_or_404(InventoryItem, pk=int(item_id), workspace=workspace, is_active=True)
    target_branch = active_branch
    if target_branch is None and workspace.is_corporate_license:
        raw_bid = (request.POST.get('branch_id') or '').strip()
        if raw_bid.isdigit():
            target_branch = Branch.objects.filter(pk=int(raw_bid), workspace=workspace, is_active=True).first()

    try:
        mov = apply_stock_movement(
            workspace=workspace,
            branch=target_branch,
            item=item,
            movement_type='RESTOCK',
            quantity_delta=qty,
            user=request.user,
            reason=note,
            enforce_stock_floor=False,
        )
        loc_lbl = target_branch.code if target_branch else "MAIN"
        ActivityLog.objects.create(
            workspace=workspace,
            user=request.user,
            category='FINANCE',
            action=f"Restocked +{qty} {item.unit} of {item.sku} ({item.name}) @ {loc_lbl} [Ref: {mov.reference}]"[:255],
        )
        messages.success(request, f"Logged +{qty} {item.unit} for '{item.name}' (New Balance: {mov.balance_after} {item.unit}).")
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
    return redirect('inventory_dashboard')


@login_required
@require_POST
def inventory_transfer_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not workspace.is_corporate_license or not can_manage_inventory(request.user, workspace):
        messages.error(request, "Branch-to-branch stock transfers require a Corporate License and Inventory clearance.")
        return redirect('inventory_dashboard')

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    item_id = (request.POST.get('item_id') or '').strip()
    from_bid = (request.POST.get('from_branch_id') or '').strip()
    to_bid = (request.POST.get('to_branch_id') or '').strip()
    qty = _parse_int(request.POST.get('quantity'), default=0)
    note = _clean_text(request.POST.get('reason'), max_len=200, fallback="Inter-branch stock transfer")

    if not item_id.isdigit() or qty <= 0:
        messages.error(request, "Select a product and enter a transfer quantity greater than 0.")
        return redirect('inventory_dashboard')

    item = get_object_or_404(InventoryItem, pk=int(item_id), workspace=workspace, is_active=True)

    # Branch Managers locked to a branch can only transfer OUT of their assigned branch
    if active_branch is not None and not is_workspace_owner(request.user):
        from_branch = active_branch
    else:
        from_branch = (
            Branch.objects.filter(pk=int(from_bid), workspace=workspace, is_active=True).first()
            if from_bid.isdigit()
            else None
        )
    to_branch = (
        Branch.objects.filter(pk=int(to_bid), workspace=workspace, is_active=True).first()
        if to_bid.isdigit()
        else None
    )

    from_id_cmp = from_branch.id if from_branch else 0
    to_id_cmp = to_branch.id if to_branch else 0
    if from_id_cmp == to_id_cmp:
        messages.error(request, "Source and destination branches must be different.")
        return redirect('inventory_dashboard')

    from_lbl = f"{from_branch.name} ({from_branch.code})" if from_branch else "Main Warehouse"
    to_lbl = f"{to_branch.name} ({to_branch.code})" if to_branch else "Main Warehouse"

    try:
        with transaction.atomic():
            apply_stock_movement(
                workspace=workspace,
                branch=from_branch,
                item=item,
                movement_type='TRANSFER_OUT',
                quantity_delta=-qty,
                user=request.user,
                reason=f"Transferred to {to_lbl} — {note}",
                enforce_stock_floor=True,
            )
            apply_stock_movement(
                workspace=workspace,
                branch=to_branch,
                item=item,
                movement_type='TRANSFER_IN',
                quantity_delta=qty,
                user=request.user,
                reason=f"Received from {from_lbl} — {note}",
                enforce_stock_floor=False,
            )
            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                category='FINANCE',
                action=f"Transferred {qty} {item.unit} of {item.sku} from {from_lbl} -> {to_lbl}"[:255],
            )
        messages.success(request, f"Transferred {qty} {item.unit} of '{item.name}' from {from_lbl} to {to_lbl}.")
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
    return redirect('inventory_dashboard')


@login_required
@require_POST
def inventory_audit_adjust_view(request):
    """
    Owner-Only Physical Stock-Take Reconciliation.
    Compares physical shelf count against system count, calculates exact shortage/surplus
    and GH₵ cost impact, and writes a permanent, non-deletable audit movement.
    """
    workspace = get_request_workspace(request)
    if not workspace or not can_audit_inventory(request.user, workspace):
        messages.error(request, "Owner-Only Control: Only the Workspace Owner can post Stock-Take Audits or missing-stock write-offs.")
        return redirect('inventory_dashboard')

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    item_id = (request.POST.get('item_id') or '').strip()
    physical_count = _parse_int(request.POST.get('physical_count'), default=-1)
    audit_kind = (request.POST.get('audit_kind') or 'AUDIT').strip().upper()
    reason = _clean_text(request.POST.get('reason'), max_len=240)

    if not item_id.isdigit() or physical_count < 0:
        messages.error(request, "Enter a valid physical count (0 or higher).")
        return redirect('inventory_dashboard')
    if len(reason) < 4:
        messages.error(request, "A mandatory audit reason (e.g. 'Monthly physical count — 3 units missing' or 'Damaged in transit') is required.")
        return redirect('inventory_dashboard')

    item = get_object_or_404(InventoryItem, pk=int(item_id), workspace=workspace, is_active=True)
    target_branch = active_branch
    if target_branch is None and workspace.is_corporate_license:
        raw_bid = (request.POST.get('branch_id') or '').strip()
        if raw_bid.isdigit():
            target_branch = Branch.objects.filter(pk=int(raw_bid), workspace=workspace, is_active=True).first()

    try:
        with transaction.atomic():
            stock = _get_or_create_branch_stock_locked(workspace, target_branch, item)
            current_qty = int(stock.quantity_on_hand or 0)
            delta = physical_count - current_qty
            if delta == 0:
                messages.info(request, f"Physical count matches system count ({current_qty} {item.unit}) — zero variance!")
                return redirect('inventory_dashboard')

            if delta > 0:
                m_type = 'AUDIT_SURPLUS'
            elif audit_kind == 'DAMAGED':
                m_type = 'DAMAGED'
            else:
                m_type = 'AUDIT_SHORTAGE'

            mov = apply_stock_movement(
                workspace=workspace,
                branch=target_branch,
                item=item,
                movement_type=m_type,
                quantity_delta=delta,
                user=request.user,
                reason=reason,
                enforce_stock_floor=False,
            )
            loc_lbl = target_branch.code if target_branch else "MAIN"
            ActivityLog.objects.create(
                workspace=workspace,
                user=request.user,
                category='FINANCE',
                action=(
                    f"Stock-Take Audit [{m_type}] {item.sku} @ {loc_lbl}: "
                    f"{current_qty} -> {physical_count} (Impact: {item.currency} {mov.total_cost_impact:,.2f}) | {reason}"
                )[:255],
            )
        if delta < 0:
            messages.warning(
                request,
                f"Audit logged ({mov.reference}): {abs(delta)} {item.unit} variance recorded for '{item.name}' "
                f"(Cost Impact: {item.currency} {abs(mov.total_cost_impact):,.2f})."
            )
        else:
            messages.success(
                request,
                f"Audit logged ({mov.reference}): +{delta} {item.unit} surplus reconciled for '{item.name}'."
            )
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
    return redirect('inventory_dashboard')


@login_required
def inventory_export_csv_view(request):
    workspace = get_request_workspace(request)
    if not workspace or not can_view_inventory(request.user, workspace):
        messages.error(request, "Access restricted.")
        return redirect('dashboard')

    active_branch, _, _ = get_effective_branch_scope(request, workspace)
    show_cost = can_view_cost_price(request.user)

    items = list(InventoryItem.objects.filter(workspace=workspace, is_active=True).order_by(Lower('name'), 'id'))
    stock_qs = BranchStock.objects.filter(workspace=workspace, item__in=items).select_related('branch')
    if active_branch is not None:
        stock_qs = stock_qs.filter(branch=active_branch)
    elif not workspace.is_corporate_license:
        stock_qs = stock_qs.filter(branch__isnull=True)

    stock_by_item = {}
    for s in stock_qs:
        stock_by_item[s.item_id] = stock_by_item.get(s.item_id, 0) + int(s.quantity_on_hand or 0)

    branch_slug = f"_{active_branch.code}" if active_branch else ""
    filename = f"Inventory_Audit{branch_slug}_{timezone.localdate()}.csv"
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response.write('\ufeff')

    writer = csv.writer(response)
    headers = ['SKU', 'Product Name', 'Category', 'Unit', 'Currency', 'On Hand Qty', 'Low Stock Alert', 'Selling Price', 'Retail Stock Value']
    if show_cost:
        headers.extend(['Buying Cost Price', 'Cost Stock Value'])
    writer.writerow(headers)

    for it in items:
        qty = stock_by_item.get(it.id, 0)
        retail_val = Decimal(max(0, qty)) * Decimal(it.selling_price or 0)
        row = [
            _csv_safe_cell(it.sku),
            _csv_safe_cell(it.name),
            _csv_safe_cell(it.category),
            _csv_safe_cell(it.unit),
            _csv_safe_cell(it.currency),
            qty,
            it.low_stock_threshold,
            f"{it.selling_price:.2f}",
            f"{retail_val:.2f}",
        ]
        if show_cost:
            cost_val = Decimal(max(0, qty)) * Decimal(it.cost_price or 0)
            row.extend([f"{it.cost_price:.2f}", f"{cost_val:.2f}"])
        writer.writerow(row)

    return response
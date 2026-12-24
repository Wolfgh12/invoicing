from django.core.management.base import BaseCommand
from invoices.views import process_due_payment_reminders


class Command(BaseCommand):
    help = (
        "Scans unpaid invoices and emails automatic payment reminders (with stamped PDFs) "
        "to both clients and business owners based on the active Settings interval & 2-day cool-down."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview which unpaid invoices are currently due without sending any emails or updating records.',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Run even if Auto-Send Payment Reminders is currently switched OFF in Settings.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        force = options['force']

        result = process_due_payment_reminders(
            request=None,
            base_url=None,
            actor=None,
            force_enabled=force,
            dry_run=dry_run,
        )

        if not result['enabled'] and not force:
            self.stdout.write(
                self.style.WARNING(
                    "Auto-Send Payment Reminders is currently OFF in Settings. Pass --force to override."
                )
            )
            return

        mode_label = "DRY RUN" if dry_run else "LIVE RUN"
        self.stdout.write(
            self.style.SUCCESS(
                f"[{mode_label}] Checked: {result['checked']} | Due: {result['due']} | "
                f"Sent: {result['sent']} | Failed: {result['failed']} | In 2-Day Cool-Down: {result['in_cooldown']}"
            )
        )
        for line in result['details']:
            self.stdout.write(f"  - {line}")
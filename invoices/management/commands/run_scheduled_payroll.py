from django.core.management.base import BaseCommand
from invoices.payroll_engine import process_due_scheduled_payroll_runs


class Command(BaseCommand):
    help = "Executes due Owner-2FA-sealed Scheduled Auto-Payroll batches via Paystack."

    def handle(self, *args, **options):
        summary = process_due_scheduled_payroll_runs()
        self.stdout.write(
            self.style.SUCCESS(
                f"Auto-Payroll Sweep Complete: checked={summary['checked']}, "
                f"disbursed={summary['disbursed']}, "
                f"blocked_tamper={summary['blocked_tamper']}, "
                f"failed={summary['failed']}"
            )
        )
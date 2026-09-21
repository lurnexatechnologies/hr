from django.core.management.base import BaseCommand

from attendance.auto_clockout import DEFAULT_LOOKBACK_DAYS, run_auto_clock_out


class Command(BaseCommand):
    help = (
        'Clock out employees whose shift has ended but who never punched out. '
        'Intended to run on a short cron interval (every 10-15 minutes).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--org',
            dest='org_id',
            default=None,
            help='Restrict the run to a single organization (default: all organizations).'
        )
        parser.add_argument(
            '--lookback-days',
            dest='lookback_days',
            type=int,
            default=DEFAULT_LOOKBACK_DAYS,
            help=f'How many days back to close open records (default: {DEFAULT_LOOKBACK_DAYS}).'
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report what would be clocked out without writing anything.'
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        closed = run_auto_clock_out(
            org_id=options['org_id'],
            lookback_days=options['lookback_days'],
            dry_run=dry_run
        )

        for employee_id, record_date, clock_out in closed:
            self.stdout.write(f"  {employee_id}  {record_date}  -> {clock_out}")

        prefix = 'Would auto clock out' if dry_run else 'Auto clocked out'
        self.stdout.write(self.style.SUCCESS(f'{prefix} {len(closed)} open attendance record(s).'))

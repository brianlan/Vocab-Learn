from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from learning import speech


class Command(BaseCommand):
    help = "Queue word pronunciation clips for a learner's active Ready cards; previews with --dry-run."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--dry-run", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        try:
            user = get_user_model().objects.get(username=options["username"])
        except get_user_model().DoesNotExist:
            raise CommandError("Learner account not found.") from None
        counts = speech.backfill_words(user, dry_run=options["dry_run"])
        if options["dry_run"]:
            self.stdout.write(f"Preview for {user.username}: missing words {counts['missing']}, failed words {counts['failed']}, "
                f"queued {counts['queued']}, processing {counts['processing']}, already completed {counts['completed']}. "
                "Nothing was written or called.")
        else:
            self.stdout.write(f"Queued {counts['enqueued']} words (missing {counts['missing']}, failed {counts['failed']}) "
                f"for {user.username}; {counts['queued']} queued, {counts['processing']} processing and {counts['completed']} "
                "completed were left in place. The worker synthesizes each word as capacity becomes available.")

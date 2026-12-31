"""Daily campaign nudges: fort deadlines, pending new accounts, Monday standings
and figures, the Shiv Jayanti leaders. In CRONJOBS; see services/campaign_nudges.
Switched-off campaigns are never touched, and every message is deduplicated, so
a re-run on the same day sends nothing twice."""
from django.core.management.base import BaseCommand

from clients.services import campaign_nudges


class Command(BaseCommand):
    help = "Send the day's campaign nudges (forts, pending accounts, Monday standings, leaders)."

    def handle(self, *args, **opts):
        out = campaign_nudges.run()
        self.stdout.write(", ".join(f"{k}: {v}" for k, v in out.items()))

"""Private test fixture loaded only by check_m3_controller.py."""

import json
import os
from pathlib import Path

from os_ken.lib import hub
from controller.controller import MilestoneController


class MigrationFixture(MilestoneController):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.directory = Path(os.environ["ACN_M3_FIXTURE_DIR"])
        # This isolated test supplies the initial assignment and one decision locally.
        self.mode = "B2"
        self.assignment_source = "local_migration_fixture"
        self.assignments.clear()

    def start(self):
        super().start()
        self.threads.append(hub.spawn(self._run_fixture))

    def _run_fixture(self):
        for class_id, branch in (("interactive", "P1"), ("bulk", "P2"), ("sensor", "P3")):
            self.queue_class_path(class_id, branch)
        # The checker creates the move marker after collecting its baseline. This fixes the point at which the migration starts.
        while self.is_active and not (self.directory / "move").exists():
            hub.sleep(0.05)
        if not self.is_active:
            return
        try:
            self.queue_class_path("interactive", "P4")
            while self.is_active:
                status = self.flows.migration_status() or {}
                if (status.get("class_id") == "interactive" and status.get("new_branch") == "P4"
                        and status.get("phase") in ("complete", "failed", "aborted")):
                    break
                hub.sleep(0.05)
            else:
                return
        except Exception as exc:
            self.logger.exception("M3 fixture could not complete the request")
            status = {"phase": "failed", "error": str(exc)}
        # Publish the transaction in one rename so the checker never reads a partly written JSON record.
        temporary = self.directory / "transaction.tmp"
        temporary.write_text(json.dumps(status, indent=2), encoding="utf-8")
        temporary.replace(self.directory / "transaction.json")

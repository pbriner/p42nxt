"""Test copies as records, on the installation they're copied from: asked for in the app (or
made on the command line), made by the updater on the machine, with an end date."""

from p42cloud.data.declarations import Table
from p42cloud.data.types.boolean import Boolean
from p42cloud.data.types.choice import Choice
from p42cloud.data.types.date import Date
from p42cloud.data.types.datetime import DateTime
from p42cloud.data.types.reference import Reference
from p42cloud.data.types.string import String
from p42cloud.data.types.text import Text

STATES = {
    "requested": "Requested",
    "making": "Being made",
    "ready": "Ready",
    "failed": "Failed",
    "cancelled": "Cancelled",
    "removing": "Being removed",
    "removed": "Removed",
}
OPEN = ("requested", "making")
FINAL = ("ready", "failed")
GONE = ("failed", "cancelled", "removed")  # its name is free again

TEST_COPY = Table(
    "test_copy",
    "Test copy",
    {
        # The copy's own installation name on the machine (a-z, 0-9 and -).
        "name": String("Name", max_length=30, required=True),
        "until": Date("Until"),
        # Off: the copy gets its own master key and every secret is cleared there.
        "keep_secrets": Boolean("Keep secrets", required=True, default=False),
        "state": Choice(
            "State",
            STATES,
            required=True,
            default="requested",
            tones={
                "making": "tertiary",
                "ready": "primary",
                "failed": "error",
                "cancelled": "muted",
                "removing": "tertiary",
                "removed": "muted",
            },
        ),
        # Empty: made on the command line.
        "requested_by": Reference("Requested by", "sys.person", read_only=True),
        "backup": String("Made from backup", max_length=500, read_only=True),
        "address": String("Address", max_length=200, read_only=True),
        "started": DateTime("Started", read_only=True),
        "finished": DateTime("Finished", read_only=True),
        "message": Text("Result", read_only=True),
        "log": Text("What the updater did", read_only=True),
        # Told before the end date (once), and taken away on the machine.
        "reminded": DateTime("Reminded", read_only=True),
        "removed": DateTime("Removed", read_only=True),
    },
    label_plural="Test copies",
    display="name",
)

TABLES = [TEST_COPY]

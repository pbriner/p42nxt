"""Update requests as records: what to update, to which version, from when, and how it went."""

from p42cloud.data.declarations import Table
from p42cloud.data.types.choice import Choice
from p42cloud.data.types.datetime import DateTime
from p42cloud.data.types.json import Json
from p42cloud.data.types.reference import Reference
from p42cloud.data.types.string import String
from p42cloud.data.types.text import Text

STATES = {
    "requested": "Requested",
    "running": "Running",
    "succeeded": "Succeeded",
    "put_back": "Failed, version before put back",
    "failed": "Failed",
    "cancelled": "Cancelled",
}
OPEN = ("requested", "running")
ALL = "all"  # the target that updates the core and every module, whatever fits

UPDATE_REQUEST = Table(
    "update_request",
    "Update",
    {
        # The core (sys) or a module, by its name, and linked to its record; or "all".
        "target": String("Module name", max_length=16, required=True),
        "target_ref": Reference("Module", "sys.module", key="target"),
        "version": String("To version", max_length=40),  # none for "all": the newest that fit
        "not_before": DateTime("Not before", required=True),
        "state": Choice(
            "State",
            STATES,
            required=True,
            default="requested",
            tones={
                "running": "tertiary",
                "succeeded": "primary",
                "put_back": "error",
                "failed": "error",
                "cancelled": "muted",
            },
        ),
        "requested_by": Reference("Requested by", "sys.person", required=True, read_only=True),
        "from_version": String("From version", max_length=40, read_only=True),
        "started": DateTime("Started", read_only=True),
        "finished": DateTime("Finished", read_only=True),
        "message": Text("Result", read_only=True),
        "backup": String("Backup made before", max_length=500, read_only=True),
        "log": Text("What the updater did", read_only=True),
        # "all": [{"target", "from", "to", "result", "why"}], in the order they were done
        "steps": Json("Steps", read_only=True),
    },
    label_plural="Updates",
    display="target",
)

TABLES = [UPDATE_REQUEST]

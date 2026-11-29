"""What test copies add to the core beyond their table: the daily reminder before a copy's end
date."""

from p42cloud.kernel.config import get_settings
from p42cloud.services.jobs.models import Job, JobRun, Schedule
from p42cloud.services.test_copies import service


async def _remind(run: JobRun) -> str:
    # A copy holds the live installation's records of copies: they aren't its own to remind of.
    if get_settings().copy_of is not None:
        return "This is a test copy: nothing to remind of."
    reminded = await service.remind(run.records.conn, run.now.date())
    return f"{reminded} test copy(s) reminded."


JOBS = (Job("copy_reminder", "Remind of test copies near their end date", _remind, timeout=60),)
SCHEDULES = (Schedule("copy_reminder", "Test copies, daily", "copy_reminder", "15 7 * * *"),)

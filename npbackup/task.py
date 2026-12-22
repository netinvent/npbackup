#! /usr/bin/env python
#  -*- coding: utf-8 -*-
#
# This file is part of npbackup

__intname__ = "npbackup.task"
__author__ = "Orsiris de Jong"
__copyright__ = "Copyright (C) 2022-2026 NetInvent"
__license__ = "GPL-3.0-only"
__build__ = "2026101602"


import sys
import os
import re
import json
import base64
from xml.sax.saxutils import escape as xml_escape
from pathlib import Path
from typing import List, Optional, Union, Tuple
from ruamel.yaml.comments import CommentedMap
import logging
import tempfile
import datetime
from resources.customization import (
    TASK_AUTHOR,
    TASK_URI,
    PROGRAM_NAME,
    SHORT_PRODUCT_NAME,
)
from npbackup.__debug__ import _DEBUG
from npbackup.path_helper import CURRENT_DIR, CURRENT_EXECUTABLE, sanitize_filename
from npbackup.__version__ import IS_COMPILED
import npbackup.configuration
from npbackup.gui.constants import combo_boxes

if os.name == "nt":
    # pylint: disable=E0401 (import-error)
    from windows_tools.powershell import PowerShellRunner

    class CronTab:
        pass

else:
    from crontab import CronTab

    class PowerShellRunner:
        pass


logger = logging.getLogger()

# The command line arguments each scheduled task type runs
SCHEDULER_TASKS = {
    "backup": "backup",
    "housekeeping": "housekeeping",
    "quick_check": "check quick",
    "full_check": "check full",
    "forget": "policy",
    "prune": "prune",
}

# What tasks created by earlier builds run instead, which the command line refuses
# (--check takes quick or full, --forget takes snapshots, forgetting by policy is --policy)
# Still recognized, so those tasks are listed and get replaced when saved again
LEGACY_SCHEDULER_TASKS = {
    "quick_check": "check --quick",
    "full_check": "check --full",
    "forget": "forget",
}


def get_task_args(task_type: str, force: bool = True) -> str:
    """
    Command line arguments of a scheduled task's operation
    force only applies to backups, and skips minimum backup age and random delay
    """
    if task_type == "backup":
        return "--backup --force" if force else "--backup"
    return f"--{SCHEDULER_TASKS[task_type]}"


def get_days_limited_to(days: Optional[List[str]]) -> List[str]:
    """
    The days of the week a task is limited to: none when every day is ticked,
    which limits nothing, and is what the GUI ticks by default
    """
    if days and {day.lower() for day in days} != {
        day.lower() for day in _WEEKDAY_NAMES_EN
    }:
        return list(days)
    return []


def can_limit_to_days(interval, interval_unit: str, days: Optional[List[str]]) -> bool:
    """
    Whether a schedule can be limited to the days of the week ticked
    Every few days, and every few months, cannot: they run whatever the day of the week
    """
    if not get_days_limited_to(days):
        return True
    if interval_unit == "months":
        return False
    if interval_unit == "days":
        try:
            return int(interval) == 1
        except (TypeError, ValueError):
            # A bogus interval is refused for itself
            return True
    return True


#### JSON extractor from string ####
#### Blatantly stolen from https://stackoverflow.com/a/55525704/2635443


def RawJSONDecoder(index):
    class _RawJSONDecoder(json.JSONDecoder):
        end = None

        def decode(self, s, *_):
            data, self.__class__.end = self.raw_decode(s, index)
            return data

    return _RawJSONDecoder


def extract_json(s, index=0):
    while index < len(s):
        # Find the next JSON start delimiter (object or array)
        next_brace = s.find("{", index)
        next_bracket = s.find("[", index)
        if next_brace == -1 and next_bracket == -1:
            break
        elif next_brace == -1:
            index = next_bracket
        elif next_bracket == -1:
            index = next_brace
        else:
            index = min(next_brace, next_bracket)
        try:
            # No assignment expression: the legacy builds' Python 3.7 cannot read one
            decoder = RawJSONDecoder(index)
            yield json.loads(s, cls=decoder)
            index = decoder.end
        except json.JSONDecodeError:
            index += 1


#### OS ABSTRACTION LAYER ####
def read_existing_scheduled_tasks(
    config_file: Path,
    full_config: CommentedMap,
    operation: Optional[str] = None,
) -> List[dict]:
    """
    Reads existing scheduled tasks for NPBackup and checks if a task with the same config file, task type and repo/group already exists
    """
    # Make sure we have a full path to config_file if relative path is given
    if not config_file.is_absolute():
        config_file = Path(CURRENT_DIR) / config_file

    if os.name == "nt":
        return _read_existing_scheduled_task_windows(
            config_file,
            full_config,
            operation,
        )
    else:
        return _read_existing_scheduled_task_unix(config_file, full_config, operation)


def create_scheduled_task(
    config_file: Path,
    task_type: str,
    object_type: str,
    object_name: str,
    user_credentials: Union[Tuple[str, str], bool] = False,
    start_date_time: Optional[datetime.datetime] = None,
    interval: Optional[int] = None,
    interval_unit: Optional[str] = None,
    days: Optional[List[str]] = None,
    force: bool = True,
):
    """
    Creates a scheduled task for NPBackup
    """
    try:
        if interval is not None:
            interval = int(interval)
    except ValueError:
        logger.error(f"Bogus interval given: {interval}")
        return False

    if task_type not in SCHEDULER_TASKS.keys():
        logger.error(f"Undefined task type: {task_type}")
        return False

    if isinstance(interval, int) and interval < 1:
        logger.error(f"Too small interval given: {interval}")
        return False
    if interval is None:
        logger.error("No interval")
        return False
    if interval_unit not in combo_boxes["backup_interval_unit"].keys():
        logger.error(f"Bogus interval unit {interval_unit} given")
        return False

    if days:
        for day in days:
            if day not in [
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
            ]:
                logger.error(f"Bogus day {day} given")
                return False

    # Every day ticked limits nothing, so that every few days, weeks or months keep their
    # own schedule instead of running on each day ticked
    days = get_days_limited_to(days)
    if not can_limit_to_days(interval, interval_unit, days):
        logger.error(
            f"Every {interval} {interval_unit} cannot be limited to some days of the week: {', '.join(days)}"
        )
        return False

    # Make sure we have a full path to config_file if relative path is given
    if not config_file.is_absolute():
        config_file = Path(CURRENT_DIR) / config_file

    logger.info(
        f"Creating scheduled task {task_type} for {object_type} {object_name} to run every {interval} {interval_unit}"
    )

    if os.name == "nt":
        return create_scheduled_task_windows(
            config_file,
            task_type,
            object_type,
            object_name,
            user_credentials,
            CURRENT_EXECUTABLE,
            start_date_time=start_date_time,
            interval=interval,
            interval_unit=interval_unit,
            days=days,
            force=force,
        )
    else:
        return create_scheduled_task_unix(
            config_file,
            task_type,
            object_type,
            object_name,
            user_credentials,
            CURRENT_EXECUTABLE,
            start_date_time=start_date_time,
            interval=interval,
            interval_unit=interval_unit,
            days=days,
            force=force,
        )


def delete_scheduled_task(
    config_file: Path,
    task_type: str,
    object_type: str,
    object_name: str,
):
    if not config_file.is_absolute():
        config_file = Path(CURRENT_DIR) / config_file

    if os.name == "nt":
        return _delete_scheduled_task_windows(
            config_file, task_type, object_type, object_name
        )
    else:
        return _delete_scheduled_task_unix(
            config_file, task_type, object_type, object_name
        )


#### GENERIC FUNCTIONS ####
def get_object_args(object_type: str, object_name: str) -> str:
    object_args = " --repo-name default"
    if object_name:
        if object_type == "repos":
            object_args = f" --repo-name {object_name}"
        elif object_type == "groups":
            object_args = f" --repo-group {object_name}"
    return object_args


#### UNIX TASK MANAGEMENT ####

# Mapping from lowercase day names to cron 3-letter abbreviations
_DOW_TO_CRON = {
    "monday": "MON",
    "tuesday": "TUE",
    "wednesday": "WED",
    "thursday": "THU",
    "friday": "FRI",
    "saturday": "SAT",
    "sunday": "SUN",
}
# Mapping from cron 3-letter abbreviations to cron DOW integers (0=Sun)
_CRON_DOW_TO_INT = {
    "SUN": 0,
    "MON": 1,
    "TUE": 2,
    "WED": 3,
    "THU": 4,
    "FRI": 5,
    "SAT": 6,
}
# Reverse mapping: cron DOW integer to cron 3-letter abbreviation
_INT_TO_CRON = {value: key for key, value in _CRON_DOW_TO_INT.items()}
# Mapping from cron DOW integer (0=Sun) to capitalized day name,
# matching the output format of the Windows task reader and the GUI expectations
_DOW_FROM_INT = {
    0: "Sunday",
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
}


def _cron_dow_token_to_int(token: str) -> Optional[int]:
    """
    Convert a single cron DOW token (integer 0-7 or day name) to an integer 0-6 (0=Sunday)
    Cron accepts both 0 and 7 for Sunday, and day names are case-insensitive
    """
    token = str(token).strip()
    if not token:
        return None
    if token.isdigit():
        value = int(token)
        if 0 <= value <= 7:
            return value % 7  # cron accepts both 0 and 7 for Sunday
        return None
    return _CRON_DOW_TO_INT.get(token[:3].upper())


def _parse_cron_dow_field(dow_field: str) -> List[str]:
    """
    Parse a cron day-of-week field (e.g. '*', 'MON,WED', 'mon-fri', '1-5/2', '0,7')
    into a list of capitalized day names (Sunday first),
    matching the output format of the Windows task reader
    """
    found = set()
    dow_field = str(dow_field).strip()
    if not dow_field or dow_field == "*":
        return []
    for part in dow_field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, _, step_str = part.partition("/")
            part = part.strip()
            if step_str.strip().isdigit():
                step = max(int(step_str.strip()), 1)
        if part == "*":
            start, end = 0, 6
        elif "-" in part:
            start_str, _, end_str = part.partition("-")
            start = _cron_dow_token_to_int(start_str)
            end = _cron_dow_token_to_int(end_str)
            if start is None or end is None:
                logger.warning(f"Cannot parse cron day-of-week range: {part}")
                continue
        else:
            value = _cron_dow_token_to_int(part)
            if value is None:
                logger.warning(f"Cannot parse cron day-of-week value: {part}")
            else:
                found.add(value)
            continue
        if start <= end:
            values = list(range(start, end + 1))
        else:
            # Wrap-around range, e.g. FRI-MON
            values = list(range(start, 7)) + list(range(0, end + 1))
        found.update(values[::step])
    return [_DOW_FROM_INT[value] for value in sorted(found)]


def _cron_field_values(field: str, low: int, high: int) -> Optional[List[int]]:
    """
    Values a cron field allows, in the forms npbackup writes: '*', '*/N', a number,
    or a comma separated list of numbers. None for any other form
    """
    field = str(field).strip()
    if field == "*":
        return list(range(low, high + 1))
    if field.startswith("*/") and field[2:].isdigit() and int(field[2:]) > 0:
        return list(range(low, high + 1, int(field[2:])))
    values = []
    for part in field.split(","):
        if not part.strip().isdigit():
            return None
        values.append(int(part))
    return values


def _cron_next_run(
    minute: str,
    hour: str,
    dom: str,
    month: str,
    dow: str,
    now: Optional[datetime.datetime] = None,
) -> Optional[datetime.datetime]:
    """
    When a cron job next runs, used as its task's start date, since cron keeps none
    It carries the job's time of day, and its weekday or day of the month, so that a task
    shows them and saving it again writes the same job
    None when the fields are not in a form npbackup writes
    """
    now = (now or datetime.datetime.now()).replace(second=0, microsecond=0)
    minutes = _cron_field_values(minute, 0, 59)
    hours = _cron_field_values(hour, 0, 23)
    days = _cron_field_values(dom, 1, 31)
    months = _cron_field_values(month, 1, 12)
    weekdays = _parse_cron_dow_field(dow)
    if minutes is None or hours is None or days is None or months is None:
        return None
    day = now.date()
    # Four years, so that a job on February 29 is found too
    for _ in range(4 * 366):
        if (
            day.day in days
            and day.month in months
            and (not weekdays or _WEEKDAY_NAMES_EN[day.weekday()] in weekdays)
        ):
            for run_hour in hours:
                for run_minute in minutes:
                    run = datetime.datetime.combine(
                        day, datetime.time(run_hour, run_minute)
                    )
                    if run >= now:
                        return run
        day += datetime.timedelta(days=1)
    return None


def _get_cron_comment(
    config_file: Path, task_type: str, object_type: str, object_name: str
) -> str:
    """Generate a unique comment identifier for a cron job, mirroring the Windows task name."""
    if not object_name:
        object_name = "default"
        object_type = "repos"
    return f"{PROGRAM_NAME} - {task_type} {object_type} {object_name} in {sanitize_filename(str(config_file))}"


def _get_crontab(user_credentials: Union[Tuple[str, str], bool]) -> CronTab:
    """Return a CronTab instance for the current user or root."""
    if isinstance(user_credentials, tuple) and len(user_credentials) == 2:
        return CronTab(user=user_credentials[0])
    return CronTab(user="root")


def _read_existing_scheduled_task_unix(
    config_file: Path, full_config: CommentedMap, operation: Optional[str]
) -> List[dict]:
    tasks = []
    # Check both current user and root crontabs
    for crontab_user in [True, "root"]:
        try:
            cron = CronTab(user=crontab_user)
        except Exception as exc:
            logger.debug(f"Could not read crontab for user {crontab_user}: {exc}")
            continue

        for (
            object_name,
            object_type,
        ) in npbackup.configuration.get_object_names_and_types(full_config).items():
            for task_type in SCHEDULER_TASKS.keys():
                if operation and task_type != operation:
                    continue
                comment = _get_cron_comment(
                    config_file, task_type, object_type, object_name
                )
                for job in cron.find_comment(comment):
                    if not job.is_enabled():
                        continue

                    task_info = {
                        "object_type": None,
                        "object_name": None,
                        "task_type": task_type,
                        "interval": None,
                        "interval_unit": None,
                        # cron keeps no start date: the job's next run stands for it
                        "start_date": _cron_next_run(
                            job.minute, job.hour, job.dom, job.month, job.dow
                        ),
                        "days_of_week": [],
                    }

                    # Extract object info from command
                    cmd = str(job.command)
                    repo_match = re.search(r"--repo-name\s+(\S+)", cmd)
                    if repo_match:
                        task_info["object_type"] = "repos"
                        task_info["object_name"] = repo_match.group(1)
                    else:
                        group_match = re.search(r"--repo-group\s+(\S+)", cmd)
                        if group_match:
                            task_info["object_type"] = "groups"
                            task_info["object_name"] = group_match.group(1)

                    # Extract frequency from cron schedule fields
                    minute_str = str(job.minute)
                    hour_str = str(job.hour)
                    dom_str = str(job.dom)
                    month_str = str(job.month)

                    if minute_str.startswith("*/"):
                        task_info["interval"] = int(minute_str[2:])
                        task_info["interval_unit"] = "minutes"
                    elif hour_str.startswith("*/"):
                        task_info["interval"] = int(hour_str[2:])
                        task_info["interval_unit"] = "hours"
                    elif dom_str.startswith("*/"):
                        task_info["interval"] = int(dom_str[2:])
                        task_info["interval_unit"] = "days"
                    elif month_str.startswith("*/"):
                        task_info["interval"] = int(month_str[2:])
                        task_info["interval_unit"] = "months"
                    elif dom_str.isdigit():
                        # Every month on its day of the month: python-crontab writes every 1 month as *
                        task_info["interval"] = 1
                        task_info["interval_unit"] = "months"
                    elif len(_parse_cron_dow_field(str(job.dow))) == 1:
                        # Every week on its day (cron cannot express multi-week intervals),
                        # as the Windows task reader reads a weekly task on one day
                        task_info["interval"] = 1
                        task_info["interval_unit"] = "weeks"
                    else:
                        # Every day, maybe limited to the days of the week ticked
                        task_info["interval"] = 1
                        task_info["interval_unit"] = "days"

                    # Extract days of week (creation writes 3-letter names,
                    # but hand-edited crontabs may contain integers or ranges)
                    task_info["days_of_week"] = _parse_cron_dow_field(str(job.dow))

                    logger.info(f"Found existing cron job: {comment}")
                    tasks.append(task_info)
    return tasks


def create_scheduled_task_unix(
    config_file: Path,
    task_type: str,
    object_type: str,
    object_name: str,
    user_credentials: Union[Tuple[str, str], bool],
    cli_executable_path: str,
    start_date_time: Optional[datetime.datetime] = None,
    interval: Optional[int] = None,
    interval_unit: Optional[str] = None,
    days: Optional[List[str]] = None,
    force: bool = True,
):
    logger.debug(f"Creating task {task_type} for {object_type} {object_name}")
    executable_dir = os.path.dirname(cli_executable_path)
    if "python" in sys.executable and not IS_COMPILED:
        cli_executable_path = f'"{sys.executable}" "{cli_executable_path}"'
    else:
        cli_executable_path = f'"{cli_executable_path}"'

    object_args = get_object_args(object_type, object_name)
    task_arg = get_task_args(task_type, force)
    task_args = f'-c "{str(config_file)}" {task_arg} --run-as-cli{object_args}'
    command = f'cd "{executable_dir}" && {cli_executable_path} {task_args}'
    comment = _get_cron_comment(config_file, task_type, object_type, object_name)

    # Reference time for hour/minute in cron schedule
    ref_time = start_date_time if start_date_time else datetime.datetime.now()

    try:
        cron = _get_crontab(user_credentials)
    except Exception as exc:
        logger.error(f"Could not access crontab: {exc}")
        return False

    # Remove existing job with same comment (replace semantics)
    cron.remove_all(comment=comment)

    job = cron.new(command=command, comment=comment)

    use_repetition = interval is not None and interval_unit in ("minutes", "hours")

    if days and use_repetition:
        # Weekly + intra-day repetition (e.g. every Sunday every 20 min)
        dow_values = [_DOW_TO_CRON[d] for d in days]
        job.dow.on(*dow_values)
        if interval_unit == "minutes":
            job.minute.every(interval)
        else:  # hours
            job.minute.on(ref_time.minute)
            job.hour.every(interval)
    elif days:
        # Once on each day ticked: every day, or every week, limited to those days
        # (every few days, or months, cannot be limited to some days)
        if interval_unit == "weeks" and interval > 1:
            logger.warning(
                f"Cron cannot express 'every {interval} weeks' precisely. Using weekly schedule."
            )
        dow_values = [_DOW_TO_CRON[d] for d in days]
        job.dow.on(*dow_values)
        job.minute.on(ref_time.minute)
        job.hour.on(ref_time.hour)
    elif use_repetition:
        # Repeat every N minutes/hours, all days
        if interval_unit == "minutes":
            job.minute.every(interval)
        else:  # hours
            job.minute.on(ref_time.minute)
            job.hour.every(interval)
    elif interval is not None and interval_unit == "days":
        # Every N days at specified time
        job.minute.on(ref_time.minute)
        job.hour.on(ref_time.hour)
        job.dom.every(interval)
    elif interval is not None and interval_unit == "weeks":
        # Every N weeks — cron cannot express multi-week intervals natively
        if interval > 1:
            logger.warning(
                f"Cron cannot express 'every {interval} weeks' precisely. Using weekly schedule."
            )
        # Use the start day's weekday
        cron_dow = (
            ref_time.weekday() + 1
        ) % 7  # Python weekday (Mon=0) → cron DOW (Sun=0)
        job.minute.on(ref_time.minute)
        job.hour.on(ref_time.hour)
        # Write 3-letter day names, as done in the days-based branches
        job.dow.on(_INT_TO_CRON[cron_dow])
    elif interval is not None and interval_unit == "months":
        # Every N months on the start day's day-of-month
        job.minute.on(ref_time.minute)
        job.hour.on(ref_time.hour)
        job.dom.on(ref_time.day)
        job.month.every(interval)
    else:
        # Daily at specified time (default fallback)
        job.minute.on(ref_time.minute)
        job.hour.on(ref_time.hour)

    if not job.is_valid():
        logger.error(f"Invalid cron schedule generated: {job}")
        return False

    try:
        cron.write()
    except Exception as exc:
        logger.error(f"Could not write crontab: {exc}")
        return False

    logger.info(f"Cron job created: {job}")
    return True


def _delete_scheduled_task_unix(
    config_file: Path,
    task_type: str,
    object_type: str,
    object_name: str,
):
    comment = _get_cron_comment(config_file, task_type, object_type, object_name)
    deleted = False
    # Try both current user and root crontabs
    for crontab_user in [True, "root"]:
        try:
            cron = CronTab(user=crontab_user)
        except Exception as exc:
            logger.debug(f"Could not access crontab for user {crontab_user}: {exc}")
            continue
        jobs = list(cron.find_comment(comment))
        if jobs:
            cron.remove_all(comment=comment)
            try:
                cron.write()
                deleted = True
                logger.info(f"Deleted {len(jobs)} cron job(s) for: {comment}")
            except Exception as exc:
                logger.error(f"Could not write crontab for user {crontab_user}: {exc}")
    if not deleted:
        logger.info(f"No cron job found for: {comment}")
    return deleted


#### WINDOWS TASK MANAGEMENT ####
def _parse_iso_duration_to_minutes(duration: str) -> Optional[int]:
    """Parse ISO 8601 duration (e.g. PT15M, PT1H30M, P1D) to total minutes."""
    # H and M designators are only parsed after the T time separator so
    # months (e.g. P1M) are not misread as minutes
    match = re.match(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", duration)
    if not match:
        return None
    days = int(match.group(1) or 0)
    hours = int(match.group(2) or 0)
    minutes = int(match.group(3) or 0)
    return days * 1440 + hours * 60 + minutes


# English weekday names indexed by datetime.weekday() (Monday=0)
# We don't use strftime("%A") since it's locale dependent and would produce
# invalid scheduled task XML day names on non-English locales
_WEEKDAY_NAMES_EN = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]


def _ps_b64_literal(value: str) -> str:
    """
    Return a PowerShell expression that reconstructs the given string from base64

    This avoids any quoting / escaping / encoding issue when injecting arbitrary
    strings (task names, paths, credentials) into generated PowerShell scripts,
    since the resulting script stays pure ASCII
    """
    b64_value = base64.b64encode(str(value).encode("utf-8")).decode("ascii")
    return f"[System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64_value}'))"


def _parse_windows_task_datetime(value: str) -> Optional[datetime.datetime]:
    """
    Parse scheduled task StartBoundary strings into datetime objects

    Task scheduler may emit 7-digit fractional seconds or 'Z' suffixes which
    datetime.fromisoformat does not accept on Python < 3.11
    """
    value = str(value).strip()
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    # Truncate fractional seconds to 6 digits max
    normalized = re.sub(r"(\.\d{1,6})\d*", r"\1", normalized)
    try:
        return datetime.datetime.fromisoformat(normalized)
    except ValueError:
        logger.debug(f"Cannot parse task start boundary: {value}")
        return None


def _get_scheduled_task_name_windows(
    config_file: Path, task_type: str, object_type: str, object_name: str
) -> str:
    """
    We need to have unique identifiers for our tasks depending on their config file, task name and object
    in order to identify them later
    """
    if not object_name:
        object_name = "default"
        object_type = "repos"
    # Sanitize config_file name but keep path in case we might encounter multiple config files with same path
    return f"{PROGRAM_NAME} - {task_type.capitalize()} {object_type} {object_name} in {sanitize_filename(str(config_file))}"


def _read_existing_scheduled_task_windows(
    config_file: Path,
    full_config: CommentedMap,
    operation: Optional[str],
) -> List[dict]:
    """
    Read existing scheduled tasks on Windows.

    We'll use a single script to query all expected task names at once and return a structured JSON
    We'll try to elevate in order to get system tasks as well
    """
    tasks = []

    # Build a lookup of expected task names -> metadata
    task_lookup = {}
    for object_name, object_type in npbackup.configuration.get_object_names_and_types(
        full_config
    ).items():
        for task_type in SCHEDULER_TASKS.keys():
            if operation and task_type != operation:
                continue
            task_name = _get_scheduled_task_name_windows(
                config_file, task_type, object_type, object_name
            )
            task_lookup[task_name] = {
                "task_type": task_type,
                "object_type": object_type,
                "object_name": object_name,
                "object_args": get_object_args(object_type, object_name),
            }

    if not task_lookup:
        return tasks

    # Build a single PowerShell script that queries all tasks at once.
    # Task names are passed as base64 encoded JSON so the script stays pure
    # ASCII regardless of config file path / object name characters
    # (PowerShell 5.1 parses BOM-less script files as ANSI)
    ps_task_names_b64 = base64.b64encode(
        json.dumps(list(task_lookup)).encode("utf-8")
    ).decode("ascii")

    # DaysOfWeek in CIM is a UInt16 flags enum:
    #   Sunday=1, Monday=2, Tuesday=4, Wednesday=8,
    #   Thursday=16, Friday=32, Saturday=64
    # MonthsOfYear is a UInt16 flags enum: January=1 ... December=2048
    # JSON output is emitted as base64 with a marker prefix so it survives
    # any console codepage and the elevator script output handling
    ps_script = f"""$ErrorActionPreference = 'SilentlyContinue'
$results = @()
$taskNamesJson = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{ps_task_names_b64}'))
# Not @(...): Windows PowerShell 5.1 returns a JSON array as one object, which @() would wrap as a single item
$taskNames = ConvertFrom-Json $taskNamesJson
$dayNames = @('Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday')
$dayBits  = @(1,2,4,8,16,32,64)
$monthBits = @(1,2,4,8,16,32,64,128,256,512,1024,2048)
foreach ($name in $taskNames) {{
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($null -eq $task) {{ continue }}
    $arguments = ''
    foreach ($action in $task.Actions) {{
        if ($action.Arguments) {{ $arguments = $action.Arguments; break }}
    }}
    $needsXml = $false
    $triggerList = @()
    foreach ($trigger in $task.Triggers) {{
        $tType = $trigger.CimClass.CimClassName
        $tObj = @{{
            type                = $tType
            start_boundary      = $trigger.StartBoundary
            repetition_interval = $null
            days_interval       = $null
            weeks_interval      = $null
            months_count        = $null
            days_of_week        = @()
        }}
        if ($trigger.Repetition -and $trigger.Repetition.Interval) {{
            $tObj['repetition_interval'] = [string]$trigger.Repetition.Interval
        }}
        if ($tType -eq 'MSFT_TaskDailyTrigger') {{
            $tObj['days_interval'] = $trigger.DaysInterval
        }} elseif ($tType -eq 'MSFT_TaskWeeklyTrigger') {{
            $tObj['weeks_interval'] = $trigger.WeeksInterval
            $dowFlags = [int]$trigger.DaysOfWeek
            for ($i = 0; $i -lt 7; $i++) {{
                if ($dowFlags -band $dayBits[$i]) {{
                    $tObj['days_of_week'] += $dayNames[$i]
                }}
            }}
        }} elseif ($tType -eq 'MSFT_TaskMonthlyTrigger') {{
            $moCount = 0
            $moFlags = [int]$trigger.MonthsOfYear
            for ($i = 0; $i -lt 12; $i++) {{
                if ($moFlags -band $monthBits[$i]) {{ $moCount++ }}
            }}
            $tObj['months_count'] = $moCount
            if ($moCount -eq 0) {{ $needsXml = $true }}
        }} elseif ($tType -eq 'MSFT_TaskTrigger') {{
            # Monthly triggers may surface as generic MSFT_TaskTrigger without
            # schedule details, we need the task XML to identify them
            $needsXml = $true
        }}
        $triggerList += [PSCustomObject]$tObj
    }}
    $taskXml = ''
    if ($needsXml) {{
        $taskXml = [string](Export-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)
    }}
    $results += [PSCustomObject]@{{
        task_name = $name
        arguments = $arguments
        triggers  = $triggerList
        xml       = $taskXml
    }}
}}
if ($results.Count -gt 0) {{
    $json = ConvertTo-Json -InputObject @($results) -Depth 5 -Compress
}} else {{
    $json = '[]'
}}
Write-Output ('NPBACKUP_JSON_B64:' + [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($json)))
"""
    try:
        ps_runner = PowerShellRunner()
        ps_runner.identifier_string = "npbackup_read_tasks"
        ps_runner.elevate_message = (
            f"Running elevated {SHORT_PRODUCT_NAME} task processing"
        )
        exit_code, output = ps_runner.run_script(ps_script, elevated=True)
        if exit_code != 0 or not output or not output.strip():
            logger.debug(f"No scheduled tasks found or PowerShell error: {output}")
            return tasks
    except OSError as exc:
        logger.error(f"Could not run PowerShell script: {exc}")
        return tasks

    # Output is base64 encoded JSON with a marker prefix so it survives any
    # console codepage and the optional elevate message the elevator script
    # prepends. Fallback to extracting raw JSON for robustness.
    try:
        b64_match = re.search(r"NPBACKUP_JSON_B64:([A-Za-z0-9+/=]+)", output)
        if b64_match:
            raw_tasks = json.loads(base64.b64decode(b64_match.group(1)).decode("utf-8"))
        else:
            raw_tasks = next(extract_json(output))
    except (json.JSONDecodeError, ValueError, StopIteration, TypeError) as exc:
        logger.error(f"Could not parse PowerShell JSON output: {exc}")
        logger.debug(f"Raw output: {output}")
        return tasks

    if not isinstance(raw_tasks, list):
        raw_tasks = [raw_tasks]

    for raw_task in raw_tasks:
        # A result without its name as a string is malformed: no task we asked for.
        # Windows PowerShell 5.1 once returned every name as one array, which its
        # ConvertTo-Json writes as an object
        task_name = raw_task.get("task_name") if isinstance(raw_task, dict) else None
        if not isinstance(task_name, str):
            logger.debug(f"Skipping malformed scheduled task result: {raw_task}")
            continue
        if task_name not in task_lookup.keys():
            continue

        meta = task_lookup[task_name]
        arguments = raw_task.get("arguments", "")

        # Verify the task arguments actually match what we expect, as written now or by earlier builds
        expected_args = [f"--{SCHEDULER_TASKS[meta['task_type']]}"]
        if meta["task_type"] in LEGACY_SCHEDULER_TASKS:
            expected_args.append(f"--{LEGACY_SCHEDULER_TASKS[meta['task_type']]}")
        if (
            not any(expected_arg in arguments for expected_arg in expected_args)
            or str(config_file) not in arguments
            or meta["object_args"] not in arguments
        ):
            logger.debug(f"Arguments not matching, skipping task: {arguments}")
            continue

        logger.info(f"Found existing task: {task_name}")

        task_info = {
            "object_type": None,
            "object_name": None,
            "task_type": meta["task_type"],
            "interval": None,
            "interval_unit": None,
            "start_date": None,
            "days_of_week": [],
        }

        # Extract repo/group from task arguments
        repo_match = re.search(r"--repo-name\s+(\S+)", arguments)
        if repo_match:
            task_info["object_type"] = "repos"
            task_info["object_name"] = repo_match.group(1)
        else:
            group_match = re.search(r"--repo-group\s+(\S+)", arguments)
            if group_match:
                task_info["object_type"] = "groups"
                task_info["object_name"] = group_match.group(1)

        # Process triggers returned by PowerShell
        for trigger in raw_task.get("triggers", []):
            trigger_type = trigger.get("type", "")

            # StartBoundary
            start = trigger.get("start_boundary")
            if start:
                parsed_start = _parse_windows_task_datetime(start)
                if parsed_start:
                    task_info["start_date"] = parsed_start

            # Intra-day repetition interval (applies to any trigger type)
            rep_interval = trigger.get("repetition_interval")
            if rep_interval:
                minutes = _parse_iso_duration_to_minutes(rep_interval)
                if minutes:
                    if minutes >= 60 and minutes % 60 == 0:
                        task_info["interval"] = minutes // 60
                        task_info["interval_unit"] = "hours"
                    else:
                        task_info["interval"] = minutes
                        task_info["interval_unit"] = "minutes"

            # MSFT_TaskTimeTrigger: interval already handled above via repetition

            # MSFT_TaskDailyTrigger
            if trigger_type == "MSFT_TaskDailyTrigger":
                days_interval = trigger.get("days_interval")
                if days_interval and not rep_interval:
                    task_info["interval"] = int(days_interval)
                    task_info["interval_unit"] = "days"

            # MSFT_TaskWeeklyTrigger
            elif trigger_type == "MSFT_TaskWeeklyTrigger":
                task_info["days_of_week"] = trigger.get("days_of_week", [])
                if not rep_interval:
                    weeks_interval = int(trigger.get("weeks_interval") or 1)
                    if weeks_interval > 1 or len(task_info["days_of_week"]) == 1:
                        # Every N weeks, on the days it runs
                        task_info["interval"] = weeks_interval
                        task_info["interval_unit"] = "weeks"
                    else:
                        # Every week on several days is every day, limited to those days
                        task_info["interval"] = 1
                        task_info["interval_unit"] = "days"

            # MSFT_TaskMonthlyTrigger
            elif trigger_type == "MSFT_TaskMonthlyTrigger":
                months_count = trigger.get("months_count")
                if months_count and not rep_interval:
                    # Creation selects months with range(0, 12, interval) so the
                    # closest inverse is 12 / number of selected months
                    task_info["interval"] = max(1, round(12 / int(months_count)))
                    task_info["interval_unit"] = "months"

        # Monthly triggers may be reported as generic MSFT_TaskTrigger without
        # any schedule detail via CIM, fallback to parsing the exported task XML
        if task_info["interval_unit"] is None:
            months_match = re.search(
                r"<Months>(.*?)</Months>", raw_task.get("xml") or "", re.S
            )
            if months_match:
                months_count = len(re.findall(r"<\w+\s*/>", months_match.group(1)))
                if months_count:
                    task_info["interval"] = max(1, round(12 / months_count))
                    task_info["interval_unit"] = "months"

        tasks.append(task_info)
        logger.debug(f"Parsed task info: {task_info}")
    return tasks


def create_scheduled_task_windows(
    config_file: Path,
    task_type: str,
    object_type: str,
    object_name: str,
    user_credentials: Union[Tuple[str, str], bool],
    cli_executable_path: str,
    start_date_time: Optional[datetime.datetime] = None,
    interval: Optional[int] = None,
    interval_unit: Optional[str] = None,
    days: Optional[List[str]] = None,
    force: bool = True,
):
    logger.debug(f"Creating task {task_type} for {object_type} {object_name}")
    executable_dir = os.path.dirname(cli_executable_path)
    if "python" in sys.executable and not IS_COMPILED:
        runner = sys.executable
        task_args = f'"{cli_executable_path}" '
    else:
        runner = cli_executable_path
        task_args = ""
    temp_task_file = os.path.join(tempfile.gettempdir(), "npbackup_task.xml")

    task_name = _get_scheduled_task_name_windows(
        config_file, task_type, object_type, object_name
    )
    object_args = get_object_args(object_type, object_name)

    # Compute StartBoundary
    if start_date_time is not None:
        start_date = start_date_time.replace(microsecond=0).isoformat()
    else:
        start_date = datetime.datetime.now().replace(microsecond=0).isoformat()

    task_arg = get_task_args(task_type, force)
    task_args = (
        f'{task_args}-c "{str(config_file)}" {task_arg} --run-as-cli{object_args}'
    )

    # For minutes/hours intervals, use Repetition inside a trigger
    # For days/weeks/months, use the appropriate CalendarTrigger schedule
    use_repetition = interval is not None and interval_unit in ("minutes", "hours")

    if use_repetition:
        iso_interval = (
            f"PT{interval}M" if interval_unit == "minutes" else f"PT{interval}H"
        )
        repetition_xml = f"""<Repetition>
                <Interval>{iso_interval}</Interval>
                <Duration>P1D</Duration>
                <StopAtDurationEnd>false</StopAtDurationEnd>
            </Repetition>"""
    else:
        repetition_xml = ""

    if days and use_repetition:
        # Weekly schedule with intra-day repetition (e.g. every Sunday every 20 min)
        days_xml = "\n                ".join(f"<{day.capitalize()} />" for day in days)
        trigger = f"""<CalendarTrigger>
            {repetition_xml}
            <StartBoundary>{start_date}</StartBoundary>
            <Enabled>true</Enabled>
            <ScheduleByWeek>
                <DaysOfWeek>
                {days_xml}
                </DaysOfWeek>
                <WeeksInterval>1</WeeksInterval>
            </ScheduleByWeek>
            </CalendarTrigger>"""
    elif days:
        # Once on each day ticked: every day, or every N weeks, limited to those days
        # (every few days, or months, cannot be limited to some days)
        weeks_interval = interval if interval_unit == "weeks" else 1
        days_xml = "\n                ".join(f"<{day.capitalize()} />" for day in days)
        trigger = f"""<CalendarTrigger>
            <StartBoundary>{start_date}</StartBoundary>
            <Enabled>true</Enabled>
            <ScheduleByWeek>
                <DaysOfWeek>
                {days_xml}
                </DaysOfWeek>
                <WeeksInterval>{weeks_interval}</WeeksInterval>
            </ScheduleByWeek>
            </CalendarTrigger>"""
    elif use_repetition:
        # Repeat every N minutes/hours, every day
        # Not a TimeTrigger: it fires once, so its repetition, which lasts a day, stopped after it
        trigger = f"""<CalendarTrigger>
            {repetition_xml}
            <StartBoundary>{start_date}</StartBoundary>
            <Enabled>true</Enabled>
            <ScheduleByDay>
                <DaysInterval>1</DaysInterval>
            </ScheduleByDay>
            </CalendarTrigger>"""
    elif interval is not None and interval_unit == "days":
        # Every N days
        trigger = f"""<CalendarTrigger>
            <StartBoundary>{start_date}</StartBoundary>
            <Enabled>true</Enabled>
            <ScheduleByDay>
                <DaysInterval>{interval}</DaysInterval>
            </ScheduleByDay>
            </CalendarTrigger>"""
    elif interval is not None and interval_unit == "weeks":
        # Every N weeks on the start day's weekday
        ref_date = start_date_time if start_date_time else datetime.datetime.now()
        start_day = _WEEKDAY_NAMES_EN[ref_date.weekday()]
        trigger = f"""<CalendarTrigger>
            <StartBoundary>{start_date}</StartBoundary>
            <Enabled>true</Enabled>
            <ScheduleByWeek>
                <DaysOfWeek>
                <{start_day} />
                </DaysOfWeek>
                <WeeksInterval>{interval}</WeeksInterval>
            </ScheduleByWeek>
            </CalendarTrigger>"""
    elif interval is not None and interval_unit == "months":
        # Every N months on the start day's day-of-month
        all_months = [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ]
        selected_months = [all_months[i] for i in range(0, 12, interval)]
        months_xml = "".join(f"<{m} />" for m in selected_months)
        ref_date = start_date_time if start_date_time else datetime.datetime.now()
        trigger = f"""<CalendarTrigger>
            <StartBoundary>{start_date}</StartBoundary>
            <Enabled>true</Enabled>
            <ScheduleByMonth>
                <DaysOfMonth>
                    <Day>{ref_date.day}</Day>
                </DaysOfMonth>
                <Months>
                    {months_xml}
                </Months>
            </ScheduleByMonth>
            </CalendarTrigger>"""
    else:
        # Daily schedule (default fallback)
        trigger = f"""<CalendarTrigger>
            <StartBoundary>{start_date}</StartBoundary>
            <Enabled>true</Enabled>
            <ScheduleByDay>
                <DaysInterval>1</DaysInterval>
            </ScheduleByDay>
            </CalendarTrigger>"""

    SCHEDULED_TASK_FILE_CONTENT = f"""<?xml version="1.0" encoding="UTF-16"?>
    <Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
    <RegistrationInfo>
        <Date>2023-01-01T13:37:00.1234567</Date>
        <Author>{TASK_AUTHOR}</Author>
        <URI>\\{TASK_URI}</URI>
    </RegistrationInfo>
    <Triggers>
        {trigger}
    </Triggers>
    <Principals>
        <Principal id="Author">
        <UserId>S-1-5-18</UserId>
        <RunLevel>HighestAvailable</RunLevel>
        </Principal>
    </Principals>
    <Settings>
        <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
        <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
        <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
        <AllowHardTerminate>true</AllowHardTerminate>
        <StartWhenAvailable>true</StartWhenAvailable>
        <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
        <IdleSettings>
        <StopOnIdleEnd>true</StopOnIdleEnd>
        <RestartOnIdle>false</RestartOnIdle>
        </IdleSettings>
        <AllowStartOnDemand>true</AllowStartOnDemand>
        <Enabled>true</Enabled>
        <Hidden>false</Hidden>
        <RunOnlyIfIdle>false</RunOnlyIfIdle>
        <DisallowStartOnRemoteAppSession>false</DisallowStartOnRemoteAppSession>
        <UseUnifiedSchedulingEngine>true</UseUnifiedSchedulingEngine>
        <WakeToRun>false</WakeToRun>
        <ExecutionTimeLimit>P1D</ExecutionTimeLimit>
        <Priority>7</Priority>
    </Settings>
    <Actions Context="Author">
        <Exec>
        <Command>"{xml_escape(runner)}"</Command>
        <Arguments>{xml_escape(task_args)}</Arguments>
        <WorkingDirectory>{xml_escape(executable_dir)}</WorkingDirectory>
        </Exec>
    </Actions>
    </Task>"""
    # Write the task XML as UTF-8 with BOM so PowerShell 5.1 Get-Content
    # decodes it correctly (BOM-less files would be read as ANSI and mangle
    # non-ASCII paths). The declaration keeps UTF-16 since Register-ScheduledTask
    # ultimately consumes the content as a native UTF-16 string
    try:
        with open(temp_task_file, "w", encoding="utf-8-sig") as file_handle:
            file_handle.write(SCHEDULED_TASK_FILE_CONTENT)
    except OSError as exc:
        logger.error(
            f"Could not create temporary scheduled task file {temp_task_file}: {exc}"
        )
        return False

    # Register task from XML
    logger.info("Creating scheduled task {}".format(task_name))

    if isinstance(user_credentials, tuple) and len(user_credentials) == 2:
        logger.info(f"Registering task as user {user_credentials[0]}")
        # NPF-SEC-00017: Credentials are passed as base64 encoded variables so
        # they never appear as plaintext literals nor depend on quoting
        credentials_ps = "$taskUser = {}\n$taskPassword = {}".format(
            _ps_b64_literal(user_credentials[0]),
            _ps_b64_literal(user_credentials[1]),
        )
        user_arg = "-User $taskUser -Password $taskPassword"
    else:
        logger.info("Registering task to run as SYSTEM user")
        credentials_ps = ""
        user_arg = "-User 'SYSTEM'"

    ps_script = """{}
$taskName = {}
$taskXml = Get-Content -LiteralPath ({}) -Raw
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
Register-ScheduledTask -TaskName $taskName -Xml $taskXml {}
""".format(
        credentials_ps,
        _ps_b64_literal(task_name),
        _ps_b64_literal(temp_task_file),
        user_arg,
    )

    try:
        ps_runner = PowerShellRunner()
        ps_runner.identifier_string = "npbackup_register_task"
        ps_runner.elevate_message = (
            f"Running elevated {SHORT_PRODUCT_NAME} task registration"
        )
        if _DEBUG:
            ps_runner.interactive = True
        exit_code, output = ps_runner.run_script(ps_script, elevated=True)
        if exit_code != 0:
            # NPF-SEC-00017: Never log the script content since it may contain
            # credentials, and redact the password from any output
            if (
                isinstance(user_credentials, tuple)
                and len(user_credentials) == 2
                and user_credentials[1]
            ):
                output = str(output).replace(str(user_credentials[1]), "***")
            logger.error(
                f"Could not create new task {task_name}: exit_code {exit_code}: {output}"
            )
            return False
    except OSError as exc:
        logger.error(f"Could not create new task: {exc}")
        return False
    # NPF-SEC-00017: Remove the temporary task file even if registration failed, since it may contain credentials
    finally:
        try:
            os.remove(temp_task_file)
        except OSError as exc:
            logger.warning(
                "Could not remove temporary task file {}: {}".format(
                    temp_task_file, exc
                )
            )
    logger.info("Scheduled task created.")
    return True


def _delete_scheduled_task_windows(
    config_file: Path,
    task_type: str,
    object_type: str,
    object_name: str,
):
    task_name = _get_scheduled_task_name_windows(
        config_file, task_type, object_type, object_name
    )

    ps_cmd = "Unregister-ScheduledTask -TaskName ({}) -Confirm:$false -ErrorAction SilentlyContinue".format(
        _ps_b64_literal(task_name)
    )
    try:
        ps_runner = PowerShellRunner()
        ps_runner.identifier_string = "npbackup_delete_task"
        ps_runner.elevate_message = (
            f"Running elevated {SHORT_PRODUCT_NAME} task deletion"
        )
        exit_code, output = ps_runner.run_script(
            ps_cmd, elevated=True, valid_exit_codes=[0, 1]
        )
        if not exit_code in [0, 1]:
            logger.error(f"Cannot delete scheduled task {task_name}: {output}")
            return False
    except OSError as exc:
        logger.error(f"Could not run PowerShell script: {exc}")
        return False
    return True


if __name__ == "__main__":
    logger.setLevel("INFO")
    logger.addHandler(logging.StreamHandler())
    # Example usage
    config_file = Path("npbackup-test.conf")
    full_config = npbackup.configuration.get_default_config()
    task_type = "backup"
    object_type = "repos"
    object_name = "default"
    print(read_existing_scheduled_tasks(config_file, full_config))
    result = create_scheduled_task(
        config_file,
        task_type,
        object_type,
        object_name,
        user_credentials=False,
        interval=60,
        interval_unit="minutes",
    )
    print(f"Task creation result: {result}")
    result = delete_scheduled_task(config_file, task_type, object_type, object_name)
    print(f"Delete scheduled task result: {result}")

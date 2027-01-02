"""Main sync application."""

import argparse
import getpass
import json
import logging
import os
import sys
from datetime import datetime

from dotenv import dotenv_values, load_dotenv, set_key
from filelock import FileLock, Timeout

from . import __version__, paths
from .fit_encoder import FitEncoder
from .garmin_client import GarminClient, GarminException
from .withings_client import WithingsClient, WithingsException


class _MaxLevelFilter(logging.Filter):
    """Filter that only allows records below a given level through."""

    def __init__(self, max_level: int):
        super().__init__()
        self.max_level = max_level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < self.max_level


def setup_logging(verbose: bool = False):
    """Setup logging configuration."""
    logs_dir = str(paths.log_dir())

    # Configure logging level
    level = logging.DEBUG if verbose else logging.INFO

    # Create timestamp for unique log file per execution
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_filename = os.path.join(logs_dir, f"withings_sync_{timestamp}.log")

    # Routine output (DEBUG/INFO) goes to stdout; WARNING and above go to
    # stderr. This keeps stderr clean on successful runs, which matters for
    # cron wrappers like cronic that treat any stderr output as a failure.
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.addFilter(_MaxLevelFilter(logging.WARNING))

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)

    # Simple logging configuration
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            stdout_handler,
            stderr_handler,
            logging.FileHandler(log_filename, encoding="utf-8"),  # File output
        ],
        force=True,  # Override any existing configuration
    )

    # Log the configuration
    logging.debug(f"Log file: {log_filename}")
    if verbose:
        logging.debug("Verbose logging enabled")


def load_env_file(env_file: str = ".env"):
    """Load environment variables from .env file.

    Real environment variables always take precedence over .env file
    values (override=False) - deployment/CI environments that export
    these explicitly shouldn't have them silently overridden by a
    stray .env file.
    """
    loaded = load_dotenv(dotenv_path=env_file, override=False)
    if loaded:
        logging.debug(f"Loaded environment file: {env_file}")
    else:
        logging.debug(f"Environment file '{env_file}' not found.")


def _prompt_with_default(prompt: str, current: str | None) -> str:
    """Prompt for a value, showing the current one (if any) as the default."""
    suffix = f" [{current}]" if current else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or current or ""


def _prompt_secret_with_default(prompt: str, current: str | None) -> str:
    """Prompt for a secret value (not echoed), keeping the current on blank input."""
    suffix = " (leave blank to keep current)" if current else ""
    value = getpass.getpass(f"{prompt}{suffix}: ").strip()
    return value or current or ""


def edit_config() -> int:
    """Interactively prompt for credentials and save them to the resolved
    config file (see paths.resolve_env_file()), for users who'd rather not
    hand-edit it - notably the `uvx withings2garmin` no-checkout flow, where
    there's no repo to find sample/.env.example in."""
    env_path = str(paths.resolve_env_file())
    current = dotenv_values(env_path) if os.path.exists(env_path) else {}

    print(f"Configuring {env_path}\n")

    username = _prompt_with_default(
        "Garmin username/email", current.get("GARMIN_USERNAME")
    )
    while not username:
        print("Garmin username is required.")
        username = _prompt_with_default(
            "Garmin username/email", current.get("GARMIN_USERNAME")
        )

    password = _prompt_secret_with_default(
        "Garmin password", current.get("GARMIN_PASSWORD")
    )
    while not password:
        print("Garmin password is required.")
        password = _prompt_secret_with_default(
            "Garmin password", current.get("GARMIN_PASSWORD")
        )

    to_write = {"GARMIN_USERNAME": username, "GARMIN_PASSWORD": password}

    configure_withings = (
        input(
            "\nConfigure a custom Withings API app instead of the shared "
            "default? [y/N]: "
        )
        .strip()
        .lower()
    )
    if configure_withings == "y":
        client_id = _prompt_with_default(
            "Withings client ID", current.get("WITHINGS_CLIENT_ID")
        )
        client_secret = _prompt_secret_with_default(
            "Withings client secret", current.get("WITHINGS_CLIENT_SECRET")
        )
        callback_url = _prompt_with_default(
            "Withings callback URL", current.get("WITHINGS_CALLBACK_URL")
        )
        for key, value in (
            ("WITHINGS_CLIENT_ID", client_id),
            ("WITHINGS_CLIENT_SECRET", client_secret),
            ("WITHINGS_CALLBACK_URL", callback_url),
        ):
            if value:
                to_write[key] = value

    for key, value in to_write.items():
        set_key(env_path, key, value)

    if os.name != "nt":
        os.chmod(env_path, 0o600)

    print(f"\nSaved configuration to {env_path}")
    return 0


def show_paths() -> int:
    """Print the resolved config/state/log paths, for users who want to
    know where withings2garmin reads from and writes to."""
    rows = [
        ("Config file", paths.resolve_env_file()),
        ("Config dir", paths.config_dir()),
        ("Data dir", paths.data_dir()),
        ("Log dir", paths.log_dir()),
        ("Withings tokens", paths.withings_tokens_file()),
        ("Garmin session dir", paths.garmin_session_dir()),
        ("Sync lock file", paths.sync_lock_file()),
    ]
    label_width = max(len(label) for label, _ in rows)
    for label, path in rows:
        print(f"{label + ':':<{label_width + 1}}  {path}")
    return 0


def _has_weight(data: dict) -> bool:
    return "weight" in data


def _has_blood_pressure(data: dict) -> bool:
    return "systolic_bp" in data and "diastolic_bp" in data


def convert_to_fit(measurements: list[dict], height: float | None = None) -> bytes:
    """Convert measurements to FIT file format."""
    encoder = FitEncoder()
    encoder.write_file_id()

    for measurement in measurements:
        timestamp = measurement["timestamp"]
        data = measurement["measurements"]

        # Write device info for each measurement
        encoder.write_device_info(timestamp)

        # Write weight data if available
        if _has_weight(data):
            bmi = None
            if height:
                # BMI = weight (kg) / height (m)^2. Credit: eitanbehar's fork
                # (https://github.com/eitanbehar/Withings2Garmin), which computes
                # BMI from a Garmin height lookup; here we reuse the height
                # already fetched from Withings instead of an extra API call.
                bmi = data["weight"] / (height**2)

            encoder.write_weight_measurement(
                timestamp=timestamp,
                weight=data.get("weight"),
                fat_percentage=data.get("fat_ratio"),
                muscle_mass=data.get("muscle_mass"),
                bone_mass=data.get("bone_mass"),
                body_water=data.get("hydration"),
                bmi=bmi,
            )

        # Write blood pressure data if available
        if _has_blood_pressure(data):
            encoder.write_blood_pressure(
                timestamp=timestamp,
                systolic=int(data["systolic_bp"]),
                diastolic=int(data["diastolic_bp"]),
                heart_rate=(
                    int(data.get("heart_rate", 0)) if data.get("heart_rate") else None
                ),
            )

    return encoder.finalize()


def _extract_latest_height(measurements: list[dict]) -> float | None:
    """Find the most recent height reading already present in fetched measurements."""
    latest_height = None
    latest_timestamp = None

    for entry in measurements:
        height = entry["measurements"].get("height")
        if height is None:
            continue
        if latest_timestamp is None or entry["timestamp"] > latest_timestamp:
            latest_height = height
            latest_timestamp = entry["timestamp"]

    return latest_height


def _classify_for_garmin_upload(
    measurements: list[dict],
    withings: WithingsClient,
    garmin: GarminClient,
    start_date: datetime,
    end_date: datetime,
    force: bool,
) -> tuple[list[dict], list[dict]]:
    """Split measurements into (already_on_garmin, to_upload) for a sync.

    already_on_garmin: determined to already exist on Garmin (locally
    tracked, or found via a live existence check) - not re-uploaded, but
    still worth recording locally so future runs skip the live check too.
    to_upload: measurements that should actually be uploaded, without the
    weight or blood pressure that Garmin already has.
    """
    if force:
        return [], list(measurements)

    candidates = withings.filter_unsynced(measurements)
    if not candidates:
        return [], []

    # A measurement that reached Withings late can predate the window.
    start_date = min(start_date, *(m["timestamp"] for m in candidates))
    existing_weight_ts = garmin.get_existing_weight_timestamps(start_date, end_date)
    existing_bp_ts = garmin.get_existing_blood_pressure_timestamps(start_date, end_date)

    already_on_garmin = []
    to_upload = []
    for m in candidates:
        data = m["measurements"]
        on_garmin = set()
        if _has_weight(data) and m["timestamp"] in existing_weight_ts:
            on_garmin.add("weight")
        if _has_blood_pressure(data) and m["timestamp"] in existing_bp_ts:
            on_garmin.update(("systolic_bp", "diastolic_bp"))

        missing = {k: v for k, v in data.items() if k not in on_garmin}
        if on_garmin and not (_has_weight(missing) or _has_blood_pressure(missing)):
            already_on_garmin.append(m)
        else:
            to_upload.append({**m, "measurements": missing})

    return already_on_garmin, to_upload


def save_measurements_json(measurements: list[dict], filename: str):
    """Save measurements to JSON file."""
    # Convert datetime objects to strings for JSON serialization
    serializable_data = []
    for measurement in measurements:
        data = measurement.copy()
        data["timestamp"] = data["timestamp"].isoformat()
        serializable_data.append(data)

    with open(filename, "w") as f:
        json.dump(serializable_data, f, indent=2)

    logging.getLogger(__name__).info(
        f"Saved {len(measurements)} measurements to {filename}"
    )


def sync(
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    garmin: bool = False,
    dry_run: bool = False,
    force: bool = False,
    output_json: str | None = None,
    output_fit: str | None = None,
) -> None:
    """Run a sync from Python, raising on errors.

    Credentials and paths come from the same environment variables as the
    command line; no .env file is loaded and logging is left to the caller.
    Dates are YYYY-MM-DD.
    """
    _sync_with_lock(argparse.Namespace(**locals()))


def _sync_with_lock(args):
    """Wrapped in a file lock so two concurrent invocations (e.g. an
    overlapping cron run) can't race on last_sync/tokens state - one waits
    up to 5s for the other to finish, then gives up rather than proceeding
    unsafely.
    """
    with FileLock(str(paths.sync_lock_file()), timeout=5):
        return _sync_data_locked(args, logging.getLogger(__name__))


def sync_data(args):
    """Run a sync for the command line, turning errors into an exit status."""
    logger = logging.getLogger(__name__)

    try:
        return _sync_with_lock(args)
    except Timeout:
        logger.error("Another sync is already running; aborting")
        return 1
    except WithingsException as e:
        logger.error(f"Withings error: {e}")
        return 1
    except GarminException as e:
        logger.error(f"Garmin error: {e}")
        return 1
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=args.verbose)
        return 1


def _date_range(args, withings: WithingsClient) -> tuple[datetime, datetime]:
    """The requested window, defaulting to since the last sync until now."""
    if args.from_date:
        start_date = datetime.strptime(args.from_date, "%Y-%m-%d")
    else:
        # Use last sync date or default to 7 days ago
        last_sync = withings.get_last_sync()
        start_date = datetime.fromtimestamp(last_sync)

    if args.to_date:
        end_date = datetime.strptime(args.to_date, "%Y-%m-%d")
    else:
        end_date = datetime.now()

    return start_date, end_date


def _upload_to_garmin(
    args,
    withings: WithingsClient,
    garmin: GarminClient,
    measurements: list[dict],
    height: float | None,
    start_date: datetime,
    end_date: datetime,
    next_sync: int | None,
) -> None:
    """Upload whatever Garmin doesn't have yet, and record the progress.

    next_sync: where the next automatic run resumes, None to leave it as is.
    """
    logger = logging.getLogger(__name__)

    already_on_garmin, to_upload = _classify_for_garmin_upload(
        measurements, withings, garmin, start_date, end_date, args.force
    )

    if already_on_garmin:
        logger.info(
            f"{len(already_on_garmin)} measurement(s) already present "
            "on Garmin; skipping"
        )
        if not args.dry_run:
            withings.mark_synced(already_on_garmin)

    if not to_upload:
        logger.info("Nothing new to upload to Garmin")
    elif args.dry_run:
        logger.info(
            f"[dry-run] Would upload {len(to_upload)} measurement(s) to Garmin Connect"
        )
    else:
        fit_data = convert_to_fit(to_upload, height)
        logger.info(f"Uploading {len(to_upload)} measurement(s) to Garmin Connect...")
        if not garmin.upload_file(fit_data):
            raise GarminException("Failed to upload to Garmin Connect")
        logger.info("Successfully uploaded to Garmin Connect")
        withings.mark_synced(to_upload)

    # Advance the cursor whenever the window was fully handled,
    # including when there was nothing new to upload, so an
    # already-fully-synced window doesn't get re-fetched and re-checked
    # against Garmin on every run. A failed upload raises above, so it
    # retries next time. A dry run must not mutate any state.
    if next_sync is not None and not args.dry_run:
        withings.set_last_sync(next_sync)


def _fetch_measurements(
    args, withings: WithingsClient, start_date: datetime, end_date: datetime
) -> tuple[list[dict], int | None]:
    """The measurements to sync, and where the next automatic run resumes.

    The latter is None for a -f or -t run, which may leave measurements
    outside its window unhandled.
    """
    if args.from_date:
        return withings.get_measurements(start_date, end_date), None

    measurements, next_sync = withings.get_measurements_updated_since(start_date)
    if args.to_date:
        return [m for m in measurements if m["timestamp"] <= end_date], None
    return measurements, next_sync


def _sync_data_locked(args, logger):
    """The actual sync logic, called with the sync lock already held."""
    # Initialize clients
    logger.debug("Initializing Withings client...")
    withings = WithingsClient()

    garmin = None
    if args.garmin:
        logger.debug("Initializing Garmin client...")
        garmin = GarminClient()

    start_date, end_date = _date_range(args, withings)

    logger.info(f"Syncing data from {start_date.date()} to {end_date.date()}")

    # Get measurements
    measurements, next_sync = _fetch_measurements(args, withings, start_date, end_date)

    if not measurements:
        logger.info("No measurements found for the specified period")
        return

    logger.info(f"Found {len(measurements)} measurements")

    # Get height for BMI calculation - reuse it if already present in the
    # fetched measurements (avoids an extra Withings API call), otherwise
    # fall back to a dedicated height lookup. A failure there shouldn't
    # abort the whole sync (BMI is auxiliary), but must be logged rather
    # than silently treated the same as "no height on file".
    height = _extract_latest_height(measurements)
    if height is None:
        try:
            height = withings.get_height()
        except WithingsException as e:
            logger.warning(f"Could not fetch height for BMI calculation: {e}")
    if height:
        logger.debug(f"User height: {height:.2f} m")

    # Save to JSON if requested
    if args.output_json:
        save_measurements_json(measurements, args.output_json)

    # Save FIT file if requested - the full fetched range, not filtered
    # by dedup below: this is an explicit export request, not "what's
    # new for Garmin", so it can legitimately differ from what actually
    # gets uploaded.
    if args.output_fit:
        fit_data = convert_to_fit(measurements, height)
        with open(args.output_fit, "wb") as f:
            f.write(fit_data)
        logger.info(f"Saved FIT file to {args.output_fit}")

    if args.garmin:
        assert garmin is not None  # constructed above whenever args.garmin
        _upload_to_garmin(
            args,
            withings,
            garmin,
            measurements,
            height,
            start_date,
            end_date,
            next_sync,
        )

    logger.info("Sync completed successfully")
    return 0


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Withings to Garmin sync tool")

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "-f",
        dest="from_date",
        help="Start date (YYYY-MM-DD). If not specified, uses last sync date",
    )
    parser.add_argument(
        "-t", dest="to_date", help="End date (YYYY-MM-DD). If not specified, uses today"
    )
    parser.add_argument(
        "--garmin", action="store_true", help="Enable Garmin Connect sync"
    )
    parser.add_argument("--output-json", help="Output measurements to JSON file")
    parser.add_argument("--output-fit", help="Save FIT file to specified path")

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Show what would be synced to Garmin without uploading or "
            "changing any state"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass duplicate checks and upload all fetched measurements to Garmin",
    )

    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Enable verbose logging"
    )
    parser.add_argument(
        "--edit-config",
        action="store_true",
        help=(
            "Interactively enter Garmin/Withings credentials and save them "
            "to the resolved config file, then exit"
        ),
    )
    parser.add_argument(
        "--show-paths",
        action="store_true",
        help="Print resolved config/state/log file and directory paths, then exit",
    )

    args = parser.parse_args()

    if args.edit_config:
        return edit_config()

    if args.show_paths:
        return show_paths()

    # Must run before setup_logging(): .env can set WITHINGS2GARMIN_LOG_DIR,
    # which setup_logging() -> paths.log_dir() reads from os.environ.
    load_env_file(str(paths.resolve_env_file()))
    setup_logging(args.verbose)

    return sync_data(args)


if __name__ == "__main__":
    exit(main())

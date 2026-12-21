
import os
import re
import json
import time
import yaml
import copy
import hashlib
import logging
import requests

from pathlib import Path
from datetime import datetime
from netmiko import ConnectHandler


# ============================================================
# CONFIGURATION
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

BACKUP_DIR = BASE_DIR / "backup"
PASTE_DIR = BASE_DIR / "paste_ready"
STATE_DIR = BASE_DIR / "state"
LOG_DIR = BASE_DIR / "logs"

STATE_FILE = STATE_DIR / "backup_state.json"
CONNECTIONS_FILE = BASE_DIR / "connections.yaml"

MAX_VERSIONS = 12
RETRY_COUNT = 2
RETRY_DELAY = 5

# Discord webhook. Leave empty to disable Discord notifications.
DISCORD_WEBHOOK_URL = ""

# Ruckus ICX default device type
DEFAULT_DEVICE_TYPE = "ruckus_fastiron_telnet"


# ============================================================
# DIRECTORY AND LOGGING
# ============================================================

for directory in [
    BACKUP_DIR,
    PASTE_DIR,
    STATE_DIR,
    LOG_DIR
]:
    directory.mkdir(parents=True, exist_ok=True)


logging.basicConfig(
    filename=LOG_DIR / "backup.log",
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    encoding="utf-8"
)

logger = logging.getLogger(__name__)


# ============================================================
# GENERAL HELPERS
# ============================================================

def safe_filename(value):
    """
    Convert a value into a safe filename.
    """
    value = str(value).strip()
    value = re.sub(r'[\\/:*?"<>|]', "_", value)
    value = re.sub(r"\s+", "_", value)
    return value.strip("._")


def normalize_config(config):
    """
    Normalize line endings only.

    Do not remove spaces, commands or comments.
    The hash must represent the entire running-config.
    """
    return config.replace("\r\n", "\n").replace("\r", "\n")


def calculate_hash(config):
    normalized = normalize_config(config)
    return hashlib.sha256(
        normalized.encode("utf-8")
    ).hexdigest()


def atomic_write_text(path, content):
    """
    Write a file atomically.
    """
    path = Path(path)
    temp_path = path.with_name(path.name + ".tmp")

    try:
        temp_path.write_text(
            content,
            encoding="utf-8",
            newline=""
        )

        os.replace(temp_path, path)

    finally:
        if temp_path.exists():
            temp_path.unlink()


def atomic_write_json(path, data):
    """
    Save JSON state atomically.
    """
    content = json.dumps(
        data,
        indent=4,
        ensure_ascii=False
    )

    atomic_write_text(path, content)


# ============================================================
# STATE MANAGEMENT
# ============================================================

def load_state():
    """
    Load backup history.

    If the state file is corrupted, stop instead of
    silently resetting the backup history.
    """
    if not STATE_FILE.exists():
        return {
            "switches": {}
        }

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            state = json.load(file)

        if not isinstance(state, dict):
            raise ValueError("Invalid state format")

        if not isinstance(state.get("switches"), dict):
            raise ValueError("Missing switches section")

        return state

    except Exception as error:
        logger.exception("Cannot load state file")
        raise RuntimeError(
            f"State file is invalid: {error}"
        )


def save_state(state):
    atomic_write_json(STATE_FILE, state)


def switch_key(name, ip):
    return f"{name}|{ip}"


# ============================================================
# CONNECTION CONFIGURATION
# ============================================================

def load_connections():
    if not CONNECTIONS_FILE.exists():
        raise FileNotFoundError(
            f"Cannot find {CONNECTIONS_FILE}"
        )

    with open(
        CONNECTIONS_FILE,
        "r",
        encoding="utf-8"
    ) as file:
        data = yaml.safe_load(file) or {}

    connections = data.get("connections", [])

    if not isinstance(connections, list):
        raise ValueError(
            "connections.yaml must contain a connections list"
        )

    return connections


def build_device_parameters(item):
    """
    Build Netmiko parameters.
    Do not pass custom fields such as name or ip aliases.
    """
    name = item.get("name") or item.get("switch_name")
    ip = item.get("ip") or item.get("host")

    if not name or not ip:
        raise ValueError(
            "Each connection requires name and ip"
        )

    params = {
        "device_type": item.get(
            "device_type",
            DEFAULT_DEVICE_TYPE
        ),
        "host": ip,
        "username": item["username"],
        "password": item["password"],
        "port": int(item.get("port", 23)),
        "timeout": int(item.get("timeout", 30)),
        "conn_timeout": int(item.get("conn_timeout", 30)),
        "fast_cli": False,
    }

    optional_fields = [
        "secret",
        "auth_timeout",
        "banner_timeout",
        "global_delay_factor",
    ]

    for field in optional_fields:
        if field in item:
            params[field] = item[field]

    return name, ip, params


# ============================================================
# SWITCH CONFIGURATION
# ============================================================

def get_model(connection):
    """
    Detect Ruckus switch model from show version.
    """
    output = connection.send_command(
        "show version",
        read_timeout=30
    )

    patterns = [
        r"\b(ICX\d{4}[A-Z0-9-]*)\b",
        r"\b(FastIron)\b"
    ]

    for pattern in patterns:
        match = re.search(
            pattern,
            output,
            re.IGNORECASE
        )

        if match:
            return safe_filename(match.group(1))

    return "Ruckus"


def get_running_config(connection):
    """
    Retrieve the entire running configuration.
    """
    connection.send_command("skip-page-display")

    output = connection.send_command(
        "show running-config",
        read_timeout=120,
        strip_prompt=True,
        strip_command=True
    )

    if not output or not output.strip():
        raise RuntimeError(
            "Empty running-config returned by switch"
        )

    return output.rstrip() + "\n"


# ============================================================
# PASTE-READY CONFIGURATION
# ============================================================

def prepare_for_paste(config):
    """
    Prepare configuration for manual restoration.

    Removes:
    - Current configuration:
    - ver ...
    - !
    - blank lines
    - existing configure terminal
    - existing end
    - stack unit / module / stack-port declarations

    Preserves other configuration commands and their order.
    """

    output_lines = []

    for raw_line in normalize_config(config).splitlines():

        line = raw_line.strip()

        if not line:
            continue

        # Remove configuration header
        if line.lower().startswith("current configuration:"):
            continue

        # Remove firmware version
        if re.match(r"^ver(?:sion)?\s+", line, re.IGNORECASE):
            continue

        # Remove separator/comment lines
        if line == "!":
            continue

        # Remove existing terminal commands
        if line.lower() in [
            "configure terminal",
            "end",
            "exit"
        ]:
            continue

        # Remove stack hardware declarations
        if re.match(r"^stack\s+unit\s+\d+", line, re.IGNORECASE):
            continue

        if re.match(r"^module\s+\d+\s+", line, re.IGNORECASE):
            continue

        if re.match(r"^stack-port\s+", line, re.IGNORECASE):
            continue

        output_lines.append(line)

    result = [
        "configure terminal",
        *output_lines,
        "end"
    ]

    return "\n".join(result) + "\n"


# ============================================================
# OLD BACKUP MIGRATION
# ============================================================

def find_old_backup_files(name, ip):
    """
    Find old backups in both:
        backup/<date>/...
        backup/...

    Supports the old naming format:
        MODEL_NAME_IP.txt

    Also supports timestamped files:
        MODEL_NAME_IP_TIMESTAMP.txt
    """

    safe_name = safe_filename(name)
    safe_ip = safe_filename(ip)

    candidates = []

    for path in BACKUP_DIR.rglob("*.txt"):

        if not path.is_file():
            continue

        if path.name.endswith(".tmp"):
            continue

        stem = path.stem

        expected_middle = f"_{safe_name}_{safe_ip}"

        if expected_middle not in stem:
            continue

        candidates.append(path)

    # Oldest first
    candidates.sort(
        key=lambda path: path.stat().st_mtime
    )

    return candidates


def find_matching_old_paste(backup_path, name):
    """
    Find the corresponding paste-ready file.

    Supports:
        paste_ready/<date>/<name>.txt
        paste_ready/<name>.txt
        paste_ready/<name>_<timestamp>.txt
    """

    safe_name = safe_filename(name)

    relative_parent = backup_path.parent.relative_to(
        BACKUP_DIR
    )

    expected_old_name = f"{safe_name}.txt"

    possible_paths = [
        PASTE_DIR / relative_parent / expected_old_name,
        PASTE_DIR / expected_old_name,
    ]

    # Try matching timestamped paste-ready file
    timestamp_match = re.search(
        r"_(\d{4}-\d{2}-\d{2}_\d{6}(?:_\d+)?)$",
        backup_path.stem
    )

    if timestamp_match:
        timestamp = timestamp_match.group(1)

        possible_paths.append(
            PASTE_DIR / f"{safe_name}_{timestamp}.txt"
        )

    for path in possible_paths:
        if path.is_file():
            return path

    return None


def bootstrap_existing_backups(connections, state):
    """
    Import existing backup files into the state file.

    This prevents creating unnecessary new backups
    immediately after upgrading the script.
    """

    changed = False

    for item in connections:

        name = item.get("name") or item.get("switch_name")
        ip = item.get("ip") or item.get("host")

        if not name or not ip:
            continue

        key = switch_key(name, ip)

        if key in state["switches"]:
            continue

        old_files = find_old_backup_files(name, ip)

        if not old_files:
            continue

        history = []

        for path in old_files:

            try:
                content = path.read_text(
                    encoding="utf-8",
                    errors="replace"
                )

                file_timestamp = datetime.fromtimestamp(
                    path.stat().st_mtime
                ).strftime("%Y-%m-%d_%H%M%S")

                paste_path = find_matching_old_paste(
                    path,
                    name
                )

                history.append({
                    "timestamp": file_timestamp,
                    "backup": str(path.relative_to(BASE_DIR)),
                    "paste_ready": (
                        str(paste_path.relative_to(BASE_DIR))
                        if paste_path else None
                    ),
                    "hash": calculate_hash(content)
                })

            except Exception:
                logger.exception(
                    "Cannot import old backup: %s",
                    path
                )

        if not history:
            continue

        history.sort(
            key=lambda entry: entry["timestamp"]
        )

        # Keep only the latest 12 imported versions
        history = history[-MAX_VERSIONS:]

        latest = history[-1]

        state["switches"][key] = {
            "name": name,
            "ip": ip,
            "last_hash": latest["hash"],
            "history": history
        }

        changed = True

        logger.info(
            "Imported %s old backup versions for %s",
            len(history),
            name
        )

    if changed:
        save_state(state)

    return state


# ============================================================
# RETENTION MANAGEMENT
# ============================================================

def cleanup_history(history):
    """
    Delete versions older than the latest 12.
    """

    if len(history) <= MAX_VERSIONS:
        return history

    expired = history[:-MAX_VERSIONS]
    retained = history[-MAX_VERSIONS:]

    for entry in expired:

        for field in ["backup", "paste_ready"]:

            relative_path = entry.get(field)

            if not relative_path:
                continue

            path = BASE_DIR / relative_path

            try:
                if path.is_file():
                    path.unlink()

                    logger.info(
                        "Deleted expired file: %s",
                        path
                    )

            except Exception:
                logger.exception(
                    "Cannot delete expired file: %s",
                    path
                )

    return retained


# ============================================================
# BACKUP PROCESS
# ============================================================

def backup_switch(item, state):
    """
    Backup one switch.

    A new version is created only when the complete
    running-config hash changes.
    """

    name, ip, params = build_device_parameters(item)

    key = switch_key(name, ip)

    safe_name = safe_filename(name)
    safe_ip = safe_filename(ip)

    connection = None

    pending_backup = None
    pending_paste = None
    state_committed = False

    for attempt in range(1, RETRY_COUNT + 1):

        pending_backup = None
        pending_paste = None
        state_committed = False

        try:
            logger.info(
                "Connecting to %s (%s), attempt %s",
                name,
                ip,
                attempt
            )

            connection = ConnectHandler(**params)

            model = get_model(connection)

            running_config = get_running_config(
                connection
            )

            current_hash = calculate_hash(
                running_config
            )

            # Initialize switch state if it does not exist
            if key not in state["switches"]:

                state["switches"][key] = {
                    "name": name,
                    "ip": ip,
                    "last_hash": None,
                    "history": []
                }

            current_entry = state["switches"][key]

            previous_hash = current_entry.get(
                "last_hash"
            )

            # ------------------------------------------------
            # NO CHANGE
            # ------------------------------------------------

            if previous_hash == current_hash:

                logger.info(
                    "UNCHANGED | %s | %s",
                    name,
                    ip
                )

                return {
                    "status": "UNCHANGED",
                    "name": name,
                    "ip": ip,
                    "message": "Configuration unchanged"
                }

            # ------------------------------------------------
            # CONFIGURATION CHANGED
            # ------------------------------------------------

            timestamp = datetime.now().strftime(
                "%Y-%m-%d_%H%M%S_%f"
            )

            backup_filename = (
                f"{model}_{safe_name}_{safe_ip}_{timestamp}.txt"
            )

            paste_filename = (
                f"{safe_name}_{timestamp}.txt"
            )

            pending_backup = BACKUP_DIR / backup_filename
            pending_paste = PASTE_DIR / paste_filename

            paste_config = prepare_for_paste(
                running_config
            )

            # Write both files
            atomic_write_text(
                pending_backup,
                running_config
            )

            atomic_write_text(
                pending_paste,
                paste_config
            )

            # ------------------------------------------------
            # PREPARE NEW STATE
            # ------------------------------------------------

            new_state = copy.deepcopy(state)

            new_entry = new_state["switches"][key]

            history = new_entry.get("history", [])

            history.append({
                "timestamp": timestamp,
                "backup": str(
                    pending_backup.relative_to(BASE_DIR)
                ),
                "paste_ready": str(
                    pending_paste.relative_to(BASE_DIR)
                ),
                "hash": current_hash
            })

            new_entry["last_hash"] = current_hash
            new_entry["history"] = history

            # Save state before deleting old files
            save_state(new_state)

            # Commit in-memory state only after save succeeds
            state.clear()
            state.update(new_state)

            state_committed = True

            logger.info(
                "CHANGED | %s | %s | %s",
                name,
                ip,
                backup_filename
            )

            # ------------------------------------------------
            # RETENTION
            # ------------------------------------------------

            retained_history = cleanup_history(
                new_entry["history"]
            )

            new_entry["history"] = retained_history

            # Save updated history after retention
            save_state(state)

            return {
                "status": "CHANGED",
                "name": name,
                "ip": ip,
                "message": (
                    f"New backup created: {backup_filename}"
                )
            }

        except Exception as error:

            logger.exception(
                "Backup failed for %s (%s)",
                name,
                ip
            )

            # Remove partial files if state was not committed
            if not state_committed:

                for path in [
                    pending_backup,
                    pending_paste
                ]:

                    try:
                        if path and path.exists():
                            path.unlink()

                    except Exception:
                        logger.exception(
                            "Cannot remove partial file: %s",
                            path
                        )

            if attempt < RETRY_COUNT:

                logger.warning(
                    "Retrying %s in %s seconds",
                    name,
                    RETRY_DELAY
                )

                time.sleep(RETRY_DELAY)

            else:

                return {
                    "status": "FAILED",
                    "name": name,
                    "ip": ip,
                    "message": str(error)
                }

        finally:

            if connection:

                try:
                    connection.disconnect()

                except Exception:
                    pass

                connection = None

    return {
        "status": "FAILED",
        "name": name,
        "ip": ip,
        "message": "Unknown backup error"
    }


# ============================================================
# DISCORD NOTIFICATION
# ============================================================

def send_discord_report(results):

    if not DISCORD_WEBHOOK_URL:
        return

    changed = [
        result for result in results
        if result["status"] == "CHANGED"
    ]

    unchanged = [
        result for result in results
        if result["status"] == "UNCHANGED"
    ]

    failed = [
        result for result in results
        if result["status"] == "FAILED"
    ]

    lines = [
        "**Ruckus ICX Backup Report**",
        f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"CHANGED: {len(changed)}",
        f"UNCHANGED: {len(unchanged)}",
        f"FAILED: {len(failed)}",
        "",
    ]

    if changed:
        lines.append("**Changed switches:**")

        for result in changed:
            lines.append(
                f"• {result['name']} ({result['ip']})"
            )

    if failed:
        lines.append("")
        lines.append("**Failed switches:**")

        for result in failed:
            lines.append(
                f"• {result['name']} ({result['ip']})"
            )
            lines.append(
                f"  Error: {result['message'][:300]}"
            )

    lines.extend([
        "",
        "Backup folder: `backup/`",
        "Paste-ready folder: `paste_ready/`",
        f"Retention: Latest {MAX_VERSIONS} versions per switch"
    ])

    message = "\n".join(lines)

    try:
        response = requests.post(
            DISCORD_WEBHOOK_URL,
            json={"content": message[:1900]},
            timeout=15
        )

        response.raise_for_status()

        logger.info("Discord report sent")

    except Exception:
        logger.exception(
            "Failed to send Discord notification"
        )


# ============================================================
# MAIN
# ============================================================

def main():

    start_time = time.time()

    logger.info("=" * 60)
    logger.info("Ruckus ICX Backup Started")

    try:
        connections = load_connections()

        state = load_state()

        # Import existing backups if this is the first run
        state = bootstrap_existing_backups(
            connections,
            state
        )

    except Exception as error:

        logger.exception(
            "Cannot initialize backup process"
        )

        print(f"Initialization failed: {error}")

        return

    results = []

    for item in connections:

        try:
            result = backup_switch(
                item,
                state
            )

            results.append(result)

            print(
                f"[{result['status']}] "
                f"{result['name']} ({result['ip']})"
            )

        except Exception as error:

            name = (
                item.get("name")
                or item.get("switch_name")
                or "Unknown"
            )

            ip = (
                item.get("ip")
                or item.get("host")
                or "Unknown"
            )

            logger.exception(
                "Unexpected error processing %s",
                name
            )

            results.append({
                "status": "FAILED",
                "name": name,
                "ip": ip,
                "message": str(error)
            })

    # Discord report
    send_discord_report(results)

    # Summary
    changed = sum(
        1 for result in results
        if result["status"] == "CHANGED"
    )

    unchanged = sum(
        1 for result in results
        if result["status"] == "UNCHANGED"
    )

    failed = sum(
        1 for result in results
        if result["status"] == "FAILED"
    )

    elapsed = round(
        time.time() - start_time,
        2
    )

    logger.info(
        "Finished | Changed: %s | Unchanged: %s | Failed: %s | Time: %s seconds",
        changed,
        unchanged,
        failed,
        elapsed
    )

    logger.info("Ruckus ICX Backup Completed")
    logger.info("=" * 60)

    print("\n========== BACKUP SUMMARY ==========")
    print(f"Total switches : {len(results)}")
    print(f"Changed        : {changed}")
    print(f"Unchanged      : {unchanged}")
    print(f"Failed         : {failed}")
    print(f"Duration       : {elapsed} seconds")
    print("====================================")


if __name__ == "__main__":
    main()

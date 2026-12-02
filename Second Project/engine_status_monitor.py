"""Read two Clarity Process Engine rows and email on a down status."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo


BASE_URL = os.environ.get(
    "CLARITY_BASE_URL", "http://gdpapp2i.bancsabadell.com:8081/niku"
)
ENGINE_IDS = (
    os.environ.get("CLARITY_ENGINE_1", "bg-gdprep2i.bancsabadell.com"),
    os.environ.get("CLARITY_ENGINE_2", "bg-gdpapp2i.bacsabadell.com"),
)
RECIPIENT = os.environ.get("CLARITY_SUPPORT_EMAIL", "shruti.shedage@dxc.com")
TIMEZONE = ZoneInfo(os.environ.get("CLARITY_TIMEZONE", "Asia/Kolkata"))
PROFILE_DIR = Path(
    os.environ.get(
        "CLARITY_PROFILE_DIR",
        str(
            Path(os.environ.get("LOCALAPPDATA", Path.home()))
            / "ClarityEngineMonitor"
            / "browser-profile"
        ),
    )
)
STATE_FILE = Path(
    os.environ.get(
        "CLARITY_STATE_FILE",
        str(
            Path(os.environ.get("LOCALAPPDATA", Path.home()))
            / "ClarityEngineMonitor"
            / "state.json"
        ),
    )
)

STATUS_MAP = {
    "running": "OK",
    "stopped": "Alert",
    "cannot determine": "Alert",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("clarity-engine-monitor")


class MonitorError(Exception):
    """A safe, expected failure while checking or notifying."""


class ClarityUrlUnavailable(MonitorError):
    """The Clarity URL could not be reached or returned a server error."""


URL_STATE_KEY = "__clarity_url_availability__"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def check_clarity_url() -> int:
    parsed_url = urlparse(BASE_URL)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise MonitorError("CLARITY_BASE_URL is not a valid HTTP(S) URL.")
    if parsed_url.scheme != "https" and os.environ.get("CLARITY_ALLOW_HTTP") != "1":
        raise MonitorError(
            "Clarity URL is HTTP. Confirm with IT that this exact URL and network path "
            "are approved before setting CLARITY_ALLOW_HTTP=1."
        )

    request = Request(BASE_URL, headers={"User-Agent": "ClarityEngineMonitor/1.0"})
    opener = build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=10) as response:
            status_code = response.getcode()
    except HTTPError as exc:
        status_code = exc.code
        exc.close()
    except (URLError, TimeoutError, OSError) as exc:
        raise ClarityUrlUnavailable(
            f"Clarity URL could not be reached: {exc}"
        ) from exc

    if status_code >= 500:
        raise ClarityUrlUnavailable(
            f"Clarity URL returned HTTP {status_code}."
        )
    return status_code


def color_to_status(color: str) -> str | None:
    value = color.strip().casefold()
    named_colors = {
        "red": "Stopped",
        "yellow": "Running",
        "amber": "Running",
        "gray": "Cannot Determine",
        "grey": "Cannot Determine",
    }
    if value in named_colors:
        return named_colors[value]

    if value.startswith("#"):
        hex_value = value[1:]
        if len(hex_value) == 3:
            hex_value = "".join(character * 2 for character in hex_value)
        if len(hex_value) != 6 or not re.fullmatch(r"[0-9a-f]{6}", hex_value):
            return None
        red, green, blue = (
            int(hex_value[index : index + 2], 16) for index in (0, 2, 4)
        )
    else:
        match = re.fullmatch(
            r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*[\d.]+)?\s*\)",
            value,
        )
        if not match:
            return None
        red, green, blue = (int(match.group(index)) for index in (1, 2, 3))

    if red >= 150 and green <= 120 and blue <= 120 and red >= green * 1.4:
        return "Stopped"
    if red >= 150 and green >= 130 and blue <= 120 and abs(red - green) <= 100:
        return "Running"
    if min(red, green, blue) >= 70 and max(red, green, blue) <= 235:
        if max(red, green, blue) - min(red, green, blue) <= 28:
            return "Cannot Determine"
    return None


def identify_status(
    status_text: str,
    indicator_colors: list[str] | None = None,
    indicator_labels: list[str] | None = None,
) -> str:
    normalized_text = status_text.strip().casefold()
    if normalized_text in STATUS_MAP:
        return status_text.strip().title()

    discovered = {
        status
        for color in indicator_colors or []
        if (status := color_to_status(color)) is not None
    }
    label_patterns = (
        (r"\b(?:running|yellow|amber)\b", "Running"),
        (r"\b(?:stopped|red)\b", "Stopped"),
        (r"\b(?:cannot[\s_-]+determine|gray|grey)\b", "Cannot Determine"),
    )
    for label in indicator_labels or []:
        for pattern, status in label_patterns:
            if re.search(pattern, label, re.IGNORECASE):
                discovered.add(status)

    if len(discovered) != 1:
        raise MonitorError(
            f"Could not uniquely determine engine status from text {status_text!r} "
            "and its status indicator."
        )
    return discovered.pop()


def normalize_status(status: str) -> str:
    result = STATUS_MAP.get(status.strip().casefold())
    if result is None:
        raise MonitorError(f"Unrecognized or empty engine status: {status!r}")
    return result


def should_send_alert(outcome: str, previous_outcome: str | None) -> bool:
    return outcome == "Alert" and previous_outcome != "Alert"


def normalize_header(header: str) -> str:
    return re.sub(r"[^a-z0-9]", "", header.casefold())


def _column_index(headers: list[str], aliases: set[str]) -> int | None:
    for index, header in enumerate(headers):
        if normalize_header(header) in aliases:
            return index
    return None


def _read_table_rows(page) -> list[dict[str, object]]:
    tables = page.locator("table")
    matching_tables = []
    for table_index in range(tables.count()):
        table = tables.nth(table_index)
        tr_rows = table.locator("tr")
        header_index = None
        headers: list[str] = []
        for row_index in range(tr_rows.count()):
            row = tr_rows.nth(row_index)
            cells = row.locator("th")
            if cells.count():
                headers = [cells.nth(i).inner_text().strip() for i in range(cells.count())]
                header_index = row_index
                break

        if header_index is None:
            continue

        identity_indexes = [
            i
            for i, header in enumerate(headers)
            if normalize_header(header) in {"host", "hostname", "name"}
        ]
        heartbeat_index = _column_index(headers, {"lastheartbeat", "heartbeat"})
        start_index = _column_index(headers, {"startdate"})
        end_index = _column_index(headers, {"enddate"})
        status_index = _column_index(headers, {"status"})
        if (
            not identity_indexes
            or heartbeat_index is None
            or start_index is None
            or end_index is None
            or status_index is None
        ):
            continue

        values: list[dict[str, object]] = []
        for row_index in range(header_index + 1, tr_rows.count()):
            cells = tr_rows.nth(row_index).locator("td")
            if not cells.count():
                continue
            cell_values = [cells.nth(i).inner_text().strip() for i in range(cells.count())]
            if max(identity_indexes + [heartbeat_index, start_index, end_index, status_index]) >= len(cell_values):
                raise MonitorError("The Process Engines table layout does not match its headers.")
            identity_values = [cell_values[i] for i in identity_indexes if cell_values[i]]
            if not identity_values:
                continue
            status_cell = cells.nth(status_index)
            indicator = status_cell.evaluate(
                """cell => {
                    const nodes = [cell, ...cell.querySelectorAll('*')];
                    const colors = [];
                    const labels = [];
                    for (const node of nodes) {
                        const style = window.getComputedStyle(node);
                        if (style.backgroundColor && style.backgroundColor !== 'rgba(0, 0, 0, 0)') {
                            colors.push(style.backgroundColor);
                        }
                        if (style.fill && style.fill !== 'none') {
                            colors.push(style.fill);
                        }
                        for (const attribute of ['aria-label', 'title', 'alt', 'class', 'src']) {
                            const value = node.getAttribute(attribute);
                            if (value) labels.push(value);
                        }
                    }
                    return { colors, labels };
                }"""
            )
            status_name = identify_status(
                cell_values[status_index],
                indicator.get("colors", []),
                indicator.get("labels", []),
            )
            values.append(
                {
                    "Host/Name": " / ".join(identity_values),
                    "Last Heart Beat": cell_values[heartbeat_index],
                    "Start Date": cell_values[start_index],
                    "End Date": cell_values[end_index],
                    "Status": status_name,
                    "_identity_values": identity_values,
                }
            )
        matching_tables.append(values)

    if len(matching_tables) != 1:
        raise MonitorError(
            "Expected exactly one Process Engines table with Host/Name, Last Heart Beat, "
            "Start Date, End Date, and Status columns; found "
            f"{len(matching_tables)}."
        )
    return matching_tables[0]


def select_required_engines(
    rows: list[dict[str, object]], engine_ids: tuple[str, ...] = ENGINE_IDS
) -> list[dict[str, str]]:
    if len(engine_ids) != 2 or len({name.casefold() for name in engine_ids}) != 2:
        raise MonitorError("Configure exactly two distinct engine identifiers.")

    selected: list[dict[str, str]] = []
    for engine_id in engine_ids:
        matches = [
            row
            for row in rows
            if any(
                str(value).strip().casefold() == engine_id.casefold()
                for value in (
                    row.get("_identity_values")
                    if isinstance(row.get("_identity_values"), list)
                    else []
                )
            )
        ]
        if len(matches) != 1:
            raise MonitorError(
                f"Expected one row for configured engine {engine_id!r}; found {len(matches)}."
            )
        row = matches[0]
        original_status = str(row["Status"])
        selected.append(
            {
                "Host/Name": str(row["Host/Name"]),
                "Last Heart Beat": str(row["Last Heart Beat"]),
                "Start Date": str(row["Start Date"]),
                "End Date": str(row["End Date"]),
                "Status": original_status,
                "Outcome": normalize_status(original_status),
            }
        )
    return selected


def _click_unique_text(page, label: str) -> None:
    matches = page.get_by_text(label, exact=True)
    visible = [
        matches.nth(index)
        for index in range(matches.count())
        if matches.nth(index).is_visible()
    ]
    if len(visible) != 1:
        raise MonitorError(
            f"Could not uniquely locate the visible Clarity navigation item {label!r}."
        )
    visible[0].click(timeout=15000)


def _wait_for_clarity_login(page) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    try:
        page.get_by_text("Administration", exact=True).first.wait_for(
            state="visible",
            timeout=int(os.environ.get("CLARITY_LOGIN_TIMEOUT_SECONDS", "120")) * 1000,
        )
    except PlaywrightTimeoutError as exc:
        raise MonitorError(
            "Clarity login did not reach the Administration page. Complete the approved "
            "Clarity sign-in in the opened Chrome window, then retry. Do not store login "
            "credentials in this script."
        ) from exc


def fetch_engine_status() -> list[dict[str, str]]:
    parsed_url = urlparse(BASE_URL)
    if parsed_url.scheme != "https" and os.environ.get("CLARITY_ALLOW_HTTP") != "1":
        raise MonitorError(
            "Clarity URL is HTTP. Confirm with IT that this exact URL and network path "
            "are approved before setting CLARITY_ALLOW_HTTP=1."
        )
    if not parsed_url.netloc:
        raise MonitorError("CLARITY_BASE_URL is not a valid URL.")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise MonitorError(
            "Playwright is missing. Install only through the organization's approved "
            "Python package process."
        ) from exc

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser_context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel=os.environ.get("CLARITY_BROWSER_CHANNEL", "chrome"),
            headless=False,
        )
        try:
            page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()
            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=45000)
            _wait_for_clarity_login(page)
            for label in ("Administration", "Data Administration", "Process Engines"):
                _click_unique_text(page, label)
            page.locator("table").first.wait_for(state="visible", timeout=20000)
            rows = _read_table_rows(page)
            return select_required_engines(rows)
        finally:
            browser_context.close()


def _load_state() -> dict[str, str]:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MonitorError(f"Cannot read monitor state file {STATE_FILE}: {exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in data.items()
    ):
        raise MonitorError("Monitor state file has an invalid format.")
    return data


def _save_state(state: dict[str, str]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary_file = STATE_FILE.with_suffix(".tmp")
    temporary_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary_file.replace(STATE_FILE)


def _send_email(message: EmailMessage) -> None:
    if not RECIPIENT.strip() or "\r" in RECIPIENT or "\n" in RECIPIENT:
        raise MonitorError("CLARITY_SUPPORT_EMAIL is missing or invalid.")
    host = os.environ.get("CLARITY_SMTP_HOST")
    sender = os.environ.get("CLARITY_SMTP_FROM")
    if not host or not sender:
        raise MonitorError(
            "Alert detected, but CLARITY_SMTP_HOST and CLARITY_SMTP_FROM are not configured "
            "with the organization's approved mail service."
        )
    port = int(os.environ.get("CLARITY_SMTP_PORT", "587"))
    username = os.environ.get("CLARITY_SMTP_USERNAME")
    use_ssl = os.environ.get("CLARITY_SMTP_USE_SSL") == "1"

    message["From"] = sender
    message["To"] = RECIPIENT

    try:
        if use_ssl:
            smtp = smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=20)
        else:
            smtp = smtplib.SMTP(host, port, timeout=20)
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        with smtp:
            if username:
                try:
                    import keyring
                except ImportError as exc:
                    raise MonitorError(
                        "SMTP authentication is configured but keyring is unavailable."
                    ) from exc
                password = keyring.get_password("ClarityEngineMonitor", username)
                if not password:
                    raise MonitorError(
                        "No SMTP secret is stored in the approved Windows credential store "
                        "for the configured username."
                    )
                smtp.login(username, password)
            refused = smtp.send_message(message)
            if refused:
                raise MonitorError(f"Email server refused recipient(s): {', '.join(refused)}")
    except MonitorError:
        raise
    except (OSError, smtplib.SMTPException) as exc:
        raise MonitorError(f"Email delivery failed: {exc}") from exc


def _send_alert(engine: dict[str, str], checked_at: str) -> None:
    message = EmailMessage()
    message["Subject"] = (
        f"[Clarity Process Engine Alert] {engine['Host/Name']} requires attention"
    )
    message.set_content(
        "\n".join(
            [
                "A configured Clarity Process Engine is reporting an alert status.",
                "",
                f"Host/Name: {engine['Host/Name']}",
                f"Status: {engine['Status']}",
                f"Outcome: {engine['Outcome']}",
                f"Last Heart Beat: {engine['Last Heart Beat']}",
                f"Start Date: {engine['Start Date']}",
                f"End Date: {engine['End Date']}",
                f"Checked at: {checked_at}",
                f"Dashboard: {BASE_URL}",
            ]
        )
    )
    _send_email(message)


def _send_url_alert(error: str, checked_at: str) -> None:
    message = EmailMessage()
    message["Subject"] = "[Clarity URL Alert] Process Engines dashboard unavailable"
    message.set_content(
        "\n".join(
            [
                "The Clarity Process Engines dashboard URL could not be reached.",
                "",
                f"Dashboard: {BASE_URL}",
                f"Check time: {checked_at}",
                f"Check result: {error}",
                "",
                "The engine status could not be checked during this run.",
            ]
        )
    )
    _send_email(message)


def run_check(dry_run: bool = False) -> None:
    checked_at = datetime.now(TIMEZONE).isoformat(timespec="seconds")
    state = {} if dry_run else _load_state()
    try:
        response_status = check_clarity_url()
    except ClarityUrlUnavailable as exc:
        logger.error("Clarity URL is unavailable: %s", exc)
        if dry_run:
            logger.info("Dry run: no email sent and no alert state changed.")
            return
        if state.get(URL_STATE_KEY) != "Alert":
            _send_url_alert(str(exc), checked_at)
            logger.info("Clarity URL outage email sent.")
        state[URL_STATE_KEY] = "Alert"
        _save_state(state)
        return

    logger.info("Clarity URL responded with HTTP %s.", response_status)
    if not dry_run and state.get(URL_STATE_KEY) == "Alert":
        state[URL_STATE_KEY] = "OK"
        _save_state(state)

    engines = fetch_engine_status()
    for engine in engines:
        logger.info(
            "%s | status=%s | outcome=%s | heartbeat=%s | start=%s | end=%s",
            engine["Host/Name"],
            engine["Status"],
            engine["Outcome"],
            engine["Last Heart Beat"],
            engine["Start Date"],
            engine["End Date"],
        )
    if dry_run:
        logger.info("Dry run: no email sent and no alert state changed.")
        return

    if dry_run:
        logger.info("Dry run: no email sent and no alert state changed.")
        return

    for engine in engines:
        key = engine["Host/Name"].casefold()
        if should_send_alert(engine["Outcome"], state.get(key)):
            _send_alert(engine, checked_at)
            logger.info("Alert email sent for %s.", engine["Host/Name"])
        state[key] = engine["Outcome"]
        _save_state(state)


def scheduled_slot(now: datetime) -> str | None:
    if now.hour == 9 and now.minute == 0:
        return "09:00"
    if now.hour == 13 and now.minute == 30:
        return "13:30"
    return None


def run_forever() -> None:
    attempted: set[tuple[str, str]] = set()
    logger.info(
        "Scheduler active in %s; daily checks are scheduled for 09:00 and 13:30.",
        TIMEZONE,
    )
    while True:
        now = datetime.now(TIMEZONE)
        slot = scheduled_slot(now)
        run_key = (now.date().isoformat(), slot) if slot else None
        if run_key and run_key not in attempted:
            attempted.add(run_key)
            logger.info("Starting scheduled check for %s.", slot)
            try:
                run_check()
            except MonitorError as exc:
                logger.error("Scheduled check failed: %s", exc)
            except Exception:
                logger.exception("Unexpected scheduled-check failure.")
        time.sleep(5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and display the two engine rows without emailing or changing alert state.",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Keep this process running and check daily at 09:00 and 13:30 in CLARITY_TIMEZONE.",
    )
    args = parser.parse_args()
    if args.serve and args.dry_run:
        parser.error("--serve and --dry-run cannot be used together.")
    try:
        if args.serve:
            run_forever()
        else:
            run_check(dry_run=args.dry_run)
    except MonitorError as exc:
        logger.error("%s", exc)
        return 1
    except Exception:
        logger.exception("Unexpected monitor failure.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

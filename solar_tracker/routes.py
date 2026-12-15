from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import csv
from http.client import HTTPConnection
from io import StringIO
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlencode
from urllib.request import urlopen
from typing import Dict, List, Optional, Tuple
from dateutil.tz import gettz
import pandas as pd
from flask import Blueprint, Response, jsonify, redirect, render_template, request, send_file, send_from_directory, url_for
from plotly.offline.offline import get_plotlyjs

from .ai import answer_question, get_ai_status
from .analytics import build_alerts, build_chart_bundle, build_dataframe, calculate_metrics
from .appliances import APPLIANCE_WORKBOOK_PATH, load_appliance_summary, save_appliance_records
from .energy_references import (
    load_circuit_breakers,
    load_electricity_usage,
    load_light_bulbs,
    save_circuit_breakers,
    save_electricity_usage,
    save_light_bulbs,
)
from .firestore import AppConfig, DailySolarEntry, FirestoreRepository
from .historical_usage import historical_usage_to_dict, load_historical_usage_summary
from .monthly_bill import DEFAULT_BILLS_DIR, build_bill_summary_report, build_net_metering_reconciliation, build_net_metering_report, load_monthly_bill_summary, monthly_bill_to_dict
from .nyseg_interval_usage import (
    DEFAULT_INTERVAL_USAGE_PATH,
    build_nyseg_interval_usage_report,
    load_nyseg_interval_file_rows,
)
from .seed import build_sample_entries
from .sunrun_production import (
    SUNRUN_CSV_PATH,
    load_sunrun_daily_production,
    save_sunrun_daily_production,
)
from .time_utils import tracker_today


main_blueprint = Blueprint("main", __name__)


WEATHER_OPTIONS = [
    "Sunny",
    "Cloudy",
    "Smoke",
    "Rain",
    "Snow",
    "Overcast",
    "Extreme Heat",
    "Wind",
    "Unknown",
]

LOCAL_DASHBOARD_URL = "http://127.0.0.1:8765/"
LOCAL_JSON_DIRECTORY = Path(__file__).resolve().parent.parent / "JSON"
LOCAL_APPLICATION_SNAPSHOT_PATH = LOCAL_JSON_DIRECTORY / "application_data_current.json"
LEGACY_WEATHER_HISTORY_PATH = LOCAL_JSON_DIRECTORY / "Solar_Daily_History.json"
NYSEG_DAILY_SYNC_STATUS_PATH = Path(__file__).resolve().parent.parent / "SunRun Data" / "nyseg-daily-sync-status.json"
NYSEG_DAILY_SYNC_LOG_PATH = Path(__file__).resolve().parent.parent / "SunRun Data" / "nyseg-daily-sync.log"
NYSEG_DAILY_SYNC_LOCK_PATH = NYSEG_DAILY_SYNC_STATUS_PATH.with_suffix(".lock")
NYSEG_DAILY_SYNC_PROCESS_PATH = NYSEG_DAILY_SYNC_STATUS_PATH.with_name("nyseg-daily-sync-process.json")
NYSEG_DAILY_SYNC_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "NYSEG Download Script" / "run_nyseg_daily_sync.ps1"
NYSEG_DAILY_SYNC_WORKFLOW_PATH = Path(__file__).resolve().parent.parent / "NYSEG Download Script" / "run_nyseg_daily_sync.py"
NYSEG_MANUAL_RUN_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "NYSEG Download Script" / "NYSEG_File_Download_Test.py"
SUNRUN_DAILY_TASK_NAME = "Sunrun Daily Download and Copy"
SUNRUN_LOAD_HISTORY_PATH = Path(__file__).resolve().parent.parent / "JSON" / "Daily_Load_History.json"
SUNRUN_DAILY_LOG_PATH = Path(__file__).resolve().parent.parent / "SunRun Data" / "Script" / "automation_logs" / "sunrun_workflow_{}.log"
SUNRUN_MANUAL_RUN_STATUS_PATH = Path(__file__).resolve().parent.parent / "SunRun Data" / "sunrun-manual-run-status.json"
NYSEG_LOAD_HISTORY_PATH = Path(__file__).resolve().parent.parent / "JSON" / "Daily_NYSEG_Load_History.json"
NYSEG_MANUAL_DOWNLOAD_DIRECTORY = Path.home() / "Downloads"
CIRCUIT_BREAKER_DIRECTORY_PATH = (
    Path(__file__).resolve().parent.parent
    / "Documents"
    / "Circuit_Breaker_Directory_Professional.pdf"
)


def entry_to_dict(entry):
    payload = asdict(entry)
    payload["entry_date"] = entry.entry_date.isoformat()
    return payload


def config_to_dict(config):
    payload = asdict(config)
    payload["activation_date"] = config.activation_date.isoformat()
    payload["smart_meter_install_date"] = config.smart_meter_install_date.isoformat()
    return payload


def load_nyseg_daily_sync_status() -> dict:
    try:
        return json.loads(NYSEG_DAILY_SYNC_STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}


def load_sunrun_all_runs() -> list:
    """Read SunRun workflow history and calculate records added by each run."""
    try:
        rows = json.loads(SUNRUN_LOAD_HISTORY_PATH.read_text(encoding="utf-8")).get("records", [])
    except (OSError, ValueError, AttributeError):
        rows = []
    current_by_date = load_sunrun_daily_production().get("by_date", {})
    ordered = sorted(rows, key=lambda row: row.get("started_at", ""))
    previous_total = 0
    decorated = []
    for row in ordered:
        total = int(row.get("json_entries") or 0)
        added = max(0, total - previous_total) if previous_total else 0
        previous_total = max(previous_total, total)
        production_date = row.get("production_date")
        current = current_by_date.get(production_date, {})
        snapshot_kwh = row.get("production_kwh")
        current_kwh = current.get("production_kwh")
        corrected = (
            current_kwh is not None and snapshot_kwh is not None
            and abs(float(current_kwh) - float(snapshot_kwh)) > 0.05
        )
        decorated.append({
            **row,
            "new_records": added,
            "run_time": format_run_time(row.get("finished_at") or row.get("started_at")),
            "current_production_kwh": current_kwh,
            "production_corrected": corrected,
        })
    return list(reversed(decorated))


def load_sunrun_recent_runs() -> dict:
    """Read concise status rows written by the local 7:40 AM SunRun workflow."""
    recent = load_sunrun_all_runs()[:5]
    return {
        "recent": recent,
        "successful": sum(1 for row in recent if row.get("status") == "Success"),
        "emailed": sum(1 for row in recent if row.get("email_sent")),
    }


def load_nyseg_recent_runs() -> dict:
    try:
        rows = json.loads(NYSEG_LOAD_HISTORY_PATH.read_text(encoding="utf-8")).get("records", [])
    except (OSError, ValueError, AttributeError):
        rows = []

    # A Manual Run intentionally stops after downloading the CSV.  It does
    # not create a full-sync history record, but it is still a useful recent
    # outcome and must not leave the earlier automated failure looking like
    # the most recent result.
    status = load_nyseg_daily_sync_status()
    if status.get("operation") == "download" and status.get("status") in {"success", "failed"}:
        completed_at = status.get("completed_at") or status.get("started_at") or ""
        if not any(item.get("completed_at") == completed_at for item in rows):
            rows.append({
                "date": completed_at[:10],
                "completed_at": completed_at,
                "status": "Success" if status.get("status") == "success" else "Failed",
                "operation": "download",
                "saved_records": 0,
                "email_sent": False,
                "message": status.get("error") or "Manual CSV download completed; processing is pending.",
            })
    recent = sorted(rows, key=lambda row: row.get("completed_at", row.get("date", "")), reverse=True)[:5]
    recent = [
        {**row, "run_time": format_run_time(row.get("completed_at") or row.get("started_at"))}
        for row in recent
    ]
    return {"recent": recent, "successful": sum(1 for row in recent if row.get("status") == "Success"), "emailed": sum(1 for row in recent if row.get("email_sent"))}


def latest_manual_nyseg_download() -> Tuple[Path, int]:
    """Find the newest valid NYSEG interval CSV in the user's Downloads folder."""
    candidates = sorted(
        (
            path for path in NYSEG_MANUAL_DOWNLOAD_DIRECTORY.glob("*.csv")
            if "nyseg" in path.name.lower() or "avangrid-em" in path.name.lower()
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for candidate in candidates:
        try:
            with candidate.open("r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                required = {"Date", "Delivered", "Received"}
                if not required.issubset(set(reader.fieldnames or [])):
                    continue
                rows = sum(1 for _ in reader)
            if rows:
                return candidate, rows
        except OSError:
            continue
    raise FileNotFoundError("No valid NYSEG interval CSV was found in Downloads.")


def format_run_time(value: object) -> str:
    """Render a stored local ISO timestamp compactly for the history cards."""
    if not isinstance(value, str) or not value:
        return "Time unavailable"
    try:
        parsed = datetime.fromisoformat(value)
        return f"{parsed.strftime('%I').lstrip('0') or '0'}:{parsed.strftime('%M %p')}"
    except ValueError:
        return "Time unavailable"


def nyseg_sync_process_pid() -> Optional[int]:
    try:
        return int(json.loads(NYSEG_DAILY_SYNC_PROCESS_PATH.read_text(encoding="utf-8")).get("pid"))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def nyseg_sync_process_is_active(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def clear_stale_nyseg_sync_state() -> None:
    """Recover after an interrupted runner leaves its lock or running status behind."""
    pid = nyseg_sync_process_pid()
    started_at = None
    try:
        process_state = json.loads(NYSEG_DAILY_SYNC_PROCESS_PATH.read_text(encoding="utf-8"))
        started_at = datetime.fromisoformat(str(process_state.get("started_at") or ""))
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    if started_at is None and NYSEG_DAILY_SYNC_LOCK_PATH.is_file():
        try:
            started_at = datetime.fromtimestamp(
                NYSEG_DAILY_SYNC_LOCK_PATH.stat().st_mtime
            ).astimezone()
        except OSError:
            pass
    # A Task Scheduler process may reject a browser-hosted process probe even
    # while it is still running.  Keep its markers for the full retry window
    # instead of treating a failed probe as proof that the run is stale.
    stale_after = datetime.now().astimezone() - timedelta(hours=2)
    is_old_enough_to_clear = started_at is not None and started_at.astimezone() < stale_after
    if pid and is_old_enough_to_clear and not nyseg_sync_process_is_active(pid):
        try:
            NYSEG_DAILY_SYNC_PROCESS_PATH.unlink()
        except FileNotFoundError:
            pass
    if (
        NYSEG_DAILY_SYNC_LOCK_PATH.is_file()
        and not NYSEG_DAILY_SYNC_PROCESS_PATH.is_file()
        and is_old_enough_to_clear
    ):
        try:
            NYSEG_DAILY_SYNC_LOCK_PATH.unlink()
        except FileNotFoundError:
            pass
    if not NYSEG_DAILY_SYNC_LOCK_PATH.is_file() and not NYSEG_DAILY_SYNC_PROCESS_PATH.is_file():
        status = load_nyseg_daily_sync_status()
        if status.get("status") == "running":
            NYSEG_DAILY_SYNC_STATUS_PATH.write_text(json.dumps({"status": "idle"}), encoding="utf-8")


def build_bootstrap_data():
    sample_entries = build_sample_entries()
    config = AppConfig()
    historical_usage = load_historical_usage_summary(
        expected_annual_home_usage_kwh=config.annual_home_usage_kwh
    )
    monthly_bill = load_monthly_bill_summary()
    sunrun_production = load_sunrun_daily_production()
    nyseg_interval = build_nyseg_interval_usage_report()
    return {
        "tracker_today": tracker_today().isoformat(),
        "sample_entries": [entry_to_dict(entry) for entry in sample_entries],
        "default_config": config_to_dict(config),
        "weather_options": WEATHER_OPTIONS,
        "ai_status": get_ai_status(),
        "historical_usage": historical_usage_to_dict(historical_usage),
        "monthly_bill": monthly_bill_to_dict(monthly_bill),
        "sunrun_production": sunrun_production,
        "nyseg_interval": nyseg_interval,
    }


def build_local_application_snapshot(firebase_payload):
    config = firebase_payload.get("config") or {}
    entries = firebase_payload.get("entries") or []
    expected_usage = float(config.get("annual_home_usage_kwh") or AppConfig().annual_home_usage_kwh)
    historical_usage = load_historical_usage_summary(
        expected_annual_home_usage_kwh=expected_usage
    )

    return {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(),
        "timezone": "America/New_York",
        "firebase": {
            "project_id": "glanville-issue-tracker",
            "entry_collection": "solar_daily_entries",
            "configuration_collection": "solar_tracker_config",
            "configuration_document": "primary",
            "synced_by": "Firebase Web SDK through the local Flask application",
        },
        "schedule": {
            "hourly_start": "09:00",
            "hourly_end": "20:00",
            "frequency": "hourly",
            "requires_local_app_open": True,
        },
        "daily_entries": entries,
        "configuration": config,
        "sunrun_production": load_sunrun_daily_production(),
        "historical_usage": historical_usage_to_dict(historical_usage),
        "monthly_bill": monthly_bill_to_dict(load_monthly_bill_summary()),
        "appliances": load_appliance_summary(),
        "source_notes": {
            "production": "SunRun production CSV/history",
            "meter_01": "NYSEG smart meter cumulative import register",
            "meter_02": "NYSEG smart meter cumulative export register",
            "weather_and_irradiance": "Open-Meteo values stored with each daily entry",
        },
    }


def _should_hide_entry_from_display(entry, sunrun_production=None):
    today_value = tracker_today()
    return entry.entry_date > today_value


def filter_entries_for_display(entries, sunrun_production=None):
    ordered_entries = sorted(entries, key=lambda entry: entry.entry_date)
    return [
        entry
        for entry in ordered_entries
        if not _should_hide_entry_from_display(entry, sunrun_production)
    ]


def build_contract_summary():
    return {
        "document_name": "SunRun Solar Contract.pdf",
        "proposal_date": "March 19, 2026",
        "proposal_id": "a08UJ0000106gqTYAQ",
        "headline_terms": [
            {"label": "Contract type", "value": "25-year Sunrun lease"},
            {"label": "Estimated production", "value": "11,141 kWh in year 1"},
            {"label": "Performance guarantee", "value": "90% of estimated production"},
            {"label": "Year 1 monthly payment", "value": "$153.19 with ACH discount"},
            {"label": "Annual escalator", "value": "2.99%"},
            {"label": "Deposit", "value": "$0.00"},
        ],
        "sections": [
            {
                "title": "What you are signing",
                "items": [
                    "Sunrun owns the solar system and leases it to you rather than selling it up front.",
                    "The agreement term is 25 years starting on the system Activation Date, not the signature date.",
                    "The contract says production may vary slightly based on final equipment selection, but the guarantee is tied to the originally quoted estimate.",
                ],
            },
            {
                "title": "Payments and billing",
                "items": [
                    "Your year 1 lease payment is $153.19 per month with the 5% ACH discount applied, before applicable taxes.",
                    "The monthly payment increases by 2.99% each year.",
                    "Sunrun bills monthly for the prior billing period, with the first bill expected about 30 to 40 days after activation.",
                    "You can prepay remaining monthly payments later, using Sunrun's discounted prepayment formula.",
                ],
            },
            {
                "title": "Production guarantee",
                "items": [
                    "Sunrun guarantees at least 90% of the system's estimated total production over time.",
                    "For your quoted system, the estimated first-year production is 11,141 kWh.",
                    "Sunrun says it audits production every two years and automatically issues an underproduction refund if the cumulative output falls below the guarantee threshold.",
                    "The guarantee can be weakened or voided by shading, dirt, blocked panels, monitor connectivity issues, tampering, or requested shutdown/removal.",
                ],
            },
            {
                "title": "Your responsibilities",
                "items": [
                    "Keep the system unobstructed by trimming trees and avoiding new roof obstructions that reduce output.",
                    "Maintain internet or acceptable cellular connectivity so Sunrun can monitor performance data.",
                    "Do not tamper with, move, or repair the system yourself.",
                    "Carry homeowner's insurance and coordinate any needed temporary system removal through Sunrun or a Sunrun-approved contractor.",
                ],
            },
            {
                "title": "Installation and roof items",
                "items": [
                    "Sunrun expects work to begin roughly 60 to 90 days after the agreement effective date, though utility and permit timing can change that.",
                    "Home upgrades such as panel work, trenching, meter work, or roof work may be required after inspection, and you are responsible for those added costs if needed.",
                    "Roof fastener penetrations are warranted watertight for 10 years, but the contract says the installation may void an existing roof warranty.",
                    "If the system must be removed later for roof repairs or similar work, Sunrun may charge for removal and reinstallation.",
                ],
            },
            {
                "title": "Buying, selling, and end-of-term options",
                "items": [
                    "You may purchase the system at fair market value during year 6, when you move, during year 20, or during year 25.",
                    "If you sell the home, the buyer can assume the agreement if they meet Sunrun's transfer requirements, or else you may have to buy the system.",
                    "At the end of the initial term, options include renewing, purchasing the system, or asking Sunrun to remove it at no additional charge.",
                    "If you do nothing by the deadline at end of term, the agreement auto-renews for five years under the renewal pricing terms described in the contract.",
                ],
            },
            {
                "title": "Disputes and cancellation",
                "items": [
                    "You can cancel before construction begins by contacting Sunrun using the cancellation details in the contract.",
                    "After construction starts, cancellation becomes much more limited and may require paying for home upgrades or default-related amounts.",
                    "The agreement routes most legal disputes into mediation and then binding arbitration rather than ordinary court litigation.",
                    "The contract includes liability limits and default-payment language that can become important if the agreement is terminated outside the normal contract terms.",
                ],
            },
        ],
        "callouts": [
            "This is a practical summary for quick reference, not legal advice.",
            "The full PDF remains the source of truth for exact pricing, transfer rights, cancellation language, arbitration terms, and any exhibits.",
        ],
    }


def build_billing_outlook(config, metrics, monthly_bill):
    contract_year_one_payment = 153.19
    annual_escalator_rate = (config.sunrun_escalator_pct or 0.0) / 100.0
    years_since_activation = max(0, tracker_today().year - config.activation_date.year)
    sunrun_current_monthly = contract_year_one_payment * ((1 + annual_escalator_rate) ** years_since_activation)
    sunrun_next_year_monthly = sunrun_current_monthly * (1 + annual_escalator_rate)

    contract_expected_grid_monthly_kwh = (
        (config.expected_grid_usage_kwh or 0.0) / 12.0
    )
    contract_expected_nyseg_monthly = (
        contract_expected_grid_monthly_kwh * config.current_electric_rate
    ) + config.monthly_fixed_charges

    july_true_up_nyseg_monthly = (
        monthly_bill.total_energy_charges + config.monthly_fixed_charges
        if monthly_bill.available
        else contract_expected_nyseg_monthly
    )
    july_total_usage_based_combined = july_true_up_nyseg_monthly + sunrun_current_monthly
    contract_expected_combined = contract_expected_nyseg_monthly + sunrun_current_monthly
    budget_billing_total = (
        monthly_bill.budget_billing_amount
        + monthly_bill.payment_agreement_amount
        + sunrun_current_monthly
        if monthly_bill.available
        else None
    )

    return {
        "sunrun_current_monthly": sunrun_current_monthly,
        "sunrun_next_year_monthly": sunrun_next_year_monthly,
        "sunrun_escalator_pct": config.sunrun_escalator_pct,
        "nyseg_contract_expected_monthly_kwh": contract_expected_grid_monthly_kwh,
        "nyseg_contract_expected_monthly_charge": contract_expected_nyseg_monthly,
        "nyseg_july_usage_based_monthly_charge": july_true_up_nyseg_monthly,
        "combined_usage_based_monthly_charge": july_total_usage_based_combined,
        "combined_contract_expected_monthly_charge": contract_expected_combined,
        "budget_billing_total_with_sunrun": budget_billing_total,
        "budget_billing_still_active": bool(monthly_bill.available and monthly_bill.budget_billing_amount > 0),
        "guarantee_daily_kwh": (config.production_guarantee_kwh or 0.0) / 365.0,
        "projected_daily_kwh": metrics.average_daily_production,
        "production_ahead_of_guarantee": metrics.annual_projection >= config.production_guarantee_kwh,
    }


def build_historical_spreadsheet_pricing(spreadsheet_summary, monthly_bill_summary):
    spreadsheet = historical_usage_to_dict(spreadsheet_summary)
    monthly_bill = monthly_bill_to_dict(monthly_bill_summary)
    effective_rate_per_kwh = 0.0
    if monthly_bill_summary.available and monthly_bill_summary.current_usage_kwh > 0:
        effective_rate_per_kwh = (
            monthly_bill_summary.total_energy_charges / monthly_bill_summary.current_usage_kwh
        )

    enriched_rows = []
    estimated_total = 0.0
    for row in spreadsheet.get("monthly_records", []):
        estimated_charge = float(row.get("kwh", 0.0)) * effective_rate_per_kwh
        estimated_total += estimated_charge
        enriched_row = dict(row)
        enriched_row["effective_rate_per_kwh"] = effective_rate_per_kwh
        enriched_row["estimated_charge"] = estimated_charge
        enriched_rows.append(enriched_row)

    spreadsheet["monthly_records"] = enriched_rows
    spreadsheet["effective_rate_per_kwh"] = effective_rate_per_kwh
    spreadsheet["estimated_total_energy_charges"] = estimated_total
    spreadsheet["rate_source_statement_date"] = monthly_bill.get("statement_date")
    spreadsheet["rate_source_energy_charges"] = monthly_bill.get("total_energy_charges", 0.0)
    spreadsheet["rate_source_usage_kwh"] = monthly_bill.get("current_usage_kwh", 0.0)
    return spreadsheet


def build_energy_impact_summary(config, metrics):
    average_home_day_kwh = (config.annual_home_usage_kwh or 0.0) / 365.0
    today_house_days = (
        metrics.today_production / average_home_day_kwh if average_home_day_kwh else 0.0
    )
    ytd_house_days = (
        metrics.ytd_production / average_home_day_kwh if average_home_day_kwh else 0.0
    )
    ev_kwh_per_mile = 0.30
    today_ev_miles = metrics.today_production / ev_kwh_per_mile if ev_kwh_per_mile else 0.0
    ytd_ev_miles = metrics.ytd_production / ev_kwh_per_mile if ev_kwh_per_mile else 0.0
    average_home_hours_supported = today_house_days * 24.0

    return {
        "average_home_day_kwh": average_home_day_kwh,
        "today_house_days": today_house_days,
        "ytd_house_days": ytd_house_days,
        "today_ev_miles": today_ev_miles,
        "ytd_ev_miles": ytd_ev_miles,
        "average_home_hours_supported": average_home_hours_supported,
        "ev_kwh_per_mile": ev_kwh_per_mile,
    }


def hydrate_entries(items):
    hydrated = []
    for item in items or []:
        hydrated.append(
            DailySolarEntry(
                entry_date=date.fromisoformat(item["entry_date"]),
                irradiance_peak_wm2=float(item.get("irradiance_peak_wm2", 0.0)),
                production_kwh=float(item.get("production_kwh", 0.0)),
                meter_01_import_reading=float(item.get("meter_01_import_reading", 0.0)),
                meter_02_export_reading=float(item.get("meter_02_export_reading", 0.0)),
                weather=item.get("weather", "Unknown"),
                temperature_f=float(item["temperature_f"]) if item.get("temperature_f") is not None else None,
                temperature_high_f=float(item["temperature_high_f"]) if item.get("temperature_high_f") is not None else None,
                temperature_low_f=float(item["temperature_low_f"]) if item.get("temperature_low_f") is not None else None,
                humidity_pct=float(item["humidity_pct"]) if item.get("humidity_pct") is not None else None,
                cloud_cover_pct=float(item["cloud_cover_pct"]) if item.get("cloud_cover_pct") is not None else None,
                wind_mph=float(item["wind_mph"]) if item.get("wind_mph") is not None else None,
                notes=item.get("notes", ""),
                estimated=bool(item.get("estimated", False)),
                lookup_source=item.get("lookup_source", ""),
                created_at=item.get("created_at"),
                updated_at=item.get("updated_at"),
            )
        )
    hydrated.sort(key=lambda entry: entry.entry_date)
    return hydrated


def hydrate_config(item):
    item = item or {}
    return AppConfig(
        system_size_kw_dc=float(item.get("system_size_kw_dc", 18.45)),
        panel_count=int(item.get("panel_count", 41)),
        inverter_count=int(item.get("inverter_count", 2)),
        activation_date=date.fromisoformat(item.get("activation_date", "2026-07-10")),
        smart_meter_install_date=date.fromisoformat(item.get("smart_meter_install_date", "2026-07-16")),
        utility_name=item.get("utility_name", "NYSEG"),
        production_guarantee_kwh=float(item.get("production_guarantee_kwh", 11141.0)),
        annual_home_usage_kwh=float(item.get("annual_home_usage_kwh", 17967.0)),
        expected_offset_pct=float(item.get("expected_offset_pct", 62.0)),
        expected_grid_usage_kwh=float(item.get("expected_grid_usage_kwh", 6826.0)),
        lease_term_years=int(item.get("lease_term_years", 25)),
        sunrun_escalator_pct=float(item.get("sunrun_escalator_pct", 2.99)),
        current_electric_rate=float(item.get("current_electric_rate", 0.24)),
        monthly_fixed_charges=float(item.get("monthly_fixed_charges", 19.50)),
        monthly_lease_payment=float(item.get("monthly_lease_payment", 155.0)),
        tree_removal_cost=float(item.get("tree_removal_cost", 3090.0)),
    )


def render_dashboard(entries, config, firebase_status):
    sunrun_production = load_sunrun_daily_production()
    visible_entries = filter_entries_for_display(entries, sunrun_production)
    df = build_dataframe(visible_entries, config)
    metrics = calculate_metrics(df, config)
    alerts = build_alerts(df, config)
    charts = build_chart_bundle(df, config)
    recent_entries = list(reversed(visible_entries[-10:]))
    historical_usage = load_historical_usage_summary(
        expected_annual_home_usage_kwh=config.annual_home_usage_kwh
    )
    monthly_bill = load_monthly_bill_summary()
    billing_outlook = build_billing_outlook(config, metrics, monthly_bill)
    energy_impact = build_energy_impact_summary(config, metrics)
    return render_template(
        "dashboard_content.html",
        metrics=metrics,
        alerts=alerts,
        charts=charts,
        recent_entries=recent_entries,
        tracker_entries=[entry_to_dict(entry) for entry in visible_entries],
        config=config,
        firebase_status=firebase_status,
        bootstrap_data=build_bootstrap_data(),
        historical_usage=historical_usage_to_dict(historical_usage),
        monthly_bill=monthly_bill_to_dict(monthly_bill),
        billing_outlook=billing_outlook,
        energy_impact=energy_impact,
    )


@main_blueprint.route("/")
def startup():
    """Open the NYSEG file view first; the dashboard remains available from its menu."""
    return redirect(url_for("main.nyseg_usage_file"))


@main_blueprint.route("/dashboard")
def dashboard():
    entries = build_sample_entries()
    config = AppConfig()
    sunrun_production = load_sunrun_daily_production()
    visible_entries = filter_entries_for_display(entries, sunrun_production)
    historical_usage = load_historical_usage_summary(
        expected_annual_home_usage_kwh=config.annual_home_usage_kwh
    )
    monthly_bill = load_monthly_bill_summary()
    metrics = calculate_metrics(build_dataframe(visible_entries, config), config)
    billing_outlook = build_billing_outlook(config, metrics, monthly_bill)
    energy_impact = build_energy_impact_summary(config, metrics)
    firebase_status = {
        "message": "Loading live Firebase data in the browser. Startup data is shown until the connection completes.",
        "kind": "loading",
        "using_demo_data": True,
    }
    return render_template(
        "dashboard.html",
        page_name="dashboard",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        metrics=metrics,
        alerts=build_alerts(build_dataframe(visible_entries, config), config),
        charts=build_chart_bundle(build_dataframe(visible_entries, config), config),
        recent_entries=list(reversed(visible_entries[-10:])),
        tracker_entries=[entry_to_dict(entry) for entry in visible_entries],
        config=config,
        firebase_status=firebase_status,
        historical_usage=historical_usage_to_dict(historical_usage),
        monthly_bill=monthly_bill_to_dict(monthly_bill),
        billing_outlook=billing_outlook,
        energy_impact=energy_impact,
    )


def load_reconciliation_entries():
    """Use the newest local Firebase snapshot for a stable bill-to-meter comparison."""
    if LOCAL_APPLICATION_SNAPSHOT_PATH.is_file():
        try:
            payload = json.loads(LOCAL_APPLICATION_SNAPSHOT_PATH.read_text(encoding="utf-8"))
            entries = hydrate_entries(payload.get("daily_entries", []))
            if entries:
                return entries, payload.get("generated_at", "local snapshot")
        except (OSError, ValueError, KeyError):
            pass
    return build_sample_entries(), "starter records"

@main_blueprint.route("/nyseg-net-metering")
def nyseg_net_metering():
    entries, data_as_of = load_reconciliation_entries()
    return render_template(
        "nyseg_net_metering.html",
        page_name="nyseg-net-metering",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        report=build_net_metering_report(),
        reconciliation=build_net_metering_reconciliation(entries),
        data_as_of=data_as_of,
        usage_report=build_nyseg_interval_usage_report(),
    )


@main_blueprint.route("/nyseg-usage")
def nyseg_usage():
    return redirect(url_for("main.nyseg_net_metering"))

def build_meter_file_reconciliation(interval_file: dict) -> dict:
    """Explain the difference between a cumulative smart meter and delayed NYSEG CSV data."""
    # This is the on-site meter snapshot supplied on October 8.  It is kept
    # separate from the NYSEG file because NYSEG publishes delayed intervals,
    # while the meter is a cumulative, near-real-time register.
    snapshot = {
        "reading_date": "2026-10-08",
        "activation_date": "2026-07-09",
        "solar_produced_kwh": 5079.0,
        "m01_kwh": 1421.0,
        "m02_kwh": 3495.0,
    }
    daily_rows = interval_file.get("daily_rows", [])
    file_m01 = sum(float(row.get("Delivered") or 0.0) for row in daily_rows)
    file_m02 = sum(float(row.get("Received") or 0.0) for row in daily_rows)
    dates = sorted(str(row.get("Date")) for row in daily_rows if row.get("Date"))
    self_consumed = max(0.0, snapshot["solar_produced_kwh"] - snapshot["m02_kwh"])
    # The downloaded NYSEG file begins on July 31. These values come from
    # smart-meter history for the solar-producing part of July 1–30 (July
    # 10–30; solar was not producing July 1–9).
    excluded_production = 1420.267
    excluded_import = 204.0
    excluded_export = 731.0
    excluded_self_consumed = max(0.0, excluded_production - excluded_export)
    tracker_rate = 0.24
    historic_july_kwh = 1005.0
    return {
        **snapshot,
        "file_start": dates[0] if dates else None,
        "file_end": dates[-1] if dates else None,
        "file_m01_kwh": file_m01,
        "file_m02_kwh": file_m02,
        "m01_not_in_file_kwh": max(0.0, snapshot["m01_kwh"] - file_m01),
        "m02_not_in_file_kwh": max(0.0, snapshot["m02_kwh"] - file_m02),
        "smart_net_export_kwh": snapshot["m02_kwh"] - snapshot["m01_kwh"],
        "file_net_export_kwh": file_m02 - file_m01,
        "self_consumed_kwh": self_consumed,
        "self_consumption_percent": (self_consumed / snapshot["solar_produced_kwh"] * 100)
        if snapshot["solar_produced_kwh"] else 0.0,
        "excluded_period": {
            "solar_dates": "July 10–30, 2026",
            "production_kwh": excluded_production,
            "import_kwh": excluded_import,
            "export_kwh": excluded_export,
            "net_export_kwh": excluded_export - excluded_import,
            "self_consumed_kwh": excluded_self_consumed,
            "self_consumed_value": excluded_self_consumed * tracker_rate,
            "export_value": excluded_export * tracker_rate,
            "estimated_solar_value": (excluded_self_consumed + excluded_export) * tracker_rate,
            "tracker_rate": tracker_rate,
            "historic_july_kwh": historic_july_kwh,
            "historic_july_value": historic_july_kwh * tracker_rate,
        },
    }


# Peak instantaneous global horizontal irradiance (W/m²), read from the
# Open-Meteo historical hourly archive for Yorktown Heights on 2026-10-20.
# The Daily Entry lookup uses the same shortwave_radiation_instant field.
# https://archive-api.open-meteo.com/v1/archive?latitude=41.2706&longitude=-73.7774&start_date=2026-10-03&end_date=2026-10-11&hourly=shortwave_radiation_instant&timezone=America%2FNew_York
HISTORICAL_IRRADIANCE_PEAKS = {
    "2026-10-03": 717, "2026-10-04": 310, "2026-10-05": 699,
    "2026-10-06": 710, "2026-10-07": 697, "2026-10-08": 692,
    "2026-10-09": 691, "2026-10-10": 623, "2026-10-11": 59,
}

_recent_irradiance_cache = {"key": None, "expires": datetime.min.replace(tzinfo=timezone.utc), "values": {}}
_recent_weather_cache = {"key": None, "expires": datetime.min.replace(tzinfo=timezone.utc), "values": {}}

OPEN_METEO_WEATHER_LABELS = {
    0: "Clear sky", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Fog", 51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain", 71: "Light snow", 73: "Snow",
    75: "Heavy snow", 80: "Rain showers", 81: "Rain showers", 82: "Heavy showers",
    95: "Thunderstorm", 96: "Thunderstorm", 99: "Thunderstorm",
}


def recent_open_meteo_weather(days: List[str]) -> Dict[str, Dict[str, object]]:
    """Fill missing recent weather from Open-Meteo's daily archive/forecast."""
    today = tracker_today()
    recent = sorted({day for day in days if (today - timedelta(days=14)).isoformat() <= day <= today.isoformat()})
    if not recent:
        return {}
    key = (recent[0], recent[-1])
    now = datetime.now(timezone.utc)
    if _recent_weather_cache["key"] == key and now < _recent_weather_cache["expires"]:
        return _recent_weather_cache["values"]
    query = urlencode({
        "latitude": YORKTOWN_LATITUDE,
        "longitude": YORKTOWN_LONGITUDE,
        "start_date": recent[0],
        "end_date": recent[-1],
        "daily": "weather_code,temperature_2m_max,temperature_2m_min",
        "temperature_unit": "fahrenheit",
        "timezone": "America/New_York",
    })
    values: Dict[str, Dict[str, object]] = {}
    try:
        with urlopen(f"https://historical-forecast-api.open-meteo.com/v1/forecast?{query}", timeout=8) as response:
            daily = json.load(response).get("daily", {})
        for day, code, high, low in zip(
            daily.get("time", []), daily.get("weather_code", []),
            daily.get("temperature_2m_max", []), daily.get("temperature_2m_min", []),
        ):
            values[str(day)] = {
                "condition": OPEN_METEO_WEATHER_LABELS.get(int(code or 0), "Weather data"),
                "high_f": high,
                "low_f": low,
            }
    except (OSError, ValueError, TypeError, KeyError):
        values = {}
    _recent_weather_cache.update(key=key, expires=now + timedelta(minutes=30 if values else 5), values=values)
    return values


def recent_open_meteo_irradiance_peaks(days: List[str]) -> Dict[str, int]:
    """Fill missing grid days from historical hourly GHI, with live forecast fallback."""
    today = tracker_today()
    recent = sorted({day for day in days if (today - timedelta(days=14)).isoformat() <= day <= today.isoformat()})
    if not recent:
        return {}
    key = (recent[0], recent[-1])
    now = datetime.now(timezone.utc)
    if _recent_irradiance_cache["key"] == key and now < _recent_irradiance_cache["expires"]:
        return _recent_irradiance_cache["values"]
    query = urlencode({
        "latitude": YORKTOWN_LATITUDE,
        "longitude": YORKTOWN_LONGITUDE,
        "start_date": recent[0],
        "end_date": recent[-1],
        "hourly": "shortwave_radiation_instant",
        "timezone": "America/New_York",
    })

    def peaks_from(endpoint: str) -> Dict[str, int]:
        with urlopen(f"{endpoint}?{query}", timeout=8) as response:
            hourly = json.load(response).get("hourly", {})
        values: Dict[str, int] = {}
        for timestamp, irradiance in zip(hourly.get("time", []), hourly.get("shortwave_radiation_instant", [])):
            if irradiance is not None:
                day = str(timestamp)[:10]
                values[day] = max(values.get(day, 0), round(float(irradiance)))
        return values

    try:
        # This endpoint retains actual, recently completed days after the live
        # forecast window changes, so the grid keeps its daily irradiance peak.
        values = peaks_from("https://historical-forecast-api.open-meteo.com/v1/forecast")
    except (OSError, ValueError, TypeError, KeyError):
        try:
            # Keep the live service as a short-term fallback for today's data.
            values = peaks_from("https://api.open-meteo.com/v1/forecast")
        except (OSError, ValueError, TypeError, KeyError):
            values = {}
    _recent_irradiance_cache.update(
        key=key,
        expires=now + timedelta(minutes=30 if values else 5),
        values=values,
    )
    return values

YORKTOWN_LATITUDE = 41.2706
YORKTOWN_LONGITUDE = -73.7774
YORKTOWN_TIMEZONE = gettz("America/New_York")


def yorktown_sun_elevation(moment: datetime) -> float:
    """Sun altitude above the horizon, using the same solar-position model as the sky view."""
    instant = moment.astimezone(timezone.utc)
    days = instant.timestamp() / 86400 + 2440587.5 - 2451545.0
    radians = math.radians
    mean_longitude = (280.46 + 0.9856474 * days) % 360
    mean_anomaly = (357.528 + 0.9856003 * days) % 360
    ecliptic_longitude = (mean_longitude + 1.915 * math.sin(radians(mean_anomaly))
                          + 0.02 * math.sin(radians(2 * mean_anomaly))) % 360
    obliquity = 23.439 - 0.0000004 * days
    right_ascension = math.degrees(math.atan2(
        math.cos(radians(obliquity)) * math.sin(radians(ecliptic_longitude)),
        math.cos(radians(ecliptic_longitude)),
    )) % 360
    declination = math.asin(math.sin(radians(obliquity)) * math.sin(radians(ecliptic_longitude)))
    sidereal = (280.46061837 + 360.98564736629 * days + YORKTOWN_LONGITUDE) % 360
    hour_angle = (sidereal - right_ascension + 180) % 360 - 180
    sine_elevation = (math.sin(radians(YORKTOWN_LATITUDE)) * math.sin(declination)
                      + math.cos(radians(YORKTOWN_LATITUDE)) * math.cos(declination)
                      * math.cos(radians(hour_angle)))
    return math.degrees(math.asin(max(-1.0, min(1.0, sine_elevation))))


def daily_peak_sun_elevation(day: str) -> float:
    local_day = date.fromisoformat(day)
    local_start = datetime.combine(local_day, datetime.min.time(), YORKTOWN_TIMEZONE)
    return max(yorktown_sun_elevation(local_start + timedelta(minutes=minute))
               for minute in range(0, 24 * 60, 5))


def yorktown_daylight_minutes(day: str) -> int:
    """Minutes between local sunrise and sunset, including solar refraction."""
    local_day = date.fromisoformat(day)
    local_start = datetime.combine(local_day, datetime.min.time(), YORKTOWN_TIMEZONE)
    horizon = -0.833  # Solar disc and atmospheric refraction at sunrise/sunset.
    crossings = []
    previous_minute = 0
    previous_height = yorktown_sun_elevation(local_start) - horizon
    for minute in range(5, 24 * 60 + 1, 5):
        height = yorktown_sun_elevation(local_start + timedelta(minutes=minute)) - horizon
        if (previous_height <= 0 < height) or (previous_height >= 0 > height):
            fraction = -previous_height / (height - previous_height)
            crossings.append(previous_minute + 5 * fraction)
        previous_minute, previous_height = minute, height
    return round(crossings[-1] - crossings[0]) if len(crossings) == 2 else 0


@main_blueprint.route("/nyseg-usage-file")
@main_blueprint.route("/nyseg-usage-file/daily")
def nyseg_usage_file():
    interval_file = load_nyseg_interval_file_rows()
    grouped = request.path.endswith("/daily")
    sunrun_by_date = load_sunrun_daily_production().get("by_date", {})
    entry_weather, entry_source = load_reconciliation_entries()
    irradiance_by_date = {
        entry.entry_date.isoformat(): entry.irradiance_peak_wm2
        for entry in entry_weather
        if entry_source != "starter records" and entry.irradiance_peak_wm2 > 0
    }
    for day, peak in HISTORICAL_IRRADIANCE_PEAKS.items():
        irradiance_by_date.setdefault(day, peak)
    missing_recent_days = [
        row["Date"] for row in interval_file.get("daily_rows", [])
        if row["Date"] not in irradiance_by_date
    ]
    forecast_irradiance = recent_open_meteo_irradiance_peaks(missing_recent_days)
    for day, peak in forecast_irradiance.items():
        irradiance_by_date.setdefault(day, peak)
    peak_angle_by_date = {}
    daylight_by_date = {}
    weather_by_date = {
        entry.entry_date.isoformat(): {
            "condition": str(entry.weather or "Unknown").strip(),
            "high_f": entry.temperature_high_f,
            "low_f": entry.temperature_low_f,
        }
        for entry in entry_weather
    }
    # The legacy weather archive fills in completed-day weather where the
    # Firebase Daily Entry still has an unknown condition or no high/low.
    try:
        legacy_weather = json.loads(LEGACY_WEATHER_HISTORY_PATH.read_text(encoding="utf-8"))
        for item in legacy_weather.get("entries", []):
            day = str(item.get("date") or "")
            if not day:
                continue
            details = weather_by_date.setdefault(day, {"condition": "Unknown", "high_f": None, "low_f": None})
            condition = str(item.get("weather") or "").strip()
            if condition and details["condition"] in {"", "Unknown"}:
                details["condition"] = condition
            if details["high_f"] is None:
                details["high_f"] = item.get("high_f")
            if details["low_f"] is None:
                details["low_f"] = item.get("low_f")
    except (OSError, ValueError, AttributeError):
        pass
    missing_weather_days = [
        row["Date"] for row in interval_file.get("daily_rows", [])
        if (
            row["Date"] not in weather_by_date
            or weather_by_date[row["Date"]].get("condition") in {"", "Unknown"}
            or weather_by_date[row["Date"]].get("high_f") is None
            or weather_by_date[row["Date"]].get("low_f") is None
        )
    ]
    for day, details in recent_open_meteo_weather(missing_weather_days).items():
        existing = weather_by_date.setdefault(day, {"condition": "Unknown", "high_f": None, "low_f": None})
        if existing["condition"] in {"", "Unknown"}:
            existing["condition"] = details["condition"]
        if existing["high_f"] is None:
            existing["high_f"] = details["high_f"]
        if existing["low_f"] is None:
            existing["low_f"] = details["low_f"]
    for row in [*interval_file.get("daily_rows", []), *interval_file.get("rows", [])]:
        if row["Date"] not in daylight_by_date:
            daylight_by_date[row["Date"]] = yorktown_daylight_minutes(row["Date"])
        row["daylight_minutes"] = daylight_by_date[row["Date"]]
        row["sunrun_power_kwh"] = sunrun_by_date.get(row["Date"], {}).get("production_kwh")
        row["daily_irradiance_wm2"] = irradiance_by_date.get(row["Date"])
        row["daily_irradiance_source"] = "Open-Meteo historical forecast hourly data" if row["Date"] in forecast_irradiance else "Saved Daily Entry or historical archive" if row["daily_irradiance_wm2"] is not None else "Unavailable"
        if grouped or "Start Time" not in row:
            if row["Date"] not in peak_angle_by_date:
                peak_angle_by_date[row["Date"]] = daily_peak_sun_elevation(row["Date"])
            row["sun_elevation_deg"] = peak_angle_by_date[row["Date"]]
        else:
            try:
                interval_start = datetime.fromisoformat(str(row["Start Time"]))
                if interval_start.tzinfo is None:
                    interval_start = interval_start.replace(tzinfo=YORKTOWN_TIMEZONE)
                row["sun_elevation_deg"] = yorktown_sun_elevation(interval_start + timedelta(minutes=30))
            except (TypeError, ValueError):
                row["sun_elevation_deg"] = None
        weather = weather_by_date.get(row["Date"], {"condition": "Unknown", "high_f": None, "low_f": None})
        row["weather_condition"] = weather["condition"]
        row["weather_high_f"] = weather["high_f"]
        row["weather_low_f"] = weather["low_f"]
        # NYSEG's supplied Net is Delivered − Received, the same measure as
        # M01 − M02.  The grid uses this explicit name for the visible column.
        row["m01_m02_diff"] = -float(row["m02_m01_diff"])

    # EDC is the daily estimated consumption: solar production + M01 import −
    # M02 export.  Its running total follows the same oldest-to-newest order
    # used by the running NYSEG M01 and M02 values.
    running_edc = 0.0
    for row in reversed(interval_file.get("daily_rows", [])):
        production = row.get("sunrun_power_kwh")
        if production is None:
            row["edc_kwh"] = None
            row["running_edc_kwh"] = None
            continue
        edc_kwh = float(production) + float(row["Delivered"]) - float(row["Received"])
        running_edc += edc_kwh
        row["edc_kwh"] = edc_kwh
        row["running_edc_kwh"] = running_edc
    electric_rate = AppConfig().current_electric_rate
    running_net_cost = 0.0
    for row in reversed(interval_file.get("daily_rows", [])):
        running_net_cost += (float(row["Delivered"]) - float(row["Received"])) * electric_rate
        row["running_net_cost"] = running_net_cost
    chart_rows = [
        {
            "date": row["Date"],
            "production_kwh": sunrun_by_date.get(row["Date"], {}).get("production_kwh"),
            "delivered_kwh": row["Delivered"],
            "received_kwh": row["Received"],
            "weather_condition": row.get("weather_condition") or "Unknown",
            "weather_high_f": row.get("weather_high_f"),
            "weather_low_f": row.get("weather_low_f"),
            "irradiance_wm2": row.get("daily_irradiance_wm2"),
            "sun_elevation_deg": row.get("sun_elevation_deg"),
            "edc_kwh": (
                sunrun_by_date.get(row["Date"], {}).get("production_kwh", 0.0)
                + float(row["Delivered"])
                - float(row["Received"])
                if row["Date"] in sunrun_by_date
                else None
            ),
            "import_cost": float(row["Delivered"]) * electric_rate,
            "export_credit": float(row["Received"]) * electric_rate,
            "net_cost": (float(row["Delivered"]) - float(row["Received"])) * electric_rate,
        }
        for row in sorted(interval_file.get("daily_rows", []), key=lambda row: row["Date"], reverse=True)
    ]
    hourly_chart_rows = []
    for row in interval_file.get("rows", []):
        try:
            hour = datetime.fromisoformat(str(row["Start Time"])).hour
        except (KeyError, TypeError, ValueError):
            continue
        hourly_chart_rows.append({
            "date": row["Date"],
            "hour": hour,
            "import_kwh": float(row["Delivered"]),
            "export_kwh": float(row["Received"]),
        })
    monthly_costs: dict[str, dict] = {}
    for row in chart_rows:
        month_key = row["date"][:7]
        summary = monthly_costs.setdefault(month_key, {
            "m01_kwh": 0.0,
            "m02_kwh": 0.0,
            "production_kwh": 0.0,
            "edc_kwh": 0.0,
        })
        summary["m01_kwh"] += row["delivered_kwh"]
        summary["m02_kwh"] += row["received_kwh"]
        summary["production_kwh"] += float(row["production_kwh"] or 0.0)
        summary["edc_kwh"] += float(row["edc_kwh"] or 0.0)
    monthly_net_charges = [
        {
            "month": date.fromisoformat(f"{month_key}-01").strftime("%B %Y"),
            "m01_kwh": values["m01_kwh"],
            "m02_kwh": values["m02_kwh"],
            "production_kwh": values["production_kwh"],
            "edc_kwh": values["edc_kwh"],
            "import_cost": values["m01_kwh"] * electric_rate,
            "export_value": values["m02_kwh"] * electric_rate,
            "net_cost": (values["m01_kwh"] - values["m02_kwh"]) * electric_rate,
        }
        for month_key, values in sorted(monthly_costs.items(), reverse=True)
    ]
    monthly_meter_totals = [
        {
            **month,
            "combined_kwh": month["m01_kwh"] + month["m02_kwh"],
        }
        for month in monthly_net_charges
    ]
    meter_totals = {
        "m01_kwh": sum(month["m01_kwh"] for month in monthly_meter_totals),
        "m02_kwh": sum(month["m02_kwh"] for month in monthly_meter_totals),
        "production_kwh": sum(month["production_kwh"] for month in monthly_meter_totals),
        "edc_kwh": sum(month["edc_kwh"] for month in monthly_meter_totals),
    }
    meter_totals["combined_kwh"] = meter_totals["m01_kwh"] + meter_totals["m02_kwh"]
    yearly_energy: dict[str, dict] = {}
    for row in chart_rows:
        year = row["date"][:4]
        summary = yearly_energy.setdefault(year, {
            "year": year,
            "imported_kwh": 0.0,
            "exported_kwh": 0.0,
            "produced_kwh": 0.0,
            "consumed_kwh": 0.0,
        })
        summary["imported_kwh"] += float(row["delivered_kwh"] or 0.0)
        summary["exported_kwh"] += float(row["received_kwh"] or 0.0)
        summary["produced_kwh"] += float(row["production_kwh"] or 0.0)
        summary["consumed_kwh"] += float(row["edc_kwh"] or 0.0)
    yearly_energy_rows = [yearly_energy[year] for year in sorted(yearly_energy)]
    lifetime_energy = {
        "imported_kwh": meter_totals["m01_kwh"],
        "exported_kwh": meter_totals["m02_kwh"],
        "produced_kwh": meter_totals["production_kwh"],
        "consumed_kwh": meter_totals["edc_kwh"],
        "net_imported_kwh": meter_totals["m01_kwh"] - meter_totals["m02_kwh"],
        "grid_dependence_pct": (meter_totals["m01_kwh"] / meter_totals["edc_kwh"] * 100) if meter_totals["edc_kwh"] > 0 else 0.0,
        "solar_coverage_pct": (max(0.0, meter_totals["production_kwh"] - meter_totals["m02_kwh"]) / meter_totals["edc_kwh"] * 100) if meter_totals["edc_kwh"] > 0 else 0.0,
        "co2_avoided_lb": meter_totals["production_kwh"] * 0.855,
    }
    daily_dates = sorted(row["Date"] for row in interval_file.get("daily_rows", []))
    net_charge_summary = {
        "import_kwh": meter_totals["m01_kwh"],
        "export_kwh": meter_totals["m02_kwh"],
        "net_cost": (meter_totals["m01_kwh"] - meter_totals["m02_kwh"]) * electric_rate,
        "first_date": daily_dates[0] if daily_dates else None,
        "last_date": daily_dates[-1] if daily_dates else None,
        "day_count": len(daily_dates),
        "interval_count": len(interval_file.get("rows", [])),
    }
    # The newest complete day gives the downloaded-file page a quick visual
    # explanation of where energy came from and where it went.
    # The day selector follows the downloaded NYSEG file, even when SunRun
    # production has not yet arrived for a particular day.  That keeps the
    # selected date visible and lets the grid values remain reviewable.
    flow_dates = sorted(row["date"] for row in chart_rows)
    requested_flow_date = request.args.get("flow_date")
    flow_row = next(
        (row for row in chart_rows if row["date"] == requested_flow_date),
        None,
    )
    if flow_row is None:
        # Prefer the latest downloaded NYSEG day that already has the same
        # weather context displayed in the grid.  The SunRun portal can have
        # a newer pending row before NYSEG and weather data are complete.
        flow_row = next(
            (
                row for row in chart_rows
                if row.get("weather_condition") not in {None, "", "Unknown"}
                and row.get("weather_high_f") is not None
                and row.get("weather_low_f") is not None
                and row.get("irradiance_wm2") is not None
                and row.get("sun_elevation_deg") is not None
            ),
            chart_rows[0] if chart_rows else None,
        )
    energy_flow = None
    if flow_row:
        imported_kwh = float(flow_row.get("delivered_kwh") or 0.0)
        produced_kwh = float(flow_row.get("production_kwh") or 0.0)
        exported_kwh = float(flow_row.get("received_kwh") or 0.0)
        consumed_kwh = float(flow_row.get("edc_kwh") or 0.0)
        solar_used_kwh = max(0.0, produced_kwh - exported_kwh)
        energy_flow = {
            "date": flow_row["date"],
            "imported_kwh": imported_kwh,
            "produced_kwh": produced_kwh,
            "consumed_kwh": consumed_kwh,
            "exported_kwh": exported_kwh,
            "grid_dependence_pct": (imported_kwh / consumed_kwh * 100) if consumed_kwh > 0 else 0.0,
            "solar_coverage_pct": (solar_used_kwh / consumed_kwh * 100) if consumed_kwh > 0 else 0.0,
            "weather_condition": flow_row.get("weather_condition") or "Unknown",
            "weather_high_f": flow_row.get("weather_high_f"),
            "weather_low_f": flow_row.get("weather_low_f"),
            "irradiance_wm2": flow_row.get("irradiance_wm2"),
            "sun_elevation_deg": flow_row.get("sun_elevation_deg"),
        }
    return render_template(
        "nyseg_usage_file.html",
        page_name="nyseg-usage-file",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        interval_file=interval_file,
        rows=interval_file.get("daily_rows" if grouped else "rows", []),
        grouped=grouped,
        chart_rows=chart_rows,
        hourly_chart_rows=hourly_chart_rows,
        electric_rate=electric_rate,
        monthly_net_charges=monthly_net_charges,
        net_charge_summary=net_charge_summary,
        monthly_meter_totals=monthly_meter_totals,
        meter_totals=meter_totals,
        energy_flow=energy_flow,
        flow_dates=flow_dates,
        lifetime_energy=lifetime_energy,
        yearly_energy_rows=yearly_energy_rows,
        nyseg_sync_status=load_nyseg_daily_sync_status(),
        bill_summary=build_bill_summary_report(),
        meter_reconciliation=build_meter_file_reconciliation(interval_file),
        sunrun_runs=load_sunrun_recent_runs(),
        nyseg_runs=load_nyseg_recent_runs(),
    )


@main_blueprint.route("/api/nyseg-downloads/latest", methods=["POST"])
def process_latest_nyseg_download_api():
    """Promote a manually downloaded NYSEG CSV to the tracker source file."""
    try:
        source, rows = latest_manual_nyseg_download()
    except FileNotFoundError as error:
        return jsonify({"error": str(error)}), 404

    destination = DEFAULT_INTERVAL_USAGE_PATH
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() != destination.resolve() and destination.is_file():
        archive = destination.parent / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(destination, archive / f"NYSEG_Daily_Usage_Data_{stamp}.csv")
    temporary = destination.with_suffix(".manual.partial.csv")
    shutil.copy2(source, temporary)
    temporary.replace(destination)
    return jsonify({
        "filename": source.name,
        "rows": rows,
        "source_modified_at": datetime.fromtimestamp(source.stat().st_mtime).astimezone().isoformat(timespec="seconds"),
        "destination": str(destination),
    })


@main_blueprint.route("/nyseg-bill-summary")
def nyseg_bill_summary():
    interval_file = load_nyseg_interval_file_rows()
    return render_template(
        "nyseg_bill_summary.html",
        page_name="nyseg-usage-file",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        bill_summary=build_bill_summary_report(),
        meter_reconciliation=build_meter_file_reconciliation(interval_file),
    )


@main_blueprint.route("/api/nyseg-daily-sync-status")
def nyseg_daily_sync_status_api():
    clear_stale_nyseg_sync_state()
    response = jsonify(load_nyseg_daily_sync_status() or {"status": "idle"})
    response.headers["Cache-Control"] = "no-store"
    return response


@main_blueprint.route("/api/nyseg-daily-sync-log")
def nyseg_daily_sync_log_api():
    try:
        raw = NYSEG_DAILY_SYNC_LOG_PATH.read_bytes()
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        lines = raw.decode(encoding, errors="replace").splitlines()[-80:]
    except OSError:
        lines = ["No NYSEG sync activity has been recorded yet."]
    response = jsonify({"lines": lines})
    response.headers["Cache-Control"] = "no-store"
    return response


def _log_tail(path: Path, empty_message: str) -> list:
    try:
        raw = path.read_bytes()
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        return raw.decode(encoding, errors="replace").splitlines()[-80:]
    except OSError:
        return [empty_message]


@main_blueprint.route("/api/daily-sync-activity")
def daily_sync_activity_api():
    """Return the live log for the process currently using the shared activity pane."""
    try:
        manual_run = json.loads(SUNRUN_MANUAL_RUN_STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        manual_run = {}

    started_at = str(manual_run.get("started_at") or "")
    if started_at:
        log_path = Path(str(SUNRUN_DAILY_LOG_PATH).format(started_at[:10]))
        try:
            history = json.loads(SUNRUN_LOAD_HISTORY_PATH.read_text(encoding="utf-8")).get("records", [])
        except (OSError, ValueError, AttributeError):
            history = []
        completed = next(
            (row for row in reversed(history) if str(row.get("started_at") or "") >= started_at[:19]),
            None,
        )
        payload = {
            "process": "SunRun daily production",
            "running": completed is None,
            "completed": completed is not None,
            "status": completed.get("status") if completed else "Running",
            "lines": _log_tail(log_path, "SunRun workflow is starting; waiting for activity output."),
        }
        if completed is not None:
            try:
                SUNRUN_MANUAL_RUN_STATUS_PATH.unlink()
            except FileNotFoundError:
                pass
        response = jsonify(payload)
        response.headers["Cache-Control"] = "no-store"
        return response

    response = jsonify({
        "process": "NYSEG daily sync",
        "running": NYSEG_DAILY_SYNC_LOCK_PATH.is_file() or NYSEG_DAILY_SYNC_PROCESS_PATH.is_file(),
        "completed": False,
        "lines": _log_tail(NYSEG_DAILY_SYNC_LOG_PATH, "No NYSEG sync activity has been recorded yet."),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@main_blueprint.route("/sunrun-daily-load-log")
def sunrun_daily_load_log_view():
    runs = load_sunrun_all_runs()
    latest = runs[0] if runs else {}
    log_date = latest.get("date")
    log_path = SUNRUN_DAILY_LOG_PATH.with_name(
        SUNRUN_DAILY_LOG_PATH.name.format(log_date)
    ) if log_date else None
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path else "No SunRun workflow activity has been recorded yet."
    except OSError:
        log_text = "No detailed log file is available for the latest SunRun run."
    source_rows = [
        row for row in load_sunrun_daily_production().get("rows", [])
        if row.get("available")
    ][-14:]
    source_rows.reverse()
    return render_template(
        "sunrun_daily_load_log.html",
        runs=runs,
        latest=latest,
        source_rows=source_rows,
        log_text=log_text,
        page_name="nyseg-usage-file",
        bootstrap_data=build_bootstrap_data(),
    )


@main_blueprint.route("/nyseg-daily-sync-log")
def nyseg_daily_sync_log_view():
    try:
        raw = NYSEG_DAILY_SYNC_LOG_PATH.read_bytes()
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        log_text = raw.decode(encoding, errors="replace")
    except OSError:
        log_text = "No NYSEG sync activity has been recorded yet."
    return render_template(
        "nyseg_daily_sync_log.html",
        log_text=log_text,
        page_name="nyseg-usage-file",
        bootstrap_data=build_bootstrap_data(),
    )


@main_blueprint.route("/api/nyseg-daily-sync/clear", methods=["POST"])
def nyseg_daily_sync_clear_api():
    """Clear the visible sync outcome and diagnostics without touching usage data."""
    clear_stale_nyseg_sync_state()
    if NYSEG_DAILY_SYNC_LOCK_PATH.is_file() or NYSEG_DAILY_SYNC_PROCESS_PATH.is_file():
        return jsonify({"error": "A NYSEG sync is running and its activity cannot be cleared yet."}), 409
    NYSEG_DAILY_SYNC_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    NYSEG_DAILY_SYNC_STATUS_PATH.write_text(json.dumps({"status": "idle"}), encoding="utf-8")
    NYSEG_DAILY_SYNC_LOG_PATH.write_text("", encoding="utf-8")
    return jsonify({"cleared": True})


@main_blueprint.route("/api/nyseg-daily-sync/run", methods=["POST"])
def nyseg_daily_sync_run_api():
    if not NYSEG_MANUAL_RUN_SCRIPT_PATH.is_file():
        return jsonify({"error": "The NYSEG Manual Run script is unavailable."}), 404
    clear_stale_nyseg_sync_state()
    if NYSEG_DAILY_SYNC_LOCK_PATH.is_file() or NYSEG_DAILY_SYNC_PROCESS_PATH.is_file():
        return jsonify({"error": "NYSEG sync is already running. Review the live activity log below."}), 409
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    NYSEG_DAILY_SYNC_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    NYSEG_DAILY_SYNC_STATUS_PATH.write_text(
        json.dumps({"status": "running", "started_at": started_at}, indent=2), encoding="utf-8"
    )
    NYSEG_DAILY_SYNC_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    NYSEG_DAILY_SYNC_LOG_PATH.write_text(
        f"[{started_at}] Starting NYSEG Manual Run\n"
        "Step 0/6: Preparing NYSEG_File_Download_Test.py. No M01/M02 import, email, history, or housekeeping will run.\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, str(NYSEG_MANUAL_RUN_SCRIPT_PATH)],
        cwd=NYSEG_MANUAL_RUN_SCRIPT_PATH.parent,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    NYSEG_DAILY_SYNC_PROCESS_PATH.write_text(
        json.dumps({"pid": process.pid, "started_at": started_at}), encoding="utf-8"
    )
    return jsonify({"started": True})


@main_blueprint.route("/api/sunrun-daily-run/run", methods=["POST"])
def sunrun_daily_run_api():
    """Start the same Windows task used by the daily SunRun schedule."""
    try:
        result = subprocess.run(
            ["schtasks", "/Run", "/TN", SUNRUN_DAILY_TASK_NAME],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return jsonify({"error": f"Could not start the SunRun workflow: {error}"}), 500
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "Task Scheduler did not start the SunRun workflow.").strip()
        return jsonify({"error": detail}), 409
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    SUNRUN_MANUAL_RUN_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SUNRUN_MANUAL_RUN_STATUS_PATH.write_text(json.dumps({"started_at": started_at}), encoding="utf-8")
    return jsonify({
        "started": True,
        "message": "SunRun daily download started. Refresh this page after it finishes to see the result.",
    })


@main_blueprint.route("/api/nyseg-daily-sync/process-saved-file", methods=["POST"])
def nyseg_daily_sync_process_saved_file_api():
    """Run the second NYSEG workflow step against the CSV from Manual Run."""
    if not NYSEG_DAILY_SYNC_WORKFLOW_PATH.is_file():
        return jsonify({"error": "The NYSEG post-download workflow is unavailable."}), 404
    clear_stale_nyseg_sync_state()
    if NYSEG_DAILY_SYNC_LOCK_PATH.is_file() or NYSEG_DAILY_SYNC_PROCESS_PATH.is_file():
        return jsonify({"error": "NYSEG sync is already running. Review the live activity log below."}), 409
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    NYSEG_DAILY_SYNC_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    NYSEG_DAILY_SYNC_STATUS_PATH.write_text(
        json.dumps({"status": "running", "operation": "process", "stage": "validate", "started_at": started_at}, indent=2),
        encoding="utf-8",
    )
    NYSEG_DAILY_SYNC_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    NYSEG_DAILY_SYNC_LOG_PATH.write_text(
        f"[{started_at}] Processing the CSV from the last successful NYSEG Manual Run\n"
        "Step 2/2: Validating M01/M02, updating Firebase and dashboards, recording history, sending email, and completing housekeeping.\n",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, str(NYSEG_DAILY_SYNC_WORKFLOW_PATH), "--skip-download", "--log-path", str(NYSEG_DAILY_SYNC_LOG_PATH)],
        cwd=NYSEG_DAILY_SYNC_WORKFLOW_PATH.parent,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    NYSEG_DAILY_SYNC_PROCESS_PATH.write_text(
        json.dumps({"pid": process.pid, "started_at": started_at}), encoding="utf-8"
    )
    return jsonify({"started": True, "message": "Processing the saved NYSEG CSV."})


@main_blueprint.route("/api/nyseg-daily-sync/stop", methods=["POST"])
def nyseg_daily_sync_stop_api():
    pid = nyseg_sync_process_pid()
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True, check=False)
    for path in (NYSEG_DAILY_SYNC_LOCK_PATH, NYSEG_DAILY_SYNC_PROCESS_PATH):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    NYSEG_DAILY_SYNC_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    stopped_at = datetime.now().astimezone().isoformat(timespec="seconds")
    NYSEG_DAILY_SYNC_STATUS_PATH.write_text(json.dumps({"status": "stopped", "completed_at": stopped_at}), encoding="utf-8")
    with NYSEG_DAILY_SYNC_LOG_PATH.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"[{stopped_at}] NYSEG daily sync stopped by user.\n")
    return jsonify({"stopped": bool(pid)})

@main_blueprint.route("/nyseg-reconciliation")
def nyseg_reconciliation():
    return redirect(url_for("main.nyseg_net_metering"))

@main_blueprint.route("/entries")
def entries():
    return render_template(
        "entries.html",
        page_name="entries",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        entries=list(reversed(build_sample_entries())),
        weather_options=WEATHER_OPTIONS,
    )


@main_blueprint.route("/settings")
def settings():
    return render_template(
        "settings.html",
        page_name="settings",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        config=AppConfig(),
    )


@main_blueprint.route("/contract-summary")
def contract_summary():
    return render_template(
        "contract_summary.html",
        page_name="contract-summary",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        contract_summary=build_contract_summary(),
    )


@main_blueprint.route("/dictionary")
def dictionary():
    return render_template(
        "dictionary.html",
        page_name="dictionary",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
    )


@main_blueprint.route("/light-bulbs")
def light_bulbs():
    return render_template(
        "light_bulbs.html",
        page_name="light-bulbs",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        reference_data=load_light_bulbs(),
    )


@main_blueprint.route("/electricity-usage")
def electricity_usage():
    return render_template(
        "electricity_usage.html",
        page_name="electricity-usage",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        reference_data=load_electricity_usage(),
    )


@main_blueprint.route("/circuit-breakers")
def circuit_breakers():
    static_view = request.args.get("static") == "1"
    return render_template(
        "circuit_breakers.html",
        page_name="circuit-breakers",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        reference_data=load_circuit_breakers(),
        static_view=static_view,
    )


@main_blueprint.route("/documents/circuit-breakers/file")
def circuit_breakers_file():
    if not CIRCUIT_BREAKER_DIRECTORY_PATH.exists():
        return Response("Circuit breaker directory PDF is not available.", status=404)
    return send_file(
        CIRCUIT_BREAKER_DIRECTORY_PATH,
        as_attachment=False,
        mimetype="application/pdf",
    )


@main_blueprint.route("/appliances")
def appliances():
    return render_template(
        "appliances.html",
        page_name="appliances",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        appliances=load_appliance_summary(),
    )


@main_blueprint.route("/sunrun-production")
def sunrun_production():
    production_data = load_sunrun_daily_production()
    production_data.pop("source_path", None)
    return render_template(
        "sunrun_production.html",
        page_name="sunrun-production",
        local_snapshot_mode=False,
        bootstrap_data=build_bootstrap_data(),
        sunrun_production=production_data,
    )


@main_blueprint.route("/api/render/dashboard", methods=["POST"])
def render_dashboard_api():
    payload = request.get_json(force=True)
    entries = hydrate_entries(payload.get("entries", []))
    config = hydrate_config(payload.get("config", {}))
    firebase_status = payload.get("firebase_status", {})
    historical_usage = load_historical_usage_summary(
        expected_annual_home_usage_kwh=config.annual_home_usage_kwh
    )
    monthly_bill = load_monthly_bill_summary()
    html = render_dashboard(entries, config, firebase_status)
    return jsonify(
        {
            "html": html,
            "ai_status": get_ai_status(),
            "historical_usage": historical_usage_to_dict(historical_usage),
            "monthly_bill": monthly_bill_to_dict(monthly_bill),
        }
    )


@main_blueprint.route("/api/ai/ask", methods=["POST"])
def ai_ask():
    payload = request.get_json(force=True)
    question = str(payload.get("question", "")).strip()
    entries = hydrate_entries(payload.get("entries", []))
    config = hydrate_config(payload.get("config", {}))

    if not question:
        return jsonify(
            {
                "title": "AI Solar Analyst",
                "answer": "Ask a question about production, guarantee tracking, savings, anomalies, or forecasts.",
                "bullets": get_ai_status()["suggested_prompts"],
                "provider": "rules",
                "openai_configured": get_ai_status()["openai_configured"],
            }
        )

    return jsonify(answer_question(question, entries, config))


@main_blueprint.route("/api/appliances")
def appliances_api():
    return jsonify(load_appliance_summary())


@main_blueprint.route("/api/appliances/save", methods=["POST"])
def appliances_save_api():
    payload = request.get_json(force=True)
    records = payload.get("records", [])
    return jsonify(save_appliance_records(records))


@main_blueprint.route("/api/reference/light-bulbs")
def light_bulbs_api():
    return jsonify(load_light_bulbs())


@main_blueprint.route("/api/reference/light-bulbs/save", methods=["POST"])
def light_bulbs_save_api():
    payload = request.get_json(force=True)
    return jsonify(save_light_bulbs(payload.get("records") or []))


@main_blueprint.route("/api/reference/electricity-usage")
def electricity_usage_api():
    return jsonify(load_electricity_usage())


@main_blueprint.route("/api/reference/electricity-usage/save", methods=["POST"])
def electricity_usage_save_api():
    payload = request.get_json(force=True)
    return jsonify(save_electricity_usage(payload))


@main_blueprint.route("/api/reference/circuit-breakers")
def circuit_breakers_api():
    return jsonify(load_circuit_breakers())


@main_blueprint.route("/api/reference/circuit-breakers/save", methods=["POST"])
def circuit_breakers_save_api():
    payload = request.get_json(force=True)
    return jsonify(save_circuit_breakers(payload))


@main_blueprint.route("/api/nyseg-meter-intervals")
def nyseg_meter_intervals_api():
    report = build_nyseg_interval_usage_report()
    anchor = None
    preview = []
    sunrun_by_date = load_sunrun_daily_production().get("by_date", {})
    if report["available"]:
        try:
            source_start = date.fromisoformat(report["source_start"])
            source_end = date.fromisoformat(report["source_end"])
            candidates = [
                entry for entry in FirestoreRepository().list_entries()
                if source_start <= entry.entry_date <= source_end
                and entry.lookup_source == "nyseg-hourly-intervals"
            ]
            if candidates:
                entry = max(candidates, key=lambda item: item.entry_date)
                anchor = {
                    "entry_date": entry.entry_date.isoformat(),
                    "meter_01_import_reading": entry.meter_01_import_reading,
                    "meter_02_export_reading": entry.meter_02_export_reading,
                    "meter_values_confirmed": True,
                }
                running_m01 = entry.meter_01_import_reading
                running_m02 = entry.meter_02_export_reading
                existing_dates = {item.entry_date for item in candidates}
                for row in reversed(report.get("daily", [])):
                    row_date = date.fromisoformat(row["date"])
                    if row_date <= entry.entry_date:
                        continue
                    running_m01 += row["import_kwh"]
                    running_m02 += row["export_kwh"]
                    preview.append({
                        "date": row["date"],
                        "m01": round(running_m01, 1),
                        "m02": round(running_m02, 1),
                        "import_kwh": row["import_kwh"],
                        "export_kwh": row["export_kwh"],
                        "production_kwh": sunrun_by_date.get(row["date"], {}).get("production_kwh"),
                        "is_new": row_date not in existing_dates,
                    })
        except Exception:
            # The browser can still use its live Firebase data when a local
            # server-side read is unavailable.
            anchor = None
    return jsonify({
        "available": report["available"],
        "source_start": report.get("source_start"),
        "source_end": report.get("source_end"),
        "daily": [
            {"date": row["date"], "import_kwh": row["import_kwh"], "export_kwh": row["export_kwh"]}
            for row in reversed(report.get("daily", []))
        ],
        "anchor": anchor,
        "preview": preview,
    })


@main_blueprint.route("/api/nyseg-meter-intervals/apply", methods=["POST"])
def nyseg_meter_intervals_apply_api():
    """Persist the server-verified NYSEG preview after the user approves it."""
    report = build_nyseg_interval_usage_report()
    if not report["available"]:
        return jsonify({"error": "The local NYSEG interval file is unavailable."}), 404

    source_start = date.fromisoformat(report["source_start"])
    source_end = date.fromisoformat(report["source_end"])
    try:
        repository = FirestoreRepository()
        entries = repository.list_entries()
        # Only a reading previously created from the NYSEG interval file is a
        # safe cumulative-meter anchor.  Weather and irradiance updates create
        # daily documents too, with zero/default M01/M02 fields; treating those
        # placeholders as an anchor resets the cumulative registers.
        candidates = [
            entry for entry in entries
            if source_start <= entry.entry_date <= source_end
            and entry.lookup_source == "nyseg-hourly-intervals"
        ]
        if not candidates:
            return jsonify({"error": "No cumulative M01/M02 anchor is available."}), 409

        anchor = max(candidates, key=lambda item: item.entry_date)
        entries_by_date = {entry.entry_date: entry for entry in entries}
        running_m01 = anchor.meter_01_import_reading
        running_m02 = anchor.meter_02_export_reading
        saved_dates = []
        saved_readings = []
        for row in reversed(report.get("daily", [])):
            row_date = date.fromisoformat(row["date"])
            if row_date <= anchor.entry_date:
                continue
            running_m01 += row["import_kwh"]
            running_m02 += row["export_kwh"]
            existing = entries_by_date.get(row_date)
            if existing and existing.lookup_source == "nyseg-hourly-intervals":
                continue
            # A weather-generated entry has no confirmed meter reading.  It is
            # safe to replace its placeholder values using the reviewed NYSEG
            # intervals.  Other existing records are treated as manual data and
            # remain untouched.
            if existing and not existing.lookup_source.lower().startswith("open-meteo"):
                continue
            repository.save_utility_meter_reading(
                row_date,
                round(running_m01, 1),
                round(running_m02, 1),
                "M01/M02 created from reviewed NYSEG hourly Delivered/Received intervals.",
            )
            saved_dates.append(row["date"])
            saved_readings.append({
                "date": row["date"],
                "m01": round(running_m01, 1),
                "m02": round(running_m02, 1),
                "daily_m01": round(row["import_kwh"], 1),
                "daily_m02": round(row["export_kwh"], 1),
            })
    except Exception as error:
        return jsonify({"error": f"Firebase M01/M02 import could not complete: {error}"}), 502
    return jsonify({
        "saved": len(saved_dates),
        "dates": saved_dates,
        "readings": saved_readings,
        "anchor_date": anchor.entry_date.isoformat(),
    })

@main_blueprint.route("/api/sunrun-production")
def sunrun_production_api():
    return jsonify(load_sunrun_daily_production())


@main_blueprint.route("/api/sunrun-production/save", methods=["POST"])
def sunrun_production_save_api():
    payload = request.get_json(force=True)
    try:
        result = save_sunrun_daily_production(payload.get("records", []))
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    return jsonify(result)


@main_blueprint.route("/api/validate-local-dashboard")
def validate_local_dashboard():
    connection = HTTPConnection("127.0.0.1", 8765, timeout=3)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        return jsonify(
            {
                "available": 200 <= response.status < 500,
                "status": response.status,
                "url": LOCAL_DASHBOARD_URL,
            }
        )
    except OSError as error:
        return jsonify(
            {
                "available": False,
                "status": None,
                "url": LOCAL_DASHBOARD_URL,
                "message": str(error),
            }
        )
    finally:
        connection.close()


@main_blueprint.route("/api/local-data-snapshot", methods=["GET", "POST"])
def local_data_snapshot_api():
    if request.method == "GET":
        if not LOCAL_APPLICATION_SNAPSHOT_PATH.exists():
            return jsonify(
                {
                    "available": False,
                    "path": str(LOCAL_APPLICATION_SNAPSHOT_PATH),
                    "message": "The local application snapshot has not been created yet.",
                }
            ), 404
        return send_file(
            LOCAL_APPLICATION_SNAPSHOT_PATH,
            mimetype="application/json",
            as_attachment=False,
            download_name=LOCAL_APPLICATION_SNAPSHOT_PATH.name,
            max_age=0,
        )

    if request.remote_addr not in {"127.0.0.1", "::1"}:
        return jsonify({"saved": False, "message": "Snapshot writes are localhost-only."}), 403

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("entries"), list) or not isinstance(payload.get("config"), dict):
        return jsonify(
            {
                "saved": False,
                "message": "Snapshot payload must contain Firebase entries and configuration.",
            }
        ), 400

    snapshot = build_local_application_snapshot(payload)
    LOCAL_JSON_DIRECTORY.mkdir(parents=True, exist_ok=True)
    temporary_path = LOCAL_APPLICATION_SNAPSHOT_PATH.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary_path.replace(LOCAL_APPLICATION_SNAPSHOT_PATH)

    return jsonify(
        {
            "saved": True,
            "path": str(LOCAL_APPLICATION_SNAPSHOT_PATH),
            "generated_at": snapshot["generated_at"],
            "entry_count": len(snapshot["daily_entries"]),
        }
    )


@main_blueprint.route("/export/csv")
def export_csv():
    entries = build_sample_entries()
    config = AppConfig()
    df = build_dataframe(entries, config)
    stream = StringIO()
    df.to_csv(stream, index=False)
    return Response(
        stream.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=solar_tracker_demo_export.csv"},
    )


@main_blueprint.route("/vendor/plotly.min.js")
def plotly_javascript():
    return Response(
        get_plotlyjs(),
        mimetype="application/javascript",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@main_blueprint.route("/documents/sunrun-contract")
def contract_document():
    return send_from_directory(
        "C:\\Software Developement\\ChatGPT Codex\\Solar Energy - SunRun\\Documents",
        "SunRun Solar Contract.pdf",
        as_attachment=False,
    )


@main_blueprint.route("/documents/nyseg-bill")
def nyseg_bill_document():
    return send_from_directory(
        "C:\\Software Developement\\ChatGPT Codex\\Solar Energy - SunRun\\NYSEG Bill",
        "NYSEG Bill.xlsx",
        as_attachment=True,
    )


@main_blueprint.route("/documents/appliances")
def appliances_document():
    return send_from_directory(
        str(APPLIANCE_WORKBOOK_PATH.parent),
        APPLIANCE_WORKBOOK_PATH.name,
        as_attachment=True,
    )


@main_blueprint.route("/documents/sunrun-production")
def sunrun_production_document():
    return send_file(
        SUNRUN_CSV_PATH,
        as_attachment=True,
        download_name=SUNRUN_CSV_PATH.name,
        mimetype="text/csv",
    )


@main_blueprint.route("/documents/nyseg-bill/view")
def nyseg_bill_viewer():
    historical_usage = load_historical_usage_summary(
        expected_annual_home_usage_kwh=AppConfig().annual_home_usage_kwh
    )
    monthly_bill = load_monthly_bill_summary()
    return render_template(
        "document_viewer_spreadsheet.html",
        page_name="document-viewer",
        bootstrap_data=build_bootstrap_data(),
        title="NYSEG Historic Spreadsheet",
        subtitle="Historic monthly NYSEG usage workbook integrated into the solar tracker baseline analysis.",
        spreadsheet=build_historical_spreadsheet_pricing(historical_usage, monthly_bill),
    )


@main_blueprint.route("/documents/nyseg-monthly-bill/file")
def nyseg_monthly_bill_document():
    requested_name = request.args.get("bill", "").strip()
    selected_path = DEFAULT_BILLS_DIR / Path(requested_name).name if requested_name else None
    if requested_name and (Path(requested_name).name != requested_name or not selected_path.exists() or selected_path.suffix.lower() != ".pdf"):
        return Response("The requested NYSEG bill PDF is not available.", status=404)
    bill = load_monthly_bill_summary(pdf_path=selected_path) if selected_path else load_monthly_bill_summary()
    if not bill.available or not Path(bill.source_path).exists():
        return Response("No NYSEG bill PDF is available.", status=404)
    return send_file(bill.source_path, as_attachment=False, mimetype="application/pdf")


@main_blueprint.route("/documents/nyseg-monthly-bill/view")
def nyseg_monthly_bill_viewer():
    requested_name = request.args.get("bill", "").strip()
    selected_path = DEFAULT_BILLS_DIR / Path(requested_name).name if requested_name else None
    if requested_name and (Path(requested_name).name != requested_name or not selected_path.exists() or selected_path.suffix.lower() != ".pdf"):
        return Response("The requested NYSEG bill PDF is not available.", status=404)
    bill_summary = load_monthly_bill_summary(pdf_path=selected_path) if selected_path else load_monthly_bill_summary()
    available_bills = load_monthly_bill_summary().billing_records
    pdf_url = url_for("main.nyseg_monthly_bill_document", bill=bill_summary.display_name) if bill_summary.available else url_for("main.nyseg_monthly_bill_document")
    return render_template(
        "document_viewer_pdf.html",
        page_name="document-viewer",
        bootstrap_data=build_bootstrap_data(),
        title="NYSEG Monthly Bill Reference",
        subtitle="Monthly bill reference integrated for billing context alongside solar production and usage analysis.",
        pdf_url=pdf_url,
        bill=monthly_bill_to_dict(bill_summary),
        available_bills=available_bills,
    )

"""
Backfill script for WisEnergy backend.

Recovers missing data after backend downtime:
1. Electricity rates (MECO + VECO) per city/month
2. Daily/weekly/monthly summaries per device/appliance
3. Daily/weekly/monthly total consumption per user

Run from the backend repo root:
    python -m app.services.backfill

Requires FIREBASE_CREDS env var (service account JSON) and GEMINI_API_KEY.
"""

import sys
import os
import json
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta

# Ensure app package is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.utils.firebase import db  # noqa: E402
from app.services.rates import (  # noqa: E402
    build_meco_url,
    try_fetch_html,
    extract_image_url,
    download_image_bytes,
    extract_meco_rate,
    extract_veco_rate,
    save_rate_if_not_exists,
    rate_exists,
)


START_YEAR = 2026
START_MONTH = 12  # Backfill from Dec 2026 onward

CITIES = ["Lapu-Lapu_City", "Mandaue_City"]


# ============================================================================
# RATES BACKFILL
# ============================================================================

def backfill_rates(start_year=START_YEAR, start_month=START_MONTH):
    """Backfill electricity rates for all cities from start_month onward."""
    now = datetime.now()
    cursor = datetime(start_year, start_month, 1)

    while cursor <= now.replace(day=1):
        year = cursor.year
        month = cursor.month
        month_str = f"{month:02d}"

        print(f"\n=== {calendar_month_name(month)} {year} ===")

        # -------- MECO (image-based OCR) -------
        try:
            if not rate_exists("Lapu-Lapu_City", year, month):
                print(f"[RATES] Fetching MECO {year}/{month_str} ...")
                meco_img = None
                # Walk back up to 12 months to find an available MECO page
                probe = datetime(year, month, 1)
                for _ in range(12):
                    probe_url = build_meco_url(probe)
                    html = try_fetch_html(probe_url)
                    if html:
                        img_url = extract_image_url(html)
                        if img_url:
                            meco_img = download_image_bytes(img_url)
                            break
                    probe = probe - relativedelta(months=1)

                if meco_img:
                    meco_rate = extract_meco_rate(meco_img)
                    if meco_rate:
                        save_rate_if_not_exists(
                            "Lapu-Lapu_City", year, month_str, meco_rate
                        )
                    else:
                        print(
                            f"[RATES] MECO OCR failed for {year}/{month_str}"
                        )
                else:
                    print(f"[RATES] No MECO image found for {year}/{month_str}")
            else:
                print(f"[RATES] MECO {year}/{month_str} already exists, skipping")
        except Exception as e:
            print(f"[RATES] MECO error for {year}/{month_str}: {e}")

        # -------- VECO (text-based lookup) -------
        try:
            if not rate_exists("Mandaue_City", year, month):
                print(f"[RATES] Fetching VECO {year}/{month_str} ...")
                veco_data = extract_veco_rate()
                veco_rate = veco_data.get("total_average_rate")
                if veco_rate is None:
                    print(f"[RATES] VECO rate missing for {year}/{month_str}")
                elif not 5.0 <= veco_rate <= 25.0:
                    print(
                        f"[RATES] VECO rate out of range ({veco_rate}) - not saved"
                    )
                else:
                    save_rate_if_not_exists(
                        "Mandaue_City", year, month_str, veco_rate
                    )
            else:
                print(f"[RATES] VECO {year}/{month_str} already exists, skipping")
        except Exception as e:
            print(f"[RATES] VECO error for {year}/{month_str}: {e}")

        cursor = cursor + relativedelta(months=1)


def calendar_month_name(month_num: int) -> str:
    names = [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ]
    return names[month_num - 1]


# ============================================================================
# USAGE BACKFILL - Daily / Weekly / Monthly summaries + totals
# ============================================================================

def backfill_all_usage():
    """Aggregate all raw usage readings into:
    - daily_summary / weekly_summary / monthly_summary (per appliance)
    - daily_total_consumption / weekly_total_consumption / monthly_total_consumption (per user)
    """
    usage_root = db.reference("/usage")
    users = usage_root.get() or {}

    if not users:
        print("[BACKFILL] No usage data found.")
        return

    total_days_processed = 0

    for user_id in users:
        print(f"\n[BACKFILL] User: {user_id}")
        devices = db.reference(f"/usage/{user_id}").get(shallow=True) or {}

        for device_id in devices:
            appliances = (
                db.reference(f"/usage/{user_id}/{device_id}").get(shallow=True)
                or {}
            )

            for appliance_name in appliances:
                # Collect all date nodes for this appliance
                appliance_ref = db.reference(
                    f"/usage/{user_id}/{device_id}/{appliance_name}"
                )
                dates = appliance_ref.get(shallow=True) or {}

                for date_str in dates:
                    try:
                        date_obj = datetime.strptime(date_str, "%Y-%m-%d")
                    except ValueError:
                        continue

                    year = date_obj.year
                    month = date_obj.month
                    month_str = f"{month:02d}"
                    week_key = get_week_key(date_obj)

                    day_data = (
                        db.reference(
                            f"/usage/{user_id}/{device_id}/{appliance_name}/{date_str}"
                        )
                        .get()
                        or {}
                    )

                    # Sum all power readings for this day
                    day_kwh = 0.0
                    power_readings = []
                    for ts_str, rec in day_data.items():
                        try:
                            power = float(rec.get("power", 0))
                            ts_dt = datetime.strptime(ts_str, "%H_%M_%S")
                        except Exception:
                            continue

                        # Use energy_wh if available, otherwise estimate from power
                        energy_wh = rec.get("energy_wh")
                        if energy_wh is not None:
                            try:
                                day_kwh += float(energy_wh) / 1000.0
                            except (ValueError, TypeError):
                                pass
                        elif power > 0:
                            # Estimate: assume reading interval ~1 minute
                            day_kwh += (power / 1000.0) * (1 / 60.0)
                        power_readings.append(power)

                    if day_kwh <= 0:
                        continue

                    # --- Write daily summary per appliance ---
                    _write_daily_summary(
                        user_id, device_id, appliance_name, date_str,
                        day_kwh, power_readings
                    )

                    # --- Write daily total consumption per user ---
                    _write_daily_total(user_id, date_str, day_kwh)

                    # --- Write weekly summary per appliance ---
                    _write_weekly_summary(
                        user_id, device_id, appliance_name,
                        date_obj, year, month, week_key, day_kwh
                    )

                    # --- Write monthly summary per appliance ---
                    _write_monthly_summary(
                        user_id, device_id, appliance_name,
                        date_obj, year, month_str, day_kwh
                    )

                    total_written += 1

    print(f"\n[BACKFILL] Processed {total_written} daily entries across all users/devices/appliances.")


def get_week_key(date_obj: datetime) -> str:
    """Get ISO week key like '2026-49'."""
    iso_year, iso_week, _ = date_obj.isocalendar()
    return f"{iso_year}-{iso_week:02d}"


def _write_daily_summary(user_id, device_id, appliance_name, date_str, day_kwh, power_readings):
    """Write per-appliance daily summary."""
    ref = db.reference(
        f"/daily_summary/{user_id}/{device_id}/{appliance_name}/{date_str}"
    )
    existing = ref.get() or {}
    current_total = float(existing.get("total_kWh", 0.0))

    all_powers = [float(r.get("power", 0)) for r in day_data.values()] if 'day_data' in locals() else power_readings
    avg_power = sum(all_powers) / len(all_powers) if all_powers else 0.0
    max_power = max(all_powers) if all_powers else 0.0

    ref.set({
        "total_kWh": round(current_total + day_kwh, 6),
        "avg_power": round(avg_power, 2),
        "max_power": round(max(max_power, float(existing.get("max_power", 0))), 2),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


def _write_daily_total(user_id, date_str, day_kwh):
    """Write daily total consumption per user."""
    ref = db.reference(f"/daily_total_consumption/{user_id}/{date_str}")
    existing = ref.get() or {}
    current = float(existing.get("total_energy_consumption", 0.0))
    new_total = round(current + day_kwh, 6)

    ref.set({
        "total_energy_consumption": new_total,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


def _write_weekly_summary(user_id, device_id, appliance_name, date_obj, year, month, week_key, day_kwh):
    """Write weekly summary per appliance."""
    ref = db.reference(
        f"/weekly_summary/{user_id}/{device_id}/{appliance_name}/{year}/{month}/{week_key}"
    )
    existing = ref.get() or {}
    current = float(existing.get("total_kWh", 0.0))

    # Compute week start/end dates
    iso_year, iso_week, _ = date_obj.isocalendar()
    week_start = date_obj - timedelta(days=date_obj.weekday())
    week_end = week_start + timedelta(days=6)

    ref.set({
        "total_kWh": round(current + day_kwh, 6),
        "start_date": week_start.strftime("%Y-%m-%d"),
        "end_date": week_end.strftime("%Y-%m-%d"),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


def _write_monthly_summary(user_id, device_id, appliance_name, date_obj, year, month_str, day_kwh):
    """Write monthly summary per appliance."""
    ref = db.reference(
        f"/monthly_summary/{user_id}/{device_id}/{appliance_name}/{year}/{month_str}"
    )
    existing = ref.get() or {}
    current = float(existing.get("total_kWh", 0.0))

    month_start = date_obj.replace(day=1)
    next_month = month_start.replace(day=28) + timedelta(days=4)
    month_end = (next_month - timedelta(days=next_month.day)).strftime("%Y-%m-%d")

    ref.set({
        "total_kWh": round(current + day_kwh, 6),
        "start_date": month_start.strftime("%Y-%m-%d"),
        "end_date": month_end,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


def backfill_monthly_totals():
    """Aggregate all raw usage readings into monthly totals per user/device."""
    usage_root = db.reference("/usage")
    users = usage_root.get() or {}

    if not users:
        print("[BACKFILL] No usage data found.")
        return

    total_written = 0

    for user_id in users:
        print(f"\n[BACKFILL] User: {user_id}")
        devices = db.reference(f"/usage/{user_id}").get(shallow=True) or {}

        for device_id in devices:
            appliances = (
                db.reference(f"/usage/{user_id}/{device_id}").get(shallow=True)
                or {}
            )

            for appliance_name in appliances:
                appliance_ref = db.reference(
                    f"/usage/{user_id}/{device_id}/{appliance_name}"
                )
                dates = appliance_ref.get(shallow=True) or {}

                for date_str in dates:
                    try:
                        date_obj = datetime.strptime(date_str, "%Y-%m-%d")
                    except ValueError:
                        continue

                    year = date_obj.year
                    month = date_obj.month
                    month_str = f"{month:02d}"

                    day_data = (
                        db.reference(
                            f"/usage/{user_id}/{device_id}/{appliance_name}/{date_str}"
                        )
                        .get()
                        or {}
                    )

                    day_kwh = 0.0
                    for ts_str, rec in day_data.items():
                        try:
                            power = float(rec.get("power", 0))
                            datetime.strptime(ts_str, "%H_%M_%S")
                        except Exception:
                            continue

                        energy_wh = rec.get("energy_wh")
                        if energy_wh is not None:
                            try:
                                day_kwh += float(energy_wh) / 1000.0
                            except (ValueError, TypeError):
                                pass
                        elif power > 0:
                            day_kwh += (power / 1000.0) * (1 / 60.0)

                    if day_kwh <= 0:
                        continue

                    monthly_ref = db.reference(
                        f"/monthly_total_consumption/{user_id}/{year}/{month_str}"
                    )
                    existing = monthly_ref.get() or {}
                    current = float(existing.get("total_energy_consumption", 0.0))
                    new_total = round(current + day_kwh, 6)

                    monthly_ref.update(
                        {
                            "total_energy_consumption": new_total,
                            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    )
                    total_written += 1

    print(f"\n[BACKFILL] Wrote {total_written} monthly total entries.")


def main():
    print("=" * 60)
    print("WisEnergy Backfill Script")
    print("=" * 60)

    print("\n[1/3] Backfilling electricity rates (MECO + VECO)...")
    backfill_rates()

    print("\n[2/3] Backfilling daily/weekly/monthly summaries + totals...")
    backfill_all_usage()

    print("\n[3/3] Backfilling monthly_total_consumption...")
    backfill_monthly_totals()

    print("\n[DONE] Backfill complete.")


if __name__ == "__main__":
    main()
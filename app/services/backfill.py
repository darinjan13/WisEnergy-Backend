"""
Backfill script for WisEnergy backend.

Recovers missing data after backend downtime:
1. Electricity rates (MECO + VECO) per city/month
2. Monthly total consumption per user/device/appliance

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


CITIES = ["Lapu-Lapu_City", "Mandaue_City"]

START_YEAR = 2026
START_MONTH = 12  # Backfill from Dec 2026 onward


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
    return names[month_num - 1]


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

                    day_data = (
                        db.reference(
                            f"/usage/{user_id}/{device_id}/{appliance_name}/{date_str}"
                        )
                        .get()
                        or {}
                    )

                    # Sum all power readings for this day
                    day_kwh = 0.0
                    for ts_str, rec in day_data.items():
                        try:
                            power = float(rec.get("power", 0))
                            # Parse timestamp to get hour/min/sec for duration calc
                            ts_dt = datetime.strptime(ts_str, "%H_%M_%S")
                        except Exception:
                            continue

                        # Approximate kWh from power reading
                        # If energy_wh is available use it directly
                        energy_wh = rec.get("energy_wh")
                        if energy_wh is not None:
                            try:
                                day_kwh += float(energy_wh) / 1000.0
                            except (ValueError, TypeError):
                                pass
                        elif power > 0:
                            # Estimate: assume reading interval ~1 minute
                            day_kwh += (power / 1000.0) * (1 / 60.0)

                    if day_kwh <= 0:
                        continue

                    # Write monthly total
                    monthly_ref = db.reference(
                        f"/monthly_total_consumption/{user_id}/{year}/{month_str}"
                    )
                    existing = monthly_ref.get() or {}
                    current = float(existing.get("total_energy_consumption", 0.0))
                    new_total = round(current + day_kwh, 6)

                    monthly_ref.update(
                        {
                            "total_energy_consumption": new_total,
                            "updated_at": datetime.now().strftime(
                                "%Y-%m-%d %H:%M:%S"
                            ),
                        }
                    )
                    total_written += 1

    print(f"\n[BACKFILL] Wrote {total_written} monthly total entries.")


def main():
    print("=" * 60)
    print("WisEnergy Backfill Script")
    print("=" * 60)

    print("\n[1/2] Backfilling electricity rates (MECO + VECO)...")
    backfill_rates()

    print("\n[2/2] Backfilling monthly total consumption...")
    backfill_monthly_totals()

    print("\n[DONE] Backfill complete.")


if __name__ == "__main__":
    main()
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from .utils.timezone import PH_TZ
from .services.summaries import (
    hourly_summary_update,
)
from .services.predictions import scheduled_prediction_update
from .services.rates import scheduled_rates_update
from .services.firmware import mirror_firmware_job
from .services.janitor import janitor_delete_processed_hours
from .services.backfill import backfill_rates, backfill_monthly_totals

# from .services.users import check_scheduled_deletions
from .routes import (
    users,
    devices,
    reviews,
    feedback,
    recommendations,
    auth,
    notifications,
    predictions,
    rates,
    paymongo,
    subscriptions,
    firmware as firmware_routes,
)

app = FastAPI()

# CORS
origins = ["http://localhost:5173", "https://wisenergy.site"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers
app.include_router(users.router)
app.include_router(devices.router)
app.include_router(reviews.router)
app.include_router(feedback.router)
app.include_router(auth.router)
app.include_router(notifications.router)
app.include_router(predictions.router)
app.include_router(rates.router)
app.include_router(paymongo.router)
app.include_router(subscriptions.router)
app.include_router(firmware_routes.router)


@app.get("/")
def root():
    return {"message": "WisEnergy API running"}


@app.api_route("/ping", methods=["GET", "HEAD"])
def ping(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200)
    return {"message": "pong"}


# Scheduler
scheduler = BackgroundScheduler()
scheduler.add_job(
    scheduled_prediction_update, "cron", hour=0, minute=20, timezone=PH_TZ
)
scheduler.add_job(hourly_summary_update, "cron", minute=0, timezone=PH_TZ)
scheduler.add_job(mirror_firmware_job, "cron", minute=15, timezone=PH_TZ)
scheduler.add_job(janitor_delete_processed_hours, "cron", hour=1, minute=30, timezone=PH_TZ)
scheduler.add_job(scheduled_rates_update, "cron", hour=1, minute=0, timezone=PH_TZ)

# Backfill runs once on startup to catch up on any missed data while backend was down
scheduler.add_job(
    backfill_rates, "cron", hour=2, minute=0, timezone=PH_TZ
)
scheduler.add_job(
    backfill_monthly_totals, "cron", hour=2, minute=30, timezone=PH_TZ
)

# Backfill runs once on startup and then on a cron schedule
@app.on_event("startup")
async def run_backfill_on_startup():
    print("[BACKFILL] Running initial backfill on backend startup...")
    try:
        backfill_rates()
        print("[BACKFILL] Rates backfill complete on startup.")
    except Exception as e:
        print(f"[BACKFILL] Rates backfill failed on startup: {e}")
    try:
        backfill_monthly_totals()
        print("[BACKFILL] Monthly totals backfill complete on startup.")
    except Exception as e:
        print(f"[BACKFILL] Monthly totals backfill failed on startup: {e}")

scheduler.start()
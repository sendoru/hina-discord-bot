from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request

from ..usage_analytics import DIMENSIONS, METRICS, PERIODS, build_usage, usage_dates


def build_router(repository, telemetry, templates, *, timezone):
    router = APIRouter()

    @router.get("/usage")
    def usage(request: Request, period: str = "14", start: str = "", end: str = "", sort: str = "calls"):
        query = request.query_params
        filters = {
            key: list(dict.fromkeys(value for value in query.getlist(key) if value))
            for key in DIMENSIONS
        }
        sort = sort if sort in METRICS else "calls"
        context = {
            "period": period, "start": start, "end": end, "sort": sort, "periods": PERIODS,
            "filters": filters, "dimensions": DIMENSIONS, "metrics": METRICS,
        }
        status = 200
        try:
            first, last = usage_dates(period, start, end, datetime.now(ZoneInfo(timezone)).date())
        except ValueError as exc:
            context["error"] = str(exc)
            status = 422
        else:
            data = build_usage(
                telemetry.snapshot(), repository, first=first, last=last, filters=filters,
                sort=sort, timezone=timezone,
            )
            metadata = repository.discord_scope_metadata()
            context.update(
                data=data, first=first, last=last,
                labels={
                    "user_id": data["names"],
                    "space": {"dm": "DM", "guild": "Server"},
                    "guild": {key: item["name"] for key, item in metadata["guilds"].items()},
                    "channel": {key: item["name"] for key, item in metadata["channels"].items()},
                },
                charts=(
                    ("Daily input and output tokens", ("input_tokens", "output_tokens")),
                    ("Daily API requests", ("calls",)),
                ),
            )
        return templates.TemplateResponse(
            request=request, name="usage.html", context=context, status_code=status,
        )

    return router

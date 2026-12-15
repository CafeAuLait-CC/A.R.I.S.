from typing import Literal

from fastapi import APIRouter, Request
from pydantic import RootModel
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, Response

from aris.core.contracts import DomainError
from aris.interfaces.commands.api import authorization, bounded_input
from aris.interfaces.usage.activity_service import ActivityPreviewInput, activity_usage
from aris.interfaces.usage.assets import ASSETS, usage_dependencies
from aris.interfaces.usage.gpu_presence_history import GpuPresenceHistoryInput, gpu_presence_history
from aris.interfaces.usage.group_service import GroupUsageInput, group_usage
from aris.interfaces.usage.monthly_export import (
    MONTHLY_REPORT_CSP,
    monthly_usage_csv,
    monthly_usage_html,
)
from aris.interfaces.usage.monthly_service import (
    MonthlyDayQuery,
    MonthlyUsageQuery,
    monthly_day,
    monthly_usage,
)
from aris.interfaces.usage.reporting_history import ReportingHistoryInput, reporting_history
from aris.interfaces.usage.sampling_history import SamplingHistoryInput, sampling_history
from aris.interfaces.usage.saved_service import (
    SavedCoveragePlanQuery,
    SavedUsageQuery,
    SavedUsageRead,
    saved_usage,
)
from aris.interfaces.usage.service import UsageHistoryInput, UsageHistorySurface
from aris.interfaces.usage.weekly_service import (
    CombinedWeeklyUsageRead,
    WeeklyPlanRead,
    WeeklyReportRead,
    WeeklyUsageQuery,
    weekly_plans,
    weekly_usage,
)
from aris.interfaces.web_paths import INTERNAL_PATHS, BrowserPaths
from aris.interfaces.workbench import script, stylesheet

PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


class ActivityReadInput(
    RootModel[
        ActivityPreviewInput
        | ReportingHistoryInput
        | SamplingHistoryInput
        | GpuPresenceHistoryInput
    ]
):
    pass


class SavedQueryInput(RootModel[SavedUsageQuery | SavedCoveragePlanQuery]):
    pass


def build_router(
    service: UsageHistorySurface, paths: BrowserPaths = INTERNAL_PATHS, *, embedded: bool = False
) -> APIRouter:
    router = APIRouter(tags=["recorded-usage"])

    @router.post(paths.usage + "/monthly/day")
    async def month_day(request: Request) -> JSONResponse:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected daily query parameters", 422)
        selection = await bounded_input(request, MonthlyDayQuery)
        result = await run_in_threadpool(
            monthly_day, service, authorization(request), request.state.request_id, selection
        )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.usage + "/monthly/query")
    @router.post(paths.usage + "/monthly/csv")
    @router.post(paths.usage + "/monthly/html")
    async def month(request: Request) -> Response:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected monthly query parameters", 422)
        selection = await bounded_input(request, MonthlyUsageQuery)
        if request.url.path.endswith("/html") and selection.expected_fingerprint is None:
            raise DomainError("VALIDATION_ERROR", "Query a saved month before exporting it", 422)
        result = await run_in_threadpool(
            monthly_usage, service, authorization(request), request.state.request_id, selection
        )
        if request.url.path.endswith("/csv"):
            return Response(
                monthly_usage_csv(result),
                media_type="text/csv; charset=utf-8",
                headers={
                    **PAGE_HEADERS,
                    "Content-Disposition": 'attachment; filename="aris-monthly-usage.csv"',
                },
            )
        if request.url.path.endswith("/html"):
            return Response(
                monthly_usage_html(result),
                media_type="text/html; charset=utf-8",
                headers={
                    **PAGE_HEADERS,
                    "Content-Disposition": 'attachment; filename="aris-monthly-usage.html"',
                    "Content-Security-Policy": MONTHLY_REPORT_CSP + "; frame-ancestors 'none'",
                },
            )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    if service.activity is not None:

        @router.post(paths.usage + "/activity/query")
        async def activity(request: Request) -> JSONResponse:
            if request.query_params:
                raise DomainError("VALIDATION_ERROR", "Unexpected activity query parameters", 422)
            selection = (await bounded_input(request, ActivityReadInput)).root
            if isinstance(selection, GpuPresenceHistoryInput):
                presence = await run_in_threadpool(
                    gpu_presence_history,
                    service,
                    authorization(request),
                    request.state.request_id,
                    selection,
                )
                return JSONResponse(presence.model_dump(mode="json"), headers=PAGE_HEADERS)
            if isinstance(selection, SamplingHistoryInput):
                history_gpu = await run_in_threadpool(
                    sampling_history,
                    service,
                    authorization(request),
                    request.state.request_id,
                    selection,
                )
                return JSONResponse(history_gpu.model_dump(mode="json"), headers=PAGE_HEADERS)
            if isinstance(selection, ReportingHistoryInput):
                history = await run_in_threadpool(
                    reporting_history,
                    service,
                    authorization(request),
                    request.state.request_id,
                    selection,
                )
                return JSONResponse(history.model_dump(mode="json"), headers=PAGE_HEADERS)
            result = await run_in_threadpool(
                activity_usage, service, authorization(request), request.state.request_id, selection
            )
            return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.usage + "/groups/query")
    @router.post(paths.usage + "/groups/report")
    @router.post(paths.usage + "/groups/csv")
    async def groups(request: Request) -> Response:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected selected-node query parameters", 422)
        selection = await bounded_input(request, GroupUsageInput)
        route = request.url.path.rsplit("/", 1)[-1]
        output: Literal["page", "html", "csv"] = (
            "page" if route == "query" else "html" if route == "report" else "csv"
        )
        result = await run_in_threadpool(
            group_usage,
            service,
            authorization(request),
            request.state.request_id,
            selection,
            output=output,
        )
        if isinstance(result, bytes):
            extension = "html" if output == "html" else "csv"
            filename = f"aris-selected-node-summary.{extension}"
            return Response(
                result,
                media_type="text/html; charset=utf-8"
                if output == "html"
                else "text/csv; charset=utf-8",
                headers={
                    **PAGE_HEADERS,
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.usage + "/weekly/plans")
    async def plans(request: Request) -> JSONResponse:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected weekly plan query parameters", 422)
        selection = await bounded_input(request, WeeklyPlanRead)
        result = await run_in_threadpool(
            weekly_plans, service, authorization(request), request.state.request_id, selection
        )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.usage + "/weekly/query")
    @router.post(paths.usage + "/weekly/read")
    @router.post(paths.usage + "/weekly/report")
    @router.post(paths.usage + "/weekly/csv")
    async def weekly(request: Request) -> Response:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected weekly report query parameters", 422)
        route = request.url.path.rsplit("/", 1)[-1]
        selection = (
            await bounded_input(request, WeeklyUsageQuery)
            if route == "query"
            else (await bounded_input(request, WeeklyReportRead)).root
        )
        output: Literal["html", "csv", "json"] = (
            "html" if route == "report" else "csv" if route == "csv" else "json"
        )
        result = await run_in_threadpool(
            weekly_usage,
            service,
            authorization(request),
            request.state.request_id,
            selection,
            output=output,
        )
        if isinstance(result, bytes):
            extension = "html" if output == "html" else "csv"
            filename = (
                f"aris-combined-week-{selection.week}.{extension}"
                if isinstance(selection, CombinedWeeklyUsageRead)
                else f"aris-weekly-usage.{extension}"
            )
            return Response(
                result,
                media_type="text/html; charset=utf-8"
                if output == "html"
                else "text/csv; charset=utf-8",
                headers={
                    **PAGE_HEADERS,
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.usage + "/snapshots/query")
    @router.post(paths.usage + "/snapshots/read")
    async def snapshots(request: Request) -> Response:
        if request.query_params:
            raise DomainError(
                "VALIDATION_ERROR", "Unexpected saved-statistics query parameters", 422
            )
        route = request.url.path.rsplit("/", 1)[-1]
        selection = (
            await bounded_input(request, SavedUsageRead)
            if route != "query"
            else (await bounded_input(request, SavedQueryInput)).root
        )
        accept = request.headers.get("accept", "application/json").split(";", 1)[0].strip()
        output: Literal["json", "html", "csv"] = (
            "html"
            if route == "read" and accept == "text/html"
            else "csv"
            if route == "read" and accept == "text/csv"
            else "json"
        )
        result = await run_in_threadpool(
            saved_usage,
            service,
            authorization(request),
            request.state.request_id,
            selection,
            output=output,
        )
        if isinstance(result, bytes):
            extension = "html" if output == "html" else "csv"
            return Response(
                result,
                media_type="text/html; charset=utf-8"
                if output == "html"
                else "text/csv; charset=utf-8",
                headers={
                    **PAGE_HEADERS,
                    "Content-Disposition": f'attachment; filename="aris-saved-usage.{extension}"',
                    "Vary": "Accept",
                },
            )
        return JSONResponse(
            result.model_dump(mode="json"), headers={**PAGE_HEADERS, "Vary": "Accept"}
        )

    @router.post(paths.usage + "/session")
    async def session(request: Request) -> JSONResponse:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Session request requires an empty body", 422)
        async for chunk in request.stream():
            if chunk:
                raise DomainError("VALIDATION_ERROR", "Session request requires an empty body", 422)
        result = await run_in_threadpool(service.session, authorization(request))
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.usage + "/query")
    async def query(request: Request) -> JSONResponse:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected usage query parameters", 422)
        selection = await bounded_input(request, UsageHistoryInput)
        result = await run_in_threadpool(
            service.read, authorization(request), request.state.request_id, selection
        )
        assert not isinstance(result, bytes)
        return JSONResponse(result.model_dump(mode="json"), headers=PAGE_HEADERS)

    @router.post(paths.usage + "/export")
    async def export(request: Request) -> Response:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected usage query parameters", 422)
        selection = await bounded_input(request, UsageHistoryInput)
        result = await run_in_threadpool(
            service.read, authorization(request), request.state.request_id, selection, output="csv"
        )
        assert isinstance(result, bytes)
        return Response(
            result,
            media_type="text/csv; charset=utf-8",
            headers={
                **PAGE_HEADERS,
                "Content-Disposition": 'attachment; filename="aris-recorded-usage.csv"',
            },
        )

    @router.post(paths.usage + "/report")
    async def report(request: Request) -> Response:
        if request.query_params:
            raise DomainError("VALIDATION_ERROR", "Unexpected usage query parameters", 422)
        selection = await bounded_input(request, UsageHistoryInput)
        result = await run_in_threadpool(
            service.read, authorization(request), request.state.request_id, selection, output="html"
        )
        assert isinstance(result, bytes)
        return Response(
            result,
            media_type="text/html; charset=utf-8",
            headers={
                **PAGE_HEADERS,
                "Content-Disposition": 'attachment; filename="aris-recorded-usage-report.html"',
            },
        )

    def page() -> HTMLResponse:
        return HTMLResponse(paths.render((ASSETS / "index.html").read_text()), headers=PAGE_HEADERS)

    if not embedded:
        router.add_api_route(paths.usage_page, page, methods=["GET"], response_class=HTMLResponse)

    @router.get(paths.usage_assets + "/{name}")
    def asset(
        name: Literal[
            "usage.js",
            "usage-saved.js",
            "usage-weekly.js",
            "usage-group.js",
            "usage.css",
            "usage-activity.js",
            "usage-hardware.js",
            "usage-hardware-chart.js",
        ],
    ) -> Response:
        source = (ASSETS / name).read_text()
        if name == "usage.css" and not embedded:
            source = stylesheet() + "\n" + source
        elif name == "usage.js":
            source = usage_dependencies() + "\n" + source
            if not embedded:
                source = script() + "\n" + source
        return Response(
            paths.render(source),
            headers=PAGE_HEADERS,
            media_type="text/javascript" if name.endswith(".js") else "text/css",
        )

    return router

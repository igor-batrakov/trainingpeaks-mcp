"""Weekly summary tool - combines workouts and fitness data."""

import asyncio
import logging
from datetime import date, timedelta
from typing import Any

from pydantic import ValidationError

from tp_mcp.tools._validation import SingleDateInput, format_validation_error
from tp_mcp.tools.fitness import tp_get_fitness
from tp_mcp.tools.workouts import tp_get_workouts

logger = logging.getLogger("tp-mcp")


def _get_week_bounds(ref_date: date) -> tuple[date, date]:
    """Get Monday-Sunday bounds for the week containing ref_date."""
    monday = ref_date - timedelta(days=ref_date.weekday())
    sunday = monday + timedelta(days=6)
    return monday, sunday


def _side_totals(workouts: list[dict[str, Any]], side: str) -> dict[str, Any]:
    """TSS, hours and number of workouts on one side: "actual" or "planned".

    A workout counts if it has any of TSS, time or distance on that side: it can
    be planned by distance alone.
    """
    tss = [w.get(f"tss_{side}") for w in workouts]
    hours = [w.get(f"duration_{side}") for w in workouts]
    return {
        "tss": round(sum(x or 0 for x in tss), 1),
        "duration_hours": round(sum(x or 0 for x in hours), 2),
        "workout_count": sum(
            1 for w in workouts
            if w.get(f"tss_{side}") or w.get(f"duration_{side}") or w.get(f"distance_{side}_km")
        ),
    }


async def tp_get_weekly_summary(week_of: str | None = None) -> dict[str, Any]:
    """Get combined view of workouts + fitness metrics for a week.

    Args:
        week_of: Optional date within the week (YYYY-MM-DD). Defaults to current week.

    Returns:
        Dict with workout list, totals, and fitness metrics.
    """
    if week_of:
        try:
            validated = SingleDateInput(date=week_of)
            ref_date = validated.date
        except (ValidationError, ValueError) as e:
            msg = format_validation_error(e) if isinstance(e, ValidationError) else str(e)
            return {
                "isError": True,
                "error_code": "VALIDATION_ERROR",
                "message": msg,
            }
    else:
        ref_date = date.today()

    monday, sunday = _get_week_bounds(ref_date)

    # Parallel fetch of workouts and fitness data
    workouts_task = tp_get_workouts(monday.isoformat(), sunday.isoformat())
    fitness_task = tp_get_fitness(
        days=7,
        start_date=monday.isoformat(),
        end_date=sunday.isoformat(),
    )

    workouts_result, fitness_result = await asyncio.gather(workouts_task, fitness_task)

    # A failed read is not an empty week: "0 workouts" would be taken for an
    # athlete who did nothing.
    if workouts_result.get("isError"):
        return workouts_result

    workouts = workouts_result.get("workouts", [])
    total_tss = sum(w.get("tss") or 0 for w in workouts)
    total_duration_hours = sum(w.get("duration_actual") or w.get("duration_planned") or 0 for w in workouts)

    # Extract end-of-week fitness metrics
    end_of_week_fitness = None
    if not fitness_result.get("isError"):
        daily_data = fitness_result.get("daily_data", [])
        if daily_data:
            end_of_week_fitness = daily_data[-1]

    result = {
        "week": {"start": monday.isoformat(), "end": sunday.isoformat()},
        "workouts": workouts,
        "workout_count": len(workouts),
        "actual": _side_totals(workouts, "actual"),
        "planned": _side_totals(workouts, "planned"),
        "total_tss": round(total_tss, 1),
        "total_duration_hours": round(total_duration_hours, 2),
        "fitness": end_of_week_fitness,
    }
    if fitness_result.get("isError"):
        result["fitness_error"] = fitness_result.get("message")
    return result

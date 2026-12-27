"""A failure must look like one, and a write must reach only the named target.

Every case here used to end in an empty result, a misleading error or a write to
something else (audit of 2026-12-27).
"""

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tp_mcp.client.http import APIResponse, AthleteResolutionError, ErrorCode, TPClient
from tp_mcp.server import _TOOL_HANDLERS, TOOLS, call_tool
from tp_mcp.tools.equipment import tp_create_equipment, tp_delete_equipment, tp_update_equipment
from tp_mcp.tools.events import tp_create_note, tp_update_event
from tp_mcp.tools.library import tp_schedule_library_workout
from tp_mcp.tools.plans import tp_apply_training_plan
from tp_mcp.tools.settings import tp_update_ftp
from tp_mcp.tools.structure import parse_structure_input
from tp_mcp.tools.weekly_summary import tp_get_weekly_summary
from tp_mcp.tools.workouts import tp_copy_workout, tp_get_workouts

WEEK = {"start_date": "2026-12-21", "end_date": "2026-12-27"}


async def _call(name, args):
    return json.loads((await call_tool(name, args))[0].text)


def _client(module, **methods):
    """Patch a tool module's TPClient; returns (patcher, instance)."""
    inst = AsyncMock()
    inst.ensure_athlete_id = AsyncMock(return_value=123)
    for name, value in methods.items():
        setattr(inst, name, AsyncMock(return_value=value))
    p = patch(f"tp_mcp.tools.{module}.TPClient")
    p.start().return_value.__aenter__.return_value = inst
    return p, inst


class TestArguments:
    @pytest.mark.asyncio
    async def test_athlete_id_is_rejected_with_a_hint(self):
        handler = AsyncMock()
        with patch.dict(_TOOL_HANDLERS, {"tp_get_workouts": handler}):
            r = await _call("tp_get_workouts", {**WEEK, "athlete_id": "42"})
        assert r["error_code"] == "VALIDATION_ERROR"
        assert "'athlete_id' (did you mean 'athlete'?)" in r["message"]
        handler.assert_not_called()

    @pytest.mark.asyncio
    async def test_typo_gets_the_closest_name(self):
        r = await _call("tp_get_workouts", {**WEEK, "include_comment": True})
        assert "did you mean 'include_comments'?" in r["message"]

    @pytest.mark.asyncio
    async def test_tools_without_an_athlete_say_so(self):
        r = await _call("tp_get_workout_types", {"athlete": "Someone"})
        assert r["error_code"] == "VALIDATION_ERROR" and "Valid: none" in r["message"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["", "  "])
    async def test_empty_athlete_is_not_everyone(self, value):
        r = await _call("tp_get_workouts", {**WEEK, "athlete": value})
        assert r["error_code"] == "VALIDATION_ERROR" and "must not be empty" in r["message"]

    @pytest.mark.asyncio
    async def test_every_declared_argument_is_accepted(self):
        for tool in TOOLS:
            with patch.dict(_TOOL_HANDLERS, {tool.name: AsyncMock(return_value={"ok": True})}):
                r = await _call(tool.name, dict.fromkeys(tool.input_schema.get("properties", {}), "1"))
            assert r == {"ok": True}, tool.name

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", ["ATHLETE_NOT_FOUND", "ATHLETE_AMBIGUOUS"])
    async def test_resolution_errors_reach_the_caller(self, code):
        handler = AsyncMock(side_effect=AthleteResolutionError(code, "which one?"))
        with patch.dict(_TOOL_HANDLERS, {"tp_get_workouts": handler}):
            r = await _call("tp_get_workouts", {**WEEK, "athlete": "Alex"})
        assert (r["error_code"], r["message"]) == (code, "which one?")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["", False, "add"])
    async def test_bad_description_mode_does_not_replace_the_text(self, mode):
        p, inst = _client("workouts")
        try:
            r = await _call("tp_update_workout", {"workout_id": "1", "description": "x", "description_mode": mode})
        finally:
            p.stop()
        assert r["error_code"] == "VALIDATION_ERROR" and "description_mode" in r["message"]
        inst.put.assert_not_called()


class TestResponses:
    def _handle(self, status, content, method="GET"):
        return TPClient()._handle_response(httpx.Response(status, content=content), method)

    @pytest.mark.parametrize("body, reason", [
        (b'"Workout structure is invalid"', "Workout structure is invalid"),
        (b'{"message": "Invalid athleteId (1)"}', "Invalid athleteId (1)"),
        (b"plain reason", "plain reason"),
    ])
    def test_4xx_carries_the_reason(self, body, reason):
        assert self._handle(400, body).message == f"API error: 400 - {reason}"

    @pytest.mark.parametrize("status, body", [(400, b"<html>x</html>"), (400, b""), (400, b"{}"), (500, b"boom")])
    def test_no_useful_reason(self, status, body):
        assert self._handle(status, body).message == f"API error: {status}"

    def test_reason_is_bounded(self):
        assert len(self._handle(400, b"x" * 5000).message) < 350

    def test_unreadable_read_is_an_error(self):
        r = self._handle(200, b"<html>maintenance</html>")
        assert r.is_error and r.error_code == ErrorCode.API_ERROR

    def test_empty_read_and_accepted_write_are_not(self):
        assert self._handle(200, b"").success
        assert self._handle(200, b"OK", "PUT").success


class TestWeeklySummary:
    async def _run(self, workouts, fitness):
        with patch("tp_mcp.tools.weekly_summary.tp_get_workouts", AsyncMock(return_value=workouts)), \
             patch("tp_mcp.tools.weekly_summary.tp_get_fitness", AsyncMock(return_value=fitness)):
            return await tp_get_weekly_summary("2026-12-23")

    @pytest.mark.asyncio
    async def test_failed_read_is_not_an_empty_week(self):
        error = {"isError": True, "error_code": "API_ERROR", "message": "API error: 400"}
        assert await self._run(error, {"daily_data": []}) == error

    @pytest.mark.asyncio
    async def test_failed_fitness_is_named(self):
        r = await self._run({"workouts": []}, {"isError": True, "message": "timeout"})
        assert r["fitness"] is None and r["fitness_error"] == "timeout"

    @pytest.mark.asyncio
    async def test_skipped_workout_does_not_count_as_done(self):
        r = await self._run({"workouts": [
            {"tss": 80, "tss_actual": 80, "tss_planned": 70, "duration_actual": 1.5, "duration_planned": 1.25},
            {"tss": 60, "tss_actual": None, "tss_planned": 60, "duration_actual": None, "duration_planned": 1.0},
        ]}, {"daily_data": []})
        assert r["actual"] == {"tss": 80, "duration_hours": 1.5, "workout_count": 1}
        assert r["planned"] == {"tss": 130, "duration_hours": 2.25, "workout_count": 2}
        assert r["total_tss"] == 140

    @pytest.mark.asyncio
    async def test_distance_only_plan_counts_as_planned(self):
        r = await self._run({"workouts": [{"distance_planned_km": 10.0}]}, {"daily_data": []})
        assert r["planned"]["workout_count"] == 1 and r["actual"]["workout_count"] == 0


class TestWrites:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("call", [
        lambda: tp_create_equipment(name="New", type="bike"),
        lambda: tp_update_equipment(equipment_id=1, name="New"),
        lambda: tp_delete_equipment(equipment_id="1"),
    ])
    async def test_equipment_list_is_never_rebuilt_from_nothing(self, call):
        p, inst = _client("equipment", get=APIResponse(success=True, data=None))
        try:
            r = await call()
        finally:
            p.stop()
        assert r["isError"] and "nothing was changed" in r["message"]
        inst.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_ftp_fallback_rechecks_the_set(self):
        """The bike set disappears between the first read and the fallback's own."""
        def settings(*sets):
            return APIResponse(success=True, data={"powerZones": [
                {"threshold": 0, "workoutTypeId": s, "calculationMethod": 1, "zones": []} for s in sets
            ]})
        p, inst = _client("settings", post=APIResponse(success=False))
        inst.get = AsyncMock(side_effect=[settings(0, 2), settings(0)])
        inst._get_user_data = AsyncMock(return_value={"personId": 1})
        try:
            r = await tp_update_ftp(ftp=200)
        finally:
            p.stop()
        assert r["error_code"] == "ZONES_MISSING"
        assert inst.get.await_count == 2
        inst.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_event_read_failure_is_not_not_found(self):
        failed = APIResponse(success=False, error_code=ErrorCode.NETWORK_ERROR, message="timeout")
        p, inst = _client("events", get=failed)
        try:
            r = await tp_update_event("5", name="x")
        finally:
            p.stop()
        assert (r["error_code"], r["message"]) == ("NETWORK_ERROR", "timeout")
        inst.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_event_bad_date(self):
        r = await tp_update_event("5", date="28.12.2026")
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hidden", [True, False])
    async def test_note_is_hidden_from_the_first_request(self, hidden):
        p, inst = _client("events", post=APIResponse(success=True, data={"id": 7, "isHidden": hidden}))
        try:
            r = await tp_create_note("2027-01-15", "coach only", is_hidden=hidden)
        finally:
            p.stop()
        assert inst.post.call_args[1]["json"].get("isHidden", False) is hidden
        assert r["is_hidden"] is hidden

    @pytest.mark.asyncio
    async def test_copy_keeps_the_subtype(self):
        source = {"workoutId": 1, "workoutTypeFamilyId": 1, "workoutTypeValueId": 1, "workoutSubTypeId": 2}
        p, inst = _client("workouts", get=APIResponse(success=True, data=source),
                          post=APIResponse(success=True, data={"workoutId": 2}))
        try:
            await tp_copy_workout("1", "2027-01-15")
        finally:
            p.stop()
        assert inst.post.call_args[1]["json"]["workoutSubTypeId"] == 2

    @pytest.mark.asyncio
    async def test_applied_plan_lists_what_it_wrote(self):
        wire = json.dumps({"structure": []})
        plan = APIResponse(success=True, data={"startDate": "2026-01-05T00:00:00", "dayCount": 7})
        workouts = APIResponse(success=True, data=[
            {"workoutDay": "2026-01-05T00:00:00", "workoutTypeValueId": 1, "workoutSubTypeId": 2,
             "title": "Pool", "structure": wire},
            {"workoutDay": "2026-01-06T00:00:00", "workoutTypeValueId": 3, "title": "Run"},
        ])
        p, inst = _client("plans")
        inst.get = AsyncMock(side_effect=lambda ep, **k: workouts if "/workouts/" in ep else plan)
        inst.post = AsyncMock(side_effect=[
            APIResponse(success=True, data={"workoutId": 11}), APIResponse(success=False, message="boom"),
        ])
        try:
            r = await tp_apply_training_plan(1, "2027-01-04")
        finally:
            p.stop()
        assert not r["success"] and r["failed"] == 1
        assert r["created_workouts"] == [{"workout_id": 11, "date": "2027-01-04", "title": "Pool"}]
        sent = inst.post.call_args_list[0][1]["json"]
        assert sent["workoutSubTypeId"] == 2 and sent["structure"] == wire

    @pytest.mark.asyncio
    async def test_athlete_listed_twice_gets_one_workout(self):
        items = APIResponse(success=True, data=[{"exerciseLibraryItemId": 10, "itemName": "T", "workoutTypeId": 2}])
        p, inst = _client("library", get=items, post=APIResponse(success=True, data={"workoutId": 1}))
        try:
            r = await tp_schedule_library_workout("1", "10", "2027-01-15", athletes=["Alice", "123"])
        finally:
            p.stop()
        assert inst.post.await_count == 1
        assert len(r["scheduled"]) == 1 and "twice" in r["errors"][0]["message"]


def test_intensity_class_other_is_refused_before_the_request():
    """TP answers 400 "Workout structure is invalid" to it."""
    step = {"name": "a", "duration_seconds": 60, "intensity_min": 1, "intensity_max": 2, "intensityClass": "other"}
    with pytest.raises(ValueError, match="Invalid intensity_class 'other'"):
        parse_structure_input({"steps": [step]})


@pytest.mark.parametrize("native", [
    {"structure": [{"type": "step", "steps": []}], "primaryLengthMetric": "duration"},
    {"steps": [{"name": "a", "length": {"value": 60, "unit": "second"}, "targets": []}]},
])
def test_native_structure_in_the_wrong_argument_names_the_right_one(native):
    with pytest.raises(ValueError, match="structured_workout"):
        parse_structure_input(native)


@pytest.mark.asyncio
async def test_workout_list_carries_compliance_percentages():
    rows = [
        {"workoutId": 1, "workoutDay": "2026-12-21T00:00:00", "title": "Done", "workoutTypeValueId": 3,
         "complianceTssPercent": 111.5, "complianceDurationPercent": 98.0},
        {"workoutId": 2, "workoutDay": "2026-12-22T00:00:00", "title": "Planned", "workoutTypeValueId": 3},
    ]
    p, inst = _client("workouts", get=APIResponse(success=True, data=rows))
    try:
        r = await tp_get_workouts("2026-12-21", "2026-12-22")
    finally:
        p.stop()
    assert [w["compliance_percent"] for w in r["workouts"]] == [
        {"tss": 111.5, "duration": 98.0, "distance": None},
        {"tss": None, "duration": None, "distance": None},
    ]
    assert inst.get.await_count == 1

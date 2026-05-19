"""Workflow runner: chains the specialist agents under one trace.

Public entry point: `run_workflow(req) -> OrchestratorResponse`.

The chain is:
    IntentParser -> ProviderFinder -> Ranker -> Booking -> FollowUp

Each step's structured output is fed as the next step's input (serialized to
JSON for the model). The whole chain runs inside a single `trace(...)` block
so the OpenAI tracing dashboard shows a single workflow with one child span
per agent.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

from agents import Runner, trace

from .main_agents.intent import intent_agent
from .main_agents.discovery import discovery_agent
from .main_agents.ranker import ranker_agent
from .main_agents.booking import booking_agent
from .main_agents.followup import followup_agent
from .schemas import (
    BookingResult,
    OrchestrateRequest,
    OrchestratorResponse,
    RankedProvider,
    RankedProviders,
    ReminderResult,
    ServiceIntent,
    TraceStep,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _intent_prompt(req: OrchestrateRequest) -> str:
    """Bundle user prompt + context into a single string for IntentParser."""
    ctx = {
        "user_prompt": req.user_prompt,
        "user_location": req.user_location.model_dump() if req.user_location else None,
        "current_time": req.current_time or _now_iso(),
    }
    return (
        "Extract the ServiceIntent from this request.\n\n"
        f"User context:\n{json.dumps(ctx, ensure_ascii=False, indent=2)}"
    )


def _discovery_prompt(intent: ServiceIntent) -> str:
    return (
        "Find providers for this intent. Call the find_providers tool with the "
        "exact service_type and location below, then return all results.\n\n"
        f"Intent:\n{intent.model_dump_json(indent=2)}"
    )


def _ranker_prompt(intent: ServiceIntent, candidates_json: str) -> str:
    return (
        "Score and rank these candidates against the user's intent. "
        "Return the top 3 and a recommended_id.\n\n"
        f"Intent:\n{intent.model_dump_json(indent=2)}\n\n"
        f"Candidates:\n{candidates_json}"
    )


def _booking_prompt(
    recommended: RankedProvider, intent: ServiceIntent, current_time: str
) -> str:
    return (
        "Book the recommended provider. Choose a slot_iso matching the "
        "provider's availability and the user's time_window.\n\n"
        f"Recommended provider:\n{recommended.model_dump_json(indent=2)}\n\n"
        f"User time_window: {intent.time_window}\n"
        f"Current time: {current_time}"
    )


def _followup_prompt(booking: BookingResult) -> str:
    return (
        "Schedule a reminder for this booking using the schedule_reminder "
        "tool.\n\n"
        f"Booking:\n{booking.model_dump_json(indent=2)}"
    )


async def run_workflow(req: OrchestrateRequest) -> OrchestratorResponse:
    """Run the full intent → discovery → rank → book → remind chain."""

    workflow_id = f"wf_{uuid4().hex[:12]}"
    current_time = req.current_time or _now_iso()
    steps: list[TraceStep] = []

    with trace(workflow_name="ServiceOrchestrator", group_id=workflow_id):
        # 1. IntentParser ----------------------------------------------------
        intent_res = await Runner.run(intent_agent, _intent_prompt(req))
        intent: ServiceIntent = intent_res.final_output
        steps.append(
            TraceStep(
                agent="IntentParser",
                summary=(
                    f"service_type={intent.service_type}, "
                    f"location={intent.location}, "
                    f"time_window={intent.time_window}, "
                    f"language={intent.language_detected}"
                ),
            )
        )

        # 2. ProviderFinder --------------------------------------------------
        disc_res = await Runner.run(discovery_agent, _discovery_prompt(intent))
        candidates = disc_res.final_output  # ProviderCandidates
        steps.append(
            TraceStep(
                agent="ProviderFinder",
                summary=f"found {len(candidates.providers)} candidate provider(s) "
                f"for {intent.service_type} near {intent.location}",
            )
        )

        if not candidates.providers:
            # Graceful degradation — no providers, no booking. Return a partial
            # response with an error message so the frontend can surface it.
            return OrchestratorResponse(
                intent=intent,
                top_providers=[],
                recommended=RankedProvider(
                    id="",
                    name="",
                    category=intent.service_type,
                    location=intent.location,
                    distance_km=0.0,
                    rating=0.0,
                    availability="",
                    score=0.0,
                    reasoning="No providers available for this category/area.",
                ),
                booking=BookingResult(
                    provider_id="",
                    provider_name="",
                    slot="",
                    confirmation_id="",
                    message="No booking — no providers matched.",
                ),
                followup=ReminderResult(
                    booking_id="",
                    reminder_at="",
                    channel="none",
                    message="No reminder scheduled — no booking was made.",
                ),
                trace=steps,
                error=(
                    f"No providers found for service_type='{intent.service_type}' "
                    f"in location='{intent.location}'."
                ),
            )

        # 3. Ranker ----------------------------------------------------------
        candidates_json = json.dumps(
            [p.model_dump() for p in candidates.providers], indent=2
        )
        rank_res = await Runner.run(
            ranker_agent, _ranker_prompt(intent, candidates_json)
        )
        ranked: RankedProviders = rank_res.final_output
        recommended = next(
            (p for p in ranked.top_providers if p.id == ranked.recommended_id),
            ranked.top_providers[0] if ranked.top_providers else None,
        )
        steps.append(
            TraceStep(
                agent="Ranker",
                summary=(
                    f"top {len(ranked.top_providers)} ranked; "
                    f"recommended={recommended.name if recommended else 'none'}"
                ),
            )
        )

        if recommended is None:
            return OrchestratorResponse(
                intent=intent,
                top_providers=[],
                recommended=RankedProvider(
                    id="",
                    name="",
                    category=intent.service_type,
                    location=intent.location,
                    distance_km=0.0,
                    rating=0.0,
                    availability="",
                    score=0.0,
                    reasoning="Ranker returned no providers.",
                ),
                booking=BookingResult(
                    provider_id="",
                    provider_name="",
                    slot="",
                    confirmation_id="",
                    message="No booking — ranker returned no providers.",
                ),
                followup=ReminderResult(
                    booking_id="",
                    reminder_at="",
                    channel="none",
                    message="No reminder scheduled.",
                ),
                trace=steps,
                error="Ranker produced no ranked providers.",
            )

        # 4. Booking ---------------------------------------------------------
        book_res = await Runner.run(
            booking_agent, _booking_prompt(recommended, intent, current_time)
        )
        booking: BookingResult = book_res.final_output
        steps.append(
            TraceStep(
                agent="Booking",
                summary=(
                    f"booked {booking.provider_name} at {booking.slot} "
                    f"(conf={booking.confirmation_id})"
                ),
            )
        )

        # 5. FollowUp --------------------------------------------------------
        fu_res = await Runner.run(followup_agent, _followup_prompt(booking))
        followup: ReminderResult = fu_res.final_output
        steps.append(
            TraceStep(
                agent="FollowUp",
                summary=f"reminder at {followup.reminder_at} via {followup.channel}",
            )
        )

    return OrchestratorResponse(
        intent=intent,
        top_providers=ranked.top_providers,
        recommended=recommended,
        booking=booking,
        followup=followup,
        trace=steps,
    )

"""Routes for the proposal portal.

The portal is the demo's *client application*: it calls Claude (moderation, then an
abstract-writing session) and saves the result. Writing an abstract takes a little while, so
a submission becomes a background job and the page polls for the result.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from concierge.catalog import Catalog
from concierge.clients import get_client
from concierge.config import Settings
from concierge.moderation import MAX_ABSTRACT_CHARS, MAX_TITLE_CHARS, suggestion_sentence
from concierge.proposals import (
    MAX_EMAIL_CHARS,
    MIN_ABSTRACT_CHARS,
    ProposalOutcome,
    check_submission,
    submit_proposal,
)
from concierge.services.store import Store

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
STATIC_DIR = Path(__file__).parent / "static"


def mask_email(address: str) -> str:
    """Hide most of an address for the public board.

    "ada.lovelace@example.com" becomes "ad***e@example.com".

    The first two letters and the last letter of the part before the @ stay; the mask is a fixed
    width so it does not give away the length. Prefixes of three letters or fewer keep only
    their first letter, so nothing short is shown in full.
    """
    local, at, domain = address.rpartition("@")
    if not at:
        return "***"
    shown = f"{local[:2]}***{local[-1]}" if len(local) > 3 else f"{local[:1]}***"
    return f"{shown}@{domain}"


TEMPLATES.env.filters["mask_email"] = mask_email

RATE_LIMIT_SUBMISSIONS = 3  # per client address...
RATE_LIMIT_WINDOW_SECONDS = 10 * 60  # ...per ten minutes
MAX_CONCURRENT_JOBS = 8

LIMITS = {
    "email": MAX_EMAIL_CHARS,
    "title": MAX_TITLE_CHARS,
    "abstract": MAX_ABSTRACT_CHARS,
    "abstract_min": MIN_ABSTRACT_CHARS,
}


def _clock(moment: datetime) -> str:
    return f"{moment.hour % 12 or 12}:{moment:%M} {moment:%p}"


def agenda_days(bookings: list[dict[str, Any]], timezone: str) -> list[dict[str, Any]]:
    """Group bookings by day for the agenda page, with times in the event's time zone.

    Bookings are stored as local times with no offset; this attaches the event's zone, so the
    page can name it (PST) and a browser can convert each time to the viewer's own zone.
    """
    zone = ZoneInfo(timezone)
    days: dict[str, dict[str, Any]] = {}
    for booking in bookings:
        start = datetime.fromisoformat(booking["starts_at"]).replace(tzinfo=zone)
        end = datetime.fromisoformat(booking["ends_at"]).replace(tzinfo=zone)
        day = days.setdefault(
            f"{start:%Y-%m-%d}",
            {"label": f"{start:%A}, {start:%B} {start.day}, {start.year}", "sessions": []},
        )
        day["sessions"].append(
            {
                **booking,
                "start_iso": start.isoformat(timespec="minutes"),
                "end_iso": end.isoformat(timespec="minutes"),
                "start": _clock(start),
                "end": _clock(end),
                "zone": start.tzname(),
                "minutes": int((end - start).total_seconds() // 60),
            }
        )
    return list(days.values())


@dataclass(frozen=True)
class BoardGroup:
    """One section of the proposal board and the statuses it collects."""

    key: str
    label: str
    statuses: frozenset[str]
    blurb: str


# Waitlisted proposals were reviewed and are still in the running, so they sit with "Reviewed".
# Proposals not reviewed yet get their own section, so a fresh submission is always visible.
BOARD_GROUPS = (
    BoardGroup("accepted", "Accepted", frozenset({"accepted"}), "On the agenda."),
    BoardGroup(
        "reviewed",
        "Reviewed",
        frozenset({"reviewed", "waitlisted"}),
        "Scored by the CFP Reviewer, waiting for the organizers' decision.",
    ),
    BoardGroup("declined", "Not this time", frozenset({"declined"}), "Thank you for proposing!"),
    BoardGroup(
        "submitted",
        "Awaiting review",
        frozenset({"submitted"}),
        "The Program Chair reviews new proposals every morning.",
    ),
)

NEXT_STEPS = {
    "accepted": "You're on the agenda. Watch for your time slot and the sponsor perk code.",
    "reviewed": "Reviewed. The organizers decide soon.",
    "waitlisted": "On the waitlist. We'll reach out if a slot opens up.",
    "declined": "Not this time. We'd love a new proposal for the next meetup.",
    "submitted": "Waiting for the morning review.",
}


@dataclass
class Job:
    title: str
    writes_abstract: bool = True
    outcome: ProposalOutcome | None = None
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    # What the person typed, so a rejected submission goes back to a filled-in form.
    form: dict[str, Any] = field(default_factory=dict)


def build_routes(settings: Settings, store: Store, catalog: Catalog) -> list[BaseRoute]:
    jobs: dict[str, Job] = {}
    tasks: set[asyncio.Task[None]] = set()  # keep references so tasks are not collected
    recent: dict[str, deque[float]] = defaultdict(deque)
    slots = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

    def rate_limited(client_address: str) -> bool:
        now = time.time()
        window = recent[client_address]
        while window and now - window[0] > RATE_LIMIT_WINDOW_SECONDS:
            window.popleft()
        if len(window) >= RATE_LIMIT_SUBMISSIONS:
            return True
        window.append(now)
        return False

    async def run_job(job: Job, form: dict[str, str]) -> None:
        async with slots:
            try:
                # The SDK client is synchronous, so run the pipeline in a worker thread.
                job.outcome = await asyncio.to_thread(
                    submit_proposal,
                    get_client(),
                    store,
                    contact_email=form["contact_email"],
                    persona_id=form["persona"],
                    track_id=form["track"],
                    title=form["title"],
                    abstract=None if form["ai_abstract"] else form["abstract"],
                    settings=settings,
                )
            except Exception as error:
                job.error = f"{type(error).__name__}: {error}"

    def form_context(
        error: str | None = None, values: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        # `values` refills the form after an error, so nobody retypes an abstract.
        return {
            "catalog": catalog,
            "error": error,
            "values": values or {"ai_abstract": True},
            "limits": LIMITS,
        }

    def validate(form: dict[str, Any]) -> str | None:
        """The first problem with a submission, or None. `concierge propose` runs the same."""
        return check_submission(
            catalog,
            contact_email=form["contact_email"],
            title=form["title"],
            track_id=form["track"],
            persona_id=form["persona"],
            abstract=None if form["ai_abstract"] else form["abstract"],
        )

    async def index(request: Request) -> Response:
        return TEMPLATES.TemplateResponse(request, "form.html", form_context())

    async def propose(request: Request) -> Response:
        data = await request.form()

        def text(key: str) -> str:
            return str(data.get(key, "")).strip()

        form: dict[str, Any] = {
            "contact_email": text("contact_email"),
            "persona": text("persona"),
            "track": text("track"),
            # An unchecked checkbox is simply missing from the form data.
            "ai_abstract": "ai_abstract" in data,
            "title": text("title"),
            "abstract": text("abstract"),
        }
        if problem := validate(form):
            return TEMPLATES.TemplateResponse(
                request, "form.html", form_context(problem, form), status_code=400
            )
        # Behind a tunnel every request comes from the proxy, so prefer the forwarded
        # address. This header can be forged; it is good enough for a demo, not for production.
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        client_address = forwarded or (request.client.host if request.client else "unknown")
        if rate_limited(client_address):
            return TEMPLATES.TemplateResponse(
                request,
                "form.html",
                form_context("That's a lot of talks! Give others a turn and try again soon.", form),
                status_code=429,
            )

        job_id = secrets.token_urlsafe(8)
        jobs[job_id] = Job(title=form["title"], writes_abstract=form["ai_abstract"], form=form)
        task = asyncio.create_task(run_job(jobs[job_id], form))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return RedirectResponse(request.url_for("status", job_id=job_id), status_code=303)

    async def status(request: Request) -> Response:
        job = jobs.get(request.path_params["job_id"])
        if job is None:
            return RedirectResponse(request.url_for("index"), status_code=303)
        rejected = job.outcome is not None and not job.outcome.accepted_for_review
        if job.error or rejected:
            # Back to the form with everything still filled in, and the reason on top.
            if job.outcome is not None:
                message = job.outcome.message
                if job.outcome.suggestion:
                    message += " " + suggestion_sentence(job.outcome.suggestion)
            else:
                message = "Something went wrong. Please try again in a moment."
            return TEMPLATES.TemplateResponse(request, "form.html", form_context(message, job.form))
        return TEMPLATES.TemplateResponse(
            request, "status.html", {"job": job, "catalog": catalog, "now": time.time()}
        )

    async def board(request: Request) -> Response:
        proposals = await asyncio.to_thread(store.list_board_proposals)
        track_names = {track.id: track.name for track in catalog.tracks}
        track = request.query_params.get("track")
        if track not in track_names:
            track = None
        shown = [p for p in proposals if track is None or p["track"] == track]
        groups = [
            (group, [p for p in shown if p["status"] in group.statuses]) for group in BOARD_GROUPS
        ]
        return TEMPLATES.TemplateResponse(
            request,
            "board.html",
            {
                "catalog": catalog,
                "groups": groups,
                "total": len(shown),
                "track_names": track_names,
                "track_counts": {t: sum(p["track"] == t for p in proposals) for t in track_names},
                "all_count": len(proposals),
                "selected_track": track,
                "next_steps": NEXT_STEPS,
            },
        )

    async def agenda(request: Request) -> Response:
        bookings = await asyncio.to_thread(store.list_agenda)
        return TEMPLATES.TemplateResponse(
            request,
            "agenda.html",
            {
                "catalog": catalog,
                "days": agenda_days(bookings, catalog.event.timezone),
                "track_names": {track.id: track.name for track in catalog.tracks},
            },
        )

    return [
        Route("/", index, name="index"),
        Route("/propose", propose, methods=["POST"], name="propose"),
        Route("/status/{job_id}", status, name="status"),
        Route("/board", board, name="board"),
        Route("/agenda", agenda, name="agenda"),
        Mount("/static", StaticFiles(directory=STATIC_DIR), name="static"),
    ]

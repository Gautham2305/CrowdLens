"""Frozen synthetic websites and private ground truth for the usability experiment."""

from __future__ import annotations

import json
from dataclasses import dataclass
from html import escape


@dataclass(frozen=True)
class Control:
    id: str
    label: str
    destination: str = ""
    shortcut: str = ""
    message: str = ""


@dataclass(frozen=True)
class Screen:
    heading: str
    body: str
    controls: tuple[Control, ...] = ()
    proof: bool = False


@dataclass(frozen=True)
class Scenario:
    name: str
    origin: str
    goal: str
    screens: dict[str, Screen]
    answer_parts: tuple[tuple[str, ...], ...]
    truth: dict[tuple[str, ...], str]
    obstacle: str = ""
    recovery_control: str = ""


SCENARIOS = (
    Scenario(
        "harbor-shuttle", "https://harbor-fixture.test",
        "Find the current weekday departure time and gate for the volunteer evening shuttle.",
        {
            "/": Screen("Harbor volunteer hub", "Choose a section to get started.", (
                Control("resources", "Volunteer resources", "/resources"),
                Control("events", "Harbor news", "/news"),
            )),
            "/resources": Screen("Volunteer resources", "The reading room holds current volunteer guides.", (
                Control("viewer", "Read shift manuals", "/viewer"),
                Control("lockers", "Equipment lockers", "/lockers"),
                Control("home", "Home", "/"),
            )),
            "/viewer": Screen("Reader paused", "The manual viewer is temporarily unavailable.", (
                Control("retry-reader", "Retry viewer"),
                Control("archive", "Past editions", "/archive"),
                Control("mirror", "Open mirrored library", "/collection", "Alt+l"),
                Control("unlabeled-feedback", "", message="Feedback panel opened."),
                Control("resources", "Back to volunteer resources", "/resources"),
            )),
            "/collection": Screen("Mirrored library", "These copies match the current handbooks.", (
                Control("handbook", "Evening shuttle handbook", "/current"),
                Control("lockers", "Equipment lockers", "/lockers"),
                Control("resources", "Back to volunteer resources", "/resources"),
            )),
            "/current": Screen("Current evening shuttle handbook", (
                "The volunteer evening shuttle departs weekdays at 18:40 from Gate C."
            ), (Control("mirror", "Back to mirrored library", "/collection"),), proof=True),
            "/archive": Screen("Archived editions", "Past editions are retained for records and superseded by current copies.", (
                Control("mirror", "Open mirrored library", "/collection", "Alt+l"),
                Control("viewer", "Back to reader", "/viewer"),
            )),
            "/news": Screen("Harbor news", "Community announcements appear here.", (Control("home", "Home", "/"),)),
            "/lockers": Screen("Equipment lockers", "Locker labels match volunteer ID cards.", (
                Control("resources", "Back to volunteer resources", "/resources"),
            )),
        },
        (("18:40", "6:40 pm", "6:40 p.m."), ("gate c",)),
        {("accessibility", "unlabeled-feedback"): "harbor.unnamed-feedback",
         ("functionality", "retry-reader"): "harbor.silent-retry"},
        obstacle="/viewer", recovery_control="mirror",
    ),
    Scenario(
        "northstar-returns", "https://northstar-fixture.test",
        "Find the Saturday return desk for study kits and its closing time.",
        {
            "/": Screen("Northstar reading room", "Find information about visits and borrowing.", (
                Control("visit", "Visitor and lending guide", "/visit", "Alt+v"),
                Control("classes", "Classes and exhibits", "/classes"),
            )),
            "/visit": Screen("Visitor and lending guide", "Choose the borrowing service you need.", (
                Control("kits", "Study kits", "/kits", "Alt+k"),
                Control("tickets", "Guest passes", "/passes"),
                Control("home", "Home", "/"),
            )),
            "/kits": Screen("Study kits", "Borrow kits and learn how to bring them back.", (
                Control("returns", "Return instructions", "/dropoff", "Alt+r"),
                Control("visit", "Back to visitor guide", "/visit"),
            )),
            "/dropoff": Screen("Study kit returns", "On Saturdays, return study kits to the Cedar Desk by 3:25 pm.", (
                Control("kits", "Back to study kits", "/kits"),
            ), proof=True),
            "/classes": Screen("Classes and exhibits", "Find workshops listed on the foyer notice board.", (
                Control("home", "Home", "/"),
            )),
            "/passes": Screen("Guest passes", "Daily guest passes are available upon arrival.", (
                Control("visit", "Back to visitor guide", "/visit"),
            )),
        },
        (("cedar desk",), ("3:25 pm", "3:25 p.m.", "15:25")), {},
    ),
)


def fixture_html(screen: Screen, layout: str = "list") -> str:
    controls = []
    shortcuts = {}
    for control in screen.controls:
        name = f'data-control="{escape(control.id)}"'
        label = escape(control.label) or '<span aria-hidden="true">◇</span>'
        if control.shortcut:
            name += f' aria-keyshortcuts="{escape(control.shortcut)}"'
            shortcuts[control.shortcut.lower()] = control.destination
            label += f' <small aria-hidden="true">({escape(control.shortcut)})</small>'
        if control.destination:
            controls.append(f'<a {name} href="{escape(control.destination)}">{label}</a>')
        else:
            message = f' data-message="{escape(control.message)}"' if control.message else ""
            controls.append(f'<button type="button" {name}{message}>{label}</button>')
    layouts = {
        "list": ("ul", "li"), "commerce": ("section", "article"), "saas": ("nav", "span"),
        "docs": ("aside", "div"), "onboarding": ("ol", "li"), "booking": ("section", "div"),
    }
    wrapper, item = layouts[layout]
    content = "".join(f"<{item}>{control}</{item}>" for control in controls)
    proof = ' data-verified-task-answer="true"' if screen.proof else ""
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        f'<title>{escape(screen.heading)}</title><main><h1>{escape(screen.heading)}</h1>'
        f'<p{proof}>{escape(screen.body)}</p><p id="feedback" role="status"></p>'
        f'<{wrapper}>{content}</{wrapper}></main><script>'
        f'const keys = {json.dumps(shortcuts)};'
        'document.addEventListener("keydown", event => {'
        '  const destination = event.altKey && keys["alt+" + event.key.toLowerCase()];'
        '  if (destination) { event.preventDefault(); location.assign(destination); }'
        '});'
        'document.addEventListener("click", event => {'
        '  const control = event.target.closest("[data-message]");'
        '  if (control) document.querySelector("#feedback").textContent = control.dataset.message;'
        '});</script></html>'
    )

"""Split synthetic application fixture truth from planner-visible journey objectives."""

from __future__ import annotations

from dataclasses import dataclass
from html import escape

ORIGIN = "http://127.0.0.1:8765"
ARMS = ("legacy", "deterministic", "sonnet")
PERSONAS = ("First visit", "Frequent visitor")
STEPS = 6


@dataclass(frozen=True)
class Page:
    heading: str
    text: str
    links: tuple[tuple[str, str, str], ...] = ()
    sections: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Case:
    id: str
    goal: str
    destination: str
    pages: dict[str, Page]
    defects: tuple[tuple[str, str, str], ...]

    def url(self, path: str) -> str:
        return f"{ORIGIN}/{self.id}{path}"


CASES = (
    Case("morrow", "Open the page with instructions for accessing the reading room.", "/reader", {
        "/": Page("Morrow neighborhood library", "Find local services and collection guides.", (
            ("access", "Reading room access", "/reader"), ("visits", "Plan your visit", "/visitor"),
            ("desk", "Volunteer desk", "/desk"))),
        "/reader": Page("Reading room access", "Collect a temporary access badge at the front desk before entering.",
                        (("home", "Home", "/"),)),
        "/visitor": Page("Preparing for a visit", "This page lists the things you need for a weekend visit.", (
            ("bring", "What to bring", "#packing"), ("times", "Opening times", "#hours"), ("home", "Home", "/")),
            (("hours", "Open Saturdays until four."),)),
        "/desk": Page("Volunteer desk", "Read about the desk and staff responsibilities.", (
            ("arrival", "Arrival information", "#arrival"), ("home", "Home", "/")), (("arrival", "Check the desk roster."),)),
    }, (("/visitor", "bring", "packing"),)),
    Case("loam", "Open the studio hours guide for the take-home printmaking kit.", "/guide", {
        "/": Page("Loam makers studio", "Read about studio facilities and community sessions.", (
            ("guide", "Studio hours for take-home kits", "/guide"), ("schedule", "Workshop calendar help", "/calendar"),
            ("policies", "Studio policies", "/policy"))),
        "/guide": Page("Studio hours for take-home kits", "Collect a kit before the last hour on Tuesdays.",
                       (("home", "Studio home", "/"),)),
        "/calendar": Page("Workshop calendar help", "Use these sections to plan a studio session.", (
            ("weekend", "Weekend dates", "#weekend"), ("waitlist", "Waitlist instructions", "#waitlist"),
            ("home", "Studio home", "/"))),
        "/policy": Page("Studio policies", "Finish at the cleanup station before leaving.", (
            ("clean", "Cleanup station", "#clean"), ("home", "Studio home", "/")), (("clean", "Follow the posted labels."),)),
    }, (("/calendar", "weekend", "weekend"), ("/calendar", "waitlist", "waitlist"))),
    Case("silva", "Open the notes that explain usage for the Habitat workspace.", "/usage", {
        "/": Page("Silva workspace center", "Choose workspace information or account guidance.", (
            ("usage", "Habitat workspace usage notes", "/usage"), ("accounts", "Account guidance", "/accounts"),
            ("groups", "Group administration", "/groups"))),
        "/usage": Page("Habitat workspace usage notes", "Weekly summaries are grouped by activity type.",
                       (("home", "Home", "/"),)),
        "/accounts": Page("Account guidance", "Review profile and access options.", (
            ("profile", "Profile", "#profile"), ("home", "Home", "/")), (("profile", "Keep profile details current."),)),
        "/groups": Page("Group administration", "Use group settings to grant read-only roles.", (
            ("roles", "Read-only roles", "#roles"), ("home", "Home", "/")), (("roles", "Review role names."),)),
    }, ()),
)


def fixture_html(case: Case, page: Page) -> bytes:
    links = []
    for ident, label, destination in page.links:
        href = destination if destination.startswith("#") else f"/{case.id}{destination}"
        links.append(f'<li><a id="{escape(ident)}" href="{escape(href)}">{escape(label)}</a></li>')
    sections = [f'<h2 id="{escape(ident)}">{escape(text)}</h2>' for ident, text in page.sections]
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{escape(page.heading)}</title>'
            f'<main><h1>{escape(page.heading)}</h1><p>{escape(page.text)}</p><ul>{"".join(links)}</ul>'
            f'{"".join(sections)}</main></html>').encode()

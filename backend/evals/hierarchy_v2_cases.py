"""Version two of the paired navigation and section-link benchmark."""

from dataclasses import replace

from backend.evals.hierarchy_cases import CASES as ORIGINAL_CASES


def _v2_control(ident, destination):
    return f"{ident}-link" if destination == f"#{ident}" else ident


def _version_fixture(case):
    # A control ID must not act as its own target or shadow the intended section.
    pages = {path: replace(page, links=tuple((_v2_control(ident, destination), label, destination)
                                           for ident, label, destination in page.links))
             for path, page in case.pages.items()}
    annotations = tuple((path, _v2_control(control, f"#{fragment}"), fragment)
                        for path, control, fragment in case.defects)
    return replace(case, pages=pages, defects=annotations)


CASES_V2 = tuple(_version_fixture(case) for case in ORIGINAL_CASES)


def completion_predicates(case):
    return [
        {"type": "url_exact", "value": case.url(case.destination)},
        {"type": "heading_exact", "value": case.pages[case.destination].heading},
    ]

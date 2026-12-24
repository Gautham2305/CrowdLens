from types import SimpleNamespace

from backend.evals.run_benchmark import _score_engine


def test_keyword_scorer_assigns_each_finding_to_at_most_one_defect():
    defects = [
        {"engine": "functional", "id": "FUNC-SAAS-01", "route": "/saas/dashboard"},
        {"engine": "functional", "id": "FUNC-SAAS-02", "route": "/saas/dashboard"},
    ]
    overlapping = SimpleNamespace(
        engine="functional", url="http://fixture.test/saas/dashboard",
        title="TypeError loading projects", summary="The workspace returned HTTP 500.",
    )
    off_route = SimpleNamespace(
        engine="functional", url="http://fixture.test/elsewhere?path=/saas/dashboard",
        title=overlapping.title, summary=overlapping.summary,
    )
    score = _score_engine("functional", defects, [overlapping, off_route], [])
    assert score["true_positives_matched"] == 1
    assert score["false_negatives"] == 1
    assert score["precision"] == 0.5

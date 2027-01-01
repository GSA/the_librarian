"""Reciprocal Rank Fusion of ranked candidate lists (Kata bdq2). Pure: no index, no store."""

RRF_K = 60


def fuse(lists, *, low=frozenset(), low_last=False):
    """Fuse ``lists`` (each a list of locators, best first) by ``sum 1 / (RRF_K + rank)``, ranks from 1.

    Returns ``[(locator, score)]`` best first. Ties break on the best rank any list gave the locator, then on the
    earlier list, then the locator text, so the order is stable. With ``low_last`` every locator in ``low`` follows
    every other one (the ``low_confidence=last`` rule), each group in fused order."""
    score, best, first = {}, {}, {}
    for number, ranked in enumerate(lists):
        for rank, locator in enumerate(dict.fromkeys(ranked), 1):
            score[locator] = score.get(locator, 0.0) + 1.0 / (RRF_K + rank)
            best[locator] = min(best.get(locator, rank), rank)
            first.setdefault(locator, number)
    order = sorted(score, key=lambda item: (
        (item in low) if low_last else False, -round(score[item], 12), best[item], first[item], item))
    return [(item, score[item]) for item in order]

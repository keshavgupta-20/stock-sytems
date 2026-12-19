"""Revenue share, coverage, role and growth calculation (Module 5, step 4)."""
from __future__ import annotations

NOT_COMPARABLE = "not_comparable"


def compute_shares(revenues: list[float | None], total: float | None) -> list[float | None]:
    """denominator = total if given, else sum of known revenues.

    Share = revenue / denominator * 100, rounded to 1 decimal. If any revenue is
    unknown and total is not given, shares of known businesses are still computed
    against the known sum (the importer records a 'partial revenue' warning).
    """
    known = [r for r in revenues if r is not None]
    denominator = total if total else sum(known)
    if not denominator or denominator <= 0:
        return [None] * len(revenues)
    return [None if r is None else round(r / denominator * 100, 1) for r in revenues]


def coverage(shares: list[float | None]) -> float:
    """Sum of the known shares (percent of company revenue explained by known figures)."""
    return round(sum(s for s in shares if s is not None), 1)


def assign_roles(shares: list[float | None], primary_min: float = 40,
                 secondary_min: float = 10, is_main: list[bool] | None = None,
                 coverage_min: float = 50) -> list[str]:
    """Roles for one company-year.

    Normal case (coverage >= coverage_min): the largest known share, or any share
    >= primary_min, is Primary; secondary_min <= share < primary_min is Secondary;
    below is Minor; an unknown share is Unknown.

    Incomplete case (coverage < coverage_min): the known figures cannot tell which
    business is the main one, so Primary is the business marked is_main_business
    (the first business if none is marked), whether or not its revenue is known.
    Businesses without revenue are Unknown - never Minor, never Primary (except the
    marked main business). The others are Secondary or Minor by share.
    """
    n = len(shares)
    is_main = list(is_main or [False] * n)
    known = [s for s in shares if s is not None]
    if not known or coverage(shares) < coverage_min:
        main = is_main.index(True) if True in is_main else 0
        roles = []
        for i, s in enumerate(shares):
            if i == main:
                roles.append("Primary")
            elif s is None:
                roles.append("Unknown")
            elif s >= secondary_min:
                roles.append("Secondary")
            else:
                roles.append("Minor")
        return roles
    largest = shares.index(max(known))
    roles = []
    for i, s in enumerate(shares):
        if s is None:
            roles.append("Unknown")
        elif i == largest or s >= primary_min:
            roles.append("Primary")
        elif s >= secondary_min:
            roles.append("Secondary")
        else:
            roles.append("Minor")
    return roles


def growth(current: float | None, previous: float | None, prev_min_pct: float = 5,
           min_pct: float = -80, max_pct: float = 200) -> tuple[float | None, str | None]:
    """(growth %, flag). Growth is None with flag 'not_comparable' when the previous
    year is missing or <= 0, is below prev_min_pct % of the current year (a business
    that barely existed), or the result falls outside min_pct..max_pct. No current
    revenue -> (None, None)."""
    if current is None:
        return None, None
    if previous is None or previous <= 0 or previous < current * prev_min_pct / 100:
        return None, NOT_COMPARABLE
    g = round((current - previous) / previous * 100, 1)
    if g < min_pct or g > max_pct:
        return None, NOT_COMPARABLE
    return g, None


def growth_pct(current: float | None, previous: float | None) -> float | None:
    """(current - previous) / previous * 100, 1 decimal; None if previous <= 0 or missing."""
    if current is None or previous is None or previous <= 0:
        return None
    return round((current - previous) / previous * 100, 1)

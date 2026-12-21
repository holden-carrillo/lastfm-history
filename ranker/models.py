"""Rating models. Swap in your own by adding a class with the same interface.

A model takes the album ids and the full matchup history (oldest first) and
returns a rating per album. Ratings are recomputed from scratch on every
request, so changing the model re-rates every past decision; nothing about the
model is stored in the matchups database.
"""

from __future__ import annotations

import math
from typing import Iterable, Protocol, Sequence

# (album_a, album_b, winner) — winner is album_a or album_b
Match = tuple[str, str, str]

BASE = 1500.0


class RatingModel(Protocol):
    name: str
    description: str

    def rate(self, album_ids: Iterable[str], matches: Sequence[Match]) -> dict[str, float]:
        ...


class Elo:
    """Classic Elo, replayed in date order. Recent results move ratings most."""

    name = "elo"

    def __init__(self, k: float = 32.0):
        self.k = k
        self.description = f"Elo, K={k:g}, start {BASE:g}, replayed in date order"

    def rate(self, album_ids, matches):
        r = {a: BASE for a in album_ids}
        for a, b, w in matches:
            ra, rb = r.setdefault(a, BASE), r.setdefault(b, BASE)
            ea = 1 / (1 + 10 ** ((rb - ra) / 400))
            sa = 1.0 if w == a else 0.0
            r[a] = ra + self.k * (sa - ea)
            r[b] = rb - self.k * (sa - ea)
        return r


class BradleyTerry:
    """Bradley-Terry strengths fitted to all matchups at once (order-independent).

    P(i beats j) = p_i / (p_i + p_j). Fitted with the MM algorithm (Hunter
    2004). A small prior (`prior` virtual wins and losses against an average
    opponent) keeps unbeaten or winless albums finite. Reported on the Elo
    scale: 1500 + 400*log10(p_i / geometric mean), so a 400-point gap means
    10:1 odds.
    """

    name = "bt"

    def __init__(self, prior: float = 1.0, iterations: int = 500, tol: float = 1e-9):
        self.prior = prior
        self.iterations = iterations
        self.tol = tol
        self.description = (f"Bradley-Terry (MM fit, prior {prior:g} win + {prior:g} loss), "
                            "shown on the Elo scale")

    def rate(self, album_ids, matches):
        ids = list(dict.fromkeys(list(album_ids) + [x for m in matches for x in m[:2]]))
        idx = {a: i for i, a in enumerate(ids)}
        n = len(ids)
        if n == 0:
            return {}
        wins = [self.prior] * n
        pair_counts: list[dict[int, float]] = [dict() for _ in range(n)]
        for a, b, w in matches:
            i, j = idx[a], idx[b]
            wins[idx[w]] += 1
            pair_counts[i][j] = pair_counts[i].get(j, 0) + 1
            pair_counts[j][i] = pair_counts[j].get(i, 0) + 1

        p = [1.0] * n
        for _ in range(self.iterations):
            new = []
            for i in range(n):
                # prior: 2*prior games against a virtual opponent of strength 1
                denom = 2 * self.prior / (p[i] + 1.0)
                for j, c in pair_counts[i].items():
                    denom += c / (p[i] + p[j])
                new.append(wins[i] / denom)
            # normalise to geometric mean 1
            g = math.exp(sum(math.log(x) for x in new) / n)
            new = [x / g for x in new]
            delta = max(abs(math.log(x) - math.log(y)) for x, y in zip(new, p))
            p = new
            if delta < self.tol:
                break
        return {a: BASE + 400 * math.log10(p[idx[a]]) for a in ids}


MODELS = {"bt": BradleyTerry, "elo": Elo}


def get_model(name: str) -> RatingModel:
    try:
        return MODELS[name]()
    except KeyError:
        raise ValueError(f"Unknown model '{name}'. Choose from: {', '.join(MODELS)}") from None

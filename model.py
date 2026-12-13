"""Matematikken bag v3. Ingen netværk og ingen filer, så alt kan testes."""
import math
from collections import deque

TWAP = 60  # Polymarket afgør på Chainlinks 60-sekunders gennemsnit


class Hawkes:
    """lambda(t) = mu + sum(alpha * exp(-beta * (t - t_i))). mu læres af den sidste time."""

    MEMORY = 3600

    def __init__(self, alpha, beta, t0):
        self.alpha, self.beta, self.t0 = alpha, beta, t0
        self.excite = 0.0
        self.net = 0.0  # + = shorts lukkes (pris op), - = longs lukkes (pris ned)
        self.last = t0
        self.events = deque()

    def _decay(self, t):
        k = math.exp(-self.beta * max(0.0, t - self.last))
        self.excite *= k
        self.net *= k
        self.last = max(t, self.last)

    def add(self, t, push):
        self._decay(t)
        self.excite += self.alpha
        self.net += self.alpha * push
        self.events.append(t)

    def mu(self, t):
        while self.events and self.events[0] < t - self.MEMORY:
            self.events.popleft()
        # Mindst 10 minutter i nævneren, så de første hændelser ikke giver en vild rate.
        span = min(self.MEMORY, max(600.0, t - self.t0))
        return max(0.002, len(self.events) / span * (1 - self.alpha / self.beta))

    def read(self, t):
        self._decay(t)
        mu = self.mu(t)
        return mu + self.excite, mu


def cascade_threshold(mu, cfg):
    return max(mu * cfg["cascade_multiple"], mu + cfg["cascade_min_rise"])


def ofi(bid_qty, ask_qty):
    total = bid_qty + ask_qty
    return (bid_qty - ask_qty) / total if total > 0 else 0.0


def direction(lam, threshold, imbalance, net, cfg):
    """+1 op, -1 ned, 0 ingen handel. Ordrebog og likvidationer må ikke modsige hinanden."""
    if lam < threshold or abs(imbalance) < cfg["ofi_min"]:
        return 0
    side = 1 if imbalance > 0 else -1
    return 0 if net * side < 0 else side


class Prices:
    """Én pris pr. sekund, seneste 15 minutter."""

    def __init__(self):
        self.p = {}

    def add(self, sec, price):
        self.p[int(sec)] = price
        if len(self.p) > 1000:
            for k in sorted(self.p)[:100]:
                del self.p[k]

    def mean(self, start, end):
        """Gennemsnit af sekunderne [start, end). None hvis over 15 % mangler."""
        start, end = int(start), int(end)
        v = [self.p[s] for s in range(start, end) if s in self.p]
        return sum(v) / len(v) if v and len(v) >= 0.85 * (end - start) else None

    def sigma(self, now, window=600, step=5):
        """Volatilitet pr. kvadratrod-sekund fra 5-sekunders afkast."""
        now = int(now)
        r = [math.log(self.p[s] / self.p[s - step]) for s in range(now - window, now, step)
             if s in self.p and s - step in self.p]
        if len(r) < 24:
            return None
        return max(math.sqrt(sum(x * x for x in r) / len(r) / step), 5e-6)


def prob_up(price, strike, left, sigma, known_avg=None, drift=0.0, basis_bp=1.0):
    """Sandsynlighed for at det sidste 60-sekunders gennemsnit ender >= startgennemsnittet.

    drift er det forventede ekstra ryk (log-afkast) fra kaskaden.
    known_avg er gennemsnittet af den del af slutminuttet, der allerede er gået.
    """
    if left >= TWAP:
        mean = math.log(price / strike) + drift
        var = sigma ** 2 * (left - TWAP + TWAP / 3)
    else:
        w = left / TWAP
        avg = price * w + (price if known_avg is None else known_avg) * (1 - w)
        mean = math.log(avg / strike) + drift * w / 2
        var = sigma ** 2 * left ** 3 / (3 * TWAP ** 2)
    sd = math.sqrt(var + (basis_bp / 1e4) ** 2)
    p = 0.5 * (1 + math.erf(mean / sd / math.sqrt(2)))
    return min(0.98, max(0.02, p))


def cascade_drift(side, lam, threshold, imbalance, sigma, left, k):
    strength = min(1.0, lam / threshold - 0.5) * abs(imbalance)
    return side * k * strength * sigma * math.sqrt(min(left, 60))


def fee_per_share(price, rate, exponent=1):
    return rate * (price * (1 - price)) ** exponent


def stake(p, cost, bank, cfg):
    """Kelly med loft, eller fast andel af saldoen. cost er pris + gebyr pr. andel."""
    if not 0 < cost < 1 or p <= cost:
        return 0.0
    if cfg.get("fixed_bet"):
        return bank * cfg["max_bet"]
    return bank * min(cfg["max_bet"], cfg["kelly"] * (p - cost) / (1 - cost))


def walk(asks, budget, p, min_edge, rate, exponent=1):
    """Køb nedefra i ordrebogen, så længe hver andel stadig har nok fordel.

    Returnerer (andele, betalt for andele, gebyr)."""
    shares = paid = fees = 0.0
    for price, size in sorted(asks):
        fee = fee_per_share(price, rate, exponent)
        if p - price - fee < min_edge:
            break
        n = min(size, (budget - paid - fees) / (price + fee))
        if n <= 1e-9:
            break
        shares += n
        paid += n * price
        fees += n * fee
    return shares, paid, fees

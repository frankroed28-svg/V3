"""v3 Liquidation Hunter. KUN PAPIRPENGE.

Læser offentlige data. Der er ingen wallet, ingen nøgler og ingen kode, der kan sende en ordre.
"""
import argparse
import asyncio
import json
import os
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import model as m

ROOT = Path(__file__).parent
# V3_MODE vælger forsøg, hvert med egen saldo:
#   5m  = kaskade-jagt på 5-minutters runder (data)
#   15m = kaskade-jagt på 15-minutters runder (data15)
#   lag = forsinkelse: køb i sidste minut, når Polymarket ikke har fulgt med (datalag)
MODE = os.environ.get("V3_MODE", "5m")
TF = "5m" if MODE == "lag" else MODE
SUFFIX = {"5m": "", "15m": "15", "lag": "lag"}[MODE]
DATA = ROOT / ("data" + SUFFIX)
CFG = json.loads((ROOT / "config.json").read_text())
if SUFFIX:
    CFG.update(json.loads((ROOT / f"config{SUFFIX}.json").read_text()))
GAMMA = "https://gamma-api.polymarket.com/markets"
CLOB = "https://clob.polymarket.com/book"
STEP = {"5m": 300, "15m": 900}[TF]
DK = ZoneInfo("Europe/Copenhagen")
TITLE = {"5m": "Liquidation Hunter, 5-minutters runder", "15m": "Liquidation Hunter, 15-minutters runder",
         "lag": "Forsinkelse, sidste minut af 5-minutters runder"}[MODE]


def fetch(url, **params):
    import requests
    r = requests.get(url, params=params, timeout=6, headers={"User-Agent": "v3-paper-bot (read-only)"})
    r.raise_for_status()
    return r.json()


def parse_market(raw):
    rules = raw.get("feeSchedule") or {}
    if raw.get("feesEnabled") and "rate" not in rules:
        raise ValueError("gebyr mangler")  # hellere ingen handel end en gratis handel
    tokens = dict(zip(json.loads(raw["outcomes"]), json.loads(raw["clobTokenIds"])))
    return {
        "up": tokens["Up"], "down": tokens["Down"],
        "rate": float(rules["rate"]) if raw.get("feesEnabled") else 0.0,
        "exp": float(rules.get("exponent", 1)),
        "min": float(raw.get("orderMinSize") or 5),
        "open": bool(raw.get("acceptingOrders")),
        "twap": "twap-60s" in (raw.get("resolutionSource") or ""),
    }


def parse_winner(raw):
    """'up', 'down' eller None, hvis Polymarket ikke har afgjort endnu."""
    if not raw.get("closed"):
        return None
    prices = dict(zip(json.loads(raw["outcomes"]), map(float, json.loads(raw["outcomePrices"]))))
    if prices == {"Up": 1.0, "Down": 0.0}:
        return "up"
    if prices == {"Up": 0.0, "Down": 1.0}:
        return "down"
    return None


class Account:
    def __init__(self, path=DATA / "state.json"):
        self.path = path
        if path.exists():
            self.s = json.loads(path.read_text())
        else:
            self.s = {"cash": float(CFG["start_usd"]), "open": [], "closed": [], "since": time.time(),
                      "cascades": 0, "skips": {}, "liqs": {}}

    def save(self):
        self.path.parent.mkdir(exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s, indent=1))
        tmp.replace(self.path)

    @property
    def locked(self):
        return sum(p["cost"] for p in self.s["open"])

    @property
    def bank(self):
        return self.s["cash"] + self.locked  # åbne handler til kostpris

    def has(self, slug):
        return any(p["slug"] == slug for p in self.s["open"] + self.s["closed"][-50:])

    def skip(self, why):
        self.s["skips"][why] = self.s["skips"].get(why, 0) + 1

    def buy(self, **pos):
        self.s["cash"] -= pos["cost"]
        self.s["open"].append(pos)
        self.save()

    def settle(self, pos, winner):
        pay = pos["shares"] if winner == pos["side"] else 0.0
        self.s["cash"] += pay
        self.s["open"].remove(pos)
        self.s["closed"].append({**pos, "winner": winner, "pnl": pay - pos["cost"]})
        self.save()


class Asset:
    def __init__(self, t):
        self.prices = m.Prices()
        self.hawkes = m.Hawkes(CFG["hawkes_alpha"], CFG["hawkes_beta"], t)
        self.mid = self.mid_t = self.ofi = self.ofi_t = 0.0
        self.in_cascade = False
        self.busy = False

    def set_ofi(self, t, value):
        w = min(1.0, (t - self.ofi_t) / CFG["ofi_smooth_sec"])
        self.ofi += w * (value - self.ofi)
        self.ofi_t = t


class Bot:
    def __init__(self):
        t = time.time()
        self.acc = Account()
        self.a = {x: Asset(t) for x in CFG["assets"]}
        self.markets = {}
        self.feeds = {}
        self.seen = set()

    def log(self, *args):
        print(datetime.now(DK).strftime("%H:%M:%S"), *args, flush=True)

    # ---------- datakilder ----------
    def liq(self, source, coin, push):
        if coin in self.a:
            self.a[coin].hawkes.add(time.time(), push)
            self.acc.s["liqs"][source] = self.acc.s["liqs"].get(source, 0) + 1

    def on_okx(self, d):
        ch = d.get("arg", {}).get("channel")
        for row in d.get("data", []):
            inst = row.get("instId") or d["arg"].get("instId", "")
            coin = inst.split("-")[0]
            if ch == "liquidation-orders" and inst.endswith("-USDT-SWAP") and coin in self.a:
                for x in row["details"]:
                    key = (inst, x["ts"], x["bkPx"], x["sz"], x["side"])
                    if key not in self.seen:
                        if len(self.seen) > 20000:
                            self.seen.clear()
                        self.seen.add(key)
                        self.liq("OKX", coin, 1 if x["side"] == "buy" else -1)
            elif ch in ("books5", "bbo-tbt") and coin in self.a and row["bids"] and row["asks"]:
                t, a = time.time(), self.a[coin]
                if ch == "books5":
                    a.set_ofi(t, m.ofi(sum(float(b[1]) for b in row["bids"]), sum(float(b[1]) for b in row["asks"])))
                else:
                    a.mid, a.mid_t = (float(row["bids"][0][0]) + float(row["asks"][0][0])) / 2, t

    def on_bybit(self, d):
        if str(d.get("topic", "")).startswith("allLiquidation"):
            for x in d["data"]:  # S=Buy betyder, at en long blev likvideret
                self.liq("Bybit", x["s"].removesuffix("USDT"), -1 if x["S"] == "Buy" else 1)

    def on_binance(self, d):
        if d.get("e") == "forceOrder" and d["o"]["s"].endswith("USDT"):
            self.liq("Binance", d["o"]["s"].removesuffix("USDT"), 1 if d["o"]["S"] == "BUY" else -1)

    def on_gate(self, d):
        if d.get("event") == "update":
            for x in d["result"]:  # Gate oplyser ikke en sikker retning, så den tæller kun i tempoet
                self.liq("Gate", x["contract"].split("_")[0], 0)

    async def feed(self, name, urls, sub, handler, ping=None):
        import websockets
        n = 0
        while True:
            try:
                async with websockets.connect(urls[n % len(urls)], open_timeout=10, max_size=None) as ws:
                    if sub:
                        await ws.send(json.dumps(sub() if callable(sub) else sub))
                    self.feeds[name] = "forbundet"
                    idle = 0
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), 15)
                            idle = 0
                        except asyncio.TimeoutError:
                            idle += 1
                            if name == "OKX" and idle > 2:
                                raise ConnectionError("ingen data")
                            if ping:
                                await ws.send(ping)
                            continue
                        if raw == "pong":
                            continue
                        d = json.loads(raw)
                        if name == "OKX" and d.get("event") == "error":
                            self.log("OKX afviste en kanal:", raw[:200])  # de andre mønter kører videre
                            continue
                        if d.get("event") == "error" or d.get("success") is False or d.get("error"):
                            raise ConnectionError(raw[:150])
                        handler(d)
            except Exception as e:  # en kilde må gerne dø uden at botten stopper
                self.feeds[name] = f"nede ({type(e).__name__})"
                self.log(name, "afbrudt:", repr(e)[:200])
            n += 1
            await asyncio.sleep(min(60, 3 * n))

    def feed_tasks(self):
        coins = CFG["assets"]
        okx = [{"channel": "liquidation-orders", "instType": "SWAP"}]
        for c in coins:
            okx += [{"channel": "books5", "instId": f"{c}-USDT-SWAP"}, {"channel": "bbo-tbt", "instId": f"{c}-USDT"}]
        return [
            self.feed("OKX", ["wss://ws.okx.com/ws/v5/public", "wss://ws.okx.com:8443/ws/v5/public"],
                      {"op": "subscribe", "args": okx}, self.on_okx, "ping"),
            self.feed("Bybit", ["wss://stream.bybit.com/v5/public/linear"],
                      {"op": "subscribe", "args": [f"allLiquidation.{c}USDT" for c in coins]},
                      self.on_bybit, '{"op":"ping"}'),
            self.feed("Binance", ["wss://fstream.binance.com/market/ws/!forceOrder@arr"], None, self.on_binance),
            self.feed("Gate", ["wss://fx-ws.gateio.ws/v4/ws/usdt"],
                      lambda: {"time": int(time.time()), "channel": "futures.public_liquidates",
                               "event": "subscribe", "payload": [f"{c}_USDT" for c in coins]},
                      self.on_gate),
        ]

    # ---------- handel ----------
    def estimate(self, coin, start, t):
        """(sandsynlighed for op, retning) eller en tekst med grunden til ikke at handle."""
        a = self.a[coin]
        left = start + STEP - t
        if t - a.mid_t > 10 or t - a.ofi_t > 3:
            return "gammel pris"
        lam, mu = a.hawkes.read(t)
        thr = m.cascade_threshold(mu, CFG)
        side = m.direction(lam, thr, a.ofi, a.hawkes.net, CFG)
        if not side:
            return "ordrebog uklar"
        strike, sigma = a.prices.mean(start - 60, start), a.prices.sigma(t)
        if not strike or not sigma:
            return "varmer op"
        known = None
        if left < m.TWAP - 1:
            known = a.prices.mean(start + STEP - 60, t)
            if known is None:
                return "varmer op"
        drift = m.cascade_drift(side, lam, thr, a.ofi, sigma, left, CFG["drift_k"])
        return m.prob_up(a.mid, strike, left, sigma, known, drift, CFG["basis_bp"]), side

    async def market(self, slug):
        if slug not in self.markets:
            rows = await asyncio.to_thread(fetch, GAMMA, slug=slug)
            if not rows:
                raise ValueError("marked findes ikke")
            if len(self.markets) > 200:
                self.markets.clear()
            self.markets[slug] = parse_market(rows[0])
        return self.markets[slug]

    async def snipe(self, coin, start):
        """Forsinkelse: i sidste minut er udfaldet ofte næsten givet af gennemsnitsprisen.
        Køb kun, hvis Polymarkets pris endnu ikke har fulgt med."""
        slug = f"{coin.lower()}-updown-{TF}-{start}"
        a, t = self.a[coin], time.time()
        left = start + STEP - t
        if t - a.mid_t > 3:
            return "gammel pris"
        strike, sigma = a.prices.mean(start - 60, start), a.prices.sigma(t)
        known = a.prices.mean(start + STEP - 60, t) if left < m.TWAP - 1 else None
        if not strike or not sigma or (left < m.TWAP - 1 and known is None):
            return "varmer op"
        up = m.prob_up(a.mid, strike, left, sigma, known, 0.0, CFG["basis_bp"])
        side, p = ("up", up) if up >= 0.5 else ("down", 1 - up)
        if p < CFG["lag_min_p"]:
            return "ikke afgjort nok"
        mk = await self.market(slug)
        if not mk["open"] or not mk["twap"]:
            return "marked lukket"
        await asyncio.sleep(CFG["latency_sec"])
        book = await asyncio.to_thread(fetch, CLOB, token_id=mk[side])
        t = time.time()
        if start + STEP - t < CFG["entry_min_left"]:
            return "for sent"
        asks = [(float(x["price"]), float(x["size"])) for x in book.get("asks", [])
                if float(x["price"]) <= CFG["max_price"]]
        if not asks:
            return "markedet var med"
        ask = min(asks)[0]
        cost = ask + m.fee_per_share(ask, mk["rate"], mk["exp"])
        if p - cost < CFG["min_edge"]:
            return "markedet var med"
        room = CFG["max_exposure"] * self.acc.bank - self.acc.locked
        budget = min(m.stake(p, cost, self.acc.bank, CFG), room, self.acc.s["cash"])
        shares, paid, fees = m.walk(asks, budget, p, CFG["min_edge"], mk["rate"], mk["exp"])
        if shares < mk["min"]:
            return "under minimum eller risikoloft"
        self.acc.buy(slug=slug, coin=coin, side=side, shares=shares, price=paid / shares, fee=fees,
                     cost=paid + fees, p=p, p_raw=p, t=t, end=start + STEP)
        self.log("KØB", coin, side, f"{shares:.1f} stk à {paid / shares:.3f}, model {p:.3f}")
        return None

    async def hunt(self, coin, start):
        """Kaldes kun under en kaskade. Returnerer grunden, hvis der ikke handles."""
        slug = f"{coin.lower()}-updown-{TF}-{start}"
        lo, hi = CFG["pause_hours"]
        if lo <= datetime.fromtimestamp(time.time(), DK).hour < hi:
            return "aftenpause"  # runde 2: tabte hver aften kl. 18-24
        est = self.estimate(coin, start, time.time())
        if isinstance(est, str):
            return est
        mk = await self.market(slug)
        if not mk["open"] or not mk["twap"]:
            return "marked lukket"
        await asyncio.sleep(CFG["latency_sec"])  # en rigtig ordre når også først frem lidt senere
        side = "up" if est[1] > 0 else "down"
        book = await asyncio.to_thread(fetch, CLOB, token_id=mk[side])
        t = time.time()
        if start + STEP - t < CFG["entry_min_left"]:
            return "for sent"
        # Sandsynligheden er fra FØR ventetiden, bogen er fra EFTER. Det er den ærlige rækkefølge.
        raw = est[0] if side == "up" else 1 - est[0]
        asks = [(float(x["price"]), float(x["size"])) for x in book.get("asks", [])]
        bids = [float(x["price"]) for x in book.get("bids", [])]
        if not asks or not bids:
            return "tom ordrebog"
        ask = min(asks)[0]
        if ask - max(bids) > CFG["max_spread"] + 1e-9:
            return "for stort spread"
        if raw - ask < CFG["min_model_gap"]:
            return "for lille uenighed med markedet"
        if not CFG["min_price"] <= ask <= CFG["max_price"]:
            return "pris for høj eller lav"
        asks = [x for x in asks if x[0] <= CFG["max_price"]]
        # Runde 1: markedets pris ramte bedre end modellen, så de to vejes sammen.
        p = CFG["model_weight"] * raw + (1 - CFG["model_weight"]) * (ask + max(bids)) / 2
        cost = ask + m.fee_per_share(ask, mk["rate"], mk["exp"])
        if p - cost < CFG["min_edge"]:
            return "for lille fordel"
        # Ingen await herfra, så to mønter ikke kan bruge de samme penge.
        room = CFG["max_exposure"] * self.acc.bank - self.acc.locked
        budget = min(m.stake(p, cost, self.acc.bank, CFG), room, self.acc.s["cash"])
        shares, paid, fees = m.walk(asks, budget, p, CFG["min_edge"], mk["rate"], mk["exp"])
        if shares < mk["min"]:
            return "under minimum eller risikoloft"
        self.acc.buy(slug=slug, coin=coin, side=side, shares=shares, price=paid / shares, fee=fees,
                     cost=paid + fees, p=p, p_raw=raw, t=t, end=start + STEP)
        self.log("KØB", coin, side, f"{shares:.1f} stk à {paid / shares:.3f}, model {p:.3f}")
        return None

    async def try_hunt(self, coin, start):
        a = self.a[coin]
        try:
            why = await (self.snipe if MODE == "lag" else self.hunt)(coin, start)
        except Exception as e:
            why = "datafejl"
            self.log("hunt", coin, repr(e)[:200])
        finally:
            a.busy = False
        if why:
            self.acc.skip(why)

    async def ticker(self):
        jobs = set()
        while True:
            t = time.time()
            start = int(t) // STEP * STEP
            left = start + STEP - t
            for coin, a in self.a.items():
                if a.mid and self.feeds.get("OKX") == "forbundet" and t - a.mid_t < 10:
                    a.prices.add(t, a.mid)
                lam, mu = a.hawkes.read(t)
                hot = lam >= m.cascade_threshold(mu, CFG)
                if hot and not a.in_cascade:
                    self.acc.s["cascades"] += 1
                    self.acc.s["cascade_log"] = (self.acc.s.get("cascade_log", []) + [
                        {"t": t, "coin": coin, "lam": lam, "ofi": a.ofi}])[-30:]
                    self.log("KASKADE", coin, f"lambda {lam:.3f} mu {mu:.3f} OFI {a.ofi:+.2f}")
                a.in_cascade = hot
                if ((hot or MODE == "lag") and not a.busy and CFG["entry_min_left"] < left < CFG["entry_max_left"]
                        and not self.acc.has(f"{coin.lower()}-updown-{TF}-{start}")):
                    a.busy = True
                    job = asyncio.create_task(self.try_hunt(coin, start))
                    jobs.add(job)
                    job.add_done_callback(jobs.discard)
            await asyncio.sleep(1 - time.time() % 1)

    async def settler(self):
        while True:
            for pos in list(self.acc.s["open"]):
                if time.time() < pos["end"] + 45:
                    continue
                try:
                    rows = await asyncio.to_thread(fetch, GAMMA, slug=pos["slug"], closed="true")
                    winner = parse_winner(rows[0]) if rows else None
                    if winner:
                        self.acc.settle(pos, winner)
                        self.log("AFGJORT", pos["slug"], winner, f"{self.acc.s['closed'][-1]['pnl']:+.2f}")
                except Exception as e:
                    self.log("afregning", repr(e)[:200])
            await asyncio.sleep(20)

    # ---------- rapport ----------
    def report(self, running=True):
        # Bruges af dashboardet på branch gh-pages
        t = time.time()
        self.acc.s.update(updated=t, running=running, feeds=dict(self.feeds),
                          mu={c: a.hawkes.mu(t) for c, a in self.a.items()})
        self.acc.save()
        (DATA / "STATUS.md").write_text(status(self.acc.s, self.feeds, running))

    async def check_markets(self):
        """Viser i status, om hver mønt har et marked, botten må handle på."""
        start, out = int(time.time()) // STEP * STEP, {}
        for c in self.a:
            try:
                rows = await asyncio.to_thread(fetch, GAMMA, slug=f"{c.lower()}-updown-{TF}-{start}")
                mk = parse_market(rows[0]) if rows else None
                out[c] = ("findes ikke" if not mk else "anden afgørelse" if not mk["twap"]
                          else "åbent" if mk["open"] else "lukket")
                if time.time() - self.a[c].mid_t > 60 or time.time() - self.a[c].ofi_t > 60:
                    out[c] += ", men ingen pris fra OKX"
            except Exception as e:
                out[c] = f"fejl ({type(e).__name__})"
        self.acc.s["markets"] = out

    async def reporter(self, every, commit):
        await asyncio.sleep(90)
        while True:
            await self.check_markets()
            self.report()
            if commit:
                await asyncio.to_thread(push, self.log)
            await asyncio.sleep(every)

    async def run(self, seconds, commit):
        tasks = [asyncio.create_task(c) for c in
                 self.feed_tasks() + [self.ticker(), self.settler(), self.reporter(300, commit)]]
        done, _ = await asyncio.wait(tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        for x in tasks:
            x.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.report(running=False)
        if commit:
            push(self.log)
        for x in done:
            x.result()  # en løkke må aldrig stoppe selv, så vis fejlen


def status(s, feeds, running=True):
    closed = s["closed"]
    pnl = sum(x["pnl"] for x in closed)
    wins = sum(x["pnl"] > 0 for x in closed)
    bank = s["cash"] + sum(x["cost"] for x in s["open"])

    def when(t):
        return datetime.fromtimestamp(t, DK).strftime("%d/%m %H:%M")

    out = [f"# v3 {TITLE} (papirpenge)", "",
           f"Opdateret {when(time.time())}. {'Kører.' if running else 'Session slut.'} Startet {when(s['since'])}.", "",
           "| | |", "|---|---|",
           f"| **Saldo** | **${bank:,.2f}** |",
           f"| Resultat | ${pnl:+,.2f} |",
           f"| Afgjorte handler | {len(closed)} ({wins} vundet) |",
           f"| Åbne handler | {len(s['open'])} |",
           f"| Betalt i gebyr | ${sum(x['fee'] for x in closed + s['open']):,.2f} |",
           f"| Kaskader set | {s['cascades']} |", ""]
    if closed:
        out += [f"Modellen ventede {sum(x['p'] for x in closed) / len(closed):.0%} vundne. "
                f"Det blev {wins / len(closed):.0%}.", ""]
    if len(closed) < 300:
        out += ["Under 300 handler: resultatet kan sagtens være held eller uheld.", ""]
    if closed:
        out += ["## Seneste handler", "", "| Tid | Mønt | Gæt | Pris | Resultat |", "|---|---|---|---|---|"]
        out += [f"| {when(x['t'])} | {x['coin']} | {'op' if x['side'] == 'up' else 'ned'} | "
                f"{x['price'] * 100:.0f}¢ | ${x['pnl']:+.2f} |" for x in reversed(closed[-20:])]
        out.append("")
    out += ["## Datakilder", "", "| Kilde | Status | Likvidationer |", "|---|---|---|"]
    out += [f"| {k} | {v} | {s['liqs'].get(k, 0)} |" for k, v in sorted(feeds.items())]
    if s.get("markets"):
        out += ["", "## Markeder på Polymarket", "", "| Mønt | Marked |", "|---|---|"]
        out += [f"| {k} | {v} |" for k, v in s["markets"].items()]
    if s["skips"]:
        out += ["", "## Hvorfor den lod være", "", "Tjek under kaskader, cirka ét i sekundet.", "",
                "| Grund | Tjek |", "|---|---|"]
        out += [f"| {k} | {v} |" for k, v in Counter(s["skips"]).most_common()]
    return "\n".join(out) + "\n"


def push(log):
    def git(*a):
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=60)
    try:
        git("add", DATA.name)
        git("commit", "-m", f"v3 {MODE}: papir-status " + datetime.now(DK).strftime("%d/%m %H:%M"))
        for _ in range(3):
            git("pull", "--rebase", "origin", "main")
            r = git("push", "origin", "HEAD:main")
            if r.returncode == 0:
                return
        log("push fejlede", r.stderr[-200:])
    except subprocess.TimeoutExpired:
        log("push tog for lang tid")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=3600)
    ap.add_argument("--commit", action="store_true")
    args = ap.parse_args()
    asyncio.run(Bot().run(args.seconds, args.commit))

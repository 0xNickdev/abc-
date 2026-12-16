"""Бэктест по сырой ленте рынка (tape.py, с 16.12): проигрываем каждую сделку pump.fun по порядку.

Честность (уроки лаборатории 15.12: три «находки» оказались артефактами данных):
  • вход/выход исполняются по резервам кривой/пула на первом событии токена НЕ РАНЬШЕ сигнал + задержка
    (LAT_S): гэпы стопа и убегание цены за задержку — как в жизни;
  • своё влияние на цену — формула x·y=k с комиссией площадки; + фиксированная плата за транзакцию
    (приоритет/Jito) + доп. проскальзывание ADV (другие боты в том же слоте);
  • токены без увиденного создания (ранее начала ленты) не торгуем — у них нет возраста/держателей;
  • итог по дням: стратегия «работает», только если плюс на днях, которые подбор параметров не видел.

python3 lab/tape_bt.py filter  <tape_dir> [--days 2026-12-16,...] [--set f_min_age_s=20 ...]
python3 lab/tape_bt.py winners <tape_dir> --train D1,D2 --test D3       # копия прибыльных кошельков
python3 lab/tape_bt.py search  <tape_dir> --n 120 --out report.json      # перебор: подбор на днях кроме
                                                                          # последнего, проверка на последнем
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import math
import pathlib
import statistics
import sys

SUPPLY = 1_000_000_000            # токенов pump.fun (6 знаков)
DEC = 1e6
FEE_CURVE = 0.0125                # комиссия кривой pump.fun (протокол + создатель), на сторону
FEE_AMM = 0.003                   # PumpSwap
TX_SOL = 0.0015                   # приоритет/Jito на каждую транзакцию
ADV = 0.02                        # доп. проскальзывание против нас на каждую сторону
LAT_S = 1.0                       # от сигнала до исполнения
WIN_S = 60.0

DEFAULT = dict(size=0.1, f_min_age_s=20.0, f_max_age_s=300.0, f_min_mcap=55.0, f_max_mcap=400.0,
               f_min_br=0.7, f_max_sells=12, f_min_buyers=8, f_max_sniper=5.0, f_max_top1=12.0, f_no_dev_sell=1,
               sl=0.30, tp_frac=0.2, tp1=2.0, tp2=3.0, tp3=5.0, tp4=10.0, trail=0.40, max_hold_s=6 * 3600,
               check_s=2.0)


def files_for(root: pathlib.Path, days: list[str] | None):
    ds = sorted(d for d in root.iterdir() if d.is_dir() and (not days or d.name in days))
    for d in ds:
        for f in sorted(d.glob("*.tsv.gz")):
            yield d.name, f


def events(root, days=None):
    """(день, поля) по порядку файлов; файл часа уже в порядке приёма."""
    for day, f in files_for(pathlib.Path(root), days):
        try:
            with gzip.open(f, "rt") as fh:
                for line in fh:
                    yield day, line.rstrip("\n").split("\t")
        except (EOFError, OSError):              # недописанный последний кусок текущего часа
            continue


class Mint:
    __slots__ = ("mint", "t_create", "slot0", "dev", "vsol", "vtok", "amm", "psol", "ptok", "win", "bal",
                 "snipers", "dev_sold", "last_ts", "last_chk", "ath", "n")

    def __init__(self, mint, ts, slot, dev):
        self.mint, self.t_create, self.slot0, self.dev = mint, ts, slot, dev
        self.vsol = self.vtok = 0
        self.amm = False
        self.psol = self.ptok = 0
        self.win = collections.deque()           # (ts, user, b, sol)
        self.bal: dict[str, int] = {}
        self.snipers: set[str] = set()
        self.dev_sold = False
        self.last_ts = ts
        self.last_chk = 0.0
        self.ath = 0.0
        self.n = 0

    def price(self) -> float:
        if self.amm:
            return (self.psol / 1e9) / (self.ptok / DEC) if self.ptok else 0.0
        return (self.vsol / 1e9) / (self.vtok / DEC) if self.vtok else 0.0

    def buy_tokens(self, sol: float) -> float:
        """Сколько токенов получим за sol (после комиссии и ADV)."""
        if self.amm:
            x, y, fee = self.psol / 1e9, self.ptok / DEC, FEE_AMM
        else:
            x, y, fee = self.vsol / 1e9, self.vtok / DEC, FEE_CURVE
        if x <= 0 or y <= 0:
            return 0.0
        dx = sol * (1 - fee)
        return (y - x * y / (x + dx)) * (1 - ADV)

    def sell_sol(self, tok: float) -> float:
        if self.amm:
            x, y, fee = self.psol / 1e9, self.ptok / DEC, FEE_AMM
        else:
            x, y, fee = self.vsol / 1e9, self.vtok / DEC, FEE_CURVE
        if x <= 0 or y <= 0 or tok <= 0:
            return 0.0
        return (x - x * y / (y + tok)) * (1 - fee) * (1 - ADV)

    def feats(self, ts) -> dict:
        while self.win and ts - self.win[0][0] > WIN_S:
            self.win.popleft()
        b = sum(1 for w in self.win if w[2])
        s = len(self.win) - b
        buyers = len({w[1] for w in self.win if w[2]})
        px = self.price()
        return dict(age=ts - self.t_create, mcap=px * SUPPLY, b=b, s=s, br=b / (b + s) if b + s else 0.0,
                    buyers=buyers, dev_sold=self.dev_sold, amm=self.amm, dd=1 - px / self.ath if self.ath else 0.0)

    def holders(self):
        """top1 и доля снайперов (% от всего предложения) — дорого, считаем только для кандидатов."""
        top1 = max((v for u, v in self.bal.items() if u != self.dev), default=0) / DEC / SUPPLY * 100
        sn = sum(max(0, self.bal.get(u, 0)) for u in self.snipers) / DEC / SUPPLY * 100
        return top1, sn


def filter_block(c, f, m) -> str | None:
    if f["amm"]:
        return "amm"
    if not c["f_min_age_s"] <= f["age"] <= c["f_max_age_s"]:
        return "age"
    if not c["f_min_mcap"] <= f["mcap"] <= c["f_max_mcap"]:
        return "mcap"
    if c["f_no_dev_sell"] and f["dev_sold"]:
        return "dev sold"
    if f["br"] < c["f_min_br"]:
        return "br"
    if f["s"] > c["f_max_sells"]:
        return "sells"
    if f["buyers"] < c["f_min_buyers"]:
        return "buyers"
    top1, sn = m.holders()
    if c["f_max_sniper"] and sn > c["f_max_sniper"]:
        return "snipers"
    if c["f_max_top1"] and top1 > c["f_max_top1"]:
        return "top1"
    return None


class Sim:
    """Движок: состояние токенов + наши бумажные позиции. signal(mint, ts, why) — заявка на вход."""

    def __init__(self, c: dict, on_trade=None):
        self.c = c
        self.m: dict[str, Mint] = {}
        self.pend: list = []                     # (fill_at, mint, kind, info)
        self.pos: dict[str, dict] = {}
        self.done: list[dict] = []
        self.entered: set[str] = set()
        self.on_trade = on_trade                 # стратегия: (sim, mint, ts, user, b, sol, day) → None
        self.day = ""
        self.stats = collections.Counter()
        self._gc_ts = 0.0

    # ── заявки ──
    def signal(self, mint, ts, info=None, size=None):
        if mint in self.entered or mint in self.pos:
            return
        self.entered.add(mint)
        self.pend.append((ts + LAT_S, mint, info or {}, size or self.c["size"]))

    def exit_req(self, mint, ts, frac, why):
        p = self.pos.get(mint)
        if p and not p.get("exiting"):
            p["exits"].append((ts + LAT_S, frac, why))

    # ── события ──
    def feed(self, day, r):
        k = r[0]
        if k == "C":
            ts, slot, mint, dev = float(r[1]), int(r[2]), r[3], r[4]
            if mint not in self.m:
                self.m[mint] = Mint(mint, ts, slot, dev)
            return
        if k == "G":
            return
        ts = float(r[1])
        mint = r[3]
        m = self.m.get(mint)
        if m is None:
            return                               # не видели создание — не торгуем
        self.day = day
        user, b, sol, tok = r[4], r[5] == "1", int(r[6]), int(r[7])
        if k == "T":
            m.vsol, m.vtok = int(r[8]), int(r[9])
            if int(r[2]) - m.slot0 <= 2 and b:
                m.snipers.add(user)
        else:
            m.amm = True
            m.psol, m.ptok = int(r[8]), int(r[9])
        m.bal[user] = m.bal.get(user, 0) + (tok if b else -tok)
        if user == m.dev and not b:
            m.dev_sold = True
        m.win.append((ts, user, b, sol / 1e9))
        m.n += 1
        m.last_ts = ts
        px = m.price()
        if px > m.ath:
            m.ath = px
        self._fills(m, ts)
        self._exits(m, ts, px)
        if self.on_trade:
            self.on_trade(self, m, ts, user, b, sol, day)
        if ts - self._gc_ts > 600:
            self._gc(ts)

    def _fills(self, m, ts):
        if not self.pend:
            return
        keep = []
        for q in self.pend:
            fill_at, mint, info, size = q
            if mint == m.mint and ts >= fill_at:
                tok = m.buy_tokens(size)
                if tok <= 0:
                    continue
                self.pos[mint] = dict(mint=mint, day=self.day, ts=ts, size=size, cost=size + TX_SOL, tok0=tok,
                                      tok=tok, px0=m.price(), peak=m.price(), proceeds=0.0, tp_i=0, exits=[],
                                      info=info)
                self.stats["entries"] += 1
            else:
                keep.append(q)
        self.pend = keep

    def _sell(self, m, p, frac, ts, why):
        t = p["tok"] * frac
        p["tok"] -= t
        p["proceeds"] += m.sell_sol(t) - TX_SOL
        if p["tok"] <= p["tok0"] * 1e-6:
            self._finish(p, ts, why)

    def _finish(self, p, ts, why):
        self.pos.pop(p["mint"], None)
        pnl = p["proceeds"] - p["cost"]
        self.done.append(dict(mint=p["mint"], day=p["day"], ts=p["ts"], hold_s=round(ts - p["ts"], 1), why=why,
                              pnl=round(pnl, 5), pct=round(100 * pnl / p["cost"], 2),
                              peak_x=round(p["peak"] / p["px0"], 2) if p["px0"] else 0, **p["info"]))

    def _exits(self, m, ts, px):
        p = self.pos.get(m.mint)
        if p is None:
            return
        c = self.c
        # отложенные (с задержкой) заявки на продажу исполняем по текущим резервам
        while p["exits"] and ts >= p["exits"][0][0]:
            _, frac, why = p["exits"].pop(0)
            self._sell(m, p, min(1.0, frac), ts, why)
            if m.mint not in self.pos:
                return
        if px <= 0 or p.get("exiting"):
            return
        if px > p["peak"]:
            p["peak"] = px
        x = px / p["px0"]
        if ts - p["ts"] >= c["max_hold_s"]:
            return self._plan(p, ts, 1.0, "timeout")
        if x <= 1 - c["sl"]:
            return self._plan(p, ts, 1.0, "sl")
        steps = [s for s in (c["tp1"], c["tp2"], c["tp3"], c["tp4"]) if s and s > 1]
        if p["tp_i"] < len(steps) and x >= steps[p["tp_i"]]:
            p["tp_i"] += 1
            frac = min(1.0, c["tp_frac"] * p["tok0"] / p["tok"]) if p["tok"] > 0 else 1.0
            if frac > 0:
                p["exits"].append((ts + LAT_S, frac, f"tp{p['tp_i']}"))
        elif p["tp_i"] and c["trail"] and px <= p["peak"] * (1 - c["trail"]):
            self._plan(p, ts, 1.0, "trail")

    def _plan(self, p, ts, frac, why):
        p["exits"].append((ts + LAT_S, frac, why))
        if frac >= 1:
            p["exiting"] = True

    def _gc(self, ts):
        self._gc_ts = ts
        dead = [k for k, m in self.m.items() if ts - m.last_ts > 3600 and k not in self.pos]
        for k in dead:
            del self.m[k]
        self.entered = {k for k in self.entered if k in self.m}

    def close_all(self, ts):
        for p in list(self.pos.values()):
            m = self.m.get(p["mint"])
            if m:
                self._sell(m, p, 1.0, ts, "end")
            else:
                self._finish(p, ts, "end")


# ── стратегия 1: снайп по фильтрам (принципы blizz1/blizz3) ──
def run_filter(root, days, c):
    def on_trade(sim, m, ts, user, b, sol, day):
        if m.mint in sim.entered or ts - m.last_chk < c["check_s"]:
            return
        if not c["f_min_age_s"] <= ts - m.t_create <= c["f_max_age_s"]:
            return
        m.last_chk = ts
        f = m.feats(ts)
        why = filter_block(c, f, m)
        sim.stats["chk"] += 1
        if why:
            sim.stats["no " + why] += 1
            return
        top1, sn = m.holders()
        sim.signal(m.mint, ts, dict(age=round(f["age"]), mcap=round(f["mcap"]), br=round(f["br"], 2),
                                    buyers=f["buyers"], top1=round(top1, 1)))

    sim = Sim(c, on_trade)
    last = 0.0
    for day, r in events(root, days):
        sim.feed(day, r)
        last = float(r[1]) if len(r) > 1 else last
    sim.close_all(last)
    return sim


# ── стратегия 2: учиться у победителей — PnL каждого кошелька по ленте, копия с задержкой ──
def wallet_pnl(root, days):
    """Реализованный PnL кошельков по дням: SOL продаж − SOL покупок по закрытым (баланс ≈0) позициям."""
    pos: dict[tuple, list] = {}                 # (user, mint) → [sol_in, sol_out, tok, t_first]
    out: dict[str, dict] = collections.defaultdict(lambda: dict(pnl=0.0, n=0, wins=0, holds=[]))
    for day, r in events(root, days):
        if r[0] not in ("T", "A"):
            continue
        ts, mint, user, b, sol, tok = float(r[1]), r[3], r[4], r[5] == "1", int(r[6]) / 1e9, int(r[7])
        k = (user, mint)
        p = pos.get(k)
        if p is None:
            if not b:
                continue
            p = pos[k] = [0.0, 0.0, 0, ts]
        if b:
            p[0] += sol
            p[2] += tok
        else:
            p[1] += sol
            p[2] -= tok
            if p[2] <= max(1, 0.01 * tok):
                w = out[user]
                w["pnl"] += p[1] - p[0]
                w["n"] += 1
                w["wins"] += p[1] > p[0]
                w["holds"].append(ts - p[3])
                del pos[k]
    return out


def run_copy(root, days, leaders: set, c, mirror=True):
    def on_trade(sim, m, ts, user, b, sol, day):
        if user not in leaders:
            return
        if b and sol >= 0.05e9:
            sim.signal(m.mint, ts, dict(leader=user[:6]))
        elif not b and mirror and m.mint in sim.pos:
            sim.exit_req(m.mint, ts, 1.0, "mirror")

    sim = Sim(dict(c, tp1=c.get("tp1", 0), trail=c.get("trail", 0)), on_trade)
    last = 0.0
    for day, r in events(root, days):
        sim.feed(day, r)
        last = float(r[1]) if len(r) > 1 else last
    sim.close_all(last)
    return sim


SPACE = dict(f_min_age_s=(5, 20, 60, 120), f_max_age_s=(120, 300, 900, 1800), f_min_mcap=(25, 35, 55, 80),
             f_max_mcap=(150, 250, 400), f_min_br=(0.5, 0.6, 0.7, 0.8), f_max_sells=(5, 12, 30),
             f_min_buyers=(3, 8, 15, 25), f_max_sniper=(0, 5, 15), f_max_top1=(0, 8, 12, 20), f_no_dev_sell=(0, 1),
             sl=(0.2, 0.3, 0.4, 0.6), tp1=(1.5, 2.0, 3.0), tp_frac=(0.2, 0.34, 0.5, 1.0), trail=(0.2, 0.3, 0.4, 0.6),
             max_hold_s=(600, 1800, 6 * 3600))


def search(root, n: int, seed: int = 7) -> dict:
    """Случайный перебор фильтров снайпа и выхода. Подбор — на всех днях ленты, кроме последнего; лучшие 5
    (≥30 сделок на подборе) проигрываются на последнем дне. Найдено — только если плюс и там."""
    import random
    rnd = random.Random(seed)
    days = sorted(d.name for d in pathlib.Path(root).iterdir() if d.is_dir())
    if len(days) < 2:
        return dict(error="нужно ≥2 дней ленты", days=days)
    train, test = days[:-1], days[-1:]
    rows = []
    for i in range(n):
        c = dict(DEFAULT, **{k: rnd.choice(v) for k, v in SPACE.items()})
        if c["f_min_age_s"] >= c["f_max_age_s"] or c["f_min_mcap"] >= c["f_max_mcap"]:
            continue
        sm = summary(run_filter(root, train, c).done)
        if sm.get("n", 0) >= 30:
            rows.append(dict(cfg={k: c[k] for k in SPACE}, train=sm))
    rows.sort(key=lambda r: -r["train"]["avg_pct"])
    for r in rows[:5]:
        r["test"] = summary(run_filter(root, test, dict(DEFAULT, **r["cfg"])).done)
    base = summary(run_filter(root, train, dict(DEFAULT, f_min_br=0, f_max_sells=10**6, f_min_buyers=0,
                                                f_max_sniper=0, f_max_top1=0, f_no_dev_sell=0)).done)
    found = [r for r in rows[:5] if r.get("test", {}).get("n", 0) >= 10 and r["test"]["avg_pct"] > 0
             and r["train"]["avg_pct"] > 0]
    return dict(train_days=train, test_days=test, tried=n, kept=len(rows), baseline_all_in_window=base,
                found=found, top=rows[:10])


def summary(done: list[dict]) -> dict:
    if not done:
        return dict(n=0)
    by = collections.defaultdict(list)
    for t in done:
        by[t["day"]].append(t)
    days = {d: dict(n=len(v), pnl=round(sum(t["pnl"] for t in v), 3), avg_pct=round(statistics.mean(t["pct"] for t in v), 1),
                    win=round(sum(t["pnl"] > 0 for t in v) / len(v), 2)) for d, v in sorted(by.items())}
    return dict(n=len(done), pnl=round(sum(t["pnl"] for t in done), 3),
                avg_pct=round(statistics.mean(t["pct"] for t in done), 2),
                median_pct=round(statistics.median(t["pct"] for t in done), 2),
                win=round(sum(t["pnl"] > 0 for t in done) / len(done), 3),
                why=dict(collections.Counter(t["why"] for t in done)), days=days)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("filter", "winners", "search"))
    ap.add_argument("root")
    ap.add_argument("--days", default="")
    ap.add_argument("--train", default="")
    ap.add_argument("--test", default="")
    ap.add_argument("--set", nargs="*", default=[])
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--n", type=int, default=120)
    ap.add_argument("--out", default="")
    a = ap.parse_args(argv)
    c = dict(DEFAULT)
    for kv in a.set:
        k, v = kv.split("=", 1)
        c[k] = float(v)
    if a.mode == "search":
        res = search(a.root, a.n)
        txt = json.dumps(res, ensure_ascii=False, indent=1)
        if a.out:
            pathlib.Path(a.out).write_text(txt)
        print(txt[:3000])
        return
    if a.mode == "filter":
        sim = run_filter(a.root, [d for d in a.days.split(",") if d] or None, c)
        print(json.dumps(dict(summary=summary(sim.done), stats=dict(sim.stats.most_common(15))), ensure_ascii=False))
        return
    tr = [d for d in a.train.split(",") if d]
    te = [d for d in a.test.split(",") if d]
    w = wallet_pnl(a.root, tr)
    cand = [(u, v) for u, v in w.items() if 8 <= v["n"] <= 300 and v["wins"] >= 0.5 * v["n"] and v["pnl"] > 1
            and statistics.median(v["holds"]) >= 30]
    cand.sort(key=lambda kv: -kv[1]["pnl"])
    leaders = {u for u, _ in cand[:a.top]}
    wt = wallet_pnl(a.root, te)
    print(json.dumps(dict(
        leaders=len(leaders),
        leaders_train_pnl=round(sum(w[u]["pnl"] for u in leaders), 2),
        leaders_test_pnl=round(sum(wt[u]["pnl"] for u in leaders if u in wt), 2),
        leaders_active_test=sum(1 for u in leaders if u in wt),
        copy_test=summary(run_copy(a.root, te, leaders, dict(c, sl=0.4, tp1=0, trail=0)).done)), ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])

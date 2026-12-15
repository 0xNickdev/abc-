"""Lab «Skynet»: рой генераторов гипотез + строгий судья вне выборки.

Гипотеза = рынок (src) + 1–3 условия на признаки входа + план выхода (тейк, стоп, время).
Генераторы роя: random (случайные), mutate (мутации лучших), ideas (гипотезы из lab/ideas.json —
их пишет исследовательский агент по статьям/GitHub/Reddit). Судья один: прогон на днях train,
отбор на днях valid, итог на днях test, которые отбор не видел. Комиссия+проскальзывание
COST туда-обратно. Значимость считается по дневным средним (сделки одного дня коррелированы).

python3 lab/brain.py build outputs/lab/lab.jsonl.gz      # колонки → outputs/lab/cache.npz
python3 lab/brain.py run --gens 40 --pop 400             # рой → outputs/lab/leaderboard.json + report.md
"""
import argparse
import gzip
import json
import math
import os
import pathlib
import random
import sys
import time

import numpy as np

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE.parent / "outputs" / "lab"
CACHE = OUT / "cache.npz"
COST = 0.058                       # 1% комиссия + 2% проскальзывание на каждую сторону: (0.97/1.03) − 1
UP = (0.1, 0.2, 0.3, 0.5, 1.0, 2.0)
DN = (0.1, 0.15, 0.2, 0.35, 0.5)
AT = (120, 300, 900, 1800, 3600)
SL_GAP = 1.15                      # стоп исполняется хуже уровня (гэп/проскальзывание на падении)
# 15.12: первый прогон «нашёл» +4.5%/сделку в копии — это покупки в первые секунды жизни токена, где 2× за
# 6–15 с, а −10% за 3 с; вход у нас через ~2 с, цена p0 образца нам недоступна. Судья пессимистичен:
# если цена ушла на ±10% быстрее FAST_S, нашу цену входа не знаем — сделка = стоп.
FAST_S = 10
# 15.12: второй прогон «нашёл» +43% в mid — тейк срабатывал на ложных тиках цены (hi до ×10⁹ у кривых пулов).
# Тейк засчитываем, только если цена держалась хотя бы на половине тейка на одной из контрольных точек;
# строки с hi > BAD_HI — битые, в расчёт не идут.
BAD_HI = 50.0
STALE_S = 1800
MIN_FEAT_SHARE = 0.01            # mid ≈ 2.5% строк — его признаки Dex иначе выпадут
INF = np.float32(1e9)


# ── сборка колонок ──
def build(src_path, cache=CACHE):
    rows_x, meta = [], dict(src=[], mint=[], wallet=[], t0=[], hi=[], lo=[], suspect=[], dead_s=[])
    up = {lv: [] for lv in UP}
    dn = {lv: [] for lv in DN}
    at = {s: [] for s in AT}
    keycount = {}
    with gzip.open(src_path, "rt") as fh:
        for line in fh:
            r = json.loads(line)
            for k in ("src", "mint", "wallet", "t0", "hi", "lo", "suspect", "dead_s"):
                meta[k].append(r.get(k) if r.get(k) is not None else (0 if k in ("suspect", "dead_s") else None))
            for lv in UP:
                v = r["up"].get(str(lv))
                up[lv].append(INF if v is None else v)
            for lv in DN:
                v = r["dn"].get(str(-lv))
                dn[lv].append(INF if v is None else v)
            last = np.nan               # нет точки (токен затих) — последняя известная доходность
            for sec in AT:
                v = r["at"].get(str(sec))
                if v is not None:
                    last = v
                at[sec].append(last)
            rows_x.append(r["x"])
            for k in r["x"]:
                keycount[k] = keycount.get(k, 0) + 1
    n = len(rows_x)
    feats = sorted(k for k, c in keycount.items() if c >= MIN_FEAT_SHARE * n)
    X = np.full((n, len(feats)), np.nan, dtype=np.float32)
    idx = {k: i for i, k in enumerate(feats)}
    for i, x in enumerate(rows_x):
        for k, v in x.items():
            j = idx.get(k)
            if j is not None:
                X[i, j] = v
    day = (np.array(meta["t0"], dtype=np.float64) // 86400).astype(np.int32)
    np.savez_compressed(cache, X=X, feats=np.array(feats), src=np.array(meta["src"]), mint=np.array(meta["mint"]),
                        wallet=np.array(meta["wallet"]), day=day,
                        hi=np.array(meta["hi"], dtype=np.float32), lo=np.array(meta["lo"], dtype=np.float32),
                        suspect=np.array(meta["suspect"], dtype=np.int8), dead_s=np.array(meta["dead_s"], dtype=np.float32),
                        **{f"up{lv}": np.array(up[lv], dtype=np.float32) for lv in UP},
                        **{f"dn{lv}": np.array(dn[lv], dtype=np.float32) for lv in DN},
                        **{f"at{s}": np.array(at[s], dtype=np.float32) for s in AT})
    print(f"{n} rows, {len(feats)} features -> {cache}")


# ── данные и симуляция выхода ──
class Data:
    def __init__(self, cache=CACHE):
        z = np.load(cache, allow_pickle=False)
        self.X, self.feats = z["X"], list(z["feats"])
        self.src, self.day, self.mint = z["src"], z["day"], z["mint"]
        self.up = {lv: z[f"up{lv}"] for lv in UP}
        self.dn = {lv: z[f"dn{lv}"] for lv in DN}
        self.at = {s: z[f"at{s}"] for s in AT}
        self.fi = {k: i for i, k in enumerate(self.feats)}
        self._derive()
        # битые: ложный тик (hi > BAD_HI) или сборщик сам пометил (поток и Dex не сходятся, скачок вне физики)
        self.ok = (z["hi"] <= BAD_HI) & (z["suspect"] == 0)
        # цена застыла (нет сделок > STALE_S до конца окна): плюс по застывшей цене не верим — как 0, минус оставляем
        self.stale = z["dead_s"] > STALE_S
        self.atmax = np.nanmax(np.vstack([self.at[s] for s in AT]), axis=0)
        self.atmax = np.where(np.isnan(self.atmax), -1.0, self.atmax)
        self._exit = {}

    def _derive(self):
        """Производные признаки (15.12, юзер): всплеск объёма/покупок/покупателей против среднего за 5 мин,
        приток на покупателя, доля продаж, сколько дев уже продал, объём против ликвидности/капы."""
        def c(k):
            j = self.fi.get(k)
            return self.X[:, j] if j is not None else np.full(len(self.X), np.nan, np.float32)
        with np.errstate(divide="ignore", invalid="ignore"):
            new = {
                "x.spike_vol_1m": c("f.1m.vol") / (c("f.5m.vol") / 5),
                "x.spike_vol_30s": c("f.30s.vol") / (c("f.5m.vol") / 10),
                "x.spike_buys_30s": c("f.30s.b") / (c("f.5m.b") / 10),
                "x.spike_uniq_1m": c("f.1m.uniq") / (c("f.5m.uniq") / 5),
                "x.net_per_buyer_5m": c("f.5m.net") / c("f.5m.uniq"),
                "x.sell_share_1m": c("f.1m.s") / (c("f.1m.b") + c("f.1m.s")),
                "x.dev_sold_share": c("f.dev_sell_sol") / c("f.dev_buy_sol"),
                "x.vol5m_to_liq": c("f.5m.vol") / c("f.liq_sol"),
                "x.vol5m_to_mcap": c("f.5m.vol") / c("f.mcap_sol"),
            }
        cols = [np.where(np.isfinite(v), v, np.nan).astype(np.float32) for v in new.values()]
        self.X = np.hstack([self.X, np.vstack(cols).T])
        self.feats = list(self.feats) + list(new)
        self.fi = {k: i for i, k in enumerate(self.feats)}

    def exit_ret(self, tp, sl, T):
        """Доходность сделки по плану (тейк tp, стоп sl, выход через T сек) за вычетом COST.
        Что раньше: тейк или стоп; в одну секунду — считаем стоп (консервативно)."""
        key = (tp, sl, T)
        if key not in self._exit:
            ttp = self.up[tp] if tp else np.full(len(self.day), INF, np.float32)
            tsl = self.dn[sl]
            r = self.at[T].copy()
            r = np.where(np.isnan(r), 0.0, r)
            r = np.where(self.stale & (r > 0), 0.0, r)
            hit_sl = (tsl <= T) & (tsl <= ttp)
            hit_tp = (ttp <= T) & (ttp < tsl) & (self.atmax >= 0.5 * tp) & ~self.stale
            r = np.where(hit_tp, tp, r)
            r = np.where(hit_sl, -min(0.99, sl * SL_GAP), r)
            fast = np.minimum(self.up[0.1], self.dn[0.1]) < FAST_S
            r = np.where(fast, -min(0.99, sl * SL_GAP), r)
            self._exit[key] = (r - COST).astype(np.float32)
        return self._exit[key]


EXITS = [(tp, sl, T) for tp in (0.2, 0.3, 0.5, 1.0, 2.0) for sl in DN for T in (300, 900, 1800, 3600)]


def mask_of(d: Data, h, rows):
    m = rows.copy()
    for f, op, thr in h["conds"]:
        j = d.fi.get(f)
        if j is None:
            return None
        col = d.X[:, j]
        m &= (col >= thr) if op == ">=" else (col <= thr)
    return m


def score(d: Data, h, rows, min_n):
    m = mask_of(d, h, rows)
    if m is None:
        return None
    n = int(m.sum())
    if n < min_n:
        return dict(n=n, mean=None)
    r = d.exit_ret(*h["exit"])[m]
    days = d.day[m]
    ud = np.unique(days)
    dm = np.array([r[days == x].mean() for x in ud]) if len(ud) > 1 else np.array([r.mean()])
    tstat = float(dm.mean() / (dm.std(ddof=1) / math.sqrt(len(dm)))) if len(dm) > 2 and dm.std(ddof=1) > 0 else 0.0
    return dict(n=n, mean=float(r.mean()), win=float((r > 0).mean()), days=int(len(ud)),
                pos_days=float((dm > 0).mean()), tstat=tstat, mints=int(len(np.unique(d.mint[m]))))


# ── рой генераторов ──
class Swarm:
    def __init__(self, d: Data, seed=0):
        self.d, self.rng = d, random.Random(seed)
        self.q = {}                 # квантили признаков на train (пороги из реальных значений)

    def quantiles(self, rows):
        for k, j in self.d.fi.items():
            col = self.d.X[rows, j]
            col = col[~np.isnan(col)]
            if len(col) > 100 and np.unique(col[:5000]).size > 1:
                self.q[k] = np.unique(np.quantile(col, np.linspace(0.05, 0.95, 19)).astype(np.float32))

    def cond(self):
        f = self.rng.choice(list(self.q))
        return (f, self.rng.choice((">=", "<=")), float(self.rng.choice(self.q[f])))

    def random(self, src):
        return dict(src=src, conds=[self.cond() for _ in range(self.rng.randint(1, 3))],
                    exit=self.rng.choice(EXITS), gen="random")

    def mutate(self, h):
        h = dict(h, conds=list(h["conds"]), gen="mutate")
        op = self.rng.random()
        if op < 0.35 and h["conds"]:                       # сдвиг порога
            i = self.rng.randrange(len(h["conds"]))
            f, o, t = h["conds"][i]
            qs = self.q.get(f)
            if qs is not None:
                k = int(np.searchsorted(qs, t))
                k = max(0, min(len(qs) - 1, k + self.rng.choice((-2, -1, 1, 2))))
                h["conds"][i] = (f, o, float(qs[k]))
        elif op < 0.55 and len(h["conds"]) < 3:            # добавить условие
            h["conds"].append(self.cond())
        elif op < 0.7 and len(h["conds"]) > 1:             # убрать условие
            h["conds"].pop(self.rng.randrange(len(h["conds"])))
        elif op < 0.85:                                    # другой выход
            h["exit"] = self.rng.choice(EXITS)
        else:                                              # заменить условие
            h["conds"][self.rng.randrange(len(h["conds"]))] = self.cond()
        return h


def key_of(h):
    return json.dumps([h["src"], sorted(h["conds"]), h["exit"]])


def load_ideas(path=HERE / "ideas.json"):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return []


def run(gens=40, pop=400, seed=0, min_train=300, min_valid=80, srcs=("mid", "copy", "flow")):
    d = Data()
    days = np.unique(d.day)
    n = len(days)
    tr_days, va_days, te_days = days[: int(n * 0.6)], days[int(n * 0.6): int(n * 0.8)], days[int(n * 0.8):]
    split = {k: np.isin(d.day, v) for k, v in (("train", tr_days), ("valid", va_days), ("test", te_days))}
    sw = Swarm(d, seed)
    sw.quantiles(split["train"])
    by_src = {s: (d.src == s) & d.ok for s in srcs}
    seen, board = set(), []

    def judge(h):
        k = key_of(h)
        if k in seen:
            return None
        seen.add(k)
        rows = by_src[h["src"]]
        tr = score(d, h, rows & split["train"], min_train)
        if not tr or tr["mean"] is None or tr["mean"] <= 0 or tr["tstat"] < 2:
            return None
        va = score(d, h, rows & split["valid"], min_valid)
        rec = dict(h, train=tr, valid=va)
        board.append(rec)
        return rec

    # базовые линии: «входить во всё» с каждым выходом — эталон, который гипотеза обязана бить
    base = {}
    for s in srcs:
        best = None
        for e in EXITS:
            sc = score(d, dict(src=s, conds=[], exit=e), by_src[s] & split["train"], 1)
            if sc and sc["mean"] is not None and (best is None or sc["mean"] > best[1]["mean"]):
                best = (e, sc)
        base[s] = dict(exit=best[0], train=best[1])
    for idea in load_ideas():
        e = tuple(idea.get("exit") or ())
        if idea.get("src") in srcs and e in EXITS:       # выход не из сетки — разметки под него нет
            judge(dict(idea, exit=e, conds=[tuple(c) for c in idea.get("conds") or []], gen="idea"))
    t0 = time.time()
    for g in range(gens):
        top = sorted([b for b in board if b["valid"] and b["valid"]["mean"] is not None],
                     key=lambda b: -b["valid"]["mean"])[:30]
        for _ in range(pop):
            if top and sw.rng.random() < 0.6:
                judge(sw.mutate(sw.rng.choice(top)))
            else:
                judge(sw.random(sw.rng.choice(srcs)))
        good = sum(1 for b in board if b["valid"] and (b["valid"]["mean"] or 0) > 0)
        print(f"gen {g + 1}/{gens}: tried {len(seen)}, passed train {len(board)}, positive valid {good}, "
              f"{time.time() - t0:.0f}s", file=sys.stderr)
    # отбор по valid, итог по test (test в отборе не участвовал)
    cand = [b for b in board if b["valid"] and (b["valid"]["mean"] or -1) > 0 and b["valid"]["n"] >= min_valid]
    cand.sort(key=lambda b: -(b["valid"]["mean"] * min(1.0, b["valid"]["pos_days"] + 0.2)))
    final = []
    for b in cand[:25]:
        b["test"] = score(d, b, by_src[b["src"]] & split["test"], 1)
        final.append(b)
    res = dict(ts=time.time(), cost=COST, tried=len(seen), passed_train=len(board), positive_valid=len(cand),
               days=dict(train=[int(tr_days[0]), int(tr_days[-1])], valid=[int(va_days[0]), int(va_days[-1])],
                         test=[int(te_days[0]), int(te_days[-1])]),
               baseline=base, top=final)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "leaderboard.json").write_text(json.dumps(res, indent=1, default=float))
    (OUT / "report.md").write_text(report(res))
    print(report(res))


def _day(x):
    return time.strftime("%d.%m", time.gmtime(int(x) * 86400))


def report(res):
    L = [f"# Skynet lab — {time.strftime('%d.%m %H:%M UTC', time.gmtime(res['ts']))}",
         f"Перебрано гипотез: {res['tried']}, прошли train (t≥2): {res['passed_train']}, в плюсе на valid: {res['positive_valid']}. "
         f"Издержки {res['cost']:.1%} на сделку.",
         f"Дни: train {_day(res['days']['train'][0])}–{_day(res['days']['train'][1])}, valid {_day(res['days']['valid'][0])}–"
         f"{_day(res['days']['valid'][1])}, test {_day(res['days']['test'][0])}–{_day(res['days']['test'][1])}.", ""]
    for s, b in res["baseline"].items():
        L.append(f"Эталон {s}: входить во всё, лучший выход {b['exit']} → {b['train']['mean']:+.1%}/сделку на train ({b['train']['n']} сделок)")
    L += ["", "| # | рынок | условия | выход tp/sl/T | train | valid | test (не видел) |", "|---|---|---|---|---|---|---|"]
    for i, b in enumerate(res["top"], 1):
        c = " и ".join(f"{f} {o} {t:g}" for f, o, t in b["conds"])
        fmt = lambda s: (f"{s['mean']:+.1%} n{s['n']} дн+{s['pos_days']:.0%}" if s and s.get("mean") is not None else "—")
        L.append(f"| {i} | {b['src']} | {c} | {b['exit'][0]:g}/{b['exit'][1]:g}/{b['exit'][2]}с | {fmt(b['train'])} | {fmt(b['valid'])} | {fmt(b.get('test'))} |")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("build", "run"))
    ap.add_argument("path", nargs="?")
    ap.add_argument("--gens", type=int, default=40)
    ap.add_argument("--pop", type=int, default=400)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    if a.cmd == "build":
        build(a.path)
    else:
        run(a.gens, a.pop, a.seed)

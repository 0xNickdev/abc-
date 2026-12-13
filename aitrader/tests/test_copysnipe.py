"""Copy & Snipe: бумажный движок на фейковом потоке (без сети)."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import copysnipe as cs  # noqa: E402

LEADER = "Ldr1111111111111111111111111111111111111111"
DEV = "Dev1111111111111111111111111111111111111111"
MINT = "Mnt1111111111111111111111111111111111111pump"
PK = "user1"
K = 1 + cs.FEE + cs.SLIP
X = 1 - cs.FEE - cs.SLIP


class FakeFlow:
    def __init__(self):
        self.px = {}
        self._m = {}
        self._wallets = {}
        self._creators = {}
        self.stats = {"state": "on"}
        self.trade_hook = self.create_hook = None
        self.hook_users, self.hook_devs, self.keep = set(), set(), set()

    def price(self, mint):
        p = self.px.get(mint)
        return (p, 0.0) if p else None


def mk(tmp_path, copy=None, snipe=None):
    f = FakeFlow()
    e = cs.CopySnipe(tmp_path)
    e.attach(f)
    e.set_source(PK, "leader", LEADER, name="whale")
    e.set_source(PK, "dev", DEV, name="devy")
    e.patch_config(PK, {"copy": dict(enabled=True, **(copy or {})), "snipe": dict(enabled=True, **(snipe or {}))})
    return e, f


def buy(e, f, ts, tokens=1000, mint=MINT, user=LEADER):
    f.trade_hook(mint, user, True, tokens, f.px.get(mint, 0), ts)


def sell(e, f, ts, tokens, mint=MINT, user=LEADER):
    f.trade_hook(mint, user, False, tokens, f.px.get(mint, 0), ts)


def test_hooks_registered(tmp_path):
    e, f = mk(tmp_path)
    assert LEADER in f.hook_users and DEV in f.hook_users and f.hook_devs == {DEV}


def test_copy_entry_after_delay_at_modeled_price(tmp_path):
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=101.0)
    assert not e.books[PK].positions              # задержка 2 с ещё не прошла
    f.px[MINT] = 2e-7                              # за нашу задержку цена ушла
    e.step(now=102.1)
    p = e.books[PK].positions[0]
    assert p["raw_entry"] == 2e-7 and abs(p["entry_px"] - 2e-7 * K) < 1e-18
    assert MINT in f.keep


def test_mirror_partial_then_full(tmp_path):
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0, tokens=1000)
    e.step(now=103)
    sell(e, f, 110, 300)                          # 30% у лидера → 30% у нас
    e.step(now=110)
    p = e.books[PK].positions[0]
    assert abs(p["units"] / p["units0"] - 0.7) < 1e-9
    sell(e, f, 120, 700)                          # остаток → всё
    e.step(now=120)
    assert not e.books[PK].positions
    t = e.books[PK].trades[-1]
    assert t["reason"] == "mirror" and abs(t["pnl_pct"] - 100 * (X / K - 1)) < 0.01
    assert MINT not in f.keep


def test_mirror_unknown_balance_sells_all(tmp_path):
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=103)
    e.lbal.clear()                                # баланс лидера неизвестен
    sell(e, f, 110, 10)
    e.step(now=110)
    assert not e.books[PK].positions


def test_stop_loss(tmp_path):
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=103)
    f.px[MINT] = 0.69e-7
    e.step(now=104)
    t = e.books[PK].trades[-1]
    assert t["reason"] == "sl" and t["pnl_sol"] < 0


def test_snipe_tp_half_then_trail(tmp_path):
    e, f = mk(tmp_path)
    f.create_hook(MINT, DEV, "Tok", "TOK", 100.0)
    f.px[MINT] = 1e-7
    e.step(now=101.6)
    p = e.books[PK].positions[0]
    assert p["kind"] == "snipe" and p["symbol"] == "TOK"
    f.px[MINT] = 2.1e-7
    e.step(now=102)
    assert p["tp_done"] and abs(p["units"] / p["units0"] - 0.5) < 1e-9
    f.px[MINT] = 3e-7
    e.step(now=103)
    f.px[MINT] = 2.05e-7                           # −31.7% от пика → трейл 30%
    e.step(now=104)
    t = e.books[PK].trades[-1]
    assert t["reason"] == "trail" and t["pnl_sol"] > 0 and t["peak_pct"] == 200.0


def test_dev_sell_exit(tmp_path):
    e, f = mk(tmp_path)
    f.create_hook(MINT, DEV, "Tok", "TOK", 100.0)
    f.px[MINT] = 1e-7
    e.step(now=102)
    sell(e, f, 105, 5, user=DEV)
    e.step(now=105)
    assert not e.books[PK].positions and e.books[PK].trades[-1]["reason"] == "dev_sell"


def test_buy_once(tmp_path):
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=103)
    sell(e, f, 104, 1000)
    e.step(now=104)
    buy(e, f, 105.0)
    e.step(now=110)
    assert not e.books[PK].positions
    assert any(ev["msg"] == "skip: already bought" for ev in e.books[PK].events)


def test_max_open_logged(tmp_path):
    e, f = mk(tmp_path, copy=dict(max_open=1))
    m2 = "Mnt2222222222222222222222222222222222222pump"
    f.px[MINT] = f.px[m2] = 1e-7
    buy(e, f, 100.0)
    buy(e, f, 100.5, mint=m2)
    e.step(now=103)
    assert len(e.books[PK].positions) == 1
    assert any(ev["msg"] == "skip: max_open" for ev in e.books[PK].events)


def test_no_price_skip(tmp_path):
    e, f = mk(tmp_path)
    buy(e, f, 100.0)
    e.step(now=103)
    assert not e.books[PK].positions
    assert any("no price" in ev["msg"] for ev in e.books[PK].events)


def test_keep_set_shared_mint(tmp_path):
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    f.create_hook(MINT, DEV, "Tok", "TOK", 100.0)
    e.step(now=103)
    assert len(e.books[PK].positions) == 2 and MINT in f.keep
    pid = next(p["id"] for p in e.books[PK].positions if p["kind"] == "copy")
    assert e.manual_close(PK, pid, now=104)
    assert MINT in f.keep                         # снайп-позиция ещё держит минт
    pid = e.books[PK].positions[0]["id"]
    e.manual_close(PK, pid, now=105)
    assert MINT not in f.keep and e.books[PK].trades[-1]["reason"] == "manual"


def test_persistence_round_trip(tmp_path):
    e, f = mk(tmp_path, copy=dict(sl_pct=12))
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=103)
    f.px[MINT] = 0.5e-7
    e.step(now=104)                               # SL 12% → сделка в журнал
    buy(e, f, 105.0, mint="Mnt3333333333333333333333333333333333333pump")
    f.px["Mnt3333333333333333333333333333333333333pump"] = 1e-7
    e.step(now=108)
    e2 = cs.CopySnipe(tmp_path)
    f2 = FakeFlow()
    e2.attach(f2)
    e2.load_all()
    b = e2.books[PK]
    assert b.cfg["copy"]["sl_pct"] == 12 and b.leaders[0]["name"] == "whale"
    assert len(b.positions) == 1 and len(b.trades) == 1
    assert LEADER in f2.hook_users and b.positions[0]["mint"] in f2.keep
    snap = e2.snapshot(PK, now=110)
    assert snap["totals"]["n"] == 1 and snap["stats"][LEADER]["n"] == 1 and snap["paper"] is True


def test_validation(tmp_path):
    e, _ = mk(tmp_path)
    for bad in ({"copy": {"size_sol": 9}}, {"snipe": {"sl_pct": 99}}, {"copy": {"nope": 1}},
                {"copy": {"entry_delay_s": 31}}):
        try:
            e.patch_config(PK, bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    try:
        e.set_source(PK, "leader", "not-an-address")
        raise AssertionError
    except ValueError:
        pass


def test_discovery_filters(tmp_path):
    f = FakeFlow()
    now = 1_000_000.0
    L = 1e9
    f._wallets = {
        "good": [50 * L, 100, 70, 900 * L, now - 3600],
        "mevbot": [500 * L, 9000, 6000, 1e6 * L, now],           # >5000 закрытых — бот
        "fewtrades": [50 * L, 10, 9, 10 * L, now],
        "loser": [50 * L, 100, 40, 10 * L, now],
        "stale": [50 * L, 100, 70, 10 * L, now - 4 * 86400],
        "small": [5 * L, 100, 70, 10 * L, now],
    }
    t = cs.top_traders(f, now=now)
    assert [r["address"] for r in t] == ["good"] and t[0]["pnl_sol"] == 50.0
    r = dict(ts=now - 86400, peak=400, last=390, done=False, dev_out=False)
    rug = dict(ts=now - 86400, peak=100, last=5, done=False, dev_out=True)
    f._creators = {"hitter": [r, r, rug], "two": [r, r], "old": [dict(r, ts=now - 40 * 86400)] * 3}
    d = cs.top_devs(f, now=now)
    assert [x["address"] for x in d] == ["hitter"]
    assert d[0]["hit"] == 2 and d[0]["rugs"] == 1 and d[0]["launches"] == 3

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
    # старая модель издержек и автоотключения по серии сделок — новые проверяются отдельными тестами
    cp = dict(enabled=True, entry_premium_pct=0.0, loss_budget_sol=0.0)
    cp.update(copy or {})
    e.patch_config(PK, {"copy": cp, "snipe": dict(enabled=True, **(snipe or {}))})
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
    hold = lambda: [10, 6000, 0, 1, 5, 3, 1, 0, 0, 4, 0, 0, int(now - 86400)]   # 10 позиций, медиана 1–5 мин
    flip = [10, 200, 8, 2, 0, 0, 0, 0, 0, 0, 0, 0, int(now - 86400)]           # 80% короче 30 с
    f._wallets = {
        "good": [50 * L, 100, 70, 900 * L, now - 3600] + hold(),
        "better": [80 * L, 200, 120, 900 * L, now - 3600] + hold(),
        "mevbot": [500 * L, 9000, 6000, 1e6 * L, now] + hold(),            # >1500 закрытых — бот
        "fewtrades": [50 * L, 10, 9, 10 * L, now] + hold(),
        "loser": [50 * L, 100, 40, 10 * L, now] + hold(),
        "stale": [50 * L, 100, 70, 10 * L, now - 4 * 86400] + hold(),
        "small": [2 * L, 100, 70, 10 * L, now] + hold(),
        "flipper": [50 * L, 100, 70, 900 * L, now] + flip,
        "noprofile": [50 * L, 100, 70, 900 * L, now],
        **{f"farm{i}": [40 * L, 1100, 980, 600 * L, now] + hold() for i in range(3)},   # ферма одинаковых ботов
    }
    t = cs.top_traders(f, now=now)
    assert [r["address"] for r in t] == ["better", "good"] and t[1]["pnl_sol"] == 50.0
    r = dict(ts=now - 86400, peak=400, last=390, done=False, dev_out=False)
    rug = dict(ts=now - 86400, peak=100, last=5, done=False, dev_out=True)
    f._creators = {"hitter": [r, r, rug], "two": [r, r], "old": [dict(r, ts=now - 40 * 86400)] * 3}
    d = cs.top_devs(f, now=now)
    assert [x["address"] for x in d] == ["hitter"]
    assert d[0]["hit"] == 2 and d[0]["rugs"] == 1 and d[0]["launches"] == 3


def _led(pnl, closed, wins, last, hold_n=0, buckets=(0, 0, 0, 0, 0), long_pnl=0, long_wins=0, ladder=0,
         snipe=0, own=0, first=0):
    L = 1e9
    return [pnl * L, closed, wins, 100 * L, last, hold_n, 0, *buckets, long_pnl * L, long_wins, ladder,
            snipe, own, first]


def test_holders_discovery():
    f = FakeFlow()
    now = 1_000_000.0
    f._wallets = {
        "holder": _led(20, 40, 25, now, 30, (2, 3, 10, 10, 5), long_pnl=15, long_wins=15, ladder=20),
        "scalper": _led(30, 40, 30, now, 30, (25, 3, 2, 0, 0), long_pnl=1, long_wins=1, ladder=2),
        "nodata": [20e9, 40, 25, 100e9, now],
        "sniper": _led(20, 40, 25, now, 30, (2, 3, 10, 10, 5), long_pnl=15, long_wins=15, ladder=20, snipe=15),
        "ownrunner": _led(20, 40, 25, now, 30, (2, 3, 10, 10, 5), long_pnl=15, long_wins=15, ladder=20, own=5),
        "spammer": _led(20, 40, 25, now, 40, (2, 3, 15, 15, 5), long_pnl=15, long_wins=15, ladder=20,
                        first=now - 0.5 * 86400),
        "holdloser": _led(5, 40, 20, now, 30, (2, 3, 10, 10, 5), long_pnl=-3, long_wins=8, ladder=20),
    }
    h = cs.top_holders(f, now=now)
    assert [r["address"] for r in h] == ["holder"]
    assert h[0]["median_hold_s"] == 60 and h[0]["ladder_share"] == round(20 / 30, 3)
    assert cs.wallet_profile(f._wallets["scalper"])["median_hold_s"] == 0


def test_fast_leader_skipped(tmp_path):
    e, f = mk(tmp_path)
    f._wallets[LEADER] = _led(20, 40, 25, 0, 30, (25, 3, 2, 0, 0))
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=103)
    assert not e.books[PK].positions
    assert any("median hold" in ev["msg"] for ev in e.books[PK].events)


def test_auto_off_after_losses_keeps_mirror_exit(tmp_path):
    e, f = mk(tmp_path, copy=dict(auto_off_min_trades=3, buy_once_per_token=False))
    for i in range(3):
        m = f"Mnt{i}" + "1" * 37 + "pump"
        f.px[m] = 1e-7
        buy(e, f, 100.0 + 10 * i, mint=m)
        e.step(now=103 + 10 * i)
        f.px[m] = 0.5e-7
        sell(e, f, 105 + 10 * i, 1000, mint=m)
        e.step(now=105 + 10 * i)
    src = e.books[PK].source("copy", LEADER)
    assert src["enabled"] is False and src["auto_off"]["n"] == 3
    assert LEADER not in f.hook_users or f.hook_users == {DEV}
    # включили руками — счёт с нуля
    e.set_source(PK, "leader", LEADER, enabled=True)
    assert e.books[PK].source("copy", LEADER)["enabled"] is True and "auto_off" not in e.books[PK].source("copy", LEADER)


class _MF:
    odd_curve = True


def test_copy_skips_mayhem_and_premium_and_records_feats(tmp_path):
    e, f = mk(tmp_path, copy=dict(max_premium_pct=20))
    f.px[MINT] = 1e-7
    f._m[MINT] = _MF()
    buy(e, f, 100.0)
    e.step(now=103)
    assert not e.books[PK].positions and any("mayhem" in ev["msg"] for ev in e.books[PK].events)
    f._m.clear()
    m2 = "Mnt2" + "1" * 36 + "pump"
    f.px[m2] = 1e-7
    buy(e, f, 200.0, mint=m2)
    f.px[m2] = 1.3e-7                              # за задержку цена ушла на +30% от покупки лидера
    e.step(now=203)
    assert not e.books[PK].positions and any("above leader" in ev["msg"] for ev in e.books[PK].events)
    m3 = "Mnt3" + "1" * 36 + "pump"
    f.px[m3] = 1e-7
    buy(e, f, 300.0, mint=m3)
    e.step(now=303)
    p = e.books[PK].positions[0]
    assert p["feats"]["premium_pct"] == 0.0 and p["feats"]["odd_curve"] is False
    sell(e, f, 310, 1000, mint=m3)
    e.step(now=310)
    assert e.books[PK].trades[-1]["feats"]["premium_pct"] == 0.0


def test_copy_tp_takes_body_then_trails(tmp_path):
    """14.12: на +100% продаём ровно вложенное (тело), остаток — трейлинг 30% от пика."""
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=103)
    p = e.books[PK].positions[0]
    f.px[MINT] = 1.6e-7                            # +60% — трейл до тейка не действует, держим
    e.step(now=104)
    f.px[MINT] = 1.1e-7                            # −31% от пика, но тейка ещё не было
    e.step(now=105)
    assert e.books[PK].positions
    f.px[MINT] = 2.05e-7                           # +105% → тело
    e.step(now=106)
    assert p["tp_done"] and abs(p["proceeds"] - p["size_sol"]) < 1e-9
    assert 0.4 < p["units"] / p["units0"] < 0.6
    f.px[MINT] = 4e-7
    e.step(now=107)
    f.px[MINT] = 2.7e-7                            # −32.5% от пика 4e-7
    e.step(now=108)
    t = e.books[PK].trades[-1]
    assert t["reason"] == "trail" and t["pnl_sol"] > 0 and t["peak_pct"] == 300.0


def test_copy_mirror_closes_rest_after_body(tmp_path):
    e, f = mk(tmp_path)
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=103)
    f.px[MINT] = 2.2e-7
    e.step(now=104)
    sell(e, f, 110, 1000)                          # лидер вышел — забираем остаток
    e.step(now=110)
    t = e.books[PK].trades[-1]
    assert t["reason"] == "mirror" and t["pnl_sol"] > 0


def test_old_book_gets_tp_body_once(tmp_path):
    import json
    d = tmp_path / PK
    d.mkdir()
    (d / "copysnipe.json").write_text(json.dumps(dict(cfg=dict(copy=dict(tp_pct=0.0, trail_pct=0.0, sl_pct=25.0)))))
    e = cs.CopySnipe(tmp_path)
    e.load_all()
    c = e.books[PK].cfg["copy"]
    assert c["tp_pct"] == 100.0 and c["trail_pct"] == 30.0 and c["tp_body"] and c["sl_pct"] == 25.0
    e.books[PK].save()
    e.patch_config(PK, {"copy": dict(tp_pct=0)})   # юзер выключил тейк — после рестарта не возвращаем
    e2 = cs.CopySnipe(tmp_path)
    e2.load_all()
    assert e2.books[PK].cfg["copy"]["tp_pct"] == 0


def test_operator_apply_file(tmp_path):
    import json
    e, f = mk(tmp_path)
    other = "Xth1111111111111111111111111111111111111111"
    e.set_source(PK, "leader", other, name="old")
    new = "New1111111111111111111111111111111111111111"
    (tmp_path / PK / "copysnipe_apply.json").write_text(json.dumps(
        {"copy": {"entry_delay_s": 1.0}, "only_leaders": True, "leaders": [{"address": new, "name": "HOLD 1"}]}))
    e2 = cs.CopySnipe(tmp_path)
    e2.load_all()
    b = e2.books[PK]
    assert b.cfg["copy"]["entry_delay_s"] == 1.0
    assert b.source("copy", new)["enabled"] and not b.source("copy", other)["enabled"]
    assert not b.source("copy", LEADER)["enabled"]
    assert not (tmp_path / PK / "copysnipe_apply.json").exists()


def test_operator_apply_reset_trades(tmp_path):
    import json
    e, f = mk(tmp_path)
    (tmp_path / PK / "copysnipe_trades.jsonl").write_text('{"pnl_sol": -1}\n')
    (tmp_path / PK / "copysnipe_apply.json").write_text(json.dumps({"reset_trades": True}))
    e2 = cs.CopySnipe(tmp_path)
    e2.load_all()
    assert e2.books[PK].trades == [] or len(e2.books[PK].trades) == 0
    assert not (tmp_path / PK / "copysnipe_trades.jsonl").exists()
    assert list((tmp_path / PK).glob("copysnipe_trades.jsonl.bak-*"))


L2 = "Ldr2222222222222222222222222222222222222222"


def test_repeat_entries_merge_into_one_position(tmp_path):
    e, f = mk(tmp_path, copy=dict(entry_delay_s=1.0))
    e.set_source(PK, "leader", L2, name="two")
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=101.5)
    f.px[MINT] = 3e-7
    buy(e, f, 110.0, user=L2)                     # другой лидер — тот же токен
    e.step(now=111.5)
    buy(e, f, 120.0)                              # тот же лидер докупает
    e.step(now=121.5)
    b = e.books[PK]
    assert len(b.positions) == 1
    p = b.positions[0]
    assert p["adds"] == 2 and abs(p["size_sol"] - 0.6) < 1e-9
    u1, u2 = 0.2 / (1e-7 * K), 0.2 / (3e-7 * K)
    assert abs(p["raw_entry"] - (1e-7 * u1 + 3e-7 * 2 * u2) / (u1 + 2 * u2)) < 1e-15
    assert abs(p["legs"][LEADER] - 0.4) < 1e-9 and abs(p["legs"][L2] - 0.2) < 1e-9
    snap = e.snapshot(PK)
    assert snap["open"][0]["source_name"] == "whale +1"
    assert L2 in f.hook_users


def test_merged_mirror_sells_only_leader_share(tmp_path):
    e, f = mk(tmp_path, copy=dict(entry_delay_s=1.0, tp_pct=0, trail_pct=0))
    e.set_source(PK, "leader", L2, name="two")
    f.px[MINT] = 1e-7
    buy(e, f, 100.0, tokens=1000)
    buy(e, f, 100.5, tokens=1000, user=L2)
    e.step(now=102.0)
    p = e.books[PK].positions[0]
    assert p["adds"] == 1
    sell(e, f, 110.0, 1000, user=L2)              # второй лидер вышел целиком → продаём его половину
    e.step(now=110.0)
    p = e.books[PK].positions[0]
    assert abs(p["units"] / p["units0"] - 0.5) < 1e-9 and L2 not in p["legs"]
    sell(e, f, 120.0, 1000)                       # первый вышел → закрыто
    e.step(now=120.0)
    assert not e.books[PK].positions


def test_max_adds_limits_repeat_entries(tmp_path):
    e, f = mk(tmp_path, copy=dict(entry_delay_s=1.0, max_adds=1))
    e.set_source(PK, "leader", L2, name="two")
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=101.5)
    buy(e, f, 102.0, user=L2)
    e.step(now=103.5)
    buy(e, f, 104.0)
    e.step(now=105.5)
    p = e.books[PK].positions[0]
    assert p["adds"] == 1
    assert any("max adds" in ev["msg"] for ev in e.books[PK].events)


GOOD = {"age_s": 90, "mcap_sol": 120, "dev_sells": 0, "sniper_supply_pct": 2, "launch_bundle_pct": 1,
        "top1_supply_pct": 6, "1m": {"b": 30, "s": 6, "br": 0.8, "uniq": 20}}


def test_filter_block_rules():
    c = cs.DEFAULTS["snipe"]
    assert cs.CopySnipe._filter_block(c, GOOD) is None
    for k, v, why in (("age_s", 5, "age"), ("mcap_sol", 900, "mcap"), ("dev_sells", 1, "dev sold"),
                      ("sniper_supply_pct", 9, "snipers/bundle"), ("top1_supply_pct", 20, "top1")):
        assert cs.CopySnipe._filter_block(c, dict(GOOD, **{k: v})) == why
    assert cs.CopySnipe._filter_block(c, dict(GOOD, **{"1m": dict(GOOD["1m"], br=0.5)})) == "buy ratio"
    assert cs.CopySnipe._filter_block(c, dict(GOOD, **{"1m": dict(GOOD["1m"], s=40)})) == "sells 1m"


def test_filter_snipe_enters_and_ladders_out(tmp_path):
    e, f = mk(tmp_path, snipe=dict(filter_on=True, entry_delay_s=1.0))
    f.curve_candidates = lambda *a, **k: [(MINT, 120.0, 20.0)]
    f.entry_snapshot = lambda m: dict(GOOD)
    f.px[MINT] = 1e-7
    e.step(now=100.0)
    e.step(now=101.5)
    b = e.books[PK]
    p = b.positions[0]
    assert p["mode"] == "filter" and p["kind"] == "snipe" and abs(p["size_sol"] - 0.1) < 1e-9
    e.step(now=110.0)                              # повторно тот же токен не берём
    assert len(b.positions) == 1 and not e.pending
    f.px[MINT] = 2.05e-7
    e.step(now=120.0)
    assert abs(p["units"] / p["units0"] - 0.8) < 1e-9 and p["tp_i"] == 1
    f.px[MINT] = 3.1e-7
    e.step(now=130.0)
    assert abs(p["units"] / p["units0"] - 0.6) < 1e-9
    f.px[MINT] = 1.8e-7                            # откат > 40% от пика 3.1 → трейл
    e.step(now=140.0)
    assert not b.positions and b.trades[-1]["reason"] == "trail" and b.trades[-1]["mode"] == "filter"


def test_add_after_take_profit_does_not_resell(tmp_path):
    e, f = mk(tmp_path, copy=dict(entry_delay_s=1.0))
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    e.step(now=101.5)
    f.px[MINT] = 2.5e-7
    e.step(now=102.0)                             # +150% → тело вынуто
    p = e.books[PK].positions[0]
    assert p["tp_done"]
    left = p["units"]
    buy(e, f, 110.0)
    e.step(now=111.5)                             # докупка по 2.5e-7
    assert p["adds"] == 1 and p["tp_done"]
    assert abs(p["units"] - (left + 0.2 / (2.5e-7 * K))) < 1e-6
    assert not any("tp_body" in ev["msg"] for ev in list(e.books[PK].events)[-2:])


def test_copy_entry_premium_floor(tmp_path):
    """16.12: вход копии не дешевле лидер × (1 + entry_premium_pct); замеренный рост за задержку засчитывается."""
    e, f = mk(tmp_path, copy=dict(entry_premium_pct=15.0))
    f.px[MINT] = 1e-7
    buy(e, f, 100.0)
    f.px[MINT] = 1.05e-7                          # за задержку цена ушла на +5%
    e.step(now=103)
    p = e.books[PK].positions[0]
    assert abs(p["entry_px"] - 1.05e-7 * (1 + cs.FEE + 0.10)) < 1e-15
    assert cs.copy_slip(dict(entry_premium_pct=15.0), 1.3e-7, 1e-7) == cs.SLIP   # убежала выше — минимум SLIP
    assert cs.copy_slip(dict(entry_premium_pct=0.0), 1e-7, 1e-7) == cs.SLIP


def test_auto_off_by_loss_budget(tmp_path):
    """16.12: выключение по бюджету убытка: −0.5 SOL с включения, а не ≥10 сделок."""
    e, f = mk(tmp_path, copy=dict(loss_budget_sol=0.3, size_sol=0.2, buy_once_per_token=False))
    src = e.books[PK].source("copy", LEADER)
    for i in range(3):
        m = f"Mnt{i}" + "1" * 37 + "pump"
        f.px[m] = 1e-7
        buy(e, f, 100.0 + 10 * i, mint=m)
        e.step(now=103 + 10 * i)
        f.px[m] = 0.5e-7
        sell(e, f, 105 + 10 * i, 1000, mint=m)
        e.step(now=105 + 10 * i)
        if i == 0:
            assert src["enabled"]                 # −0.1 SOL: бюджет не потрачен
    assert src["enabled"] is False and src["auto_off"]["pnl_sol"] <= -0.3


def test_source_stats_ex_top3():
    tr = [dict(source="a", mint=f"m{i}", pnl_sol=p, pnl_pct=0, hold_s=1) for i, p in enumerate([5, 3, 1, -1, -2])]
    st = cs.CopySnipe.source_stats(tr)["a"]
    assert st["pnl_sol"] == 6 and st["pnl_ex3_sol"] == -3
    assert cs.CopySnipe.source_stats(tr[:3])["a"]["pnl_ex3_sol"] is None


def test_apply_file_disable(tmp_path):
    import json
    e, f = mk(tmp_path)
    b = e.books[PK]
    b.save()
    other = "Hum1111111111111111111111111111111111111111"
    (tmp_path / PK / "copysnipe_apply.json").write_text(json.dumps(
        dict(leaders=[dict(address=other, name="HUM x")], disable=[LEADER])))
    e._apply_file(b)
    assert b.source("copy", LEADER)["enabled"] is False and b.source("copy", other)["enabled"]
    assert not (tmp_path / PK / "copysnipe_apply.json").exists()

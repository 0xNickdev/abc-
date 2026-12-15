"""14.12 Graduated bot: пресет Balanced у HOTBOT — токены не позже 15 мин после миграции на PumpSwap,
150+ держателей, 30+ покупателей за час, без кита/снайперов; выход всё на 2× или откат 30% от максимума."""
import time

import pytest

import app as appmod
import bot
import pumpflow
import strategy

MINT = "Grd1111111111111111111111111111111111111pump"


def _pool(f, mint, grad_age_s=120, holders=200, top_share=0.0005, odd=False):
    now = time.time()
    mf = f._get(mint, now)
    mf.venue, mf.complete, mf.created_ts, mf.last_ts = "amm", True, now - 1800, now
    mf.create_slot, mf.grad_ts, mf.odd_curve = 1, (now - grad_age_s) if grad_age_s is not None else 0.0, odd
    mf.price_sol = 4e-7
    mf.reserve_tok = int(2e14)
    try:
        pool = pumpflow.canonical_pool(mint)          # скан пропускает только канонический пул
    except ValueError:
        pool = "P"                                    # тестовый адрес не раскодировать — для выборки пул не важен
    mf.pool_px[pool] = (4e-7, int(80e9), int(2e14), now)
    sup = pumpflow.PUMP_SUPPLY * 10 ** pumpflow.TOKEN_DECIMALS
    for i in range(holders):
        mf.bal[f"h{i}"] = int(sup * top_share)
    mf.buckets.append([now - 60, 40, 5, int(12e9), int(2e9)])
    for i in range(40):
        mf.users[f"b{i}"] = now - 30
    return mf


def _amm_trade(f, mint, now):
    f._pools["POOL"] = (mint, pumpflow.SOL_MINT)
    f._on_amm(dict(pool="POOL", is_buy=True, sol=int(1e9), tokens=int(1e12), pool_quote=int(85e9),
                   pool_base=int(2e14), user="u1"), 1, now, set())


def test_grad_ts_only_when_seen_on_curve():
    f = pumpflow.PumpFlow()
    now = time.time()
    mf = f._get(MINT, now)
    mf.real_sol = int(84e9)                          # видели его на кривой
    _amm_trade(f, MINT, now)
    assert mf.grad_ts == now and mf.venue == "amm"
    _amm_trade(f, MINT, now + 30)
    assert mf.grad_ts == now                         # ставится один раз
    other = "Unk1111111111111111111111111111111111111pump"
    _amm_trade(f, other, now)                        # впервые увидели уже в пуле — время миграции неизвестно
    assert f._m[other].grad_ts == 0.0


def test_graduated_candidates_window():
    f = pumpflow.PumpFlow()
    _pool(f, MINT, grad_age_s=120)
    _pool(f, "Age1111111111111111111111111111111111111pump", grad_age_s=1200)          # старше 15 мин
    _pool(f, "Unk1111111111111111111111111111111111111pump", grad_age_s=None)          # миграцию не видели
    _pool(f, "Mhm1111111111111111111111111111111111111pump", grad_age_s=60, odd=True)  # mayhem
    out = f.graduated_candidates(900, 10)
    assert [c[0] for c in out] == [MINT] and out[0][3] == pytest.approx(120, abs=2)


def test_grad_rules():
    ok = dict(holders_obs=200, top10_supply_pct=12, top1_supply_pct=3, sniper_supply_pct=5)
    assert appmod._grad_rules(ok, 45) is None
    assert appmod._grad_rules(dict(ok, holders_obs=90), 45) == "holders"
    assert appmod._grad_rules(dict(ok, holders_obs=None), 45) == "holders_unknown"
    assert appmod._grad_rules(ok, 12) == "buyers_h1"
    assert appmod._grad_rules(dict(ok, top10_supply_pct=40), 45) == "top10"
    assert appmod._grad_rules(dict(ok, top1_supply_pct=7), 45) == "whale"
    assert appmod._grad_rules(dict(ok, sniper_supply_pct=45), 45) == "snipers"
    assert appmod._grad_rules(dict(ok, swaps_curve=1), 45) == "self_migrated"     # дев выкупил кривую сам
    assert appmod._grad_rules(dict(ok, swaps_curve=772), 45) is None
    assert appmod._grad_rules(dict(ok, swaps_curve=0), 45) is None                # кривую не видели — не судим


class TestGraduatedExits:
    rc = dict(hard_stop_pct=0.5, trailing_pct=0.25, tp_ladder=[(0.6, 0.4)])

    def pos(self, pnl, peak=None, age_s=60):
        return dict(market="graduated", pnl=pnl, peak_pnl=max(pnl, 0) if peak is None else peak,
                    opened_ts=time.time() - age_s, tp_taken=[])

    def test_hold(self):
        assert bot.decide_exit(self.pos(0.5), None, self.rc).action == "HOLD"       # лестница тейков не действует
        assert bot.decide_exit(self.pos(-0.2), None, self.rc).action == "HOLD"

    def test_take_profit_2x(self):
        ed = bot.decide_exit(self.pos(1.02), None, self.rc)
        assert ed.action == "SELL" and ed.fraction == 1.0 and "take profit" in ed.reason

    def test_trail_from_entry_and_from_high(self):
        assert "trailing" in bot.decide_exit(self.pos(-0.31), None, self.rc).reason
        assert bot.decide_exit(self.pos(0.10, peak=0.50), None, self.rc).action == "HOLD"   # 1.10/1.50 = -27%
        assert "trailing" in bot.decide_exit(self.pos(0.04, peak=0.50), None, self.rc).reason  # -31%

    def test_time_exit(self):
        assert "time exit" in bot.decide_exit(self.pos(0.05, age_s=4 * 3600 + 5), None, self.rc).reason


def test_profile_and_strategy():
    mk = appmod._markets()["graduated"]
    assert mk["amm"] is False and mk["agents"] is False and mk["grad"]["max_age_s"] == 900 and mk["size"] == 0.5
    st = strategy.get("graduated_v1")
    assert st["market"] == "graduated" and st["preset"]["max_concurrent_positions"] == 10
    assert "graduated" in bot.FLOW_MARKETS and "graduated" in bot.PAPER_ONLY_MARKETS
    card = next(s for s in strategy.describe_public()["strategies"] if s["id"] == "graduated_v1")
    assert card["name"] == "Graduated bot" and card["exit_note"]


def test_scan_picks_fresh_graduate(tmp_path, monkeypatch):
    from test_app import _mu_client
    _mu_client(tmp_path, monkeypatch)
    f = pumpflow.PumpFlow()
    f._started_at = time.time() - 7200
    monkeypatch.setattr(pumpflow, "FLOW", f)
    monkeypatch.setattr(appmod.pumpflow, "FLOW", f)
    monkeypatch.setattr(appmod.pumpcurve, "sol_usd", lambda: 150.0)
    monkeypatch.setattr(appmod, "_mid_dex", lambda ms: {})
    monkeypatch.setattr(appmod.rugmodel, "score", lambda d, snap: pytest.fail("rug model not used"))
    monkeypatch.setattr(appmod.zooai, "enabled", lambda: False)
    monkeypatch.setattr(appmod.agents.TEAM, "request", lambda *a, **k: pytest.fail("agents not used"))
    mf = _pool(f, MINT)
    mf.symbol = "GRD"
    few = _pool(f, "Few1111111111111111111111111111111111111pump", holders=50)
    few.symbol = "FEW"
    s = appmod.ST
    monkeypatch.setattr(s, "positions", [])
    out = appmod.screen_market("sol", s, "graduated")
    assert [d["decision"]["address"] for d in out["decisions"]] == [MINT]
    dec = out["decisions"][0]["decision"]
    assert dec["size_sol"] == 0.5 and dec["min_buy_ratio"] == 0
    assert dec["features"]["market"] == "graduated" and dec["features"]["holders"] == 200
    assert dec["features"]["grad_age_s"] == pytest.approx(120, abs=2)


def test_scan_skips_rugged_ticker(tmp_path, monkeypatch):
    from test_app import _mu_client
    _mu_client(tmp_path, monkeypatch)
    f = pumpflow.PumpFlow()
    f._started_at = time.time() - 7200
    monkeypatch.setattr(appmod.pumpflow, "FLOW", f)
    monkeypatch.setattr(appmod.pumpcurve, "sol_usd", lambda: 150.0)
    monkeypatch.setattr(appmod, "_mid_dex", lambda ms: {})
    monkeypatch.setattr(appmod.zooai, "enabled", lambda: False)
    mf = _pool(f, MINT)
    mf.symbol = "FRENS"
    monkeypatch.setattr(appmod, "_RUG_SYMS", {"frens": time.time()})
    s = appmod.ST
    monkeypatch.setattr(s, "positions", [])
    assert appmod.screen_market("sol", s, "graduated")["decisions"] == []

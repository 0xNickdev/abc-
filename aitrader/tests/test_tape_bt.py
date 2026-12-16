"""Бэктест по ленте: формула кривой, задержка исполнения, стоп с гэпом."""
import gzip
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lab"))

import tape_bt as bt  # noqa: E402

V0, T0 = 30 * 10**9, 1_073_000_000 * 10**6


def test_curve_buy_sell_roundtrip_costs():
    m = bt.Mint("M", 0.0, 1, "dev")
    m.vsol, m.vtok = V0, T0
    tok = m.buy_tokens(0.1)
    back = m.sell_sol(tok)
    assert 0.09 < back < 0.1                       # круг без движения цены = только издержки
    assert abs(m.price() * bt.SUPPLY - 27.96) < 0.1


def _write(tmp, rows):
    d = tmp / "2026-12-16"
    d.mkdir()
    with gzip.open(d / "00.tsv.gz", "wt") as fh:
        for r in rows:
            fh.write("\t".join(map(str, r)) + "\n")


def test_copy_fill_after_latency_and_gap_stop(tmp_path):
    L = "Ldr"
    vs, vt = V0, T0
    rows = [("C", 0.0, 1, "M", "dev", "S", "N"),
            ("T", 10.0, 50, "M", L, 1, 10**9, 10**12, vs, vt, 1)]
    rows.append(("T", 10.5, 51, "M", "x", 1, 10**8, 10**11, vs * 2, vt // 2, 1))   # до задержки — не наша цена
    rows.append(("T", 11.2, 52, "M", "y", 1, 10**8, 10**11, vs * 2, vt // 2, 1))   # исполнение тут: цена ×4
    rows.append(("T", 20.0, 53, "M", "z", 0, 10**8, 10**11, vs, vt, 1))            # −75% → стоп
    rows.append(("T", 21.5, 54, "M", "z", 0, 10**8, 10**11, vs // 2, vt * 2, 1))   # стоп исполнен ниже
    _write(tmp_path, rows)
    sim = bt.run_copy(tmp_path, None, {L}, dict(bt.DEFAULT, sl=0.4, tp1=0, trail=0), mirror=False)
    assert len(sim.done) == 1
    t = sim.done[0]
    assert t["why"] == "sl" and t["pct"] < -90

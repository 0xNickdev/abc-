"""Лента рынка: строки пишутся по часам в gzip, читаются обратно."""
import gzip
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import tape  # noqa: E402


def test_tape_roundtrip(tmp_path):
    t = tape.Tape(tmp_path)
    now = 1_800_000_000.0
    t.create(now, 10, "Mint", "Dev", "SYM\tX", "Name")
    t.trade(now + 1, 11, "Mint", "U1", True, 10**9, 5000, 31 * 10**9, 10**15, 10**9)
    t.amm(now + 2, 12, "Mint", "U2", False, 2 * 10**8, 100, 90 * 10**9, 10**14, "Pool")
    t.complete(now + 3, "Mint")
    t.flush(now)
    files = list(tmp_path.rglob("*.tsv.gz"))
    assert len(files) == 1
    rows = [ln.rstrip("\n").split("\t") for ln in gzip.open(files[0], "rt")]
    assert [r[0] for r in rows] == ["C", "T", "A", "G"]
    assert rows[0][5] == "SYM X" and rows[1][5] == "1" and rows[2][5] == "0" and rows[2][10] == "Pool"
    assert t.stats["lines"] == 4


def test_tape_queue_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(tape, "QUEUE_MAX", 2)
    t = tape.Tape(tmp_path)
    for i in range(5):
        t.complete(float(i), "M")
    assert len(t.q) == 2 and t.stats["dropped"] == 3

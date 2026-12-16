"""Лента рынка pump.fun (16.12): каждая сделка кривой и PumpSwap, создания, миграции — сырые, без отбора.

Зачем: лаборатория до сих пор училась на срезах кандидатов, которых выбрал сам бот (mid/copy/flow), —
на них нельзя честно проверить ранний вход на кривой (где зарабатывают blizz1/blizz3), выход лесенкой
и «учиться у победителей» (все сделки всех кошельков). Лента позволяет переиграть любую стратегию
по реальной последовательности сделок с ценой из резервов.

Формат: /data/tape/YYYY-MM-DD/HH.tsv.gz, строки через таб:
  T  ts slot mint user b sol_lam tokens vsol vtok real_sol           — сделка на кривой (b: 1 покупка, 0 продажа)
  A  ts slot mint user b sol_lam tokens pool_sol pool_tok pool        — сделка в пуле PumpSwap (token/SOL),
     только токены, мигрировавшие ≤24 ч назад (или виденные на кривой)
  C  ts slot mint creator symbol name                                  — создание токена
  G  ts mint                                                           — кривая завершена (миграция)
ts — время приёма, секунды с 3 знаками. Запись — в отдельной нити через очередь: поток не ждёт диска;
каждые FLUSH_S дописывается отдельный кусок gzip (файл всегда целый). Храним KEEP_DAYS дней.
"""
from __future__ import annotations

import collections
import gzip
import os
import pathlib
import shutil
import threading
import time

QUEUE_MAX = 200_000
FLUSH_S = 30.0           # реже — лучше сжатие (каждый кусок gzip со своим словарём)
KEEP_DAYS = int(os.getenv("ABC_TAPE_KEEP_DAYS", "21") or 21)


def enabled() -> bool:
    return (os.getenv("ABC_TAPE", "1") or "1") != "0"


def _clean(s: str) -> str:
    return (s or "").replace("\t", " ").replace("\n", " ").replace("\r", " ")[:40]


class Tape:
    def __init__(self, root: pathlib.Path | str | None = None):
        self.root = pathlib.Path(root) if root else None
        self.q: collections.deque = collections.deque()
        self.stats = dict(lines=0, dropped=0, files=0, errors=0, error="", bytes_day=0)
        self._key = ""
        self._thread = None
        self._wake = threading.Event()

    # ── запись из нити потока: только в очередь ──
    def _put(self, line: str):
        if self.root is None:
            return
        if len(self.q) >= QUEUE_MAX:
            self.stats["dropped"] += 1
            return
        self.q.append(line)

    def trade(self, ts, slot, mint, user, is_buy, sol, tokens, vsol, vtok, real_sol):
        self._put(f"T\t{ts:.3f}\t{slot}\t{mint}\t{user}\t{1 if is_buy else 0}\t{sol}\t{tokens}\t{vsol}\t{vtok}\t{real_sol}\n")

    def amm(self, ts, slot, mint, user, is_buy, sol, tokens, pool_sol, pool_tok, pool):
        self._put(f"A\t{ts:.3f}\t{slot}\t{mint}\t{user}\t{1 if is_buy else 0}\t{sol}\t{tokens}\t{pool_sol}\t{pool_tok}\t{pool}\n")

    def create(self, ts, slot, mint, creator, symbol, name):
        self._put(f"C\t{ts:.3f}\t{slot}\t{mint}\t{creator}\t{_clean(symbol)}\t{_clean(name)}\n")

    def complete(self, ts, mint):
        self._put(f"G\t{ts:.3f}\t{mint}\n")

    # ── нить записи ──
    def start(self):
        if self.root is None or self._thread is not None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="tape")
        self._thread.start()

    def _path(self, now: float) -> pathlib.Path:
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        d = self.root / day
        if day != self._key:
            d.mkdir(parents=True, exist_ok=True)
            self._prune(now)
            self._key = day
        return d / f"{time.strftime('%H', time.gmtime(now))}.tsv.gz"

    def _prune(self, now: float):
        cut = time.strftime("%Y-%m-%d", time.gmtime(now - KEEP_DAYS * 86400))
        for d in self.root.iterdir():
            if d.is_dir() and d.name < cut:
                shutil.rmtree(d, ignore_errors=True)

    def flush(self, now: float | None = None):
        """Дописываем очередь отдельным куском gzip и закрываем файл: рестарт контейнера не портит час,
        а файл текущего часа читается в любой момент."""
        now = time.time() if now is None else now
        if not self.q:
            return
        p = self._path(now)
        new = not p.exists()
        n = 0
        with gzip.open(p, "at", compresslevel=6) as fh:
            while self.q:
                fh.write(self.q.popleft())
                n += 1
        self.stats["lines"] += n
        self.stats["files"] += 1 if new else 0

    def _loop(self):
        while True:
            self._wake.wait(FLUSH_S)
            try:
                self.flush()
            except Exception as e:                 # диск/права: не роняем поток, считаем ошибку
                self.stats["errors"] += 1
                self.stats["error"] = f"{type(e).__name__}: {str(e)[:120]}"
                self.q.clear()


TAPE = Tape()


def start(root):
    if enabled():
        TAPE.root = pathlib.Path(root)
        TAPE.start()
    return TAPE

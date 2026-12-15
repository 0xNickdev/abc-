"""Copy & Snipe — бумажный (PAPER ONLY) копитрейдинг кошельков и снайп запусков выбранных девов.

Движок общий на процесс, книги — по юзеру (pubkey). Источник событий — свой поток pumpflow.FLOW:
  • trade_hook: сделка кошелька из FLOW.hook_users (лидеры + девы) → очередь движка;
  • create_hook: создание токена девом из FLOW.hook_devs → очередь движка.
Хуки только кладут кортеж в deque — нить потока остаётся дешёвой. Вся логика — в своей нити (шаг ~0.5 с).

Модель исполнения (бумага, честно пессимистичная):
  • вход: через entry_delay_s после сигнала (наша задержка), цена = цена потока в момент заполнения
    × (1 + FEE + SLIP); нет цены в потоке → пропуск с причиной в журнале событий;
  • выход: цена потока × (1 − FEE − SLIP);
  • SL / TP / трейлинг считаются по рыночной цене потока относительно рыночной цены входа (без издержек),
    издержки видны в итоговом PnL.
Реальных ордеров нет и не будет в этом модуле.
"""
from __future__ import annotations

import collections
import copy as _copy
import json
import pathlib
import re
import statistics
import threading
import time

from pumpflow import HOLD_EDGES, LED_BUCKETS, LED_FIRST_TS, LED_HOLD_N, LED_HOLD_SUM, LED_LADDER, LED_LEN, \
    LED_LONG_PNL, LED_LONG_WINS, LED_OWN, LED_SNIPE

FEE = 0.01               # комиссия площадки + приоритет, доля на сторону
SLIP = 0.02              # проскальзывание, доля на сторону
TICK_S = 0.5
PUMP_SUPPLY = 1_000_000_000
EVENTS_KEEP = 200
TRADES_KEEP = 2000       # сколько закрытых сделок держим в памяти на юзера (файл — полный)
BOUGHT_KEEP = 5000
DISCOVER_TTL = 300
HIT_MCAP_SOL = 350       # «попадание» дева: пик капы ≥ 350 SOL (~$20k)
B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

DEFAULTS = dict(
    copy=dict(enabled=False, size_sol=0.2, max_open=8, entry_delay_s=2.0, buy_once_per_token=True,
              min_mcap_sol=0.0, max_mcap_sol=0.0, exit_mirror=True, sl_pct=30.0, tp_pct=100.0, tp_body=True,
              trail_pct=30.0,
              max_hold_min=240.0, auto_off=True, auto_off_min_trades=10, min_leader_hold_s=60.0,
              skip_odd_curve=True, max_bundle_pct=0.0, max_premium_pct=0.0, max_adds=3,
              # 16.12 (гайд Hood Hunt): реальная надбавка входа копии к цене лидера — медиана +15% (другие
              # копировщики, задержка слота); в бумаге по потоку у нас медиана +0.6% → результат завышен.
              # Вход копии считаем не дешевле лидер × (1 + entry_premium_pct) (+ комиссия).
              entry_premium_pct=15.0,
              # выключение лидера по бюджету убытка (гайд: 0.5 SOL тест / 2 SOL работа), а не по серии сделок;
              # 0 — старое правило «≥auto_off_min_trades сделок в минусе»
              loss_budget_sol=0.5),
    snipe=dict(enabled=False, size_sol=0.1, max_open=5, entry_delay_s=1.5, sl_pct=35.0, tp_x=2.0, tp_sell_frac=0.5,
               trail_pct=30.0, exit_on_dev_sell=True, max_hold_min=30.0, max_per_dev_per_hour=3,
               # 15.12: снайп по фильтрам (не по списку девов) — принципы входа кошельков blizz1/blizz3, разобранных
               # по их 737 закрытым позициям за 8 дн: свежий токен на кривой (1–5 мин), капа 55–400 SOL,
               # покупки преобладают, мало продаж, нет крупных снайперов/бандла, дев не продавал.
               # Выход как у них: лесенка по 20% на 2x/3x/5x/10x, остаток едет на трейле; стоп −30%.
               filter_on=False, f_size_sol=0.1, f_max_open=15, f_min_age_s=20.0, f_max_age_s=300.0,
               f_min_mcap_sol=55.0, f_max_mcap_sol=400.0, f_min_buy_ratio=0.7, f_max_sells_1m=12,
               f_min_buyers_1m=8, f_max_sniper_pct=5.0, f_max_top1_pct=12.0, f_no_dev_sell=True,
               f_sl_pct=30.0, f_tp_frac=0.2, f_tp1_x=2.0, f_tp2_x=3.0, f_tp3_x=5.0, f_tp4_x=10.0,
               f_trail_pct=40.0, f_max_hold_min=360.0),
)
FILTER_SRC = "filter"
FILTER_SCAN_S = 2.0      # как часто перебираем свежие токены потока
FILTER_RECHECK_S = 5.0   # один токен не проверяем чаще
FILTER_MAX_EVAL = 80     # срезов за один проход (entry_snapshot не бесплатный)
# допустимые диапазоны (мин, макс, тип); bool — отдельно
RANGES = {
    "size_sol": (0.01, 5.0, float), "max_open": (1, 50, int), "entry_delay_s": (0.0, 30.0, float),
    "min_mcap_sol": (0.0, 1e6, float), "max_mcap_sol": (0.0, 1e6, float), "sl_pct": (0.0, 95.0, float),
    "tp_pct": (0.0, 10000.0, float), "trail_pct": (0.0, 95.0, float), "max_hold_min": (1.0, 10080.0, float),
    "tp_x": (1.05, 100.0, float), "tp_sell_frac": (0.05, 1.0, float), "max_per_dev_per_hour": (1, 100, int),
    "auto_off_min_trades": (3, 1000, int), "max_bundle_pct": (0.0, 100.0, float),
    "max_premium_pct": (0.0, 1000.0, float), "min_leader_hold_s": (0.0, 86400.0, float),
    "max_adds": (0, 20, int), "entry_premium_pct": (0.0, 200.0, float), "loss_budget_sol": (0.0, 100.0, float),
    "f_size_sol": (0.01, 5.0, float), "f_max_open": (1, 100, int), "f_min_age_s": (0.0, 86400.0, float),
    "f_max_age_s": (1.0, 86400.0, float), "f_min_mcap_sol": (0.0, 1e6, float), "f_max_mcap_sol": (1.0, 1e6, float),
    "f_min_buy_ratio": (0.0, 1.0, float), "f_max_sells_1m": (0, 10000, int), "f_min_buyers_1m": (0, 10000, int),
    "f_max_sniper_pct": (0.0, 100.0, float), "f_max_top1_pct": (0.0, 100.0, float), "f_sl_pct": (0.0, 95.0, float),
    "f_tp_frac": (0.0, 1.0, float), "f_tp1_x": (0.0, 1000.0, float), "f_tp2_x": (0.0, 1000.0, float),
    "f_tp3_x": (0.0, 1000.0, float), "f_tp4_x": (0.0, 1000.0, float), "f_trail_pct": (0.0, 95.0, float),
    "f_max_hold_min": (1.0, 10080.0, float),
}


def legs(p: dict) -> dict:
    """Чьи входы сидят в позиции копии: лидер → вложенные SOL (ещё не вышедшие). Повторные входы
    (тот же или другой лидер, тот же токен) суммируются в одну позицию (15.12, юзер)."""
    lg = p.get("legs")
    if lg is None:
        lg = p["legs"] = {p["src"]: p["size_sol"]}
    return lg


def copy_slip(c: dict, px: float, sig_px: float | None) -> float:
    """Доля надбавки к цене потока на входе копии: итог не дешевле лидер × (1 + entry_premium_pct).
    Часть надбавки уже есть в цене потока на момент нашего входа (рост после покупки лидера)."""
    want = float(c.get("entry_premium_pct") or 0) / 100
    seen = (px / sig_px - 1) if sig_px and sig_px > 0 else 0.0
    return max(SLIP, want - max(0.0, seen))


def valid_address(a: str) -> bool:
    return bool(a) and bool(B58.match(a))


class Book:
    """Книга одного юзера: настройки, открытые позиции, закрытые сделки, журнал событий."""

    def __init__(self, pk: str, path: pathlib.Path | None):
        self.pk = pk
        self.dir = path
        self.cfg = _copy.deepcopy(DEFAULTS)
        self.leaders: list[dict] = []
        self.devs: list[dict] = []
        self.positions: list[dict] = []
        self.trades: list[dict] = []
        self.events: collections.deque = collections.deque(maxlen=EVENTS_KEEP)
        self.bought: dict[str, float] = {}        # "лидер:минт" → ts (buy_once_per_token)
        self.dev_hits: dict[str, list] = {}        # дев → ts наших снайп-входов (лимит в час)
        self.fseen: dict[str, float] = {}          # минт → ts входа снайпа по фильтрам (один вход на токен)
        self.next_id = 1
        self.dirty = False

    # ── диск ──
    def _f(self, name):
        return self.dir / name if self.dir else None

    def load(self):
        f = self._f("copysnipe.json")
        if f and f.exists():
            try:
                d = json.loads(f.read_text())
                for k in ("copy", "snipe"):
                    self.cfg[k].update({kk: v for kk, v in (d.get("cfg", {}).get(k) or {}).items() if kk in DEFAULTS[k]})
                saved = d.get("cfg", {}).get("copy") or {}
                if saved and "tp_body" not in saved:  # 14.12: книги до тейка «тело на +100%» — включить его разово
                    if not saved.get("tp_pct"):
                        self.cfg["copy"]["tp_pct"] = DEFAULTS["copy"]["tp_pct"]
                    if not saved.get("trail_pct"):
                        self.cfg["copy"]["trail_pct"] = DEFAULTS["copy"]["trail_pct"]
                self.leaders = list(d.get("leaders") or [])
                self.devs = list(d.get("devs") or [])
                self.positions = list(d.get("positions") or [])
                self.bought = dict(d.get("bought") or {})
                self.dev_hits = dict(d.get("dev_hits") or {})
                self.fseen = dict(d.get("fseen") or {})
                self.next_id = int(d.get("next_id") or 1)
            except (OSError, ValueError):
                pass
        t = self._f("copysnipe_trades.jsonl")
        if t and t.exists():
            try:
                for line in t.read_text().splitlines()[-TRADES_KEEP:]:
                    if line.strip():
                        self.trades.append(json.loads(line))
            except (OSError, ValueError):
                pass

    def save(self):
        self.dirty = False
        f = self._f("copysnipe.json")
        if not f:
            return
        if len(self.bought) > BOUGHT_KEEP:
            self.bought = dict(sorted(self.bought.items(), key=lambda kv: kv[1])[-BOUGHT_KEEP:])
        if len(self.fseen) > BOUGHT_KEEP:
            self.fseen = dict(sorted(self.fseen.items(), key=lambda kv: kv[1])[-BOUGHT_KEEP:])
        d = dict(cfg=self.cfg, leaders=self.leaders, devs=self.devs, positions=self.positions,
                 bought=self.bought, dev_hits=self.dev_hits, fseen=self.fseen, next_id=self.next_id)
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, separators=(",", ":")))
            tmp.replace(f)
        except OSError:
            pass

    def append_trade(self, rec: dict):
        self.trades.append(rec)
        del self.trades[:-TRADES_KEEP]
        t = self._f("copysnipe_trades.jsonl")
        if t:
            try:
                t.parent.mkdir(parents=True, exist_ok=True)
                with t.open("a") as fh:
                    fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            except OSError:
                pass

    def log(self, ts, msg, kind="", src="", mint="", symbol=""):
        self.events.append(dict(ts=round(ts, 1), kind=kind, src=src, mint=mint, symbol=symbol, msg=msg))

    def source(self, kind: str, addr: str) -> dict | None:
        for s in (self.leaders if kind == "copy" else self.devs):
            if s.get("address") == addr:
                return s
        return None


class CopySnipe:
    def __init__(self, users_dir: pathlib.Path | None = None):
        self.lock = threading.RLock()
        self.q: collections.deque = collections.deque(maxlen=50000)
        self.books: dict[str, Book] = {}
        self.flow = None
        self.users_dir = pathlib.Path(users_dir) if users_dir else None
        self.pending: list[dict] = []              # заявки на вход, ждущие entry_delay_s
        self.lbal: dict[tuple, int] = {}           # (лидер, минт) → токены, купленные с его входа (видим в потоке)
        self.last_px: dict[str, float] = {}        # минт → последняя цена потока (для таймаута без цены)
        self._thread = None
        self._disc: dict = {}
        self.stats = dict(events=0, last_event_ts=0.0, ticks=0, errors=0, error="")
        self.fstats: collections.Counter = collections.Counter()   # снайп по фильтрам: кандидаты и причины отказа
        self._hooks_dirty = False
        self._fscan_ts = 0.0
        self._fchk: dict[tuple, float] = {}        # (pk, минт) → когда проверяли фильтром

    # ── запуск / хуки ──
    def start(self, flow, users_dir=None):
        if users_dir:
            self.users_dir = pathlib.Path(users_dir)
        self.attach(flow)
        self.load_all()
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="copysnipe")
            self._thread.start()

    def attach(self, flow):
        self.flow = flow
        flow.trade_hook = self._on_trade_ev
        flow.create_hook = self._on_create_ev
        self.rebuild_hooks()
        self.rebuild_keep()

    def _on_trade_ev(self, mint, user, is_buy, tokens, price_sol, ts):
        self.q.append(("t", mint, user, bool(is_buy), int(tokens or 0), float(price_sol or 0), float(ts)))

    def _on_create_ev(self, mint, creator, name, symbol, ts):
        self.q.append(("c", mint, creator, name or "", symbol or "", float(ts)))

    def load_all(self):
        if not self.users_dir or not self.users_dir.exists():
            return
        with self.lock:
            for d in self.users_dir.iterdir():
                if (d / "copysnipe.json").exists() and d.name not in self.books:
                    b = Book(d.name, d)
                    b.load()
                    self.books[d.name] = b
            for b in list(self.books.values()):
                self._apply_file(b)
            self.rebuild_hooks()
            self.rebuild_keep()

    def book(self, pk: str, create: bool = True) -> Book | None:
        with self.lock:
            b = self.books.get(pk)
            if b is None and create:
                b = Book(pk, (self.users_dir / pk) if self.users_dir else None)
                b.load()
                self.books[pk] = b
            return b

    def rebuild_hooks(self):
        users, devs = set(), set()
        with self.lock:
            for b in self.books.values():
                users.update(s["address"] for s in b.leaders if s.get("enabled", True))
                for p in b.positions:                              # открытые позиции — ждём выход лидера/дева
                    if p.get("mode") == "filter":
                        continue
                    users.update(legs(p) if p["kind"] == "copy" else (p["src"],))
                d = {s["address"] for s in b.devs if s.get("enabled", True)}
                devs |= d
            users |= devs                          # продажи дева идут через trade_hook
        if self.flow is not None:
            self.flow.hook_users = users           # замена ссылки атомарна — нить потока не ловит полу-набор
            self.flow.hook_devs = devs

    def rebuild_keep(self):
        with self.lock:
            keep = {p["mint"] for b in self.books.values() for p in b.positions}
        if self.flow is not None:
            self.flow.keep = keep

    # ── нить ──
    def _loop(self):
        while True:
            try:
                self.step()
            except Exception as e:                 # одна битая запись не должна ронять движок
                self.stats["errors"] += 1
                self.stats["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            time.sleep(TICK_S)

    def _price(self, mint):
        try:
            r = self.flow.price(mint) if self.flow is not None else None
        except Exception:
            r = None
        if r and r[0] > 0:
            self.last_px[mint] = r[0]
            return r[0]
        return None

    def _sym(self, mint, fallback=""):
        try:
            mf = self.flow._m.get(mint)
            return (mf.symbol or fallback) if mf else fallback
        except Exception:
            return fallback

    def step(self, now: float | None = None):
        now = time.time() if now is None else now
        changed = False
        with self.lock:
            while self.q:
                ev = self.q.popleft()
                self.stats["events"] += 1
                self.stats["last_event_ts"] = ev[-1]
                if ev[0] == "t":
                    changed |= self._handle_trade(*ev[1:])
                else:
                    changed |= self._handle_create(*ev[1:])
            if now - self._fscan_ts >= FILTER_SCAN_S:
                self._fscan_ts = now
                self._scan_filter(now)
            changed |= self._fill_pending(now)
            changed |= self._check_exits(now)
            for b in self.books.values():
                if b.dirty:
                    b.save()
            self.stats["ticks"] += 1
        if changed:
            self.rebuild_keep()
        if changed or self._hooks_dirty:           # закрытия/автоотключения меняют набор слушаемых адресов
            self._hooks_dirty = False
            self.rebuild_hooks()

    # ── сигналы ──
    def _open_count(self, b: Book, kind: str, mode: str = "") -> int:
        return (sum(1 for p in b.positions if p["kind"] == kind and (p.get("mode") or "") == mode)
                + sum(1 for q in self.pending if q["pk"] == b.pk and q["kind"] == kind and (q.get("mode") or "") == mode))

    def _handle_trade(self, mint, user, is_buy, tokens, px, ts) -> bool:
        key = (user, mint)
        before = self.lbal.get(key, 0)
        if is_buy:
            self.lbal[key] = before + tokens
        else:
            self.lbal[key] = max(0, before - tokens)
            if self.lbal[key] == 0:
                self.lbal.pop(key, None)
        if len(self.lbal) > 200000:
            self.lbal.clear()
        frac = (tokens / before) if (not is_buy and before > 0) else None
        sell_all = frac is None or frac >= 0.5
        changed = False
        for b in self.books.values():
            sym = self._sym(mint)
            # ── копи: лидер ──
            src = b.source("copy", user)
            if src:                                # выключенный источник: не входим, но выходы зеркалим
                c = b.cfg["copy"]
                name = src.get("name") or user[:6]
                if is_buy:
                    held = next((p for p in b.positions if p["kind"] == "copy" and p["mint"] == mint), None)
                    pend = [q for q in self.pending if q["pk"] == b.pk and q["kind"] == "copy" and q["mint"] == mint]
                    # повторный вход (тот же или другой лидер) в токен, где у нас уже есть позиция/заявка —
                    # докупка в ту же позицию, не новая строка
                    add = held is not None or bool(pend)
                    n_in = (int(held.get("adds", 0)) + 1 if held else 0) + len(pend)
                    if not c["enabled"] or not src.get("enabled", True):
                        pass
                    elif any(q["src"] == user for q in pend):
                        b.log(ts, "skip: entry already pending", "copy", name, mint, sym)
                    elif add and n_in > int(c.get("max_adds", 3)):
                        b.log(ts, f"skip: max adds ({int(c.get('max_adds', 3))})", "copy", name, mint, sym)
                    elif not add and c["buy_once_per_token"] and f"{user}:{mint}" in b.bought:
                        b.log(ts, "skip: already bought", "copy", name, mint, sym)
                    elif not add and self._open_count(b, "copy") >= int(c["max_open"]):
                        b.log(ts, "skip: max_open", "copy", name, mint, sym)
                    elif c.get("min_leader_hold_s") and self._fast_leader(user, float(c["min_leader_hold_s"])):
                        b.log(ts, f"skip: leader median hold < {c['min_leader_hold_s']:g}s", "copy", name, mint, sym)
                    else:
                        mc = px * PUMP_SUPPLY
                        if c["min_mcap_sol"] and mc < c["min_mcap_sol"]:
                            b.log(ts, f"skip: mcap {mc:.0f} SOL < min", "copy", name, mint, sym)
                        elif c["max_mcap_sol"] and mc > c["max_mcap_sol"]:
                            b.log(ts, f"skip: mcap {mc:.0f} SOL > max", "copy", name, mint, sym)
                        else:
                            size = float(src.get("size_sol") or c["size_sol"])
                            self.pending.append(dict(pk=b.pk, kind="copy", src=user, src_name=name, mint=mint,
                                                     symbol=sym, size_sol=size, sig_ts=ts, sig_px=px,
                                                     fill_at=ts + float(c["entry_delay_s"])))
                            if c["buy_once_per_token"]:
                                b.bought[f"{user}:{mint}"] = ts
                                b.dirty = True
                            b.log(ts, f"signal: leader {'added' if add else 'bought'}, "
                                      f"{'adding' if add else 'entering'} in {c['entry_delay_s']:g}s", "copy", name, mint, sym)
                else:
                    if sell_all:
                        n0 = len(self.pending)
                        self.pending = [q for q in self.pending
                                        if not (q["pk"] == b.pk and q["src"] == user and q["mint"] == mint)]
                        if len(self.pending) < n0:
                            b.log(ts, "skip: leader sold before our fill", "copy", name, mint, sym)
                    if c["exit_mirror"]:
                        for p in [p for p in b.positions if p["kind"] == "copy" and p["mint"] == mint and user in legs(p)]:
                            lg = legs(p)
                            share = lg[user] / (sum(lg.values()) or 1.0)   # его доля в общей позиции
                            if sell_all:
                                lg.pop(user, None)
                                if not lg:
                                    changed |= self._close(b, p, ts, "mirror")
                                else:
                                    changed |= self._sell_part(b, p, share, ts, "mirror")
                            else:
                                lg[user] *= (1 - frac)
                                changed |= self._sell_part(b, p, share * frac, ts, "mirror")
            # ── снайп: продажа дева ──
            if not is_buy:
                dsrc = b.source("snipe", user)
                if dsrc and b.cfg["snipe"]["exit_on_dev_sell"]:
                    for p in [p for p in b.positions if p["kind"] == "snipe" and p["src"] == user and p["mint"] == mint]:
                        changed |= self._close(b, p, ts, "dev_sell")
                    n0 = len(self.pending)
                    self.pending = [q for q in self.pending
                                    if not (q["pk"] == b.pk and q["kind"] == "snipe" and q["src"] == user and q["mint"] == mint)]
                    if len(self.pending) < n0:
                        b.log(ts, "skip: dev sold before our fill", "snipe", dsrc.get("name") or user[:6], mint, sym)
        return changed

    def _handle_create(self, mint, dev, name, symbol, ts) -> bool:
        for b in self.books.values():
            src = b.source("snipe", dev)
            if not src or not src.get("enabled", True):
                continue
            c = b.cfg["snipe"]
            sname = src.get("name") or dev[:6]
            if not c["enabled"]:
                continue
            hits = [t for t in b.dev_hits.get(dev, []) if t > ts - 3600]
            if len(hits) >= int(c["max_per_dev_per_hour"]):
                b.log(ts, "skip: max_per_dev_per_hour", "snipe", sname, mint, symbol)
                continue
            if self._open_count(b, "snipe") >= int(c["max_open"]):
                b.log(ts, "skip: max_open", "snipe", sname, mint, symbol)
                continue
            hits.append(ts)
            b.dev_hits[dev] = hits
            b.dirty = True
            size = float(src.get("size_sol") or c["size_sol"])
            self.pending.append(dict(pk=b.pk, kind="snipe", src=dev, src_name=sname, mint=mint, symbol=symbol,
                                     size_sol=size, sig_ts=ts, fill_at=ts + float(c["entry_delay_s"])))
            b.log(ts, f"signal: dev launched {symbol or mint[:6]}, entering in {c['entry_delay_s']:g}s",
                  "snipe", sname, mint, symbol)
        return False

    # ── снайп по фильтрам ──
    @staticmethod
    def _filter_block(c: dict, s: dict) -> str | None:
        """Причина отказа по срезу entry_snapshot или None — токен проходит фильтр снайпа."""
        if not s:
            return "no snapshot"
        age = s.get("age_s")
        if age is None or not c["f_min_age_s"] <= age <= c["f_max_age_s"]:
            return "age"
        mc = s.get("mcap_sol") or 0
        if not c["f_min_mcap_sol"] <= mc <= c["f_max_mcap_sol"]:
            return "mcap"
        if c.get("f_no_dev_sell", True) and (s.get("dev_sells") or 0) > 0:
            return "dev sold"
        m1 = s.get("1m") or {}
        if (m1.get("br") or 0) < c["f_min_buy_ratio"]:
            return "buy ratio"
        if (m1.get("s") or 0) > c["f_max_sells_1m"]:
            return "sells 1m"
        if (m1.get("uniq") or 0) < c["f_min_buyers_1m"]:
            return "buyers 1m"
        sn = max(s.get("sniper_supply_pct") or 0, s.get("launch_bundle_pct") or 0)
        if c["f_max_sniper_pct"] and sn > c["f_max_sniper_pct"]:
            return "snipers/bundle"
        if c["f_max_top1_pct"] and (s.get("top1_supply_pct") or 0) > c["f_max_top1_pct"]:
            return "top1"
        return None

    def _scan_filter(self, now: float):
        flow = self.flow
        if flow is None or not hasattr(flow, "curve_candidates"):
            return
        n_eval = 0
        for b in self.books.values():
            c = b.cfg["snipe"]
            if not (c["enabled"] and c.get("filter_on")):
                continue
            try:
                cands = flow.curve_candidates(c["f_min_mcap_sol"], c["f_max_mcap_sol"], 0.0,
                                              min_age_s=c["f_min_age_s"], max_age_s=c["f_max_age_s"],
                                              active_s=60, std_only=True)
            except Exception:
                self.fstats["scan_error"] += 1
                continue
            self.fstats["candidates"] += len(cands)
            busy = {p["mint"] for p in b.positions} | {q["mint"] for q in self.pending if q["pk"] == b.pk}
            for row in cands:
                mint = row[0]
                if mint in b.fseen or mint in busy:
                    continue
                if self._open_count(b, "snipe", "filter") >= int(c["f_max_open"]):
                    break
                k = (b.pk, mint)
                if now - self._fchk.get(k, 0) < FILTER_RECHECK_S:
                    continue
                if n_eval >= FILTER_MAX_EVAL:
                    return
                self._fchk[k] = now
                n_eval += 1
                try:
                    snap = flow.entry_snapshot(mint)
                except Exception:
                    snap = None
                why = self._filter_block(c, snap)
                self.fstats["checked"] += 1
                if why:
                    self.fstats["no: " + why] += 1
                    continue
                self.fstats["passed"] += 1
                sym = self._sym(mint)
                feats = {kk: snap.get(kk) for kk in self.FEAT_KEYS}
                m1 = snap.get("1m") or {}
                feats.update(b1m=m1.get("b"), s1m=m1.get("s"), br1m=m1.get("br"), uniq1m=m1.get("uniq"))
                b.fseen[mint] = now
                b.dirty = True
                self.pending.append(dict(pk=b.pk, kind="snipe", mode="filter", src=FILTER_SRC, src_name="FILTER",
                                         mint=mint, symbol=sym, size_sol=float(c["f_size_sol"]), sig_ts=now,
                                         fill_at=now + float(c["entry_delay_s"]), feats=feats))
                b.log(now, f"signal: filter passed (age {snap.get('age_s')}s, mcap {snap.get('mcap_sol') or 0:.0f} SOL, "
                           f"buys {m1.get('br')}, sells1m {m1.get('s')}), entering in {c['entry_delay_s']:g}s",
                      "snipe", "FILTER", mint, sym)
        if len(self._fchk) > 50000:
            self._fchk = {k: v for k, v in self._fchk.items() if now - v < 600}

    # ── заполнение входов ──
    def _fill_pending(self, now) -> bool:
        due = [q for q in self.pending if q["fill_at"] <= now]
        if not due:
            return False
        self.pending = [q for q in self.pending if q["fill_at"] > now]
        changed = False
        for q in due:
            b = self.books.get(q["pk"])
            if b is None:
                continue
            px = self._price(q["mint"])
            sym = self._sym(q["mint"], q.get("symbol", ""))
            if px is None:
                b.log(now, "skip: no price in stream at fill time", q["kind"], q["src_name"], q["mint"], sym)
                continue
            feats = q.get("feats")
            if q["kind"] == "copy":
                feats = self._entry_feats(q["mint"], px, q.get("sig_px"))
                why = self._copy_block(b.cfg["copy"], feats)
                if why:
                    b.log(now, f"skip: {why}", "copy", q["src_name"], q["mint"], sym)
                    continue
            slip = SLIP
            if q["kind"] == "copy":
                slip = copy_slip(b.cfg["copy"], px, q.get("sig_px"))
            entry = px * (1 + FEE + slip)
            units = q["size_sol"] / entry
            held = next((p for p in b.positions if p["kind"] == "copy" and p["mint"] == q["mint"]),
                        None) if q["kind"] == "copy" else None
            if held is not None:                   # докупка: средняя цена, общий размер, доля лидера
                raw_cost = held.get("raw_cost", held["raw_entry"] * held["units0"]) + px * units
                held["units"] += units
                held["units0"] += units
                held["size_sol"] = round(held["size_sol"] + q["size_sol"], 9)
                held["raw_cost"] = raw_cost
                held["raw_entry"] = raw_cost / held["units0"]
                held["entry_px"] = held["raw_entry"] * (1 + FEE + slip)
                held["adds"] = int(held.get("adds", 0)) + 1
                lg = legs(held)
                lg[q["src"]] = lg.get(q["src"], 0.0) + q["size_sol"]
                if q["src_name"] not in held.setdefault("src_names", [held["src_name"]]):
                    held["src_names"].append(q["src_name"])
                # тейк не перевзводим: докупка обычно на росте, цена уже выше 2× от новой средней —
                # перевзвод давал «купил и тут же продал часть» по той же цене (двойные издержки, 15.12 прод)
                b.dirty = True
                changed = True
                b.log(now, f"add: +{q['size_sol']:g} SOL at {px:.3e}, total {held['size_sol']:g} SOL, "
                           f"avg {held['raw_entry']:.3e} (paper)", "copy", q["src_name"], q["mint"], sym)
                continue
            p = dict(id=b.next_id, kind=q["kind"], src=q["src"], src_name=q["src_name"], mint=q["mint"], symbol=sym,
                     size_sol=q["size_sol"], ts_open=now, sig_ts=q["sig_ts"], raw_entry=px, entry_px=entry,
                     units0=units, units=units, proceeds=0.0, peak_px=px, last_px=px, tp_done=False, paper=True)
            if q["kind"] == "copy":
                p["legs"] = {q["src"]: q["size_sol"]}
            if q.get("mode"):
                p["mode"] = q["mode"]
            if feats:
                p["feats"] = feats
            b.next_id += 1
            b.positions.append(p)
            b.dirty = True
            changed = True
            if slip != SLIP:
                p["slip"] = round(slip, 4)
            b.log(now, f"entry: {q['size_sol']:g} SOL at {px:.3e} (paper, +{(FEE + slip) * 100:.0f}% costs)",
                  q["kind"], q["src_name"], q["mint"], sym)
        return changed

    # ── выходы ──
    def _sell_part(self, b: Book, p: dict, frac: float, ts: float, reason: str) -> bool:
        frac = max(0.0, min(1.0, frac))
        px = self._price(p["mint"]) or p.get("last_px") or p["raw_entry"]
        u = p["units"] * frac
        p["units"] -= u
        p["proceeds"] += u * px * (1 - FEE - SLIP)
        b.dirty = True
        b.log(ts, f"exit {frac * 100:.0f}% ({reason})", p["kind"], p["src_name"], p["mint"], p["symbol"])
        if p["units"] <= p["units0"] * 1e-6:
            return self._finish(b, p, ts, reason)
        return False

    def _close(self, b: Book, p: dict, ts: float, reason: str) -> bool:
        px = self._price(p["mint"]) or p.get("last_px") or p["raw_entry"]
        p["proceeds"] += p["units"] * px * (1 - FEE - SLIP)
        p["units"] = 0.0
        return self._finish(b, p, ts, reason)

    def _finish(self, b: Book, p: dict, ts: float, reason: str) -> bool:
        if p in b.positions:
            b.positions.remove(p)
        pnl = p["proceeds"] - p["size_sol"]
        rec = dict(id=p["id"], ts_open=round(p["ts_open"], 1), ts_close=round(ts, 1), kind=p["kind"], source=p["src"],
                   source_name=p["src_name"], mint=p["mint"], symbol=p["symbol"], size_sol=p["size_sol"],
                   entry_px=p["entry_px"], exit_px=p["proceeds"] / p["units0"] if p["units0"] else 0.0,
                   pnl_sol=round(pnl, 6), pnl_pct=round(100 * pnl / p["size_sol"], 2) if p["size_sol"] else 0.0,
                   peak_pct=round(100 * (p["peak_px"] / p["raw_entry"] - 1), 2) if p["raw_entry"] else 0.0,
                   reason=reason, hold_s=round(ts - p["ts_open"], 1), paper=True)
        if p.get("adds"):
            rec["adds"] = p["adds"]
            rec["sources"] = p.get("src_names") or [p["src_name"]]
        if p.get("mode"):
            rec["mode"] = p["mode"]
        if p.get("feats"):
            rec["feats"] = p["feats"]
        b.append_trade(rec)
        b.dirty = True
        self._auto_off(b, p["kind"], p["src"], ts)
        b.log(ts, f"closed ({reason}) {rec['pnl_pct']:+.1f}% / {pnl:+.4f} SOL", p["kind"], p["src_name"], p["mint"],
              p["symbol"])
        return True

    FEAT_KEYS = ("age_s", "mcap_sol", "curve_sol", "holders_obs", "snipers", "sniper_supply_pct", "dev_supply_pct",
                 "dev_sells", "top10_supply_pct", "top1_supply_pct", "dump_top10_pct", "launch_bundle_pct",
                 "launch_bundle_wallets", "wash_share_5m", "top3_trader_share_5m", "crash_1m_max_pct",
                 "dd_from_high_pct", "dev_prev_tokens", "dev_prev_rugs", "pro_in", "venue")

    def _entry_feats(self, mint: str, px: float, sig_px: float | None) -> dict:
        """Срез токена в момент нашего входа: для фильтров и для разбора, какие входы рагаются (14.12)."""
        out: dict = {}
        try:
            snap = self.flow.entry_snapshot(mint) if self.flow is not None else None
        except Exception:
            snap = None
        if snap:
            out = {k: snap.get(k) for k in self.FEAT_KEYS}
            m1 = snap.get("1m") or {}
            out.update(b1m=m1.get("b"), s1m=m1.get("s"), net1m=m1.get("net"))
        mf = (getattr(self.flow, "_m", {}) or {}).get(mint)
        out["odd_curve"] = bool(getattr(mf, "odd_curve", False))
        out["premium_pct"] = round(100 * (px / sig_px - 1), 2) if sig_px else None
        return out

    @staticmethod
    def _copy_block(c: dict, f: dict) -> str | None:
        if c.get("skip_odd_curve", True) and f.get("odd_curve"):
            return "mayhem / non-standard curve"
        if c.get("max_bundle_pct") and (f.get("launch_bundle_pct") or 0) > c["max_bundle_pct"]:
            return f"launch bundle holds {f['launch_bundle_pct']:.1f}% > {c['max_bundle_pct']:g}%"
        if c.get("max_premium_pct") and (f.get("premium_pct") or 0) > c["max_premium_pct"]:
            return f"price ran {f['premium_pct']:+.1f}% above leader's buy"
        return None

    def _fast_leader(self, user: str, min_hold_s: float) -> bool:
        """Лидер, который по потоку держит медианно меньше min_hold_s (нужно ≥10 закрытых с известным
        входом). Таких копировать бессмысленно: мы заходим через entry_delay, он уже выходит."""
        prof = wallet_profile((getattr(self.flow, "_wallets", {}) or {}).get(user))
        return bool(prof and prof["hold_n"] >= 10 and prof["median_hold_s"] < min_hold_s)

    def _auto_off(self, b: Book, kind: str, addr: str, ts: float):
        """Лидер, потративший бюджет убытка loss_budget_sol (0 — старое правило: ≥N сделок в минусе), —
        выключаем. Ручное включение обнуляет счёт: считаем только сделки после последнего включения."""
        c = b.cfg.get(kind) or {}
        if kind != "copy" or not c.get("auto_off"):
            return
        src = b.source(kind, addr)
        if not src or not src.get("enabled", True) or src.get("keep_on"):
            return
        since = float(src.get("enabled_ts") or 0)
        ts_ = [t for t in b.trades if t["kind"] == kind and t["source"] == addr and t["ts_close"] >= since]
        pnl = sum(t["pnl_sol"] for t in ts_)
        budget = float(c.get("loss_budget_sol") or 0)
        if budget > 0:
            hit = pnl <= -budget                   # потратил бюджет убытка с последнего включения
        else:
            hit = len(ts_) >= int(c.get("auto_off_min_trades") or 10) and pnl < 0
        if ts_ and hit:
            src["enabled"] = False
            src["auto_off"] = dict(ts=round(ts), n=len(ts_), pnl_sol=round(pnl, 4))
            b.dirty = True
            b.log(ts, f"auto-off: {len(ts_)} trades, {pnl:+.3f} SOL", kind, src.get("name") or addr[:6])
            self._hooks_dirty = True

    def _check_exits(self, now) -> bool:
        changed = False
        for b in self.books.values():
            for p in list(b.positions):
                c = b.cfg[p["kind"]]
                px = self._price(p["mint"])
                if px is not None:
                    p["last_px"] = px
                    if px > p["peak_px"]:
                        p["peak_px"] = px
                        b.dirty = True
                cur = px if px is not None else p["last_px"]
                e = p["raw_entry"]
                flt = p.get("mode") == "filter"
                if now - p["ts_open"] >= float(c["f_max_hold_min" if flt else "max_hold_min"]) * 60:
                    changed |= self._close(b, p, now, "timeout")
                    continue
                if px is None:
                    continue
                sl = c["f_sl_pct" if flt else "sl_pct"]
                if sl and cur <= e * (1 - sl / 100):
                    changed |= self._close(b, p, now, "sl")
                    continue
                if flt:
                    # лесенка: по f_tp_frac исходного объёма на каждой ступени; после первой — трейл от пика
                    steps = [x for x in (c["f_tp1_x"], c["f_tp2_x"], c["f_tp3_x"], c["f_tp4_x"]) if x and x > 1]
                    i = int(p.get("tp_i", 0))
                    if i < len(steps) and cur >= e * steps[i]:
                        p["tp_i"] = i + 1
                        p["tp_done"] = True
                        b.dirty = True
                        frac = min(1.0, c["f_tp_frac"] * p["units0"] / p["units"]) if p["units"] > 0 else 1.0
                        if frac > 0:
                            changed |= self._sell_part(b, p, frac, now, f"tp{i + 1} {steps[i]:g}x")
                    elif p.get("tp_done") and c["f_trail_pct"] and cur <= p["peak_px"] * (1 - c["f_trail_pct"] / 100):
                        changed |= self._close(b, p, now, "trail")
                    continue
                if p["kind"] == "copy":
                    # 14.12: на +tp_pct забираем тело (вложенное), остаток — на трейлинге от пика и выходе за лидером.
                    # Без тейка трейлинг работает с входа (как раньше).
                    if c["tp_pct"] and not p.get("tp_done") and cur >= e * (1 + c["tp_pct"] / 100):
                        p["tp_done"] = True
                        b.dirty = True
                        if c.get("tp_body", True):
                            need = p["size_sol"] - p["proceeds"]          # сколько ещё вернуть до тела
                            worth = p["units"] * cur * (1 - FEE - SLIP)
                            if need > 0 and worth > 0:
                                changed |= self._sell_part(b, p, min(1.0, need / worth), now, "tp_body")
                        else:
                            changed |= self._close(b, p, now, "tp")
                    elif (c["trail_pct"] and (p.get("tp_done") or not c["tp_pct"]) and p["peak_px"] > e
                          and cur <= p["peak_px"] * (1 - c["trail_pct"] / 100)):
                        changed |= self._close(b, p, now, "trail")
                else:
                    if not p["tp_done"] and c["tp_x"] and cur >= e * c["tp_x"]:
                        p["tp_done"] = True
                        if c["tp_sell_frac"] >= 1:
                            changed |= self._close(b, p, now, "tp")
                        else:
                            changed |= self._sell_part(b, p, c["tp_sell_frac"], now, "tp")
                    elif p["tp_done"] and c["trail_pct"] and cur <= p["peak_px"] * (1 - c["trail_pct"] / 100):
                        changed |= self._close(b, p, now, "trail")
        return changed

    # ── API-операции ──
    def manual_close(self, pk: str, pid: int, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.lock:
            b = self.book(pk, create=False)
            p = next((p for p in (b.positions if b else []) if p["id"] == pid), None)
            if p is None:
                return False
            self._close(b, p, now, "manual")
            b.save()
        self.rebuild_keep()
        return True

    def patch_config(self, pk: str, patch: dict) -> dict:
        """patch = {copy: {...}, snipe: {...}}; ValueError на неизвестный ключ / вне диапазона."""
        clean = {}
        for kind in ("copy", "snipe"):
            for k, v in (patch.get(kind) or {}).items():
                if k not in DEFAULTS[kind]:
                    raise ValueError(f"{kind}.{k}: unknown setting")
                if isinstance(DEFAULTS[kind][k], bool):
                    if not isinstance(v, bool):
                        raise ValueError(f"{kind}.{k}: true | false")
                    clean.setdefault(kind, {})[k] = v
                    continue
                lo, hi, typ = RANGES[k]
                try:
                    x = typ(v)
                except (TypeError, ValueError):
                    raise ValueError(f"{kind}.{k}: number expected") from None
                if not lo <= x <= hi and not (k == "tp_pct" and x == 0):
                    raise ValueError(f"{kind}.{k}: {lo:g}–{hi:g}")
                clean.setdefault(kind, {})[k] = x
        with self.lock:
            b = self.book(pk)
            for kind, d in clean.items():
                b.cfg[kind].update(d)
            b.save()
            return _copy.deepcopy(b.cfg)

    def _apply_file(self, b: "Book"):
        """Одноразовая команда оператора (15.12, юзер: «делай сам»): copysnipe_apply.json в папке книги
        применяется при старте и удаляется. {"copy": {...настройки}, "only_leaders": true,
        "leaders": [{"address", "name"}], "disable": [адрес, …]} — only_leaders выключает всех остальных лидеров,
        disable — перечисленных."""
        f = b._f("copysnipe_apply.json")
        if not f or not f.exists():
            return
        try:
            cmd = json.loads(f.read_text())
            f.unlink()
        except (OSError, ValueError):
            return
        try:
            if cmd.get("reset_trades"):                   # обнулить статистику: журнал сделок — в архив
                t = b._f("copysnipe_trades.jsonl")
                if t and t.exists():
                    t.rename(t.with_name(f"copysnipe_trades.jsonl.bak-{time.strftime('%m%d-%H%M', time.gmtime())}"))
                b.trades.clear()
            if cmd.get("copy"):
                self.patch_config(b.pk, {"copy": cmd["copy"]})
            if cmd.get("snipe"):
                self.patch_config(b.pk, {"snipe": cmd["snipe"]})
            want = {x["address"]: x.get("name") for x in cmd.get("leaders") or [] if valid_address(x.get("address", ""))}
            keep = {x["address"]: bool(x["keep_on"]) for x in cmd.get("leaders") or [] if "keep_on" in x}
            if cmd.get("only_leaders"):
                for s in list(b.leaders):
                    if s.get("address") not in want and s.get("enabled"):
                        self.set_source(b.pk, "leader", s["address"], enabled=False)
            for a, name in want.items():
                self.set_source(b.pk, "leader", a, name=name, enabled=True, keep_on=keep.get(a))
            for a in cmd.get("disable") or []:            # выключить отдельных лидеров (боты, фермы)
                if b.source("copy", a):
                    self.set_source(b.pk, "leader", a, enabled=False)
            b.log(time.time(), f"operator apply: {len(want)} leaders, config {sorted((cmd.get('copy') or {}))}", "copy")
        except ValueError as e:
            b.log(time.time(), f"operator apply failed: {e}", "copy")

    def set_source(self, pk: str, kind: str, address: str, name=None, enabled=None, size_sol=None,
                   remove: bool = False, keep_on=None) -> dict:
        kind = {"leader": "copy", "dev": "snipe", "copy": "copy", "snipe": "snipe"}.get(kind or "")
        if not kind:
            raise ValueError("kind: leader | dev")
        address = (address or "").strip()
        if not valid_address(address):
            raise ValueError("address: base58, 32–44 chars")
        if size_sol is not None:
            size_sol = float(size_sol)
            if size_sol and not 0.01 <= size_sol <= 5:
                raise ValueError("size_sol: 0.01–5")
        with self.lock:
            b = self.book(pk)
            lst = b.leaders if kind == "copy" else b.devs
            s = b.source(kind, address)
            if remove:
                if s:
                    lst.remove(s)
            else:
                if s is None:
                    if len(lst) >= 200:
                        raise ValueError("too many sources (200 max)")
                    s = dict(address=address, name="", enabled=True, size_sol=None, added=round(time.time()))
                    lst.append(s)
                if name is not None:
                    s["name"] = str(name).strip()[:32]
                if enabled is not None:
                    if bool(enabled) and not s.get("enabled", True):
                        s["enabled_ts"] = round(time.time())    # автоотключение считает только сделки после
                        s.pop("auto_off", None)
                    s["enabled"] = bool(enabled)
                if size_sol is not None:
                    s["size_sol"] = size_sol or None
                if keep_on is not None:
                    s["keep_on"] = bool(keep_on)       # не выключать автоматически (редкие иксы, низкий winrate)
            b.save()
        self.rebuild_hooks()
        return dict(leaders=b.leaders, devs=b.devs)

    # ── чтение ──
    @staticmethod
    def source_stats(trades: list) -> dict:
        by: dict[str, list] = {}
        for t in trades:
            by.setdefault(t["source"], []).append(t)
        out = {}
        for s, ts in by.items():
            # 16.12 (гайд): плюс копии без 3 лучших токенов — отличает ровного лидера от «одного икса»
            per_mint: dict[str, float] = {}
            for t in ts:
                per_mint[t["mint"]] = per_mint.get(t["mint"], 0.0) + t["pnl_sol"]
            ex3 = sum(sorted(per_mint.values())[:-3]) if len(per_mint) > 3 else None
            out[s] = dict(n=len(ts), wins=sum(1 for t in ts if t["pnl_sol"] > 0),
                          pnl_sol=round(sum(t["pnl_sol"] for t in ts), 4),
                          pnl_ex3_sol=round(ex3, 4) if ex3 is not None else None,
                          avg_pnl_pct=round(sum(t["pnl_pct"] for t in ts) / len(ts), 2),
                          median_hold_s=round(statistics.median(t["hold_s"] for t in ts), 1))
        return out

    def snapshot(self, pk: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self.lock:
            b = self.books.get(pk) or Book(pk, None)
            opens = []
            for p in b.positions:
                px = self._price(p["mint"]) or p["last_px"]
                val = p["proceeds"] + p["units"] * px * (1 - FEE - SLIP)
                names = p.get("src_names") or [p["src_name"]]
                sname = names[0] + (f" +{len(names) - 1}" if len(names) > 1 else "")
                opens.append(dict(id=p["id"], kind=p["kind"], source=p["src"], source_name=sname,
                                  adds=int(p.get("adds", 0)), sources=names, mode=p.get("mode") or "",
                                  mint=p["mint"], symbol=p["symbol"], size_sol=p["size_sol"], entry_px=p["entry_px"],
                                  now_px=px, now_pct=round(100 * (px / p["raw_entry"] - 1), 2),
                                  peak_pct=round(100 * (p["peak_px"] / p["raw_entry"] - 1), 2),
                                  pnl_sol=round(val - p["size_sol"], 6), left=round(p["units"] / p["units0"], 3),
                                  tp_done=p["tp_done"], age_s=round(now - p["ts_open"]), paper=True))
            trades = list(b.trades)
            wins = sum(1 for t in trades if t["pnl_sol"] > 0)
            fs = getattr(self.flow, "stats", {}) or {}
            return dict(
                paper=True, cfg=_copy.deepcopy(b.cfg), leaders=_copy.deepcopy(b.leaders), devs=_copy.deepcopy(b.devs),
                open=opens, pending=sum(1 for q in self.pending if q["pk"] == pk),
                trades=trades[-100:][::-1], stats=self.source_stats(trades),
                totals=dict(n=len(trades), wins=wins, winrate=round(wins / len(trades), 3) if trades else None,
                            pnl_sol=round(sum(t["pnl_sol"] for t in trades), 4), open=len(opens)),
                events=list(b.events)[::-1],
                health=dict(hooked_users=len(getattr(self.flow, "hook_users", ()) or ()),
                            hooked_devs=len(getattr(self.flow, "hook_devs", ()) or ()),
                            flow_state=fs.get("state", "off"), engine=self._thread is not None or self.flow is not None,
                            events=self.stats["events"], last_event_ts=self.stats["last_event_ts"],
                            errors=self.stats["errors"], fee=FEE, slip=SLIP,
                            copy_entry_premium_pct=b.cfg["copy"].get("entry_premium_pct"),
                            filter=dict(self.fstats.most_common(12))),
            )

    # ── поиск кандидатов в потоке ──
    def discover(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        if self._disc and now - self._disc.get("ts", 0) < DISCOVER_TTL:
            return self._disc
        self._disc = dict(ts=now, traders=top_traders(self.flow, now=now), holders=top_holders(self.flow, now=now),
                          devs=top_devs(self.flow, now=now))
        return self._disc


def _items(d):
    for _ in range(5):                             # словарь потока меняется в другой нити
        try:
            return list(d.items())
        except RuntimeError:
            continue
    return []


def wallet_profile(l, now: float | None = None) -> dict | None:
    """Удержание и лесенка выхода по сводке кошелька потока (поля с 14.12). None — данных нет."""
    if not isinstance(l, list) or len(l) < LED_LEN or not l[LED_HOLD_N]:
        return None
    now = time.time() if now is None else now
    n = l[LED_HOLD_N]
    bk = l[LED_BUCKETS:LED_BUCKETS + len(HOLD_EDGES) + 1]
    edges = (0,) + HOLD_EDGES
    acc, med = 0, edges[-1]
    for i, c in enumerate(bk):                      # медиана — нижняя граница корзины, где набралась половина
        acc += c
        if acc * 2 >= n:
            med = edges[i]
            break
    long_n = sum(bk[2:])
    return dict(hold_n=n, avg_hold_s=round(l[LED_HOLD_SUM] / n), median_hold_s=med,
                share_long=round(long_n / n, 3), long_n=long_n, long_pnl_sol=round(l[LED_LONG_PNL] / 1e9, 2),
                long_winrate=round(l[LED_LONG_WINS] / long_n, 3) if long_n else None,
                ladder_share=round(l[LED_LADDER] / n, 3),
                snipe_share=round(l[LED_SNIPE] / n, 3), own_share=round(l[LED_OWN] / n, 3),
                per_day=round(n / max(1.0, (now - l[LED_FIRST_TS]) / 86400), 1) if l[LED_FIRST_TS] else None,
                buckets=dict(zip(("lt30s", "30s_1m", "1_5m", "5_30m", "ge30m"), bk)))


def top_holders(flow, n: int = 300, now: float | None = None) -> list:
    """Кошельки, которых есть смысл копировать с задержкой: держат (медиана ≥1 мин), выходят лесенкой,
    в плюсе именно на позициях ≥1 мин. Нужны ≥10 позиций с известным входом (копится с 14.12)."""
    now = time.time() if now is None else now
    out = []
    for addr, l in _items(getattr(flow, "_wallets", {}) or {}):
        prof = wallet_profile(l, now)
        if not prof or prof["hold_n"] < 10 or now - l[4] > 3 * 86400 or l[1] > 5000:
            continue
        if prof["median_hold_s"] < 60 or prof["long_n"] < 8 or prof["long_pnl_sol"] < 2:
            continue
        if (prof["long_winrate"] or 0) < 0.45:
            continue
        # как у Hood Hunt: не снайпер (≤30% позиций), не торгует своими токенами (≤5%), ≤30 позиций в день
        if prof["snipe_share"] > 0.3 or prof["own_share"] > 0.05 or (prof["per_day"] or 0) > 30:
            continue
        out.append(dict(address=addr, pnl_sol=round(l[0] / 1e9, 2), closed=l[1], winrate=round(l[2] / l[1], 3),
                        volume_sol=round(l[3] / 1e9, 1), last_ts=round(l[4]), **prof))
    out.sort(key=lambda r: -r["long_pnl_sol"])          # по PnL сверху вниз (юзер 15.12)
    return out[:n]


def top_traders(flow, n: int = 300, now: float | None = None) -> list:
    """Прибыльные кошельки-люди по своему потоку, по PnL сверху вниз (15.12, юзер: «не флиперы, не боты»):
    15–1500 закрытых (выше — арб/MEV), winrate ≥55%, PnL ≥3 SOL, активность за 3 дня; по профилю удержания
    (≥8 позиций с известным входом): медиана удержания ≥1 мин, позиций короче 30 с ≤25% (не флипер),
    ≤40 позиций в день, снайп ≤30%, свои токены ≤5% (не бот/не дев). Фермы одинаковых ботов (≥3 кошелька
    с почти одинаковыми закрытыми/винрейтом/доходностью) выкидываем целиком, из пары оставляем одного."""
    now = time.time() if now is None else now
    out = []
    for addr, l in _items(getattr(flow, "_wallets", {}) or {}):
        try:
            pnl, closed, wins, vol, last = l[0], l[1], l[2], l[3], l[4]
        except (TypeError, IndexError):
            continue
        if not 15 <= closed <= 1500 or pnl < 3e9 or now - last > 3 * 86400 or wins < 0.55 * closed:
            continue
        prof = wallet_profile(l, now)
        if not prof or prof["hold_n"] < 8 or prof["median_hold_s"] < 60:
            continue
        if prof["buckets"]["lt30s"] > 0.25 * prof["hold_n"] or (prof["per_day"] or 0) > 40:
            continue
        if prof["snipe_share"] > 0.3 or prof["own_share"] > 0.05:
            continue
        cost = (vol - pnl) / 2
        out.append(dict(address=addr, pnl_sol=round(pnl / 1e9, 2), closed=closed, winrate=round(wins / closed, 3),
                        roi=round(pnl / cost, 3) if cost > 0 else None, avg_pnl_sol=round(pnl / 1e9 / closed, 3),
                        volume_sol=round(vol / 1e9, 1), last_ts=round(last), median_hold_s=prof["median_hold_s"],
                        avg_hold_s=prof["avg_hold_s"], ladder_share=prof["ladder_share"], per_day=prof["per_day"],
                        hold_n=prof["hold_n"]))
    key = lambda r: (r["closed"] // 60, int(r["winrate"] / 0.03), int((r["roi"] or 0) / 0.03))
    farm = collections.Counter(key(r) for r in out)
    out = [r for r in out if farm[key(r)] < 3]
    out.sort(key=lambda r: -r["pnl_sol"])
    # 16.12 (гайд): дубли одного трейдера — пара кошельков с тем же профилем; копировать оба = двойной
    # вход в те же токены. Оставляем прибыльнейший, у него в twin — адрес второго.
    first: dict = {}
    keep = []
    for r in out:
        k = key(r)
        if k in first:
            first[k]["twin"] = r["address"]
            continue
        first[k] = r
        keep.append(r)
    return keep[:n]


def top_devs(flow, n: int = 100, now: float | None = None) -> list:
    """Девы с ≥3 запусками за 30 дней: попадания (пик ≥ 350 SOL капы), миграции, выходы дева, раги."""
    now = time.time() if now is None else now
    out = []
    for addr, h in _items(getattr(flow, "_creators", {}) or {}):
        h = [r for r in (h or []) if isinstance(r, dict) and now - r.get("ts", 0) <= 30 * 86400]
        if len(h) < 3:
            continue
        peaks = [r.get("peak", 0) for r in h]
        hit = sum(1 for p in peaks if p >= HIT_MCAP_SOL)
        rugs = sum(1 for r in h if r.get("dev_out") and r.get("peak", 0) > 0 and r.get("last", 0) < 0.2 * r["peak"])
        out.append(dict(address=addr, launches=len(h), hit=hit, hit_rate=round(hit / len(h), 3),
                        migrated=sum(1 for r in h if r.get("done")),
                        dev_out=round(sum(1 for r in h if r.get("dev_out")) / len(h), 3), rugs=rugs,
                        best_peak_sol=round(max(peaks), 1), median_peak_sol=round(statistics.median(peaks), 1),
                        last_ts=max(r.get("ts", 0) for r in h)))
    out.sort(key=lambda r: (-r["hit"], -r["hit_rate"]))
    return out[:n]


ENGINE = CopySnipe()


def start(flow, users_dir=None):
    ENGINE.start(flow, users_dir)

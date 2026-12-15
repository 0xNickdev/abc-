"""Lab: выгрузка компактного датасета из /data/learn/samples-*.jsonl.

Каждая строка samples — кандидат (src=mid/flow/gmgn) или покупка лидера (src=copy) с признаками потока
на входе и путём цены после: up{уровень: сек до +x}, dn{уровень: сек до −x}, at{сек: доходность}, hi/lo.
Оставляем первый образец на (src, mint[, wallet]) за окно DEDUP_S (скан повторяет токен каждую минуту —
иначе один токен даст сотни «сделок»). Числовые признаки — плоско: flow.*, flow.5m.*, dex.*, fund.*.

python3 -I lab/extract.py /data/learn out.jsonl.gz   (потоково, память ~константа)
"""
import glob
import gzip
import json
import os
import sys

DEDUP_S = 6 * 3600


def flat(prefix, d, out):
    for k, v in (d or {}).items():
        if isinstance(v, bool):
            out[prefix + k] = int(v)
        elif isinstance(v, (int, float)):
            out[prefix + k] = v
        elif isinstance(v, dict) and k in ("30s", "1m", "5m"):
            flat(prefix + k + ".", v, out)


def row(d):
    r = dict(src=d.get("src"), mint=d.get("mint"), t0=d.get("t0"), wallet=d.get("wallet") or "",
             hi=d.get("hi"), lo=d.get("lo"), up=d.get("up") or {}, dn=d.get("dn") or {}, at=d.get("at") or {},
             horizon=d.get("horizon") or 3600, dead_s=d.get("dead_s"), suspect=int(bool(d.get("suspect"))))
    f = {}
    flat("f.", d.get("flow"), f)
    flat("d.", d.get("dex"), f)
    flat("u.", d.get("fund"), f)
    if d.get("px_ratio") is not None:
        f["px_ratio"] = d["px_ratio"]
    r["x"] = f
    return r


def main(src_dir, out_path):
    last = {}
    n_in = n_out = 0
    files = sorted(glob.glob(os.path.join(src_dir, "samples-*.jsonl")))
    with gzip.open(out_path, "wt") as out:
        for fn in files:
            with open(fn) as fh:
                for line in fh:
                    n_in += 1
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if not d.get("t0") or d.get("hi") is None:
                        continue
                    key = (d.get("src"), d.get("mint"), d.get("wallet") or "")
                    t = d["t0"]
                    if t - last.get(key, -1e18) < DEDUP_S:
                        continue
                    last[key] = t
                    out.write(json.dumps(row(d), separators=(",", ":")) + "\n")
                    n_out += 1
            if len(last) > 2_000_000:
                cut = max(last.values()) - DEDUP_S
                last = {k: v for k, v in last.items() if v >= cut}
    print(f"{len(files)} files, {n_in} samples -> {n_out} rows", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

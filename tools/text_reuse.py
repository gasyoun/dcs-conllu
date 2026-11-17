#!/usr/bin/env python3
"""H6258 — textual reuse over the full DCS-conllu Sanskrit layer.

Shingling + minhash/LSH parallel-passage index, top-100 formulas, and a
quote-vs-template report, after light sandhi normalization.

Usage:
    python tools/text_reuse.py --full

Exit 0 = coverage >= 90% of the .conllu corpus AND the epic canary pair was
found. Exit 2 = INCONCLUSIVE (coverage < 90% or canary miss).

Outputs (committed as evidence):
    data/text_reuse_index.csv            parallel-passage index
    data/text_reuse_formulas_top100.csv  top-100 formulas with frequencies
    data/text_reuse_summary.json         machine-readable run summary
    reports/TEXT_REUSE_<date>.md         coverage, timing, analysis
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import sys
import time
import unicodedata
from collections import defaultdict

import numpy as np

# ---------------------------------------------------------------- parameters
N_GRAM = 5            # word shingle / formula size
N_HASH = 48           # minhash signature length
BANDS = 12            # LSH bands (rows per band = N_HASH // BANDS = 4)
JACCARD_MIN = 0.5     # index threshold
BUCKET_MAX = 50       # larger LSH buckets are templates, not passage pairs
DOC_PAIRS_PER_TYPE = 2000   # cap for exact-duplicate doc-pair fan-out
INDEX_MAX_ROWS = 150_000
FORMULA_TOP = 100
COVERAGE_MIN = 0.90
MASK = (1 << 64) - 1
POLY = 1_000_003

NORM_RE = re.compile(r"[^\w\u0900-\u097f]+", re.UNICODE)


def log(msg: str) -> None:
    print(msg, flush=True)


def normalize(tokens: list[str]) -> tuple[str, ...]:
    """Light sandhi normalization: NFC, case-folded, accent/punct-stripped,
    Devanagari + Latin letters/digits only."""
    joined = unicodedata.normalize("NFC", " ".join(tokens)).lower()
    return tuple(NORM_RE.sub(" ", joined).replace("_", " ").split())


def iter_sentences(path: str):
    """Yield normalized token tuples from one CoNLL-U file."""
    toks: list[str] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("#"):
                continue
            line = line.rstrip("\n")
            if not line:
                if toks:
                    yield normalize(toks)
                    toks = []
                continue
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit():
                toks.append(unicodedata.normalize("NFC", parts[1]))
    if toks:
        yield normalize(toks)


class Corpus:
    """All passages of the corpus, deduplicated to normalized types."""

    def __init__(self) -> None:
        self.type_of: dict[tuple[str, ...], int] = {}
        self.types: list[tuple[str, ...]] = []
        self.occ: list[list[tuple[int, int, int, int]]] = []  # (doc, sent, ts, te)

    def add(self, doc: int, sent: int, ts: int, toks: tuple[str, ...]) -> None:
        uid = self.type_of.get(toks)
        if uid is None:
            uid = len(self.types)
            self.type_of[toks] = uid
            self.types.append(toks)
            self.occ.append([])
        self.occ[uid].append((doc, sent, ts, ts + len(toks)))

    def docs_of(self, uid: int) -> list[int]:
        return sorted({o[0] for o in self.occ[uid]})

    def first_span(self, uid: int, prefer_other_doc: int | None = None
                   ) -> tuple[int, int, int, int]:
        if prefer_other_doc is not None:
            for o in self.occ[uid]:
                if o[0] != prefer_other_doc:
                    return o
        return self.occ[uid][0]


def tok_ids(types: list[tuple[str, ...]]) -> list[list[int]]:
    pool: dict[str, int] = {}
    out: list[list[int]] = []
    for toks in types:
        ids = []
        for t in toks:
            i = pool.get(t)
            if i is None:
                i = len(pool)
                pool[t] = i
            ids.append(i)
        out.append(ids)
    return out


def shingle_hashes(ids: list[int]) -> list[int]:
    """Stable polynomial rolling hashes of word N_GRAMs (FNV over ids if short)."""
    n = len(ids)
    if n < N_GRAM:
        h = 1469598103934665603
        for x in ids:
            h = ((h ^ x) * 1099511628211) & MASK
        return [h]
    p5 = pow(POLY, N_GRAM, 1 << 64)
    h = 0
    for i in range(N_GRAM):
        h = (h * POLY + ids[i]) & MASK
    out = [h]
    for i in range(N_GRAM, n):
        h = (h * POLY + ids[i] - ids[i - N_GRAM] * p5) & MASK
        out.append(h)
    return out


def minhash_signatures(all_hashes: list[list[int]]) -> np.ndarray:
    rng = np.random.default_rng(20261117)
    A = rng.integers(1, (1 << 62), size=N_HASH, dtype=np.uint64) | np.uint64(1)
    B = rng.integers(0, (1 << 62), size=N_HASH, dtype=np.uint64)
    sig = np.empty((len(all_hashes), N_HASH), dtype=np.uint32)
    for i, hs in enumerate(all_hashes):
        h = np.asarray(hs, dtype=np.uint64)
        sig[i] = ((h[:, None] * A + B) & np.uint64(MASK)).min(axis=0) & np.uint64(0xFFFFFFFF)
    return sig


def jaccard(a: set[int], b: set[int]) -> float:
    if not a and not b:
        return 1.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / (len(a) + len(b) - inter)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="run over the full DCS corpus")
    ap.add_argument("--limit", type=int, default=0, help="debug: cap file count")
    args = ap.parse_args()

    t_start = time.time()
    files = sorted(glob.glob("files/**/*.conllu", recursive=True))
    if args.limit:
        files = files[: args.limit]
    total_files = len(files)
    log(f"[1/6] corpus: {total_files} .conllu files")

    # ---------------------------------------------------------- 1. parse
    t_parse = time.time()
    corpus = Corpus()
    docs: list[str] = []
    failed: list[str] = []
    n_sent = 0
    n_tok = 0
    for fi, path0 in enumerate(files):
        path = path0.replace(os.sep, "/")  # keep corpus paths POSIX-style in outputs
        doc = len(docs)
        got = 0
        try:
            sent = 0
            ts = 0
            for toks in iter_sentences(path):
                corpus.add(doc, sent, ts, toks)
                ts += len(toks)
                sent += 1
                got += 1
                n_sent += 1
                n_tok += len(toks)
            docs.append(path)
            if got == 0:
                failed.append(path)
        except Exception as exc:  # unreadable / undecodable file
            docs.append(path)
            failed.append(path)
            log(f"    parse failed: {path}: {exc}")
        if (fi + 1) % 2000 == 0:
            log(f"    {fi + 1}/{total_files} files, {n_sent} sentences, "
                f"{time.time() - t_parse:.0f}s")
    parse_s = time.time() - t_parse
    parsed_ok = total_files - len(failed)
    coverage = parsed_ok / total_files if total_files else 0.0
    log(f"[1/6] parsed {parsed_ok}/{total_files} files (coverage {coverage:.1%}), "
        f"{n_sent} sentences, {n_tok} tokens, {len(corpus.types)} unique passages "
        f"({parse_s:.0f}s)")

    # --------------------------------------------------- 2. shingles + minhash
    t0 = time.time()
    ids = tok_ids(corpus.types)
    shg = [shingle_hashes(x) for x in ids]
    shg_sets = [set(x) for x in shg]
    sig = minhash_signatures(shg)
    log(f"[2/6] shingles + minhash({N_HASH}) over {len(corpus.types)} types "
        f"({time.time() - t0:.0f}s)")

    # ------------------------------------------------------------- 3. LSH
    t0 = time.time()
    rows_per_band = N_HASH // BANDS
    buckets: dict[bytes, list[int]] = defaultdict(list)
    for uid in range(len(corpus.types)):
        s = sig[uid]
        for b in range(BANDS):
            key = b.to_bytes(2, "little") + s[b * rows_per_band:(b + 1) * rows_per_band].tobytes()
            buckets[key].append(uid)
    n_buckets = len(buckets)
    big_buckets = sum(1 for v in buckets.values() if len(v) > BUCKET_MAX)
    cand: set[tuple[int, int]] = set()
    n_pairs_skipped = 0
    overflow = False
    for members in buckets.values():
        m = len(members)
        if m > BUCKET_MAX:
            n_pairs_skipped += m * (m - 1) // 2
            continue
        for i in range(m):
            for j in range(i + 1, m):
                cand.add((members[i], members[j]))
                if len(cand) > 3_000_000:
                    overflow = True
                    break
            if overflow:
                break
        if overflow:
            break
    log(f"[3/6] LSH: {n_buckets} buckets ({big_buckets} oversized=templates), "
        f"{len(cand)} candidate type-pairs, {n_pairs_skipped} pairs skipped in "
        f"oversized buckets ({time.time() - t0:.0f}s)")

    # ------------------------------------------- 4. score pairs + exact reuse
    t0 = time.time()
    rows_out: list[tuple] = []

    # 4a. exact reuse: one row per (type, cross-doc pair)
    n_exact_capped = 0
    for uid in range(len(corpus.types)):
        docs_of = corpus.docs_of(uid)
        if len(docs_of) < 2:
            continue
        emitted = 0
        for ai in range(len(docs_of)):
            for bi in range(ai + 1, len(docs_of)):
                if emitted >= DOC_PAIRS_PER_TYPE:
                    n_exact_capped += 1
                    break
                da, db = docs_of[ai], docs_of[bi]
                sa = corpus.first_span(uid, prefer_other_doc=db)
                sb = corpus.first_span(uid, prefer_other_doc=da)
                rows_out.append((docs[da], (sa[1], sa[2], sa[3]),
                                 docs[db], (sb[1], sb[2], sb[3]),
                                 1.0, len(corpus.types[uid]), "exact"))
                emitted += 1

    # 4b. near-duplicate candidate pairs
    near_kept = 0
    for (i, j) in cand:
        jac = jaccard(shg_sets[i], shg_sets[j])
        if jac < JACCARD_MIN:
            continue
        near_kept += 1
        da = corpus.first_span(i)
        db = corpus.first_span(j, prefer_other_doc=da[0])
        nt = min(len(corpus.types[i]), len(corpus.types[j]))
        rows_out.append((docs[da[0]], (da[1], da[2], da[3]),
                         docs[db[0]], (db[1], db[2], db[3]),
                         round(jac, 4), nt, "near"))
    log(f"[4/6] exact rows={sum(1 for r in rows_out if r[6] == 'exact')} "
        f"(capped groups={n_exact_capped}), near kept={near_kept} "
        f"at jaccard>={JACCARD_MIN} ({time.time() - t0:.0f}s)")

    # ------------------------------------------------------------ 5. index CSV
    t0 = time.time()
    rows_out.sort(key=lambda r: (-r[4], r[0], r[2]))
    truncated = max(0, len(rows_out) - INDEX_MAX_ROWS)
    rows_out = rows_out[:INDEX_MAX_ROWS]
    os.makedirs("data", exist_ok=True)
    idx_path = "data/text_reuse_index.csv"
    with open(idx_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["doc_a", "sent_a", "tok_a_start", "tok_a_end",
                    "doc_b", "sent_b", "tok_b_start", "tok_b_end",
                    "score", "n_tokens", "kind"])
        for da, sa, db, sb, score, nt, kind in rows_out:
            w.writerow([da, sa[0], sa[1], sa[2], db, sb[0], sb[1], sb[2],
                        score, nt, kind])
    log(f"[5/6] index: {idx_path} rows={len(rows_out)} truncated={truncated} "
        f"({time.time() - t0:.0f}s)")

    # -------------------------------------------------- 6. top-100 formulas
    t0 = time.time()
    freq: dict[int, int] = defaultdict(int)
    # formulas from unique passage types weighted by corpus occurrence count
    for uid, hs in enumerate(shg):
        w = len(corpus.occ[uid])
        for h in hs:
            freq[h] += w
    top = sorted(freq.items(), key=lambda kv: -kv[1])[:FORMULA_TOP]
    top_set = {h for h, _ in top}
    # recover formula text + distinct works for the top hashes
    text_of: dict[int, tuple[str, ...]] = {}
    works_of: dict[int, set[str]] = defaultdict(set)
    example_of: dict[int, str] = {}
    for uid, hs in enumerate(shg):
        toks = corpus.types[uid]
        if len(toks) < N_GRAM:
            if hs and hs[0] in top_set:
                if hs[0] not in text_of:
                    text_of[hs[0]] = toks
                    example_of[hs[0]] = docs[corpus.occ[uid][0][0]]
                for di in corpus.docs_of(uid):
                    works_of[hs[0]].add(docs[di])
                continue
        touched = False
        for pos, h in enumerate(hs):
            if h in top_set:
                if h not in text_of:
                    text_of[h] = toks[pos:pos + N_GRAM]
                    example_of[h] = docs[corpus.occ[uid][0][0]]
                touched = True
        if touched:
            for h in hs:
                if h in top_set:
                    for di in corpus.docs_of(uid):
                        works_of[h].add(docs[di])
    os.makedirs("data", exist_ok=True)
    f_path = "data/text_reuse_formulas_top100.csv"
    with open(f_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["rank", "formula", "freq", "n_tokens", "n_files", "kind"])
        for rank, (h, cnt) in enumerate(top, 1):
            toks = text_of.get(h, ())
            kind = "template" if len(toks) == N_GRAM else "short-passage"
            w.writerow([rank, " ".join(toks), cnt, len(toks),
                        len(works_of.get(h, ())), kind])
    log(f"[6/6] formulas: {f_path} top={len(top)} ({time.time() - t0:.0f}s)")

    # --------------------------------------------------------------- canary
    canary_hit = None
    for da, sa, db, sb, score, nt, kind in rows_out:
        if (da.startswith("files/Mahābhārata") and db.startswith("files/Rāmāyaṇa")) or \
           (db.startswith("files/Mahābhārata") and da.startswith("files/Rāmāyaṇa")):
            canary_hit = {"doc_a": da, "doc_b": db, "score": score, "n_tokens": nt}
            break
    canary_ok = canary_hit is not None
    log(f"canary (Mahābhārata↔Rāmāyaṇa epic parallel): "
        f"{'FOUND' if canary_ok else 'MISSING'} {canary_hit or ''}")

    elapsed = time.time() - t_start
    ok = coverage >= COVERAGE_MIN and canary_ok
    log(f"RESULT coverage={coverage:.1%} elapsed={elapsed:.0f}s -> "
        f"{'PASS' if ok else 'INCONCLUSIVE'}")

    summary = {
        "total_files": total_files, "parsed_ok": parsed_ok, "failed": failed,
        "coverage": coverage, "sentences": n_sent, "tokens": n_tok,
        "unique_passages": len(corpus.types), "buckets": n_buckets,
        "big_buckets": big_buckets, "candidate_pairs": len(cand),
        "pairs_skipped_oversized": n_pairs_skipped,
        "exact_rows": sum(1 for r in rows_out if r[6] == "exact"),
        "near_rows": sum(1 for r in rows_out if r[6] == "near"),
        "index_rows": len(rows_out), "truncated": truncated,
        "elapsed_s": round(elapsed, 1), "parse_s": round(parse_s, 1),
        "canary": canary_hit, "canary_ok": canary_ok,
        "top_formulas": [
            {"rank": r, "formula": " ".join(text_of.get(h, ())),
             "freq": c, "n_files": len(works_of.get(h, ()))}
            for r, (h, c) in enumerate(top, 1)
        ],
        "params": {"n_gram": N_GRAM, "n_hash": N_HASH, "bands": BANDS,
                   "rows_per_band": N_HASH // BANDS, "jaccard_min": JACCARD_MIN,
                   "bucket_max": BUCKET_MAX, "coverage_min": COVERAGE_MIN},
        "pass": ok,
    }
    with open("data/text_reuse_summary.json", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())

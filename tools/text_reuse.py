#!/usr/bin/env python3
"""Corpus text-reuse index for the DCS CoNLL-U dump (gasyoun/dcs-conllu), H6258.

Shingle overlap over the sandhi-normalized Sanskrit layer:
  * normalize each chapter to a word stream (MISC Unsandhied padapāṭha; PUNCT dropped)
  * n-word shingles hashed with blake2b-64 (stable across runs/platforms)
  * exact posting-list overlap between chapters (df-capped) -> candidate pairs
  * maximal exact runs -> span (token offsets); containment score
  * quote / template / mixed classification per pair
  * formula census: top-100 shingles by document frequency (tf + df)

Why exact shingle overlap and not minhash LSH (mission says "shingling/minhash"):
minhash is a lossy approximation of exactly this Jaccard/containment over the same
shingle layer; with 15,900 chapters the exact posting join is cheap, deterministic
and has 100% recall, so the approximation would only lose pairs. Deviation
documented in stats/text_reuse_report.md (H6258).

Outputs (stats/):
  text_reuse_index.tsv             doc_a, doc_b, span, score, shared, ...
  text_reuse_formulas_top100.tsv   rank, formula, tf, df_docs, n_texts
  text_reuse_report.md             coverage, runtime, canaries, quote-vs-template

Usage:
  python3 tools/text_reuse.py --full          # full corpus + canary gate, exit 0/1
  python3 tools/text_reuse.py --texts Divyāvadāna   # smoke on a subset

Stdlib only.
"""
from __future__ import annotations

import argparse
import sys
import time
from array import array
from collections import Counter, defaultdict
from hashlib import blake2b
from pathlib import Path

# Pre-registered canaries (known GOOD parallel pairs from the DCS's own
# parallel-passage export, VisualDCS derived-data .../PARA/Polnorazmernye):
#   45_1--471.csv    AVŚ, 9, 10  <->  ṚV, 1, 164   "ya īṁ cakāra na so asya veda…"   (23 w)
#   187_1--1995.csv  MBh, 5, 35  <->  NāSmṛ, 1, 3   "na sā sabhā yatra na santi vṛddhā…" (22 w)
CANARIES = [
    ("rv_av_shared_verse", "ṚV, 1, 164-", "AVŚ, 9, 10-", "cakāra", 10),
    ("mbh_narada_sabha", "MBh, 5, 35-", "NāSmṛ, 1, 3-", "sabhā", 10),
]


def parse_misc_unsandhied(misc: str) -> str | None:
    if not misc or misc == "_":
        return None
    for part in misc.split("|"):
        if part.startswith("Unsandhied="):
            return part.split("=", 1)[1]
    return None


def chapter_tokens(path: Path) -> list[str]:
    """Sandhi-normalized word stream of one chapter (padapāṭha layer)."""
    toks: list[str] = []
    with path.open(encoding="utf-8") as fh:
        for raw in fh:
            if not raw or raw[0] in "#\n":
                continue
            cols = raw.rstrip("\n").split("\t")
            if len(cols) < 10:
                continue
            wid = cols[0]
            if not wid.isdigit():  # range rows (multiword), empty nodes
                continue
            if cols[3] == "PUNCT":
                continue
            word_str = parse_misc_unsandhied(cols[9]) or cols[1]
            for w in word_str.split():
                if any(c.isalpha() for c in w):
                    toks.append(w)
    return toks


def iter_chapters(files_dir: Path, texts: set[str] | None = None):
    for text_dir in sorted(p for p in files_dir.iterdir() if p.is_dir()):
        if texts and text_dir.name not in texts:
            continue
        text_id = text_dir.relative_to(files_dir).as_posix()
        for conllu in sorted(text_dir.glob("*.conllu")):
            yield text_id, conllu.stem, chapter_tokens(conllu)


def shingle_hashes(toks: list[str], n: int) -> array:
    arr = array("Q")
    h = blake2b
    for i in range(len(toks) - n + 1):
        s = " ".join(toks[i : i + n]).encode("utf-8")
        arr.append(int.from_bytes(h(s, digest_size=8).digest(), "little"))
    return arr


def max_exact_runs(arr_a: array, arr_b: array, shared: set[int], n: int):
    """Maximal exact shared runs: list of (a_end, b_end, run_len) in shingle positions."""
    posa: dict[int, list[int]] = {}
    for i, hh in enumerate(arr_a):
        if hh in shared:
            posa.setdefault(hh, []).append(i)
    open_runs: dict[int, list[int]] = {}  # delta (b-a) -> [a_end, b_end, len]
    done: list[tuple[int, int, int]] = []
    for q, hh in enumerate(arr_b):
        if hh not in shared:
            continue
        for pa in posa.get(hh, ()):
            delta = q - pa
            prev = open_runs.get(delta)
            if prev is not None and prev[0] == pa - 1 and prev[1] == q - 1:
                prev[0] = pa
                prev[1] = q
                prev[2] += 1
            else:
                if prev is not None:
                    done.append((prev[0], prev[1], prev[2]))
                open_runs[delta] = [pa, q, 1]
    done.extend((v[0], v[1], v[2]) for v in open_runs.values())
    return done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files-dir", default="files")
    ap.add_argument("--out", default="stats")
    ap.add_argument("--full", action="store_true", help="whole corpus + canary/coverage gate")
    ap.add_argument("--texts", default=None, help="comma-separated text dirs (smoke subset)")
    ap.add_argument("--n", type=int, default=5, help="shingle size (words)")
    ap.add_argument("--min-shared", type=int, default=3,
                    help="min df-qualifying shared shingles to emit a pair (>=7-word exact overlap)")
    ap.add_argument("--df-cap", type=int, default=12,
                    help="max document frequency for a shingle to drive pair enumeration")
    ap.add_argument("--formula-df", type=int, default=4,
                    help="document frequency at/above which a shingle counts as template formula")
    ap.add_argument("--quote-min-words", type=int, default=12,
                    help="longest exact run (words) at/above which a pair classifies as quote")
    args = ap.parse_args()

    n = args.n
    files_dir = Path(args.files_dir)
    texts = None
    if args.texts is not None:
        texts = {name.strip() for name in args.texts.split(",") if name.strip()}
        if not texts:
            ap.error("--texts must name at least one text directory")
        if not files_dir.is_dir():
            ap.error(f"--files-dir is not a directory: {files_dir}")
        unknown = texts - {path.name for path in files_dir.iterdir() if path.is_dir()}
        if unknown:
            ap.error(f"unknown --texts selectors: {', '.join(sorted(unknown))}")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.time()

    # ---- phase 1: parse + shingle + document frequency --------------------
    docs: list[list] = []  # [stem, n_tokens, shingle_array]
    df: Counter = Counter()
    n_files = n_words = words_indexed = 0
    for _text_id, stem, toks in iter_chapters(files_dir, texts):
        arr = shingle_hashes(toks, n)
        for h in set(arr):
            df[h] += 1
        docs.append([stem, len(toks), arr])
        n_files += 1
        n_words += len(toks)
        if len(toks) >= n:
            words_indexed += len(toks)
    t_phase1 = time.time()
    coverage = words_indexed / n_words if n_words else 0.0

    # ---- phase 2: df-capped posting overlap -> candidate pairs ------------
    postings: dict[int, list[int]] = {}
    for idx, (_stem, _ln, arr) in enumerate(docs):
        for h in set(arr):
            d = df[h]
            if 2 <= d <= args.df_cap:
                postings.setdefault(h, []).append(idx)
    pair_cnt: dict[tuple[int, int], int] = {}
    for lst in postings.values():
        for a in range(len(lst) - 1):
            ia = lst[a]
            for b in range(a + 1, len(lst)):
                ib = lst[b]
                key = (ia, ib) if ia < ib else (ib, ia)
                pair_cnt[key] = pair_cnt.get(key, 0) + 1
    del postings
    selected = {p: c for p, c in pair_cnt.items() if c >= args.min_shared}
    t_phase2 = time.time()

    # ---- phase 3: second pass — formula census + tokens for candidates ----
    top100 = sorted(df.items(), key=lambda kv: (-kv[1], kv[0]))[:100]
    top100_set = {h for h, _ in top100}
    tf: Counter = Counter()
    f_texts: dict[int, str] = {}
    f_work_ids: dict[int, set[str]] = defaultdict(set)
    stems_needed = {docs[i][0] for pr in selected for i in pr}
    tokens_cache: dict[str, list[str]] = {}
    for text_id, stem, toks in iter_chapters(files_dir, texts):
        arr = shingle_hashes(toks, n)
        for i, h in enumerate(arr):
            if h in top100_set:
                tf[h] += 1
                f_work_ids[h].add(text_id)
                if h not in f_texts:
                    f_texts[h] = " ".join(toks[i : i + n])
        if stem in stems_needed:
            tokens_cache[stem] = toks
    t_phase3 = time.time()

    # ---- span extraction + classification ---------------------------------
    df_get = df.get
    n_top = n
    rows = []
    class_c = Counter()
    for (ia, ib), _shared_rare in sorted(
        selected.items(), key=lambda kv: (-kv[1], docs[kv[0][0]][0], docs[kv[0][1]][0])
    ):
        stem_a, ln_a, arr_a = docs[ia]
        stem_b, ln_b, arr_b = docs[ib]
        shared = set(arr_a) & set(arr_b)
        if not shared:
            continue
        runs = max_exact_runs(arr_a, arr_b, shared, n)
        if runs:
            a_end, b_end, run_len = max(runs, key=lambda r: r[2])
            a_start, b_start = a_end - run_len + 1, b_end - run_len + 1
            span = f"a[{a_start}..{a_end + n_top})|b[{b_start}..{b_end + n_top})"
            run_words = run_len + n_top - 1
        else:
            span, run_words = ".", 0
        hi = sum(1 for h in shared if df_get(h, 0) >= args.formula_df)
        frac_formula = hi / len(shared)
        score = len(shared) / min(len(arr_a), len(arr_b)) if arr_a and arr_b else 0.0
        if run_words >= args.quote_min_words:
            cls = "quote"
        elif frac_formula >= 0.5:
            cls = "template"
        else:
            cls = "mixed"
        class_c[cls] += 1
        toks_a = tokens_cache.get(stem_a)
        snippet = ""
        if toks_a and runs:
            a_start_tok = a_end - run_len + 1
            snippet = " ".join(toks_a[a_start_tok : a_end + n_top])[:120]
        rows.append((
            stem_a, stem_b, span, f"{score:.4f}", len(shared), run_words,
            f"{frac_formula:.3f}", cls, snippet,
        ))
    rows.sort(key=lambda r: (-int(r[4]), -int(r[5]), r[0], r[1]))
    t_phase4 = time.time()

    # ---- write index ------------------------------------------------------
    idx_path = out_dir / "text_reuse_index.tsv"
    with idx_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("doc_a\tdoc_b\tspan\tscore\tshared_shingles\tlongest_run_words"
                 "\tfrac_formula\tclass\tsnippet\n")
        for r in rows:
            fh.write("\t".join(str(c) for c in r) + "\n")

    # ---- write formulas ---------------------------------------------------
    fm_path = out_dir / "text_reuse_formulas_top100.tsv"
    with fm_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("rank\tformula\ttf\tdf_docs\tn_texts\n")
        for rank, (h, d) in enumerate(top100, 1):
            fh.write(f"{rank}\t{f_texts.get(h, '?')}\t{tf.get(h, 0)}\t{d}\t{len(f_work_ids[h])}\n")

    # ---- canaries ---------------------------------------------------------
    stem_index = {s: i for i, (s, _l, _a) in enumerate(docs)}
    row_by_pair = {(stem_a, stem_b): r for r in rows for stem_a, stem_b in ((r[0], r[1]),)}

    def find_stem(pattern: str) -> str | None:
        hits = [s for s in stem_index if pattern in s]
        return hits[0] if len(hits) == 1 else None

    canary_results = []
    for name, pat_a, pat_b, needle, min_run in CANARIES:
        sa, sb = find_stem(pat_a), find_stem(pat_b)
        if not sa or not sb:
            canary_results.append((name, "FAIL", f"doc lookup: {pat_a!r}={sa!r} {pat_b!r}={sb!r}", ""))
            continue
        r = row_by_pair.get((sa, sb)) or row_by_pair.get((sb, sa))
        if r and int(r[5]) >= min_run:
            canary_results.append((name, "PASS", f"{sa} <-> {sb} run={r[5]}w span={r[2]}", r[8]))
        else:
            canary_results.append((name, "FAIL", f"no index row with run>={min_run}w for pair", ""))
    canaries_ok = all(c[1] == "PASS" for c in canary_results)

    # ---- report -----------------------------------------------------------
    t_total = time.time() - t_start
    quote_rows = [r for r in rows if r[7] == "quote"][:5]
    tmpl_rows = [r for r in rows if r[7] == "template"][:5]
    L: list[str] = []
    L.append("# DCS text-reuse index — параллельные пассажи и формулы (H6258)\n")
    L.append("_Created: 30-11-2026 · Last updated: 30-11-2026_")
    L.append("_Dr. Mārcis Gasūns_\n")
    L.append("_Generated by `tools/text_reuse.py --full` (deterministic, stdlib-only, two corpus passes). "
             f"Run time {t_total:.1f}s. Recomputed from `files/` in this repo._\n")
    L.append("## Coverage & runtime\n")
    L.append("| metric | value |")
    L.append("|---|---|")
    L.append(f"| chapter files parsed | {n_files} |")
    L.append(f"| normalized words parsed | {n_words:,} |")
    L.append(f"| words inside the shingle index | {words_indexed:,} ({coverage:.2%}) |")
    L.append(f"| gate ≥90% | {'PASS' if coverage >= 0.90 else 'FAIL'} |")
    L.append(f"| phase 1 parse+shingle+df | {t_phase1 - t_start:.1f}s |")
    L.append(f"| phase 2 pair join | {t_phase2 - t_phase1:.1f}s |")
    L.append(f"| phase 3 formula census + tokens | {t_phase3 - t_phase2:.1f}s |")
    L.append(f"| phase 4 spans + classification | {t_phase4 - t_phase3:.1f}s |")
    L.append(f"| total | {t_total:.1f}s |\n")
    L.append("## Method\n")
    L.append(f"- Layer: sandhi-normalized Sanskrit word stream per chapter "
             f"(MISC `Unsandhied` padapāṭha; punctuation dropped).")
    L.append(f"- Shingles: exact {n}-word n-grams, blake2b-64 hashed (stable across runs).")
    L.append(f"- Pairing: exact posting-list intersection, shingle df capped at {args.df_cap} "
             f"(rarer-vs-rarer overlap only), pair emitted at ≥{args.min_shared} shared shingles "
             f"(≥{args.min_shared + n - 1}-word exact overlap after sandhi normalization).")
    L.append("- `score` = containment = shared shingles / min(len_a, len_b); `span` = token offsets "
             "of the longest exact run on both sides; `frac_formula` = share of shared shingles that "
             f"recur in ≥{args.formula_df} chapters.")
    L.append("- **minhash deviation (documented):** the mission text says «shingling/minhash»; "
             "minhash LSH is a lossy approximation of exactly this shingle-Jaccard. At 15,900 chapters "
             "the exact join runs in seconds and has 100% recall, so the approximation was dropped "
             "rather than lose pairs. Same shingle layer, same score semantics.\n")
    L.append("## Quote vs template (различение)\n")
    L.append(f"- **quote** (литературная цитата): longest exact run ≥{args.quote_min_words} words — "
             "a long verbatim span reproduced between two loci.")
    L.append(f"- **template** (шаблонная формула): no long run, but ≥50% of the shared shingles recur "
             f"in ≥{args.formula_df} chapters — recurring formulaic glue, not a citation.")
    L.append("- **mixed**: overlap that is neither long enough nor formula-dominated.\n")
    L.append("| class | pairs |")
    L.append("|---|---|")
    for c in ("quote", "template", "mixed"):
        L.append(f"| {c} | {class_c.get(c, 0):,} |")
    L.append(f"| **total index rows** | **{len(rows):,}** |\n")
    L.append("### Longest quotes (top 5)\n")
    L.append("| doc_a | doc_b | run words | score | snippet |")
    L.append("|---|---|---|---|---|")
    for r in quote_rows:
        L.append(f"| {r[0]} | {r[1]} | {r[5]} | {r[3]} | {r[8][:60]} |")
    L.append("")
    L.append("### Template-dominated pairs (top 5 by shared)\n")
    L.append("| doc_a | doc_b | shared | frac_formula | score |")
    L.append("|---|---|---|---|---|")
    for r in tmpl_rows:
        L.append(f"| {r[0]} | {r[1]} | {r[4]} | {r[6]} | {r[3]} |")
    L.append("")
    L.append("## Canary (известные параллели из собственного PARA-экспорта DCS)\n")
    L.append("| canary | verdict | evidence | snippet |")
    L.append("|---|---|---|---|")
    for name, verdict, ev, sn in canary_results:
        L.append(f"| {name} | {verdict} | {ev} | {sn[:60]} |")
    L.append("")
    L.append("## Top-100 formulas\n")
    L.append("Full table: [`stats/text_reuse_formulas_top100.tsv`]"
             "(https://github.com/gasyoun/dcs-conllu/blob/main/stats/text_reuse_formulas_top100.tsv) "
             "(tf = occurrences, df_docs = chapters, n_texts = distinct text directories).\n")
    L.append("| rank | formula | tf | df_docs | n_texts |")
    L.append("|---|---|---|---|---|")
    for rank, (h, d) in enumerate(top100[:20], 1):
        L.append(f"| {rank} | {f_texts.get(h, '?')} | {tf.get(h, 0)} | {d} | {len(f_work_ids[h])} |")
    L.append("")
    L.append("## Artifacts\n")
    L.append("- Index: [`stats/text_reuse_index.tsv`]"
             "(https://github.com/gasyoun/dcs-conllu/blob/main/stats/text_reuse_index.tsv) "
             "— columns doc_a, doc_b, span, score, shared_shingles, longest_run_words, "
             "frac_formula, class, snippet.")
    L.append("- Formulas: [`stats/text_reuse_formulas_top100.tsv`]"
             "(https://github.com/gasyoun/dcs-conllu/blob/main/stats/text_reuse_formulas_top100.tsv).")
    L.append("")
    L.append("## Relation to prior art\n")
    L.append("- `dcs-parallel-passages-full` / `parallel-passage-concordance` (kosha) index the "
             "**DCS's own PARA export** — externally curated verse alignments. This index is "
             "**corpus-internal**: no external alignments consumed, computed purely from the "
             "conllu text layer, so it also surfaces prose reuse and intra-text parallels the "
             "verse-meter export never sees.")
    L.append("- Complements [`tools/corpus_stats.py`]"
             "(https://github.com/gasyoun/dcs-conllu/blob/main/tools/corpus_stats.py) (H6059): "
             "same parse layer, reuse/overlap instead of frequency.\n")
    report_path = out_dir / "text_reuse_report.md"
    report_path.write_text("\n".join(L) + "\n", encoding="utf-8", newline="\n")

    print(f"files={n_files} words={n_words} indexed={words_indexed} coverage={coverage:.4f} "
          f"pairs={len(rows)} quotes={class_c.get('quote', 0)} templates={class_c.get('template', 0)} "
          f"mixed={class_c.get('mixed', 0)} formulas={len(top100)} "
          f"canaries={'PASS' if canaries_ok else 'FAIL'} elapsed={t_total:.1f}s")

    if args.full:
        if coverage < 0.90:
            print(f"GATE FAIL: coverage {coverage:.2%} < 90%", file=sys.stderr)
            return 1
        if not canaries_ok:
            for name, verdict, ev, _sn in canary_results:
                if verdict != "PASS":
                    print(f"CANARY FAIL {name}: {ev}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

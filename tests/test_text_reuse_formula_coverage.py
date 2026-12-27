"""Check formula coverage by work using only invented CoNLL-U chapters."""
import csv
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "tools" / "text_reuse.py"
CHAPTERS = {
    "Work_A/chapter_one.conllu": "vek soa vek soa dual same",
    "Work_A/chapter_two.conllu": "vek soa dual same",
    "Work_B/chapter_three.conllu": "vek soa solo other",
}


def conllu(words):
    return "".join(
        f"{i}\t{word}\t{word}\tNOUN\t_\t_\t0\troot\t_\t_\n"
        for i, word in enumerate(words.split(), 1)
    ) + "\n"


class TextReuseFormulaCoverageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        files = root / "invented"
        self.out = root / "stats"
        for rel, words in CHAPTERS.items():
            path = files / rel
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(conllu(words), encoding="utf-8")
        run = subprocess.run([
            sys.executable, str(CLI), "--files-dir", str(files),
            "--texts", "Work_A,Work_B", "--out", str(self.out),
            "--n", "2", "--min-shared", "1", "--formula-df", "2", "--quote-min-words", "4",
        ], cwd=root, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.formulas = {row["formula"]: row for row in self.tsv("text_reuse_formulas_top100.tsv")}

    def tsv(self, name):
        with (self.out / name).open(encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream, delimiter="\t"))

    def test_formula_coverage_distinguishes_chapters_from_works(self):
        self.assertEqual(
            {formula: self.formulas[formula]["n_texts"]
             for formula in ("vek soa", "dual same", "solo other")},
            {"vek soa": "2", "dual same": "1", "solo other": "1"},
        )

    def test_report_uses_the_same_work_count(self):
        report = (self.out / "text_reuse_report.md").read_text(encoding="utf-8")
        self.assertIn("| vek soa | 4 | 3 | 2 |", report)
        self.assertIn("| dual same | 2 | 2 | 1 |", report)

    def test_occurrences_chapter_frequency_and_pair_classification(self):
        self.assertEqual(
            {formula: (self.formulas[formula]["tf"], self.formulas[formula]["df_docs"])
             for formula in ("vek soa", "dual same", "solo other")},
            {"vek soa": ("4", "3"), "dual same": ("2", "2"), "solo other": ("1", "1")},
        )
        pairs = {(r["doc_a"], r["doc_b"]): (r["class"], r["longest_run_words"])
                 for r in self.tsv("text_reuse_index.tsv")}
        self.assertEqual(pairs, {
            ("chapter_one", "chapter_two"): ("quote", "4"),
            ("chapter_one", "chapter_three"): ("template", "2"),
            ("chapter_two", "chapter_three"): ("template", "2"),
        })

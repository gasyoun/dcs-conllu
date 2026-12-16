"""Smoke selector validation with invented CoNLL-U chapters, not the DCS dump."""

import csv
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "text_reuse.py"
TOKENS = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta")


class TextReuseSelectionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="text-reuse-fixture-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.files = self.root / "files"
        self.out = self.root / "stats"
        for text, chapter in (("fixture-alpha", "alpha-one"), ("fixture-beta", "beta-one")):
            page = self.files / text / f"{chapter}.conllu"
            page.parent.mkdir(parents=True)
            rows = [f"# sent_id = {chapter}"]
            for i, token in enumerate(TOKENS, 1):
                head, relation = ("0", "root") if i == 1 else ("1", "dep")
                rows.append("\t".join((str(i), token, token, "NOUN", "_", "_",
                                       head, relation, "_", "_")))
            page.write_text("\n".join(rows) + "\n\n", encoding="utf-8")

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--files-dir", str(self.files),
             "--out", str(self.out), *args],
            cwd=self.root, capture_output=True, text=True, timeout=15, check=False,
        )

    def test_known_directories_still_generate_the_smoke_index(self):
        result = self.run_cli("--texts", "fixture-alpha, fixture-beta")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("files=2 words=16", result.stdout)
        path = self.out / "text_reuse_index.tsv"
        with path.open(encoding="utf-8", newline="") as handle:
            pairs = {(r["doc_a"], r["doc_b"]) for r in csv.DictReader(handle, delimiter="\t")}
        self.assertEqual(pairs, {("alpha-one", "beta-one")})

    def test_unknown_selector_cannot_replace_an_existing_index(self):
        self.out.mkdir()
        index = self.out / "text_reuse_index.tsv"
        original = b"previous\tindex\r\nfixture\tpair\r\n"
        for selection in ("fixture-typo", "fixture-alpha,fixture-typo"):
            with self.subTest(selection=selection):
                index.write_bytes(original)
                result = self.run_cli("--texts", selection)
                self.assertEqual(index.read_bytes(), original)
                self.assertEqual({p.name for p in self.out.iterdir()}, {index.name})
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("unknown --texts selectors: fixture-typo", result.stderr)

    def test_invalid_selection_does_not_create_an_output_directory(self):
        for selection, diagnostic in (
            ("fixture-typo", "unknown --texts selectors: fixture-typo"),
            (" , ", "--texts must name at least one text directory"),
        ):
            with self.subTest(selection=selection):
                result = self.run_cli("--texts", selection)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn(diagnostic, result.stderr)
                self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()

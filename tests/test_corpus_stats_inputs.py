"""Offline corpus stats regression on two invented CoNLL-U chapters."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "corpus_stats.py"
ARTIFACTS = {
    "lemma_freq_full.tsv",
    "upos_xpos_distribution.tsv",
    "feats_distribution.tsv",
    "sandhi_junctions.tsv",
    "text_distribution.tsv",
    "summary.md",
}


class CorpusStatsInputTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="corpus-stats-fixture-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.files = self.root / "files"
        self.one = self.files / "fixture-alpha" / "one.conllu"
        two = self.files / "fixture-beta" / "two.conllu"
        for chapter in (self.one, two):
            chapter.parent.mkdir(parents=True)

        def write(chapter, rows):
            chapter.write_text("\n".join(
                "\t".join(row) if isinstance(row, tuple) else row for row in rows
            ) + "\n\n", encoding="utf-8")

        def word(i, name, head, relation, misc="_"):
            return (str(i), name, name, "NOUN", "_", "Case=Nom", str(head), relation, "_", misc)

        write(self.one, [
            "# sent_id = fixture-alpha-1",
            ("1-2", "alphabeta", "_", "_", "_", "_", "_", "_", "_", "_"),
            word(1, "alpha", 0, "root", "Unsandhied=alpha"),
            word(2, "beta", 1, "dep", "Unsandhied=beta"),
            word(3, "gamma", 1, "dep"),
        ])
        write(two, ["# sent_id = fixture-beta-1", word(1, "delta", 0, "root")])

    def run_cli(self, *options):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, options)],
            cwd=self.root, text=True, capture_output=True, check=False, timeout=15,
        )

    def test_default_paths_still_count_two_chapters(self):
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("files=2 sentences=2 words=4 tokens=3 sandhi_groups=1 junctions=1", result.stdout)
        self.assertEqual({p.name for p in (self.root / "stats").iterdir()}, ARTIFACTS)

    def test_wrong_root_preserves_existing_report_bytes(self):
        out = self.root / "stats"
        out.mkdir()
        index = out / "lemma_freq_full.tsv"
        marker = b"previous\tlemma\r\n"
        index.write_bytes(marker)
        result = self.run_cli("--files-dir", self.one.parent)
        self.assertEqual(index.read_bytes(), marker)
        self.assertEqual({p.name for p in out.iterdir()}, {index.name})
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("no .conllu chapters found", result.stderr)

    def test_missing_or_wordless_input_does_not_create_outputs(self):
        out = self.root / "not-created"
        wordless = self.root / "no-words" / "fixture-only" / "empty.conllu"
        wordless.parent.mkdir(parents=True)
        wordless.write_text("# sent_id = fixture-empty\n\n", encoding="utf-8")
        for files, message in (
            (self.root / "absent", "not a directory"),
            (wordless.parent.parent, "no CoNLL-U word rows found"),
        ):
            with self.subTest(files=files):
                result = self.run_cli("--files-dir", files, "--out", out)
                self.assertFalse(out.exists())
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()

"""
Security regression tests (audit M1 / L11 / L8).

- The player-index cache is validated JSON, never a binary object format
  whose loader executes embedded code; legacy .pkl caches are deleted
  unread and corrupt/hostile caches are rejected.
- CSV roster export neutralises spreadsheet formula injection.
- Zstd decompression of a save is size-capped.
"""

import ast
import csv
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fm_database import FMDatabase
from fm_schema import PlayerRecord
from fm_scout import export_roster_csv


def make_player(uid=12345, name="Test Player"):
    return PlayerRecord(
        uid=uid,
        display_name=name,
        full_name=name + " Full",
        short_name=name,
        birth_year=2001,
        ca=150,
        pa=170,
        current_rep=5000,
        home_rep=4000,
        world_rep=6000,
        positions=[1, 2, 3] + [10] * 12,
        raw_attributes=[50] * 54,
        db_offset=4096,
    )


# A classic binary-serialisation payload: if anything ever unpickles this,
# it runs the shell command. Used only as inert bytes on disk.
def evil_pickle_bytes(marker: Path) -> bytes:
    return b"cos\nsystem\n(S'touch " + str(marker).encode() + b"'\ntR."


class TestJsonCache(unittest.TestCase):
    def test_cache_round_trip(self):
        players = [make_player(1, "Alpha"), make_player(2, "Bravo Ødegaard")]
        # Tuples in memory must come back as lists via the explicit schema.
        players[0].positions = tuple(players[0].positions)
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "save_1_2_v3.json"
            FMDatabase._write_cache(cache, players)
            payload = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(payload["cache_version"], FMDatabase.CACHE_VERSION)
            loaded = FMDatabase._load_cache(cache)
        self.assertIsNotNone(loaded)
        self.assertEqual(len(loaded), 2)
        for original, restored in zip(players, loaded):
            self.assertEqual(restored.uid, original.uid)
            self.assertEqual(restored.display_name, original.display_name)
            self.assertEqual(restored.full_name, original.full_name)
            self.assertEqual(restored.birth_year, original.birth_year)
            self.assertEqual(restored.ca, original.ca)
            self.assertEqual(restored.positions, list(original.positions))
            self.assertEqual(restored.raw_attributes, original.raw_attributes)
            self.assertEqual(restored.db_offset, original.db_offset)

    def test_malicious_and_corrupt_caches_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            marker = td / "pwned"
            cache = td / "save_1_2_v3.json"

            # Planted binary payload where the JSON cache is expected:
            # rejected (and deleted), never executed.
            cache.write_bytes(evil_pickle_bytes(marker))
            self.assertIsNone(FMDatabase._load_cache(cache))
            self.assertFalse(marker.exists())
            self.assertFalse(cache.exists())

            # Corrupt / truncated JSON.
            cache.write_text('{"cache_version": 3, "players": [', encoding="utf-8")
            self.assertIsNone(FMDatabase._load_cache(cache))

            good = FMDatabase._player_to_cache_dict(make_player())

            def expect_rejected(payload):
                cache.write_text(json.dumps(payload), encoding="utf-8")
                self.assertIsNone(FMDatabase._load_cache(cache))

            # Wrong version, wrong top-level shape.
            expect_rejected({"cache_version": 2, "players": [good]})
            expect_rejected({"cache_version": 3, "players": [good], "extra": 1})
            expect_rejected([good])
            # Schema violations inside a record.
            for mutate in (
                lambda r: r.update(uid="12345"),          # string uid
                lambda r: r.update(uid=True),             # bool is not an int
                lambda r: r.update(ca=9999),              # out of range
                lambda r: r.update(display_name="x" * 513),
                lambda r: r.update(positions=[1] * 14),   # wrong length
                lambda r: r.update(raw_attributes=[50] * 53 + [999]),
                lambda r: r.pop("full_name"),             # missing field
                lambda r: r.update(__class__="os.system"),  # extra field
            ):
                record = dict(good)
                mutate(record)
                expect_rejected({"cache_version": 3, "players": [record]})
            # Duplicate uids.
            expect_rejected({"cache_version": 3, "players": [good, dict(good)]})

    def test_oversized_cache_rejected_before_parsing(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "save_1_2_v3.json"
            FMDatabase._write_cache(cache, [make_player()])
            with mock.patch.object(FMDatabase, "MAX_CACHE_BYTES", 10):
                self.assertIsNone(FMDatabase._load_cache(cache))
            with mock.patch.object(FMDatabase, "MAX_CACHED_PLAYERS", 0):
                FMDatabase._write_cache(cache, [make_player()])
                self.assertIsNone(FMDatabase._load_cache(cache))

    def test_legacy_pkl_cache_ignored_and_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            marker = td / "pwned"
            save = td / "mysave.fm"
            save.write_bytes(b"not a real save")
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(td)}):
                db = FMDatabase()
                cache_file = db._get_cache_path(str(save))
                self.assertEqual(cache_file.suffix, ".json")
                legacy = cache_file.with_name(
                    cache_file.name.replace(
                        f"_v{FMDatabase.CACHE_VERSION}.json", "_v2.pkl"
                    )
                )
                legacy.write_bytes(evil_pickle_bytes(marker))
                # Loading must delete the legacy cache unread, then fail
                # on the bogus save itself -- never execute the payload.
                with self.assertRaises(Exception):
                    db.load_save_file(str(save))
            self.assertFalse(legacy.exists())
            self.assertFalse(marker.exists())

    def test_no_pickle_import_in_database_module(self):
        source = (Path(__file__).resolve().parent.parent / "fm_database.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("pickle", imported)


class TestCsvFormulaInjection(unittest.TestCase):
    def test_dangerous_cells_prefixed(self):
        players = [
            {"uid": 1, "name": "=cmd|' /C calc'!A0", "nation": "+SUM(1+1)",
             "club": "-2+3", "age": 20, "ca": 100, "pa": 120,
             "attributes": {"Pace": "@SUM(1+1)"}},
            {"uid": 2, "name": "\t=cmd", "nation": "\r=cmd", "club": "Real Club",
             "age": -5, "ca": 100, "pa": 120, "attributes": {"Pace": 15}},
        ]
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "roster.csv"
            export_roster_csv(players, out)
            with open(out, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["name"], "'=cmd|' /C calc'!A0")
        self.assertEqual(rows[0]["nation"], "'+SUM(1+1)")
        self.assertEqual(rows[0]["club"], "'-2+3")
        self.assertEqual(rows[0]["Pace"], "'@SUM(1+1)")
        self.assertEqual(rows[1]["name"], "'\t=cmd")
        self.assertEqual(rows[1]["nation"], "'\r=cmd")
        # Ordinary strings and numbers are untouched.
        self.assertEqual(rows[1]["club"], "Real Club")
        self.assertEqual(rows[1]["age"], "-5")
        self.assertEqual(rows[1]["Pace"], "15")
        self.assertEqual(rows[0]["uid"], "1")


class TestDecompressionCap(unittest.TestCase):
    def test_read_capped(self):
        class FakeReader:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            def read(self, _size):
                return self._chunks.pop(0) if self._chunks else b""

        self.assertEqual(
            FMDatabase._read_capped(FakeReader([b"ab", b"cd"]), 4), b"abcd"
        )
        with self.assertRaises(ValueError):
            FMDatabase._read_capped(FakeReader([b"abc", b"def"]), 4)


if __name__ == "__main__":
    unittest.main()

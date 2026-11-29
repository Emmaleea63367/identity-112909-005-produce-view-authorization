"""核对合成来源资料和本地联调入口。"""
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from source_material import export_sources, load_sources, openssl


class SourceMaterialTests(unittest.TestCase):
    def test_source_signatures(self):
        with TemporaryDirectory() as temp:
            work = Path(temp)
            target = work / "sources"
            export_sources(target)
            for source, records in load_sources().items():
                for record_id, expected in records.items():
                    with self.subTest(source=source, record=record_id):
                        issuer = target / source
                        envelope = json.loads((issuer / f"{record_id}.json").read_text())
                        raw = base64.b64decode(envelope["body_b64"], validate=True)
                        signature = base64.b64decode(envelope["signature_b64"], validate=True)
                        payload = work / "record"
                        signed = work / "signature"
                        payload.write_bytes(raw)
                        signed.write_bytes(signature)
                        openssl("pkeyutl", "-verify", "-pubin", "-inkey", issuer / "public.pem",
                                "-rawin", "-in", payload, "-sigfile", signed)
                        self.assertEqual(json.loads(raw), {
                            "source": source, "id": record_id, "data": expected,
                        })

    def test_related_records(self):
        data = load_sources()
        self.assertEqual(data['view-registry']['history']['materialized'][0]['depends'][0]['revision'], data['view-registry']['queue']['revision'])
        self.assertIn('a.price', data['view-registry']['west-internal']['sql'])
        self.assertNotIn('agreements', data['source-policy']['roles']['shared-dispatch']['columns'])
        self.assertGreater(data['source-policy']['withdraw']['effective'], data['view-registry']['history']['materialized'][0]['created'])


import sqlite3

from sqlite_material import load_ledger


class SQLiteMaterialTests(unittest.TestCase):
    def test_physical_rows_and_sample_queries(self):
        data = load_sources()
        views = data["view-registry"]
        with sqlite3.connect(":memory:") as ledger:
            load_ledger(ledger)
            ledger.execute("CREATE VIEW yard_queue AS " + views["queue"]["sql"])
            ledger.execute("CREATE VIEW west_internal AS " + views["west-internal"]["sql"])
            content = ledger.execute(views["combined"]["sql"]).fetchall()
            self.assertEqual({site for site, _ in content}, {"east", "west"})
            self.assertEqual(ledger.execute(views["amended"]["sql"]).fetchall(), [("west", 10, 40)])

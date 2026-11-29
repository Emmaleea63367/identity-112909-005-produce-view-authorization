"""在 SQLite 中载入排货演练使用的两份原始台账。"""
import argparse
from pathlib import Path
import sqlite3

from source_material import load_sources

SCHEMA = """
CREATE TABLE deliveries (
    delivery_id TEXT PRIMARY KEY,
    facility TEXT NOT NULL,
    producer_id TEXT NOT NULL,
    arrival INTEGER NOT NULL,
    crop TEXT NOT NULL,
    kg INTEGER NOT NULL
);
CREATE TABLE agreements (
    facility TEXT NOT NULL,
    producer_id TEXT NOT NULL,
    contact TEXT NOT NULL,
    price INTEGER NOT NULL,
    PRIMARY KEY (facility, producer_id)
);
"""


def load_ledger(connection):
    """写入合成源表，保留记录的厂区和真实列名。"""
    sources = load_sources()["source-rows"]
    with connection:
        connection.executescript(SCHEMA)
        connection.executemany(
            "INSERT INTO deliveries VALUES(:delivery_id,:facility,:producer_id,:arrival,:crop,:kg)",
            sources["deliveries"]["rows"],
        )
        connection.executemany(
            "INSERT INTO agreements VALUES(:facility,:producer_id,:contact,:price)",
            sources["agreements"]["rows"],
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    destination = parser.parse_args().destination
    with destination.open("xb"):
        pass
    with sqlite3.connect(destination) as connection:
        load_ledger(connection)

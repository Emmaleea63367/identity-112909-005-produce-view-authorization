"""受限 SQL 解析器与数据依赖分析的单元测试。"""

import unittest

from view_service.errors import UnknownColumnError, UnsupportedSqlError
from view_service.lineage import PhysicalColumn, analyze_sql
from view_service.sql_parser import parse_select, render

from source_material import load_sources


POLICY = load_sources()["source-policy"]["table-policy"]


def analyze(sql, views=None):
    def resolver(name):
        return views.get(name) if views else None

    return analyze_sql(sql, POLICY, resolver)


class ParserTests(unittest.TestCase):
    def test_supported_subset_roundtrip(self):
        sql = (
            "SELECT d.facility AS site, d.arrival, SUM(d.kg) AS total_kg, COUNT(*) AS n "
            "FROM deliveries d INNER JOIN agreements a "
            "ON d.facility = a.facility AND d.producer_id = a.producer_id "
            "WHERE d.crop IN ('pea', 'beet') AND d.kg BETWEEN 10 AND 90 "
            "GROUP BY d.facility, d.arrival ORDER BY d.arrival DESC LIMIT 3"
        )
        select = parse_select(sql)
        rendered = render(select)
        self.assertIn("INNER JOIN", rendered)
        self.assertTrue(rendered.endswith("LIMIT 3"))
        # 再解析一次保证渲染结果仍然合法。
        parse_select(rendered)

    def test_with_and_left_join(self):
        sql = (
            "WITH east_d AS (SELECT delivery_id, arrival FROM deliveries "
            "WHERE facility = 'east') "
            "SELECT e.delivery_id, e.arrival FROM east_d e "
            "LEFT JOIN deliveries d ON e.delivery_id = d.delivery_id"
        )
        select = parse_select(sql)
        self.assertEqual(select.ctes[0].name, "east_d")
        self.assertIn("LEFT JOIN", render(select))

    def test_unsupported_sql_rejected(self):
        illegal = [
            "SELECT * FROM deliveries",
            "SELECT arrival FROM deliveries UNION SELECT arrival FROM deliveries",
            "SELECT arrival FROM deliveries; DROP TABLE agreements",
            "ATTACH DATABASE 'x' AS y",
            "PRAGMA table_info(deliveries)",
            "SELECT DISTINCT crop FROM deliveries",
            "WITH RECURSIVE r(x) AS (SELECT 1) SELECT x FROM r",
            "SELECT delivery_id FROM deliveries WHERE delivery_id IN "
            "(SELECT delivery_id FROM deliveries)",
            "SELECT random() FROM deliveries",
            "SELECT CASE WHEN kg > 1 THEN 1 ELSE 0 END FROM deliveries",
            "SELECT arrival FROM deliveries CROSS JOIN agreements",
            "-- 注释\nSELECT arrival FROM deliveries",
        ]
        for sql in illegal:
            with self.subTest(sql=sql):
                with self.assertRaises(UnsupportedSqlError):
                    parse_select(sql)


class LineageTests(unittest.TestCase):
    def test_hidden_filter_and_sort_columns_are_dependencies(self):
        lineage = analyze(
            "SELECT d.delivery_id AS 站点备注 FROM deliveries d "
            "JOIN agreements a ON d.facility = a.facility "
            "AND d.producer_id = a.producer_id "
            "WHERE a.price <= 13 ORDER BY a.contact"
        )
        refs = {str(ref) for ref in lineage.physical_columns}
        self.assertIn("agreements.price", refs)
        self.assertIn("agreements.contact", refs)
        self.assertIn("deliveries.facility", refs)  # scope 列自动计入
        self.assertEqual(lineage.output_names, ["站点备注"])

    def test_facility_constraints_and_open_scope(self):
        closed = analyze(
            "SELECT arrival FROM deliveries WHERE facility = 'west'"
        )
        self.assertEqual(closed.facilities, {"west"})
        self.assertFalse(closed.open_scope)
        opened = analyze("SELECT arrival FROM deliveries WHERE crop = 'pea'")
        self.assertTrue(opened.open_scope)
        self.assertEqual(opened.facilities, set())

    def test_unknown_columns_and_ambiguous_refs(self):
        with self.assertRaises(UnknownColumnError):
            analyze("SELECT not_a_column FROM deliveries")
        with self.assertRaises(UnknownColumnError):
            analyze(
                "SELECT producer_id FROM deliveries d JOIN agreements a "
                "ON d.facility = a.facility"
            )
        with self.assertRaises(UnknownColumnError):
            analyze("SELECT arrival FROM nonexistent_table")

    def test_nested_view_dependency_pinned(self):
        inner_sql = "SELECT facility, arrival, SUM(kg) AS total FROM deliveries GROUP BY facility, arrival"
        inner = analyze(inner_sql)
        views = {"yard_queue": (3, inner_sql, inner)}
        outer = analyze("SELECT facility, arrival FROM yard_queue ORDER BY arrival LIMIT 2",
                        views=views)
        dep = next(iter(outer.view_dependencies))
        self.assertEqual((dep.name, dep.revision), ("yard_queue", 3))
        self.assertIn(PhysicalColumn("deliveries", "kg"), outer.physical_columns)

    def test_or_predicate_does_not_shrink_facility_scope(self):
        lineage = analyze(
            "SELECT arrival FROM deliveries WHERE facility = 'east' OR facility = 'west'"
        )
        self.assertTrue(lineage.open_scope)
        self.assertEqual(lineage.facilities, set())

    def test_join_on_predicate_counts_as_column_dependency(self):
        lineage = analyze(
            "SELECT d.delivery_id FROM deliveries d JOIN agreements a "
            "ON d.facility = a.facility AND d.producer_id = a.producer_id "
            "AND a.price > 5"
        )
        self.assertIn(PhysicalColumn("agreements", "price"),
                      lineage.physical_columns)

    def test_quoted_literal_is_data_not_code(self):
        lineage = analyze(
            "SELECT arrival FROM deliveries WHERE facility = 'e'' OR 1=1 --'"
        )
        self.assertEqual(lineage.facilities, {"e' OR 1=1 --"})


if __name__ == "__main__":
    unittest.main()

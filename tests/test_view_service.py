"""视图权限服务的端到端剧情测试。

对照任务描述逐条覆盖：创建核对、预览受众与阻碍层、分享不借发布者权限、
运行时用读者自身角色/用途、别名/联接/过滤/分组/排序/中间视图防偷渡、
撤回后的缓存失效与独立入口、版本替换不继承授权、厂区审计隔离、验签装载。
"""

import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from source_material import export_sources, load_sources

from view_service import (
    PermissionDeniedError,
    UnsupportedSqlError,
    VerifiedSourceError,
    ViewService,
)


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.sources = load_sources()
        self.service = ViewService(self.sources, clock=42)


class CreationAndPreviewTests(ServiceTestBase):
    def test_author_scope_checked_at_creation(self):
        revision, coverage = self.service.create_view(
            "dispatcher-75", "east_pea",
            "SELECT delivery_id, arrival FROM deliveries "
            "WHERE facility = 'east' AND crop = 'pea'",
        )
        self.assertEqual(revision.status, "published")
        self.assertTrue(coverage.allowed)

    def test_unauthorized_definition_is_draft_and_not_publishable(self):
        revision, coverage = self.service.create_view(
            "dispatcher-75", "price_try",
            "SELECT d.delivery_id FROM deliveries d JOIN agreements a "
            "ON d.facility = a.facility AND d.producer_id = a.producer_id "
            "WHERE a.price > 10",
        )
        self.assertEqual(revision.status, "draft")
        self.assertIn("column", coverage.blocker_layers())
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.publish("dispatcher-75", "price_try", revision.revision)
        self.assertEqual(ctx.exception.layer, "column")
        with self.assertRaises(PermissionDeniedError):
            self.service.share("dispatcher-75", "price_try", "dispatcher-21",
                               revision.revision)

    def test_preview_names_audience_and_blocker_layer(self):
        revision, _ = self.service.create_view(
            "dispatcher-21", "west_only",
            "SELECT delivery_id, arrival FROM deliveries WHERE facility = 'west'",
        )
        report = self.service.preview("dispatcher-21", "west_only", revision.revision)
        self.assertNotIn("dispatcher-75", report.shareable)
        self.assertIn("dispatcher-21", report.shareable)
        east_coverage = report.per_login["dispatcher-75"]
        self.assertEqual(east_coverage.blocker_layers(), ["facility"])

    def test_preview_uses_reader_purpose(self):
        report = self.service.preview("author-jin", "west_internal")
        # 联合调度角色既缺列，也处于不同用途。
        layers = report.per_login["dispatcher-21"].blocker_layers()
        self.assertIn("column", layers)
        self.assertIn("purpose", layers)


class RuntimeEnforcementTests(ServiceTestBase):
    def test_reader_uses_own_role_and_facility_filter(self):
        east = self.service.run("dispatcher-75", "first_runs")
        self.assertEqual({row["facility"] for row in east.rows}, {"east"})
        joint = self.service.run("dispatcher-21", "first_runs")
        self.assertEqual({row["facility"] for row in joint.rows}, {"east", "west"})

    def test_purpose_mismatch_denied(self):
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.run("dispatcher-21", "first_runs", purpose="内部议价")
        self.assertEqual(ctx.exception.layer, "purpose")

    def test_indirect_leakage_vectors_blocked(self):
        attempts = [
            "SELECT price AS site_note FROM agreements WHERE facility = 'east'",
            "SELECT d.delivery_id FROM deliveries d JOIN agreements a "
            "ON d.facility = a.facility AND d.producer_id = a.producer_id "
            "WHERE a.price > 10",
            "SELECT d.delivery_id FROM deliveries d JOIN agreements a "
            "ON d.facility = a.facility AND d.producer_id = a.producer_id "
            "ORDER BY a.contact",
            "SELECT facility, COUNT(*) FROM agreements GROUP BY price",
            "SELECT arrival, kg FROM west_internal",
            # 内联视图把合同价藏在派生表里，外层只选别名仍应被拦截。
            "SELECT x.pid FROM (SELECT producer_id AS pid, price FROM agreements "
            "WHERE facility = 'east') x",
        ]
        for sql in attempts:
            with self.subTest(sql=sql):
                revision, coverage = self.service.create_view(
                    "dispatcher-75", "probe", sql)
                self.assertFalse(coverage.allowed)
                self.assertEqual(revision.status, "draft")
                with self.assertRaises(PermissionDeniedError):
                    self.service.run("dispatcher-75", "probe", revision.revision)

    def test_allowed_grammar_executes_end_to_end(self):
        revision, coverage = self.service.create_view(
            "dispatcher-75", "cte_view",
            "WITH q AS (SELECT facility, arrival, SUM(kg) AS total FROM deliveries "
            "GROUP BY facility, arrival) "
            "SELECT facility, arrival FROM q WHERE facility = 'east' ORDER BY arrival",
        )
        self.assertTrue(coverage.allowed)
        rows = self.service.run("dispatcher-75", "cte_view", revision.revision).rows
        self.assertEqual(rows, [
            {"facility": "east", "arrival": 8},
            {"facility": "east", "arrival": 9},
        ])

    def test_unknown_identity_and_view_are_layered_errors(self):
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.run("nobody", "first_runs")
        self.assertEqual(ctx.exception.layer, "identity")
        from view_service import UnknownViewError

        with self.assertRaises(UnknownViewError):
            self.service.run("dispatcher-75", "no_such_view")

    def test_reader_hint_only_concerns_reader(self):
        revision, _ = self.service.create_view(
            "dispatcher-21", "west_only",
            "SELECT delivery_id, arrival FROM deliveries WHERE facility = 'west'",
        )
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.run("dispatcher-75", "west_only", revision.revision)
        message = str(ctx.exception)
        self.assertNotIn("author-jin", message)
        self.assertNotIn("price", message)
        self.assertIn("厂区", message)

    def test_internal_view_needs_no_share_for_qualified_user(self):
        result = self.service.run("author-jin", "west_internal")
        self.assertEqual(result.rows, [{"arrival": 10, "kg": 40}])
        with self.assertRaises(PermissionDeniedError):
            self.service.run("dispatcher-21", "west_internal")

    def test_independently_covered_reader_skips_share_layer(self):
        revision, _ = self.service.create_view(
            "dispatcher-75", "east_note",
            "SELECT delivery_id, arrival FROM deliveries WHERE facility = 'east'",
        )
        # dispatcher-21 的角色本身覆盖 deliveries 列与 east 厂区，
        # 即使没有分享记录也能运行内部视图。
        result = self.service.run("dispatcher-21", "east_note", revision.revision)
        self.assertEqual({row["delivery_id"] for row in result.rows}, {"d11", "d12"})
        # 厂区不覆盖的读者不能借同名视图进入。
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.run("author-jin", "east_note", revision.revision)
        self.assertEqual(ctx.exception.layer, "facility")

    def test_share_does_not_borrow_publisher_authority(self):
        grant, coverage = self.service.share(
            "author-jin", "west_internal", "dispatcher-21")
        self.assertEqual(grant.status, "pending")
        self.assertFalse(coverage.allowed)
        with self.assertRaises(PermissionDeniedError):
            self.service.run("dispatcher-21", "west_internal")

    def test_effective_share_enables_run(self):
        revision, _ = self.service.create_view(
            "dispatcher-75", "east_pea",
            "SELECT delivery_id, arrival FROM deliveries "
            "WHERE facility = 'east' AND crop = 'pea'",
        )
        grant, coverage = self.service.share(
            "dispatcher-75", "east_pea", "dispatcher-21", revision.revision)
        self.assertEqual(grant.status, "effective")
        self.assertTrue(coverage.allowed)
        result = self.service.run("dispatcher-21", "east_pea", revision.revision)
        self.assertEqual({row["delivery_id"] for row in result.rows}, {"d11", "d12"})

    def test_grantor_without_coverage_cannot_share(self):
        # west_internal 依赖合同价，dispatcher-75 没有 agreements 列许可，
        # 不能把 jin 发布的内部视图转发给别人。
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.share(
                "dispatcher-75", "west_internal", "dispatcher-21")
        self.assertEqual(ctx.exception.layer, "column")

    def test_materialize_requires_share_or_independent_coverage(self):
        # east 调度作者发布的封闭 east 视图，west 厂区读者应被挡在厂区层，
        # 而联合调度角色因独立覆盖列与厂区可直接物化。
        revision, _ = self.service.create_view(
            "dispatcher-75", "east_private",
            "SELECT arrival, kg FROM deliveries WHERE facility = 'east'",
        )
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.materialize(
                "author-jin", "east_private", revision.revision)
        self.assertEqual(ctx.exception.layer, "facility")
        cache = self.service.materialize(
            "dispatcher-21", "east_private", revision.revision)
        # 缓存记录读者有效厂区；封闭视图的 WHERE 保证结果只含 east 行，
        # 与 east 角色自己物化的结果一致。
        self.assertEqual(set(cache.facilities), {"east", "west"})
        east_cache = self.service.materialize(
            "dispatcher-75", "east_private", revision.revision)
        self.assertEqual(cache.rows, east_cache.rows)


class WithdrawalAndCacheTests(ServiceTestBase):
    def test_materialization_serves_until_withdrawal(self):
        cache = self.service.materialize("dispatcher-21", "first_runs")
        self.assertEqual(set(cache.facilities), {"east", "west"})
        result = self.service.run("dispatcher-21", "first_runs")
        self.assertEqual(result.status, "cache")
        self.assertEqual(result.cache_id, cache.cache_id)

    def test_withdrawal_invalidates_touched_cache_and_narrows_runtime(self):
        self.service.materialize("dispatcher-21", "first_runs")
        self.service.advance_clock(2)  # 42 -> 44，撤回生效
        inventory = self.service.reprocess()
        stale_ids = {cache.cache_id for cache in inventory["stale_materializations"]}
        self.assertTrue(stale_ids)
        result = self.service.run("dispatcher-21", "first_runs")
        self.assertEqual(result.status, "live")
        self.assertEqual(result.effective_facilities, ["east"])
        self.assertEqual({row["facility"] for row in result.rows}, {"east"})

    def test_independent_entry_remains_available(self):
        self.service.materialize("dispatcher-21", "first_runs")
        self.service.advance_clock(2)
        # 只覆盖 east 的物化不受 west 撤回影响。
        east_cache = self.service.materialize("dispatcher-75", "first_runs")
        self.assertFalse(east_cache.stale)
        result = self.service.run("dispatcher-75", "first_runs")
        self.assertEqual(result.status, "cache")
        # 不在撤回名单的厂区仍可独立证明安全。
        west = self.service.run("author-jin", "first_runs")
        self.assertEqual({row["facility"] for row in west.rows}, {"west"})

    def test_cache_requires_exact_facility_match(self):
        revision, _ = self.service.create_view(
            "dispatcher-75", "open_queue",
            "SELECT delivery_id, arrival FROM deliveries ORDER BY arrival",
        )
        self.service.materialize("dispatcher-75", "open_queue")
        result = self.service.run("dispatcher-21", "open_queue", revision.revision)
        # 宽角色不能复用窄缓存，否则会丢失自己有权看到的 west 行。
        self.assertEqual(result.status, "live")
        self.assertEqual(
            {row["delivery_id"] for row in result.rows},
            {"d11", "d12", "d13", "d14"},
        )

    def test_pending_share_surfaces_in_inventory(self):
        self.service.share("author-jin", "west_internal", "dispatcher-21")
        inventory = self.service.affected_inventory()
        self.assertTrue(
            any(grant.view == "west_internal" for grant in inventory["blocked_grants"]))

    def test_dependency_replacement_invalidates_cache_but_not_old_version(self):
        base, _ = self.service.create_view(
            "dispatcher-75", "base_v",
            "SELECT facility, arrival, SUM(kg) AS total FROM deliveries "
            "GROUP BY facility, arrival")
        combo, _ = self.service.create_view(
            "dispatcher-75", "combo_v",
            "SELECT facility, arrival FROM base_v ORDER BY arrival LIMIT 2")
        cache = self.service.materialize("dispatcher-75", "combo_v")
        self.assertEqual(
            self.service.run("dispatcher-75", "combo_v").status, "cache")
        self.service.create_view(
            "dispatcher-75", "base_v",
            "SELECT facility, arrival, SUM(kg) AS total FROM deliveries "
            "WHERE crop = 'beet' GROUP BY facility, arrival")
        inventory = self.service.reprocess()
        self.assertIn(cache.cache_id,
                      {item.cache_id for item in inventory["stale_materializations"]})
        # 旧组合定义仍可独立重算，不会因为同名新基础视图被污染。
        legacy = self.service.run("dispatcher-75", "combo_v", combo.revision)
        self.assertEqual(legacy.status, "live")
        self.assertEqual(legacy.revision, combo.revision)
        # 重新物化后恢复缓存入口。
        new_cache = self.service.materialize("dispatcher-75", "combo_v", combo.revision)
        self.assertEqual(
            self.service.run("dispatcher-75", "combo_v", combo.revision).status,
            "cache")
        self.assertNotEqual(new_cache.cache_id, cache.cache_id)


class VersionIsolationTests(ServiceTestBase):
    def test_name_does_not_carry_grant_to_new_sources(self):
        old = self.service.latest_revision("west_internal")
        new_revision, _ = self.service.create_view(
            "author-jin", "west_internal",
            "SELECT arrival FROM deliveries WHERE facility = 'west'",
        )
        self.assertNotEqual(old.revision, new_revision.revision)
        # 旧版本的 pending 分享不会让任何人自动获得新版本。
        with self.assertRaises(PermissionDeniedError):
            self.service.run("dispatcher-21", "west_internal")
        # 旧版本仍可按版本号被有独立权限的作者使用。
        legacy = self.service.run("author-jin", "west_internal", revision=old.revision)
        self.assertEqual(legacy.revision, old.revision)

    def test_combined_view_keeps_pinned_dependency_revision(self):
        result = self.service.run("dispatcher-21", "first_runs")
        self.assertEqual(result.revision, 5)
        self.assertEqual(
            {row["facility"] for row in result.rows}, {"east", "west"})
        # yard_queue 的最新版本依赖合同价，east 调度无法运行，
        # 但 first_runs 固定使用 yard_queue@3，仍然可用。
        with self.assertRaises(PermissionDeniedError):
            self.service.run("dispatcher-75", "yard_queue")
        pinned = self.service.run("dispatcher-75", "first_runs")
        self.assertEqual({row["facility"] for row in pinned.rows}, {"east"})

    def test_grant_carryover_only_for_identical_dependencies(self):
        first, _ = self.service.create_view(
            "dispatcher-75", "pea_east",
            "SELECT delivery_id, arrival FROM deliveries "
            "WHERE facility = 'east' AND crop = 'pea'",
        )
        self.service.share("dispatcher-75", "pea_east", "dispatcher-21", first.revision)
        changed, _ = self.service.create_view(
            "dispatcher-75", "pea_east",
            "SELECT delivery_id, arrival, kg FROM deliveries "
            "WHERE facility = 'east' AND crop = 'pea'",
        )
        with self.assertRaises(PermissionDeniedError):
            self.service.carry_grants(
                "dispatcher-75", "pea_east", first.revision,
                "pea_east", changed.revision)
        equivalent, _ = self.service.create_view(
            "dispatcher-75", "pea_east",
            "SELECT delivery_id AS did, arrival AS at8 FROM deliveries "
            "WHERE facility = 'east' AND crop = 'pea'",
        )
        carried = self.service.carry_grants(
            "dispatcher-75", "pea_east", first.revision,
            "pea_east", equivalent.revision)
        self.assertEqual(len(carried), 1)
        result = self.service.run("dispatcher-21", "pea_east")
        self.assertEqual(result.revision, equivalent.revision)


class AuditTests(ServiceTestBase):
    def test_facility_owner_sees_usage_pending_and_reprocessing(self):
        self.service.materialize("dispatcher-21", "first_runs")
        self.service.share("author-jin", "west_internal", "dispatcher-21")
        self.service.advance_clock(2)
        self.service.reprocess()
        report = self.service.facility_report("author-jin", "west")
        views = {(item["view"], item["revision"]) for item in report["dependent_views"]}
        self.assertIn(("west_internal", 4), views)
        self.assertIn(("first_runs", 5), views)
        consumers = {
            (item["view"], item["revision"]): item["logins"]
            for item in report["actual_usage"]
        }
        self.assertIn(("first_runs", 5), consumers)
        self.assertIn("dispatcher-21", consumers[("first_runs", 5)])
        self.assertTrue(any(
            item["view"] == "west_internal" for item in report["pending_shares"]))
        self.assertTrue(report["outputs_reprocessing"])

    def test_owner_cannot_open_other_facility_detail(self):
        with self.assertRaises(PermissionDeniedError) as ctx:
            self.service.facility_report("dispatcher-75", "west")
        self.assertEqual(ctx.exception.layer, "facility")
        east_report = self.service.facility_report("dispatcher-75", "east")
        # 东厂区报告里只出现与 east 有关的视图，不出现 west 封闭视图。
        views = {item["view"] for item in east_report["dependent_views"]}
        self.assertNotIn("west_internal", views)

    def test_audit_usage_cannot_read_other_facility_rows(self):
        self.service.run("dispatcher-21", "first_runs")
        west_report = self.service.facility_report("author-jin", "west")
        # 审计只给使用方与视图版本，不回放行级明细。
        for item in west_report["actual_usage"]:
            self.assertNotIn("rows", item)
            self.assertNotIn("price", item)
        # 东厂区负责人看不到 west 封闭视图的使用记录。
        self.service.run("author-jin", "west_internal")
        east_report = self.service.facility_report("dispatcher-75", "east")
        touched = {(item["view"], item["revision"])
                   for item in east_report["actual_usage"]}
        self.assertNotIn(("west_internal", 4), touched)


class VerifiedExportTests(unittest.TestCase):
    def test_service_loads_verified_export_and_rejects_tampering(self):
        with TemporaryDirectory() as temp:
            target = Path(temp) / "export"
            export_sources(target)
            service = ViewService.from_verified_export(target, target)
            result = service.run("dispatcher-75", "first_runs")
            self.assertEqual({row["facility"] for row in result.rows}, {"east"})

            record = target / "source-rows" / "deliveries.json"
            envelope = json.loads(record.read_text())
            body = json.loads(base64.b64decode(envelope["body_b64"]))
            body["data"]["rows"][0]["kg"] = 9999
            envelope["body_b64"] = base64.b64encode(
                json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            ).decode()
            record.write_text(json.dumps(envelope))
            with self.assertRaises(VerifiedSourceError):
                ViewService.from_verified_export(target, target)

    def test_spoofed_source_name_rejected(self):
        with TemporaryDirectory() as temp:
            target = Path(temp) / "export"
            export_sources(target)
            record = next((target / "workforce").glob("*.json"))
            envelope = json.loads(record.read_text())
            body = json.loads(base64.b64decode(envelope["body_b64"]))
            body["source"] = "source-policy"
            envelope["body_b64"] = base64.b64encode(
                json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            ).decode()
            record.write_text(json.dumps(envelope))
            with self.assertRaises(VerifiedSourceError):
                ViewService.from_verified_export(target, target)


if __name__ == "__main__":
    unittest.main()

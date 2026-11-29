"""本地命令行入口，演示权限服务的持续创建、预览、分享、运行与审计。

示例：
    python3 -m view_service.cli preview first_runs --as dispatcher-21
    python3 -m view_service.cli run first_runs --as dispatcher-75
    python3 -m view_service.cli audit west --as author-jin
"""

import argparse
import json

from source_material import load_sources

from .errors import ViewServiceError
from .service import ViewService


def _service(args):
    return ViewService(load_sources(), clock=args.clock)


def _print(payload):
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def main(argv=None):
    parser = argparse.ArgumentParser(description="联合排货视图本地权限服务")
    parser.add_argument("--clock", type=int, default=42, help="当前业务时刻")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="创建视图新版本")
    create.add_argument("name")
    create.add_argument("sql")
    create.add_argument("--as", dest="login", required=True)

    preview = sub.add_parser("preview", help="预览可分享受众与阻碍层")
    preview.add_argument("name")
    preview.add_argument("--revision", type=int)
    preview.add_argument("--as", dest="login", required=True)

    share = sub.add_parser("share", help="按版本分享给指定登录身份")
    share.add_argument("name")
    share.add_argument("grantee")
    share.add_argument("--revision", type=int)
    share.add_argument("--as", dest="login", required=True)

    run = sub.add_parser("run", help="以读者自身角色运行视图")
    run.add_argument("name")
    run.add_argument("--revision", type=int)
    run.add_argument("--purpose")
    run.add_argument("--as", dest="login", required=True)

    materialize = sub.add_parser("materialize", help="物化视图结果")
    materialize.add_argument("name")
    materialize.add_argument("--revision", type=int)
    materialize.add_argument("--as", dest="login", required=True)

    inventory = sub.add_parser("inventory", help="列出受撤回/版本替换影响的条目")
    inventory.add_argument("--as", dest="login", required=True)

    audit = sub.add_parser("audit", help="厂区资料负责人审计")
    audit.add_argument("facility")
    audit.add_argument("--as", dest="login", required=True)

    args = parser.parse_args(argv)
    service = _service(args)
    try:
        if args.command == "create":
            revision, coverage = service.create_view(args.login, args.name, args.sql)
            _print({
                "name": revision.name, "revision": revision.revision,
                "status": revision.status,
                "blocker_layers": coverage.blocker_layers(),
                "physical_columns": sorted(map(str, revision.lineage.physical_columns)),
                "facilities": sorted(revision.lineage.facilities),
            })
        elif args.command == "preview":
            report = service.preview(args.login, args.name, args.revision)
            _print({
                "name": report.name, "revision": report.revision,
                "shareable": report.shareable,
                "blockers": {
                    login: coverage.blocker_layers()
                    for login, coverage in report.per_login.items()
                    if not coverage.allowed
                },
                "physical_columns": report.physical_columns,
                "required_facilities": report.required_facilities,
                "open_scope": report.open_scope,
            })
        elif args.command == "share":
            grant, coverage = service.share(
                args.login, args.name, args.grantee, args.revision)
            _print({
                "grant_id": grant.grant_id, "status": grant.status,
                "blocker_layers": coverage.blocker_layers(),
            })
        elif args.command == "run":
            result = service.run(
                args.login, args.name, args.revision, purpose=args.purpose)
            _print({
                "view": result.view, "revision": result.revision,
                "status": result.status, "cache_id": result.cache_id,
                "effective_facilities": result.effective_facilities,
                "purpose": result.purpose, "rows": result.rows,
            })
        elif args.command == "materialize":
            cache = service.materialize(args.login, args.name, args.revision)
            _print({
                "cache_id": cache.cache_id, "facilities": cache.facilities,
                "rows": cache.rows,
            })
        elif args.command == "inventory":
            inventory_report = service.affected_inventory()
            _print({
                "revisions": inventory_report["revisions"],
                "stale_materializations": [
                    {"cache_id": item.cache_id, "view": item.view,
                     "revision": item.revision}
                    for item in inventory_report["stale_materializations"]
                ],
                "blocked_grants": [
                    {"grant_id": item.grant_id, "view": item.view,
                     "grantee": item.grantee, "status": item.status}
                    for item in inventory_report["blocked_grants"]
                ],
            })
        elif args.command == "audit":
            _print(service.facility_report(args.login, args.facility))
    except ViewServiceError as exc:
        parser.exit(2, f"[{exc.layer}] {exc}\n")


if __name__ == "__main__":
    main()

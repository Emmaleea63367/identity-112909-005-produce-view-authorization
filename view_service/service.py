"""本地视图权限服务。

生命周期覆盖：创建（含草稿）、预览（受众与阻碍层）、分享（按版本授权）、
运行（读者自身角色/用途/厂区）、物化与失效（撤回与版本替换）、厂区负责人审计。
"""

from dataclasses import dataclass, field
import sqlite3
import tempfile
from pathlib import Path

from .errors import (
    PermissionDeniedError,
    UnknownViewError,
)
from .execution import ExecutionEngine
from .lineage import Lineage, analyze_sql
from .policy import PolicyEngine


SYSTEM_AUTHOR = "source-policy"


@dataclass
class RevisionInfo:
    name: str
    revision: int
    sql: str
    author: str
    purpose: str | None
    status: str  # draft / published
    created_at: int
    lineage: Lineage
    sequence: int = 0

    def footprint(self):
        return set(self.lineage.facilities)


@dataclass
class ShareGrant:
    grant_id: int
    view: str
    revision: int
    grantee: str
    granted_by: str
    created_at: int
    status: str  # pending / effective / blocked
    note: str = ""


@dataclass
class Materialization:
    cache_id: int
    view: str
    revision: int
    depends: list
    facilities: list
    created_at: int
    produced_by: str
    stale: bool = False
    rows: list = field(default_factory=list)
    columns: list = field(default_factory=list)
    sequence: int = 0
    role: str | None = None
    replayable: bool = True


@dataclass
class AccessRecord:
    login: str
    view: str
    revision: int
    at: int
    cache_id: int | None
    granted_scope: str  # share / direct / cache


@dataclass
class PreviewReport:
    name: str
    revision: int
    output_names: list
    physical_columns: list
    required_facilities: list
    open_scope: bool
    purpose: str | None
    shareable: list
    per_login: dict


@dataclass
class RunResult:
    view: str
    revision: int
    columns: list
    rows: list
    cache_id: int | None
    effective_facilities: list
    purpose: str
    status: str  # live / cache


class ViewService:
    """所有 API 的聚合入口；构造时载入合成台账并登记清册中的视图。"""

    def __init__(self, sources, *, ledger_path=None, clock=42):
        self.sources = sources
        self.policy_data = sources["source-policy"]
        self.table_policy = self.policy_data["table-policy"]
        self.assignments = sources["workforce"]["assignments"]
        self.clock = clock
        self.engine = PolicyEngine(self.policy_data, clock=clock)
        self._next_revision = 1
        self._next_grant = 1
        self._next_cache = 1
        self._next_sequence = 1
        self.views = {}       # name -> [RevisionInfo]
        self.grants = []      # ShareGrant
        self.materializations = []
        self.accesses = []
        self._own_ledger = False
        if ledger_path is None:
            ledger_path = self._build_ledger(sources)
            self._own_ledger = True
        self.ledger_path = str(ledger_path)
        self.executor = ExecutionEngine(self.ledger_path, self.table_policy)
        self._seed_registry(sources.get("view-registry", {}))

    # ------------------------------------------------------------------
    # 构造与台账
    # ------------------------------------------------------------------
    @staticmethod
    def _build_ledger(sources):
        from sqlite_material import load_ledger

        handle = tempfile.NamedTemporaryFile(prefix="vs-ledger-", suffix=".sqlite3",
                                             delete=False)
        handle.close()
        path = Path(handle.name)
        with sqlite3.connect(path) as connection:
            load_ledger(connection)
        return path

    @classmethod
    def from_verified_export(cls, export_dir, trusted_keys, *, clock=42):
        """从独立验签后的来源导出构造服务（见 verified.py）。"""
        from .verified import build_sources_from_export

        sources = build_sources_from_export(export_dir, trusted_keys)
        return cls(sources, clock=clock)

    def _seed_registry(self, registry):
        for key in ("queue", "west-internal", "combined", "amended"):
            entry = registry[key]
            self._register_seed(entry)
        history = registry.get("history", {})
        for item in history.get("materialized", []):
            self.materializations.append(Materialization(
                cache_id=self._next_cache,
                view=item["view"], revision=item["revision"],
                depends=[dict(dep) for dep in item.get("depends", [])],
                facilities=list(item["facilities"]), created_at=item["created"],
                produced_by=SYSTEM_AUTHOR,
                role="shared-dispatch",
                replayable=False,
            ))
            self._next_cache += 1
        for item in history.get("accesses", []):
            self.accesses.append(AccessRecord(
                login=item["login"], view=item["view"], revision=item["revision"],
                at=item["at"], cache_id=None, granted_scope="direct",
            ))

    def _register_seed(self, entry):
        author = entry["author"]
        purpose = None if author == SYSTEM_AUTHOR else self._purpose_of(author)
        revision = RevisionInfo(
            name=entry["name"], revision=entry["revision"], sql=entry["sql"],
            author=author, purpose=purpose, status="published",
            created_at=self.clock, lineage=self._analyze(entry["sql"]),
            sequence=0,
        )
        self.views.setdefault(entry["name"], []).append(revision)
        self._next_revision = max(self._next_revision, entry["revision"] + 1)

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _analyze(self, sql):
        return analyze_sql(sql, self.table_policy, self._resolve_view)

    def _resolve_view(self, name):
        revisions = self.views.get(name)
        if not revisions:
            return None
        revision = revisions[-1]
        return revision.revision, revision.sql, revision.lineage

    def _pinned_resolver(self, view_dependencies):
        """执行指定版本时，嵌套视图固定到 lineage 记录的版本，不取最新同名版本。"""
        pinned = {dep.name: dep.revision for dep in view_dependencies}

        def resolve(name):
            revisions = self.views.get(name)
            if not revisions:
                return None
            wanted = pinned.get(name, revisions[-1].revision)
            for revision in revisions:
                if revision.revision == wanted:
                    return revision.revision, revision.sql, revision.lineage
            return None

        return resolve

    def _assignment(self, login):
        if login not in self.assignments:
            raise PermissionDeniedError(f"未知登录身份：{login}", layer="identity")
        return self.assignments[login]

    def _role_name(self, login):
        return self._assignment(login)["role"]

    def _purpose_of(self, login):
        return self.engine.role_of(self._assignment(login))["purpose"]

    def revisions(self, name):
        if name not in self.views:
            raise UnknownViewError(f"未登记视图：{name}")
        return list(self.views[name])

    def latest_revision(self, name):
        return self.revisions(name)[-1]

    def get_revision(self, name, revision):
        for item in self.revisions(name):
            if item.revision == revision:
                return item
        raise UnknownViewError(f"视图 {name} 没有版本 {revision}")

    def advance_clock(self, steps=1):
        self.clock += steps
        self.engine = self.engine.with_clock(self.clock)
        self._revalidate_grants()

    # ------------------------------------------------------------------
    # 创建与发布
    # ------------------------------------------------------------------
    def create_view(self, login, name, sql):
        """按作者的角色和厂区核对可用资料范围，保存一个新版本。

        无法解析或无法核实数据依赖的定义直接拒绝，不产生任何登记记录。
        作者自身覆盖不到的依赖只能保存为草稿，不能发布、不能外部分享。
        """
        self._assignment(login)
        lineage = self._analyze(sql)  # 解析失败在此处抛出
        purpose = None if login == SYSTEM_AUTHOR else self._purpose_of(login)
        revision_no = self._next_revision
        self._next_revision += 1
        sequence = self._next_sequence
        self._next_sequence += 1
        revision = RevisionInfo(
            name=name, revision=revision_no, sql=sql, author=login,
            purpose=purpose, status="draft", created_at=self.clock, lineage=lineage,
            sequence=sequence,
        )
        self.views.setdefault(name, []).append(revision)
        coverage = self.coverage_for(login, revision)
        if coverage.allowed:
            revision.status = "published"
        return revision, coverage

    def publish(self, login, name, revision=None):
        target = self.get_revision(name, revision) if revision else self.latest_revision(name)
        if target.author != login and login != SYSTEM_AUTHOR:
            raise PermissionDeniedError(
                f"只有作者 {target.author} 能发布该定义", layer="identity")
        coverage = self.coverage_for(login, target)
        if not coverage.allowed:
            raise PermissionDeniedError(
                "定义存在无法满足的数据依赖，不能对外发布",
                layer=coverage.blockers[0].layer, login=login, blockers=coverage.blockers,
            )
        target.status = "published"
        return target

    # ------------------------------------------------------------------
    # 授权评估
    # ------------------------------------------------------------------
    def coverage_for(self, login, revision, *, purpose=None):
        role_name = self._role_name(login)
        coverage = self.engine.evaluate(role_name, revision.lineage, purpose=purpose)
        coverage.login = login
        self.engine.evaluate_view_purpose(coverage, revision.purpose)
        return coverage

    def preview(self, login, name, revision=None):
        """告诉作者当前版本能分享给谁、阻碍落在哪一层。"""
        target = self.get_revision(name, revision) if revision else self.latest_revision(name)
        per_login = {}
        shareable = []
        for audience in sorted(self.assignments):
            coverage = self.coverage_for(audience, target)
            per_login[audience] = coverage
            if coverage.allowed:
                shareable.append(audience)
        lineage = target.lineage
        return PreviewReport(
            name=name, revision=target.revision,
            output_names=list(lineage.output_names),
            physical_columns=sorted(map(str, lineage.physical_columns)),
            required_facilities=sorted(lineage.facilities),
            open_scope=lineage.open_scope, purpose=target.purpose,
            shareable=sorted(shareable), per_login=per_login,
        )

    # ------------------------------------------------------------------
    # 分享（按版本授权，不随显示名流动）
    # ------------------------------------------------------------------
    def share(self, grantor, name, grantee, revision=None, *, note=""):
        target = self.get_revision(name, revision) if revision else self.latest_revision(name)
        self._assignment(grantor)
        self._assignment(grantee)
        if target.status != "published":
            raise PermissionDeniedError(
                "草稿或未通过依赖核实的定义不能对外分享", layer="sql",
                login=grantor,
            )
        # 分享者必须是作者、系统身份，或自身就能独立覆盖该定义的人，
        # 防止无权用户把别人的视图转发出去。
        grantor_coverage = self.coverage_for(grantor, target)
        if not (target.author == grantor or grantor == SYSTEM_AUTHOR
                or grantor_coverage.allowed):
            raise PermissionDeniedError(
                "分享者自身不具备该视图的数据依赖，不能代发分享",
                layer=grantor_coverage.blockers[0].layer,
                login=grantor, blockers=grantor_coverage.blockers,
            )
        coverage = self.coverage_for(grantee, target)
        status = "effective" if coverage.allowed else "pending"
        grant = ShareGrant(
            grant_id=self._next_grant, view=name, revision=target.revision,
            grantee=grantee, granted_by=grantor, created_at=self.clock,
            status=status, note=note,
        )
        self._next_grant += 1
        self.grants.append(grant)
        return grant, coverage

    def carry_grants(self, grantor, old_name, old_revision, new_name, new_revision):
        """把旧版本上无需改变的数据授权续办到新版本。

        只有新旧版本的数据依赖（物理列、厂区、用途）完全一致时才续办；
        来源不同的新版本不会凭名称自动取得旧受众。
        """
        old = self.get_revision(old_name, old_revision)
        new = self.get_revision(new_name, new_revision)
        if new.status != "published":
            raise PermissionDeniedError("新版本尚未发布，不能续办授权", layer="sql")
        if not self._same_dependencies(old, new):
            raise PermissionDeniedError(
                "新版本资料来源不同，授权不能凭名称自动续办，请逐户重新分享",
                layer="column",
            )
        carried = []
        for grant in self.grants:
            if grant.view != old_name or grant.revision != old_revision:
                continue
            if grant.granted_by != grantor and grantor != SYSTEM_AUTHOR:
                continue
            coverage = self.coverage_for(grant.grantee, new)
            duplicate = any(
                item.view == new_name and item.revision == new_revision
                and item.grantee == grant.grantee
                for item in self.grants
            )
            if duplicate:
                continue
            new_grant = ShareGrant(
                grant_id=self._next_grant, view=new_name, revision=new_revision,
                grantee=grant.grantee, granted_by=grantor, created_at=self.clock,
                status="effective" if coverage.allowed else "pending",
                note=f"续办自 {old_name}@{old_revision}",
            )
            self._next_grant += 1
            self.grants.append(new_grant)
            carried.append(new_grant)
        return carried

    @staticmethod
    def _same_dependencies(left, right):
        if left.purpose != right.purpose:
            return False
        if set(map(str, left.lineage.physical_columns)) != set(
                map(str, right.lineage.physical_columns)):
            return False
        if set(left.lineage.facilities) != set(right.lineage.facilities):
            return False
        if left.lineage.open_scope != right.lineage.open_scope:
            return False
        return {(d.name, d.revision) for d in left.lineage.view_dependencies} == {
            (d.name, d.revision) for d in right.lineage.view_dependencies}

    def _find_grant(self, login, name, revision):
        for grant in reversed(self.grants):
            if (grant.view == name and grant.revision == revision
                    and grant.grantee == login):
                return grant
        return None

    def _revalidate_grants(self):
        for grant in self.grants:
            if grant.status == "blocked":
                continue
            target = self.get_revision(grant.view, grant.revision)
            coverage = self.coverage_for(grant.grantee, target)
            grant.status = "effective" if coverage.allowed else "pending"

    # ------------------------------------------------------------------
    # 运行
    # ------------------------------------------------------------------
    def run(self, login, name, revision=None, *, purpose=None):
        target = self.get_revision(name, revision) if revision else self.latest_revision(name)
        coverage = self.coverage_for(login, target, purpose=purpose)
        grant = self._find_grant(login, name, target.revision)
        if not coverage.allowed:
            # 只返回与本人有关的提示，不暴露发布者或其他厂区的信息。
            raise PermissionDeniedError(
                self._reader_hint(coverage), layer=coverage.blockers[0].layer,
                login=login, blockers=coverage.blockers,
            )
        if target.author != login and grant is None:
            if not self._is_internal_allowed(login, target, coverage):
                raise PermissionDeniedError(
                    f"{login} 未取得视图 {name}@{target.revision} 的分享授权",
                    layer="share", login=login,
                )
        if grant is not None:
            grant.status = "effective"

        cache = self._usable_cache(target, coverage)
        if cache is not None:
            self.accesses.append(AccessRecord(
                login=login, view=name, revision=target.revision, at=self.clock,
                cache_id=cache.cache_id, granted_scope="cache",
            ))
            return RunResult(name, target.revision, list(cache.columns),
                             [dict(row) for row in cache.rows], cache.cache_id,
                             sorted(coverage.effective_facilities),
                             coverage.purpose, "cache")

        columns, rows, _lineage = self.executor.run(
            target.sql, effective_facilities=set(coverage.effective_facilities),
            view_resolver=self._pinned_resolver(target.lineage.view_dependencies),
        )
        self.accesses.append(AccessRecord(
            login=login, view=name, revision=target.revision, at=self.clock,
            cache_id=None, granted_scope="share" if grant else "direct",
        ))
        return RunResult(name, target.revision, columns, rows, None,
                         sorted(coverage.effective_facilities), coverage.purpose, "live")

    def _is_internal_allowed(self, login, target, coverage):
        """无需分享即可运行的情形。

        * 作者本人可进入自己的已发布定义；
        * 系统登记视图按读者角色重新过滤，合格读者可直接使用；
        * 厂区内部专用视图：只有能独立证明覆盖全部数据依赖的读者可直接使用
          （授权只给联合仓区时，有独立厂区权限的人仍可使用内部视图）；
          其他人即使拿到分享，也会在前面的覆盖评估处被拦下。
        """
        if target.author == login:
            return True
        if target.status != "published" or not coverage.allowed:
            return False
        if target.author == SYSTEM_AUTHOR:
            return True
        return self._independently_covered(target, login)

    def _independently_covered(self, target, login):
        """读者角色本身（不借助任何分享）即覆盖视图的全部列与厂区依赖。"""
        role_name = self._role_name(login)
        role_columns = self.engine.role_columns(role_name)
        for ref in target.lineage.physical_columns:
            if ref.column not in role_columns.get(ref.table, set()):
                return False
        if target.lineage.open_scope:
            return True
        withdrawn = {
            facility for _table, facility in self._withdrawn_pairs(role_name)
        }
        effective = self.engine.role_facilities(role_name) - withdrawn
        return set(target.lineage.facilities).issubset(effective)

    @staticmethod
    def _reader_hint(coverage):
        layers = {blocker.layer for blocker in coverage.blockers}
        if "withdrawal" in layers:
            return "部分厂区已收回共享，相关记录不再可用，请联系资料负责人重新处理"
        if "column" in layers:
            return "当前角色缺少该视图所需字段的用途许可，可申请列级授权或改用授权视图"
        if "facility" in layers:
            return "当前厂区范围不覆盖该视图所需记录"
        if "purpose" in layers:
            return "当前用途与视图授权用途不一致，请切换到登记用途后再运行"
        return "当前身份不满足视图运行条件"

    # ------------------------------------------------------------------
    # 物化与失效
    # ------------------------------------------------------------------
    def materialize(self, login, name, revision=None):
        target = self.get_revision(name, revision) if revision else self.latest_revision(name)
        coverage = self.coverage_for(login, target)
        if not coverage.allowed:
            raise PermissionDeniedError(
                self._reader_hint(coverage), layer=coverage.blockers[0].layer,
                login=login, blockers=coverage.blockers,
            )
        grant = self._find_grant(login, name, target.revision)
        if target.author != login and grant is None and not self._is_internal_allowed(
                login, target, coverage):
            raise PermissionDeniedError(
                f"{login} 未取得视图 {name}@{target.revision} 的分享授权，不能物化",
                layer="share", login=login,
            )
        columns, rows, _lineage = self.executor.run(
            target.sql, effective_facilities=set(coverage.effective_facilities),
            view_resolver=self._pinned_resolver(target.lineage.view_dependencies),
        )
        depends = [
            {"view": dep.name, "revision": dep.revision}
            for dep in target.lineage.view_dependencies
        ]
        cache = Materialization(
            cache_id=self._next_cache, view=name, revision=target.revision,
            depends=depends, facilities=sorted(coverage.effective_facilities),
            created_at=self.clock, produced_by=login,
            rows=rows, columns=columns, sequence=self._next_sequence,
            role=self._role_name(login),
        )
        self._next_cache += 1
        self._next_sequence += 1
        self.materializations.append(cache)
        return cache

    def _withdrawn_pairs(self, role_name):
        withdraw = self.policy_data.get("withdraw")
        if not withdraw or role_name not in withdraw.get("roles", ()):
            return set()
        if self.clock < withdraw["effective"]:
            return set()
        return {(withdraw["table"], facility) for facility in withdraw["facilities"]}

    def _is_cache_stale(self, cache):
        if cache.stale:
            return True
        target = self.get_revision(cache.view, cache.revision)
        # 依赖视图在缓存产出之后被同名新版本替换才失效；缓存之前就存在的
        # 历史版本差异属于版本固定（pinned），不影响该缓存的安全证明。
        for dep in target.lineage.view_dependencies:
            for revision in self.views[dep.name]:
                if revision.revision == dep.revision:
                    continue
                if revision.sequence <= cache.sequence:
                    continue
                return True
        withdrawn = self._withdrawn_pairs(cache.role) if cache.role else set()
        if withdrawn:
            touched_tables = {ref.table for ref in target.lineage.physical_columns}
            for table, facility in withdrawn:
                if table in touched_tables and facility in cache.facilities:
                    return True
        return False

    def _usable_cache(self, target, coverage):
        for cache in reversed(self.materializations):
            if cache.view != target.name or cache.revision != target.revision:
                continue
            if not cache.replayable or self._is_cache_stale(cache):
                continue
            # 厂区集合必须严格相等：窄缓存不能被宽角色当成完整结果，
            # 宽缓存也不能漏进厂区范围更窄的读者。
            if set(cache.facilities) != set(coverage.effective_facilities):
                continue
            return cache
        return None

    def affected_inventory(self):
        """找出撤回/版本替换后确实受影响的定义、缓存与分享，保留可独立证明安全的入口。"""
        affected_revisions = set()
        stale_caches = []
        blocked_grants = []
        for cache in self.materializations:
            if self._is_cache_stale(cache):
                stale_caches.append(cache)
                affected_revisions.add((cache.view, cache.revision))
        # 仍被缓存或分享引用、但依赖版本已被同名新版本替换的定义。
        active_pairs = {
            (cache.view, cache.revision) for cache in self.materializations
        } | {(grant.view, grant.revision) for grant in self.grants}
        for name, revision_no in active_pairs:
            revision = self.get_revision(name, revision_no)
            for dep in revision.lineage.view_dependencies:
                if self.latest_revision(dep.name).revision != dep.revision:
                    affected_revisions.add((name, revision_no))
        for grant in self.grants:
            target = self.get_revision(grant.view, grant.revision)
            coverage = self.coverage_for(grant.grantee, target)
            if not coverage.allowed:
                blocked_grants.append(grant)
        return {
            "revisions": sorted(affected_revisions),
            "stale_materializations": stale_caches,
            "blocked_grants": blocked_grants,
        }

    def reprocess(self):
        """标记失效缓存与受阻分享；仍可独立证明安全的其他入口不动。"""
        inventory = self.affected_inventory()
        for cache in inventory["stale_materializations"]:
            cache.stale = True
        for grant in inventory["blocked_grants"]:
            grant.status = "blocked" if grant.status == "blocked" else "pending"
        return inventory

    # ------------------------------------------------------------------
    # 厂区资料负责人审计
    # ------------------------------------------------------------------
    def facility_report(self, login, facility):
        assignment = self._assignment(login)
        if assignment.get("authority") != facility:
            raise PermissionDeniedError(
                f"{login} 不是厂区 {facility} 的资料负责人，不能查阅该厂审计资料",
                layer="facility", login=login,
            )
        dependent_views = []
        for name, revisions in self.views.items():
            for revision in revisions:
                footprint = revision.footprint()
                if facility in footprint or (revision.lineage.open_scope and not footprint):
                    dependent_views.append({
                        "view": name, "revision": revision.revision,
                        "author": revision.author, "status": revision.status,
                    })
        consumers = {}
        for access in self.accesses:
            target = self.get_revision(access.view, access.revision)
            if self._revision_touches_facility(target, facility):
                key = (access.view, access.revision)
                consumers.setdefault(key, set()).add(access.login)
        usage = [
            {"view": view, "revision": revision, "logins": sorted(logins)}
            for (view, revision), logins in sorted(consumers.items())
        ]
        pending_shares = []
        for grant in self.grants:
            target = self.get_revision(grant.view, grant.revision)
            if not self._revision_touches_facility(target, facility):
                continue
            if grant.status in ("pending", "blocked"):
                pending_shares.append({
                    "grant_id": grant.grant_id, "view": grant.view,
                    "revision": grant.revision, "grantee": grant.grantee,
                    "status": grant.status,
                })
        reprocessing = []
        for cache in self.materializations:
            target = self.get_revision(cache.view, cache.revision)
            if not self._revision_touches_facility(target, facility):
                continue
            if self._is_cache_stale(cache) or cache.stale:
                reprocessing.append({
                    "cache_id": cache.cache_id, "view": cache.view,
                    "revision": cache.revision, "facilities": list(cache.facilities),
                })
        return {
            "facility": facility,
            "dependent_views": dependent_views,
            "actual_usage": usage,
            "pending_shares": pending_shares,
            "outputs_reprocessing": reprocessing,
        }

    @staticmethod
    def _revision_touches_facility(revision, facility):
        footprint = revision.footprint()
        return facility in footprint or (revision.lineage.open_scope and not footprint)

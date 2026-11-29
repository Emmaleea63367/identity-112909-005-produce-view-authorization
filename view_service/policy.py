"""角色授权评估。

授权同时满足才成立：

* column：角色在当前用途下持有对应物理表的列许可；
* facility：角色的厂区范围覆盖依赖记录的厂区，开放厂区范围的视图在运行时
  仍按读者自己的厂区范围做行级过滤；
* purpose：读者运行时声明的用途必须与角色登记用途、视图固化的用途一致；
* withdrawal：仓点收回共享后，被点名的角色在生效时刻起失去对应表/厂区记录。
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Blocker:
    layer: str
    message: str
    subjects: tuple = ()


@dataclass
class Coverage:
    login: str
    role: str
    purpose: str
    allowed: bool
    blockers: list = field(default_factory=list)
    allowed_columns: set = field(default_factory=set)
    denied_columns: set = field(default_factory=set)
    effective_facilities: set = field(default_factory=set)
    required_facilities: set = field(default_factory=set)
    open_scope: bool = False

    def blocker_layers(self):
        return sorted({blocker.layer for blocker in self.blockers})


class PolicyEngine:
    def __init__(self, policy, clock=0):
        self.policy = policy
        self.table_policy = policy["table-policy"]
        self.roles = policy["roles"]
        self.clock = clock

    def with_clock(self, clock):
        return PolicyEngine(self.policy, clock)

    # ---------- 角色资料 ----------
    def role_of(self, assignment):
        return self.roles[assignment["role"]]

    def role_facilities(self, role_name):
        return set(self.roles[role_name].get("facilities", ()))

    def role_columns(self, role_name):
        granted = {}
        for table, columns in self.roles[role_name].get("columns", {}).items():
            granted[table] = set(columns)
        return granted

    def withdrawn_facilities(self, role_name, table, clock=None):
        """角色在某物理表上已被收回的厂区集合。"""
        clock = self.clock if clock is None else clock
        result = set()
        withdraw = self.policy.get("withdraw")
        if not withdraw:
            return result
        if role_name not in withdraw.get("roles", ()):
            return result
        if withdraw.get("table") != table:
            return result
        if clock >= withdraw["effective"]:
            result.update(withdraw["facilities"])
        return result

    # ---------- 覆盖评估 ----------
    def evaluate(self, role_name, lineage, *, purpose=None, clock=None,
                 extra_columns=None, extra_facilities=None):
        """评估某角色对一组数据依赖的覆盖情况（不抛异常，返回 Coverage）。"""
        clock = self.clock if clock is None else clock
        role = self.roles[role_name]
        session_purpose = purpose or role["purpose"]
        blockers = []
        granted_columns = self.role_columns(role_name)
        role_facilities = self.role_facilities(role_name)
        required_columns = set(lineage.physical_columns)
        if extra_columns:
            required_columns.update(extra_columns)
        allowed_columns = set()
        denied_columns = set()
        for ref in sorted(required_columns, key=str):
            if ref.column in granted_columns.get(ref.table, set()):
                allowed_columns.add(ref)
            else:
                denied_columns.add(ref)
                blockers.append(Blocker(
                    "column",
                    f"角色 {role_name} 未取得 {ref} 的列许可",
                    (str(ref),),
                ))

        required_facilities = set(lineage.facilities)
        if extra_facilities:
            required_facilities.update(extra_facilities)
        withdrawn_now = set()
        for table in {ref.table for ref in required_columns}:
            withdrawn_now.update(
                (table, facility)
                for facility in self.withdrawn_facilities(role_name, table, clock)
            )
        effective = set(role_facilities)
        withdrawn_facility_set = {facility for _table, facility in withdrawn_now}
        for facility in withdrawn_facility_set:
            effective.discard(facility)
        # 开放厂区范围的视图：撤回表现为运行时厂区收缩，记录被行级过滤掉，
        # 不构成硬拒绝；明确点名要这些厂区记录的封闭视图才阻断。
        hard_missing = (required_facilities - effective) if not lineage.open_scope else set()
        if hard_missing:
            blockers.append(Blocker(
                "facility",
                f"角色 {role_name} 的厂区范围不覆盖 {sorted(hard_missing)}",
                tuple(sorted(hard_missing)),
            ))
        if withdrawn_now and (hard_missing or not lineage.open_scope):
            blockers.append(Blocker(
                "withdrawal",
                f"共享已收回：{sorted(f'{table}:{facility}' for table, facility in withdrawn_now)}",
                tuple(sorted(f"{table}.{facility}" for table, facility in withdrawn_now)),
            ))
        if session_purpose != role["purpose"]:
            blockers.append(Blocker(
                "purpose",
                f"用途 {session_purpose} 与角色登记用途 {role['purpose']} 不一致",
                (session_purpose,),
            ))
        coverage = Coverage(
            login="", role=role_name, purpose=session_purpose,
            allowed=not blockers, blockers=blockers,
            allowed_columns=allowed_columns, denied_columns=denied_columns,
            effective_facilities=effective,
            required_facilities=required_facilities,
            open_scope=lineage.open_scope,
        )
        return coverage

    def evaluate_view_purpose(self, coverage, view_purpose):
        """视图固化用途必须与读者运行用途相容（系统视图不绑用途）。"""
        if view_purpose is not None and view_purpose != coverage.purpose:
            coverage.blockers.append(Blocker(
                "purpose",
                f"视图用途 {view_purpose} 与当前用途 {coverage.purpose} 不一致",
                (view_purpose,),
            ))
            coverage.allowed = False
        else:
            coverage.allowed = not coverage.blockers
        return coverage

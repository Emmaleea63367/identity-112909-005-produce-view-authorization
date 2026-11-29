"""视图定义的数据依赖分析。

目标是让服务能回答三个问题：

1. 定义实际碰到了哪些物理表的哪些列（包括只用于 WHERE/JOIN/GROUP BY/ORDER BY
   而没有出现在 SELECT 列表里的列），杜绝借别名、联接、过滤、分组、排序偷渡；
2. 定义触达了哪些厂区行（WHERE 里对 scope_column 的等值约束，加上嵌套视图）；
3. 定义依赖哪些已登记视图的哪个版本。

任何无法解释的来源或列都抛 :class:`UnsupportedSqlError` /
:class:`UnknownColumnError`，对应“无法核实数据依赖的定义不能对外发布”。
"""

from dataclasses import dataclass, field

from .errors import UnknownColumnError, UnsupportedSqlError
from .sql_parser import (
    Between,
    Binary,
    ColumnRef,
    FunctionCall,
    InList,
    IsNull,
    Join,
    Literal,
    OrderTerm,
    Select,
    Star,
    SubQuery,
    TableRef,
    Unary,
    parse_select,
)


@dataclass(frozen=True)
class PhysicalColumn:
    table: str
    column: str

    def __str__(self):
        return f"{self.table}.{self.column}"


@dataclass(frozen=True)
class ViewDependency:
    name: str
    revision: int
    physical_columns: tuple
    facilities: tuple


@dataclass
class Lineage:
    """一条视图定义经完整展开后的依赖画像。"""

    output_names: list = field(default_factory=list)
    output_sources: dict = field(default_factory=dict)
    physical_columns: set = field(default_factory=set)
    facilities: set = field(default_factory=set)
    view_dependencies: set = field(default_factory=set)
    open_scope: bool = True

    def tables(self):
        return sorted({ref.table for ref in self.physical_columns})


@dataclass
class _Binding:
    alias: str
    kind: str  # physical / subquery / cte / view
    columns: tuple
    source: object = None  # TableRef、SubQuery 或 CTE
    lineage: Lineage | None = None
    facilities: set = field(default_factory=set)
    open_scope: bool = True


def iter_expr_nodes(node):
    """深度优先遍历表达式 AST（含 OrderTerm 包装）。"""
    if isinstance(node, OrderTerm):
        yield from iter_expr_nodes(node.expr)
        return
    yield node
    for child in _children(node):
        yield from iter_expr_nodes(child)


def _children(node):
    if isinstance(node, Unary):
        return (node.expr,)
    if isinstance(node, Binary):
        return node.left, node.right
    if isinstance(node, FunctionCall):
        return node.args
    if isinstance(node, InList):
        return (node.expr, *node.values)
    if isinstance(node, Between):
        return node.expr, node.low, node.high
    if isinstance(node, IsNull):
        return (node.expr,)
    return ()


def _conjuncts(node):
    if isinstance(node, Binary) and node.op == "AND":
        return _conjuncts(node.left) + _conjuncts(node.right)
    return [node]


class LineageAnalyzer:
    """结合表策略和已登记视图解析一条 SQL 的全部依赖。"""

    def __init__(self, table_policy, view_resolver):
        self.table_policy = table_policy
        # view_resolver(name) -> (revision, sql, bound_lineage) 或 None
        self.view_resolver = view_resolver
        self._visiting = set()

    def analyze(self, sql):
        select = parse_select(sql)
        return self.analyze_node(select)

    def analyze_node(self, select):
        return self._analyze_select(select, ctes={})

    # ---------- SELECT 层级 ----------
    def _analyze_select(self, select, ctes):
        lineage = Lineage()
        bindings = {}
        if select.ctes:
            ctes = dict(ctes)
            for cte in select.ctes:
                if cte.name in bindings or cte.name in ctes:
                    raise UnsupportedSqlError(f"临时视图名重复：{cte.name}")
                cte_lineage = self._analyze_select(cte.query, ctes)
                columns = cte.columns or tuple(cte_lineage.output_names)
                if cte.columns and set(cte.columns) != set(cte_lineage.output_names):
                    raise UnknownColumnError(f"CTE {cte.name} 的列清单与定义不一致")
                ctes[cte.name] = _Binding(
                    cte.name, "cte", columns, source=cte, lineage=cte_lineage,
                    facilities=set(cte_lineage.facilities), open_scope=cte_lineage.open_scope,
                )
        if select.from_ is not None:
            self._bind_relation(select.from_, bindings, ctes, lineage)
        scope = _Scope(bindings, self.table_policy)

        # WHERE：先抽出厂区等值约束，再收集物理列。
        if select.where is not None:
            constrained = self._extract_facility_constraints(select.where, bindings)
            lineage.facilities.update(constrained)
            self._collect_expr(select.where, scope, lineage)

        # 聚合查询的分组列必须可解释。
        for expr in select.group_by:
            self._collect_expr(expr, scope, lineage)
        for term in select.order_by:
            self._collect_expr(term, scope, lineage)

        used_names = set()
        for index, item in enumerate(select.outputs):
            name = self._output_name(item, index)
            if name in used_names:
                raise UnsupportedSqlError(f"输出列名重复：{name}")
            used_names.add(name)
            sources = self._collect_expr(item.expr, scope, lineage)
            lineage.output_names.append(name)
            lineage.output_sources[name] = sources

        # 物理表的 scope_column 即使未显式引用，也属于行级依赖。
        for binding in bindings.values():
            if binding.kind == "physical":
                table = binding.source.name
                scope_column = self.table_policy[table]["scope_column"]
                lineage.physical_columns.add(PhysicalColumn(table, scope_column))

        # 汇总嵌套来源的厂区范围。
        constrained_tables = self._constrained_physical_tables(select.where, bindings)
        for binding in bindings.values():
            if binding.kind == "physical":
                table = binding.source.name
                scope_column = self.table_policy[table]["scope_column"]
                if table not in constrained_tables:
                    lineage.open_scope = False
            else:
                lineage.physical_columns.update(binding.lineage.physical_columns)
                if not binding.lineage.open_scope:
                    lineage.open_scope = False
                if binding.open_scope and not binding.lineage.facilities:
                    continue
                lineage.facilities.update(binding.facilities)
        if not lineage.open_scope and not lineage.facilities:
            lineage.open_scope = True
        return lineage

    def _bind_relation(self, relation, bindings, ctes, lineage):
        if isinstance(relation, Join):
            self._bind_relation(relation.left, bindings, ctes, lineage)
            if relation.right is not None:
                self._bind_relation(relation.right, bindings, ctes, lineage)
            if relation.on is not None:
                scope = _Scope(bindings, self.table_policy)
                self._collect_expr(relation.on, scope, lineage)
            return
        alias = relation.alias or (relation.name if isinstance(relation, TableRef) else None)
        if alias in bindings:
            raise UnsupportedSqlError(f"来源别名重复：{alias}")
        if isinstance(relation, SubQuery):
            sub_lineage = self._analyze_select(relation.query, ctes)
            bindings[alias] = _Binding(
                alias, "subquery", tuple(sub_lineage.output_names),
                source=relation, lineage=sub_lineage,
                facilities=set(sub_lineage.facilities), open_scope=sub_lineage.open_scope,
            )
            return
        if not isinstance(relation, TableRef):  # pragma: no cover - 防御性分支
            raise UnsupportedSqlError("无法解释的 FROM 来源")
        if relation.name in ctes:
            target = ctes[relation.name]
            bindings[alias] = _Binding(
                alias, "cte", target.columns, source=relation, lineage=target.lineage,
                facilities=set(target.facilities), open_scope=target.open_scope,
            )
            return
        if relation.name in self.table_policy:
            policy = self.table_policy[relation.name]
            bindings[alias] = _Binding(
                alias, "physical", tuple(policy["columns"]), source=relation,
                facilities=set(), open_scope=True,
            )
            return
        resolved = self.view_resolver(relation.name)
        if resolved is None:
            raise UnknownColumnError(f"未登记的来源：{relation.name}")
        revision, _sql, view_lineage = resolved
        if relation.name in self._visiting:
            raise UnsupportedSqlError(f"视图 {relation.name} 存在循环组合")
        self._visiting.add(relation.name)
        try:
            bindings[alias] = _Binding(
                alias, "view", tuple(view_lineage.output_names), source=relation,
                lineage=view_lineage,
                facilities=set(view_lineage.facilities), open_scope=view_lineage.open_scope,
            )
            lineage.view_dependencies.add(ViewDependency(
                relation.name, revision,
                tuple(sorted(view_lineage.physical_columns, key=str)),
                tuple(sorted(view_lineage.facilities)),
            ))
        finally:
            self._visiting.discard(relation.name)

    # ---------- 表达式与列解析 ----------
    def _collect_expr(self, node, scope, lineage):
        sources = set()
        for part in iter_expr_nodes(node):
            if isinstance(part, ColumnRef):
                sources.update(scope.resolve(part))
            elif isinstance(part, Star):
                # COUNT(*) 内的星号无列依赖；裸星号在输出阶段已被解析器拒绝。
                continue
        lineage.physical_columns.update(sources)
        return sources

    def _output_name(self, item, index):
        if item.alias:
            return item.alias
        expr = item.expr
        if isinstance(expr, ColumnRef):
            return expr.name
        if isinstance(expr, FunctionCall):
            args = "_".join(
                arg.name if isinstance(arg, ColumnRef) else f"c{index}"
                for index, arg in enumerate(expr.args)
            ) or "star"
            return f"{expr.name.lower()}_{args}"
        return f"column_{index + 1}"
    # ---------- 厂区约束 ----------
    def _extract_facility_constraints(self, where, bindings):
        facilities = set()
        for clause in _conjuncts(where):
            if not isinstance(clause, Binary) or clause.op not in ("=", "=="):
                continue
            left, right = clause.left, clause.right
            for column, literal in ((left, right), (right, left)):
                if not isinstance(column, ColumnRef) or not isinstance(literal, Literal):
                    continue
                if literal.kind != "string":
                    continue
                binding = bindings.get(column.table) if column.table else self._find_binding(
                    bindings, column.name)
                if binding is None or binding.kind != "physical":
                    continue
                table = binding.source.name
                if column.name == self.table_policy[table]["scope_column"]:
                    facilities.add(literal.value)
                    binding.facilities.add(literal.value)
        return facilities

    def _constrained_physical_tables(self, where, bindings):
        if where is None:
            return set()
        tables = set()
        for clause in _conjuncts(where):
            if not isinstance(clause, Binary) or clause.op not in ("=", "=="):
                continue
            for column in (clause.left, clause.right):
                if isinstance(column, ColumnRef):
                    binding = bindings.get(column.table) if column.table else None
                    if binding and binding.kind == "physical":
                        table = binding.source.name
                        if column.name == self.table_policy[table]["scope_column"]:
                            tables.add(table)
        return tables

    def _find_binding(self, bindings, column_name):
        matches = [binding for binding in bindings.values() if column_name in binding.columns]
        if len(matches) > 1:
            raise UnknownColumnError(f"列 {column_name} 有多个来源，必须用别名限定")
        return matches[0] if matches else None


class _Scope:
    """按 FROM 绑定解析列引用，并展开到物理列集合。"""

    def __init__(self, bindings, table_policy):
        self.bindings = bindings
        self.table_policy = table_policy

    def resolve(self, ref):
        if ref.table is not None:
            binding = self.bindings.get(ref.table)
            if binding is None:
                raise UnknownColumnError(f"未知的表别名：{ref.table}")
            return self._resolve_in_binding(binding, ref.name)
        matches = [binding for binding in self.bindings.values() if ref.name in binding.columns]
        if not matches:
            raise UnknownColumnError(f"未知列：{ref.name}")
        if len(matches) > 1:
            raise UnknownColumnError(f"列 {ref.name} 有多个来源，必须用别名限定")
        return self._resolve_in_binding(matches[0], ref.name)

    def _resolve_in_binding(self, binding, column_name):
        if column_name not in binding.columns:
            raise UnknownColumnError(f"{binding.alias} 上不存在列 {column_name}")
        if binding.kind == "physical":
            table = binding.source.name
            if column_name not in self.table_policy[table]["columns"]:
                raise UnknownColumnError(f"表 {table} 没有登记列 {column_name}")
            return {PhysicalColumn(table, column_name)}
        return set(binding.lineage.output_sources.get(column_name, set()))


def analyze_sql(sql, table_policy, view_resolver):
    """对外入口：返回一条 SQL 的 :class:`Lineage`。"""
    analyzer = LineageAnalyzer(table_policy, view_resolver)
    select = parse_select(sql) if isinstance(sql, str) else sql
    return analyzer.analyze_node(select)


def analyze_node(select, table_policy, view_resolver):
    """对已解析 AST 做依赖分析。"""
    return LineageAnalyzer(table_policy, view_resolver).analyze_node(select)

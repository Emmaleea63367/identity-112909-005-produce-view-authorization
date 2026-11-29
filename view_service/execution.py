"""只读执行引擎。

核心安全动作是“来源重写”：读者 SQL 里的每个物理表都被换成一个只暴露其有效
厂区记录的临时视图，每个已登记视图也按其登记 SQL 建成临时视图。这样无论
WHERE、JOIN、GROUP BY 还是 ORDER BY 怎么写，读者无权使用的厂区记录都没有机会
进入联接或聚合。
"""

import sqlite3

from .errors import UnsupportedSqlError
from .lineage import analyze_sql
from .sql_parser import (
    Join,
    Select,
    SubQuery,
    TableRef,
    parse_select,
    quote_ident,
    render,
)


class ExecutionEngine:
    def __init__(self, ledger_path, table_policy):
        self.ledger_path = ledger_path
        self.table_policy = table_policy
        self._counter = 0

    def _fresh_connection(self):
        # file: URI + mode=ro 保证执行侧无法回写台账；路径转绝对并转义，
        # 防止相对路径或含特殊字符的文件名破坏 URI 解析。
        from pathlib import Path

        absolute = Path(self.ledger_path).resolve().as_uri()
        connection = sqlite3.connect(f"{absolute}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        return connection

    def run(self, sql, *, effective_facilities, view_resolver, params=None):
        """执行一条视图 SQL，返回 (输出列名, 行字典列表)。"""
        top = parse_select(sql)
        lineage = analyze_sql(sql, self.table_policy, view_resolver)
        with self._fresh_connection() as connection:
            relation_map = self._build_relations(
                connection, top, effective_facilities, view_resolver
            )
            rewritten = self._rewrite(top, relation_map)
            statement = render(rewritten)
            cursor = connection.execute(statement, params or {})
            columns = [description[0] for description in cursor.description]
            rows = [dict(row) for row in cursor.fetchall()]
        return columns, rows, lineage

    # ---------- 临时视图构建 ----------
    def _unique_name(self, prefix):
        self._counter += 1
        return f"vs_{prefix}_{self._counter}"

    def _build_relations(self, connection, select, effective_facilities, view_resolver):
        """为 AST 中每个物理表/登记视图准备好临时视图，返回 TableRef 替换映射。"""
        relation_map = {}
        built_views = {}
        cte_names = {cte.name for cte in select.ctes}

        def build_for(node):
            if isinstance(node, Select):
                for cte in node.ctes:
                    build_for(cte.query)
                if node.from_ is not None:
                    build_for(node.from_)
                return
            if isinstance(node, SubQuery):
                build_for(node.query)
                return
            if isinstance(node, Join):
                build_for(node.left)
                if node.right is not None:
                    build_for(node.right)
                return
            if not isinstance(node, TableRef):
                return
            if node.name in cte_names:
                return
            if node.name in self.table_policy:
                physical_name = self._physical_view(connection, node.name,
                                                    effective_facilities)
                relation_map[id(node)] = physical_name
                return
            resolved = view_resolver(node.name)
            if resolved is None:
                raise UnsupportedSqlError(f"未登记的来源：{node.name}")
            revision, view_sql, _lineage = resolved
            # 同一视图名可能存在多个版本，临时视图按“名+版本”隔离，
            # 避免嵌套定义被同名新版本污染。
            cache_key = (node.name, revision)
            if cache_key not in built_views:
                view_ast = parse_select(view_sql)
                nested_map = self._build_relations(
                    connection, view_ast, effective_facilities, view_resolver
                )
                temp_name = self._unique_name(f"view_{node.name}_{revision}")
                inner_sql = render(self._rewrite(view_ast, nested_map))
                connection.execute(
                    f"CREATE TEMP VIEW {quote_ident(temp_name)} AS {inner_sql}"
                )
                built_views[cache_key] = temp_name
            relation_map[id(node)] = built_views[cache_key]

        build_for(select)
        return relation_map

    def _physical_view(self, connection, table, effective_facilities):
        scope_column = self.table_policy[table]["scope_column"]
        allowed_columns = self.table_policy[table]["columns"]
        temp_name = self._unique_name(f"tbl_{table}")
        column_list = ", ".join(quote_ident(column) for column in allowed_columns)
        if effective_facilities:
            literals = ", ".join(
                "'" + str(facility).replace("'", "''") + "'"
                for facility in sorted(effective_facilities)
            )
            connection.execute(
                f"CREATE TEMP VIEW {quote_ident(temp_name)} AS "
                f"SELECT {column_list} FROM {quote_ident(table)} "
                f"WHERE {quote_ident(scope_column)} IN ({literals})"
            )
        else:
            connection.execute(
                f"CREATE TEMP VIEW {quote_ident(temp_name)} AS "
                f"SELECT {column_list} FROM {quote_ident(table)} WHERE 0"
            )
        return temp_name

    def _rewrite(self, node, relation_map):
        """复制 AST，并把物理表/视图 TableRef 指向临时视图名。"""
        if isinstance(node, Select):
            return Select(
                outputs=node.outputs,
                from_=self._rewrite(node.from_, relation_map) if node.from_ is not None else None,
                where=node.where,
                group_by=node.group_by,
                order_by=node.order_by,
                limit=node.limit,
                ctes=node.ctes,
            )
        if isinstance(node, SubQuery):
            return SubQuery(self._rewrite(node.query, relation_map), node.alias)
        if isinstance(node, Join):
            return Join(
                self._rewrite(node.left, relation_map),
                node.join_type,
                self._rewrite(node.right, relation_map) if node.right is not None else None,
                node.on,
            )
        if isinstance(node, TableRef):
            new_name = relation_map.get(id(node), node.name)
            return TableRef(new_name, node.alias or node.name)
        return node

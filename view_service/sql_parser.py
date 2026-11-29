"""受限只读 SQL 的递归下降解析与 AST 渲染。

解析器只接受 README 约定的语法子集。AST 同时承担两件事：

1. 供 ``lineage`` 做数据依赖（列、厂区、嵌套视图）分析；
2. 供执行器重写物理表来源（把物理表换成按厂区过滤后的临时视图）后重新渲染。

因此渲染必须保持确定性，不依赖原始文本里的大小写或多余空白。
"""

from dataclasses import dataclass

from .errors import UnsupportedSqlError
from .tokenizer import tokenize

# 明确允许的运算与函数，其余全部拒绝。
AGG_FUNCTIONS = {"COUNT", "SUM"}
COMPARE_OPS = {"=", "==", "!=", "<>", "<", "<=", ">", ">="}
ADD_OPS = {"+", "-"}
MUL_OPS = {"*", "/"}
SORT_OPS = {"ASC", "DESC"}


@dataclass(frozen=True)
class CTE:
    name: str
    query: "Select"
    columns: tuple


@dataclass(frozen=True)
class TableRef:
    name: str
    alias: str | None
    is_view: bool = False  # 由解析后的绑定阶段填写


@dataclass(frozen=True)
class SubQuery:
    query: "Select"
    alias: str


@dataclass(frozen=True)
class Join:
    left: object
    join_type: str  # FROM / INNER / LEFT
    right: object | None
    on: object | None


@dataclass(frozen=True)
class Select:
    outputs: tuple  # (OutputItem, ...)
    from_: object | None
    where: object | None
    group_by: tuple
    order_by: tuple
    limit: int | None
    ctes: tuple = ()


@dataclass(frozen=True)
class OutputItem:
    expr: object
    alias: str | None  # 输出列名；未起别名时给出规范名


@dataclass(frozen=True)
class ColumnRef:
    table: str | None
    name: str


@dataclass(frozen=True)
class Literal:
    value: object  # int / float / str / None
    kind: str  # number / string / null


@dataclass(frozen=True)
class Star:
    table: str | None = None


@dataclass(frozen=True)
class FunctionCall:
    name: str
    args: tuple
    distinct: bool


@dataclass(frozen=True)
class Unary:
    op: str
    expr: object


@dataclass(frozen=True)
class Binary:
    op: str
    left: object
    right: object


@dataclass(frozen=True)
class InList:
    expr: object
    values: tuple
    negated: bool


@dataclass(frozen=True)
class Between:
    expr: object
    low: object
    high: object
    negated: bool


@dataclass(frozen=True)
class IsNull:
    expr: object
    negated: bool


@dataclass(frozen=True)
class OrderTerm:
    expr: object
    direction: str


class Parser:
    def __init__(self, sql):
        self.sql = sql
        self.tokens = tokenize(sql)
        self.pos = 0

    # ---------- 记号工具 ----------
    def peek(self, offset=0):
        index = self.pos + offset
        if index < len(self.tokens):
            return self.tokens[index]
        return None

    def take(self):
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def at_keyword(self, *words):
        token = self.peek()
        return token is not None and token.kind == "keyword" and token.value in words

    def at_punct(self, mark):
        token = self.peek()
        return token is not None and token.kind == "punct" and token.value == mark

    def expect_keyword(self, word):
        token = self.peek()
        if token is None or token.kind != "keyword" or token.value != word:
            raise self._fail(f"应当出现关键字 {word}")
        return self.take()

    def expect_punct(self, mark):
        token = self.peek()
        if token is None or token.kind != "punct" or token.value != mark:
            raise self._fail(f"应当出现 {mark}")
        return self.take()

    def consume_keyword(self, word):
        if self.at_keyword(word):
            self.take()
            return True
        return False

    def _fail(self, reason):
        return UnsupportedSqlError(f"{reason}：{self.sql!r}")

    # ---------- 入口 ----------
    def parse(self):
        ctes = ()
        if self.at_keyword("WITH"):
            ctes = self._parse_with()
        query = self._parse_select()
        if self.peek() is not None:
            if self.at_punct(";"):
                self.take()
            if self.peek() is not None:
                raise self._fail("只允许单条 SELECT 语句")
        return Select(query.outputs, query.from_, query.where, query.group_by,
                      query.order_by, query.limit, ctes=ctes)

    def _parse_with(self):
        self.expect_keyword("WITH")
        if self.consume_keyword("RECURSIVE"):
            raise self._fail("不接受递归 WITH")
        ctes = []
        while True:
            name_token = self.peek()
            if name_token is None or name_token.kind != "ident":
                raise self._fail("WITH 后应为临时视图名")
            name = self.take().value
            columns = ()
            if self.at_punct("("):
                self.take()
                columns = []
                while True:
                    token = self.take()
                    if token.kind != "ident":
                        raise self._fail("CTE 列名必须是标识符")
                    columns.append(token.value)
                    if self.at_punct(","):
                        self.take()
                        continue
                    break
                self.expect_punct(")")
                columns = tuple(columns)
            self.expect_keyword("AS")
            self.expect_punct("(")
            inner = self._parse_select()
            self.expect_punct(")")
            ctes.append(CTE(name, inner, columns))
            if self.at_punct(","):
                self.take()
                continue
            break
        return tuple(ctes)

    def _parse_select(self):
        self.expect_keyword("SELECT")
        if self.at_keyword("DISTINCT", "ALL"):
            raise self._fail("本阶段不支持 DISTINCT/ALL")
        outputs = self._parse_outputs()
        from_relation = None
        where = None
        group_by = ()
        order_by = ()
        limit = None
        if self.consume_keyword("FROM"):
            from_relation = self._parse_from()
        if self.consume_keyword("WHERE"):
            where = self._parse_expression()
        if self.at_keyword("GROUP"):
            self.take()
            self.expect_keyword("BY")
            group_by = self._parse_expr_list()
        if self.at_keyword("HAVING"):
            raise self._fail("本阶段不支持 HAVING")
        if self.at_keyword("ORDER"):
            self.take()
            self.expect_keyword("BY")
            order_by = self._parse_order()
        if self.consume_keyword("LIMIT"):
            token = self.take()
            if token.kind != "number" or not token.value.isdigit():
                raise self._fail("LIMIT 必须是非负整数")
            limit = int(token.value)
        if self.at_keyword("UNION", "EXCEPT", "INTERSECT"):
            raise self._fail("本阶段不支持集合运算")
        return Select(tuple(outputs), from_relation, where, tuple(group_by),
                      tuple(order_by), limit)

    def _parse_outputs(self):
        items = []
        while True:
            if self.at_punct("*"):
                raise self._fail("不接受 SELECT *，请显式列出输出列")
            expr = self._parse_expression()
            if isinstance(expr, Star):
                raise self._fail("不接受 SELECT *，请显式列出输出列")
            alias = None
            if self.consume_keyword("AS"):
                alias = self._take_alias_name()
            elif self.peek() and self.peek().kind == "ident":
                alias = self.take().value
            items.append(OutputItem(expr, alias))
            if self.at_punct(","):
                self.take()
                continue
            break
        return items

    def _take_alias_name(self):
        token = self.take()
        if token.kind != "ident":
            raise self._fail("别名必须是标识符")
        return token.value

    # ---------- FROM / JOIN ----------
    def _parse_from(self):
        relation = self._parse_relation()
        join = Join(relation, "FROM", None, None)
        while True:
            if self.at_punct(","):
                self.take()
                right = self._parse_relation()
                join = Join(join, "INNER", right, None)
                continue
            join_type = None
            if self.consume_keyword("INNER"):
                self.expect_keyword("JOIN")
                join_type = "INNER"
            elif self.consume_keyword("LEFT"):
                self.consume_keyword("OUTER")
                self.expect_keyword("JOIN")
                join_type = "LEFT"
            elif self.consume_keyword("JOIN"):
                join_type = "INNER"
            else:
                if self.at_keyword("RIGHT", "FULL", "CROSS"):
                    raise self._fail("只支持 INNER/LEFT JOIN")
                break
            right = self._parse_relation()
            on = None
            if self.consume_keyword("ON"):
                on = self._parse_expression()
            join = Join(join, join_type, right, on)
        return join

    def _parse_relation(self):
        if self.at_punct("("):
            self.take()
            if self.at_keyword("SELECT", "WITH"):
                inner = self._parse_select() if self.at_keyword("SELECT") else self.parse()
                self.expect_punct(")")
                alias = None
                if self.consume_keyword("AS"):
                    alias = self._take_alias_name()
                elif self.peek() and self.peek().kind == "ident":
                    alias = self.take().value
                if alias is None:
                    raise self._fail("内联视图必须显式起别名")
                return SubQuery(inner, alias)
            raise self._fail("括号中只允许内联 SELECT")
        token = self.take()
        if token.kind != "ident":
            raise self._fail("FROM 后应为表名或内联视图")
        name = token.value
        if self.at_punct("."):
            self.take()
            second = self.take()
            if second.kind != "ident":
                raise self._fail("限定名必须是 表.列 形式")
            name = second.value
        alias = None
        if self.consume_keyword("AS"):
            alias = self._take_alias_name()
        elif self.peek() and self.peek().kind == "ident":
            alias = self.take().value
        return TableRef(name, alias)

    def _parse_order(self):
        terms = []
        while True:
            expr = self._parse_expression()
            direction = "ASC"
            if self.at_keyword("ASC", "DESC"):
                direction = self.take().value
            terms.append(OrderTerm(expr, direction))
            if self.at_punct(","):
                self.take()
                continue
            break
        return tuple(terms)

    def _parse_expr_list(self):
        exprs = [self._parse_expression()]
        while self.at_punct(","):
            self.take()
            exprs.append(self._parse_expression())
        return exprs

    # ---------- 表达式（按优先级下降） ----------
    def _parse_expression(self):
        return self._parse_or()

    def _parse_or(self):
        node = self._parse_and()
        while self.consume_keyword("OR"):
            node = Binary("OR", node, self._parse_and())
        return node

    def _parse_and(self):
        node = self._parse_not()
        while self.consume_keyword("AND"):
            node = Binary("AND", node, self._parse_not())
        return node

    def _parse_not(self):
        if self.consume_keyword("NOT"):
            return Unary("NOT", self._parse_not())
        return self._parse_comparison()

    def _parse_comparison(self):
        node = self._parse_additive()
        while True:
            token = self.peek()
            if token and token.kind == "punct" and token.value in COMPARE_OPS:
                op = self.take().value
                node = Binary(op, node, self._parse_additive())
                continue
            if self.at_keyword("IN") or (self.at_keyword("NOT")
                                         and self.peek(1) and self.peek(1).value == "IN"):
                negated = self.consume_keyword("NOT")
                self.expect_keyword("IN")
                self.expect_punct("(")
                if self.at_keyword("SELECT", "WITH"):
                    raise self._fail("本阶段不支持 IN 子查询")
                values = self._parse_expr_list()
                self.expect_punct(")")
                node = InList(node, tuple(values), negated)
                continue
            if self.at_keyword("BETWEEN") or (self.at_keyword("NOT")
                                              and self.peek(1) and self.peek(1).value == "BETWEEN"):
                negated = self.consume_keyword("NOT")
                self.expect_keyword("BETWEEN")
                low = self._parse_additive()
                self.expect_keyword("AND")
                high = self._parse_additive()
                node = Between(node, low, high, negated)
                continue
            if self.at_keyword("IS"):
                self.take()
                negated = self.consume_keyword("NOT")
                self.expect_keyword("NULL")
                node = IsNull(node, negated)
                continue
            break
        return node

    def _parse_additive(self):
        node = self._parse_multiplicative()
        while self.peek() and self.peek().kind == "punct" and self.peek().value in ADD_OPS:
            op = self.take().value
            node = Binary(op, node, self._parse_multiplicative())
        return node

    def _parse_multiplicative(self):
        node = self._parse_unary()
        while self.peek() and self.peek().kind == "punct" and self.peek().value in MUL_OPS:
            op = self.take().value
            node = Binary(op, node, self._parse_unary())
        return node

    def _parse_unary(self):
        if self.peek() and self.peek().kind == "punct" and self.peek().value in ("+", "-"):
            op = self.take().value
            return Unary(op, self._parse_unary())
        if self.at_keyword("NOT"):
            self.take()
            return Unary("NOT", self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self):
        token = self.peek()
        if token is None:
            raise self._fail("表达式不完整")
        if token.kind == "number":
            self.take()
            text = token.value
            value = float(text) if "." in text else int(text)
            return Literal(value, "number")
        if token.kind == "string":
            self.take()
            return Literal(token.value, "string")
        if token.kind == "keyword":
            if token.value == "NULL":
                self.take()
                return Literal(None, "null")
            if token.value in AGG_FUNCTIONS:
                return self._parse_function()
            if token.value in ("CASE", "CAST", "EXISTS", "WINDOW"):
                raise self._fail(f"本阶段不支持 {token.value}")
            raise self._fail(f"关键字 {token.value} 不能出现在表达式中")
        if token.kind == "punct":
            if token.value == "(":
                self.take()
                inner = self._parse_expression()
                self.expect_punct(")")
                return inner
            raise self._fail(f"记号 {token.value} 不能开始一个表达式")
        # 标识符：列名、限定列或函数调用
        self.take()
        if self.at_punct("("):
            raise self._fail(f"函数 {token.value} 不在允许清单中")
        if self.at_punct("."):
            self.take()
            second = self.take()
            if second.kind == "punct" and second.value == "*":
                return Star(token.value)
            if second.kind != "ident":
                raise self._fail("限定名必须是 表.列 形式")
            return ColumnRef(token.value, second.value)
        return ColumnRef(None, token.value)

    def _parse_function(self):
        name = self.take().value
        self.expect_punct("(")
        distinct = self.consume_keyword("DISTINCT")
        if distinct:
            raise self._fail("聚合内不支持 DISTINCT")
        self.consume_keyword("ALL")
        args = []
        if self.at_punct("*"):
            if name != "COUNT":
                raise self._fail("只有 COUNT 允许 * 参数")
            self.take()
            args.append(Star())
        elif not self.at_punct(")"):
            args = self._parse_expr_list()
        self.expect_punct(")")
        return FunctionCall(name, tuple(args), False)


def parse_select(sql):
    """解析一条视图定义，返回 :class:`Select` AST。"""
    return Parser(sql).parse()


# ---------------------------------------------------------------------------
# AST 渲染（执行器重写来源后重建 SQL 用）
# ---------------------------------------------------------------------------

def quote_ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def render(node):
    """把 AST 渲染成确定性的 SQL 文本。"""
    if isinstance(node, Select):
        return _render_select(node)
    return _render_expr(node)


def _render_select(select):
    parts = []
    if select.ctes:
        parts.append("WITH " + ", ".join(
            quote_ident(cte.name) + " AS (" + _render_select(cte.query) + ")"
            for cte in select.ctes
        ))
    parts.append("SELECT " + ", ".join(_render_output(item) for item in select.outputs))
    if select.from_ is not None:
        parts.append("FROM " + _render_relation(select.from_))
    if select.where is not None:
        parts.append("WHERE " + _render_expr(select.where))
    if select.group_by:
        parts.append("GROUP BY " + ", ".join(_render_expr(expr) for expr in select.group_by))
    if select.order_by:
        rendered = []
        for term in select.order_by:
            rendered.append(_render_expr(term.expr) + " " + term.direction)
        parts.append("ORDER BY " + ", ".join(rendered))
    if select.limit is not None:
        parts.append("LIMIT " + str(select.limit))
    return " ".join(parts)


def _render_output(item):
    text = _render_expr(item.expr)
    if item.alias:
        text += " AS " + quote_ident(item.alias)
    return text


def _render_relation(relation):
    if isinstance(relation, TableRef):
        text = quote_ident(relation.name)
        if relation.alias:
            text += " AS " + quote_ident(relation.alias)
        return text
    if isinstance(relation, SubQuery):
        return "(" + _render_select(relation.query) + ") AS " + quote_ident(relation.alias)
    if isinstance(relation, Join):
        text = _render_relation(relation.left)
        if relation.join_type != "FROM":
            text += f" {relation.join_type} JOIN " + _render_relation(relation.right)
            if relation.on is not None:
                text += " ON " + _render_expr(relation.on)
        return text
    raise UnsupportedSqlError(f"无法渲染来源节点 {type(relation)!r}")


def _render_expr(node):
    if isinstance(node, ColumnRef):
        return quote_ident(node.name) if node.table is None else (
            quote_ident(node.table) + "." + quote_ident(node.name))
    if isinstance(node, Literal):
        if node.kind == "null":
            return "NULL"
        if node.kind == "string":
            return "'" + node.value.replace("'", "''") + "'"
        return str(node.value)
    if isinstance(node, Star):
        return "*" if node.table is None else quote_ident(node.table) + ".*"
    if isinstance(node, FunctionCall):
        args = ", ".join(_render_expr(arg) for arg in node.args)
        return node.name + "(" + args + ")"
    if isinstance(node, Unary):
        return node.op + " " + _render_expr(node.expr)
    if isinstance(node, Binary):
        return "(" + _render_expr(node.left) + " " + node.op + " " + _render_expr(node.right) + ")"
    if isinstance(node, InList):
        marker = " NOT IN " if node.negated else " IN "
        values = ", ".join(_render_expr(value) for value in node.values)
        return _render_expr(node.expr) + marker + "(" + values + ")"
    if isinstance(node, Between):
        marker = " NOT BETWEEN " if node.negated else " BETWEEN "
        return (_render_expr(node.expr) + marker + _render_expr(node.low)
                + " AND " + _render_expr(node.high))
    if isinstance(node, IsNull):
        return _render_expr(node.expr) + (" IS NOT NULL" if node.negated else " IS NULL")
    if isinstance(node, OrderTerm):
        return _render_expr(node.expr) + " " + node.direction
    raise UnsupportedSqlError(f"无法渲染表达式节点 {type(node)!r}")

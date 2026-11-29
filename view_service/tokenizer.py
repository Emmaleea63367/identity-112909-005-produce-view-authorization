"""受限只读 SQL 的分词器。

约定（见 README）：SELECT、别名、内联视图、INNER/LEFT JOIN、WHERE、GROUP BY、
COUNT/SUM、ORDER BY、LIMIT、非递归 WITH。除此之外的记号一律拒绝，避免出现
靠注释、字符串或多语句绕过解析的入口。
"""

KEYWORDS = {
    "WITH", "SELECT", "FROM", "WHERE", "GROUP", "BY", "ORDER", "LIMIT", "AS",
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "OUTER", "ON", "AND",
    "OR", "NOT", "IN", "BETWEEN", "IS", "NULL", "COUNT", "SUM", "ASC", "DESC",
    "UNION", "EXCEPT", "INTERSECT", "HAVING", "DISTINCT", "ALL", "CASE", "WHEN",
    "THEN", "ELSE", "END", "CAST", "RECURSIVE", "LIKE", "GLOB", "EXISTS",
    "WINDOW", "OVER", "INSERT", "UPDATE", "DELETE", "ATTACH", "PRAGMA",
}

PUNCTUATION = [
    "(", ")", ",", ";", ".", "+", "-", "*", "/", "=", "==", "!=", "<>",
    "<=", ">=", "<", ">",
]


class Token:
    __slots__ = ("kind", "value", "position")

    def __init__(self, kind, value, position):
        self.kind = kind  # keyword / ident / number / string / punct
        self.value = value
        self.position = position

    def __repr__(self):
        return f"Token({self.kind!r}, {self.value!r})"


def tokenize(sql):
    """把 SQL 文本切成记号；任何空白以外、无法解释的内容都直接拒绝。"""
    tokens = []
    i = 0
    n = len(sql)
    while i < n:
        char = sql[i]
        if char.isspace():
            i += 1
            continue
        if char == "-" and i + 1 < n and sql[i + 1] == "-":
            raise _reject(sql, i, "不接受 SQL 注释")
        if char == "/" and i + 1 < n and sql[i + 1] == "*":
            raise _reject(sql, i, "不接受 SQL 注释")
        if char in "\"'`":
            token, i = _read_quoted(sql, i)
            tokens.append(token)
            continue
        if char.isdigit():
            start = i
            i += 1
            while i < n and (sql[i].isdigit() or sql[i] == "."):
                i += 1
            tokens.append(Token("number", sql[start:i], start))
            continue
        if char.isalpha() or char == "_":
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] == "_"):
                i += 1
            word = sql[start:i]
            upper = word.upper()
            if upper in KEYWORDS:
                tokens.append(Token("keyword", upper, start))
            else:
                tokens.append(Token("ident", word, start))
            continue
        matched = None
        for punct in PUNCTUATION:
            if sql.startswith(punct, i):
                if matched is None or len(punct) > len(matched):
                    matched = punct
        if matched is not None:
            tokens.append(Token("punct", matched, i))
            i += len(matched)
            continue
        raise _reject(sql, i, f"无法识别的字符 {char!r}")
    return tokens


def _read_quoted(sql, i):
    quote = sql[i]
    if quote == "`":
        quote = '"'
    start = i
    i += 1
    chars = []
    n = len(sql)
    while i < n:
        char = sql[i]
        if char == quote:
            if quote == "'" and i + 1 < n and sql[i + 1] == "'":
                chars.append("'")
                i += 2
                continue
            if quote == '"' and i + 1 < n and sql[i + 1] == '"':
                chars.append('"')
                i += 2
                continue
            return Token("string" if quote == "'" else "ident",
                         "".join(chars), start), i + 1
        chars.append(char)
        i += 1
    raise _reject(sql, start, "引号未闭合")


def _reject(sql, position, reason):
    from .errors import UnsupportedSqlError

    line = sql.count("\n", 0, position) + 1
    return UnsupportedSqlError(f"{reason}（第 {line} 段附近）")

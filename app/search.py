"""Convert catalog expressions to parameterized PostgreSQL predicates."""

import re


class SearchError(ValueError):
    pass


# Quoted text is a single literal, including any operators or parentheses.
TOKENS = re.compile(r'"(?:[^"]|"")*"|[()]|(?<![^\s()])(?:AND|OR)(?![^\s()])', re.I)
FIELD = re.compile(r"^([a-z_]+):\s*", re.I)


def tokens(query):
    start = 0
    for match in TOKENS.finditer(query):
        token = match[0]
        if token.startswith('"'):
            continue
        term = query[start:match.start()].strip()
        if term:
            yield term
        yield token.upper()
        start = match.end()
    if term := query[start:].strip():
        yield term


def search_condition(query, fields):
    """The field expressions come only from the calling catalog, never from input."""
    sql, params = [], []
    depth = 0
    need_term = True
    for token in tokens(query):
        if token in ("AND", "OR"):
            if need_term:
                raise SearchError("Enter a search term before " + token)
            sql.append(token)
            need_term = True
        elif token == "(":
            if not need_term:
                raise SearchError("Use AND or OR before an opening parenthesis")
            depth += 1
            if depth > 12:
                raise SearchError("Use at most 12 levels of parentheses")
            sql.append("(")
        elif token == ")":
            if need_term or depth == 0:
                raise SearchError("Check the closing parenthesis")
            depth -= 1
            sql.append(")")
            need_term = False
        else:
            if not need_term:
                raise SearchError("Join search terms with AND or OR")
            field = "any"
            if prefix := FIELD.match(token):
                field = prefix[1].lower()
                token = token[prefix.end():].strip()
            if field not in fields:
                raise SearchError(f"Unknown search field '{field}'")
            if '"' in token:
                if not re.fullmatch(r'"(?:[^"]|"")*"', token):
                    raise SearchError("Wrap the whole search phrase in matching double quotes")
                token = token[1:-1].replace('""', '"')
            if not token.strip():
                raise SearchError("Enter a value for the search field")
            if len(params) >= 24:
                raise SearchError("Use at most 24 search terms")
            column = fields[field]
            if field in ("saturated", "cycles", "channel", "kind"):
                sql.append(f"lower(({column})::text) = lower(%s)")
            elif field in ("type", "test_type"):
                # 'Charge EIS' must not also select 'Discharge EIS'.
                sql.append(f"starts_with(lower({column}), lower(%s))")
            else:
                sql.append(f"strpos(lower(({column})::text), lower(%s)) > 0")
            params.append(token)
            need_term = False
    if need_term:
        raise SearchError("Enter a search term after the operator")
    if depth:
        raise SearchError("Close the open parenthesis")
    # PostgreSQL applies AND before OR. Keep the entire expression inside
    # the current date, battery and run filters.
    return "(" + " ".join(sql) + ")", params

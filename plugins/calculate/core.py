import ast
import math
import operator

_ALLOWED = {
    "sqrt": math.sqrt, "pow": pow, "abs": abs, "round": round,
    "log": math.log, "pi": math.pi, "e": math.e,
    "mod": lambda x, y: x % y,
    "sin": math.sin,  "cos": math.cos,  "tan": math.tan,
    "sind": lambda x: math.sin(math.radians(x)),
    "cosd": lambda x: math.cos(math.radians(x)),
    "tand": lambda x: math.tan(math.radians(x)),
}

_MAX_EXPR_LEN = 500
_MAX_INT_BITS = 10_000


def _check_size(value):
    if isinstance(value, int) and value.bit_length() > _MAX_INT_BITS:
        raise ValueError("số quá lớn")
    return value


def _safe_pow(base, exp):
    if isinstance(base, int) and isinstance(exp, int) and exp > 0 and base.bit_length() * exp > _MAX_INT_BITS:
        raise ValueError("số quá lớn")
    return pow(base, exp)


_ALLOWED["pow"] = _safe_pow

_BINARY_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: _safe_pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _eval_node(node: ast.AST):
    """Evaluate arithmetic only: no attributes, strings, subscripts or arbitrary names."""
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return _check_size(node.value)
    if isinstance(node, ast.Name) and isinstance(_ALLOWED.get(node.id), float):
        return _ALLOWED[node.id]
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
        return _check_size(_BINARY_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right)))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        func = _ALLOWED.get(node.func.id)
        if callable(func):
            return _check_size(func(*(_eval_node(arg) for arg in node.args)))
    raise ValueError("biểu thức không được hỗ trợ")


def safe_eval(expr: str):
    expr = (
        expr.replace("^", "**")
            .replace("x", "*")
            .replace("÷", "/")
            .replace("π", "pi")
            .replace("\\*", "*")
            .replace(",", ".")
    )
    try:
        if len(expr) > _MAX_EXPR_LEN:
            raise ValueError("biểu thức quá dài")
        return _eval_node(ast.parse(expr.strip(), mode="eval").body)
    except Exception as e:
        return f"Lỗi: {e}"


def format_result(expression: str, precision: int) -> str:
    result = safe_eval(expression)
    if isinstance(result, (int, float)):
        return f"{expression.replace('*', '\\*')} = {round(result, precision)}"
    return str(result)

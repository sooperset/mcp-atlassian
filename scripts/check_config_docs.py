"""Compare documented settings with the server source and Click options.

Run from the repository root with `uv run --frozen python scripts/check_config_docs.py`.
"""

import ast
import re
from pathlib import Path

import click

from mcp_atlassian import main

# These are consumed by dependencies before the server handles a request.
DEPENDENCY_SETTINGS = {
    "FASTMCP_HTTP_ALLOWED_HOSTS",
    "FASTMCP_HTTP_ALLOWED_ORIGINS",
    "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION",
    "FASTMCP_STREAMABLE_HTTP_PATH",
    "FASTMCP_SSE_PATH",
    "FASTMCP_MESSAGE_PATH",
    "SSL_CERT_FILE",
}

READERS = {
    "os.getenv",
    "os.environ.get",
    "is_env_truthy",
    "is_env_extended_truthy",
    "is_env_ssl_verify",
    "get_int_env",
    "get_float_env",
    "get_regex_env",
    "get_custom_headers",
    "get_header_names",
}


def key_names(node: ast.expr) -> set[str]:
    """Expand a literal or product-prefixed name used by a settings reader."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Tuple):
        return {key for part in node.elts for key in key_names(part)}
    if isinstance(node, ast.JoinedStr) and len(node.values) == 2:
        prefix, suffix = node.values
        if (
            isinstance(prefix, ast.FormattedValue)
            and ast.unparse(prefix.value)
            in {"prefix", "service_prefix", "env_prefix", "service.upper()"}
            and isinstance(suffix, ast.Constant)
            and isinstance(suffix.value, str)
        ):
            return {service + suffix.value for service in ("JIRA", "CONFLUENCE")}
    return set()


def source_names(source: str) -> set[str]:
    """Collect direct reads, helper calls and locally defined setting names."""
    tree = ast.parse(source)
    bindings: dict[str, ast.expr] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = node.value
        # The Cloud ID reader iterates over a pair of names.
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            if isinstance(node.iter, ast.Tuple):
                bindings[node.target.id] = node.iter

    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and node.args
            and ast.unparse(node.func) in READERS
        ):
            key = node.args[0]
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and ast.unparse(node.value) == "os.environ"
        ):
            key = node.slice
        else:
            continue
        names.update(
            key_names(bindings.get(key.id, key) if isinstance(key, ast.Name) else key)
        )
    return names


def check() -> bool:
    """Report missing and stale names independently in both references."""
    names = set(DEPENDENCY_SETTINGS)
    for path in Path("src/mcp_atlassian").rglob("*.py"):
        names.update(source_names(path.read_text(encoding="utf-8")))
    options = {
        flag
        for param in main.get_params(click.Context(main))
        for flag in param.opts + param.secondary_opts
    }
    guide = Path("docs/configuration.mdx").read_text(encoding="utf-8")
    example = Path(".env.example").read_text(encoding="utf-8")
    first_cells = "\n".join(re.findall(r"^\|([^|]+)\|", guide, re.M))
    checks = [
        (
            ".env.example",
            names,
            set(re.findall(r"^#?[ \t]*([a-zA-Z0-9_]+)=", example, re.M)),
        ),
        (
            "configuration settings",
            names,
            set(re.findall(r"`([A-Z0-9_]+|no_proxy)`", first_cells)),
        ),
        (
            "configuration flags",
            options,
            set(re.findall(r"`(-[a-z]|--[\w-]+)`", guide)),
        ),
    ]
    ok = True
    for label, expected, found in checks:
        if expected != found:
            ok = False
            print(
                f"{label}: missing {sorted(expected - found)}, stale {sorted(found - expected)}"
            )
        else:
            print(f"OK: {label} ({len(found)})")
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if check() else 1)

"""Fail if a string literal under src/native names a ddtrace Python module.

The extension is built as a standalone package that must not depend on ddtrace. Python registers
the callables native needs (e.g. Context._register_tracestate_helpers), or native imports a
sibling module of its own package by a name derived at init (e.g. `_msgpack` in span/wire.rs),
never a literal ddtrace path.

The check does not trace how a string is used: a string literal (plain, byte or raw) whose
content is "ddtrace" or starts with "ddtrace." is a violation wherever it appears -- as an
import argument, in a sys.modules lookup, or feeding a name built and passed around. Comments
are ignored, so documentation may quote ddtrace paths.

Two exemptions: the module argument of a pyo3 attribute such as
#[pyclass(module = "ddtrace.internal.native._native")] declares the module a class is exposed
in rather than depending on it, and ALLOWED_LITERALS grandfathers literals that predate the
check, each only in the file that has it.

Run: scripts/lint native-import-check
"""

from __future__ import annotations

from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = ROOT / "src" / "native"

# One scan tokenizes comments and literals together so neither can be misread as the other: a
# "//" inside a URL string literal is not a comment, and a "ddtrace..." quoted in a doc comment
# is not a literal. Block comments are assumed not to nest. The string alternatives capture the
# literal's content; comment and char-literal matches are skipped. A hashed raw string closes
# only on a quote followed by the same number of hashes that opened it.
TOKENS = re.compile(
    r"//[^\n]*"
    r"|/\*.*?\*/"
    r"|\b(?:br|rb|r)\"(?P<raw>[^\"]*)\""
    r"|\b(?:br|rb|r)(?P<hashes>#+)\"(?P<hashed>.*?)\"(?P=hashes)"
    r"|b?\"(?P<plain>(?:[^\"\\]|\\.)*)\""
    r"|'(?:[^'\\\n]|\\.)'",
    re.DOTALL,
)

# The module argument of a pyo3 attribute, e.g. module = "ddtrace.internal.native._native".
# Rust has no keyword arguments, so in valid code a `module =` only appears inside an attribute.
MODULE_ARG = re.compile(r"module\s*=\s*\Z")
PYO3_ATTR = re.compile(r"#\[\s*(?:pyo3::)?(?:pyclass|pymodule|pyo3)\b")

# Literals that predate this check, as (path under src/native, literal) so an entry cannot
# excuse the same literal in another file. The packb import in span/wire.rs is replaced with the
# sibling _msgpack import by the packer-split PR, which deletes both wire.rs entries; the wire.rs
# log message and the context_provider event name mention ddtrace modules without importing them.
ALLOWED_LITERALS = frozenset(
    {
        ("span/wire.rs", "ddtrace.internal._encoding"),
        ("span/wire.rs", "ddtrace.internal._encoding.packb is unavailable"),
        ("context_provider.rs", "ddtrace.context_provider.activate"),
    }
)


def _content(token: re.Match[str]) -> str | None:
    """The string literal's content, or None for comments and char literals."""
    for name in ("raw", "hashed", "plain"):
        content = token.group(name)
        if content is not None:
            return content
    return None


def _declares_pyo3_module(source: str, token: re.Match[str]) -> bool:
    """Whether the literal is the module argument of a still-open pyo3 attribute.

    pyo3 exposes a class in a Python module through a string argument, e.g.
    #[pyclass(module = "ddtrace.internal.native._native")], which names ddtrace without native
    code depending on it. Requiring an open attribute keeps a `module =` in plain code (e.g. a
    let binding later passed to import) a violation.
    """
    prefix = source[: token.start()]
    if MODULE_ARG.search(prefix) is None:
        return False
    opening = prefix.rfind("#[")
    return opening > prefix.rfind("]") and PYO3_ATTR.match(source, opening) is not None


def find_violations(root: Path = NATIVE_DIR) -> list[str]:
    violations = []
    for path in sorted(root.rglob("*.rs")):
        source = path.read_text(encoding="utf-8")
        native_path = path.relative_to(root).as_posix()
        for token in TOKENS.finditer(source):
            content = _content(token)
            if content is None or not (content == "ddtrace" or content.startswith("ddtrace.")):
                continue
            if (native_path, content) in ALLOWED_LITERALS or _declares_pyo3_module(source, token):
                continue
            try:
                rel = path.relative_to(ROOT)
            except ValueError:
                # The root is outside the repository (tests scan a temporary copy).
                rel = path.relative_to(root)
            line = source.count("\n", 0, token.start()) + 1
            violations.append(f"{rel}:{line}: string literal names a ddtrace module")
    return violations


def main() -> int:
    violations = find_violations()
    for violation in violations:
        print(violation, file=sys.stderr)
    if violations:
        print(
            "src/native must not name ddtrace modules in string literals: have Python register "
            "the callable with native, or import a sibling module of the extension's own "
            "package instead.",
            file=sys.stderr,
        )
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())

"""Tests for the native ddtrace-import checker."""

from __future__ import annotations

import importlib.util
import pathlib
import types

import pytest


_SCRIPT_PATH: pathlib.Path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "check_native_python_imports.py"
_SPEC = importlib.util.spec_from_file_location("check_native_python_imports", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE: types.ModuleType = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


@pytest.fixture
def native_root(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "src" / "native"
    root.mkdir(parents=True)
    return root


def _write(root: pathlib.Path, name: str, source: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(source, encoding="utf-8")


def test_flags_every_ddtrace_literal_with_its_line(native_root: pathlib.Path) -> None:
    _write(
        native_root,
        "real.rs",
        "\n".join(
            [
                'let module = "ddtrace.internal.logger";',  # module =, but no pyo3 attribute
                'let cached = sys_modules.get("ddtrace.internal.utils");',
                'py.import(name.unwrap_or("ddtrace._trace.span"))?;',
                'let byte = b"ddtrace.internal.logger";',
            ]
        ),
    )

    assert _MODULE.find_violations(native_root) == [
        "real.rs:1: string literal names a ddtrace module",
        "real.rs:2: string literal names a ddtrace module",
        "real.rs:3: string literal names a ddtrace module",
        "real.rs:4: string literal names a ddtrace module",
    ]


def test_allows_the_pyo3_module_attribute(native_root: pathlib.Path) -> None:
    _write(
        native_root,
        "attr.rs",
        "\n".join(
            [
                '#[pyclass(name = "TraceBuffer", module = "ddtrace.internal._native")]',
                "pub struct TraceBuffer;",
                "#[pyo3::pyclass(",
                '    name = "Context",',
                '    module = "ddtrace._trace.context",',
                ")]",
                "pub struct Context;",
            ]
        ),
    )

    assert _MODULE.find_violations(native_root) == []


def test_ignores_ddtrace_names_in_comments(native_root: pathlib.Path) -> None:
    _write(
        native_root,
        "comments.rs",
        "\n".join(
            [
                '// py.import("ddtrace.a")',
                '/* PyModule::import(py, "ddtrace.b") */',
                '/// `core.dispatch("ddtrace.c.activate", (self, ctx))` -- quoted, not imported.',
                'let url = "https://example.test";',
            ]
        ),
    )

    assert _MODULE.find_violations(native_root) == []


def test_a_double_slash_in_a_string_is_not_a_comment(native_root: pathlib.Path) -> None:
    # Comment stripping must not start inside a string literal: the // in the URL would swallow
    # the rest of the line and hide the real import on it.
    _write(native_root, "url.rs", 'let url = "https://example.test"; py.import("ddtrace.internal.logger")?;\n')

    assert _MODULE.find_violations(native_root) == ["url.rs:1: string literal names a ddtrace module"]


def test_allows_grandfathered_literals_only_in_their_file(native_root: pathlib.Path) -> None:
    _write(
        native_root,
        "span/wire.rs",
        "\n".join(
            [
                'let packb = py.import("ddtrace.internal._encoding")?;',
                'log_meta_struct_drop("ddtrace.internal._encoding.packb is unavailable");',
            ]
        ),
    )
    _write(native_root, "context_provider.rs", 'const ACTIVATE_EVENT: &str = "ddtrace.context_provider.activate";\n')
    _write(
        native_root,
        "other.rs",
        "\n".join(
            [
                'let sibling = py.import("_msgpack")?;',
                'let temp = format!("ddtrace-pkg-{}", id);',
                'const ACTIVATE_EVENT: &str = "ddtrace.context_provider.activate";',
            ]
        ),
    )

    assert _MODULE.find_violations(native_root) == ["other.rs:3: string literal names a ddtrace module"]


def test_reads_raw_string_content_not_the_code_inside_it(native_root: pathlib.Path) -> None:
    _write(
        native_root,
        "raw.rs",
        "\n".join(
            [
                'let doc = r#"py.import("ddtrace.internal.logger")"#;',
                'let path = r"ddtrace._trace.span";',
                'let byte = br#"ddtrace.b"#;',
            ]
        ),
    )

    assert _MODULE.find_violations(native_root) == [
        "raw.rs:2: string literal names a ddtrace module",
        "raw.rs:3: string literal names a ddtrace module",
    ]


def test_raw_strings_close_on_the_same_hashes_that_opened_them(native_root: pathlib.Path) -> None:
    # r##"..."## may quote an inner "#; closing on any quote followed by a hash would end the
    # string early, shift token boundaries, and read the later ddtrace literal as code.
    _write(native_root, "hashes.rs", 'let doc = r##"some "# text"##; py.import("ddtrace.x")?;\n')

    assert _MODULE.find_violations(native_root) == ["hashes.rs:1: string literal names a ddtrace module"]


def test_a_quote_char_literal_does_not_swallow_a_later_string(native_root: pathlib.Path) -> None:
    _write(native_root, "chars.rs", 'let quote = \'"\'; let event = "ddtrace.event.name";\n')

    assert _MODULE.find_violations(native_root) == ["chars.rs:1: string literal names a ddtrace module"]


def test_a_multi_line_string_does_not_hide_a_later_literal(native_root: pathlib.Path) -> None:
    # Rust string literals may span lines; misreading one shifts quote pairing for the rest of
    # the file, so the later ddtrace literal would be read as code.
    _write(native_root, "multi.rs", 'let doc = "one\ntwo"; let s = "x"; py.import("ddtrace.x")?;\n')

    assert _MODULE.find_violations(native_root) == ["multi.rs:2: string literal names a ddtrace module"]

"""The message catalogues of both extension packages match the marked texts of their sources."""

from __future__ import annotations

import ast
import gettext
import importlib.util
import re
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLACEHOLDER = re.compile(r"\{[a-z_]+\}|%s")


def load_tool(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / f"tools/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def marked_texts(source: Path) -> set[str]:
    """String literals passed to ``_()``, ``N_()`` or ``self._()``."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        function = node.func
        name = function.id if isinstance(function, ast.Name) else getattr(function, "attr", "")
        argument = node.args[0]
        if name in ("_", "N_") and isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            found.add(argument.value)
    return found


def read_catalog(path: Path) -> dict[str, str]:
    """msgid -> msgstr of a PO or POT file, without the header."""
    entries: dict[str, str] = {}
    field = ""
    texts: dict[str, str] = {"msgid": "", "msgstr": ""}
    for line in [*path.read_text(encoding="utf-8").splitlines(), ""]:
        if line.startswith(("msgid ", "msgstr ")):
            field = line.split(" ", 1)[0]
            if field == "msgid":
                texts = {"msgid": "", "msgstr": ""}
            texts[field] = ast.literal_eval(line.split(" ", 1)[1])
        elif line.startswith('"') and field:
            texts[field] += ast.literal_eval(line)
        elif not line.strip() and field:
            if texts["msgid"]:
                entries[texts["msgid"]] = texts["msgstr"]
            field = ""
    return entries


class CatalogTests(unittest.TestCase):
    def test_templates_contain_every_marked_text(self) -> None:
        tool = load_tool("extract-messages")
        for domain, sources in tool.DOMAINS.items():
            expected = set().union(*(marked_texts(ROOT / source) for source in sources))
            template = read_catalog(tool.catalog_directory(domain) / f"{domain}.pot")
            with self.subTest(domain=domain):
                self.assertEqual(set(), expected - set(template))
                self.assertEqual(set(), set(template) - expected)

    def test_german_catalogs_translate_every_text_with_its_placeholders(self) -> None:
        tool = load_tool("extract-messages")
        for domain in tool.DOMAINS:
            directory = tool.catalog_directory(domain)
            template = read_catalog(directory / f"{domain}.pot")
            german = read_catalog(directory / "de.po")
            with self.subTest(domain=domain):
                self.assertEqual(set(template), set(german))
                for msgid, msgstr in german.items():
                    self.assertTrue(msgstr, msgid)
                    self.assertEqual(
                        sorted(PLACEHOLDER.findall(msgid)), sorted(PLACEHOLDER.findall(msgstr))
                    )

    @unittest.skipUnless(shutil.which("msgfmt"), "msgfmt is not installed")
    def test_compiled_catalog_is_found_where_orca_looks(self) -> None:
        builder = load_tool("build-extension")
        for domain in ("orca_remote_control", "orca_remote_session"):
            with self.subTest(domain=domain), tempfile.TemporaryDirectory() as directory:
                builder.compile_catalogs(domain, Path(directory))
                translation = gettext.translation(
                    domain, str(Path(directory) / "locale"), languages=["de"]
                )
                german = read_catalog(Path(directory) / "po/de.po")
                for msgid, msgstr in german.items():
                    self.assertEqual(msgstr, translation.gettext(msgid))

    @unittest.skipUnless(shutil.which("msgfmt"), "msgfmt is not installed")
    def test_session_package_carries_its_catalog(self) -> None:
        builder = load_tool("build-extension")
        with tempfile.TemporaryDirectory() as directory:
            package = builder.build_session(Path(directory))
            self.assertTrue((package / "locale/de/LC_MESSAGES/orca_remote_session.mo").is_file())
            init = (package / "__init__.py").read_text()
            self.assertIn(f'NVDA_ADDON_VERSION = "{builder.NVDA_ADDON_VERSION}"', init)

    def test_both_extensions_get_their_versions(self) -> None:
        builder = load_tool("build-extension")
        for name in ("orca_remote_control", "orca_remote_session"):
            with self.subTest(name=name):
                init = builder.with_versions((ROOT / f"orca_extension/{name}.py").read_text())
                self.assertNotIn('"@', init)


if __name__ == "__main__":
    unittest.main()

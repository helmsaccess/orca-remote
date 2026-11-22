"""A failed source build must preserve the previous distributable release."""

from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ReleaseBuildTests(unittest.TestCase):
    def test_failed_source_build_preserves_published_artifacts(self):
        source = Path(__file__).resolve().parents[1] / 'tools/build-release.py'
        spec = importlib.util.spec_from_file_location('release_builder', source)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist = root / 'dist'
            package = dist / 'orca_remote_control'
            package.mkdir(parents=True)
            (package / '__init__.py').write_text('new payload')
            tools = root / 'tools'
            tools.mkdir()
            (tools / 'installer_bootstrap.py').write_text('@SHA256@ @PAYLOAD@')
            name = f'orca-remote-{builder.__version__}-opensuse-x86_64'
            names = [name + '.run', name + '.zip', 'SHA256SUMS',
                     f'orca_remote-{builder.__version__}.tar.gz']
            originals = {name: ('previous ' + name).encode() for name in names}
            for name, content in originals.items():
                (dist / name).write_bytes(content)

            def run(command, **kwargs):
                if command[0] == 'uv':
                    output = Path(command[command.index('--out-dir') + 1])
                    (output / f'orca_remote-{builder.__version__}.tar.gz').write_bytes(b'partial')
                    raise subprocess.CalledProcessError(1, command)
                return subprocess.CompletedProcess(command, 0)

            with patch.object(builder, 'ROOT', root), patch.object(
                builder.subprocess, 'run', side_effect=run
            ), patch('sys.argv', ['build-release.py', '--source']), self.assertRaises(
                subprocess.CalledProcessError
            ):
                builder.main()
            self.assertEqual(originals, {name: (dist / name).read_bytes() for name in names})

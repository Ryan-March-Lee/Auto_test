"""Regression checks for the PG-05 evidence command."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest

from tools.pg05_evidence import compare_ast, verify


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.before = Path(temp.name, 'before')
        self.after = Path(temp.name, 'after')
        self.before.mkdir()
        self.after.mkdir()
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_split_rename_and_definition_coverage(self):
        body = '():\n    import math\n    return math.pi\n'
        (self.before / 'host.py').write_text('X = 2\ndef old' + body)
        (self.after / 'host.py').write_text('from moved import new\nX = 2\n')
        target = self.after / 'moved.py'
        target.write_text('def new' + body)
        mapping = {'host.py:old': 'moved.py:new', 'host.py:X': 'host.py:X'}
        compare_ast(self.before, self.after, mapping, {})
        for change in ('', 'def new' + body + 'Z = 3', 'def new' + body.replace('import math', 'import cmath')):
            target.write_text(change)
            with self.assertRaises(ValueError):
                compare_ast(self.before, self.after, mapping, {})
        target.write_text('def new' + body)
        with self.assertRaisesRegex(ValueError, 'unclassified'):
            compare_ast(self.before, self.after, {'host.py:old': 'moved.py:new'}, {})
        (self.after / 'host.py').write_text('X = 3')
        with self.assertRaisesRegex(ValueError, 'AST diff'):
            compare_ast(self.before, self.after, mapping, {})

    def test_render_and_identity_use_independent_trees(self):
        source = ('from PySide6.QtGui import QImage\n'
                  'def draw():\n    frame = QImage(3, 2, QImage.Format.Format_RGBA8888)\n'
                  '    frame.fill(0)\n    return frame\n'
                  'alias = draw\n')
        (self.before / 'scene.py').write_text(source)
        target = self.after / 'scene.py'
        target.write_text(source)
        manifest = {'renders': [{'name': 'frame', 'before': 'scene:draw', 'after': 'scene:draw',
                                 'kind': 'image', 'dpr': 1}],
                    'assertions': [{'same': ['scene:draw', 'scene:alias']}]}
        verify(self.before, self.after, manifest)
        for delta in (source.replace('fill(0)', 'fill(255)'), source.replace('3, 2', '2, 3')):
            target.write_text(delta)
            with self.assertRaisesRegex(ValueError, 'pixel or geometry'):
                verify(self.before, self.after, manifest)
        target.write_text(source.replace('alias = draw', 'def alias(): return draw()'))
        with self.assertRaisesRegex(ValueError, 'countercheck failed'):
            verify(self.before, self.after, {'assertions': manifest['assertions']})

    def test_no_empty_evidence(self):
        for manifest in ({'assertions': []}, {'renders': []}, {'mapping': {}}, {'typo': True}):
            with self.assertRaises(ValueError):
                verify(self.before, self.after, manifest)

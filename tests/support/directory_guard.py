"""Compare real data roots without reading their contents or attributing the writer."""

import os
from pathlib import Path


def _link_target(path, info) -> str:
    """Junction targets may be unreadable on some Windows hosts; keep the identity stable."""
    try:
        return os.readlink(path)
    except OSError:
        return f"reparse:{getattr(info, 'st_reparse_tag', 0)}"


def snapshot_tree(root: Path, *, ignored_top_levels=()):
    ignored_top_levels = frozenset(ignored_top_levels)
    entries = {}
    if not root.exists():
        return entries
    root_stat = root.lstat()
    root_reparse = root.is_symlink() or bool(getattr(root_stat, 'st_reparse_tag', 0))
    if root_reparse:
        return {'.': ('link', _link_target(root, root_stat))}
    entries['.'] = (
        'dir', 0,
        0 if ignored_top_levels else root_stat.st_mtime_ns,
    )

    def visit(directory, prefix):
        with os.scandir(directory) as children:
            for child in children:
                if not prefix and child.name in ignored_top_levels:
                    continue
                name = prefix + child.name
                info = child.stat(follow_symlinks=False)
                if child.is_symlink() or getattr(info, 'st_reparse_tag', 0):
                    entries[name] = ('link', _link_target(child.path, info))
                elif child.is_dir(follow_symlinks=False):
                    entries[name] = ('dir', 0, info.st_mtime_ns)
                    if not getattr(info, 'st_reparse_tag', 0):
                        visit(child.path, name + '/')
                else:
                    entries[name] = ('file', info.st_size, info.st_mtime_ns)

    visit(root, '')
    return entries


class DirectoryGuard:
    def __init__(self, project: Path):
        self.project = project
        self.before = self._snapshot()

    def _snapshot(self):
        return {
            'runs': snapshot_tree(self.project / 'runs'),
            # Historical visual baselines only. No other evidence belongs here.
            'test_results': snapshot_tree(self.project / 'test_results', ignored_top_levels=('parity',)),
        }

    def assert_untouched(self):
        changes = []
        for root, current in self._snapshot().items():
            before = self.before[root]
            if current == before:
                continue
            if (
                root == 'test_results'
                and not before
                and set(current) == {'.'}
                and (self.project / 'test_results' / 'parity').exists()
            ):
                # A visual-evidence-only tree is deliberately outside this business-data guard.
                continue
            for action, paths in (
                ('新增', current.keys() - before.keys()),
                ('删除', before.keys() - current.keys()),
                ('修改', {p for p in current.keys() & before.keys() if current[p] != before[p]}),
            ):
                if paths:
                    sample = ', '.join(sorted(paths)[:10])
                    changes.append(f'{root}/ {action} {len(paths)} 项（最多显示 10 项）: {sample}')
        if changes:
            raise AssertionError('仿真期间真实目录发生变化，请核查仿真误写或外部写入来源。\n' + '\n'.join(changes))

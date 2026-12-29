"""Select a Git executable for offline Android fixtures on macOS."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

if __package__:
    from .android_build_snapshot import trusted_program
else:
    from android_build_snapshot import trusted_program


def darwin_git():
    # xcrun may select a versioned Xcode under a group-writable /Applications.
    # Prefer standalone CLT Git, then the system shim. Apply the same directory
    # and file checks as the snapshot builder before exposing either on PATH.
    for candidate in ('/Library/Developer/CommandLineTools/usr/bin/git', '/usr/bin/git'):
        try:
            program = trusted_program(candidate)
        except (OSError, ValueError):
            continue
        if os.access(program, os.X_OK):
            return program
    raise RuntimeError('No trusted macOS Git executable for Android tests')


def install_test_git():
    if sys.platform != 'darwin':
        return
    program = darwin_git()
    temporary = tempfile.TemporaryDirectory(prefix='aegis-test-git-')
    unittest.addModuleCleanup(temporary.cleanup)
    directory = Path(temporary.name)
    (directory / 'git').symlink_to(program)
    original = os.environ.get('PATH')
    if original is None:
        unittest.addModuleCleanup(os.environ.pop, 'PATH', None)
    else:
        unittest.addModuleCleanup(os.environ.__setitem__, 'PATH', original)
    os.environ['PATH'] = str(directory) + (os.pathsep + original if original else '')

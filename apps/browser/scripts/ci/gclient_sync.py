"""Run the selected depot_tools sync with destination checks on each parsed DEPS."""
from pathlib import Path
import os
import sys


def guard_dependencies(gclient, check_paths):
    # depot_tools normalizes relative/overridden dependency names before this
    # call. Conversion can prepare GCS output immediately. The same boundary
    # is reached again after each recursive checkout moves to its new revision.
    convert = gclient.Dependency._deps_to_objects

    def checked(dependency, deps, use_relative_paths):
        site = Path(dependency.root.root_dir)
        if not site.samefile(Path.cwd()):
            raise ValueError(f'Unexpected gclient site: {site}')
        check_paths(site, [name for name, value in deps.items() if value is not None])
        return convert(dependency, deps, use_relative_paths)

    gclient.Dependency._deps_to_objects = checked


def main(tools, expected_arch, arguments):
    # Use the same vpython dependencies and module search path as gclient.py.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from android_cipd import require_previous_sync_paths, require_sync_solutions

    sys.path.insert(0, str(Path(tools).resolve(strict=True)))
    import detect_host_arch
    import gclient

    if expected_arch and detect_host_arch.HostArch() != expected_arch:
        raise SystemExit('Select matching gclient, CIPD and vpython3 launchers before syncing')
    if not arguments or arguments[0] not in ('getdep', 'getconfig', 'sync'):
        raise SystemExit('Expected a gclient getdep, getconfig or sync command')
    if arguments[0] == 'sync':
        require_previous_sync_paths(Path.cwd(), os.environ.get('GCLIENT_FILE', '.gclient'))
        guard_dependencies(gclient, require_sync_solutions)
    sys.argv = [str(Path(tools) / 'gclient.py'), *arguments]
    with gclient.metrics.collector.print_notice_and_exit():
        sys.exit(gclient.main(sys.argv[1:]))


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3:]))

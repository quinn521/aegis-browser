"""Run the selected depot_tools sync with destination checks on each parsed DEPS."""
from pathlib import Path, PurePosixPath
import os
import sys


def guard_dependencies(gclient, check_paths, *, android_host=True):
    # depot_tools normalizes relative/overridden dependency names before this
    # call. Conversion can prepare GCS output immediately. The same boundary
    # is reached again after each recursive checkout moves to its new revision.
    convert = gclient.Dependency._deps_to_objects

    def checked(dependency, deps, use_relative_paths):
        site = Path(dependency.root.root_dir)
        if not site.samefile(Path.cwd()):
            raise ValueError(f'Unexpected gclient site: {site}')
        # target_os and get_vars() already include this DEPS and its parent
        # overrides here, including a sibling or a newly fetched recursive DEPS.
        if not android_host and ('android' in dependency.target_os or
                                 dependency.get_vars().get('checkout_android') in (True, 'True')):
            raise ValueError('Android sync requires Linux x64 gclient and CIPD')
        names, files, archives = [], [], []
        for name, value in deps.items():
            if value is None:
                continue
            names.append(name)
            if value.get('dep_type') == 'gcs':
                archives.append(name)
                if ':' in name:
                    raise ValueError('GCS dependency directory cannot contain the gclient object separator')
                for obj in value.get('objects', []):
                    object_name = obj['object_name']
                    flattened = object_name.replace('/', '_')
                    # Match the artifact, digest and migration marker written by
                    # the selected depot_tools GcsDependency implementation.
                    files.extend((name, output) for output in (
                        obj.get('output_file') or '.' + flattened,
                        '.' + flattened.replace('.', '_') + '_hash',
                        '.' + flattened.replace('.', '_') + '_content_names',
                        gclient.download_from_google_storage.construct_migration_file_name(object_name)))
        # WriteGNArgsFile() rewrites this file in place at the end of sync.
        # ParseDepsFile() sets it before conversion. With use_relative_paths it
        # is relative to the dependency. A gclient_gn_args_from target declares
        # its own file in its own DEPS and is checked when that DEPS converts.
        gn_args_file = getattr(dependency, '_gn_args_file', None)
        if gn_args_file:
            relative = PurePosixPath(gn_args_file)
            if use_relative_paths:
                relative = PurePosixPath(dependency.name) / relative
            files.append((str(relative.parent), relative.name))
        check_paths(site, names, files=files)
        from android_cipd import require_gcs_manifests, source_query
        require_gcs_manifests(site, archives)
        for name, value in deps.items():
            if value is not None and value.get('dep_type', 'git') == 'git' and os.path.lexists(site / name / '.git'):
                source_query(site / name, 'git')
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
        guard_dependencies(gclient, require_sync_solutions, android_host=expected_arch == 'x64')
    sys.argv = [str(Path(tools) / 'gclient.py'), *arguments]
    with gclient.metrics.collector.print_notice_and_exit():
        sys.exit(gclient.main(sys.argv[1:]))


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3:]))

"""构建前按平台只读核对完整 Chromium/V8 补丁树，禁止覆盖旧工作区。"""
import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import platform as host_platform
import re
import sys

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from ci.candidate import (
    BROWSER, android_dependency_digest, android_sync_architecture, committed_android_inputs,
    committed_android_metadata, contract, git,
    read_candidate_pin, read_committed_android_pin, verify_repository_indexes, verify_tree,
)


def android_package_inputs(browser=BROWSER, *, product_commit=None):
    """打包名称和身份记录共同使用 Android 的实际补丁序列与独立 pin。"""
    browser = Path(browser).resolve(strict=True)
    if product_commit is None:
        inputs = _file_android_inputs(browser)
        android_args = None
        android_metadata = None
    else:
        if not re.fullmatch(r'[0-9a-f]{40}', product_commit):
            raise ValueError('Android 产品提交无效')
        inputs = committed_android_inputs(browser, product_commit)
        android_args = git(browser, 'show', f'{product_commit}:./args/aegis-android.gn', binary=True).decode('utf-8')
        android_metadata = committed_android_metadata(browser, product_commit)
    with inputs as (pin, patches):
        if (not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){3}', pin['version'])
                or not re.fullmatch(r'[0-9a-f]{40}', pin['commit'])):
            raise ValueError('Android 的 Chromium 版本或提交无效')
        header = contract.android_version_header(browser, patches)
        version, _, label, code = contract.android_install_version(
            browser, header, android_args=android_args, android_metadata=android_metadata)
    return {'chromiumVersion': pin['version'], 'chromiumBase': pin['commit'],
            'patchDirectory': pin['patchDirectory'], 'productVersion': version,
            'versionName': label, 'versionCode': code}


def _browser_is_git_tracked(browser):
    try:
        git(browser, 'rev-parse', '--is-inside-work-tree')
        return True
    except Exception:
        return False


def _file_android_inputs(browser):
    pin, patches = read_candidate_pin('android', browser, require_override=True)
    patches = patches.resolve(strict=True)
    if not patches.is_dir() or not patches.is_relative_to(browser) or patches == browser:
        raise ValueError(f'Android 补丁目录必须位于 {browser} 内：{patches}')
    return nullcontext(({**pin, 'patchDirectory': patches.relative_to(browser).as_posix()}, patches))


def _checkout_has_committed_deps(source):
    try:
        return bool(git(source, 'ls-tree', 'HEAD', '--', 'DEPS'))
    except Exception:
        return False


def verify_source(source, browser=BROWSER, platform='desktop', product_commit=None, source_baseline=None,
                  producer_host=None, *, private_context=None):
    source = Path(source)
    browser = Path(browser).resolve(strict=True)
    is_private_snapshot = False
    if private_context is not None:
        from ci.android_build_snapshot import check_snapshot_lease, read_private_context
        if platform != 'android':
            raise ValueError('Private Android context requires the Android verifier')
        if source != source.resolve(strict=True):
            raise ValueError('Private verification requires the physical Android source path')
        context = read_private_context(source.parent)
        if context != private_context:
            raise ValueError('Private verification context differs from its build-owned record')
        check_snapshot_lease(source.parent, source, 8)
        is_private_snapshot = True
    else:
        source = source.resolve(strict=True)
        if platform == 'android' and os.path.lexists(source.parent / 'origin.json'):
            from ci.android_build_snapshot import read_private_context
            read_private_context(source.parent)
            is_private_snapshot = True
    verify_repository_indexes(source, android=platform == 'android')
    for repository in (source, source / 'v8'):
        if Path(git(repository, 'rev-parse', '--show-toplevel')).resolve() != repository:
            raise ValueError('构建依赖缺少独立 Git 来源，不能借用父仓库身份：' + str(repository))
    if source_baseline is not None and platform != 'android':
        raise ValueError('只有 Android 构建可复用本次重放基线')

    check_android_deps = False
    if platform == 'android':
        has_sync_marker = (
            os.path.lexists(source.parent / '.aegis-android-sync-architecture')
            or os.path.lexists(source / '.git/aegis-android-sync-architecture')
        )
        check_android_deps = (
            not is_private_snapshot
            and (has_sync_marker or _checkout_has_committed_deps(source))
        )
        if product_commit is not None or _browser_is_git_tracked(browser):
            product_commit = product_commit or git(browser, 'rev-parse', 'HEAD')
            inputs = (committed_android_inputs(browser, product_commit) if source_baseline is None else
                      nullcontext((read_committed_android_pin(browser, product_commit), None)))
        else:
            inputs = _file_android_inputs(browser)
    elif platform == 'desktop':
        pin = {'commit': (browser / 'CHROMIUM_COMMIT').read_text().strip(), 'patchDirectory': 'patches'}
        inputs = nullcontext((pin, browser / 'patches'))
    else:
        raise ValueError('不支持的源码平台：' + platform)

    sync_host_cpu = None
    with inputs as (pin, patches):
        base = pin['commit']
        if platform == 'android' and check_android_deps:
            sync_host_cpu = android_sync_architecture(source, base)
        if source_baseline is None:
            chromium_tree = verify_tree(source, base, patches)
            v8_base = git(source, 'rev-parse', base + ':v8')
            v8_tree = verify_tree(source / 'v8', v8_base, patches / 'v8')
        else:
            chromium_tree = git(source, 'rev-parse', 'HEAD^{tree}')
            v8_tree = git(source / 'v8', 'rev-parse', 'HEAD^{tree}')

    checked = 0
    # Android 的独立补丁序列已经参与完整树比对；桌面 overlay 并非其构建输入。
    overlay = sorted((browser / 'overlay').rglob('*')) if platform == 'desktop' else []
    for item in overlay:
        if not item.is_file():
            continue
        relative = item.relative_to(browser / 'overlay')
        if '.DS_Store' in relative.parts or (
                item.parent.name == '__pycache__' and item.suffix == '.pyc'):
            continue
        target = source / relative
        if not target.is_file() or item.read_bytes() != target.read_bytes():
            raise ValueError('overlay 与构建源码不一致：' + relative.as_posix())
        checked += 1
    if platform == 'desktop' and not checked:
        raise ValueError('overlay 为空，不能建立构建来源')
    result = {'platform': platform, 'chromiumBase': base,
              'patchDirectory': pin['patchDirectory'],
              'sourceHead': git(source, 'rev-parse', 'HEAD'),
              'chromiumTree': chromium_tree, 'v8Tree': v8_tree,
              'overlayFilesChecked': checked, 'sourceVerified': True,
              'built': False, 'runtimeTested': False}
    if platform == 'android' and check_android_deps:
        result['productCommit'] = product_commit
        result['chromiumVersion'] = pin['version']
        result['v8Head'] = git(source / 'v8', 'rev-parse', 'HEAD')
        system, architecture = producer_host or (host_platform.system(), host_platform.machine())
        result['producerHost'] = {'platform': system.lower(), 'architecture': architecture.lower()}
        result['syncHostCpu'] = sync_host_cpu
        result['dependenciesSha256'] = android_dependency_digest(source, browser, product_commit)
    if source_baseline is not None:
        if source_baseline != result:
            raise ValueError('Android 源码与本次重放基线不一致')
        # An exact comparison does not establish that a caller replayed the patches.
        result['sourceVerified'] = False
        result['sourceMatchesBaseline'] = True
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--source', type=Path)
    action.add_argument('--android-package-inputs', choices=['json', 'versions'],
                        help='读取独立 Android 打包输入。versions 依次输出内核与产品版本')
    action.add_argument('--desktop-identity-inputs', action='store_true', help='读取桌面共享内核版本及补丁目录')
    parser.add_argument('--platform', choices=['desktop', 'android'], default='desktop')
    parser.add_argument('--product-commit')
    parser.add_argument('--source-baseline', type=json.loads,
                        help='比较当前源码与已知快照，跳过重放并仅返回比较结论')
    parser.add_argument('--producer-host', nargs=2, metavar=('SYSTEM', 'ARCH'))
    parser.add_argument('--private-context', type=Path)
    args = parser.parse_args()
    try:
        if args.android_package_inputs:
            inputs = android_package_inputs(product_commit=args.product_commit)
            if args.android_package_inputs == 'versions':
                print(inputs['chromiumVersion'], inputs['productVersion'])
            else:
                print(json.dumps(inputs, ensure_ascii=False))
        elif args.desktop_identity_inputs:
            print(json.dumps({'chromiumBase': (BROWSER / 'CHROMIUM_COMMIT').read_text().strip(),
                              'chromiumVersion': (BROWSER / 'CHROMIUM_VERSION').read_text().strip(),
                              'patchDirectory': 'patches'}))
        else:
            context = json.loads(args.private_context.read_bytes()) if args.private_context is not None else None
            print(json.dumps(verify_source(args.source, platform=args.platform,
                                           product_commit=args.product_commit, source_baseline=args.source_baseline,
                                           producer_host=args.producer_host, private_context=context),
                             ensure_ascii=False, indent=2))
    except Exception as error:
        print('构建前源码核对未通过：' + str(error), file=sys.stderr)
        sys.exit(1)

"""构建前按平台只读核对完整 Chromium/V8 补丁树，禁止覆盖旧工作区。"""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import platform as host_platform
import sys

from ci.candidate import (
    BROWSER, android_dependency_digest, android_sync_architecture, committed_android_inputs, git,
    read_committed_android_pin, verify_tree,
)


def verify_source(source, browser=BROWSER, platform='desktop', product_commit=None, source_baseline=None,
                  producer_host=None):
    source = Path(source).resolve(strict=True)
    browser = Path(browser).resolve(strict=True)
    for repository in (source, source / 'v8'):
        if Path(git(repository, 'rev-parse', '--show-toplevel')).resolve() != repository:
            raise ValueError('构建依赖缺少独立 Git 来源，不能借用父仓库身份：' + str(repository))
    if source_baseline is not None and platform != 'android':
        raise ValueError('只有 Android 构建可复用本次重放基线')
    if platform == 'android':
        product_commit = product_commit or git(browser, 'rev-parse', 'HEAD')
        inputs = (committed_android_inputs(browser, product_commit) if source_baseline is None else
                  nullcontext((read_committed_android_pin(browser, product_commit), None)))
    elif platform == 'desktop':
        pin = {'commit': (browser / 'CHROMIUM_COMMIT').read_text().strip(), 'patchDirectory': 'patches'}
        inputs = nullcontext((pin, browser / 'patches'))
    else:
        raise ValueError('不支持的源码平台：' + platform)
    with inputs as (pin, patches):
        base = pin['commit']
        if platform == 'android':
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
        if '.DS_Store' in relative.parts:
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
    if platform == 'android':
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
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--platform', choices=['desktop', 'android'], default='desktop')
    parser.add_argument('--product-commit')
    parser.add_argument('--source-baseline', type=json.loads,
                        help='比较当前源码与已知快照，跳过重放并仅返回比较结论')
    parser.add_argument('--producer-host', nargs=2, metavar=('SYSTEM', 'ARCH'))
    args = parser.parse_args()
    try:
        print(json.dumps(verify_source(args.source, platform=args.platform,
                                       product_commit=args.product_commit, source_baseline=args.source_baseline,
                                       producer_host=args.producer_host),
                         ensure_ascii=False, indent=2))
    except Exception as error:
        print('构建前源码核对未通过：' + str(error), file=sys.stderr)
        sys.exit(1)

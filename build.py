#!/usr/bin/env python3
# Copyright 2022-2026 Google LLC.
# SPDX-License-Identifier: Apache-2.0

import argparse
import ast
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import types
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

RUST_VERSION = '1.100.1'
ZLIB_VERSION = '2.3.3'
NDK_VERSION = 'r31-beta1'
OUTPUT_VERSION = 'r31.0'

AOSP_URL = 'https://android.googlesource.com'
NDK_URL = 'https://dl.google.com/android/repository'

ROOT = Path(__file__).resolve().parent
SRC_DIR = ROOT / 'src'
BUILD_DIR = ROOT / 'build'
OUT_DIR = ROOT / 'out'
DIST_DIR = ROOT / 'dist'
PATCHES_DIR = ROOT / 'patches'
WRAPPERS_DIR = ROOT / 'wrappers'
ONDK_DIR = OUT_DIR / f'ondk-{OUTPUT_VERSION}'


# -----------------------------------------------------------------------------
# Filesystem, Process & Git Primitives
# -----------------------------------------------------------------------------

def run(cmd: list[str | Path], *, cwd: Path = ROOT, env: dict[str, str] | None = None):
    subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, check=True)


def git(*args: str | Path, cwd: Path = ROOT, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['git', '-c', 'core.symlinks=true', *(str(a) for a in args)],
        cwd=cwd,
        check=check,
    )


def apply_patch(target_dir: Path, patch_file: Path):
    data = patch_file.read_bytes().replace(b'\r\n', b'\n')
    subprocess.run(['patch', '-p1'], cwd=target_dir, input=data, check=True)


def parallel(*tasks: Callable[[], object], max_workers: int | None = None):
    if not tasks:
        return
    with ThreadPoolExecutor(max_workers=max_workers or len(tasks)) as pool:
        futures = [pool.submit(fn) for fn in tasks]
        for fut in futures:
            fut.result()


def _force_remove(func: Callable[..., Any], path: str | Path, exc: BaseException):
    if isinstance(exc, FileNotFoundError):
        return
    if os.name == 'nt' and func in (os.unlink, os.rmdir):
        try:
            os.chmod(path, stat.S_IWRITE, follow_symlinks=False)
            if func is os.unlink:
                os.unlink(path)
                return
            for attempt in range(5):
                try:
                    os.rmdir(path)
                    return
                except FileNotFoundError:
                    return
                except OSError:
                    if attempt == 4:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except FileNotFoundError:
            return
    raise exc


def _unlink(path: str | Path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except PermissionError as e:
        _force_remove(os.unlink, path, e)


def _rm_batch_unix(batch: list[str]):
    if subprocess.run(['rm', '-rf', '--', *batch], stderr=subprocess.DEVNULL).returncode != 0:
        existing = [p for p in batch if os.path.lexists(p)]
        if existing:
            subprocess.run(['chmod', '-R', 'u+rwX', '--', *existing])
            run(['rm', '-rf', '--', *existing])


def _rmtree(dirs: list[Path]):
    is_nt = os.name == 'nt'
    abs_dirs = list(dict.fromkeys(Path(os.path.abspath(d)) for d in dirs))
    dir_set = set(abs_dirs)
    frontier = deque(str(d) for d in abs_dirs if not any(p in dir_set for p in d.parents))

    workers = min((os.cpu_count() or 4) * (4 if is_nt else 1), 32 if is_nt else 16)
    target_shards = workers * 8
    skeletons: list[str] = []
    files: list[str] = []

    while frontier and len(frontier) < target_shards and len(skeletons) < target_shards:
        d = frontier.popleft()
        try:
            if not is_nt and not os.access(d, os.R_OK | os.W_OK | os.X_OK):
                os.chmod(d, stat.S_IRWXU)
            with os.scandir(d) as it:
                entries = list(it)
        except FileNotFoundError:
            continue
        skeletons.append(d)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False) and not entry.is_junction():
                frontier.append(entry.path)
            else:
                files.append(entry.path)

    def batches(items: list[str]) -> list[list[str]]:
        n = min(len(items), max(workers * 4, (len(items) + 2047) // 2048))
        return [items[i::n] for i in range(n)] if n else []

    if is_nt:
        tasks: list[Callable[[], object]] = [
            *(lambda d=d: shutil.rmtree(d, onexc=_force_remove) for d in frontier),
            *(lambda b=b: [_unlink(p) for p in b] for b in batches(files)),
        ]
    else:
        tasks = [lambda b=b: _rm_batch_unix(b) for b in batches([*files, *frontier])]
    parallel(*tasks, max_workers=workers)

    for d in reversed(skeletons):
        try:
            os.rmdir(d)
        except OSError as e:
            _force_remove(os.rmdir, d, e)


def rm_rf(*paths: Path):
    dirs: list[Path] = []
    for p in dict.fromkeys(paths):
        try:
            st = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(st.st_mode) and not (
            os.name == 'nt' and st.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        ):
            dirs.append(p)
        else:
            _unlink(p)
    if dirs:
        _rmtree(dirs)


def rm_glob(base: Path, *patterns: str):
    rm_rf(*(p for pat in patterns for p in base.glob(pat)))


def copy_file(src: Path, dst: Path):
    rm_rf(dst)
    shutil.copy2(src, dst)


def copy_symlink(src_link: Path, dst_link: Path):
    rm_rf(dst_link)
    target = os.readlink(src_link)
    if os.name == 'nt':
        target = target.replace('/', '\\')
    dst_link.symlink_to(target, target_is_directory=src_link.is_dir())


def symlink_rel(target: Path, link: Path, *, is_dir: bool | None = None):
    rm_rf(link)
    link.parent.mkdir(parents=True, exist_ok=True)
    rel = os.path.relpath(target, link.parent)
    if os.name == 'nt':
        rel = rel.replace('/', '\\')
    link.symlink_to(rel, target_is_directory=target.is_dir() if is_dir is None else is_dir)


def copy_tree(src: Path, dst: Path):
    """Two-pass copy (files/dirs first, symlinks second) for Windows symlink safety."""
    dst.mkdir(parents=True, exist_ok=True)
    symlinks: list[tuple[Path, Path]] = []

    for root, dirs, files in os.walk(src, followlinks=False):
        dst_root = dst / Path(root).relative_to(src)
        dst_root.mkdir(parents=True, exist_ok=True)

        real_dirs = []
        for d in dirs:
            s_dir = Path(root) / d
            if s_dir.is_symlink():
                symlinks.append((s_dir, dst_root / d))
            else:
                real_dirs.append(d)
                (dst_root / d).mkdir(exist_ok=True)
        dirs[:] = real_dirs

        for f in files:
            s_file = Path(root) / f
            if s_file.is_symlink():
                symlinks.append((s_file, dst_root / f))
            else:
                copy_file(s_file, dst_root / f)

    for s_link, d_link in symlinks:
        copy_symlink(s_link, d_link)


def overlay_dir(src: Path, dst: Path, *, ignore_suffix: str = ''):
    """Replace matching entries already present in dst with built artifacts from src."""
    entries = [d for d in dst.iterdir() if not (ignore_suffix and d.name.endswith(ignore_suffix))]
    for d in entries:
        s = src / d.name
        if not s.is_symlink() and s.is_file():
            copy_file(s, d)
    for d in entries:
        s = src / d.name
        if s.is_symlink():
            copy_symlink(s, d)


def sha256_file(path: Path) -> str:
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def dump_toml(data: dict[str, Any], prefix: str = '') -> str:
    def fmt(v: Any) -> str:
        if isinstance(v, bool):
            return 'true' if v else 'false'
        if isinstance(v, int):
            return str(v)
        if isinstance(v, str):
            return json.dumps(v)
        if isinstance(v, list):
            return '[' + ', '.join(fmt(x) for x in v) + ']'
        raise TypeError(f'Unsupported TOML value: {v!r}')

    scalars = [f'{k} = {fmt(v)}' for k, v in data.items() if not isinstance(v, dict)]
    blocks: list[str] = []
    if scalars:
        header = [f'[{prefix}]'] if prefix else []
        blocks.append('\n'.join(header + scalars))
    for k, v in data.items():
        if isinstance(v, dict):
            sub = f'{prefix}.{k}' if prefix else k
            blocks.append(dump_toml(v, sub).rstrip('\n'))
    return '\n\n'.join(blocks) + '\n'


def gitiles_extract(path: str, dest: Path):
    print(f"Downloading archive '{path}' into '{dest}'...", flush=True)
    rm_rf(dest)
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest.with_suffix('.tar.gz')
    rm_rf(archive)
    run(['curl', '-fSL', '--retry', '3', '-o', archive, f'{AOSP_URL}/{path}'])
    with tarfile.open(archive, mode='r:gz') as tf:
        tf.extractall(dest, filter='tar')
    archive.unlink()


def extract_var(py_src: str, name: str) -> str:
    for node in ast.parse(py_src).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    raise KeyError(f'{name} not found')


def clone_bundle(repo: str, ref: str, dest: str | None = None):
    url = f'{AOSP_URL}/{repo}'
    target_dir = SRC_DIR / (dest or repo.rsplit('/', 1)[-1])
    print(f"Cloning into '{target_dir}'...", flush=True)
    rm_rf(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    git('init', '-q', cwd=target_dir)
    git('remote', 'add', 'origin', url, cwd=target_dir)

    bundle = target_dir / 'clone.bundle'
    if subprocess.run(['curl', '-fsSL', f'{url}/clone.bundle', '-o', 'clone.bundle'], cwd=target_dir).returncode == 0:
        git('fetch', '-q', '-u', 'clone.bundle', '+refs/*:refs/*', cwd=target_dir)
        bundle.unlink()
        if git('reset', '--hard', ref, cwd=target_dir, check=False).returncode == 0:
            return

    bundle.unlink(missing_ok=True)
    git('fetch', '--depth', '1', 'origin', ref, cwd=target_dir)
    git('reset', '--hard', 'FETCH_HEAD', cwd=target_dir)


def clone_sha(url: str, sha: str, dest: str | None = None):
    target_dir = SRC_DIR / (dest or url.rsplit('/', 1)[-1])
    print(f"Cloning into '{target_dir}'...", flush=True)
    rm_rf(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    git('init', '-q', cwd=target_dir)
    git('remote', 'add', 'origin', url, cwd=target_dir)
    git('fetch', '--depth', '1', 'origin', sha, cwd=target_dir)
    git('reset', '--hard', 'FETCH_HEAD', cwd=target_dir)


def git_clone_branch(url: str, branch: str, dest: str | None = None):
    target_dir = SRC_DIR / (dest or url.rsplit('/', 1)[-1])
    rm_rf(target_dir)
    git('clone', '--single-branch', '--depth', '1', '--branch', branch, url, target_dir)


# -----------------------------------------------------------------------------
# Shared Build Pipeline & Host Abstraction
# -----------------------------------------------------------------------------

class Host:
    os_name: str
    arch: str
    ndk_dirname: str
    triple: str
    dyn_ext: str = ''
    exe_suffix: str = ''
    host_cc: str = ''
    host_cxx: str = ''
    runtimes_triple: str = ''
    build_cxx_runtimes: bool = True

    def __init__(self, arch: str):
        self.arch = arch
        self.shim_dir = BUILD_DIR / 'shims'
        self.cc = (self.shim_dir / f'clang{self.exe_suffix}').as_posix()
        self.cxx = (self.shim_dir / f'clang++{self.exe_suffix}').as_posix()

    @property
    def runtimes_dir(self) -> Path:
        raise NotImplementedError

    @property
    def clang_res(self) -> Path:
        return self.runtimes_dir / 'clang-res'

    def ndk_zip_name(self) -> str:
        return f'android-ndk-{NDK_VERSION}-{self.os_name}.zip'

    def setup_env(self):
        pass

    def is_host_binary(self, path: Path) -> bool:
        raise NotImplementedError

    def strip_cmd(self) -> list[str | Path]:
        return [OUT_DIR / f'llvm/bin/llvm-strip{self.exe_suffix}', '--strip-all-gnu']

    def iter_host_binaries(self) -> Iterator[Path]:
        for root, dirs, files in os.walk(ONDK_DIR, followlinks=False):
            rel_root = Path(root).relative_to(ONDK_DIR)
            dirs[:] = [
                d for d in dirs
                if d != 'sysroot'
                and (rel_root / d).as_posix() not in ('simpleperf/bin/android', 'toolchains/rust/lib/rustlib/src')
                and not (rel_root / d).as_posix().endswith('/lib/clang')
            ]
            for f in files:
                p = Path(root) / f
                if self.is_host_binary(p):
                    yield p

    def strip_binaries(self):
        targets = [
            p.relative_to(ONDK_DIR) for p in self.iter_host_binaries()
            if not re.match(r'^(lib)?std-[0-9a-f]+\.', p.name)
        ]
        if targets:
            run([*self.strip_cmd(), *targets], cwd=ONDK_DIR)

    def cmake_install(self, src: Path, build_dir: Path, cfg: dict[str, str | Path], *, env: dict[str, str] | None = None):
        defs = [f'-D{k}={v.as_posix() if isinstance(v, Path) else v}' for k, v in cfg.items()]
        run(['cmake', '-G', 'Ninja', '-S', src, '-B', build_dir, *defs], env=env)
        run(['cmake', '--build', build_dir, '--target', 'install'], env=env)

    # -- Clone Stage ----------------------------------------------------------

    def extra_ndk_repos(self) -> list[tuple[str, str]]:
        return []

    def extra_clone_tasks(self, revs: dict[str, str]) -> list[Callable[[], object]]:
        return []

    def download_ndk(self) -> Path:
        ndk_zip = SRC_DIR / self.ndk_zip_name()
        if not ndk_zip.exists():
            SRC_DIR.mkdir(parents=True, exist_ok=True)
            url = f'{NDK_URL}/{ndk_zip.name}'
            print(f'Downloading {url}...', flush=True)
            part = ndk_zip.with_suffix('.zip.part')
            rm_rf(part)
            run(['curl', '-fSL', '--retry', '3', '-o', part.name, url], cwd=SRC_DIR)
            part.rename(ndk_zip)
        return ndk_zip

    def clone_ndk(self):
        ndk_dirs = (
            'llvm-project', 'llvm_android', 'toolchain-utils', 'zstd', 'zlib',
            'make', 'ndk', 'musl-sysroot',
        )
        rm_rf(*(SRC_DIR / name for name in ndk_dirs))

        ndk_zip = self.download_ndk()
        with zipfile.ZipFile(ndk_zip) as zf:
            prefix = f'/toolchains/llvm/prebuilt/{self.ndk_dirname}/aosp_manifest_'
            manifest_name = next(
                n for n in zf.namelist()
                if prefix in n and n.endswith('.xml')
            )
            manifest_xml = zf.read(manifest_name)
        revs = {p.attrib['name']: p.attrib['revision'] for p in ET.fromstring(manifest_xml).findall('project')}

        top_ndk_repos = [('toolchain/make', 'mirror-goog-main-tools'), *self.extra_ndk_repos()]
        parallel(
            lambda: clone_bundle('toolchain/llvm_android', revs['toolchain/llvm_android']),
            lambda: clone_bundle('platform/external/toolchain-utils', revs['platform/external/toolchain-utils']),
            lambda: clone_bundle('platform/external/zstd', revs['platform/external/zstd']),
            lambda: git_clone_branch('https://github.com/zlib-ng/zlib-ng', ZLIB_VERSION, 'zlib'),
            *(lambda r=repo, b=branch: git_clone_branch(f'{AOSP_URL}/{r}', b) for repo, branch in top_ndk_repos),
            *self.extra_clone_tasks(revs),
        )

        sys.path.insert(0, str(SRC_DIR / 'llvm_android/src'))
        from llvm_android import android_version
        llvm_sha = android_version.get_git_sha()

        clone_sha('https://github.com/llvm/llvm-project', llvm_sha)

        apply_patch(SRC_DIR / 'make', PATCHES_DIR / 'support_make_musl.patch')

        if os.name == 'nt':
            sys.modules.setdefault('fcntl', types.ModuleType('fcntl'))
        sys.path.insert(0, str(SRC_DIR / 'toolchain-utils'))
        from llvm_tools import patch_manager

        rc = patch_manager.main([
            '--svn_version', android_version.get_svn_revision_number(),
            '--patch_metadata_file', str(SRC_DIR / 'llvm_android/patches/PATCHES.json'),
            '--src_path', str(SRC_DIR / 'llvm-project'),
        ])
        if rc:
            sys.exit(rc)

    def clone_rust(self):
        rust_dir = SRC_DIR / 'rust'
        git_clone_branch('https://github.com/rust-lang/rust', RUST_VERSION)
        for sub in ('src/llvm-project', 'src/gcc', 'src/tools/enzyme'):
            git('config', 'set', '-f', '.gitmodules', f'submodule.{sub}.update', 'none', cwd=rust_dir)
        git('submodule', 'update', '--init', '--depth=1', cwd=rust_dir)

        for patch_name in (
            'support_ndk_llvm_r31.patch',
            'support_static_libcxx.patch',
            'support_external_lld.patch',
            'support_self_contained_musl.patch',
        ):
            apply_patch(rust_dir, PATCHES_DIR / patch_name)

        symlink_rel(SRC_DIR / 'llvm-project', rust_dir / 'src/llvm-project', is_dir=True)

    # -- Build Stage: Runtimes, LLVM, Tools & Rust ----------------------------

    def prepare_runtimes_dir(self):
        rm_rf(self.runtimes_dir)

    def builtins_cmake_cfg(self) -> dict[str, str | Path]:
        return {}

    def runtimes_cmake_cfg(self) -> dict[str, str | Path]:
        return {}

    def ensure_shims(self, *, self_llvm: bool):
        pass

    def build_runtimes(self):
        # Build compiler-rt builtins (+ libunwind/libc++abi/libc++ when enabled) with Host Clang.
        triple = self.runtimes_triple or self.triple

        self.prepare_runtimes_dir()
        self.clang_res.mkdir(parents=True, exist_ok=True)

        # Build compiler-rt builtins into clang_res
        self.cmake_install(
            SRC_DIR / 'llvm-project/compiler-rt/lib/builtins',
            BUILD_DIR / 'compiler-rt-builtins',
            {
                'CMAKE_BUILD_TYPE': 'Release',
                'CMAKE_INSTALL_PREFIX': self.clang_res,
                'CMAKE_C_COMPILER': self.host_cc,
                'CMAKE_ASM_COMPILER': self.host_cc,
                'CMAKE_C_COMPILER_TARGET': triple,
                'CMAKE_ASM_COMPILER_TARGET': triple,
                'CMAKE_TRY_COMPILE_TARGET_TYPE': 'STATIC_LIBRARY',
                'COMPILER_RT_DEFAULT_TARGET_ONLY': 'ON',
                'LLVM_ENABLE_PER_TARGET_RUNTIME_DIR': 'OFF',
            } | self.builtins_cmake_cfg(),
        )

        # Build libunwind, libc++abi, and libc++ into runtimes_dir
        if self.build_cxx_runtimes:
            host_res = Path(subprocess.check_output([self.host_cc, '-print-resource-dir'], text=True).strip())
            (self.clang_res / 'include').symlink_to(host_res / 'include', target_is_directory=True)
            self.cmake_install(
                SRC_DIR / 'llvm-project/runtimes',
                BUILD_DIR / 'runtimes',
                {
                    'CMAKE_BUILD_TYPE': 'Release',
                    'CMAKE_INSTALL_PREFIX': self.runtimes_dir,
                    'CMAKE_C_COMPILER': self.host_cc,
                    'CMAKE_CXX_COMPILER': self.host_cxx,
                    'CMAKE_ASM_COMPILER': self.host_cc,
                    'CMAKE_C_COMPILER_TARGET': triple,
                    'CMAKE_CXX_COMPILER_TARGET': triple,
                    'CMAKE_ASM_COMPILER_TARGET': triple,
                    'CMAKE_POSITION_INDEPENDENT_CODE': 'ON',
                    'LLVM_ENABLE_RUNTIMES': 'libunwind;libcxxabi;libcxx',
                    'LLVM_ENABLE_PER_TARGET_RUNTIME_DIR': 'OFF',
                    'LLVM_HOST_TRIPLE': triple,
                    'LLVM_DEFAULT_TARGET_TRIPLE': triple,
                    'LIBUNWIND_USE_COMPILER_RT': 'ON',
                    'LIBUNWIND_HAS_DL_LIB': 'OFF',
                    'LIBUNWIND_HAS_PTHREAD_LIB': 'OFF',
                    'LIBCXXABI_USE_COMPILER_RT': 'ON',
                    'LIBCXXABI_ENABLE_SHARED': 'OFF',
                    'LIBCXXABI_HAS_CXA_THREAD_ATEXIT_IMPL': 'OFF',
                    'LIBCXXABI_HAS_DL_LIB': 'OFF',
                    'LIBCXXABI_HAS_PTHREAD_LIB': 'OFF',
                    'LIBCXX_USE_COMPILER_RT': 'ON',
                    'LIBCXX_ENABLE_STATIC_ABI_LIBRARY': 'ON',
                    'LIBCXX_ENABLE_ABI_LINKER_SCRIPT': 'OFF',
                    'LIBCXX_HAS_PTHREAD_LIB': 'OFF',
                    'LIBCXX_HAS_RT_LIB': 'OFF',
                    'LIBCXX_HAS_ATOMIC_LIB': 'OFF',
                    'LIBCXX_INCLUDE_TESTS': 'OFF',
                    'LIBCXXABI_INCLUDE_TESTS': 'OFF',
                    'LIBUNWIND_INCLUDE_TESTS': 'OFF',
                } | self.runtimes_cmake_cfg(),
            )

        # Point Host Clang shims at our newly built builtins and runtimes
        self.ensure_shims(self_llvm=False)

    def tools_cmake_cfg(self, prefix: Path) -> dict[str, str | Path]:
        return {
            'CMAKE_BUILD_TYPE': 'Release',
            'CMAKE_INSTALL_PREFIX': prefix,
            'CMAKE_C_COMPILER': self.cc,
            'CMAKE_CXX_COMPILER': self.cxx,
            'CMAKE_POLICY_VERSION_MINIMUM': '3.5',
            'CMAKE_C_FLAGS': '-Os -fomit-frame-pointer -w',
            'CMAKE_CXX_FLAGS': '-Os -fomit-frame-pointer -w -fno-rtti -fno-exceptions',
        }

    def build_tools(self):
        self.ensure_shims(self_llvm=True)
        tools_out = OUT_DIR / 'tools'
        rm_rf(tools_out)
        cfg = self.tools_cmake_cfg(tools_out)
        self.cmake_install(
            SRC_DIR / 'make',
            BUILD_DIR / 'make',
            cfg | {
                'CMAKE_C_STANDARD': '17',
                'CMAKE_C_FLAGS': f"{cfg['CMAKE_C_FLAGS']} -Wno-incompatible-pointer-types",
            },
        )

    def llvm_cmake_cfg(self, prefix: Path) -> dict[str, str | Path]:
        ver_src = (SRC_DIR / 'llvm_android/src/llvm_android/android_version.py').read_text()
        patch_level = extract_var(ver_src, '_patch_level')
        svn_rev = extract_var(ver_src, '_svn_revision')
        return {
            'CMAKE_BUILD_TYPE': 'Release',
            'CMAKE_INSTALL_PREFIX': prefix,
            'CMAKE_C_COMPILER': self.cc,
            'CMAKE_CXX_COMPILER': self.cxx,
            'LLVM_TARGETS_TO_BUILD': 'AArch64;ARM;BPF;RISCV;WebAssembly;X86',
            'LLVM_VERSION_PATCH': patch_level,
            'LLVM_VERSION_SUFFIX': '',
            'CLANG_VENDOR': f'Android (ONDK {OUTPUT_VERSION}, based on {svn_rev})',
            'CLANG_REPOSITORY_STRING': 'https://android.googlesource.com/toolchain/llvm-project',
            'BUG_REPORT_URL': 'https://github.com/topjohnwu/ondk/issues',
            'CLANG_DEFAULT_LINKER': 'lld',
            'CLANG_DEFAULT_OBJCOPY': 'llvm-objcopy',
            'CLANG_ENABLE_OBJC_REWRITER': 'OFF',
            'CLANG_PYTHON_BINDINGS_VERSIONS': '3',
            'CMAKE_PLATFORM_NO_VERSIONED_SONAME': 'ON',
            'LLVM_TARGET_ARCH': self.arch,
            'LLVM_HOST_TRIPLE': self.triple,
            'LLVM_DEFAULT_TARGET_TRIPLE': self.triple,
            'LLVM_ENABLE_ZLIB': 'FORCE_ON',
            'ZLIB_LIBRARY': OUT_DIR / 'zlib/lib/libz.a',
            'ZLIB_INCLUDE_DIR': OUT_DIR / 'zlib/include',
            'LLVM_ENABLE_LIBXML2': 'OFF',
            'LLVM_ENABLE_ZSTD': 'FORCE_ON',
            'LLVM_USE_STATIC_ZSTD': 'ON',
            'zstd_LIBRARY': OUT_DIR / 'zstd/lib/libzstd.a',
            'zstd_INCLUDE_DIR': OUT_DIR / 'zstd/include',
            'LLVM_INCLUDE_TESTS': 'OFF',
            'LLVM_ENABLE_LIBEDIT': 'OFF',
            'LLVM_ENABLE_TERMINFO': 'OFF',
            'LLVM_ENABLE_BINDINGS': 'OFF',
            'LLVM_ENABLE_Z3_SOLVER': 'OFF',
            'LLVM_ENABLE_ASSERTIONS': 'OFF',
            'LLVM_UNREACHABLE_OPTIMIZE': 'OFF',
            'LLVM_INCLUDE_EXAMPLES': 'OFF',
            'LLVM_INCLUDE_DOCS': 'OFF',
            'LLVM_INCLUDE_BENCHMARKS': 'OFF',
            'LLVM_ENABLE_WARNINGS': 'OFF',
            'LLVM_INSTALL_UTILS': 'ON',
            'LLVM_ENABLE_PROJECTS': 'clang;lld;clang-tools-extra;polly;bolt',
            'LLVM_ENABLE_LTO': 'Thin',
            'LLVM_ENABLE_PLUGINS': 'FORCE_ON',
        }

    def build_llvm_deps(self):
        self.cmake_install(SRC_DIR / 'zlib', BUILD_DIR / 'zlib', self.tools_cmake_cfg(OUT_DIR / 'zlib') | {
            'CMAKE_INSTALL_LIBDIR': 'lib',
            'CMAKE_POSITION_INDEPENDENT_CODE': 'ON',
            'ZLIB_COMPAT': 'ON',
            'BUILD_SHARED_LIBS': 'OFF',
            'BUILD_TESTING': 'OFF',
        })
        self.cmake_install(SRC_DIR / 'zstd/build/cmake', BUILD_DIR / 'zstd', self.tools_cmake_cfg(OUT_DIR / 'zstd') | {
            'CMAKE_INSTALL_LIBDIR': 'lib',
            'CMAKE_POSITION_INDEPENDENT_CODE': 'ON',
            'ZSTD_BUILD_PROGRAMS': 'OFF',
            'ZSTD_BUILD_SHARED': 'OFF',
        })

    def build_llvm(self):
        rm_rf(OUT_DIR / 'llvm', OUT_DIR / 'zlib', OUT_DIR / 'zstd')
        self.build_llvm_deps()
        llvm_out = OUT_DIR / 'llvm'
        cfg = self.llvm_cmake_cfg(llvm_out) | {'LLVM_LINK_LLVM_DYLIB': 'ON'}
        self.cmake_install(SRC_DIR / 'llvm-project/llvm', BUILD_DIR / 'llvm', cfg)
        copy_tree(self.clang_res / 'lib', next((llvm_out / 'lib/clang').glob('*')) / 'lib')

    def build_ndk(self):
        self.build_runtimes()
        self.build_llvm()
        self.build_tools()

    def rust_bootstrap_cfg(self, env: dict[str, str]) -> dict[str, Any]:
        llvm_bin = OUT_DIR / 'llvm/bin'
        env['LZMA_API_STATIC'] = '1'
        env['AR'] = (llvm_bin / f'llvm-ar{self.exe_suffix}').as_posix()
        env['RANLIB'] = (llvm_bin / f'llvm-ranlib{self.exe_suffix}').as_posix()
        env['NM'] = (llvm_bin / f'llvm-nm{self.exe_suffix}').as_posix()

        cfg = tomllib.loads((ROOT / 'bootstrap.toml').read_text())
        cfg.setdefault('build', {})['build-dir'] = (BUILD_DIR / 'rust').as_posix()
        cfg.setdefault('install', {})['prefix'] = (OUT_DIR / 'rust').as_posix()
        cfg.setdefault('target', {})[self.triple] = {
            'llvm-config': (llvm_bin / f'llvm-config{self.exe_suffix}').as_posix(),
            'cc': self.cc,
            'cxx': self.cxx,
            'linker': self.cc,
            'ar': (llvm_bin / f'llvm-ar{self.exe_suffix}').as_posix(),
        }
        return cfg

    def build_rust(self):
        self.ensure_shims(self_llvm=True)
        rm_rf(OUT_DIR / 'rust')
        env = os.environ.copy()
        BUILD_DIR.mkdir(parents=True, exist_ok=True)
        cfg_path = BUILD_DIR / 'bootstrap.toml'
        cfg_path.write_text(dump_toml(self.rust_bootstrap_cfg(env)))

        run([sys.executable, './x.py', '--config', cfg_path.as_posix(), '--build', self.triple, 'install'],
            cwd=SRC_DIR / 'rust', env=env)

    # -- NDK Packaging & Verification Stage -----------------------------------

    def prepare_ndk(self) -> dict[Path, str]:
        ndk_zip = self.download_ndk()
        extract_tmp = BUILD_DIR / 'ndk-tmp'

        rm_rf(extract_tmp, ONDK_DIR)
        extract_tmp.mkdir(parents=True, exist_ok=True)
        rel_zip = Path(os.path.relpath(ndk_zip, extract_tmp)).as_posix()
        run(['unzip', '-q', rel_zip], cwd=extract_tmp)
        extracted_dirs = list(extract_tmp.iterdir())
        if len(extracted_dirs) != 1:
            sys.exit(f'Unexpected archive layout in {ndk_zip.name}: {extracted_dirs}')
        extracted_dirs[0].rename(ONDK_DIR)
        rm_rf(extract_tmp)
        (ONDK_DIR / 'ONDK_VERSION').write_text(f'{OUTPUT_VERSION}\n')

        llvm_dir = ONDK_DIR / f'toolchains/llvm/prebuilt/{self.ndk_dirname}'
        prebuilt_bin = ONDK_DIR / f'prebuilt/{self.ndk_dirname}/bin'

        rm_glob(llvm_dir,
                'python3', 'musl',
                'bin/lldb*', 'bin/liblldb*', 'bin/libxml2*', 'bin/libwinpthread*',
                'lib/liblldb*', 'lib/libpython*', 'lib/python*', 'lib/site-packages',
                'lib/libxml2*', 'lib/libedit*', 'lib/libncurses*', 'lib/libform*',
                'lib/libpanel*', 'lib/liblzma*', 'lib/libwinpthread*', 'lib/libc++*',
                'lib/libc_musl*', 'lib/libjemalloc5*', 'lib/LICENSE.musl', 'lib/libunwind*',
                'lib/libsimpleperf_readelf.a', 'lib/LLVMPolly.so',
                'lib/*-linux-*', 'lib/*-windows-*')
        rm_glob(ONDK_DIR, 'ndk-gdb*', 'ndk-lldb*', 'ndk-stack*',
                f'prebuilt/{self.ndk_dirname}/lib64',
                f'simpleperf/bin/{self.os_name}')
        rm_glob(prebuilt_bin, 'ndk-gdb*', 'ndkgdb.pyz', 'ndk-stack*', 'ndkstack.pyz')

        return {p: sha256_file(p) for p in self.iter_host_binaries()}

    def link_rustlib_tools(self, rust_dir: Path, llvm_dir: Path):
        rustlib_bin = rust_dir / f'lib/rustlib/{self.triple}/bin'
        llvm_bin = llvm_dir / 'bin'
        symlink_rel(llvm_bin / f'lld{self.exe_suffix}', rustlib_bin / f'rust-lld{self.exe_suffix}')
        symlink_rel(llvm_bin / f'llvm-objcopy{self.exe_suffix}', rustlib_bin / f'rust-objcopy{self.exe_suffix}')

    def wire_ndk_toolchains(self, rust_dir: Path, llvm_dir: Path):
        """Unix default: stage libLLVM/libclang shared libs in rust/lib and symlink into llvm/lib."""
        overlay_dir(OUT_DIR / 'llvm/bin', llvm_dir / 'bin')
        for lib in (OUT_DIR / 'llvm/lib').glob(f'*.{self.dyn_ext}*'):
            dst = rust_dir / 'lib' / lib.name
            if not (dst.exists() or dst.is_symlink()):
                if lib.is_symlink():
                    copy_symlink(lib, dst)
                else:
                    copy_file(lib, dst)
        for lib in (rust_dir / 'lib').glob(f'*.{self.dyn_ext}*'):
            symlink_rel(lib, llvm_dir / 'lib' / lib.name)
        self.link_rustlib_tools(rust_dir, llvm_dir)

    def package(self):
        orig_hashes = self.prepare_ndk()

        rust_dir = ONDK_DIR / 'toolchains/rust'
        llvm_dir = ONDK_DIR / f'toolchains/llvm/prebuilt/{self.ndk_dirname}'
        prebuilt_bin = ONDK_DIR / f'prebuilt/{self.ndk_dirname}/bin'

        copy_tree(OUT_DIR / 'rust', rust_dir)
        for old in rust_dir.rglob('*.old'):
            rm_rf(old)

        self.wire_ndk_toolchains(rust_dir, llvm_dir)
        host_builtins = next((OUT_DIR / 'llvm/lib/clang').glob(f'*/lib/{self.os_name}'))
        clang_lib_dir = next((llvm_dir / 'lib/clang').glob('*/lib'))
        copy_tree(host_builtins, clang_lib_dir / self.os_name)
        overlay_dir(OUT_DIR / 'tools/bin', prebuilt_bin, ignore_suffix='.dll')

        # Verify every upstream host binary was replaced and no symlinks are broken
        unreplaced = [
            p for p, old_hash in orig_hashes.items()
            if p.exists() and not p.is_symlink() and sha256_file(p) == old_hash
        ]
        dangling: list[Path] = []
        for root, dirs, files in os.walk(ONDK_DIR, followlinks=False):
            for name in (*dirs, *files):
                p = Path(root) / name
                if p.is_symlink() and not p.exists():
                    dangling.append(p)
        if unreplaced or dangling:
            if unreplaced:
                print('Error: Unreplaced host binaries in NDK:', file=sys.stderr)
                for p in unreplaced:
                    print(f'  {p.relative_to(ROOT)}', file=sys.stderr)
            if dangling:
                print('Error: Dangling symlinks in NDK:', file=sys.stderr)
                for p in dangling:
                    print(f'  {p.relative_to(ROOT)}', file=sys.stderr)
            sys.exit(1)

        # Strip all host binaries shipped in the final ONDK tree
        self.strip_binaries()
        self.verify_package()

    def verify_package(self):
        pass

    def verify_isolated_tools(
        self,
        run_isolated: Callable[..., None],
        ondk_root: Path,
        map_tmp: Callable[[Path], Path] = lambda p: p,
    ):
        llvm_bin = ondk_root / f'toolchains/llvm/prebuilt/{self.ndk_dirname}/bin'
        prebuilt_bin = ondk_root / f'prebuilt/{self.ndk_dirname}/bin'
        rust_bin = ondk_root / 'toolchains/rust/bin'

        for cmd in (
            [llvm_bin / 'clang', '--version'],
            [llvm_bin / 'ld.lld', '--version'],
            [prebuilt_bin / 'make', '--version'],
            [rust_bin / 'rustc', '-vV'],
            [rust_bin / 'cargo', '--version'],
            [rust_bin / 'clippy-driver', '--version'],
            [rust_bin / 'rustfmt', '--version'],
            [rust_bin / 'rust-analyzer', '--version'],
        ):
            run_isolated(cmd)
        run_isolated(
            [ondk_root / 'toolchains/rust/libexec/rust-analyzer-proc-macro-srv', '--version'],
            extra_env={'RUST_ANALYZER_INTERNALS_DO_NOT_USE': '1'},
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            test_tmp = map_tmp(tmp_dir)
            (tmp_dir / 'pm.rs').write_text(
                'extern crate proc_macro;\n'
                '#[proc_macro]\n'
                'pub fn id(t: proc_macro::TokenStream) -> proc_macro::TokenStream { t }\n'
            )
            (tmp_dir / 'main.rs').write_text('fn main() { assert_eq!(pm::id!(42), 42); }\n')
            pm_lib = test_tmp / f'{"" if self.os_name == "windows" else "lib"}pm.{self.dyn_ext}'
            run_isolated([rust_bin / 'rustc', '--crate-type', 'proc-macro', test_tmp / 'pm.rs', '--out-dir', test_tmp], tmp_dir=tmp_dir)
            run_isolated([rust_bin / 'rustc', '--extern', f'pm={pm_lib}', test_tmp / 'main.rs', '--out-dir', test_tmp], tmp_dir=tmp_dir)
            run_isolated([test_tmp / 'main'], tmp_dir=tmp_dir)

    def dist(self):
        if not ONDK_DIR.is_dir():
            sys.exit(f"Missing {ONDK_DIR}; run 'package' action first")
        DIST_DIR.mkdir(parents=True, exist_ok=True)
        archive = DIST_DIR / f'{ONDK_DIR.name}-{self.os_name}-{self.arch}.tar.xz'

        xz_cmd = ['xz', '--x86', '--lzma2'] if self.arch == 'x86_64' else ['xz']
        with archive.open('wb') as out_f:
            tar_proc = subprocess.Popen(['tar', '-c', ONDK_DIR.name], cwd=OUT_DIR, stdout=subprocess.PIPE)
            assert tar_proc.stdout is not None
            xz_proc = subprocess.Popen(xz_cmd, stdin=tar_proc.stdout, stdout=out_f)
            tar_proc.stdout.close()
            tar_rc = tar_proc.wait()
            xz_rc = xz_proc.wait()
            if tar_rc != 0 or xz_rc != 0:
                sys.exit(1)


# -----------------------------------------------------------------------------
# Platform Implementations
# -----------------------------------------------------------------------------

class LinuxHost(Host):
    os_name = 'linux'
    dyn_ext = 'so'

    FORBIDDEN_NEEDED = (
        'libc.so.6', 'libm.so.6', 'libpthread.so.0', 'libdl.so.2', 'librt.so.1',
        'libgcc_s.so.1', 'libstdc++.so.6',
    )
    TOOLS_RPATH = '$ORIGIN/../lib:$ORIGIN/../../../toolchains/rust/lib'

    def __init__(self, arch: str):
        super().__init__(arch)
        self.ndk_dirname = 'linux-arm64' if arch == 'aarch64' else 'linux-x86_64'
        self.triple = f'{arch}-unknown-linux-musl'
        self.runtimes_triple = self.triple
        suffix = os.environ.get('LINUX_HOST_LLVM_SUFFIX', '')
        self.host_cc = f'clang{suffix}'
        self.host_cxx = f'clang++{suffix}'
        self.sysroot = OUT_DIR / 'musl-sysroot'
        self.stage0_dir: Path | None = None

    @property
    def runtimes_dir(self) -> Path:
        return self.sysroot

    def extra_clone_tasks(self, revs: dict[str, str]) -> list[Callable[[], object]]:
        bt_rev = revs['platform/prebuilts/build-tools']
        return [
            lambda: gitiles_extract(
                f'platform/prebuilts/build-tools/+archive/{bt_rev}/sysroots/{self.triple}.tar.gz',
                SRC_DIR / 'musl-sysroot',
            ),
        ]

    def ndk_zip_name(self) -> str:
        return f'android-ndk-{NDK_VERSION}-{self.ndk_dirname}.zip'

    def is_host_binary(self, path: Path) -> bool:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open('rb') as f:
            hdr = f.read(18)
        if len(hdr) < 18 or hdr[:4] != b'\x7fELF':
            return False
        endian = 'little' if hdr[5] == 1 else 'big'
        return int.from_bytes(hdr[16:18], endian) in (2, 3)  # ET_EXEC, ET_DYN

    def prepare_runtimes_dir(self):
        rm_rf(self.sysroot)
        copy_tree(SRC_DIR / 'musl-sysroot', self.sysroot)
        rm_rf(self.sysroot / 'lib/libz.a', self.sysroot / 'include/zlib.h', self.sysroot / 'include/zconf.h')
        (self.sysroot / 'usr').symlink_to('.')

    def builtins_cmake_cfg(self) -> dict[str, str | Path]:
        return {
            'CMAKE_SYSROOT': self.sysroot,
            'CMAKE_C_FLAGS': f'-Os -fomit-frame-pointer -fPIC --target={self.triple} --sysroot={self.sysroot.as_posix()}',
        }

    def runtimes_cmake_cfg(self) -> dict[str, str | Path]:
        rt_flags = f'-resource-dir={self.clang_res.as_posix()} -D_LARGEFILE64_SOURCE=1 -include stdc-predef.h'
        return {
            'CMAKE_SYSROOT': self.sysroot,
            'CMAKE_TRY_COMPILE_TARGET_TYPE': 'STATIC_LIBRARY',
            'CMAKE_C_FLAGS': rt_flags,
            'CMAKE_CXX_FLAGS': rt_flags,
            'LIBUNWIND_ENABLE_SHARED': 'OFF',
            'LIBCXXABI_ENABLE_STATIC_UNWINDER': 'ON',
            'LIBCXX_HAS_MUSL_LIBC': 'ON',
            'LIBCXX_ENABLE_SHARED': 'OFF',
        }

    def ensure_shims(self, *, self_llvm: bool):
        rm_rf(self.shim_dir)
        self.shim_dir.mkdir(parents=True, exist_ok=True)
        template = (WRAPPERS_DIR / 'linux-musl-clang.sh.in').read_text()
        common = [f'-L{shlex.quote((self.sysroot / "lib").as_posix())}']
        if not self_llvm:
            common.insert(0, f'-resource-dir={shlex.quote(self.clang_res.as_posix())}')
        cxx_extra = [
            '-stdlib=libc++', '-nostdinc++',
            f'-isystem {shlex.quote((self.sysroot / "include/c++/v1").as_posix())}',
            '-D_LIBCPP_HAS_MUSL_LIBC',
        ]
        specs = (
            ('clang', str(OUT_DIR / 'llvm/bin/clang') if self_llvm else self.host_cc, common),
            ('clang++', str(OUT_DIR / 'llvm/bin/clang++') if self_llvm else self.host_cxx, [*common, *cxx_extra]),
        )
        for name, target_tool, flags in specs:
            real_path = target_tool if self_llvm else shutil.which(target_tool)
            if not real_path:
                sys.exit(f'Host compiler not found on PATH: {target_tool}')
            shim = self.shim_dir / name
            shim.write_text(
                template
                .replace('@REAL@', shlex.quote(real_path))
                .replace('@TRIPLE@', shlex.quote(self.triple))
                .replace('@SYSROOT@', shlex.quote(self.sysroot.as_posix()))
                .replace('@EXTRA_FLAGS@', ' '.join(flags))
            )
            shim.chmod(0o755)

    def cmake_install(self, src: Path, build_dir: Path, cfg: dict[str, str | Path], *, env: dict[str, str] | None = None):
        if env is None and (self.sysroot / 'lib/libc_musl.so').is_file():
            env = os.environ.copy()
            prev = env.get('LD_LIBRARY_PATH')
            musl_lib = str(self.sysroot / 'lib')
            env['LD_LIBRARY_PATH'] = f'{musl_lib}:{prev}' if prev else musl_lib
        super().cmake_install(src, build_dir, cfg, env=env)

    def tools_cmake_cfg(self, prefix: Path) -> dict[str, str | Path]:
        return super().tools_cmake_cfg(prefix) | {
            'CMAKE_INSTALL_RPATH': self.TOOLS_RPATH,
            'CMAKE_BUILD_WITH_INSTALL_RPATH': 'ON',
            'CMAKE_EXE_LINKER_FLAGS': '-fuse-ld=lld -static-libstdc++',
            'CMAKE_SHARED_LINKER_FLAGS': '-fuse-ld=lld -static-libstdc++',
        }

    def llvm_cmake_cfg(self, prefix: Path) -> dict[str, str | Path]:
        return super().llvm_cmake_cfg(prefix) | {
            'LLVM_USE_LINKER': 'lld',
            'LLVM_STATIC_LINK_CXX_STDLIB': 'ON',
            'LLVM_ENABLE_LIBCXX': 'ON',
            'CMAKE_EXE_LINKER_FLAGS': '-ljemalloc5',
        }

    def build_llvm(self):
        # Pre-stage musl runtime libs into build/llvm/lib so just-built tblgen tools run via relinterp
        llvm_build_lib = BUILD_DIR / 'llvm/lib'
        llvm_build_lib.mkdir(parents=True, exist_ok=True)
        for lib in ('libc_musl.so', 'libjemalloc5.so'):
            copy_file(self.sysroot / 'lib' / lib, llvm_build_lib / lib)
        super().build_llvm()
        # Stage musl runtime libs into out/llvm/lib so out/llvm/bin/* (clang, llvm-config, llvm-strip) run directly
        for lib in ('libc_musl.so', 'libjemalloc5.so'):
            copy_file(self.sysroot / 'lib' / lib, OUT_DIR / 'llvm/lib' / lib)

    def prepare_stage0(self) -> Path:
        """Prepare a glibc stage0 toolchain capable of bootstrapping `--build <musl>`.

        Upstream `*-unknown-linux-musl` stage0 `rustc`/`cargo` binaries dynamically require
        `/lib/ld-musl-*.so.1` and musl `libgcc_s.so.1`, so they cannot run on a glibc build
        host. Cross-bootstrapping with `--build <gnu> --host <musl>` is also unsuitable
        because stage1 would link against a glibc LLVM rather than our musl `out/llvm`.

        Instead, we drive `--build <musl>` with the glibc stage0 compiler plus the musl
        `rust-std` component, redirect stage0's `-lgcc_s` to our musl `libunwind.a`, and
        wrap `rustc` via `wrappers/linux-musl-rustc.sh.in` to bridge host/build mismatches.
        """
        # 1. Download the glibc stage0 toolchain (rustc, cargo, glibc rust-std) via Rust's
        #    bootstrap.py to reuse src/stage0 checksums and build/rust/cache.
        sys.path.insert(0, str(SRC_DIR / 'rust/src/bootstrap'))
        try:
            import bootstrap as rust_bs

            args = rust_bs.FakeArgs()
            args.build = f'{self.arch}-unknown-linux-gnu'
            args.build_dir = str(BUILD_DIR / 'rust')
            rb = rust_bs.RustBuild(args=args)
            rb.download_toolchain()

            # 2. Add the matching musl rust-std into stage0 so it can compile stage1 for musl.
            stage0_dir = Path(rb.bin_root())
            stage0_musl_lib = stage0_dir / f'lib/rustlib/{self.triple}/lib'
            if not any(stage0_musl_lib.glob('libstd-*.rlib')):
                ver, date = rb.stage0_compiler.version, rb.stage0_compiler.date
                filename = f'rust-std-{ver}-{self.triple}.tar.xz'
                tarball = Path(rb.build_dir) / 'cache' / date / filename
                tarball.parent.mkdir(parents=True, exist_ok=True)
                rust_bs.get(rb.download_url, f'dist/{date}/{filename}', str(tarball), rb.stage0_data)
                rust_bs.unpack(str(tarball), '.tar.xz', str(stage0_dir), match=f'rust-std-{self.triple}')
        finally:
            sys.path.pop(0)

        # 3. Redirect upstream stage0 musl rust-std's `-lgcc_s` (under `-crt-static`) to musl libunwind.a.
        (stage0_musl_lib / 'libgcc_s.so').write_text(f'INPUT ( {(self.sysroot / "lib/libunwind.a").as_posix()} )\n')

        # 4. Wrap stage0 rustc so x.py's bootstrap binary links with host_cc and stage>=1 build
        #    scripts default to the musl build triple (see wrappers/linux-musl-rustc.sh.in).
        rustc_bin, rustc_real = stage0_dir / 'bin/rustc', stage0_dir / 'bin/rustc.real'
        if not rustc_real.is_file():
            rustc_bin.rename(rustc_real)
        template = (WRAPPERS_DIR / 'linux-musl-rustc.sh.in').read_text()
        rustc_bin.write_text(
            template
            .replace('@HOST_CC@', shlex.quote(self.host_cc))
            .replace('@REAL@', shlex.quote(rustc_real.as_posix()))
        )
        rustc_bin.chmod(0o755)
        return stage0_dir

    def rust_bootstrap_cfg(self, env: dict[str, str]) -> dict[str, Any]:
        env['LD_LIBRARY_PATH'] = f"{OUT_DIR / 'llvm/lib'}:{self.sysroot / 'lib'}"
        env['PKG_CONFIG'] = 'false'
        cfg = super().rust_bootstrap_cfg(env)
        assert self.stage0_dir is not None
        cfg['build'] |= {
            'rustc': (self.stage0_dir / 'bin/rustc').as_posix(),
            'cargo': (self.stage0_dir / 'bin/cargo').as_posix(),
        }
        cfg['llvm'] |= {'use-libcxx': True, 'static-libstdcpp': True}
        cfg['rust'] |= {'bootstrap-override-lld': 'external', 'rpath': True}
        cfg['target'][self.triple] |= {
            'crt-static': False,
            'musl-root': self.sysroot.as_posix(),
            'llvm-libunwind': 'in-tree',
            'allocator': 'jemalloc',
        }
        return cfg

    def build_rust(self):
        self.stage0_dir = self.prepare_stage0()
        super().build_rust()

    def wire_ndk_toolchains(self, rust_dir: Path, llvm_dir: Path):
        super().wire_ndk_toolchains(rust_dir, llvm_dir)

        llvm_bin = llvm_dir / 'bin'
        rustlib = rust_dir / f'lib/rustlib/{self.triple}'
        for name in ('ld.lld', 'ld64.lld', 'lld-link', 'wasm-ld'):
            symlink_rel(llvm_bin / name, rustlib / 'bin/gcc-ld' / name)
        symlink_rel(llvm_bin / 'clang', rustlib / 'bin/self-contained/musl-clang')
        self_contained = rustlib / 'lib/self-contained'
        symlink_rel(rust_dir / 'lib/libc_musl.so', self_contained / 'libc_musl.so')
        for obj in ('libc.so', 'libc_musl_linker_object.o', 'relinterp.script'):
            copy_file(self.sysroot / 'lib' / obj, self_contained / obj)

    def verify_package(self):
        readobj = OUT_DIR / 'llvm/bin/llvm-readobj'
        errors: list[str] = []
        for p in self.iter_host_binaries():
            rel = p.relative_to(ONDK_DIR).as_posix()
            out = subprocess.check_output(
                [str(readobj), '--elf-output-style=GNU', '-l', '-d', '-V', str(p)],
                text=True, stderr=subprocess.DEVNULL,
            )
            if 'Requesting program interpreter:' in out or re.search(r'^\s+INTERP\s+', out, re.MULTILINE):
                errors.append(f'{rel}: unexpected PT_INTERP')
            needed = re.findall(r'\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]', out)
            if bad := [n for n in needed if n in self.FORBIDDEN_NEEDED or n.startswith('ld-linux-')]:
                errors.append(f'{rel}: forbidden DT_NEEDED {bad}')
            if 'GLIBC_' in out:
                errors.append(f'{rel}: references GLIBC_* versioned symbols')
            if not (p.name.endswith('.so') or '.so.' in p.name):
                rpaths = re.findall(r'\((?:RUNPATH|RPATH)\)\s+Library (?:runpath|rpath):\s+\[([^\]]+)\]', out)
                entries = [e for e in ':'.join(rpaths).split(':') if e]
                for lib in ('libc_musl.so', 'libjemalloc5.so'):
                    if lib in needed and not any((Path(e.replace('$ORIGIN', str(p.parent)).replace('${ORIGIN}', str(p.parent))) / lib).exists() for e in entries):
                        errors.append(f'{rel}: DT_RUNPATH {rpaths} does not resolve {lib}')
        if errors:
            sys.exit('Error: Linux musl isolation audit failed:\n  ' + '\n  '.join(errors))

        if not shutil.which('bwrap'):
            sys.exit('Error: bwrap (bubblewrap) not found on PATH')
        base_bwrap: list[str | Path] = [
            'bwrap', '--tmpfs', '/', '--proc', '/proc', '--dev', '/dev',
            '--ro-bind', ONDK_DIR, '/ondk', '--clearenv', '--setenv', 'HOME', '/tmp',
        ]

        def run_bwrap(cmd: list[str | Path], *, tmp_dir: Path | None = None, extra_env: dict[str, str] | None = None):
            mounts: list[str | Path] = ['--bind', tmp_dir, '/tmp'] if tmp_dir else ['--tmpfs', '/tmp']
            env_args = [arg for k, v in (extra_env or {}).items() for arg in ('--setenv', k, v)]
            run([*base_bwrap, *mounts, *env_args, *cmd])

        self.verify_isolated_tools(run_bwrap, Path('/ondk'), lambda _: Path('/tmp'))


class DarwinHost(Host):
    os_name = 'darwin'
    ndk_dirname = 'darwin-x86_64'
    dyn_ext = 'dylib'
    build_cxx_runtimes = False
    brew_prefix: str = ''
    xcode_bin: Path

    def __init__(self, arch: str):
        super().__init__(arch)
        self.triple = f'{arch}-apple-darwin'
        self.darwin_arch = 'arm64' if arch == 'aarch64' else arch

    @property
    def runtimes_dir(self) -> Path:
        return OUT_DIR / 'darwin-runtimes'

    def setup_env(self):
        os.environ['CMAKE_APPLE_SILICON_PROCESSOR'] = self.darwin_arch
        os.environ['MACOSX_DEPLOYMENT_TARGET'] = '11.0'
        os.environ['SDKROOT'] = subprocess.check_output(['xcrun', '--show-sdk-path'], text=True).strip()

        self.brew_prefix = subprocess.check_output(['brew', '--prefix'], text=True).strip()
        self.xcode_bin = Path(subprocess.check_output(['xcrun', '--find', 'clang'], text=True).strip()).parent
        self.host_cc = str(self.xcode_bin / 'clang')
        self.host_cxx = str(self.xcode_bin / 'clang++')
        gpatch_bin = f'{self.brew_prefix}/opt/gpatch/libexec/gnubin'

        path_parts = os.environ['PATH'].split(os.pathsep)
        if '/usr/bin' in path_parts:
            path_parts.insert(path_parts.index('/usr/bin'), str(self.xcode_bin))
        os.environ['PATH'] = os.pathsep.join([gpatch_bin, *path_parts])

    def is_host_binary(self, path: Path) -> bool:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open('rb') as f:
            hdr = f.read(24)
            if len(hdr) >= 20 and hdr[:4] == b'\xca\xfe\xba\xbe' and 1 <= int.from_bytes(hdr[4:8], 'big') < 32:
                f.seek(int.from_bytes(hdr[16:20], 'big'))
                hdr = f.read(16)
            elif len(hdr) == 24 and hdr[:4] == b'\xca\xfe\xba\xbf' and 1 <= int.from_bytes(hdr[4:8], 'big') < 32:
                f.seek(int.from_bytes(hdr[16:24], 'big'))
                hdr = f.read(16)
        if len(hdr) < 16:
            return False
        if hdr[:4] in (b'\xfe\xed\xfa\xce', b'\xfe\xed\xfa\xcf'):
            endian = 'big'
        elif hdr[:4] in (b'\xce\xfa\xed\xfe', b'\xcf\xfa\xed\xfe'):
            endian = 'little'
        else:
            return False
        return int.from_bytes(hdr[12:16], endian) in (2, 6, 8)  # MH_EXECUTE, MH_DYLIB, MH_BUNDLE

    def strip_cmd(self) -> list[str | Path]:
        return ['strip', '-x']

    def builtins_cmake_cfg(self) -> dict[str, str | Path]:
        return {
            'COMPILER_RT_ENABLE_IOS': 'OFF',
            'COMPILER_RT_ENABLE_WATCHOS': 'OFF',
            'COMPILER_RT_ENABLE_TVOS': 'OFF',
            'COMPILER_RT_ENABLE_XROS': 'OFF',
            'DARWIN_osx_BUILTIN_ARCHS': self.darwin_arch,
            'DARWIN_osx_SKIP_CC_KEXT': 'ON',
        }

    def ensure_shims(self, *, self_llvm: bool):
        rm_rf(self.shim_dir)
        self.shim_dir.mkdir(parents=True, exist_ok=True)
        target = shlex.quote(self.triple)
        specs = (
            ('clang', str(OUT_DIR / 'llvm/bin/clang') if self_llvm else self.host_cc),
            ('clang++', str(OUT_DIR / 'llvm/bin/clang++') if self_llvm else self.host_cxx),
        )
        for name, real_path in specs:
            shim = self.shim_dir / name
            # Unset DYLD_LIBRARY_PATH so Rust bootstrap's stage0/lib doesn't shadow out/llvm/lib/libLLVM.dylib on non-SIP runners.
            shim.write_text(f'#!/bin/sh\nunset DYLD_LIBRARY_PATH\nexec {shlex.quote(real_path)} --target={target} "$@"\n')
            shim.chmod(0o755)

    def llvm_cmake_cfg(self, prefix: Path) -> dict[str, str | Path]:
        return super().llvm_cmake_cfg(prefix) | {
            'LLVM_BINUTILS_INCDIR': f'{self.brew_prefix}/opt/binutils/include',
        }

    def rust_bootstrap_cfg(self, env: dict[str, str]) -> dict[str, Any]:
        env['DYLD_FALLBACK_LIBRARY_PATH'] = str(OUT_DIR / 'llvm/lib')
        cfg = super().rust_bootstrap_cfg(env)
        cfg['target'][self.triple] |= {'allocator': 'jemalloc'}
        return cfg


class WindowsHost(Host):
    os_name = 'windows'
    ndk_dirname = 'windows-x86_64'
    dyn_ext = 'dll'
    exe_suffix = '.exe'

    MINGW_SELF_CONTAINED_LIBS = (
        'libm.a', 'libmingw32.a', 'libmingwex.a', 'libiconv.a', 'libmoldname.a', 'libpthread.a',
        'libunwind.a', 'libunwind.dll.a',
        'libadvapi32.a', 'libbcrypt.a', 'libcomctl32.a', 'libcomdlg32.a', 'libcredui.a', 'libcrypt32.a',
        'libdbghelp.a', 'libgdi32.a', 'libimagehlp.a', 'libiphlpapi.a', 'libkernel32.a', 'libmsimg32.a',
        'libmsvcrt.a', 'libntdll.a', 'libodbc32.a', 'libole32.a', 'liboleaut32.a', 'libopengl32.a',
        'libpsapi.a', 'librpcrt4.a', 'libsecur32.a', 'libsetupapi.a', 'libshell32.a', 'libsynchronization.a',
        'libuser32.a', 'libuserenv.a', 'libuuid.a', 'libwinhttp.a', 'libwinmm.a', 'libwinspool.a',
        'libws2_32.a', 'libwsock32.a',
    )

    def __init__(self, arch: str):
        super().__init__(arch)
        self.triple = f'{arch}-pc-windows-gnullvm'
        self.runtimes_triple = f'{arch}-pc-windows-gnu'
        self.host_cc = 'clang'
        self.host_cxx = 'clang++'
        self.mingw_prefix = Path(os.environ.get('MINGW_PREFIX') or sys.prefix)

    @property
    def runtimes_dir(self) -> Path:
        return OUT_DIR / 'win-runtimes'

    def setup_env(self):
        os.environ['MSYS'] = 'winsymlinks:nativestrict'
        os.environ['__COMPAT_LAYER'] = 'RunAsInvoker'
        os.environ['PATH'] = f"{os.environ['PATH']}{os.pathsep}C:\\Program Files\\Git\\cmd"

    def is_host_binary(self, path: Path) -> bool:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open('rb') as f:
            hdr = f.read(64)
            if len(hdr) < 64 or hdr[:2] != b'MZ':
                return False
            f.seek(int.from_bytes(hdr[0x3c:0x40], 'little'))
            pe = f.read(26)
        return len(pe) == 26 and pe[:4] == b'PE\x00\x00' and int.from_bytes(pe[24:26], 'little') in (0x10b, 0x20b)

    def extra_ndk_repos(self) -> list[tuple[str, str]]:
        return [('platform/ndk', 'mirror-goog-main-ndk')]

    def runtimes_cmake_cfg(self) -> dict[str, str | Path]:
        rt_flags = f'-resource-dir={self.clang_res.as_posix()}'
        return {
            'CMAKE_C_FLAGS': rt_flags,
            'CMAKE_CXX_FLAGS': rt_flags,
            'LIBUNWIND_ENABLE_SHARED': 'ON',
            'LIBUNWIND_ENABLE_STATIC': 'ON',
            'LIBCXXABI_ENABLE_STATIC_UNWINDER': 'OFF',
            'LIBCXXABI_HAS_WIN32_THREAD_API': 'ON',
            'LIBCXX_HAS_WIN32_THREAD_API': 'ON',
            'LIBCXX_ENABLE_SHARED': 'ON',
            'LIBCXX_ENABLE_STATIC': 'OFF',
        }

    def ensure_shims(self, *, self_llvm: bool):
        rm_rf(self.shim_dir)
        self.shim_dir.mkdir(parents=True, exist_ok=True)
        clang_exe = self.shim_dir / 'clang.exe'
        run([self.host_cc, '-Os', '-s', '-o', clang_exe, WRAPPERS_DIR / 'win-clang.c'])
        copy_file(clang_exe, self.shim_dir / 'clang++.exe')

        rt_inc = (self.runtimes_dir / 'include/c++/v1').as_posix()
        rt_lib = (self.runtimes_dir / 'lib').as_posix()
        common = [
            f'--target={self.runtimes_triple}',
            f'-L"{rt_lib}"',
            f'--sysroot="{self.mingw_prefix.as_posix()}"' if self_llvm else f'-resource-dir="{self.clang_res.as_posix()}"',
        ]
        cxx_extra = ['-stdlib=libc++', '-nostdinc++', f'-isystem "{rt_inc}"']
        specs = (
            ('clang', str(OUT_DIR / 'llvm/bin/clang.exe') if self_llvm else self.host_cc, common),
            ('clang++', str(OUT_DIR / 'llvm/bin/clang++.exe') if self_llvm else self.host_cxx, [*common, *cxx_extra]),
        )
        for name, target_tool, flags in specs:
            real_path = target_tool if self_llvm else shutil.which(target_tool)
            if not real_path:
                sys.exit(f'Host compiler not found on PATH: {target_tool}')
            cfg_lines = [f'# {os.path.normpath(real_path)}', *flags]
            (self.shim_dir / f'{name}.cfg').write_text('\n'.join(cfg_lines) + '\n', encoding='utf-8')

    def cmake_install(self, src: Path, build_dir: Path, cfg: dict[str, str | Path], *, env: dict[str, str] | None = None):
        if env is None and (self.runtimes_dir / 'bin/libc++.dll').is_file():
            env = os.environ.copy()
            rt_bin = str(self.runtimes_dir / 'bin')
            prev = env.get('PATH')
            env['PATH'] = f'{rt_bin}{os.pathsep}{prev}' if prev else rt_bin
        super().cmake_install(src, build_dir, cfg, env=env)

    def tools_cmake_cfg(self, prefix: Path) -> dict[str, str | Path]:
        return super().tools_cmake_cfg(prefix) | {
            'CMAKE_EXE_LINKER_FLAGS': '-static',
            'CMAKE_SHARED_LINKER_FLAGS': '-static',
        }

    def build_tools(self):
        super().build_tools()
        bin_dir = OUT_DIR / 'tools/bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        toolbox_src = SRC_DIR / 'ndk/sources/host-tools/toolbox'
        for tool in ('echo', 'cmp'):
            run([self.cc, '-Os', '-fomit-frame-pointer', '-static',
                 '-o', bin_dir / f'{tool}.exe', toolbox_src / f'{tool}_win.c'])

    def llvm_cmake_cfg(self, prefix: Path) -> dict[str, str | Path]:
        return super().llvm_cmake_cfg(prefix) | {
            'LLVM_USE_LINKER': 'lld',
            'LLVM_ENABLE_LIBCXX': 'ON',
            'LLVM_ENABLE_PLUGINS': 'OFF',
            'LLVM_USE_SYMLINKS': 'ON',
            'LLVM_ENABLE_PROJECTS': 'clang;lld;clang-tools-extra;polly',
            'LLVM_HOST_TRIPLE': self.runtimes_triple,
            'LLVM_DEFAULT_TARGET_TRIPLE': self.runtimes_triple,
            'CLANG_DEFAULT_RTLIB': 'compiler-rt',
            'CLANG_DEFAULT_UNWINDLIB': 'libunwind',
            'CLANG_DEFAULT_CXX_STDLIB': 'libc++',
        }

    def build_llvm(self):
        super().build_llvm()
        for dll in ('libc++.dll', 'libunwind.dll'):
            copy_file(self.runtimes_dir / 'bin' / dll, OUT_DIR / 'llvm/bin' / dll)

    def rust_bootstrap_cfg(self, env: dict[str, str]) -> dict[str, Any]:
        dlls_dir = BUILD_DIR / 'llvm-dlls'
        rm_rf(dlls_dir)
        dlls_dir.mkdir(parents=True)
        for dll in (OUT_DIR / 'llvm/bin').glob('*.dll'):
            copy_file(dll, dlls_dir / dll.name)
        env['PATH'] = f"{dlls_dir}{os.pathsep}{env['PATH']}"

        cfg = super().rust_bootstrap_cfg(env)
        cfg['llvm'] |= {'use-libcxx': True}
        cfg['rust'] |= {'bootstrap-override-lld': 'external'}
        return cfg

    def wire_ndk_toolchains(self, rust_dir: Path, llvm_dir: Path):
        llvm_bin = llvm_dir / 'bin'
        rust_bin = rust_dir / 'bin'
        rustlib_bin = rust_dir / f'lib/rustlib/{self.triple}/bin'
        self_contained_bin = rustlib_bin / 'self-contained'

        # 1. Install Clang/LLVM binaries and runtime DLLs into llvm/bin
        for name in ('lld.exe', 'lld-link.exe', 'ld64.lld.exe'):
            (llvm_bin / name).touch()
        overlay_dir(OUT_DIR / 'llvm/bin', llvm_bin, ignore_suffix='.dll')
        symlink_rel(llvm_bin / 'lld.exe', llvm_bin / 'ld.exe')
        for dll in (OUT_DIR / 'llvm/bin').glob('*.dll'):
            copy_file(dll, llvm_bin / dll.name)
        self.link_rustlib_tools(rust_dir, llvm_dir)
        # Keep <arch>-w64-mingw32-clang.exe in bin/self-contained (not rust/bin) so
        # rustc's detect_self_contained_mingw does not see it on PATH and disable
        # self-contained mode when the sysroot is accessed through a symlink.
        self_contained_bin.mkdir(parents=True, exist_ok=True)
        mingw_clang = self_contained_bin / f'{self.arch}-w64-mingw32-clang.exe'
        symlink_rel(llvm_bin / 'clang.exe', mingw_clang)
        symlink_rel(llvm_bin / 'llvm-ar.exe', rust_bin / 'dlltool.exe')

        # 2. Share self-built LLVM and C++/unwind runtime DLLs via symlinks
        for pat in ('libLLVM*.dll', 'libc++.dll', 'libunwind.dll'):
            for dll in llvm_bin.glob(pat):
                for d in (rust_bin, rustlib_bin, self_contained_bin):
                    symlink_rel(dll, d / dll.name)
        for dll in llvm_bin.glob('libclang-cpp.dll'):
            symlink_rel(dll, self_contained_bin / dll.name)

        # 3. Stage Rust std DLLs, MinGW self-contained static libs, and compiler-rt builtins
        rustlib_dir = rust_dir / f'lib/rustlib/{self.triple}/lib'
        for std_dll in rust_bin.glob('std-*.dll'):
            symlink_rel(std_dll, rustlib_dir / std_dll.name)

        mingw_lib = self.mingw_prefix / 'lib'
        self_contained = rustlib_dir / 'self-contained'
        for lib in self.MINGW_SELF_CONTAINED_LIBS:
            rt_lib = self.runtimes_dir / 'lib' / lib
            copy_file(rt_lib if rt_lib.is_file() else mingw_lib / lib, self_contained / lib)

    def verify_package(self):
        objdump = OUT_DIR / 'llvm/bin/llvm-objdump.exe'
        sys_root = Path(os.environ.get('SystemRoot', r'C:\Windows'))
        sys32 = sys_root / 'System32'
        sys_dlls = {p.name.lower() for p in sys32.glob('*.dll')}
        llvm_dlls = {p.name.lower() for p in (OUT_DIR / 'llvm/bin').glob('*.dll')}
        rust_bin = ONDK_DIR / 'toolchains/rust/bin'
        rust_bin_dlls = {p.name.lower() for p in rust_bin.glob('*.dll')}

        errors: list[str] = []
        for p in self.iter_host_binaries():
            rel = p.relative_to(ONDK_DIR).as_posix()
            if p.suffix.lower() == '.dll':
                name = p.name.lower()
                if name not in llvm_dlls and not re.match(r'^(rustc_driver|std)-[0-9a-f]+\.dll$', name):
                    errors.append(f'{rel}: unexpected shipped DLL')
            out = subprocess.check_output([str(objdump), '--private-headers', str(p)], text=True)
            local = {q.name.lower() for q in p.parent.glob('*.dll')}
            if rel.startswith('toolchains/rust/libexec/'):
                local |= rust_bin_dlls
            for match in re.finditer(r'^\s*DLL(?: Name)?:\s*(\S+)', out, re.MULTILINE):
                dll = match.group(1)
                dl = dll.lower()
                if dl.startswith(('api-ms-win-', 'ext-ms-win-')):
                    continue
                if dl not in local and dl not in sys_dlls:
                    errors.append(f'{rel}: unresolved DLL dependency {dll}')
        if errors:
            sys.exit('Error: Windows PE isolation audit failed:\n  ' + '\n  '.join(errors))

        clean_env = {
            k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'USERPROFILE')
            if k in os.environ
        } | {'PATH': f'{sys32}{os.pathsep}{sys_root}'}

        def run_clean(cmd: list[str | Path], *, tmp_dir: Path | None = None, extra_env: dict[str, str] | None = None):
            exe = Path(f'{cmd[0]}.exe')
            env = clean_env | (extra_env or {})
            if exe.parent.name == 'libexec':
                env['PATH'] = f"{rust_bin}{os.pathsep}{env['PATH']}"
            run([exe, *cmd[1:]], cwd=tmp_dir or ROOT, env=env)

        self.verify_isolated_tools(run_clean, ONDK_DIR)


def create_host() -> Host:
    msystem = os.environ.get('MSYSTEM', '')
    if sys.platform == 'win32' or msystem:
        if not re.match(r'^CLANG(ARM)?64$', msystem):
            sys.exit('This script should run on MSYS2 CLANG64 or CLANGARM64')
        return WindowsHost('aarch64' if msystem == 'CLANGARM64' else 'x86_64')

    raw_arch = platform.machine().lower()
    native_arch = {'arm64': 'aarch64', 'amd64': 'x86_64'}.get(raw_arch, raw_arch)
    arch = os.environ.get('ARCH') or native_arch

    if sys.platform == 'darwin':
        return DarwinHost(arch)
    return LinuxHost(arch)


# -----------------------------------------------------------------------------
# CLI Entrypoint
# -----------------------------------------------------------------------------

def main():
    host = create_host()
    actions: dict[str, Callable[[], object]] = {
        'clone':      lambda: (host.clone_ndk(), host.clone_rust()),
        'clone-ndk':  host.clone_ndk,
        'clone-rust': host.clone_rust,
        'build':      lambda: (host.build_ndk(), host.build_rust()),
        'build-ndk':  host.build_ndk,
        'build-rust': host.build_rust,
        'package':    host.package,
        'dist':       lambda: (rm_rf(DIST_DIR), host.dist()),
        'clean':      lambda: rm_rf(SRC_DIR, BUILD_DIR, OUT_DIR, DIST_DIR),
    }

    parser = argparse.ArgumentParser(description='Build and package Oxidized NDK (ONDK)')
    parser.add_argument('actions', nargs='*', default=['clone', 'build', 'package', 'dist'],
                        choices=list(actions), metavar='ACTION',
                        help=f"Actions to run ({', '.join(actions)})")
    args = parser.parse_args()

    host.setup_env()
    for action in args.actions:
        actions[action]()


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Build Release Qt binary kits directly from this repository's Qt source tree."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
DEPS = json.loads((ROOT / "qt-deps.json").read_text(encoding="utf-8"))
VERSION = DEPS["version"]
MODULES = tuple(DEPS["modules"])
FFMPEG_LIBS = ("avcodec", "avformat", "avutil", "swresample", "swscale")
# These data exports belong to the pinned FFmpeg 7.1.5 Windows DLLs.
FFMPEG_DATA = set(
    "av_codec_ffversion av_format_ffversion av_util_ffversion swr_ffversion "
    "av_aes_size av_camellia_size av_cast5_size av_md5_size av_ripemd_size "
    "av_sha512_size av_sha_size av_tea_size av_tree_node_size av_twofish_size "
    "avpriv_cga_font avpriv_vga16_font".split()
)
ARTIFACT = os.environ.get("DRISCORD_OCI_ARTIFACT_TYPE", "application/vnd.driscord.artifact.v1")
META_ARTIFACT = os.environ.get("DRISCORD_OCI_META_ARTIFACT_TYPE", "application/vnd.driscord.artifact.meta.v1")
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
TARGETS = ("linux", "windows", "mac", "android")


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(*args, **kwargs):
    subprocess.run([str(arg) for arg in args], stdout=sys.stderr, check=True, **kwargs)


def oci_open(url: str, *, accept: str = MANIFEST):
    req = urllib.request.Request(url, headers={"Accept": accept})
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=600)


def download(urls, path: Path, digest: str) -> Path:
    if path.is_file() and sha256(path) == digest:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    for index, url in enumerate(urls):
        if os.environ.get("CI_FETCH_URL"):
            url = url.replace("https://", os.environ["CI_FETCH_URL"].rstrip("/") + "/", 1)
        temporary = path.with_suffix(path.suffix + ".part")
        try:
            print(f"Downloading {path.name}", file=sys.stderr, flush=True)
            with urllib.request.urlopen(url, timeout=120) as response, temporary.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            if sha256(temporary) != digest:
                raise RuntimeError(f"Checksum mismatch: {path.name}")
            temporary.replace(path)
            return path
        except OSError:
            if index == len(urls) - 1:
                raise
        finally:
            temporary.unlink(missing_ok=True)
    raise RuntimeError(f"Failed to download {path.name}")


def extract_tarball_source(cache: Path, name: str, digest: str, urls) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / ".sources.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        archive = download(urls, cache / "downloads" / (name + ".tar.xz"), digest)
        directory = cache / name
        marker = directory / ".driscord-source-sha256"
        if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != digest:
            with tempfile.TemporaryDirectory(prefix=".extract-", dir=cache) as temporary:
                with tarfile.open(archive) as packed:
                    packed.extractall(temporary, filter="data")
                extracted = Path(temporary) / name
                (extracted / marker.name).write_text(digest + "\n", encoding="utf-8")
                if directory.exists():
                    shutil.rmtree(directory)
                extracted.rename(directory)
    return directory


def ffmpeg_headers(source_dir: Path, prefix: Path) -> None:
    for library in FFMPEG_LIBS:
        dest = prefix / "include" / ("lib" + library)
        dest.mkdir(parents=True, exist_ok=True)
        for header in (source_dir / ("lib" + library)).glob("*.h"):
            shutil.copy2(header, dest)
    (prefix / "include/libavutil/avconfig.h").write_text(
        "#ifndef AVUTIL_AVCONFIG_H\n#define AVUTIL_AVCONFIG_H\n"
        "#define AV_HAVE_BIGENDIAN 0\n#define AV_HAVE_FAST_UNALIGNED 1\n#endif\n",
        encoding="utf-8",
    )


def ffmpeg_import_definition(dll: str, exports: str) -> str:
    names = re.findall(r"^  Name: (\S+)$", exports, re.M)
    if not names or len(names) != len(set(names)) or any(not re.fullmatch(r"\w+", n) for n in names):
        raise RuntimeError(f"Unexpected FFmpeg DLL exports: {dll}")
    return "LIBRARY " + dll + "\nEXPORTS\n" + "".join(
        name + (" DATA" if name in FFMPEG_DATA else "") + "\n" for name in names
    )


def prepare_ffmpeg(target: str, runtime: Path, headers: Path, prefix: Path) -> None:
    ffmpeg_headers(headers, prefix)
    libdir = prefix / "lib"
    libdir.mkdir(exist_ok=True)
    for library in FFMPEG_LIBS:
        if target == "windows":
            (dll,) = runtime.rglob(library + "-*.dll")
            (prefix / "bin").mkdir(exist_ok=True)
            shutil.copy2(dll, prefix / "bin" / dll.name)
            exports = subprocess.check_output(["llvm-readobj", "--coff-exports", str(dll)], text=True)
            definition = libdir / (library + ".def")
            definition.write_text(ffmpeg_import_definition(dll.name, exports), encoding="utf-8")
            run("llvm-dlltool", "-m", "i386:x86-64", "-d", definition, "-l", libdir / (library + ".lib"))
            continue
        pattern = "lib" + library + ("*.dylib" if target == "mac" else ".so*")
        files = list(runtime.rglob(pattern))
        if not files:
            raise RuntimeError(f"Missing FFmpeg {library} for {target}")
        for file in files:
            destination = libdir / file.name
            if destination.is_symlink():
                destination.unlink()
            shutil.copy2(file, destination, follow_symlinks=False)
        if target in ("linux", "android"):
            binary = next(file for file in files if not file.is_symlink())
            dynamic = subprocess.check_output(["readelf", "-d", str(binary)], text=True)
            stubs = sorted(
                {
                    name.removesuffix("_arm64-v8a")
                    for name in re.findall(r"\[lib(Qt6FFmpegStub-[\w-]+)\.so[.\d]*\]", dynamic)
                }
            )
            pc = libdir / "pkgconfig" / ("lib" + library + ".pc")
            pc.parent.mkdir(exist_ok=True)
            pc.write_text(
                f"Name: lib{library}\nDescription: Qt FFmpeg runtime\nVersion: {DEPS['ffmpeg']['version']}\n"
                f"Libs: -l{library}\nLibs.private: " + " ".join("-l" + stub for stub in stubs) + "\n",
                encoding="utf-8",
            )


def common_options(prefix: Path, host: Path | None) -> list[str]:
    options = [
        f"-DCMAKE_INSTALL_PREFIX={prefix}",
        "-DCMAKE_BUILD_TYPE=Release",
        "-DQT_BUILD_TESTS=OFF",
        "-DQT_BUILD_EXAMPLES=OFF",
        "-DQT_BUILD_DOCS=OFF",
        "-DBUILD_SHARED_LIBS=ON",
        "-DQT_USE_CCACHE=ON",
        "-DFEATURE_force_debug_info=OFF",
        "-DFEATURE_separate_debug_info=OFF",
        "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
        "-DQT_INSTALL_CONFIG_INFO_FILES=OFF",
    ]
    options += [f"-DCMAKE_{language}_COMPILER_LAUNCHER=ccache" for language in ("C", "CXX", "OBJC", "OBJCXX")]
    if host:
        options += [f"-DQT_HOST_PATH={host}", "-DQT_FORCE_FIND_TOOLS=ON", f"-DCMAKE_FIND_ROOT_PATH={prefix}"]
    return options


def windows_sdk_overlay(sdk: Path, path: Path) -> Path:
    roots = []
    for directory in sorted(p for p in sdk.rglob("*") if p.is_dir()):
        files = {p.name.lower(): p for p in sorted(directory.iterdir()) if p.is_file()}
        if files:
            roots.append(
                {
                    "type": "directory",
                    "name": str(directory),
                    "contents": [{"type": "file", "name": p.name, "external-contents": str(p)} for p in files.values()],
                }
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 0, "case-sensitive": False, "roots": roots}), encoding="utf-8")
    return path


def resolve_webrtc_builtins(target: str, work: Path) -> Path:
    meta = DEPS["webrtc_builtins"][target]
    sdk_sha = meta["sdk_sha256"]
    expected_sha = meta["builtins_sha256"]
    relpath = meta["sdk_relpath"]

    candidates = []
    override = os.environ.get("DRISCORD_WEBRTC_SDK_ROOT", "").strip()
    if override:
        candidates.append(Path(override) / relpath)
    sdk_cache = os.environ.get("DRISCORD_WEBRTC_SDK_CACHE", "").strip()
    if sdk_cache:
        candidates.append(Path(sdk_cache) / "cmake-v1" / f"{target}-{sdk_sha}" / relpath)
    candidates.append(Path("/ci/webrtc/sdk/cmake-v1") / f"{target}-{sdk_sha}" / relpath)
    for candidate in candidates:
        if candidate.is_file() and sha256(candidate) == expected_sha:
            return candidate

    extracted = work / "webrtc-builtins" / target / Path(relpath).name
    if extracted.is_file() and sha256(extracted) == expected_sha:
        return extracted

    extracted.parent.mkdir(parents=True, exist_ok=True)
    tar_member = f"google-webrtc-sdk/{relpath}"
    registry = os.environ.get("CI_SUPPLY_URL", "").strip().rstrip("/").removesuffix("/blobs")
    urls = []
    if registry:
        urls.append((f"{registry}/blobs/sha256:{sdk_sha}", {}))
    release_base = (
        os.environ.get("DRISCORD_WEBRTC_RELEASE_BASE_URL", "").strip()
        or os.environ.get("GITHUB_SERVER_URL", "").strip()
        or "https://github.com"
    ).rstrip("/")
    token = os.environ.get("DRISCORD_WEBRTC_RELEASE_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    if release_base and DEPS["webrtc_builtins"].get("release"):
        repo = DEPS["webrtc_builtins"]["repository"]
        rel = DEPS["webrtc_builtins"]["release"]
        headers = {"Authorization": f"token {token}"} if token else {}
        urls.append((f"{release_base}/{repo}/releases/download/{rel}/webrtc-sdk-{target}.tar.gz", headers))

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last_err = None
    with tempfile.TemporaryDirectory(prefix=".builtins-", dir=extracted.parent) as tmp_dir:
        archive = Path(tmp_dir) / f"webrtc-sdk-{target}.tar.gz"
        for url, headers in urls:
            try:
                print(f"Fetching WebRTC builtins for {target} from {url}", file=sys.stderr, flush=True)
                req = urllib.request.Request(url, headers=headers)
                with opener.open(req, timeout=600) as resp, archive.open("wb") as stream:
                    shutil.copyfileobj(resp, stream)
                if sha256(archive) != sdk_sha:
                    raise RuntimeError(f"WebRTC SDK tarball checksum mismatch from {url}")
                with tarfile.open(archive) as packed:
                    member = packed.getmember(tar_member)
                    src = packed.extractfile(member)
                    if src is None:
                        raise RuntimeError(f"Missing {tar_member} in WebRTC SDK archive")
                    part = extracted.with_suffix(extracted.suffix + ".part")
                    with part.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if sha256(part) != expected_sha:
                        part.unlink(missing_ok=True)
                        raise RuntimeError(f"Builtins checksum mismatch for {relpath}")
                    part.replace(extracted)
                return extracted
            except (OSError, RuntimeError, KeyError) as exc:
                last_err = exc
                archive.unlink(missing_ok=True)
    raise RuntimeError(f"Unable to resolve pinned WebRTC builtins for {target}: {last_err}")


def fetch_host_kit_from_supply(revision: str, kit_cache: Path) -> Path:
    registry = os.environ.get("CI_SUPPLY_URL", "").strip().rstrip("/").removesuffix("/blobs")
    if not registry:
        raise RuntimeError("CI_SUPPLY_URL is required to fetch Linux host kit by revision")
    meta_tag = f"qt-kit-rev-linux-{revision}"
    with oci_open(f"{registry}/manifests/{meta_tag}") as resp:
        manifest = json.load(resp)
    if manifest.get("artifactType") != META_ARTIFACT or len(manifest.get("layers", [])) != 1:
        raise RuntimeError(f"Unexpected OCI metadata manifest for {meta_tag}")
    layer = manifest["layers"][0]
    with oci_open(f"{registry}/blobs/{layer['digest']}") as resp:
        raw = resp.read()
    if len(raw) != layer.get("size") or "sha256:" + hashlib.sha256(raw).hexdigest() != layer["digest"]:
        raise RuntimeError(f"Corrupt OCI metadata blob for {meta_tag}")
    meta = json.loads(raw.decode("utf-8"))
    if meta.get("target") != "linux" or meta.get("revision") != revision:
        raise RuntimeError(f"Host kit metadata mismatch for {meta_tag}")
    tarball_sha = meta["entry"]["sha256"]
    kit_cache.mkdir(parents=True, exist_ok=True)
    kit_dir = kit_cache / f"linux-rev-{tarball_sha}"
    with (kit_cache / f".{kit_dir.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifest_file = kit_dir / "driscord-qt.json"
        if manifest_file.is_file():
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            if data.get("revision") == revision and data.get("target") == "linux":
                return kit_dir
            shutil.rmtree(kit_dir)
        with tempfile.TemporaryDirectory(prefix=".host-kit-", dir=kit_cache) as tmp_dir:
            tmp = Path(tmp_dir)
            archive = tmp / "qt-kit-linux.tar.gz"
            print(f"Fetching Linux host Qt kit {tarball_sha[:12]} (rev {revision[:12]})", file=sys.stderr, flush=True)
            with oci_open(f"{registry}/blobs/sha256:{tarball_sha}") as resp, archive.open("wb") as stream:
                shutil.copyfileobj(resp, stream)
            if sha256(archive) != tarball_sha:
                raise RuntimeError(f"Corrupt Linux host Qt kit blob {tarball_sha}")
            with tarfile.open(archive) as packed:
                packed.extractall(tmp, filter="data")
            extracted = tmp / "qt-kit"
            if not extracted.is_dir():
                raise RuntimeError("Linux host Qt kit tarball missing top-level qt-kit/")
            extracted.rename(kit_dir)
    return kit_dir


def platform_options(target: str, work: Path) -> list[str]:
    if target == "linux":
        work.mkdir(parents=True, exist_ok=True)
        compatibility = work / "glibc.o"
        run(
            "ccache",
            "gcc",
            "-O2",
            "-fPIC",
            "-fvisibility=hidden",
            "-c",
            ROOT / "toolchain/glibc_compat.c",
            "-o",
            compatibility,
        )
        link_flags = f'-Wl,--wrap=hypot,--wrap=hypotf "{compatibility}" -lm'
        return [
            "-DCMAKE_C_COMPILER=gcc",
            "-DCMAKE_CXX_COMPILER=g++",
            "-DOpenGL_GL_PREFERENCE=LEGACY",
            "-DFEATURE_xcb=ON",
            "-DFEATURE_opengl=ON",
            "-DFEATURE_icu=ON",
            "-DFEATURE_accessibility=ON",
            "-DFEATURE_libudev=OFF",
            "-DFEATURE_system_xcb_xinput=OFF",
            *[f"-DCMAKE_{kind}_LINKER_FLAGS={link_flags}" for kind in ("EXE", "SHARED", "MODULE")],
        ]
    if target == "windows":
        (sdk_header,) = Path(os.environ["DRISCORD_MSVC_SYSROOT"]).glob("Windows Kits/10/Include/*/um/windows.h")
        sdk = sdk_header.parent.parent
        builtins_file = resolve_webrtc_builtins("windows", work)
        runtime = builtins_file.parent
        overlay = windows_sdk_overlay(sdk.parent.parent, work / "winsdk-vfs.json")
        link_flags = (
            f'/winsysroot:{os.environ["DRISCORD_MSVC_SYSROOT"]} '
            f'/LIBPATH:"{runtime}" /vfsoverlay:"{overlay}"'
        )
        return [
            f"-DCMAKE_TOOLCHAIN_FILE={ROOT}/toolchain/qt-windows-clang-cl.cmake",
            f'-DCMAKE_RC_FLAGS=-DWIN32 -I "{sdk}/um" -I "{sdk}/shared"',
            f"-DCMAKE_CLANG_VFS_OVERLAY={overlay}",
            "-DFEATURE_cxx20=ON",
            "-DFEATURE_cpp_winrt=ON",
            *[f"-DCMAKE_{kind}_LINKER_FLAGS={link_flags}" for kind in ("EXE", "SHARED", "MODULE")],
        ]
    if target == "mac":
        sdk = Path(os.environ["DRISCORD_MACOS_SDK"])
        version = json.loads((sdk / "SDKSettings.json").read_text(encoding="utf-8"))["Version"]
        runtime = resolve_webrtc_builtins("mac", work)
        return [
            f"-DCMAKE_TOOLCHAIN_FILE={ROOT}/toolchain/macos-clang.cmake",
            f"-DQT_INTERNAL_APPLE_SDK_VERSION={version}",
            f"-DQT_MAC_SDK_VERSION={version}",
            f"-DQT_APPLE_SDK_PATH={sdk}",
            "-DQT_NO_XCODE_MIN_VERSION_CHECK=ON",
            "-DQT_NO_TARGET_QMLTESTRUNNER=ON",
            *[f'-DCMAKE_{language}_STANDARD_LIBRARIES="{runtime}"' for language in ("C", "CXX", "OBJC", "OBJCXX")],
        ]
    ndk = Path(os.environ["ANDROID_NDK_ROOT"])
    openssl = Path(os.environ["DRISCORD_ANDROID_OPENSSL_ROOT"])
    return [
        f"-DCMAKE_TOOLCHAIN_FILE={ndk}/build/cmake/android.toolchain.cmake",
        f"-DANDROID_NDK_ROOT={ndk}",
        f"-DANDROID_SDK_ROOT={os.environ['ANDROID_SDK_ROOT']}",
        "-DANDROID_ABI=arm64-v8a",
        "-DANDROID_PLATFORM=android-28",
        "-DANDROID_STL=c++_shared",
        "-DANDROID_SUPPORT_FLEXIBLE_PAGE_SIZES=ON",
        "-DINPUT_openssl=runtime",
        "-DFEATURE_openssl=ON",
        f"-DOPENSSL_ROOT_DIR={openssl}",
        f"-DOPENSSL_INCLUDE_DIR={openssl}/include",
        f"-DOPENSSL_SSL_LIBRARY={openssl}/libssl_3.so",
        f"-DOPENSSL_CRYPTO_LIBRARY={openssl}/libcrypto_3.so",
    ]


def verify_commands(build_dir: Path) -> None:
    commands = subprocess.check_output(["ninja", "-C", str(build_dir), "-t", "commands"], text=True).splitlines()
    compiled = [line for line in commands if re.search(r" (?:-c|/c) .+\.(?:c|cc|cpp|m|mm)(?: |$)", line)]
    if not compiled or any("ccache" not in line for line in compiled):
        raise RuntimeError(f"Qt compilation bypasses ccache: {build_dir}")
    if any(re.search(r" (?:-g(?:gdb)?[0-9]?|/Zi|/Z7)(?: |$)", line) for line in compiled):
        raise RuntimeError(f"Qt Release compilation contains debug information: {build_dir}")


def seal_macos(prefix: Path, cache: Path) -> None:
    pin = DEPS["rcodesign"]
    archive = download([pin["url"]], cache / "downloads/rcodesign.tar.gz", pin["sha256"])
    tools = cache / "rcodesign"
    if not tools.is_dir():
        with tarfile.open(archive) as packed:
            packed.extractall(tools, filter="data")
    (signer,) = tools.rglob("rcodesign")
    frameworks = sorted((prefix / "lib").glob("Qt*.framework"))
    for directory in (prefix / "lib", prefix / "plugins", prefix / "qml", prefix / "bin", prefix / "libexec"):
        if not directory.exists():
            continue
        for file in directory.rglob("*"):
            if not file.is_file() or file.is_symlink():
                continue
            with file.open("rb") as stream:
                header = stream.read(16)
            if header[:4] == b"\xcf\xfa\xed\xfe" and int.from_bytes(header[12:16], "little") in (2, 6, 8):
                run("llvm-strip", "-S", "-x", file)
                if not any(framework in file.parents for framework in frameworks):
                    run(signer, "sign", file)
    for framework in frameworks:
        run(signer, "sign", framework)


def install_icu(prefix: Path, build_dir: Path) -> None:
    config = (build_dir / "CMakeCache.txt").read_text(encoding="utf-8")
    library = re.search(r"^ICU_UC_LIBRARY_RELEASE:FILEPATH=(.+)$", config, re.M)
    if not library:
        raise RuntimeError("Linux Qt kit requires the ICU runtime libraries")
    for component in ("icudata", "icui18n", "icuuc"):
        for file in Path(library[1]).parent.glob(f"lib{component}.so*"):
            destination = prefix / "lib" / file.name
            temporary = destination.with_name(destination.name + ".tmp")
            temporary.unlink(missing_ok=True)
            shutil.copy2(file, temporary, follow_symlinks=False)
            if not temporary.is_symlink():
                run("patchelf", "--set-rpath", "$ORIGIN", temporary)
            temporary.replace(destination)


def clear_stale_cmake_build(
    build_dir: Path,
    expected_source: Path | None = None,
    expected_prefix: Path | None = None,
    expected_host: Path | None = None,
) -> bool:
    cache_file = build_dir / "CMakeCache.txt"
    if cache_file.is_file():
        cache_text = cache_file.read_text(errors="replace")
        if expected_source is not None:
            src_match = re.search(r"^CMAKE_HOME_DIRECTORY:INTERNAL=(.+)$", cache_text, re.M)
            if src_match and Path(src_match.group(1).strip()).resolve() != expected_source.resolve():
                shutil.rmtree(build_dir)
                return True
        if expected_prefix is not None:
            pfx_match = re.search(r"^CMAKE_INSTALL_PREFIX:[^=]+=(.+)$", cache_text, re.M)
            if pfx_match and Path(pfx_match.group(1).strip()).resolve() != expected_prefix.resolve():
                shutil.rmtree(build_dir)
                return True
        if expected_host is not None:
            host_match = re.search(r"^QT_HOST_PATH:[^=]+=(.+)$", cache_text, re.M)
            if host_match and Path(host_match.group(1).strip()).resolve() != expected_host.resolve():
                shutil.rmtree(build_dir)
                return True
        for match in re.finditer(r"^CMAKE_TOOLCHAIN_FILE:[^=]+=(.+)$", cache_text, re.M):
            if not Path(match.group(1).strip()).is_file():
                shutil.rmtree(build_dir)
                return True
    for cmake_system in (build_dir / "CMakeFiles").glob("*/CMakeSystem.cmake"):
        for match in re.finditer(r'include\("([^"]+)"\)', cmake_system.read_text(errors="replace")):
            if not Path(match.group(1).strip()).is_file():
                shutil.rmtree(build_dir)
                return True
    return False


def resolve_revision(explicit: str) -> str:
    if explicit:
        return explicit.strip()
    return subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()


def build(
    target: str,
    prefix: Path,
    work: Path,
    deps_cache: Path,
    host: Path | None = None,
    revision: str = "",
    *,
    keep_build_dirs: bool = False,
) -> dict:
    if not shutil.which("ccache"):
        raise RuntimeError("Building Qt requires ccache")
    try:
        os.environ["CCACHE_BASEDIR"] = os.path.commonpath([str(ROOT.resolve()), str(work.resolve())])
    except ValueError:
        os.environ["CCACHE_BASEDIR"] = str(ROOT.resolve())
    os.environ["CCACHE_NOHASHDIR"] = "1"
    work.mkdir(parents=True, exist_ok=True)
    if prefix.exists():
        shutil.rmtree(prefix)
    prefix.mkdir(parents=True, exist_ok=True)

    options = common_options(prefix, host) + platform_options(target, work)
    for module in MODULES:
        if module == "qtwayland" and target != "linux":
            continue
        src = ROOT / module
        if not (src / "CMakeLists.txt").is_file():
            raise RuntimeError(f"Missing Qt module source tree: {src}")
        module_options = []
        if module == "qtbase":
            module_options += [
                f"-DINPUT_{library}=qt"
                for library in ("libjpeg", "libpng", "pcre", "harfbuzz", "doubleconversion")
            ]
        else:
            module_options += [f"-DCMAKE_PREFIX_PATH={prefix}"]
        if module == "qtmultimedia":
            ffmpeg = work / "ffmpeg"
            runtime_pin = DEPS["ffmpeg"]["targets"][target]
            archive = download(
                [runtime_pin["url"]],
                deps_cache / "downloads" / ("ffmpeg-" + target + ".7z"),
                runtime_pin["sha256"],
            )
            runtime = work / "ffmpeg-runtime"
            runtime.mkdir(exist_ok=True)
            run("cmake", "-E", "tar", "xf", archive, cwd=runtime)
            ffmpeg_name = "ffmpeg-" + DEPS["ffmpeg"]["version"]
            headers = extract_tarball_source(
                deps_cache,
                ffmpeg_name,
                DEPS["ffmpeg"]["sha256"],
                [f"https://ffmpeg.org/releases/{ffmpeg_name}.tar.xz"],
            )
            prepare_ffmpeg(target, runtime, headers, ffmpeg)
            module_options += [f"-DFFMPEG_DIR={ffmpeg}", "-DQT_DEPLOY_FFMPEG=ON", "-DFEATURE_ffmpeg=ON"]
            if target == "linux":
                module_options += ["-DFEATURE_vaapi=ON"]
        build_dir = work / module
        clear_stale_cmake_build(build_dir, expected_source=src, expected_prefix=prefix, expected_host=host)
        run("cmake", "-S", src, "-B", build_dir, "-G", "Ninja", *options, *module_options)
        verify_commands(build_dir)
        run("cmake", "--build", build_dir, "--parallel", os.environ.get("CMAKE_BUILD_PARALLEL_LEVEL", "8"))
        run("cmake", "--install", build_dir)
        if target == "linux" and module == "qtbase":
            install_icu(prefix, build_dir)
        if not keep_build_dirs:
            shutil.rmtree(build_dir, ignore_errors=True)
            if module == "qtmultimedia":
                shutil.rmtree(work / "ffmpeg", ignore_errors=True)
                shutil.rmtree(work / "ffmpeg-runtime", ignore_errors=True)
    if target == "mac":
        seal_macos(prefix, deps_cache)

    manifest = {
        "repository": "Drist-Inc/qt",
        "version": VERSION,
        "target": target,
        "revision": resolve_revision(revision),
        "build_type": "Release",
    }
    (prefix / "driscord-qt.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def pack_tarball(kit_dir: Path, tarball: Path) -> None:
    tarball.parent.mkdir(parents=True, exist_ok=True)
    part = tarball.with_suffix(tarball.suffix + ".part")
    with tarfile.open(part, "w:gz", compresslevel=1) as packed:
        packed.add(kit_dir, arcname="qt-kit")
    part.replace(tarball)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--tarball", type=Path, default=None)
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--deps-cache", type=Path, default=None)
    parser.add_argument("--kit-cache", type=Path, default=None)
    parser.add_argument("--host-kit", type=Path, default=None)
    parser.add_argument("--host-kit-rev", default="")
    parser.add_argument("--revision", default="")
    parser.add_argument(
        "--keep-build-dirs",
        action="store_true",
        help="Retain per-module build directories instead of deleting each module after cmake --install",
    )
    args = parser.parse_args()

    default_cache_root = Path(os.environ.get("DRISCORD_QT_KIT_CACHE", ROOT / ".cache/qt-kit")).resolve()
    deps_cache = (args.deps_cache or (default_cache_root / "source" / VERSION)).resolve()
    kit_cache = (args.kit_cache or default_cache_root).resolve()
    ephemeral_work = args.work_dir is None
    work_dir = (
        args.work_dir.resolve()
        if args.work_dir is not None
        else Path(tempfile.mkdtemp(prefix=f"qt-build-{args.target}-")).resolve()
    )
    output_dir = args.output_dir.resolve()

    host_kit = None
    if args.target != "linux":
        if args.host_kit:
            host_kit = args.host_kit.resolve()
        elif args.host_kit_rev:
            host_kit = fetch_host_kit_from_supply(args.host_kit_rev.strip(), kit_cache)
        else:
            raise SystemExit("Cross-target Qt builds require --host-kit or --host-kit-rev")

    try:
        manifest = build(
            args.target,
            output_dir,
            work_dir,
            deps_cache,
            host=host_kit,
            revision=args.revision,
            keep_build_dirs=args.keep_build_dirs,
        )
        if args.tarball:
            pack_tarball(output_dir, args.tarball.resolve())
    finally:
        if ephemeral_work and not args.keep_build_dirs:
            shutil.rmtree(work_dir, ignore_errors=True)
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()

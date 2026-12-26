# Drist-Inc/qt

Qt 6.11.3 super-repository (forked from `qt/qt5`) and 4-platform binary kit producer for `Drist-Inc/driscord-client` (`linux`, `windows`, `mac`, `android`).

## Included Modules (Git Submodules)

Patched Driscord forks (relative URLs in `.gitmodules`):

- `qtbase/` (`../qtbase.git`)
- `qtdeclarative/` (`../qtdeclarative.git`)

Unmodified upstream Qt 6.11.3 modules (`https://github.com/qt/<module>.git`):

- `qtshadertools/`
- `qtsvg/`
- `qtwebsockets/`
- `qtmultimedia/` (with FFmpeg 7.1.5 backend)
- `qtwayland/` (Linux only)

Initialize only the 7 required modules:

```sh
git submodule update --init qtbase qtshadertools qtsvg qtdeclarative qtwebsockets qtmultimedia qtwayland
```

## Build and Release Layout

- `qt-deps.json`: Pinned external build dependencies (FFmpeg 7.1.5 headers and runtimes, `rcodesign`, and matching WebRTC compiler builtins).
- `toolchain/`: Self-contained CMake cross-compilation toolchains and Linux GLIBC 2.2.5 `hypot`/`hypotf` compatibility shim.
- `scripts/build_qt_kit.py`: Builds all 7 modules directly from the checked-out submodule tree and packs `qt-kit/`.
- `scripts/publish_qt_kit.py`: Verifies the built Release kit tarball and publishes it to an OCI registry when `--registry` or `DRISCORD_QT_KIT_REGISTRY` is configured.
- `scripts/tests/test_qt_kit.py`: Unit tests for submodule wiring, dependency pins, kit verification, and build helpers.

## Building Locally

Build the Linux host kit first:

```sh
python3 scripts/build_qt_kit.py \
  --target linux \
  --output-dir build/qt-kit-linux \
  --tarball build/qt-kit-linux.tar.gz
```

Cross-target builds (`windows`, `mac`, `android`) require `--host-kit build/qt-kit-linux` plus the corresponding platform sysroot/SDK environment variables (`DRISCORD_MSVC_SYSROOT`, `DRISCORD_MACOS_SDK`, or `ANDROID_NDK_ROOT` / `ANDROID_SDK_ROOT` / `DRISCORD_ANDROID_OPENSSL_ROOT`).

Run unit tests:

```sh
python3 -m unittest discover -s scripts/tests
```

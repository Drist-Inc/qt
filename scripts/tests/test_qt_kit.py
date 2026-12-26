"""Unit tests for Drist-Inc/qt full-source tree, deps pins, and kit verifier."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import build_qt_kit as qt_build
import publish_qt_kit as qt_publish


def _make_fake_kit(
    kit: Path,
    target: str = "linux",
    revision: str = "a" * 40,
    *,
    build_type: str = "Release",
    qconfig_extra: str = "",
) -> None:
    kit.mkdir(parents=True, exist_ok=True)
    (kit / "driscord-qt.json").write_text(
        json.dumps(
            {
                "repository": "Drist-Inc/qt",
                "version": qt_build.VERSION,
                "target": target,
                "revision": revision,
                "build_type": build_type,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    for module in qt_publish.REQUIRED_MODULES:
        cfg = kit / f"lib/cmake/Qt6{module}/Qt6{module}Config.cmake"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.touch()
    (kit / "lib/cmake/Qt6Core/Qt6CoreTargets-release.cmake").touch()
    sentinel = kit / qt_publish.TARGET_SENTINEL[target]
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_bytes(b"binary")
    (kit / "mkspecs").mkdir(parents=True, exist_ok=True)
    (kit / "mkspecs/qconfig.pri").write_text(
        "QT.global.disabled_features = separate_debug_info debug_and_release\n"
        "CONFIG += release shared\n" + qconfig_extra,
        encoding="utf-8",
    )


class QtForkTests(unittest.TestCase):
    def test_all_qt_source_modules_are_checked_in(self):
        gitmodules = (ROOT / ".gitmodules").read_text(encoding="utf-8")
        for module in qt_build.MODULES:
            self.assertIn(f'[submodule "{module}"]', gitmodules, f"Missing submodule {module} in .gitmodules")
            mod_dir = ROOT / module
            if mod_dir.is_dir() and any(mod_dir.iterdir()):
                self.assertTrue((mod_dir / "CMakeLists.txt").is_file(), f"Missing {module}/CMakeLists.txt")

    def test_qt_deps_schema_and_hashes(self):
        deps = json.loads((ROOT / "qt-deps.json").read_text(encoding="utf-8"))
        self.assertRegex(deps["version"], r"^[0-9]+\.[0-9]+\.[0-9]+$")
        self.assertEqual(
            deps["modules"],
            ["qtbase", "qtshadertools", "qtsvg", "qtdeclarative", "qtwebsockets", "qtmultimedia", "qtwayland"],
        )
        self.assertRegex(deps["ffmpeg"]["sha256"], r"^[0-9a-f]{64}$")
        for target in qt_build.TARGETS:
            self.assertRegex(deps["ffmpeg"]["targets"][target]["sha256"], r"^[0-9a-f]{64}$", target)
            self.assertTrue(deps["ffmpeg"]["targets"][target]["url"].startswith("https://"))
        self.assertRegex(deps["rcodesign"]["sha256"], r"^[0-9a-f]{64}$")
        for target in ("windows", "mac"):
            entry = deps["webrtc_builtins"][target]
            self.assertRegex(entry["sdk_sha256"], r"^[0-9a-f]{64}$", target)
            self.assertRegex(entry["builtins_sha256"], r"^[0-9a-f]{64}$", target)
            self.assertTrue(entry["sdk_relpath"])

    def test_inspect_kit_and_tarball_validation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            for target in qt_build.TARGETS:
                kit = root / f"kit-{target}"
                _make_fake_kit(kit, target=target)
                meta = qt_publish.inspect_kit(kit, target)
                self.assertEqual(meta["version"], qt_build.VERSION)
                self.assertEqual(meta["revision"], "a" * 40)

                tarball = root / f"qt-kit-{target}.tar.gz"
                qt_build.pack_tarball(kit, tarball)
                tar_meta = qt_publish.inspect_tarball(tarball, target)
                self.assertEqual(tar_meta, meta)

            bad_debug = root / "bad-debug"
            _make_fake_kit(bad_debug, qconfig_extra="QT_CONFIG += separate_debug_info\n")
            with self.assertRaises(RuntimeError):
                qt_publish.inspect_kit(bad_debug, "linux")

            bad_sentinel = root / "bad-sentinel"
            _make_fake_kit(bad_sentinel, target="windows")
            (bad_sentinel / "bin/Qt6Core.dll").unlink()
            with self.assertRaises(RuntimeError):
                qt_publish.inspect_kit(bad_sentinel, "windows")

    def test_common_options_and_ffmpeg_def(self):
        options = qt_build.common_options(Path("/kit"), Path("/host"))
        for expected in (
            "-DCMAKE_BUILD_TYPE=Release",
            "-DFEATURE_force_debug_info=OFF",
            "-DFEATURE_separate_debug_info=OFF",
            "-DQT_USE_CCACHE=ON",
            "-DQT_HOST_PATH=/host",
        ):
            self.assertIn(expected, options)
        exports = "Export {\n  Name: av_malloc\n}\nExport {\n  Name: av_tree_node_size\n}\n"
        self.assertEqual(
            qt_build.ffmpeg_import_definition("avutil-59.dll", exports),
            "LIBRARY avutil-59.dll\nEXPORTS\nav_malloc\nav_tree_node_size DATA\n",
        )
        with self.assertRaises(RuntimeError):
            qt_build.ffmpeg_import_definition("avutil-59.dll", "invalid")

    def test_clear_stale_cmake_build_checks_source_prefix_and_host(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            src1, src2 = root / "src1", root / "src2"
            pfx1, pfx2 = root / "pfx1", root / "pfx2"
            host1, host2 = root / "host1", root / "host2"
            for d in (src1, src2, pfx1, pfx2, host1, host2):
                d.mkdir()
            b = root / "build"
            b.mkdir()
            (b / "CMakeCache.txt").write_text(
                f"CMAKE_HOME_DIRECTORY:INTERNAL={src1}\n"
                f"CMAKE_INSTALL_PREFIX:PATH={pfx1}\n"
                f"QT_HOST_PATH:PATH={host1}\n",
                encoding="utf-8",
            )
            self.assertFalse(qt_build.clear_stale_cmake_build(b, expected_source=src1, expected_prefix=pfx1, expected_host=host1))
            self.assertTrue(b.exists())
            self.assertTrue(qt_build.clear_stale_cmake_build(b, expected_source=src2, expected_prefix=pfx1, expected_host=host1))
            self.assertFalse(b.exists())

    def test_build_prunes_module_build_dirs_by_default(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            prefix = root / "install"
            work = root / "work"
            deps_cache = root / "deps"
            seen_dirs = []

            def fake_run(*cmd, cwd=None, env=None):
                if cmd[:2] == ("cmake", "-S"):
                    bdir = Path(cmd[4])
                    bdir.mkdir(parents=True, exist_ok=True)
                    (bdir / "build.ninja").write_text("rule cc\n", encoding="utf-8")
                    seen_dirs.append(bdir)
                return ""

            fake_root = root / "src"
            for mod in ("qtbase", "qtsvg"):
                (fake_root / mod).mkdir(parents=True, exist_ok=True)
                (fake_root / mod / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.21)\n", encoding="utf-8")

            with (
                patch.object(qt_build, "ROOT", fake_root),
                patch.object(qt_build, "MODULES", ["qtbase", "qtsvg"]),
                patch.object(qt_build, "platform_options", return_value=[]),
                patch.object(qt_build, "run", side_effect=fake_run),
                patch.object(qt_build, "verify_commands"),
                patch.object(qt_build, "install_icu"),
                patch.object(qt_build.shutil, "which", return_value="/usr/bin/ccache"),
            ):
                qt_build.build("linux", prefix, work, deps_cache, revision="a" * 40)
            self.assertEqual([d.name for d in seen_dirs], ["qtbase", "qtsvg"])
            for d in seen_dirs:
                self.assertFalse(d.exists(), f"module build dir should be pruned after install: {d}")

    @unittest.skipUnless(
        sys.platform == "linux"
        and os.uname().machine == "x86_64"
        and all(shutil.which(tool) for tool in ("gcc", "g++", "ccache", "ninja", "readelf")),
        "Linux x86_64 Qt build tools are required",
    )
    def test_linux_glibc_hypot_compat(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.25)\nproject(probe LANGUAGES C CXX)\n"
                "add_executable(probe main.c)\n",
                encoding="utf-8",
            )
            (root / "main.c").write_text(
                "#include <math.h>\nint main(int argc, char **argv) {\n"
                "return hypot(argc * 3., argc * 4.) != argc * 5.;\n}\n",
                encoding="utf-8",
            )
            env = dict(os.environ, CCACHE_BASEDIR=str(ROOT), CCACHE_NOHASHDIR="1")
            env.setdefault("CCACHE_DIR", str(ROOT / ".cache/ccache"))
            with patch.dict(os.environ, env):
                options = qt_build.common_options(root / "install", None) + qt_build.platform_options("linux", root / "work")
                subprocess.run(
                    ["cmake", "-S", str(root), "-B", str(root / "build"), "-G", "Ninja", *options],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                subprocess.run(["cmake", "--build", str(root / "build")], check=True, stdout=subprocess.DEVNULL)
            exe = root / "build/probe"
            subprocess.run([str(exe)], check=True)
            symbols = subprocess.check_output(["readelf", "--dyn-syms", "--wide", str(exe)], text=True)
            self.assertIn("hypot@GLIBC_2.2.5", symbols)
            self.assertIn("hypotf@GLIBC_2.2.5", symbols)
            self.assertNotIn("GLIBC_2.35", symbols)


if __name__ == "__main__":
    unittest.main()

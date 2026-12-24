#!/usr/bin/env python3
"""Verify and publish a built Qt binary kit tarball to an OCI registry."""
import argparse
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile
import urllib.parse
import urllib.request

from build_qt_kit import ARTIFACT, MANIFEST, META_ARTIFACT, TARGETS, VERSION, sha256

REQUIRED_MODULES = (
    "Core",
    "Gui",
    "Network",
    "Qml",
    "Quick",
    "QuickControls2",
    "QuickDialogs2",
    "Svg",
    "Multimedia",
    "MultimediaPrivate",
    "WebSockets",
    "Test",
    "QuickTest",
)
TARGET_SENTINEL = {
    "linux": "lib/libQt6Core.so.6",
    "windows": "bin/Qt6Core.dll",
    "mac": "lib/QtCore.framework/QtCore",
    "android": "lib/libQt6Core_arm64-v8a.so",
}


def request(url: str, *, data=None, method=None, content_type=None):
    headers = {"Accept": MANIFEST}
    if content_type:
        headers["Content-Type"] = content_type
    if hasattr(data, "fileno"):
        headers["Content-Length"] = str(os.fstat(data.fileno()).st_size)
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        urllib.request.Request(url, data=data, method=method, headers=headers),
        timeout=600,
    )


def inspect_kit(kit: Path, target: str) -> dict:
    if target not in TARGETS:
        raise RuntimeError(f"Unsupported Qt target: {target}")
    manifest_path = kit / "driscord-qt.json"
    if not manifest_path.is_file():
        raise RuntimeError(f"Qt kit manifest missing: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("repository") != "Drist-Inc/qt":
        raise RuntimeError(f"Unexpected Qt kit repository: {manifest.get('repository')!r}")
    if manifest.get("target") != target:
        raise RuntimeError(f"Qt kit target mismatch: {manifest.get('target')!r} != {target!r}")
    if manifest.get("version") != VERSION:
        raise RuntimeError(f"Qt kit version mismatch: {manifest.get('version')!r} != {VERSION!r}")
    if manifest.get("build_type") != "Release":
        raise RuntimeError(f"Qt kit build_type is not Release: {manifest.get('build_type')!r}")
    revision = str(manifest.get("revision", ""))
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError(f"Invalid Qt kit revision: {revision!r}")

    for module in REQUIRED_MODULES:
        if not (kit / f"lib/cmake/Qt6{module}/Qt6{module}Config.cmake").is_file():
            raise RuntimeError(f"Incomplete Qt kit: missing module {module} in {kit}")

    sentinel = kit / TARGET_SENTINEL[target]
    if not sentinel.exists():
        raise RuntimeError(f"Qt kit missing platform runtime {TARGET_SENTINEL[target]} in {kit}")

    config_path = kit / "mkspecs/qconfig.pri"
    if not config_path.is_file():
        raise RuntimeError(f"Qt kit missing mkspecs/qconfig.pri: {kit}")
    config = config_path.read_text(encoding="utf-8")
    enabled = " ".join(
        re.findall(r"^(?:QT\.global\.enabled_features|QT_CONFIG|CONFIG)\s*\+?=\s*(.*)$", config, re.M)
    ).split()
    if "release" not in enabled or any(
        feature in enabled for feature in ("debug", "force_debug_info", "separate_debug_info", "debug_and_release")
    ):
        raise RuntimeError(f"Qt kit contains a debug configuration: {kit}")
    if not (kit / "lib/cmake/Qt6Core/Qt6CoreTargets-release.cmake").is_file():
        raise RuntimeError(f"Qt kit has no Release import: {kit}")

    return {
        "version": VERSION,
        "revision": revision,
    }


def inspect_tarball(tarball: Path, target: str) -> dict:
    with tempfile.TemporaryDirectory(prefix=".verify-qt-") as tmp_dir:
        tmp = Path(tmp_dir)
        with tarfile.open(tarball) as packed:
            packed.extractall(tmp, filter="data")
        kit_dir = tmp / "qt-kit"
        if not kit_dir.is_dir():
            raise RuntimeError(f"Tarball {tarball} does not contain top-level qt-kit/")
        return inspect_kit(kit_dir, target)


def upload_blob(registry: str, path: Path, media_type: str) -> dict:
    digest = "sha256:" + sha256(path)
    with request(f"{registry}/blobs/uploads/", data=b"", method="POST") as response:
        location = urllib.parse.urljoin(registry + "/", response.headers["Location"])
    if urllib.parse.urlsplit(location).netloc != urllib.parse.urlsplit(registry).netloc:
        raise RuntimeError("Registry upload redirected to another host")
    location += ("&" if "?" in location else "?") + urllib.parse.urlencode({"digest": digest})
    with path.open("rb") as stream, request(
        location, data=stream, method="PUT", content_type="application/octet-stream"
    ):
        pass
    return {"mediaType": media_type, "digest": digest, "size": path.stat().st_size}


def publish_artifact(
    registry: str, tag: str, payload: Path, *, artifact_type: str, layer_media_type: str
) -> None:
    config = payload.with_name(payload.name + ".config.json")
    config.write_text("{}", encoding="utf-8")
    try:
        manifest = {
            "schemaVersion": 2,
            "mediaType": MANIFEST,
            "artifactType": artifact_type,
            "config": upload_blob(registry, config, "application/vnd.oci.empty.v1+json"),
            "layers": [upload_blob(registry, payload, layer_media_type)],
        }
        with request(
            f"{registry}/manifests/{tag}",
            data=json.dumps(manifest).encode("utf-8"),
            method="PUT",
            content_type=MANIFEST,
        ):
            pass
    finally:
        config.unlink(missing_ok=True)


def publish(registry: str, tag: str, archive: Path) -> None:
    publish_artifact(
        registry,
        tag,
        archive,
        artifact_type=ARTIFACT,
        layer_media_type="application/vnd.oci.image.layer.v1.tar+gzip",
    )


def publish_metadata(registry: str, target: str, revision: str, result: dict) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError(f"Invalid Qt kit revision for metadata tag: {revision!r}")
    meta_tag = f"qt-kit-rev-{target}-{revision}"
    with tempfile.TemporaryDirectory(prefix=".meta-qt-") as tmp_dir:
        meta_path = Path(tmp_dir) / "meta.json"
        meta_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        publish_artifact(
            registry,
            meta_tag,
            meta_path,
            artifact_type=META_ARTIFACT,
            layer_media_type="application/json",
        )
    return meta_tag


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--kit-dir", type=Path, default=None)
    parser.add_argument("--tarball", required=True, type=Path)
    parser.add_argument("--registry", default="")
    parser.add_argument("--meta-out", type=Path, default=None)
    args = parser.parse_args()

    meta = inspect_tarball(args.tarball, args.target)
    if args.kit_dir is not None:
        dir_meta = inspect_kit(args.kit_dir, args.target)
        if dir_meta != meta:
            raise RuntimeError(f"Tarball {args.tarball} contents do not match --kit-dir {args.kit_dir}")

    tarball_digest = sha256(args.tarball)
    tag = f"qt-kit-{args.target}-{tarball_digest}"
    registry = (
        args.registry or os.environ.get("DRISCORD_QT_KIT_REGISTRY", "") or os.environ.get("CI_SUPPLY_URL", "")
    ).rstrip("/").removesuffix("/blobs")
    if not registry:
        raise RuntimeError("Set --registry, DRISCORD_QT_KIT_REGISTRY, or CI_SUPPLY_URL")

    publish(registry, tag, args.tarball)
    result = {
        "target": args.target,
        "version": meta["version"],
        "revision": meta["revision"],
        "tag": tag,
        "size": args.tarball.stat().st_size,
        "entry": {"sha256": tarball_digest},
    }
    meta_tag = publish_metadata(registry, args.target, meta["revision"], result)
    result["meta_tag"] = meta_tag
    rendered = json.dumps(result, indent=2)
    if args.meta_out:
        args.meta_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Validate and package all Chibi Companion extensions into dist/ + extensions.json."""

import argparse
import hashlib
import io
import json
import os
import pathlib
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
APP_ICON = ROOT / "assets" / "app-icon.png"
# Hashes of characters published by the companion repo before they moved here.
LEGACY_HASHES = ROOT / "scripts" / "legacy_hashes.json"
# Older versions of each character that users can go back to.
MAX_OLD_VERSIONS = 5


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(files: dict) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        rel_b, data_b = rel.encode("utf-8"), files[rel]
        h.update(struct.pack("<Q", len(rel_b)))
        h.update(rel_b)
        h.update(struct.pack("<Q", len(data_b)))
        h.update(data_b)
    return h.hexdigest()


def content_hash(files: dict) -> str:
    """Same as `content_hash` in src/chibipack.rs of chibi-companion."""
    files = {k: v for k, v in files.items() if k != "icon.png"}
    files["character.toml"] = files["character.toml"].replace(b"\r", b"")
    return digest(files)


def add_file(zf: zipfile.ZipFile, name: str, data) -> None:
    # A fixed date gives the same file, and the same SHA-256, in every build.
    info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    zf.writestr(info, data)


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True).stdout


def version_key(version: str) -> tuple:
    core = version.strip().lstrip("vV").split("-")[0]
    return tuple(int(p) if p.isdigit() else 0 for p in (core.split(".") + ["0", "0"])[:3])


def add_history(entry: dict, out_dir: pathlib.Path, repo: str, tag: str) -> None:
    """Packs the older versions found in the git history, and lists the hash of all of them
    so the app can tell an untouched character from one the user edited."""
    path = f"characters/{entry['id']}"
    known = {entry["known_hashes"][0], *json.loads(LEGACY_HASHES.read_text()).get(entry["id"], [])}
    older = {}
    for commit in git("log", "--format=%H", "--", path).decode().split():
        if not git("ls-tree", commit, f"{path}/character.toml"):
            continue
        with tempfile.TemporaryDirectory() as tmp:
            with tarfile.open(fileobj=io.BytesIO(git("archive", commit, path))) as tar:
                tar.extractall(tmp, filter="data")
            old, files = pack_character(pathlib.Path(tmp) / path)
        known.add(content_hash(files))
        # The newest commit of a version is the one that counts.
        if version_key(old["version"]) < version_key(entry["version"]):
            older.setdefault(old["version"], (old, files))
    for version in sorted(older, key=version_key, reverse=True)[:MAX_OLD_VERSIONS]:
        name = f"{entry['id']}-{version}.chibipack"
        entry["versions"].append({"version": version, **write_pack(*older[version], name, out_dir, repo, tag)})
    entry["known_hashes"] = sorted(known)


def pack_character(char_dir: pathlib.Path) -> tuple:
    """Returns the `pack_meta.json` and the files of a character."""
    cid = char_dir.name
    manifest_path = char_dir / "character.toml"
    if not manifest_path.is_file():
        raise ValueError(f"{char_dir}: missing character.toml")
    manifest_bytes = manifest_path.read_bytes()
    manifest = tomllib.loads(manifest_bytes.decode("utf-8"))

    files = {"character.toml": manifest_bytes, "icon.png": APP_ICON.read_bytes()}
    sprites_dir = char_dir / "sprites"
    if not (sprites_dir / "idle.png").is_file():
        raise ValueError(f"{char_dir}: missing required sprites/idle.png")
    for p in sorted(sprites_dir.iterdir()):
        if p.is_file() and p.suffix.lower() in (".png", ".webp"):
            files[f"sprites/{p.name}"] = p.read_bytes()

    skins_dir = char_dir / "skins"
    if skins_dir.is_dir():
        for skin in sorted(skins_dir.iterdir()):
            if skin.is_dir():
                for p in sorted(skin.iterdir()):
                    if p.is_file() and p.suffix.lower() in (".png", ".webp"):
                        files[f"skins/{skin.name}/{p.name}"] = p.read_bytes()

    theme_dir = char_dir / "theme"
    if theme_dir.is_dir():
        for p in sorted(theme_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in (".ttf", ".otf"):
                files[f"theme/{p.name}"] = p.read_bytes()

    sprite_count = sum(1 for k in files if k.startswith("sprites/") or k.startswith("skins/"))
    meta = {
        "format_version": 1,
        "id": cid,
        "name": manifest.get("name", cid),
        "author": manifest.get("author", "Vasitos"),
        "version": str(manifest.get("version", "1.0.0")),
        "sprite_count": sprite_count,
        "sha256": digest(files),
    }
    return meta, files


def write_pack(meta: dict, files: dict, name: str, out_dir: pathlib.Path, repo: str, tag: str) -> dict:
    with zipfile.ZipFile(out_dir / name, "w") as zf:
        add_file(zf, "pack_meta.json", json.dumps(meta, indent=2))
        for rel in sorted(files):
            add_file(zf, rel, files[rel])
    data = (out_dir / name).read_bytes()
    return {
        "size_bytes": len(data),
        "sha256": sha256_bytes(data),
        "download_url": f"https://github.com/{repo}/releases/download/{tag}/{name}",
    }


def build_character(char_dir: pathlib.Path, out_dir: pathlib.Path, repo: str, tag: str) -> dict:
    cid = char_dir.name
    meta, files = pack_character(char_dir)
    manifest = tomllib.loads(files["character.toml"].decode("utf-8"))
    skins = [s.get("name", s.get("id", "")) for s in manifest.get("skins", []) if isinstance(s, dict)]
    theme_cfg = manifest.get("theme") if isinstance(manifest.get("theme"), dict) else {}
    license_cfg = manifest.get("license") if isinstance(manifest.get("license"), dict) else {}
    entry = {
        "id": cid,
        "kind": "character",
        "group": str(manifest.get("extension_group", "")),
        "name": meta["name"],
        "author": meta["author"],
        "version": meta["version"],
        "description": manifest.get("description", ""),
        "sprite_count": meta["sprite_count"],
        "skins": skins,
        "theme_name": str(theme_cfg.get("name", "")),
        "license_name": str(license_cfg.get("name", "")),
        "license_summary": str(license_cfg.get("summary", "")),
        **write_pack(meta, files, f"{cid}.chibipack", out_dir, repo, tag),
        "versions": [],
        "known_hashes": [content_hash(files)],
    }
    add_history(entry, out_dir, repo, tag)
    return entry


def build_simple_zip(
    src_dir: pathlib.Path,
    manifest_name: str,
    kind: str,
    ext: str,
    out_dir: pathlib.Path,
    repo: str,
    tag: str,
) -> dict:
    eid = src_dir.name
    mpath = src_dir / manifest_name
    if not mpath.is_file():
        raise ValueError(f"{src_dir}: missing {manifest_name}")
    manifest = tomllib.loads(mpath.read_text(encoding="utf-8"))
    pack_name = f"{eid}.{ext}"
    pack_path = out_dir / pack_name
    with zipfile.ZipFile(pack_path, "w") as zf:
        for p in sorted(src_dir.rglob("*")):
            if p.is_file():
                add_file(zf, p.relative_to(src_dir).as_posix(), p.read_bytes())
    pack_bytes = pack_path.read_bytes()
    raw_tags = manifest.get("tags", [])
    tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    if kind == "game" and not tags:
        tags = ["games"]
    return {
        "id": manifest.get("id", eid),
        "kind": kind,
        "tags": tags,
        "game_id": str(manifest.get("game_id", "")),
        "name": manifest.get("name", eid),
        "author": manifest.get("author", "Vasitos"),
        "version": str(manifest.get("version", "1.0.0")),
        "description": manifest.get("description", ""),
        "sprite_count": 0,
        "skins": [],
        "theme_name": "",
        "license_name": "",
        "license_summary": "",
        "size_bytes": len(pack_bytes),
        "sha256": sha256_bytes(pack_bytes),
        "download_url": f"https://github.com/{repo}/releases/download/{tag}/{pack_name}",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=os.environ.get("REPO", "Vasitos/chibi-extensions"))
    parser.add_argument("--tag", default=os.environ.get("CATALOG_TAG", "catalog"))
    parser.add_argument("--out", default=str(ROOT / "dist"))
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args()

    if git("rev-parse", "--is-shallow-repository").strip() == b"true":
        sys.exit("The older versions come from the git history: clone it whole (fetch-depth: 0)")

    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = []

    for sub, builder in [
        ("characters", lambda d: build_character(d, out_dir, args.repo, args.tag)),
        ("themes", lambda d: build_simple_zip(d, "theme.toml", "theme", "chibitheme", out_dir, args.repo, args.tag)),
        ("sounds", lambda d: build_simple_zip(d, "soundpack.toml", "sound", "chibisound", out_dir, args.repo, args.tag)),
        ("plugins", lambda d: build_simple_zip(d, "extension.toml", "plugin", "chibiext", out_dir, args.repo, args.tag)),
        ("games", lambda d: build_simple_zip(d, "extension.toml", "game", "chibiext", out_dir, args.repo, args.tag)),
    ]:
        base = ROOT / sub
        if not base.is_dir():
            continue
        for item in sorted(base.iterdir()):
            if item.is_dir() and not item.name.startswith((".", "_")):
                entries.append(builder(item))

    catalog = {
        "format_version": 1,
        "repo_name": "Chibi Companion Official Extensions",
        "release_tag": args.tag,
        "extensions": entries,
    }
    (out_dir / "extensions.json").write_text(
        json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"OK: built {len(entries)} extensions into {out_dir}/extensions.json")


if __name__ == "__main__":
    main()

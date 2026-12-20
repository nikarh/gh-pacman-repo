"""Publishing package files to the repo-<arch> releases, and removing packages.

A release holds the package files, the repo database (<name>.db, .files and
their .tar.gz twins) and state.json, which records the published version and
sha256 of every package. Publishing adds the new files to the existing
database with repo-add, so only the new packages are uploaded and downloaded.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from . import srcinfo
from .container import Engine
from .github import GitHub, GitHubError

REPO_TOOLS_IMAGE = "docker.io/library/archlinux:base-devel"


def tag(arch: str) -> str:
    return f"repo-{arch}"


def db_assets(repo: str) -> list[str]:
    return [f"{repo}.db.tar.gz", f"{repo}.db", f"{repo}.files.tar.gz", f"{repo}.files"]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Decision:
    upload: list[Path] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # human-readable lines
    delete: set[str] = field(default_factory=set)  # asset names
    recorded: list[str] = field(default_factory=list)  # pkgnames whose source commits are newly recorded
    replaced: list[str] = field(default_factory=list)  # uploads that replace a file of the same version
    state: dict = field(default_factory=dict)


def decide(files: list[Path], state: dict, assets: set[str],
           prune: Callable[[str], bool], sources: dict[str, dict[str, str]] | None = None,
           replace: bool = False) -> Decision:
    """Which built files to upload and which old assets to delete.
    A version already published is skipped; when it was published with
    different contents, it is skipped with a warning (a rebuild needs a new
    pkgrel), or with replace, uploaded in place of the published file. sources: package file name -> the source commits it was built
    from (VCS packages), recorded with the package when the versions match."""
    packages = dict(state.get("packages", {}))
    d = Decision()
    for path in sorted(files):
        f = srcinfo.parse_pkgfile(path.name)
        if f is None:
            raise ValueError(f"not a package file name: {path.name}")
        digest = sha256(path)
        prev = packages.get(f.pkgname)
        # Older state.json files recorded the name before GitHub's ':' -> '.' rename.
        prev_file = srcinfo.asset_name(prev.get("filename", "")) if prev else ""
        if prev and srcinfo.asset_name(prev["version"]) == f.version and prev_file in assets:
            if prev_file != path.name:
                # The same version in another compression (.pkg.tar.xz before
                # PKGEXT was set): publish the new file in place of the old one.
                d.delete |= {prev_file, f"{prev_file}.sig"} & assets
            elif prev["sha256"] == digest:
                d.skipped.append(f"{f.pkgname} {f.version}: unchanged")
                continue
            elif not replace:
                d.skipped.append(f"WARNING {f.pkgname} {f.version}: published with different contents, "
                                 f"not replaced (bump pkgrel, or publish --replace)")
                continue
            d.replaced.append(path.name)
        d.upload.append(path)
        packages[f.pkgname] = {"version": f.version, "sha256": digest, "filename": path.name}
        if prune(f.pkgname):
            for name in assets:
                base = name.removesuffix(".sig")
                old = srcinfo.parse_pkgfile(base)
                if old and old.pkgname == f.pkgname and base != path.name:
                    d.delete.add(name)
    for name, commits in (sources or {}).items():
        f = srcinfo.parse_pkgfile(name)
        entry = packages.get(f.pkgname) if f else None
        if entry and srcinfo.asset_name(entry["version"]) == f.version and entry.get("commits") != commits:
            packages[f.pkgname] = {**entry, "commits": commits}
            d.recorded.append(f.pkgname)
    d.state = {**state, "packages": dict(sorted(packages.items()))}
    return d


def read_sources(dist: Path) -> dict[str, dict[str, str]]:
    """The <id>.vcs.json files the build wrote: package file -> commits."""
    out = {}
    for path in sorted(dist.glob("*.vcs.json")):
        data = json.loads(path.read_text())
        for name in data["files"]:
            out[name] = data["commits"]
    return out


class Signer:
    def __init__(self, key_b64: str, key_id: str, passphrase: str, home: Path):
        self.key_id = key_id
        self.passphrase = passphrase
        self.env = {**os.environ, "GNUPGHOME": str(home)}
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(["gpg", "--batch", "--import"], input=base64.b64decode(key_b64),
                       env=self.env, check=True, capture_output=True)

    @staticmethod
    def from_env(home: Path) -> Signer | None:
        key, key_id = os.environ.get("GPG_PRIVATE_KEY_B64"), os.environ.get("GPG_KEY_ID")
        if not key or not key_id:
            return None
        return Signer(key, key_id, os.environ.get("GPG_PASSPHRASE", ""), home)

    def sign(self, path: Path) -> Path:
        """A binary detached signature, path.sig."""
        subprocess.run(["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--passphrase-fd", "0",
                        "--local-user", self.key_id, "--detach-sign", str(path)],
                       input=self.passphrase.encode(), env=self.env, check=True, capture_output=True)
        return path.with_name(path.name + ".sig")


def repo_tool(engine: Engine | None, tool: str, directory: Path, args: list[str]) -> None:
    """Run repo-add or repo-remove on files in directory: on the host when
    pacman's tools are installed, otherwise in an Arch container."""
    if shutil.which(tool):
        subprocess.run([tool, *args], cwd=directory, check=True)
        return
    if engine is None:
        raise RuntimeError(f"{tool} is not installed and there is no container engine")
    cmd = engine.run_args("x86_64", REPO_TOOLS_IMAGE, mounts={directory: "/repo"},
                          env={"HOME": "/tmp"}, as_host_user=True, pull=True)
    subprocess.run([*cmd, "sh", "-c", f'cd /repo && exec {tool} "$@"', tool, *args], check=True)


class Release:
    """A repo-<arch> release, with its assets and state.json."""

    def __init__(self, gh: GitHub, arch: str, *, create: bool):
        self.gh = gh
        self.arch = arch
        self.tag = tag(arch)
        rel = (gh.ensure_release(self.tag, f"Pacman repo ({arch})", f"Auto-managed pacman repo assets for {arch}.")
               if create else gh.release(self.tag))
        self.exists = rel is not None
        self.release = rel or {}
        self.assets = {a["name"]: a for a in gh.assets(rel)} if rel else {}

    def state(self, tmp: Path) -> dict:
        if "state.json" not in self.assets:
            return {"packages": {}}
        data = json.loads(self.gh.download(self.assets["state.json"], tmp / "state.json").read_text())
        return data if isinstance(data.get("packages"), dict) else {"packages": {}}

    def download(self, name: str, dest_dir: Path) -> Path | None:
        if name not in self.assets:
            return None
        return self.gh.download(self.assets[name], dest_dir / name)

    def upload(self, path: Path, name: str | None = None) -> None:
        name = name or path.name
        print(f"  upload {name}", flush=True)
        self.gh.upload(self.release, path, name, self.assets)

    def delete(self, name: str) -> None:
        print(f"  delete {name}", flush=True)
        self.gh.delete_asset(self.assets.pop(name))


def _write_db_copies(repo: Path, name: str) -> None:
    # pacman downloads <name>.db; repo-add makes it a symlink, a release needs a file.
    for kind in ("db", "files"):
        link = repo / f"{name}.{kind}"
        link.unlink(missing_ok=True)
        shutil.copyfile(repo / f"{name}.{kind}.tar.gz", link)


# Publishing is done in three steps, so that each can run in a CI job of its own (the reusable workflows do): stage
# reads the release, decides and runs repo-add (a read-only token, no key); the files it lists to sign are signed
# (the key alone); apply uploads and deletes as staged (a token that can write, no key, no container). Locally,
# publish() and remove() run the three in a row.

PLAN = "plan.json"
SAFE_NAME = re.compile(r"[A-Za-z0-9@_+:][A-Za-z0-9@._+:-]*")


@dataclass
class Plan:
    """What apply does to a release, in this order: upload the files (each with its .sig when it is to be signed),
    upload the signatures of the published files that lacked one, delete assets. guard: the id of each asset the
    staged files were made from (None for one that did not exist), checked again before anything is changed."""
    tag: str
    upload: list[str] = field(default_factory=list)
    sign: list[str] = field(default_factory=list)
    delete: list[str] = field(default_factory=list)
    guard: dict[str, int | None] = field(default_factory=dict)

    def write(self, out: Path) -> None:
        out.mkdir(parents=True, exist_ok=True)
        (out / PLAN).write_text(json.dumps(self.__dict__, indent=2) + "\n")

    @staticmethod
    def read(out: Path) -> Plan:
        data = json.loads((out / PLAN).read_text())
        plan = Plan(tag=data["tag"], upload=list(data["upload"]), sign=list(data["sign"]),
                    delete=list(data["delete"]), guard=dict(data["guard"]))
        for name in [*plan.upload, *plan.sign, *plan.delete, *plan.guard]:
            if not isinstance(name, str) or not SAFE_NAME.fullmatch(name):
                raise ValueError(f"{out / PLAN}: not a file name: {name!r}")
        if not re.fullmatch(r"repo-[a-z0-9_]+", plan.tag):
            raise ValueError(f"{out / PLAN}: not a repo release: {plan.tag!r}")
        return plan


class _Stager:
    """Builds a plan, with the files it uploads or signs in out/files/."""

    def __init__(self, rel: Release, out: Path):
        self.rel = rel
        self.files = out / "files"
        self.files.mkdir(parents=True)
        self.plan = Plan(tag=rel.tag)

    def guard(self, *names: str) -> None:
        for name in names:
            self.plan.guard[name] = self.rel.assets[name]["id"] if name in self.rel.assets else None

    def upload(self, path: Path, name: str | None = None, *, signed: bool) -> None:
        name = name or path.name
        if path != self.files / name:
            shutil.copyfile(path, self.files / name)
        self.plan.upload.append(name)
        print(f"  upload {name}", flush=True)
        if signed:
            self.plan.sign.append(name)
        elif f"{name}.sig" in self.rel.assets:
            self.delete(f"{name}.sig")  # a signature of the file it replaces would fail to verify

    def sign_published(self, name: str) -> None:
        self.rel.download(name, self.files)
        self.plan.sign.append(name)
        print(f"  sign {name}", flush=True)

    def delete(self, name: str) -> None:
        if name in self.rel.assets and name not in self.plan.delete:
            self.plan.delete.append(name)
            print(f"  delete {name}", flush=True)

    def upload_db(self, repo: Path, name: str, *, signed: bool) -> None:
        """The database. pacman checks <name>.db.sig, a binary detached signature, when the database is signed."""
        _write_db_copies(repo, name)
        for asset in db_assets(name):
            self.upload(repo / asset, signed=signed)
            self.delete(f"{asset}.asc")  # armored signatures earlier versions uploaded; pacman ignores them

    def upload_state(self, state: dict, tmp: Path) -> None:
        path = tmp / "state.out.json"
        path.write_text(json.dumps(state, indent=2) + "\n")
        self.upload(path, "state.json", signed=False)


def stage(gh: GitHub, engine: Engine | None, repo_name: str, arch: str, dist: Path, prune: Callable[[str], bool],
          out: Path, *, signed: bool, dry_run: bool, reindex: bool, replace: bool = False) -> bool:
    """Decide what publishing dist's package files to the arch's release changes, and prepare it in out/ (a plan and
    its files) for sign() and apply(): only reads from GitHub. signed: the files are to be signed. False when there
    is nothing to publish."""
    files = sorted(p for p in dist.glob("*.pkg.tar.*") if not p.name.endswith(".sig"))
    print(f"==> {tag(arch)}: {len(files)} package files in {dist}", flush=True)
    with tempfile.TemporaryDirectory(prefix="archrepo-publish-") as tmp_str:
        tmp = Path(tmp_str)
        rel = Release(gh, arch, create=False)
        state = rel.state(tmp)
        decision = decide(files, state, set(rel.assets), prune, read_sources(dist), replace)
        state_changed = decision.state.get("packages") != state.get("packages", {})
        for line in decision.skipped:
            print(f"  skip {line}")
        unsigned = [n for n in rel.assets if ".pkg.tar." in n and not n.endswith(".sig")
                    and f"{n}.sig" not in rel.assets and n not in decision.delete]
        # a database published unsigned, or with the armored signatures earlier versions made
        db_unsigned = signed and f"{repo_name}.db.tar.gz" in rel.assets and any(
            f"{a}.sig" not in rel.assets or f"{a}.asc" in rel.assets for a in db_assets(repo_name))

        if (not decision.upload and not reindex and not (signed and unsigned) and not state_changed
                and not db_unsigned):
            print("  nothing to publish")
            return False
        if dry_run:
            for p in decision.upload:
                print(f"  would {'replace' if p.name in decision.replaced else 'upload'} {p.name}")
            for name in decision.recorded:
                print(f"  would record source commits of {name}")
            for n in sorted(decision.delete):
                print(f"  would delete {n}")
            if reindex:
                print("  would rebuild the database from state.json")
            if db_unsigned:
                print("  would sign the database")
            return False

        staged = _Stager(rel, out)
        # What the database and state.json are made from must not change before they replace it.
        staged.guard("state.json", f"{repo_name}.db.tar.gz", f"{repo_name}.files.tar.gz")
        repo = tmp / "repo"
        repo.mkdir()
        new = []
        for path in decision.upload:
            shutil.copy2(path, repo / path.name)
            new.append(repo / path.name)

        if decision.upload or reindex:
            db = f"{repo_name}.db.tar.gz"
            if reindex:
                # The current file of every package, as state.json records it.
                current = {srcinfo.asset_name(e["filename"]) for e in decision.state["packages"].values()}
                current -= {p.name for p in new}
                old = [p for n in sorted(current) if (p := rel.download(n, repo))]
                to_add = old + new
            else:
                rel.download(db, repo)
                rel.download(f"{repo_name}.files.tar.gz", repo)
                to_add = new
            repo_tool(engine, "repo-add", repo, [db, *(p.name for p in to_add)])

            for path in new:
                staged.upload(path, signed=signed)
            staged.upload_db(repo, repo_name, signed=signed)
            staged.upload_state(decision.state, tmp)
            for name in sorted(decision.delete):
                staged.delete(name)
        elif state_changed:  # only newly recorded source commits
            print(f"  record source commits of {', '.join(decision.recorded)}")
            staged.upload_state(decision.state, tmp)

        if db_unsigned and not (decision.upload or reindex):
            print("  sign the database")
            rel.download(f"{repo_name}.db.tar.gz", repo)
            rel.download(f"{repo_name}.files.tar.gz", repo)
            staged.upload_db(repo, repo_name, signed=True)

        if signed:
            for name in unsigned:
                staged.sign_published(name)
        staged.plan.write(out)
    return True


def stage_remove(gh: GitHub, engine: Engine | None, repo_name: str, arch: str, pkgnames: list[str], out: Path, *,
                 signed: bool, dry_run: bool) -> bool:
    """Prepare taking packages out of the arch's release and its database, as stage() does."""
    targets = set(pkgnames)
    rel = Release(gh, arch, create=False)
    if not rel.exists:
        return False
    with tempfile.TemporaryDirectory(prefix="archrepo-remove-") as tmp_str:
        tmp = Path(tmp_str)
        state = rel.state(tmp)
        doomed = sorted(n for n in rel.assets
                        if (f := srcinfo.parse_pkgfile(n.removesuffix(".sig"))) and f.pkgname in targets)
        in_db = sorted(targets & set(state["packages"]))
        if not doomed and not in_db:
            print(f"==> {rel.tag}: none of the packages")
            return False
        print(f"==> {rel.tag}: removing {', '.join(in_db) or '(not in the database)'}")
        if dry_run:
            for n in doomed:
                print(f"  would delete {n}")
            return False
        staged = _Stager(rel, out)
        staged.guard("state.json", f"{repo_name}.db.tar.gz", f"{repo_name}.files.tar.gz")
        if in_db:
            repo = tmp / "repo"
            repo.mkdir()
            rel.download(f"{repo_name}.db.tar.gz", repo)
            rel.download(f"{repo_name}.files.tar.gz", repo)
            repo_tool(engine, "repo-remove", repo, [f"{repo_name}.db.tar.gz", *in_db])
            staged.upload_db(repo, repo_name, signed=signed)
            for name in in_db:
                del state["packages"][name]
            staged.upload_state(state, tmp)
        for name in doomed:
            staged.delete(name)
        staged.plan.write(out)
    return True


def sign(out: Path, signer: Signer) -> None:
    """Sign the files a plan lists to sign, next to them (<file>.sig)."""
    for name in Plan.read(out).sign:
        signer.sign(out / "files" / name)


def apply(gh: GitHub, out: Path, signatures: Path | None = None) -> None:
    """Make the changes a plan stages: upload its files and their signatures (from signatures/, default out/files/),
    then delete. Refuses when the release changed since it was staged."""
    plan = Plan.read(out)
    files = out / "files"
    signatures = signatures or files
    for name in plan.sign:
        if not (signatures / f"{name}.sig").is_file():
            raise ValueError(f"{name} is to be signed, but {signatures / f'{name}.sig'} is missing")
    rel = Release(gh, plan.tag.removeprefix("repo-"), create=True)
    for name, asset_id in plan.guard.items():
        if (rel.assets[name]["id"] if name in rel.assets else None) != asset_id:
            raise GitHubError(f"{plan.tag}: {name} changed since this was staged: stage it again")
    print(f"==> {plan.tag}", flush=True)
    for name in plan.upload:
        rel.upload(files / name)
        if name in plan.sign:
            rel.upload(signatures / f"{name}.sig")
    for name in plan.sign:
        if name not in plan.upload:
            rel.upload(signatures / f"{name}.sig")
    for name in plan.delete:
        if name in rel.assets:
            rel.delete(name)
    print(f"==> published {plan.tag}", flush=True)


def _local(gh: GitHub, out_of: Callable[[Path], Path], staged: Callable[[Path, bool], bool]) -> None:
    """Stage, sign with the key from the environment (when it is set) and apply, in a temporary directory."""
    with tempfile.TemporaryDirectory(prefix="archrepo-") as tmp_str:
        tmp = Path(tmp_str)
        signer = Signer.from_env(tmp / "gnupg")
        out = out_of(tmp)
        if not staged(out, signer is not None):
            return
        if signer:
            sign(out, signer)
        apply(gh, out)


def publish(gh: GitHub, engine: Engine | None, repo_name: str, arch: str, dist: Path,
            prune: Callable[[str], bool], *, dry_run: bool, reindex: bool, replace: bool = False) -> None:
    _local(gh, lambda tmp: tmp / "staged", lambda out, signed: stage(
        gh, engine, repo_name, arch, dist, prune, out, signed=signed, dry_run=dry_run, reindex=reindex,
        replace=replace))


def remove(gh: GitHub, engine: Engine | None, repo_name: str, arches: list[str], pkgnames: list[str],
           *, dry_run: bool) -> None:
    for arch in arches:
        _local(gh, lambda tmp: tmp / "staged", lambda out, signed, arch=arch: stage_remove(
            gh, engine, repo_name, arch, pkgnames, out, signed=signed, dry_run=dry_run))

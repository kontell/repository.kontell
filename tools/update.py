#!/usr/bin/env python3
"""Place add-on release zips into the served tree.

Reads addons.toml, works out what each add-on's newest *published* release is,
downloads its assets and puts them where generate_repo.py expects them. Replaces
scripts/update-*.sh — seven copies of this logic that had drifted apart.

    tools/update.py --all                      # reconcile everything
    tools/update.py pvr.kofin skin.contuary    # just these
    tools/update.py plugin.video.kofin --from-dir ~/builds   # a local build
    tools/update.py --all --dry-run            # say what would change

Exit status is 0 when the tree is correct afterwards, whether or not anything
moved, and non-zero only on a real failure. That matters: this runs on a
schedule, and "nothing to do" is the common case.

Requires the `gh` CLI, authenticated. In Actions the default GITHUB_TOKEN is
enough — every source repo is public and only releases are read.

Releases are placed in ``omega/``, ``piers/`` and ``kodi23/``. Pre-releases are
placed in ``dev/omega/``, ``dev/piers/`` and ``dev/kodi23/``, which
``repository.kontell.dev`` serves. An add-on with no current pre-release loses
those dev directories on the run. Drafts go to neither tree. Jellyfin plugins
stay on the release tree only.

An add-on with ``dev_includes_releases`` takes its highest version of either
maturity in the dev tree, for an add-on whose current builds live only there.

A bumped repository add-on (``addon.xml``, ``repositories/*/addon.xml``) counts
as a change until its zip is staged in every channel, so the workflow
regenerates for it even when no release moved.

Two guards exist because this runs unattended:

* **Drafts are never published.** The shell scripts fell back to the newest
  draft when no published release existed. A human doing that has looked at it;
  a cron job has not.
* **A binary release must be complete.** If the platform set in addons.toml is
  not fully present, nothing is placed for that add-on. A partial placement is
  not corruption — each platform directory carries its own version and Kodi picks
  by platform — but it silently strands some platforms on an older build, and the
  failure is much cheaper to see here than to notice in the wild.

A binary channel that takes a new release also loses the platform directories
that release does not carry, so dropping a platform from an add-on's releases
removes it from the repository rather than leaving its last build served.

Nothing is written into the served tree until every asset for an add-on has been
downloaded and checked, so an interrupted run leaves the tree as it was.
"""

import argparse
import filecmp
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "addons.toml"

# Kodi major -> served directory. The repository addon.xml routes each Kodi
# version at one of these via <dir minversion/maxversion>.
CHANNEL_BY_KODI = {"21": "omega", "22": "piers", "23": "kodi23"}
CHANNELS = ("omega", "piers", "kodi23")

# The repository add-on that serves each tree, keyed by served_name's prefix.
REPO_XML = {
    "": ROOT / "addon.xml",
    "dev": ROOT / "repositories" / "repository.kontell.dev" / "addon.xml",
}
JELLYFIN_DIR = "jellyfin"

VERSION = r"(?P<version>[0-9][0-9.]*)"
ARCH = r"(?P<os>[a-z]+)-(?P<arch>[a-z0-9_]+)"


class Problem(Exception):
    """A condition that should fail the run, with a message worth reading."""


class NotReleasedYet(Problem):
    """An add-on in the manifest that has nothing published to serve.

    Reported but not fatal. It is the ordinary state of an add-on added to
    addons.toml before its first release, and this runs on a schedule — failing
    every thirty minutes over a known-empty repo trains everyone to ignore the
    mail. A release that exists but is malformed or incomplete stays fatal.
    """


# --------------------------------------------------------------------------
# gh plumbing


def gh_json(*args):
    proc = subprocess.run(
        ["gh", *args], capture_output=True, text=True, encoding="utf-8"
    )
    if proc.returncode != 0:
        raise Problem(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout or "[]")


def filter_releases(rows, *, prerelease, include_releases=False):
    """Newest-first. Drafts are dropped. ``prerelease`` selects which maturity remains.

    ``include_releases`` keeps full releases beside the pre-releases, and orders
    by version instead of date: from both maturities the highest wins, which is
    what Kodi would update to, even when a hotfix release was published after a
    higher pre-release. A tag that names no version sorts after those that do.
    """
    def wanted(row):
        if row.get("isDraft"):
            return False
        if row.get("isPrerelease"):
            return prerelease
        return not prerelease or include_releases

    kept = [r for r in rows if wanted(r)]
    kept.sort(key=lambda r: r.get("publishedAt") or "", reverse=True)
    if prerelease and include_releases:
        def by_version(row):
            version = parse_tag(row["tagName"])
            return (version is not None, version_key(version) if version else ())

        kept.sort(key=by_version, reverse=True)
    return kept


def published_releases(repo, limit=30, *, prerelease=False, include_releases=False):
    """Newest-first releases of one maturity, or both. Drafts are never returned."""
    rows = gh_json(
        "release",
        "list",
        "--repo",
        repo,
        "--limit",
        str(limit),
        "--json",
        "tagName,isDraft,isPrerelease,publishedAt",
    )
    return filter_releases(rows, prerelease=prerelease, include_releases=include_releases)


def release_assets(repo, tag):
    """[{name, size}] for a release, from the API — nothing is downloaded.

    The size matters as much as the name. Together they are enough to decide
    whether the served tree is already current, which is what lets the common
    case skip the download entirely.
    """
    data = gh_json("release", "view", tag, "--repo", repo, "--json", "assets")
    return [{"name": a["name"], "size": a.get("size", 0)} for a in data.get("assets", [])]


def already_served(expected, pages):
    """True when every (relative path, size) in `expected` is already on disk.

    This is the fast exit. Without it a scheduled run downloads every asset of
    every add-on before discovering nothing changed — measured at ~169 MB per run
    for four add-ons, of which inputstream.tempo's Android zips are 147 MB. At a
    30-minute cadence that is several GB a day to learn nothing.

    Name and size come from the release API, which costs one call already being
    made. Size is what catches a release re-cut at the same version: the filename
    would match but the bytes would not. Bytes that differ at *identical* size
    would slip through, which is accepted — a rebuild that lands on the same
    length is not a case worth paying 169 MB a run to catch, and --force is there
    for when it is suspected.
    """
    for rel, size in expected:
        path = Path(pages) / rel
        if not path.exists():
            return False
        if size and path.stat().st_size != size:
            return False
    return True


def download(repo, tag, patterns, dest):
    dest.mkdir(parents=True, exist_ok=True)
    args = ["release", "download", tag, "--repo", repo, "--dir", str(dest)]
    for pattern in patterns:
        args += ["--pattern", pattern]
    proc = subprocess.run(
        ["gh", *args], capture_output=True, text=True, encoding="utf-8"
    )
    if proc.returncode != 0:
        raise Problem(
            f"downloading {tag} from {repo} failed: {proc.stderr.strip()}"
        )


# --------------------------------------------------------------------------
# zip validation


def verify_kodi_zip(path, addon_id):
    """A zip Kodi will accept: intact, and <id>/addon.xml at the top."""
    try:
        with zipfile.ZipFile(path) as archive:
            broken = archive.testzip()
            if broken is not None:
                raise Problem(f"{path.name} is corrupt at {broken}")
            if f"{addon_id}/addon.xml" not in archive.namelist():
                raise Problem(
                    f"{path.name} has no {addon_id}/addon.xml — Kodi needs the "
                    f"zip's top-level directory to be the addon id"
                )
    except zipfile.BadZipFile as exc:
        raise Problem(f"{path.name} is not a zip: {exc}") from exc


def version_key(version):
    """Kodi orders dotted versions part by part as numbers: 0.94.40 > 0.94.9.

    Trailing zero parts are dropped, so 0.90 and 0.90.0 compare equal.
    """
    parts = [int(part) for part in version.split(".") if part]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def xbmc_addon_floor(path, addon_id):
    """The xbmc.addon version the zip's addon.xml imports, or None."""
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read(f"{addon_id}/addon.xml"))
    for dependency in root.iter("import"):
        if dependency.get("addon") == "xbmc.addon":
            return dependency.get("version")
    return None


def channel_ceilings(prefix):
    """{channel: maxversion or None} from the repository add-on serving ``prefix``.

    Read from the repository add-on itself, because its <dir> ranges are what
    decide which Kodi reads which channel.
    """
    root = ET.parse(REPO_XML[prefix]).getroot()
    ceilings = {}
    for entry in root.iter("dir"):
        datadir = (entry.findtext("datadir") or "").rstrip("/")
        ceilings[datadir.rsplit("/", 1)[-1]] = entry.get("maxversion")
    return ceilings


def check_installs(path, addon_id, channel, prefix):
    """Refuse a zip that the Kodi versions reading ``channel`` would not install."""
    ceilings = channel_ceilings(prefix)
    where = served_name(prefix, channel)
    if channel not in ceilings:
        raise Problem(f"{REPO_XML[prefix].name} has no <dir> for {where}")
    floor, ceiling = xbmc_addon_floor(path, addon_id), ceilings[channel]
    if floor and ceiling and version_key(floor) > version_key(ceiling):
        raise Problem(
            f"{path.name} needs xbmc.addon {floor}, but {where} is read by Kodi up "
            f"to {ceiling}: Kodi there would refuse it"
        )


# --------------------------------------------------------------------------
# asset name parsing


def parse_shared(name, addon_id):
    m = re.fullmatch(rf"{re.escape(addon_id)}-{VERSION}\.zip", name)
    return m.group("version") if m else None


def parse_dual(name, addon_id):
    m = re.fullmatch(
        rf"{re.escape(addon_id)}-{VERSION}-(?P<channel>{'|'.join(CHANNELS)})\.zip", name
    )
    return (m.group("version"), m.group("channel")) if m else None


def parse_tag(tag):
    """The version a ``vX.Y.Z`` tag names, or None."""
    m = re.fullmatch(rf"v{VERSION}", tag)
    return m.group("version") if m else None


def parse_binary(name, addon_id):
    """(version, platform, channel) for a binary asset, or None.

    Handles both naming schemes on purpose, because the archive holds both.

    Pre-renumbering names carry the channel as an explicit ``-kodi<N>`` suffix and
    a 0.x version that says nothing about Kodi, so there the suffix is the only
    source. Post-renumbering the version's major is authoritative and the suffix
    is gone — it was dropped precisely because two fields that must agree
    eventually will not.

    The transitional shape, a 21/22.x version *and* a suffix, exists for the first
    releases cut under the new numbering. Those are required to agree: the version
    wins, and a disagreement is refused rather than resolved, since guessing which
    field is right is how a Kodi 21 build reaches a Kodi 22 box.
    """
    m = re.fullmatch(
        rf"{re.escape(addon_id)}-{VERSION}-{ARCH}-kodi(?P<kodi>\d+)\.zip", name
    )
    if m:
        version = m.group("version")
        suffix_channel = CHANNEL_BY_KODI.get(m.group("kodi"))
        if suffix_channel is None:
            return None
        version_channel = CHANNEL_BY_KODI.get(version.split(".")[0])
        if version_channel is not None and version_channel != suffix_channel:
            raise Problem(
                f"{name} disagrees with itself: version {version} means "
                f"{version_channel} but the -kodi{m.group('kodi')} suffix means "
                f"{suffix_channel}. Refusing to guess — one of them would put the "
                f"build on the wrong Kodi."
            )
        # The version is authoritative where it carries a channel; the suffix is
        # only consulted for the older 0.x names that have nothing else.
        return version, f"{m.group('os')}-{m.group('arch')}", version_channel or suffix_channel

    m = re.fullmatch(rf"{re.escape(addon_id)}-{VERSION}-{ARCH}\.zip", name)
    if m:
        major = m.group("version").split(".")[0]
        channel = CHANNEL_BY_KODI.get(major)
        if channel is None:
            return None
        return m.group("version"), f"{m.group('os')}-{m.group('arch')}", channel
    return None


# --------------------------------------------------------------------------
# placement


def served_name(prefix, channel):
    """``omega`` for the stable tree, ``dev/omega`` for pre-releases."""
    return f"{prefix}/{channel}" if prefix else channel


class Placement:
    """One zip to copy, and where. Collected first, applied only if complete.

    ``src`` is None when the served file is already current. Those entries exist
    so the pre-release pass knows which dev directories to keep.
    """

    def __init__(self, src, channel, directory, filename, prefix=""):
        self.src = src
        self.channel = channel
        self.directory = directory
        self.filename = filename
        self.prefix = prefix

    def rel(self):
        parts = [self.prefix, self.channel, self.directory, self.filename]
        return "/".join(part for part in parts if part)

    def dest(self, pages):
        return Path(pages) / self.rel()

    def __repr__(self):
        return self.rel()


def apply(placements, pages, dry_run):
    """Copy each placement in, pruning older zips only from directories written.

    A zip another placement names stays: a channel can serve two branches of an
    add-on from one directory (``channel_variants``).

    Pruning here rather than through generate_repo.py --prune keeps it scoped to
    what this run actually produced: a directory nobody touched keeps whatever it
    had, and cannot be emptied by a run that went wrong somewhere else.
    """
    changed = []
    keep = {placement.dest(pages) for placement in placements}
    for placement in placements:
        if placement.src is None:
            continue
        dest = placement.dest(pages)
        # Byte comparison, not size: a re-cut release keeps its version and so its
        # filename, and "same length" is not the same file. filecmp with
        # shallow=False reads both, which is cheap next to having downloaded them.
        if dest.exists() and filecmp.cmp(dest, placement.src, shallow=False):
            continue  # already published, identical bytes
        changed.append(placement)
        if dry_run:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(placement.src, dest)
        for old in dest.parent.glob("*.zip"):
            if old not in keep:
                old.unlink()
    return changed


def dev_dirs_for(pages, addon_id):
    """``dev/<channel>/<addon id>`` and ``dev/<channel>/<addon id>+<platform>``."""
    found = []
    for channel in CHANNELS:
        base = Path(pages) / "dev" / channel
        if not base.is_dir():
            continue
        for child in base.iterdir():
            if child.is_dir() and (
                child.name == addon_id or child.name.startswith(addon_id + "+")
            ):
                found.append(child)
    return found


def clear_unselected_dev(pages, addon_id, placements, dry_run):
    """Remove dev directories this pre-release pass did not select.

    Promoting a pre-release to a release leaves it selected by the stable pass
    only. The directory has to go here, or the dev repository keeps serving it.
    """
    keep = {placement.dest(pages).parent.resolve() for placement in placements}
    removed = []
    for directory in dev_dirs_for(pages, addon_id):
        if directory.resolve() in keep:
            continue
        removed.append(f"remove dev/{directory.parent.name}/{directory.name}")
        if not dry_run:
            shutil.rmtree(directory)
    return removed


# --------------------------------------------------------------------------
# per-model resolution


def addon_channels(addon, prefix=""):
    """The channels an add-on is served in: ``channels`` in addons.toml, or all.

    In the dev tree a shared add-on's ``dev_channels``, where given, replaces
    ``channels``, so the two trees can serve an add-on to different Kodi versions.
    A channel left out keeps whatever its stable tree already has and loses its
    dev directory, as a channel without a pre-release does.
    """
    key = "dev_channels" if prefix == "dev" and "dev_channels" in addon else "channels"
    channels = tuple(addon.get(key, CHANNELS))
    unknown = set(channels) - set(CHANNELS)
    if unknown:
        raise Problem(f"{addon['id']}: unknown {key} {sorted(unknown)}")
    return channels


def dev_includes_releases(addon, prerelease):
    """Whether this pass takes full releases as well: the dev pass of an add-on
    with ``dev_includes_releases``."""
    return bool(prerelease and addon.get("dev_includes_releases", False))


# The models that read each per-tree key. Another model would ignore it, and an
# ignored key is a wrong repository nobody is told about.
KEY_MODELS = {
    "dev_channels": ("shared",),
    "dev_includes_releases": ("shared", "variant"),
}


def check_keys(addon):
    for key, models in KEY_MODELS.items():
        if key in addon and addon["model"] not in models:
            raise Problem(
                f"{addon['id']}: {key} is only supported for {' and '.join(models)} add-ons"
            )


def required_platforms(addon, channel):
    """The platforms a binary release must carry for ``channel``.

    ``platforms`` is a list for every channel, or a table of lists by channel when
    the channels ship different sets. A channel absent from the table requires
    nothing.
    """
    platforms = addon.get("platforms", [])
    if isinstance(platforms, dict):
        unknown = set(platforms) - set(CHANNELS)
        if unknown:
            raise Problem(f"{addon['id']}: platforms for unknown channels {sorted(unknown)}")
        return set(platforms.get(channel, []))
    return set(platforms)


def addon_mirrors(addon):
    """{source channel: [target channels]} from ``mirror`` in addons.toml.

    ``mirror = { kodi23 = "piers" }`` serves kodi23 a copy of whatever piers is
    placed, for a binary add-on whose builds for one Kodi also install on the
    next. A target is not resolved from releases of its own, so it cannot also be
    one of the add-on's ``channels``.
    """
    mirror = addon.get("mirror", {})
    if mirror and addon["model"] != "binary":
        raise Problem(f"{addon['id']}: mirror is only supported for binary add-ons")
    channels = set(addon_channels(addon))
    by_source = {}
    for target, source in sorted(mirror.items()):
        if target not in CHANNELS:
            raise Problem(f"{addon['id']}: mirror into unknown channel {target}")
        if source not in channels:
            raise Problem(f"{addon['id']}: mirror source {source} is not one of its channels")
        if target in channels:
            raise Problem(
                f"{addon['id']}: {target} is mirrored from {source}, so it cannot "
                f"also be in channels"
            )
        by_source.setdefault(source, []).append(target)
    return by_source


def prune_platforms(pages, addon_id, placements, dry_run):
    """Remove platform directories a newly placed binary release does not carry.

    Only channels this run wrote into are touched, and only ``<addon>+<platform>``
    directories in them. A channel already current keeps what it has: with no new
    release there is nothing to say which platforms it should have.
    """
    written = {(p.prefix, p.channel) for p in placements if p.src is not None}
    keep = {
        p.dest(pages).parent.resolve()
        for p in placements
        if (p.prefix, p.channel) in written
    }
    removed = []
    for prefix, channel in sorted(written):
        base = Path(pages) / served_name(prefix, channel)
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not (child.is_dir() and child.name.startswith(addon_id + "+")):
                continue
            if child.resolve() in keep:
                continue
            removed.append(f"remove {served_name(prefix, channel)}/{child.name}")
            if not dry_run:
                shutil.rmtree(child)
    return removed


def resolve_shared(addon, work, from_dir, pages, *, prefix="", prerelease=False):
    addon_id = addon["id"]
    channels = addon_channels(addon, prefix)
    if from_dir:
        zips = sorted(Path(from_dir).glob(f"{addon_id}-*.zip"))
        if not zips:
            raise Problem(f"no {addon_id}-*.zip in {from_dir}")
        src = zips[-1]
    else:
        releases = published_releases(
            addon["repo"],
            prerelease=prerelease,
            include_releases=dev_includes_releases(addon, prerelease),
        )
        chosen, chosen_assets = None, []
        for release in releases:
            assets = release_assets(addon["repo"], release["tagName"])
            if any(parse_shared(a["name"], addon_id) for a in assets):
                chosen, chosen_assets = release, assets
                break
        if chosen is None:
            kind = "pre-release" if prerelease else "release"
            raise NotReleasedYet(
                f"no published {kind} of {addon['repo']} carries a "
                f"{addon_id}-<version>.zip asset"
            )
        # Fast exit: the asset name carries the version and the API gave us its
        # size, so whether the tree is current is answerable without downloading.
        asset = next(a for a in chosen_assets if parse_shared(a["name"], addon_id))
        version = parse_shared(asset["name"], addon_id)
        filename = f"{addon_id}-{version}.zip"
        expected = [
            (f"{served_name(prefix, channel)}/{addon_id}/{filename}", asset["size"])
            for channel in channels
        ]
        if already_served(expected, pages):
            return [
                Placement(None, channel, addon_id, filename, prefix) for channel in channels
            ]
        download(addon["repo"], chosen["tagName"], [f"{addon_id}-*.zip"], work)
        zips = [p for p in work.glob(f"{addon_id}-*.zip") if parse_shared(p.name, addon_id)]
        if len(zips) != 1:
            raise Problem(f"expected one zip for {addon_id}, got {[p.name for p in zips]}")
        src = zips[0]

    version = parse_shared(src.name, addon_id)
    if not version:
        raise Problem(f"{src.name} does not match {addon_id}-<version>.zip")
    verify_kodi_zip(src, addon_id)
    # Pure Python: the same zip serves every Kodi version it is listed for.
    return [
        Placement(src, channel, addon_id, f"{addon_id}-{version}.zip", prefix)
        for channel in channels
    ]


def resolve_dual(addon, work, from_dir, pages, *, prefix="", prerelease=False):
    addon_id = addon["id"]
    placements = []
    if from_dir:
        for path in sorted(Path(from_dir).glob(f"{addon_id}-*.zip")):
            parsed = parse_dual(path.name, addon_id)
            if parsed:
                version, channel = parsed
                verify_kodi_zip(path, addon_id)
                placements.append(
                    Placement(path, channel, addon_id, f"{addon_id}-{version}.zip", prefix)
                )
        if not placements:
            raise Problem(
                f"no {addon_id}-<version>-<channel>.zip in {from_dir}"
            )
        return placements

    releases = published_releases(addon["repo"], prerelease=prerelease)
    kind = "pre-release" if prerelease else "release"
    channels = addon_channels(addon)
    if not any(r["tagName"].startswith(tuple(f"{c}/" for c in channels)) for r in releases):
        raise NotReleasedYet(
            f"no published {'/'.join(channels)} {kind} of {addon['repo']}"
        )
    for channel in channels:
        chosen = next(
            (r for r in releases if r["tagName"].startswith(f"{channel}/")), None
        )
        if chosen is None:
            # Stable keeps whatever that channel already serves. The dev tree
            # drops a channel that no longer has a pre-release.
            if not prefix:
                print(f"    {channel}: no published release, leaving as-is")
            continue
        assets = release_assets(addon["repo"], chosen["tagName"])
        parsed = [(a, parse_dual(a["name"], addon_id)) for a in assets]
        mine = [(a, pd) for a, pd in parsed if pd and pd[1] == channel]
        if mine and already_served(
            [
                (
                    f"{served_name(prefix, channel)}/{addon_id}/{addon_id}-{pd[0]}.zip",
                    a["size"],
                )
                for a, pd in mine
            ],
            pages,
        ):
            print(f"    {served_name(prefix, channel)}: already current")
            for _asset, pd in mine:
                placements.append(
                    Placement(
                        None, channel, addon_id, f"{addon_id}-{pd[0]}.zip", prefix
                    )
                )
            continue
        cdir = work / channel
        download(addon["repo"], chosen["tagName"], [f"{addon_id}-*.zip"], cdir)
        found = False
        for path in sorted(cdir.glob(f"{addon_id}-*.zip")):
            parsed = parse_dual(path.name, addon_id)
            if not parsed:
                continue
            version, asset_channel = parsed
            if asset_channel != channel:
                raise Problem(
                    f"{chosen['tagName']} carries {path.name}, whose -{asset_channel} "
                    f"suffix contradicts the tag's {channel} prefix"
                )
            verify_kodi_zip(path, addon_id)
            placements.append(
                Placement(path, channel, addon_id, f"{addon_id}-{version}.zip", prefix)
            )
            found = True
        if not found:
            raise Problem(
                f"{chosen['tagName']} has no {addon_id}-<version>-{channel}.zip asset"
            )
    return placements


def resolve_binary(addon, work, from_dir, pages, *, prefix="", prerelease=False):
    addon_id = addon["id"]
    served = set(addon_channels(addon))
    mirrors = addon_mirrors(addon)
    placements = []
    # Channels whose served copy already matches the newest release, established
    # from asset names and sizes alone. They are held apart from by_channel, which
    # only ever holds material actually downloaded — conflating the two makes a
    # satisfied channel look like a release with zero platforms, and the
    # completeness check below then reports every platform missing.
    satisfied = set()
    # Already-current dev directories must be returned so the pre-release pass
    # does not treat them as unselected and delete them.
    keepers = []

    def collect(paths):
        by_channel = {}
        for path in paths:
            parsed = parse_binary(path.name, addon_id)
            if not parsed:
                continue
            version, platform, channel = parsed
            if channel not in served:
                continue
            by_channel.setdefault(channel, {})[platform] = (path, version)
        return by_channel

    if from_dir:
        by_channel = collect(sorted(Path(from_dir).glob(f"{addon_id}-*.zip")))
        if not by_channel:
            raise Problem(f"no recognisable {addon_id} platform zips in {from_dir}")
    else:
        releases = published_releases(addon["repo"], prerelease=prerelease)
        by_channel = {}
        for release in releases:
            assets = release_assets(addon["repo"], release["tagName"])
            names = [a["name"] for a in assets]
            channels = {
                parsed[2]
                for name in names
                if (parsed := parse_binary(name, addon_id))
            } & served
            # Newest-first, so the first release offering a channel wins it. This
            # covers both topologies: one release serving both channels before the
            # migration, and a per-channel tag after it.
            wanted = channels - set(by_channel) - satisfied
            if not wanted:
                continue
            # Would this tag's assets change anything? The names carry version and
            # platform and the API gave sizes, so this is answerable before paying
            # for the download — which for this add-on is ~150 MB a release.
            want_dests = {}
            for name in names:
                parsed = parse_binary(name, addon_id)
                if not parsed or parsed[2] not in wanted:
                    continue
                version, platform, channel = parsed
                size = next((a["size"] for a in assets if a["name"] == name), 0)
                # A channel is current only once its mirrors are too, so a mirror
                # added after the channel's last release is still filled.
                for dest_channel in [channel, *mirrors.get(channel, [])]:
                    want_dests.setdefault(channel, []).append(
                        (
                            f"{served_name(prefix, dest_channel)}/{addon_id}+{platform}/{addon_id}-{version}.zip",
                            size,
                            platform,
                            version,
                            dest_channel,
                        )
                    )
            # Per channel, so one stale channel does not force the other's download.
            current = {c for c, d in want_dests.items() if already_served(
                [(rel, size) for rel, size, *_rest in d], pages
            )}
            for channel in sorted(current):
                print(f"    {served_name(prefix, channel)}: already current")
                for _rel, _size, platform, version, dest_channel in want_dests[channel]:
                    keepers.append(
                        Placement(
                            None,
                            dest_channel,
                            f"{addon_id}+{platform}",
                            f"{addon_id}-{version}.zip",
                            prefix,
                        )
                    )
            satisfied |= current
            if not (wanted - current):
                continue
            tagdir = work / release["tagName"].replace("/", "_")
            download(addon["repo"], release["tagName"], [f"{addon_id}-*.zip"], tagdir)
            for channel, platforms in collect(sorted(tagdir.glob("*.zip"))).items():
                if channel in satisfied:
                    continue
                by_channel.setdefault(channel, platforms)
            if set(by_channel) | satisfied >= served:
                break
        if not by_channel and not satisfied:
            kind = "pre-release" if prerelease else "release"
            raise NotReleasedYet(
                f"no published {kind} of {addon['repo']} carries recognisable "
                f"{addon_id} platform zips"
            )

    for channel, platforms in sorted(by_channel.items()):
        required = required_platforms(addon, channel)
        if required:
            missing = required - set(platforms)
            if missing:
                raise Problem(
                    f"{addon_id} {channel}: release is incomplete, missing "
                    f"{sorted(missing)}. Nothing placed for this add-on — a partial "
                    f"set would strand those platforms on an older build while the "
                    f"rest advertise the new version."
                )
        for platform, (path, version) in sorted(platforms.items()):
            verify_kodi_zip(path, addon_id)
            for dest_channel in [channel, *mirrors.get(channel, [])]:
                placements.append(
                    Placement(
                        path,
                        dest_channel,
                        f"{addon_id}+{platform}",
                        f"{addon_id}-{version}.zip",
                        prefix,
                    )
                )
    return placements + keepers


def variant_ranges(addon):
    """{variant: (from, below or None)} as version keys, refused if two overlap."""
    ranges = {}
    for name, spec in addon.get("variants", {}).items():
        low = version_key(spec.get("from", "0"))
        high = version_key(spec["below"]) if "below" in spec else None
        if high is not None and high <= low:
            raise Problem(f"{addon['id']}: variant {name} has an empty range")
        ranges[name] = (low, high)
    if not ranges:
        raise Problem(f"{addon['id']}: a variant add-on needs [variants]")
    ordered = sorted(ranges.items(), key=lambda item: item[1][0])
    for (lower, (_, lower_high)), (upper, (upper_low, _)) in zip(ordered, ordered[1:]):
        if lower_high is None or lower_high > upper_low:
            raise Problem(f"{addon['id']}: variants {lower} and {upper} overlap")
    return ranges


def variant_of(addon, ranges, version):
    key = version_key(version)
    for name, (low, high) in ranges.items():
        if key >= low and (high is None or key < high):
            return name
    raise Problem(
        f"{addon['id']} {version} is in no variant's range. A release between two "
        f"ranges, or past the last, would be served nowhere; fix the version or "
        f"[variants] in addons.toml."
    )


def channel_variants(wanted):
    """What a channel serves: a variant, or a list of them.

    The first of a list is the channel's build. Any after it are older branches
    served beside it so that Kodi's Versions button offers them, which is how a
    viewer goes back to one. Kodi still updates to the highest version.
    """
    return [wanted] if isinstance(wanted, str) else list(wanted)


def newest_by_variant(addon, ranges, releases):
    """{variant: (release, version)} for each variant's highest version."""
    newest = {}
    for release in releases:
        version = parse_tag(release["tagName"])
        if version is None:
            continue
        variant = variant_of(addon, ranges, version)
        if variant not in newest or version_key(version) > version_key(newest[variant][1]):
            newest[variant] = (release, version)
    return newest


def resolve_variant(addon, work, from_dir, pages, *, prefix="", prerelease=False):
    """One add-on id built from several branches, each for its own Kodi versions.

    ``variants`` gives each branch a version range, ``stable`` and ``dev`` name
    the variants each channel serves (``channel_variants``), and a channel takes
    each one's highest version of that maturity. An older branch listed in the
    dev tree takes its highest full release: a pre-release of it, if it ever had
    one, is not what a viewer goes back to. The ranges must also stay in Kodi's
    upgrade order: after a Kodi upgrade a device takes the new channel's build
    only if its version is higher than the one installed.
    """
    addon_id = addon["id"]
    ranges = variant_ranges(addon)
    serve = addon.get("dev" if prerelease else "stable", {})
    for channel, wanted in serve.items():
        if channel not in CHANNELS:
            raise Problem(f"{addon_id}: unknown channel {channel!r}")
        for variant in channel_variants(wanted):
            if variant not in ranges:
                raise Problem(f"{addon_id}: {channel} serves unknown variant {variant!r}")

    if from_dir:
        zips = [
            (version, path)
            for path in Path(from_dir).glob(f"{addon_id}-*.zip")
            if (version := parse_shared(path.name, addon_id))
        ]
        if not zips:
            raise Problem(f"no {addon_id}-<version>.zip in {from_dir}")
        version, src = max(zips, key=lambda item: version_key(item[0]))
        variant = variant_of(addon, ranges, version)
        channels = [
            channel for channel, wanted in serve.items() if variant in channel_variants(wanted)
        ]
        if not channels:
            raise Problem(f"{src.name} is the {variant} variant, which no channel serves")
        verify_kodi_zip(src, addon_id)
        for channel in channels:
            check_installs(src, addon_id, channel, prefix)
        return [
            Placement(src, channel, addon_id, f"{addon_id}-{version}.zip", prefix)
            for channel in channels
        ]

    # Three branches release into one list, so look further back than the other
    # models do: a quiet branch's newest release must still be in the window.
    releases = published_releases(
        addon["repo"],
        limit=100,
        prerelease=prerelease,
        include_releases=dev_includes_releases(addon, prerelease),
    )
    newest = newest_by_variant(addon, ranges, releases)
    kind = "pre-release" if prerelease else "release"
    # A channel's own build decides: an older branch alone is no reason to serve.
    if not any(channel_variants(wanted)[0] in newest for wanted in serve.values()):
        raise NotReleasedYet(f"no published {kind} of {addon['repo']} for any channel")
    served = [
        (channel, variant)
        for channel, wanted in serve.items()
        for variant in channel_variants(wanted)
    ]
    older = {
        variant
        for wanted in serve.values()
        for variant in channel_variants(wanted)[1:]
    }
    if prerelease and older:
        released = published_releases(addon["repo"], limit=100)
        for variant, found in newest_by_variant(addon, ranges, released).items():
            if variant in older:
                newest[variant] = found

    placements, fetched = [], {}
    for channel, variant in served:
        if variant not in newest:
            # As in the dual model: stable keeps what it has, dev is cleared.
            if not prefix:
                print(f"    {channel}: no published {variant} {kind}, leaving as-is")
            continue
        release, version = newest[variant]
        tag = release["tagName"]
        filename = f"{addon_id}-{version}.zip"
        asset = next(
            (
                a
                for a in release_assets(addon["repo"], tag)
                if parse_shared(a["name"], addon_id) == version
            ),
            None,
        )
        if asset is None:
            raise Problem(f"{tag} has no {filename} asset")
        rel = f"{served_name(prefix, channel)}/{addon_id}/{filename}"
        if already_served([(rel, asset["size"])], pages):
            print(f"    {served_name(prefix, channel)}: already current ({variant} {version})")
            placements.append(Placement(None, channel, addon_id, filename, prefix))
            continue
        if tag not in fetched:
            tagdir = work / tag
            download(addon["repo"], tag, [filename], tagdir)
            src = tagdir / filename
            if not src.is_file():
                raise Problem(f"downloading {filename} from {tag} produced nothing")
            verify_kodi_zip(src, addon_id)
            fetched[tag] = src
        check_installs(fetched[tag], addon_id, channel, prefix)
        placements.append(Placement(fetched[tag], channel, addon_id, filename, prefix))
    return placements


def repository_addons_unstaged(pages):
    """Repository add-ons whose current version is missing from a channel they serve.

    generate_repo.py stages them, but the workflow runs it only when something
    changed, so a version bump alone has to count as a change.
    """
    unstaged = []
    for prefix, xml in REPO_XML.items():
        root = ET.parse(xml).getroot()
        addon_id, version = root.get("id"), root.get("version")
        for channel in channel_ceilings(prefix):
            where = served_name(prefix, channel)
            if not (Path(pages) / where / addon_id / f"{addon_id}-{version}.zip").is_file():
                unstaged.append(f"stage {addon_id} {version} in {where}/")
    return unstaged


def resolve_jellyfin(addon, work, from_dir, pages, dry_run):
    """A Jellyfin server plugin: every zip in the release into jellyfin/.

    *Every* zip, not the newest one. A plugin built for more than one server
    line ships one zip per ABI in a single release — syncplay-v2_10.11.0.3.zip
    and syncplay-v2_12.0.0.3.zip — because Jellyfin serves one manifest in which
    each entry carries its own targetAbi and the server picks the highest it can
    run. Taking only the last of a sorted list would place 12.0.0.3 and drop the
    10.11 build, and the shape of that failure is what makes it worth spelling
    out: nothing raises. already_served correctly sees the set as incomplete and
    re-downloads every run, one zip lands, the run reports success, and the
    manifest quietly stops offering the line most servers are actually on.
    """
    glob = addon.get("asset_glob", f"{addon['id']}_*.zip")
    if from_dir:
        zips = sorted(Path(from_dir).glob(glob))
        if not zips:
            raise Problem(f"no {glob} in {from_dir}")
    else:
        releases = published_releases(addon["repo"])
        if not releases:
            raise NotReleasedYet(f"no published release of {addon['repo']}")
        # Same fast exit as the Kodi models: the served filename is the asset's
        # own name, so name plus size answers "is this current?" for free.
        assets = release_assets(addon["repo"], releases[0]["tagName"])
        matching = [a for a in assets if fnmatch.fnmatch(a["name"], glob)]
        if matching and already_served(
            [(f"{JELLYFIN_DIR}/{a['name']}", a["size"]) for a in matching], pages
        ):
            return []
        download(addon["repo"], releases[0]["tagName"], [glob], work)
        zips = sorted(work.glob(glob))
        if not zips:
            raise Problem(f"{releases[0]['tagName']} has no {glob} asset")

    # Validate the whole set before placing any of it, so a release with one bad
    # zip does not leave half its ABIs served and half not.
    for src in zips:
        # Validated by its own meta.json, not addon.xml — Jellyfin, not Kodi.
        with zipfile.ZipFile(src) as archive:
            if "meta.json" not in archive.namelist():
                raise Problem(f"{src.name} has no meta.json at its root")

    placed = []
    for src in zips:
        dest = Path(pages) / JELLYFIN_DIR / src.name
        if dest.exists() and filecmp.cmp(dest, src, shallow=False):
            continue
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        placed.append(f"{JELLYFIN_DIR}/{src.name}")
    return placed


RESOLVERS = {
    "shared": resolve_shared,
    "dual": resolve_dual,
    "binary": resolve_binary,
    "variant": resolve_variant,
}


def reconcile_kodi(addon, work, pages, dry_run, from_dir=None):
    """Place one Kodi add-on's release, then its pre-release under ``dev/``.

    Returns ``(changed, pending)``. ``pending`` is set when the release tree has
    nothing to serve. A missing pre-release is not pending: it clears ``dev/``.
    ``--from-dir`` is a local release zip and does not touch the dev tree.
    """
    resolver = RESOLVERS.get(addon["model"])
    if resolver is None:
        raise Problem(f"unknown model {addon['model']!r}")
    check_keys(addon)
    changed = []
    pending = None
    try:
        placements = resolver(addon, work / "release", from_dir, pages)
        changed.extend(apply(placements, pages, dry_run))
        if addon["model"] == "binary":
            changed.extend(prune_platforms(pages, addon["id"], placements, dry_run))
    except NotReleasedYet as exc:
        pending = str(exc)
    if from_dir:
        return changed, pending
    try:
        pre = resolver(
            addon,
            work / "prerelease",
            None,
            pages,
            prefix="dev",
            prerelease=True,
        )
    except NotReleasedYet:
        pre = []
    changed.extend(apply(pre, pages, dry_run))
    if addon["model"] == "binary":
        changed.extend(prune_platforms(pages, addon["id"], pre, dry_run))
    changed.extend(clear_unselected_dev(pages, addon["id"], pre, dry_run))
    return changed, pending


# --------------------------------------------------------------------------


def resolve_pages_dir(explicit):
    if explicit:
        return Path(explicit).resolve()
    worktree = ROOT / "_site"
    if worktree.is_dir():
        return worktree
    raise Problem(
        "no _site/ worktree and no --pages-dir. See the README 'Publishing' "
        "section, or pass --pages-dir."
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("ids", nargs="*", help="add-on ids from addons.toml")
    parser.add_argument("--all", action="store_true", help="every add-on")
    parser.add_argument("--from-dir", help="use local zips instead of GitHub releases")
    parser.add_argument("--pages-dir", help="served tree (default: ./_site)")
    parser.add_argument(
        "--dry-run", action="store_true", help="report changes, write nothing"
    )
    args = parser.parse_args(argv)

    if not args.all and not args.ids:
        parser.error("give one or more add-on ids, or --all")

    manifest = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
    addons = manifest["addon"]
    known = {a["id"]: a for a in addons}
    if args.all:
        selected = addons
    else:
        unknown = [i for i in args.ids if i not in known]
        if unknown:
            parser.error(
                f"not in addons.toml: {', '.join(unknown)}. "
                f"Known: {', '.join(sorted(known))}"
            )
        selected = [known[i] for i in args.ids]
    if args.from_dir and len(selected) > 1:
        parser.error("--from-dir takes one add-on at a time")

    pages = resolve_pages_dir(args.pages_dir)
    print(f"Serving tree: {pages}")
    if args.dry_run:
        print("(dry run — nothing will be written)")

    all_changed, failures, pending = [], [], []
    with tempfile.TemporaryDirectory(prefix="kontell-update-") as tmp:
        work_root = Path(tmp)
        for addon in selected:
            addon_id, model = addon["id"], addon["model"]
            print(f"\n{addon_id} ({model}) from {addon['repo']}")
            work = work_root / addon_id
            work.mkdir(parents=True, exist_ok=True)
            try:
                if model == "jellyfin":
                    changed = resolve_jellyfin(
                        addon, work, args.from_dir, pages, args.dry_run
                    )
                    for item in changed:
                        print(f"    -> {item}")
                    all_changed.extend(changed)
                    continue
                changed, not_yet = reconcile_kodi(
                    addon, work, pages, args.dry_run, args.from_dir
                )
                for item in changed:
                    print(f"    -> {item}")
                if not changed and not_yet is None:
                    print("    already current")
                if not_yet is not None:
                    print(f"    not released yet: {not_yet}")
                    pending.append(f"{addon_id}: {not_yet}")
                all_changed.extend(str(item) for item in changed)
            except NotReleasedYet as exc:
                print(f"    not released yet: {exc}")
                pending.append(f"{addon_id}: {exc}")
            except Problem as exc:
                print(f"    FAILED: {exc}", file=sys.stderr)
                failures.append(f"{addon_id}: {exc}")

    if not args.from_dir:
        unstaged = repository_addons_unstaged(pages)
        if unstaged:
            print("\nrepository add-ons")
            for item in unstaged:
                print(f"    -> {item}")
            all_changed.extend(unstaged)

    print()
    if all_changed:
        print(f"{len(all_changed)} file(s) {'would change' if args.dry_run else 'changed'}")
    else:
        print("nothing to do — the tree is already current")

    # Surfaced for the workflow: it regenerates and commits only when something
    # moved, so an unchanged run costs no Pages deploy.
    if out := os.environ.get("GITHUB_OUTPUT"):
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(f"changed={'true' if all_changed else 'false'}\n")
            handle.write(f"count={len(all_changed)}\n")

    if pending:
        print(f"\n{len(pending)} add-on(s) have nothing published yet:")
        for item in pending:
            print(f"  {item}")

    if failures:
        print(f"\n{len(failures)} add-on(s) failed:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Problem as exc:
        sys.exit(f"error: {exc}")

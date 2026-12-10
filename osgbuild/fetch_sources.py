"""Fetch sources from upstream locations and combine them with sources from
the osg/ dir in the package.


Lines from upstream/*.source files can specify a cached upstream source
archive, relative to the upstream cache prefix:

    pkg/version/file.ext [sha1sum=...]

OR a field=value sequence, with support for building from git sources:

    type=... [field=value...]


Possible fields names:

    type:     {git|github|cached|uri}
    url:      git clone url (type=git)
    name:     repo name if different from url basename (type=git, optional)
    tag:      git tag or ref to archive (type=git/github)
    hash:     git commit hash (type=git/github, optional if nocheck=True)
    repo:     owner/repo (type=github)
    tarball:  archive name if not name-ver.tar.gz (type=git/github, optional)
    relpath:  upstream cache relative path (type=cached)
    uri:      uri for file to download (type=uri)
    filename: outfile if different than uri basename (type=uri, optional)
    sha1sum:  chksum of downloaded file (type=uri/cached, optional)
    submodules: true/false if we should include submodules in the archive (type=git/github, optional)
    gomod:    true/false if we should also fetch the Go modules listed in the
              repo's go.sum, or a comma-separated list of the module
              directories whose go.sum files to use, "." for the top of the
              repo (type=git/github, optional; see below)


Each line is associated with a source 'type':

    git:      a git repo url to fetch and produce a git archive
    github:   same as git, but repo=owner/project is shorthand for the url

    cached:   a file to be retrieved from the vdt upstream cache
    uri:      a generic proto://... uri for a file to download


Some initial unnamed args are allowed for the pre-git types:

    cached:   relpath [sha1sum]
    uri:      uri     [sha1sum]

All other options must be specified as name=value keyword args.


If type is unspecified, it will be inferred by the form of the first argument:

    unnamed-arg1         -> inferred-type
    --------------------    -------------
    pkg/version/file.ext -> cached
    proto://...          -> uri
    /abs/path/to/file    -> uri (file://)


Go modules (gomod=true):

    RPM builds in Koji have no network access, so a Go program's
    dependencies must be in the SRPM.  With gomod=true, every module version
    in the go.sum at the root of the repo is downloaded from the Go module
    proxy and checked against its go.sum hash.  A repo whose programs are in
    other modules names their directories instead: gomod=.,plugins/kafka
    uses the union of ./go.sum and plugins/kafka/go.sum, and each directory
    must have a go.mod.  The files are written to a
    second tarball, NAME-VERSION-goproxy.tar.gz, laid out as a module proxy
    under a top-level 'goproxy/' directory.  A spec file uses it like this:

        Source1: %{name}-%{version}-goproxy.tar.gz
        %prep
        %setup -q -a 1
        %build
        export GOPROXY=file://$PWD/goproxy GOSUMDB=off GOTOOLCHAIN=local
        export GOMODCACHE=$PWD/.gomodcache GOFLAGS="-mod=readonly -modcacherw"

    The go command checks each module against go.sum again when the RPM is
    built.
"""

# pylint: disable=W0614
import base64
import collections
import concurrent.futures
import fnmatch
import gzip
import hashlib
import logging
import glob
import re
import os
import tarfile
import tempfile
import shutil
import sys
import urllib
import urllib.error
import urllib.request
import zipfile

from typing import List, Optional, Sequence

from . import constants as C
from .error import Error, GlobNotFoundError
from .utils import CalledProcessError
from . import utils


if __name__ != "__main__":
    log = logging.getLogger(__name__)
else:
    log = logging.getLogger()
    logging.basicConfig(format="%(message)s", level=logging.INFO)


# common fetch options not found in .source line
FetchOptions = collections.namedtuple('FetchOptions',
    ['destdir', 'cache_prefix', 'nocheck', 'want_spec']
)


class CouldNotDownload(Error):
    """Raised when we could not download the file from the remote server."""


class CouldNotSave(Error):
    """Raised when we could not save the downloaded file to the local disk."""


class SourceLineError(Error):
    """Raised when there is a syntax or usage error in the .source line."""


class ChecksumMismatch(Error):
    """Raised when the checksum of a downloaded file does not match the expected value."""


# fetch handlers are defined like:
#
#   fetch_xyz_source(
#       required_named_or_positional_arg, ...,
#       optional_named_or_positional_arg=None, ...,
#       ops=None,  # no positional args allowed after 'ops'; only named fields
#       named_arg=None, ...,
#       **kw  # only list if extra args are intended (to pass to another fn)
#   )


def fetch_cached_source(relpath, sha1sum=None, ops=None):
    if ops.cache_prefix is not None:
        # cache_prefix explicitly specified, download from there
        uri = os.path.join(ops.cache_prefix, relpath)
        return fetch_uri_source(uri, sha1sum, ops=ops)
    else:
        # cache prefix not specified -- try the primary, then fall back to the backup
        primary_uri = os.path.join(C.WEB_CACHE_PREFIX, relpath)
        backup_uri = os.path.join(C.BACKUP_WEB_CACHE_PREFIX, relpath)
        try:
            return fetch_uri_source(primary_uri, sha1sum, ops=ops)
        except CouldNotDownload as err1:
            # Couldn't download -- 404?  We can try the backup URI.
            # (If we could download but not save, finding another source wouldn't help)
            log.debug(
                "Could not download from primary cache URI %s; trying backup %s. "
                "Error was: %s",
                primary_uri, backup_uri, err1
            )
            try:
                return fetch_uri_source(backup_uri, sha1sum, ops=ops)
            except CouldNotDownload as err2:
                raise CouldNotDownload("%s\n%s" % (err1, err2))


def fetch_uri_source(uri, sha1sum=None, ops=None, filename=None):
    _almost_required(sha1sum, 'sha1sum')
    if uri.startswith('/'):
        uri = "file://" + uri
    outfile = os.path.join(ops.destdir, os.path.basename(filename or uri))
    got_sha1sum = download_uri(uri, outfile)
    log.debug("got sha1sum=%s for uri=%s" % (got_sha1sum, uri))

    if sha1sum or not ops.nocheck:
        check_file_checksum(outfile, sha1sum, got_sha1sum, ops.nocheck)

    return [outfile]


def download_uri(uri, outfile):
    """Download uri to outfile, return sha1sum.  Frugal with memory usage."""
    log.info('Retrieving ' + uri)
    try:
        handle = urllib.request.urlopen(uri)
    except urllib.error.URLError as err:
        raise CouldNotDownload("Unable to download %s: %s" % (uri, err))

    sha = hashlib.sha1()
    try:
        with open(outfile, 'wb') as desthandle:
            for chunk in chunked_read(handle):
                desthandle.write(chunk)
                sha.update(chunk)
    except EnvironmentError as e:
        raise CouldNotSave("Unable to save downloaded file to %s: %s" % (outfile, e))
    return sha.hexdigest()


def chunked_read(handle, size=64*1024):
    """Return a generator to iterate over a file in chuncks of `size` bytes"""
    chunk = handle.read(size)
    while chunk:
        yield chunk
        chunk = handle.read(size)


def check_file_checksum(path, sha1sum, got_sha1sum, nocheck, kind="sha1"):
    efmt = "%s mismatch for '%s':\n    expected: %s\n         got: %s"
    if sha1sum != got_sha1sum:
        msg = efmt % (kind, path, sha1sum, got_sha1sum)
        if nocheck:
            log.warning(msg + "\n    (ignored)")
        else:
            raise ChecksumMismatch(msg)


def _required(item, key):
    if item is None:
        raise SourceLineError("No '%s' specified" % key)


def _almost_required(item, key):
    if item is None:
        log.warning("No '%s' specified; Note this field will be required"
                    " for official builds." % key)


def _mk_prefix(name, tag, tarball):
    if tarball:
        if not tarball.endswith('.tar.gz'):
            raise SourceLineError("tarball must end with .tar.gz: '%s'" % tarball)
        prefix = tarball[:-len('.tar.gz')]
    else:
        tag = os.path.basename(tag)
        # strip 'v' prefix for numeric tags, and -release suffix if present
        # eg: 'v1.2.3-4', 'v1.2.3', '1.2.3-4', '1.2.3' all map to '1.2.3'
        tarball_version = re.match(r'(?:v(?=\d))?([^-]+)', tag).group(1)
        prefix = "%s-%s" % (name, tarball_version)
    return prefix


def fetch_github_source(repo, tag, hash=None, ops=None, **kw):
    m = re.match(r"([^\s/]+)/([^\s/]+?)(?:.git)?$", repo)
    if not m:
        raise SourceLineError("'repo' syntax for type=github must be owner/project")
    url = "https://github.com/" + repo
    return fetch_git_source(url, tag, hash, ops=ops, **kw)


def fetch_git_source(url, tag, hash=None, ops=None,
        name=None, spec=None, tarball=None, prefix=None, submodules=False,
        gomod=False):
    name = name or re.sub(r'\.git$', '', os.path.basename(url))
    (_almost_required if ops.nocheck else _required)(hash, 'hash')
    spec = ops.want_spec and ("rpm/%s.spec" % name if spec is None else spec)
    prefix = prefix and prefix.strip('/')
    prefix = prefix or _mk_prefix(name, tag, tarball)
    tarball = tarball and os.path.basename(tarball)
    tarball = tarball or prefix + ".tar.gz"

    with tempfile.TemporaryDirectory(dir=ops.destdir) as tempdir:
        with utils.chdir(tempdir):
            return git_archive_remote_ref(
                url, tag, hash, prefix, tarball, spec, submodules, ops,
                gomod=_gomod_dirs(gomod)
            )


def _is_true(value):
    """Interpret a true/false field from a .source line"""
    return bool(value) and str(value).lower() not in {"none", "false", "0"}


def _gomod_dirs(value) -> List[str]:
    """Interpret the gomod field of a .source line as a list of module
    directories relative to the top of the repo: [] for false, ["."] for
    true, else the comma-separated directories."""
    if not _is_true(value):
        return []
    if value is True or str(value).lower() in {"true", "yes", "1"}:
        return ["."]
    dirs = []
    for item in str(value).split(","):
        item = item.strip()
        if item.startswith("/"):
            raise SourceLineError("Invalid gomod directory: %r" % item)
        item = item.rstrip("/") or "."
        parts = item.split("/")
        if item.startswith("-") or any(part in ("", "..") for part in parts):
            raise SourceLineError("Invalid gomod directory: %r" % item)
        item = "/".join(part for part in parts if part != ".") or "."
        if item not in dirs:
            dirs.append(item)
    return dirs


def update_env(key, val):
    oldval = os.environ.get(key)
    if val is None:
        del os.environ[key]
    else:
        os.environ[key] = val
    return oldval


def checked_call2(*args, **kw):
    # combine output/stderr for failures, otherwise discard
    utils.checked_backtick(*args, err2out=True, **kw)


def unchecked_call2(*args, **kw):
    # discard output/stderr, return True if returncode == 0
    return utils.sbacktick(*args, err2out=True, **kw)[1] == 0


def git_archive_remote_ref(
        url: str, tag: str, hash: Optional[str], prefix: str, tarball: str,
        spec: Optional[str], submodules: bool, ops: FetchOptions,
        gomod: Sequence[str] = ()
):
    """
    Create a tarball from a git tag (or branch) using git archive, optionally with submodules.

    Args:
        url: the upstream URL of the git repo
        tag: the tag (or branch) to create the archive from
        hash: optional, the sha1 hash of the tag/branch, used for verification
        prefix: the directory prefix of the files in the created tarball
        tarball: the name of the created tarball
        spec: optional, the path to the spec file within the git repo
        submodules: boolean, set to true if we should fetch submodules after checking out the main repo
        ops: other options
        gomod: module directories ("." for the top) whose go.sum modules go in a second
            tarball; empty for none (True means ["."])

    Returns:
        The paths to the created tarball(s) and the spec file, if any.
    """
    log.info('Retrieving %s %s' % (url, tag))
    try:
        if tag == 'HEAD':
            checked_call2(['git', 'clone', url, '.'])
        else:
            checked_call2(['git', 'clone', '--branch', tag, url, '.'])
    except CalledProcessError as e:
        log.error("Failed to retrieve tag '%s' from repo '%s'" % (tag, url))
        raise CouldNotDownload(e)

    got_sha = utils.checked_backtick(['git', 'rev-parse', 'HEAD'])
    if hash or not ops.nocheck:
        check_git_hash(url, tag, hash, got_sha, ops.nocheck)

    dest_tar_gz = os.path.join(ops.destdir, tarball)
    dest_tar = dest_tar_gz[:-len('.gz')]
    # Create the initial tarball with the contents of the repo
    utils.checked_call([
        'git', 'archive', f'--prefix={prefix}/', f'--output={dest_tar}', got_sha
    ])

    goproxy_tar_gz = None
    if gomod is True:
        gomod = ["."]
    if gomod:
        goproxy_tar_gz = os.path.join(ops.destdir, prefix + "-goproxy.tar.gz")
        make_goproxy_tarball(got_sha, goproxy_tar_gz, ops, dirs=gomod)

    if _is_true(submodules):
        # We are asked for submodules. Pull all the submodules:
        utils.checked_call(['git', 'submodule', 'update', '--init', '--recursive'])
        # Create a tarball for each submodule, then append that tarball to the main tarball.
        # The following command will be run by git for each submodule --
        # $path and $sha1 will be substituted in by 'git submodule foreach'
        submodule_archive_command = (
            f'git archive --prefix={prefix}/$path/ --output=$sha1.tar HEAD && '
            f'tar --concatenate --file={dest_tar} $sha1.tar && '
            f'rm $sha1.tar'
        )
        utils.checked_call(['git', 'submodule', 'foreach', '--recursive', submodule_archive_command])

    # compress the result
    utils.checked_call(['gzip', '-fn', dest_tar])

    # if we were told there is a spec file, copy it out of the repo
    if spec:
        spec = try_get_spec(ops.destdir, got_sha, spec)

    return list(filter(None, [dest_tar_gz, goproxy_tar_gz, spec]))


# Go module proxy used by gomod=true.  Overridable for testing.
GOPROXY_URL = "https://proxy.golang.org"
GOPROXY_DOWNLOAD_THREADS = 8
GOPROXY_TIMEOUT = 120

# A module path or version as it may appear in go.sum.  Paths are checked
# again element by element in _check_go_sum_path(), because they become
# file paths in the goproxy tree.
_GO_PATH_RE = re.compile(r"^[A-Za-z0-9._~+/-]+$")
_GO_VERSION_RE = re.compile(r"^v[A-Za-z0-9._+-]+$")


def go_escape(s: str) -> str:
    """Case-encode a module path or version for the module proxy protocol:
    each upper-case letter becomes '!' followed by its lower-case form."""
    return re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), s)


def _check_go_sum_path(path, version):
    if not _GO_PATH_RE.match(path) or not _GO_VERSION_RE.match(version):
        raise SourceLineError("Invalid module in go.sum: %s %s" % (path, version))
    for elem in path.split("/"):
        if elem in ("", ".", ".."):
            raise SourceLineError("Invalid module in go.sum: %s %s" % (path, version))


def parse_go_sum(text: str):
    """Parse the contents of a go.sum file.

    Returns a sorted list of (path, version, mod_hash, zip_hash) tuples, one
    per module version.  mod_hash is the hash of the module's go.mod file and
    zip_hash the hash of its zip; zip_hash is None for modules whose go.mod
    is needed only to resolve the module graph.  golang.org/toolchain entries
    are skipped: the build uses the go installed in the buildroot.
    """
    mods = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        fields = line.split()
        if not fields:
            continue
        if len(fields) != 3:
            raise SourceLineError("Malformed go.sum line %d: %r" % (lineno, line))
        path, version, digest = fields
        is_mod = version.endswith("/go.mod")
        if is_mod:
            version = version[:-len("/go.mod")]
        _check_go_sum_path(path, version)
        if path == "golang.org/toolchain":
            continue
        entry = mods.setdefault((path, version), [None, None])
        entry[0 if is_mod else 1] = digest
    return sorted((path, version, hashes[0], hashes[1])
                  for (path, version), hashes in mods.items())


def go_dirhash(files) -> str:
    """Go's "h1:" hash (golang.org/x/mod/sumdb/dirhash.Hash1) of a set of
    files, given as (name, bytes) pairs."""
    summary = hashlib.sha256()
    for name, data in sorted(files, key=lambda f: f[0]):
        if "\n" in name:
            raise ValueError("file name contains a newline: %r" % name)
        summary.update(("%s  %s\n" % (hashlib.sha256(data).hexdigest(), name)).encode())
    return "h1:" + base64.b64encode(summary.digest()).decode()


def go_mod_hash(data: bytes) -> str:
    """The go.sum hash of a module's go.mod file"""
    return go_dirhash([("go.mod", data)])


def go_zip_hash(zip_path: str) -> str:
    """The go.sum hash of a module zip file"""
    with zipfile.ZipFile(zip_path) as zf:
        return go_dirhash((info.filename, zf.read(info)) for info in zf.infolist())


def _download_go_file(url, outfile):
    log.debug("Retrieving %s", url)
    try:
        handle = urllib.request.urlopen(url, timeout=GOPROXY_TIMEOUT)
    except (urllib.error.URLError, OSError) as err:
        raise CouldNotDownload("Unable to download %s: %s" % (url, err)) from err
    try:
        with handle, open(outfile, "wb") as desthandle:
            for chunk in chunked_read(handle):
                desthandle.write(chunk)
    except (urllib.error.URLError, OSError) as err:
        raise CouldNotDownload("Unable to download %s: %s" % (url, err)) from err


def _fetch_go_module(proxy, destdir, path, version, mod_hash, zip_hash, nocheck):
    """Download one module version into a goproxy tree rooted at destdir,
    checking each file against its go.sum hash."""
    rel = "%s/@v/%s" % (go_escape(path), go_escape(version))
    os.makedirs(os.path.join(destdir, os.path.dirname(rel)), exist_ok=True)
    mod_file = os.path.join(destdir, rel + ".mod")
    _download_go_file("%s/%s.mod" % (proxy, rel), mod_file)
    if mod_hash:
        with open(mod_file, "rb") as f:
            got = go_mod_hash(f.read())
        check_file_checksum(mod_file, mod_hash, got, nocheck, kind="go.sum hash")
    if zip_hash:
        zip_file = os.path.join(destdir, rel + ".zip")
        _download_go_file("%s/%s.zip" % (proxy, rel), zip_file)
        try:
            got = go_zip_hash(zip_file)
        except zipfile.BadZipFile as err:
            got = "unreadable zip (%s)" % err
        check_file_checksum(zip_file, zip_hash, got, nocheck, kind="go.sum hash")


def _deterministic_tar_gz(srcdir, arcname, outfile):
    """Write srcdir to outfile as a .tar.gz with the top directory arcname,
    with sorted entries and no timestamps or owners, so the same input
    gives the same bytes."""
    def tarinfo(fullpath, name):
        info = tarfile.TarInfo(name)
        info.mtime = 0
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        if os.path.isdir(fullpath):
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
        else:
            info.size = os.path.getsize(fullpath)
            info.mode = 0o644
        return info

    with open(outfile, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarinfo(srcdir, arcname))
        for dirpath, dirnames, filenames in os.walk(srcdir):
            dirnames.sort()
            reldir = os.path.relpath(dirpath, srcdir)
            for name in dirnames:
                tar.addfile(tarinfo(os.path.join(dirpath, name),
                                    os.path.normpath(os.path.join(arcname, reldir, name))))
            for name in sorted(filenames):
                fullpath = os.path.join(dirpath, name)
                with open(fullpath, "rb") as f:
                    tar.addfile(tarinfo(fullpath,
                                        os.path.normpath(os.path.join(arcname, reldir, name))),
                                f)


def _merge_go_sums(sums):
    """Merge parsed go.sum files (lists from parse_go_sum) into one sorted
    list.  A module version keeps every hash any of the files records for
    it; two different hashes for the same file are an error."""
    merged = {}
    for modules in sums:
        for path, version, mod_hash, zip_hash in modules:
            entry = merged.setdefault((path, version), [None, None])
            for i, digest in enumerate((mod_hash, zip_hash)):
                if digest is None:
                    continue
                if entry[i] is not None and entry[i] != digest:
                    raise SourceLineError("go.sum files disagree on the hash of %s %s%s"
                                          % (path, version, "/go.mod" if i == 0 else ""))
                entry[i] = digest
    return sorted((path, version, hashes[0], hashes[1])
                  for (path, version), hashes in merged.items())


def make_goproxy_tarball(tree_sha: str, outfile: str, ops: FetchOptions,
                         proxy: Optional[str] = None, dirs: Sequence[str] = (".",)):
    """Create a tarball of a Go module proxy holding every module in the
    go.sum files of the module directories dirs ("." is the top of the repo).

    Must be called from within the git checkout.  go.mod and go.sum are read
    from tree_sha, the commit that was verified against the 'hash' field.
    The tarball has the single top-level directory 'goproxy'.
    """
    proxy = (proxy or GOPROXY_URL).rstrip("/")
    sums = []
    for moddir in dirs:
        prefix = "" if moddir == "." else moddir + "/"
        _, rc = utils.sbacktick(["git", "cat-file", "-e", "%s:%sgo.mod" % (tree_sha, prefix)],
                                err2out=True)
        if rc:
            where = "at the top of the repo" if moddir == "." else "in %s" % moddir
            raise SourceLineError("gomod is set but there is no go.mod %s" % where)
        go_sum, rc = utils.sbacktick(["git", "show", "%s:%sgo.sum" % (tree_sha, prefix)],
                                     err2out=True)
        if rc == 0:
            sums.append(parse_go_sum(go_sum))
    modules = _merge_go_sums(sums)
    n_zips = sum(1 for m in modules if m[3])
    log.info("Retrieving %d Go modules (%d zips) from %s", len(modules), n_zips, proxy)

    with tempfile.TemporaryDirectory(dir=ops.destdir) as tempdir:
        tree = os.path.join(tempdir, "goproxy")
        os.mkdir(tree)
        with concurrent.futures.ThreadPoolExecutor(GOPROXY_DOWNLOAD_THREADS) as pool:
            futures = [pool.submit(_fetch_go_module, proxy, tree, *module, ops.nocheck)
                       for module in modules]
            for future in futures:
                future.result()  # re-raise the first failure
        _deterministic_tar_gz(tree, "goproxy", outfile)
    log.info("Wrote %s", outfile)
    return outfile


def try_get_spec(destdir, tree_sha, spec):
    dest_spec = os.path.join(destdir, os.path.basename(spec))
    spec_rev = '%s:%s' % (tree_sha, spec)
    _, rc = utils.sbacktick(['git', 'rev-parse', '-q', '--verify', spec_rev])
    if rc:
        log.debug("No spec file found under %s" % spec_rev)
        return None
    with open(dest_spec, "w") as specf:
        utils.checked_call(['git', 'show', spec_rev], stdout=specf)
    return dest_spec


def check_git_hash(url, tag, sha, got_sha, nocheck):
    efmt = "Hash mismatch for %s tag %s\n    expected: %s\n    actual:   %s"
    if sha != got_sha and deref_git_sha(sha) != deref_git_sha(got_sha):
        msg = efmt % (url, tag, sha, got_sha)
        if nocheck:
            log.warning(msg + "\n    (ignored)")
        else:
            raise ChecksumMismatch(msg)


def deref_git_sha(sha):
    """Return `sha`, or (if it's an annotated tag object) the hash of the
       commit it refers to."""
    cmd = ["git", "rev-parse", "-q", "--verify", sha + "^{}"]
    output, rc = utils.sbacktick(cmd)
    if rc:
        log.error("Git failed to parse rev: '%s'" % sha)
        return sha
    return output


def process_source_line(line, ops):
    args,kv = parse_source_line(line)

    handlers = dict(
        git    = fetch_git_source,
        github = fetch_github_source,
        cached = fetch_cached_source,
        uri    = fetch_uri_source,
    )
    explicit_type = kv.pop('type', None)
    meta_type = explicit_type or get_auto_source_type(*args, **kv)
    if meta_type in handlers:
        handler = handlers[meta_type]
        try:
            return handler(*args, ops=ops, **kv)
        except TypeError as e:
            fancy_source_error(meta_type, explicit_type, handler, args, kv, e)
    else:
        raise SourceLineError(
            "Unrecognized type '%s' (valid types are: %s)" % (meta_type, sorted(handlers))
        )


def get_auto_source_type(*args, **kw):
    if not args:
        raise SourceLineError("No type specified and no default arg provided")
    if args[0].endswith('.git'):
        raise SourceLineError("No automatic types allowed for git sources")
    if re.search(r'^\w+://', args[0]) or args[0].startswith('/'):
        return 'uri'
    else:
        return 'cached'


def parse_source_line(line):
    """Scan line and return positional_args, keyword_args"""
    kv, args = dual_filter(_iskv, map(_kvmatch, line.split()))
    return [ a[1] for a in args ], dict(kv)


def dual_filter(cond, seq):
    """filter `seq` on `cond`; return two lists: (matches, non_matches)"""
    pos,neg = [],[]
    for x in seq:
        (pos if cond(x) else neg).append(x)
    return pos,neg


def _kvmatch(arg):
    # return (key,val) if arg has form "key=val", otherwise (None, arg)
    return re.search(r'^(?:(\w+)=)?(.*)', arg).groups()

def _iskv(kv):
    # is the `kv` returned by _kvmatch a (key,val) pair?
    return kv[0] is not None


def fancy_source_error(meta_type, explicit_type, handler, args, kw, e):
    # A TypeError is thrown if, eg, a source line does not have all the
    # required fields for a given type, or if it has fields that the
    # type does not accept.
    #
    # Inspect the call signature for the fetch handler function, along
    # with the arguments provided, in order to provide the user with a
    # more helpful error message explaining what went wrong.

    xtype = "type" if explicit_type else "implicit type"
    log.error("Error processing source line of %s '%s'" % (xtype, meta_type))
    varnames = handler.__code__.co_varnames  # func vars, beginning with args
    fn_argcount = handler.__code__.co_argcount  # number of positional args
    minargs = fn_argcount - len(handler.__defaults__)  # number of required args
    reqargs = varnames[:minargs]     # names of required arguments
    maxargs = varnames.index('ops')  # max number of positional args we allow
    posargs = varnames[:maxargs]     # names of allowed positional args
    posargs_provided = posargs[:len(args)]  # names of positional args provided
    dupe_args = set(posargs_provided) & set(kw)  # find duplicate/missing args
    missing_args = set(reqargs) - set(posargs_provided) - set(kw.keys())

    if dupe_args or missing_args:
        for arg in missing_args:
            log.error("Missing required field: '%s'" % arg)

        for arg in dupe_args:
            log.error("No unnamed positional arguments allowed after"
                      " explicit '%s' named field" % arg)
    elif len(args) > maxargs:
        log.error("Provided too many positional arguments: %s" % ' '.join(args))
    else:
        log.error(e)
    raise SourceLineError("Invalid parameters for %s=%s source line" % (xtype,meta_type))


def process_dot_source(cache_prefix, sfilename, destdir, nocheck, want_spec):
    """Read a .source file, fetch any sources specified in it."""
    ops = FetchOptions(destdir=destdir, cache_prefix=cache_prefix,
                       nocheck=nocheck, want_spec=want_spec)

    utils.safe_makedirs(destdir)
    filenames = []
    for line in open(sfilename):
        # strip comments and leading/trailing whitespace
        line = re.sub(r'(^|\s)#.*', '', line).strip()
        if line:
            try:
                filenames += process_source_line(line, ops)
            except Error as e:
                log.error("Error processing source line: '%s'" % line)
                raise

    return filenames


def full_extract(unpacked_dir, archives_downloaded, destdir):
    """Extract downloaded archives plus archives inside downloaded SRPMs"""
    archives_in_srpm = []
    if os.path.isdir(unpacked_dir):
        for fname in glob.glob(os.path.join(unpacked_dir, '*')):
            if os.path.isfile(fname):
                archives_in_srpm.append(os.path.abspath(fname))
    utils.safe_makedirs(destdir)
    utils.pushd(destdir)
    for fname in archives_downloaded + archives_in_srpm:
        log.info("Extracting " + fname)
        utils.super_unpack(fname)
    utils.popd()
    log.info('Extracted files to ' + destdir)


def extract_srpms(srpms_downloaded, destdir):
    """Extract SRPMs to destdir"""
    abs_srpms_downloaded = [os.path.abspath(x) for x in srpms_downloaded]
    utils.safe_makedirs(destdir)
    utils.pushd(destdir)
    for srpm in abs_srpms_downloaded:
        log.info("Unpacking SRPM " + srpm)
        utils.super_unpack(srpm)
    utils.popd()


def copy_with_filter(files_list, destdir):
    """Copy files in files_list to destdir, skipping backup files and
    directories.

    """
    for fname in files_list:
        base = os.path.basename(fname)
        if (base in [C.WD_RESULTS,
                     C.WD_PREBUILD,
                     C.WD_UNPACKED,
                     C.WD_UNPACKED_TARBALL] or
                base.endswith('~') or
                base.endswith('.bak') or
                os.path.isdir(fname)):
            log.debug("Skipping file " + fname)
        else:
            log.debug("Copying file " + fname)
            shutil.copy(fname, destdir)


def fetch(package_dir,
          destdir=None,
          cache_prefix=None,
          unpacked_dir=None,
          want_full_extract=False,
          unpacked_tarball_dir=None,
          nocheck=False,
          want_spec=True):
    """Process *.source files in upstream/ directory, downloading upstream
    sources mentioned in them from the software cache. Unpack SRPMs if
    there are any. Override upstream files with those in the osg/
    directory. Return the path to the downloaded spec file.

    """
    if destdir is None:
        destdir = package_dir
    if unpacked_dir is None:
        unpacked_dir = destdir
    if unpacked_tarball_dir is None:
        unpacked_tarball_dir = destdir

    abs_package_dir = os.path.abspath(package_dir)

    upstream_dir = os.path.join(abs_package_dir, 'upstream')
    osg_dir = os.path.join(abs_package_dir, 'osg')

    # Process upstream/*.source files
    dot_sources = glob.glob(os.path.join(upstream_dir, '*.source'))
    downloaded = []
    for src in dot_sources:
        log.debug('Processing .source file %s', src)
        for fname in process_dot_source(cache_prefix, src, destdir, nocheck,
                                                                    want_spec):
            downloaded.append(os.path.abspath(fname))

    # Process downloaded SRPMs
    srpms = fnmatch.filter(downloaded, '*.src.rpm')
    if srpms:
        extract_srpms(srpms, unpacked_dir)
    if unpacked_dir != destdir:
        for f in glob.glob(os.path.join(unpacked_dir, '*')):
            log.debug('Copying unpacked file ' + f)
            shutil.copy(f, destdir)

    # Copy non *.source files in upstream
    other_sources = [x for x in glob.glob(os.path.join(upstream_dir, '*'))
                     if (not fnmatch.fnmatch(x, '*.source')
                         and os.path.isfile(x))]
    copy_with_filter(other_sources, destdir)

    # Extract any archives we downloaded plus any archives in the SRPM
    if want_full_extract:
        full_extract(unpacked_dir, downloaded, unpacked_tarball_dir)

    # Override downloaded files with what's in osg/
    copy_with_filter(glob.glob(os.path.join(osg_dir, '*')),
                     destdir)

    # Return list of spec files
    spec_glob = os.path.join(destdir, '*.spec')
    spec_filenames = glob.glob(spec_glob)
    if not spec_filenames:
        raise GlobNotFoundError(spec_glob)
    if len(spec_filenames) > 1:
        raise Error("Multiple spec files found:\n\t" + "\n\t".join(spec_filenames))

    return spec_filenames[0]
# end of fetch


if __name__ == '__main__':
    nocheck = False
    package_dirs = []
    if len(sys.argv) < 2:
        package_dirs = ["."]
    else:
        for arg in sys.argv[1:]:
            if arg == "--nocheck":
                nocheck = True
            elif arg == "--quiet":
                log.setLevel(logging.ERROR)
            elif arg == "--debug":
                log.setLevel(logging.DEBUG)
            else:
                package_dirs.append(arg)
    try:
        for package_dir in package_dirs:
            fetch(os.path.abspath(package_dir), nocheck=nocheck)
    except Error as e:
        print("Error: %s" % e, file=sys.stderr)
        sys.exit(1)

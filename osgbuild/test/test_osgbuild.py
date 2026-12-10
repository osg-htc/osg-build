#!/usr/bin/env python3
"""integration tests for the osg-build tasks
"""
# pylint: disable=C0103,R0904,W0614,C0111

import re
import os
import shutil
from os.path import join as opj
import sys
import tarfile
import unittest
import zipfile
from unittest import mock
from unittest import makeSuite, TestCase

import osgbuild.constants as C
from osgbuild import fetch_sources, git, srpm
from osgbuild.test.common import OSG_36, regex_in_list, go_to_temp_dir, common_setUp, \
    backtick_osg_build, checked_osg_build
from osgbuild.utils import (
    checked_backtick,
    checked_call,
    CalledProcessError,
    errprintf,
    unslurp)


class TestLint(TestCase):
    """Tests for 'lint' task"""

    # A spec that lints clean under rpmlint 1.x (EL8, EL9) and 2.x (EL10)
    SPEC = """\
Name:           lintme
Version:        1.0
Release:        1%{?dist}
Summary:        Test package for the osg-build lint task
License:        Apache-2.0
URL:            https://github.com/osg-htc/osg-build
BuildArch:      noarch

%description
Test package for the osg-build lint task.

%prep

%build

%install
mkdir -p %{buildroot}%{_datadir}/lintme
echo hello > %{buildroot}%{_datadir}/lintme/hello

%files
%{_datadir}/lintme

%changelog
* Wed Dec 09 2026 OSG Software <help@osg-htc.org> - 1.0-1
- Initial package
"""

    def setUp(self):
        self.pkg_dir = opj(go_to_temp_dir(), "lintme")
        os.makedirs(opj(self.pkg_dir, "osg"))
        unslurp(opj(self.pkg_dir, "osg", "lintme.spec"), self.SPEC)

    def test_lint(self):
        out = backtick_osg_build(["lint", self.pkg_dir])
        try:
            self.assertRegex(
                out,
                re.escape("1 packages and 0 specfiles checked"),
                "unexpected number of packages checked")
            self.assertRegex(
                out,
                re.escape("rpmlint ok for lintme"),
                "rpmlint not ok for lintme")
        except:
            errprintf("Problems found. Output:\n%s", out)
            raise


class TestRpmbuild(TestCase):
    """Tests for 'rpmbuild' task"""

    def setUp(self):
        self.pkg_dir = common_setUp(opj(OSG_36, "osg-xrootd"),
                                    "{2023-07-21}")

    def test_rpmbuild(self):
        out = backtick_osg_build(["rpmbuild", self.pkg_dir])
        try:
            self.assertRegex(
                out,
                r'(?ms)The following RPM[(]s[)] have been created:\n',
                "rpm created message not found")
        except:
            errprintf("Problems found. Output:\n%s", out)
            raise


class TestPrebuild(TestCase):
    """Tests for 'prebuild' task"""

    def test_prebuild(self):
        pkg_dir = common_setUp(opj(OSG_36, "xrootd"),
                               "{2023-07-21}")
        checked_osg_build(["prebuild", pkg_dir])
        upstream_contents = os.listdir(opj(pkg_dir, C.WD_UNPACKED))
        final_contents = os.listdir(opj(pkg_dir, C.WD_PREBUILD))

        self.assertTrue(
            "xrootd.spec" in upstream_contents,
            "spec file not in upstream contents")
        self.assertTrue(
            "xrootd.tar.gz" in upstream_contents,
            "source tarball not in upstream contents")
        self.assertTrue(
            "xrootd.spec" in final_contents,
            "spec file not in final contents")
        self.assertTrue(
            "1868-env-hostname-override.patch" in final_contents,
            "osg patch not in final contents")
        self.assertTrue(
            regex_in_list(r"xrootd-5[.]6[.]1-1[.]1[.]osg[.]el\d+[.]src[.]rpm", final_contents),
            "srpm not successfully built")

    def test_prebuild_osgonly(self):
        pkg_osgonly_dir = common_setUp(opj(OSG_36, "osg-xrootd"),
                                       "{2023-07-21}")
        checked_osg_build(["prebuild", pkg_osgonly_dir])
        final_contents = os.listdir(opj(pkg_osgonly_dir, C.WD_PREBUILD))

        self.assertTrue(
            regex_in_list(
                r"osg-xrootd-3[.]6-20[.]osg[.]el\d+[.]src[.]rpm",
                final_contents),
            "srpm not successfully built")

    def test_prebuild_passthrough(self):
        pkg_passthrough_dir = common_setUp(opj(OSG_36, "htgettoken"),
                                           "{2023-07-21}")
        checked_osg_build(["prebuild", pkg_passthrough_dir])
        final_contents = os.listdir(opj(pkg_passthrough_dir, C.WD_PREBUILD))

        self.assertTrue(
            regex_in_list(
                r"htgettoken-1[.]18-1[.]osg[.]el\d+[.]src[.]rpm",
                final_contents),
            "srpm not successfully built")

    def test_prebuild_full_extract(self):
        pkg_dir = common_setUp(opj(OSG_36, "xrootd-multiuser"),
                               "{2023-07-21}")
        out = backtick_osg_build(["prebuild", "--full-extract", pkg_dir])
        ut_contents = os.listdir(opj(pkg_dir, C.WD_UNPACKED_TARBALL))
        tarball_contents = os.listdir(opj(pkg_dir, C.WD_UNPACKED_TARBALL,
                                           "xrootd-multiuser-2.1.3"))

        self.assertNotRegex(
            out,
            re.escape("cpio: premature end of archive"),
            "file unreadable by cpio")
        self.assertTrue(
            "README.md" in tarball_contents,
            "expected file not in unpacked sources")
# end of TestPrebuild


class TestPrepare(TestCase):
    """Tests for 'prepare' task"""

    def setUp(self):
        self.pkg_dir = common_setUp(opj(OSG_36, "xrootd-multiuser"),
                                    "{2023-07-21}")

    def test_prepare(self):
        checked_osg_build(["prepare", self.pkg_dir])
        srcdir = opj(self.pkg_dir, C.WD_RESULTS, "BUILD", "xrootd-multiuser-2.1.3")
        self.assertTrue(os.path.exists(srcdir), "SRPM not unpacked")
        try:
            checked_call(["grep", "-Fq", "ThreadSetgroups(0, nullptr)", opj(srcdir, "src/UserSentry.hh")])
        except CalledProcessError:
            self.fail("Patches not applied")


class TestFetch(TestCase):
    """Tests for fetch-sources"""
    @staticmethod
    def fetch_sources(pdir, nocheck=False):
        cmd = [sys.executable, "-m", "osgbuild.fetch_sources", pdir]
        if nocheck:
            cmd += ["--nocheck", "--quiet"]
        checked_call(cmd)
        return os.listdir(pdir)

    def test_cache_fetch(self):
        common_setUp(opj(OSG_36, "xrootd"), "{2023-07-21}")
        contents = self.fetch_sources("xrootd")

        self.assertTrue(
            "xrootd.spec" in contents,
            "spec file not found")
        self.assertTrue(
            "xrootd.tar.gz" in contents,
            "source tarball not found")
        head_out = checked_backtick(
            ["head", "-n", "1", "xrootd/xrootd.spec"])
        self.assertRegex(
            head_out,
            r"# OSG additions",
            "Spec file not overridden")

    def test_git_fetch(self):
        common_setUp(opj(OSG_36, "xrootd-multiuser"), "{2023-07-21}")
        contents = self.fetch_sources("xrootd-multiuser")

        self.assertTrue(
            "xrootd-multiuser.spec" in contents,
            "spec file not found")
        self.assertTrue(
            "xrootd-multiuser-2.1.3.tar.gz" in contents,
            "source tarball not found")

    def test_git_fetch_with_release(self):
        go_to_temp_dir()
        os.mkdir("upstream")
        unslurp("upstream/github.source",
                "type=git url=https://github.com/opensciencegrid/cvmfs-config-osg.git tag=v2.1-2 hash=5ea1914b621cef204879ec1cc55e0216e3812785")
        contents = self.fetch_sources(".")

        self.assertFalse("cvmfs-config-osg-2.1-2.tar.gz" in contents, "source tarball has incorrect name")
        self.assertTrue("cvmfs-config-osg-2.1.tar.gz" in contents, "source tarball not found")

    def test_github_fetch_with_release(self):
        go_to_temp_dir()
        os.mkdir("upstream")
        unslurp("upstream/github.source",
                "type=github repo=opensciencegrid/cvmfs-config-osg tag=v2.1-2 hash=5ea1914b621cef204879ec1cc55e0216e3812785")
        contents = self.fetch_sources(".")

        self.assertFalse("cvmfs-config-osg-2.1-2.tar.gz" in contents, "source tarball has incorrect name")
        self.assertTrue("cvmfs-config-osg-2.1.tar.gz" in contents, "source tarball not found")

    def test_github_fetch_with_tarball(self):
        go_to_temp_dir()
        tarball = "tarfile.tar.gz"
        hash = "5ea1914b621cef204879ec1cc55e0216e3812785"
        os.mkdir("upstream")
        unslurp("upstream/github.source",
                "type=github repo=opensciencegrid/cvmfs-config-osg tag=v2.1-2 tarball=%s hash=%s"
                % (tarball, hash))
        contents = self.fetch_sources(".")

        self.assertTrue(tarball in contents, "source tarball not found")

        tarfh = tarfile.open(tarball, "r")
        try:
            try:
                tardir = tarfh.getmember("tarfile")
            except KeyError:
                self.fail("directory not found in tarball")
            self.assertTrue(tardir.isdir(), "directory not a directory in tarball")
        finally:
            tarfh.close()
        tarhash = checked_backtick("gunzip -c %s | git get-tar-commit-id" % tarball, shell=True)
        self.assertEqual(hash, tarhash, "source tarball has wrong hash")

    def test_github_fetch_wrong_hash(self):
        go_to_temp_dir()
        os.mkdir("upstream")
        unslurp("upstream/github.source",
                "type=github repo=opensciencegrid/cvmfs-config-osg tag=v2.1-2 hash=0000000000000000000000000000000000000000")
        self.assertRaises(CalledProcessError, self.fetch_sources, ".", nocheck=False)
        contents = self.fetch_sources(".", nocheck=True)

        self.assertTrue("cvmfs-config-osg-2.1.tar.gz" in contents, "source tarball not found")

    def test_osgbuild_prebuild_fetch_wrong_hash(self):
        go_to_temp_dir()
        os.mkdir("upstream")
        unslurp("upstream/github.source",
                "type=github repo=opensciencegrid/cvmfs-config-osg tag=v2.1 hash=0000000000000000000000000000000000000000")
        checked_osg_build(["prebuild"])
        contents = os.listdir(C.WD_PREBUILD)

        self.assertTrue(
            regex_in_list(
                r"cvmfs-config-osg-2[.]1-1[.]osg[.]el\d+[.]src[.]rpm",
                contents),
            "srpm not successfully built")

    def test_github_fetch_gomod(self):
        go_to_temp_dir()
        os.mkdir("upstream")
        unslurp("upstream/github.source",
                "type=github repo=spf13/cobra tag=v1.8.0 hash=a0a6ae020bb3899ff0276067863e50523f897370 gomod_dirs=.")
        os.mkdir("osg")
        unslurp("osg/cobra.spec", "Name: cobra\n")  # fetch requires a spec; cobra has none
        contents = self.fetch_sources(".")

        self.assertIn("cobra-1.8.0.tar.gz", contents, "source tarball not found")
        self.assertIn("cobra-1.8.0-goproxy.tar.gz", contents, "goproxy tarball not found")
        with tarfile.open("cobra-1.8.0-goproxy.tar.gz", "r") as tarfh:
            names = set(tarfh.getnames())
        for name in ("goproxy/github.com/spf13/pflag/@v/v1.0.5.mod",
                     "goproxy/github.com/spf13/pflag/@v/v1.0.5.zip",
                     "goproxy/github.com/cpuguy83/go-md2man/v2/@v/v2.0.3.zip",
                     "goproxy/gopkg.in/yaml.v3/@v/v3.0.1.zip"):
            self.assertIn(name, names)

        if not shutil.which("go"):
            return
        # Build offline, the way a spec file would in Koji.
        checked_call(["tar", "-xzf", "cobra-1.8.0.tar.gz"])
        checked_call(["tar", "-xzf", "cobra-1.8.0-goproxy.tar.gz", "-C", "cobra-1.8.0"])
        srcdir = os.path.abspath("cobra-1.8.0")
        env = dict(os.environ,
                   GOPROXY="file://" + opj(srcdir, "goproxy"),
                   GOSUMDB="off",
                   GOTOOLCHAIN="local",
                   GOFLAGS="-mod=readonly -modcacherw",
                   GOMODCACHE=opj(srcdir, ".gomodcache"),
                   GOCACHE=opj(srcdir, ".gocache"),
                   HTTP_PROXY="http://127.0.0.1:9",
                   HTTPS_PROXY="http://127.0.0.1:9")
        checked_call(["go", "build", "./..."], cwd=srcdir, env=env)


class TestGoMod(TestCase):
    """Tests for gomod_dirs that need no network: a local git repo and a
    file:// module proxy"""

    LIB = "example.com/Upper/lib"
    LIB_VERSION = "v1.2.3"
    GRAPH_ONLY = "example.com/graphonly"

    def setUp(self):
        self.workdir = go_to_temp_dir()
        self.proxy = opj(self.workdir, "proxy")
        self.repo = opj(self.workdir, "repo")

        # A module needed for the build (go.mod + zip) and one needed only
        # to resolve the module graph (go.mod only)
        lib_dir = opj(self.proxy, "example.com", "!upper", "lib", "@v")
        os.makedirs(lib_dir)
        lib_mod = b"module example.com/Upper/lib\n\ngo 1.21\n"
        self.lib_zip = opj(lib_dir, self.LIB_VERSION + ".zip")
        with open(opj(lib_dir, self.LIB_VERSION + ".mod"), "wb") as f:
            f.write(lib_mod)
        prefix = "%s@%s/" % (self.LIB, self.LIB_VERSION)
        with zipfile.ZipFile(self.lib_zip, "w") as zf:
            zf.writestr(prefix + "go.mod", lib_mod)
            zf.writestr(prefix + "lib.go", "package lib\n")
        graph_dir = opj(self.proxy, "example.com", "graphonly", "@v")
        os.makedirs(graph_dir)
        graph_mod = b"module example.com/graphonly\n"
        with open(opj(graph_dir, "v0.1.0.mod"), "wb") as f:
            f.write(graph_mod)

        go_sum = "".join([
            "%s %s %s\n" % (self.LIB, self.LIB_VERSION, fetch_sources.go_zip_hash(self.lib_zip)),
            "%s %s/go.mod %s\n" % (self.LIB, self.LIB_VERSION, fetch_sources.go_mod_hash(lib_mod)),
            "%s v0.1.0/go.mod %s\n" % (self.GRAPH_ONLY, fetch_sources.go_mod_hash(graph_mod)),
            # never fetched: the build uses the buildroot's go
            "golang.org/toolchain v0.0.1-go1.22.0.linux-amd64 h1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n",
        ])
        os.mkdir(self.repo)
        unslurp(opj(self.repo, "go.mod"),
                "module example.com/app\n\ngo 1.21\n\nrequire %s %s\n" % (self.LIB, self.LIB_VERSION))
        unslurp(opj(self.repo, "go.sum"), go_sum)
        self.sha = self._commit_and_tag()

        self.patcher = mock.patch.object(fetch_sources, "GOPROXY_URL", "file://" + self.proxy)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def _git(self, *args):
        return checked_backtick(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.com",
             "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"] + list(args),
            cwd=self.repo)

    def _commit_and_tag(self):
        self._git("init", "-q")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "test")
        self._git("tag", "-f", "v1.0.0")
        return self._git("rev-parse", "HEAD")

    def _fetch(self, destdir, nocheck=False):
        ops = fetch_sources.FetchOptions(destdir=opj(self.workdir, destdir), cache_prefix=None,
                                         nocheck=nocheck, want_spec=False)
        os.makedirs(ops.destdir, exist_ok=True)
        line = "type=git url=%s tag=v1.0.0 hash=%s gomod_dirs=." % (self.repo, self.sha)
        return fetch_sources.process_source_line(line, ops)

    def test_goproxy_tarball(self):
        files = self._fetch("out")
        self.assertEqual([os.path.basename(f) for f in files],
                         ["repo-1.0.0.tar.gz", "repo-1.0.0-goproxy.tar.gz"])
        with tarfile.open(files[1], "r") as tarfh:
            names = sorted(tarfh.getnames())
        self.assertEqual(names, [
            "goproxy",
            "goproxy/example.com",
            "goproxy/example.com/!upper",
            "goproxy/example.com/!upper/lib",
            "goproxy/example.com/!upper/lib/@v",
            "goproxy/example.com/!upper/lib/@v/v1.2.3.mod",
            "goproxy/example.com/!upper/lib/@v/v1.2.3.zip",
            "goproxy/example.com/graphonly",
            "goproxy/example.com/graphonly/@v",
            "goproxy/example.com/graphonly/@v/v0.1.0.mod",
        ])

    def test_goproxy_tarball_is_reproducible(self):
        first = self._fetch("out1")[1]
        second = self._fetch("out2")[1]
        with open(first, "rb") as f1, open(second, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())

    def test_without_gomod_no_goproxy_tarball(self):
        ops = fetch_sources.FetchOptions(destdir=opj(self.workdir, "out"), cache_prefix=None,
                                         nocheck=False, want_spec=False)
        os.makedirs(ops.destdir)
        files = fetch_sources.process_source_line(
            "type=git url=%s tag=v1.0.0 hash=%s" % (self.repo, self.sha), ops)
        self.assertEqual([os.path.basename(f) for f in files], ["repo-1.0.0.tar.gz"])

    def test_gomod_is_not_a_field(self):
        self.assertRaises(fetch_sources.SourceLineError, self._fetch_gomod, "out", "true",
                          field="gomod")

    def test_tampered_zip(self):
        with zipfile.ZipFile(self.lib_zip, "a") as zf:
            zf.writestr("%s@%s/extra.go" % (self.LIB, self.LIB_VERSION), "package lib\n")
        self.assertRaises(fetch_sources.ChecksumMismatch, self._fetch, "out")
        # nocheck downgrades the mismatch to a warning, as for sha1sum
        self.assertEqual(len(self._fetch("out-nocheck", nocheck=True)), 2)

    def test_missing_module(self):
        os.unlink(self.lib_zip)
        self.assertRaises(fetch_sources.CouldNotDownload, self._fetch, "out")

    def test_no_go_mod(self):
        self._git("rm", "-q", "go.mod")
        self.sha = self._commit_and_tag()
        self.assertRaises(fetch_sources.SourceLineError, self._fetch, "out")

    def test_no_go_sum(self):
        self._git("rm", "-q", "go.sum")
        self.sha = self._commit_and_tag()
        with tarfile.open(self._fetch("out")[1], "r") as tarfh:
            self.assertEqual(tarfh.getnames(), ["goproxy"])

    def test_go_mod_hash(self):
        # github.com/spf13/pflag v1.0.5/go.mod, as recorded in go.sum files
        self.assertEqual(
            fetch_sources.go_mod_hash(b"module github.com/spf13/pflag\n\ngo 1.12\n"),
            "h1:McXfInJRrz4CZXVZOBLb0bTZqETkiAhM9Iw0y3An2Bg=")

    def test_go_escape(self):
        self.assertEqual(fetch_sources.go_escape("github.com/BurntSushi/toml"),
                         "github.com/!burnt!sushi/toml")

    def _add_submodule(self, go_sum):
        """Commit a second module, sub/, whose go.sum is go_sum"""
        os.mkdir(opj(self.repo, "sub"))
        unslurp(opj(self.repo, "sub", "go.mod"), "module example.com/app/sub\n\ngo 1.21\n")
        unslurp(opj(self.repo, "sub", "go.sum"), go_sum)
        self.sha = self._commit_and_tag()

    def _fetch_gomod(self, destdir, gomod_dirs, field="gomod_dirs"):
        ops = fetch_sources.FetchOptions(destdir=opj(self.workdir, destdir), cache_prefix=None,
                                         nocheck=False, want_spec=False)
        os.makedirs(ops.destdir, exist_ok=True)
        line = "type=git url=%s tag=v1.0.0 hash=%s %s=%s" % (self.repo, self.sha, field, gomod_dirs)
        return fetch_sources.process_source_line(line, ops)

    def _proxy_files(self, tarball):
        with tarfile.open(tarball, "r") as tarfh:
            return sorted(n for n in tarfh.getnames() if n.endswith((".mod", ".zip")))

    def test_gomod_subdirs_union(self):
        # sub/ needs only the graph-only module; "." only lib
        graph_mod = b"module example.com/graphonly\n"
        self._add_submodule("%s v0.1.0/go.mod %s\n"
                            % (self.GRAPH_ONLY, fetch_sources.go_mod_hash(graph_mod)))
        lib_mod = b"module example.com/Upper/lib\n\ngo 1.21\n"
        unslurp(opj(self.repo, "go.sum"),
                "%s %s %s\n%s %s/go.mod %s\n" % (
                    self.LIB, self.LIB_VERSION, fetch_sources.go_zip_hash(self.lib_zip),
                    self.LIB, self.LIB_VERSION, fetch_sources.go_mod_hash(lib_mod)))
        self.sha = self._commit_and_tag()
        lib = "goproxy/example.com/!upper/lib/@v/v1.2.3."
        graph = "goproxy/example.com/graphonly/@v/v0.1.0.mod"
        self.assertEqual(self._proxy_files(self._fetch_gomod("top", ".")[1]),
                         [lib + "mod", lib + "zip"])
        self.assertEqual(self._proxy_files(self._fetch_gomod("sub", "sub")[1]), [graph])
        self.assertEqual(self._proxy_files(self._fetch_gomod("both", "./,sub/")[1]),
                         [lib + "mod", lib + "zip", graph])

    def test_gomod_subdirs_disagree(self):
        self._add_submodule("%s %s/go.mod h1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                            % (self.LIB, self.LIB_VERSION))
        self.assertRaises(fetch_sources.SourceLineError, self._fetch_gomod, "out", ".,sub")

    def test_gomod_subdir_without_go_mod(self):
        self.assertRaises(fetch_sources.SourceLineError, self._fetch_gomod, "out", ".,missing")

    def test_gomod_dirs(self):
        dirs = fetch_sources._gomod_dirs
        self.assertEqual(dirs(None), [])
        self.assertEqual(dirs("."), ["."])
        self.assertEqual(dirs("webapi"), ["webapi"])
        self.assertEqual(dirs(" ., a/b/ ,./c,a/b"), [".", "a/b", "c"])
        for bad in ("", " ", "../x", "/abs", "a/../b", "a//b", "-x"):
            self.assertRaises(fetch_sources.SourceLineError, dirs, bad)

    def test_parse_go_sum_rejects_bad_paths(self):
        for line in ("example.com/../../etc v1.0.0 h1:x=",
                     "/abs/path v1.0.0 h1:x=",
                     "example.com/x ../v1.0.0 h1:x=",
                     "example.com/x v1.0.0"):
            self.assertRaises(fetch_sources.SourceLineError, fetch_sources.parse_go_sum, line)


class TestMisc(TestCase):
    """Other tests"""

    def test_constants(self):
        self.assertIn(C.FALLBACK_DVER, C.DVERS)
        for _d in C.DEFAULT_DVERS:
            self.assertIn(_d, C.DVERS)
        for _ds in C.DEFAULT_DVERS_BY_REPO.values():
            for _d in _ds:
                self.assertIn(_d, C.DVERS)
                assert _d in C.DVERS

    def test_rpmbuild_defines(self):
        buildopts_el = dict()
        build_el = dict()
        defines_el = dict()
        for dver in ['el8', 'el7']:
            rhel = dver[2:]
            buildopts_el[dver] = C.DEFAULT_BUILDOPTS_COMMON.copy()
            buildopts_el[dver]['redhat_release'] = dver
            buildopts_el[dver].update(C.DEFAULT_BUILDOPTS_BY_DVER[dver])
            build_el[dver] = srpm.SRPMBuild(".", buildopts_el[dver], None, None)
            defines_el[dver] = build_el[dver].get_rpmbuild_defines(True)
            self.assertTrue("--define=rhel %s" % rhel in defines_el[dver],
                            "%%rhel not set correctly for %s build" % dver)

        self.assertTrue('--define=el8 0' in defines_el['el7'],
                        "%el8 not unset for el7 build")
        self.assertTrue('--define=el7 1' in defines_el['el7'],
                        "%el7 not set for el7 build")

        self.assertTrue('--define=el8 1' in defines_el['el8'],
                        "%el8 not set for el8 build")
        self.assertTrue('--define=el7 0' in defines_el['el8'],
                        "%el7 not unset for el8 build")

    def test_known_remote_in_partial_clone(self):
        # `git clone --filter=blob:none` marks the promisor remote's lines
        remotes = ("fork\thttps://github.com/someone/software-packaging.git (fetch)\n"
                   "fork\thttps://github.com/someone/software-packaging.git (push)\n"
                   "origin\thttps://github.com/osg-htc/software-packaging.git (fetch) [blob:none]\n"
                   "origin\thttps://github.com/osg-htc/software-packaging.git (push)\n")
        with mock.patch.object(git, "run_git_cmd", return_value=(remotes, 0)):
            self.assertEqual(git.get_known_remote("."),
                             ("origin", "https://github.com/osg-htc/software-packaging.git"))
            self.assertEqual(git.get_fetch_url(".", "origin"),
                             "https://github.com/osg-htc/software-packaging.git")

    def test_version(self):
        try:
            _ = backtick_osg_build(["--version"])
        except (CalledProcessError, OSError):
            self.fail("osg-build --version failed")


short_test_cases = (TestLint, TestRpmbuild, TestPrebuild, TestPrepare, TestFetch, TestGoMod, TestMisc)
TestSuiteShort = unittest.TestSuite()
TestSuiteShort.addTests([makeSuite(t) for t in short_test_cases])
TestSuiteAll = TestSuiteShort  # backward compat

if __name__ == '__main__':
    try:
        import osgbuild.main
        errprintf("testing %s", osgbuild.main)
        unittest.main()
    except CalledProcessError as e:
        errprintf("output: %s", e.output)
        raise

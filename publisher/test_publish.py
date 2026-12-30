from contextlib import ExitStack
import copy
import hashlib
from io import BytesIO
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import publish
import wait


class Fixtures(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.work = self.root / "work"
        self.files = self.root / "fixtures"
        self.files.mkdir()
        self.repository = "house-of-vanity/dk2b"
        self.projects, self.templates = publish.registry()

    def release(self, tag="v0.1.0-rc1", release_id=1, repository=None, epoch=0):
        repository = repository or self.repository
        needed = publish.requirements(repository, tag, self.projects[repository], self.templates[repository])
        result = {"id": release_id, "tag_name": tag, "draft": False,
                  "published_at": f"2026-01-{release_id:02d}T00:00:00Z", "assets": []}
        for name, spec in needed.items():
            path = self.files / name
            if spec["format"] == "winget":
                path.write_bytes(b"MZ fixture installer " + tag.encode())
            else:
                version = publish.variables(tag, self.projects[repository])["arch_version"] + "-1"
                if epoch:
                    version = f"{epoch}:{version}"
                info = f'pkgname = {spec["package"]}\npkgver = {version}\narch = {spec["architecture"]}\n'.encode()
                with tarfile.open(path, "w:gz") as archive:
                    member = tarfile.TarInfo(".PKGINFO")
                    member.size = len(info)
                    archive.addfile(member, BytesIO(info))
                    evil = tarfile.TarInfo("../SHOULD_NOT_EXTRACT")
                    evil.size = 0
                    archive.addfile(evil, BytesIO())
            result["assets"].append({"name": name, "state": "uploaded", "size": path.stat().st_size,
                                     "digest": "sha256:" + publish.catalog.digest(path),
                                     "browser_download_url": f"https://github.com/{repository}/releases/download/{tag}/{name}"})
        return result

    def mocks(self, releases, inventory=None):
        stack = ExitStack()
        stack.enter_context(patch.object(publish, "releases", return_value=releases))
        stack.enter_context(patch.object(publish.catalog, "inventory", return_value=inventory or {}))
        def download(url, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.files / url.rsplit("/", 1)[-1], target)
        stack.enter_context(patch.object(publish.catalog, "download", side_effect=download))
        return stack

    def receipt(self, release):
        return {"schema": 1, "repository": self.repository, "tag": release["tag_name"], "release_id": release["id"],
                "assets": {a["name"]: {"sha256": a["digest"][7:], "size": a["size"]} for a in release["assets"]},
                "formats": {"pacman": {"status": "verified", "files": ["dk2b.pkg.tar.zst"]},
                            "winget": {"status": "verified", "package": "Hexor.Dk2b", "version": release["tag_name"][1:]}}}


class LegacyFixtures(Fixtures):
    """The historical combined dk2b registry entry remains a test fixture;
    production dk2b no longer requires or publishes Arch packages."""
    def setUp(self):
        super().setUp()
        self.projects[self.repository] = {
            "pacman_repository": "hexor-pacman",
            "pacman_testing_repository": "hexor-pacman-rc",
            "pacman": [{"asset": "dk2b-{arch_version}-1-x86_64.pkg.tar.zst",
                        "package": "dk2b", "architecture": "x86_64"}],
        }
        registry = patch.object(publish, "registry", return_value=(self.projects, self.templates))
        registry.start()
        self.addCleanup(registry.stop)


class PublisherTests(LegacyFixtures):
    def test_installer_transition_preserves_published_portable_release(self):
        template = self.templates[self.repository]
        old = publish.catalog.version_template(template, "v0.1.0-rc1")
        new = publish.catalog.version_template(template, "v0.1.0-rc2")
        self.assertEqual(old["InstallerType"], "portable")
        self.assertNotIn("Scope", old)
        self.assertEqual(new["InstallerType"], "inno")
        self.assertEqual(new["Scope"], "user")
        self.assertNotIn("VersionOverrides", old)
        self.assertNotIn("VersionOverrides", new)
        self.assertIn("VersionOverrides", template)
        for tag, expected in (("v0.1.0-rc1", "dk2b-windows-x86_64-0.1.0-rc1.exe"),
                              ("v0.1.0-rc2", "dk2b-setup-0.1.0-rc2-x86_64.exe")):
            release = self.release(tag)
            with self.mocks([release]):
                publish.prepare(self.work / tag, self.repository, tag)
            manifest = json.loads((self.work / tag / "manifests" / f"Hexor.Dk2b_{tag[1:]}.yaml").read_bytes())
            self.assertTrue(manifest["Installers"][0]["InstallerUrl"].endswith(expected))
            self.assertNotIn("VersionOverrides", manifest)

    def test_rc_versions_and_unsafe_tags(self):
        self.assertEqual(publish.variables("v0.1.0-rc1")["arch_version"], "0.1.0rc1")
        self.assertEqual(publish.variables("v0.1.0-rc.33")["arch_version"], "0.1.0rc.33")
        for tag in ("v01.2.3", "v1.2", "../../v1.0.0", "v1.2.3\n", "v1.2.3;echo no", "v1.0.0-1", "v1.0.0-rc-one"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                publish.variables(tag)

    def test_source_allowlist_and_template_origin(self):
        with self.assertRaises(ValueError):
            publish.prepare(self.work, "unknown/project", "v1.2.3")
        template = copy.deepcopy(self.templates[self.repository])
        template["Installers"][0]["InstallerUrl"] = "https://evil.invalid/program.exe"
        with self.assertRaises(ValueError):
            publish.requirements(self.repository, "v1.2.3", self.projects[self.repository], template)

    def test_github_release_pagination(self):
        with patch.object(publish, "read_json", side_effect=[[{"id": n} for n in range(100)], [{"id": 100}]]) as api:
            self.assertEqual(len(publish.releases(self.repository)), 101)
        self.assertIn("page=2", api.call_args_list[1].args[0])

    def test_missing_assets_and_drafts_never_complete(self):
        release = self.release()
        release["assets"].pop()
        with self.mocks([release]), patch.object(publish.catalog, "prepare") as prepare:
            self.assertEqual(publish.prepare(self.work, self.repository, release["tag_name"]), [])
            prepare.assert_not_called()
        release["draft"] = True
        self.assertIsNone(publish.release_assets(self.repository, release, {}))

    def test_validates_github_digest_and_size(self):
        for field, value in (("digest", "sha256:" + "0" * 64), ("size", 1)):
            release = self.release()
            release["assets"][0][field] = value
            with self.subTest(field=field), self.mocks([release]), self.assertRaisesRegex(ValueError, "mismatch"):
                publish.prepare(self.work, self.repository, release["tag_name"])

    def test_rejects_substituted_asset_source(self):
        release = self.release()
        release["assets"][0]["browser_download_url"] = "https://evil.invalid/asset"
        with self.mocks([release]), self.assertRaisesRegex(ValueError, "URL"):
            publish.prepare(self.work, self.repository, release["tag_name"])

    def test_historical_missing_digest_records_actual_hash(self):
        release = self.release()
        for asset in release["assets"]:
            asset["digest"] = None
        with self.mocks([release]):
            plan = publish.prepare(self.work, self.repository, release["tag_name"])
        self.assertTrue(all(a["github_digest"] is None for a in plan[0]["assets"].values()))
        self.assertTrue(all(len(a["sha256"]) == 64 for a in plan[0]["assets"].values()))

    def test_native_pkginfo_validation_without_path_extraction(self):
        release = self.release()
        asset = next(a for a in release["assets"] if a["name"].endswith("zst"))
        info = publish.read_pkginfo(self.files / asset["name"])
        self.assertEqual(info["pkgname"], "dk2b")
        self.assertFalse((self.root / "SHOULD_NOT_EXTRACT").exists())
        spec = self.projects[self.repository]["pacman"][0]
        for field, value in (("pkgname", "malicious"), ("arch", "any"), ("pkgver", "2:0.1.0rc1-1")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                publish.validate_pkginfo({**info, field: value}, spec, self.projects[self.repository], release["tag_name"])

    def test_tsunagi_epoch_and_all_architectures(self):
        repository = "house-of-vanity/tsunagi"
        release = self.release("v1.0.3", repository=repository, epoch=1)
        with self.mocks([release]):
            plan = publish.prepare(self.work, repository, release["tag_name"])
        self.assertEqual(len(plan[0]["pacman"]), 4)
        self.assertIn("tsunagi-1:1.0.3-1-armv7h.pkg.tar.zst", [p["name"] for p in plan[0]["pacman"]])

    def test_historical_tsunagi_names_prepare_all_architectures(self):
        repository = "house-of-vanity/tsunagi"
        for number in range(26, 39):
            tag = f"v0.1.0-rc.{number}"
            with self.subTest(tag=tag):
                release = self.release(tag, repository=repository, epoch=1)
                expected = f"tsunagi-0.1.0_rc.{number}-1-x86_64.pkg.tar.zst"
                self.assertIn(expected, [a["name"] for a in release["assets"]])
                with self.mocks([release]):
                    plan = publish.prepare(self.work / tag, repository, tag)
                self.assertEqual(len(plan), 1)
                self.assertEqual(len(plan[0]["pacman"]), 4)
                self.assertIn(f"tsunagi-1:0.1.0_rc.{number}-1-x86_64.pkg.tar.zst",
                              [p["name"] for p in plan[0]["pacman"]])
        self.assertEqual(publish.variables("v1.0.3-rc1", self.projects[repository])["arch_version"], "1.0.3rc1")

    def test_excluded_history_is_not_reported_as_pending(self):
        repository = "house-of-vanity/tsunagi"
        for tag in self.projects[repository]["excluded_releases"]:
            release = {"tag_name": tag, "assets": [], "draft": False}
            with self.subTest(tag=tag), self.mocks([release]), patch("builtins.print") as log:
                self.assertEqual(publish.discover(repository, tag), [])
                self.assertIn("Skipped", log.call_args.args[0])
                log.reset_mock()
                with patch.object(publish, "releases", side_effect=lambda producer, tag=None: [release] if producer == repository else []):
                    self.assertEqual(publish.discover(), [])
                log.assert_not_called()

    def test_batch_preserves_candidates_and_is_bounded(self):
        releases = [self.release(f"v0.1.{n}", n + 1) for n in range(3)]
        with self.mocks(releases):
            plan = publish.prepare(self.work, self.repository, "v0.1.0", batch=2)
        self.assertEqual(len(plan), 2)
        self.assertEqual(len(list((self.work / "manifests").glob("*.yaml"))), 2)
        self.assertEqual([p["tag"] for p in plan], ["v0.1.0", "v0.1.1"])

    def test_discovery_does_not_download_assets(self):
        release = self.release()
        with self.mocks([release]), patch.object(publish.catalog, "download") as download:
            self.assertEqual(len(publish.discover(self.repository, release["tag_name"])), 1)
            download.assert_not_called()

    def test_previous_manifests_are_restored_unchanged(self):
        release = self.release()
        previous = self.files / "Other.Package_1.0.0.yaml"
        previous.write_bytes(b'{"PackageIdentifier":"Other.Package","PackageVersion":"1.0.0"}')
        with self.mocks([release], {previous.name: publish.catalog.digest(previous)}):
            publish.prepare(self.work, self.repository, release["tag_name"])
        self.assertEqual((self.work / "manifests" / previous.name).read_bytes(), previous.read_bytes())

    def test_poll_recovers_missing_dispatch_and_skips_completed_receipts(self):
        release = self.release()
        receipt = self.receipt(release)
        name = publish.receipt_path(self.repository, release["tag_name"])
        checksum = hashlib.sha256((json.dumps(receipt, sort_keys=True) + "\n").encode()).hexdigest()
        with self.mocks([release], {name: checksum}), patch.object(publish, "read_json", return_value=receipt):
            self.assertEqual(publish.prepare(self.work), [])
        with self.mocks([release]):
            plan = publish.prepare(self.root / "recovered")
        self.assertGreater(len(plan), 0)

    def test_receipt_rejects_changed_release_identity_and_assets(self):
        release = self.release()
        receipt = self.receipt(release)
        assets = {a["name"]: a for a in release["assets"]}
        self.assertTrue(publish.receipt_valid(receipt, self.repository, release["tag_name"], {"id": 1, "assets": assets}))
        with self.assertRaisesRegex(ValueError, "replaced"):
            publish.receipt_valid(receipt, self.repository, release["tag_name"], {"id": 2, "assets": assets})
        assets[next(iter(assets))]["size"] += 1
        with self.assertRaisesRegex(ValueError, "changed"):
            publish.receipt_valid(receipt, self.repository, release["tag_name"], {"id": 1, "assets": assets})

    def test_immutable_pacman_409_checks_downloaded_bytes(self):
        file = self.files / "package"
        file.write_bytes(b"expected")
        conflict = HTTPError("https://example.invalid/package", 409, "exists", {}, None)
        with patch.object(publish, "urlopen", side_effect=[conflict, BytesIO(b"expected")]):
            publish.upload_pacman(file, "https://example.invalid/package", "token", publish.catalog.digest(file))
        with patch.object(publish, "urlopen", side_effect=[conflict, BytesIO(b"changed")]), self.assertRaisesRegex(ValueError, "mismatch"):
            publish.upload_pacman(file, "https://example.invalid/package", "token", publish.catalog.digest(file))

    def test_receipt_is_written_last_and_never_on_partial_failure(self):
        release = self.release()
        with self.mocks([release]):
            publish.prepare(self.work, self.repository, release["tag_name"])
        (self.work / "cache").mkdir()
        inventory = {}
        for index in publish.catalog.INDEXES:
            (self.work / "cache" / index).write_bytes(b"signed")
            inventory[index] = publish.catalog.digest(self.work / "cache" / index)
        with patch.object(publish.catalog, "write_token", return_value="token"), \
             patch.object(publish.catalog, "inventory", return_value=inventory), \
             patch.object(publish, "verify_remote"), \
             patch.object(publish, "verify_database"), \
             patch.object(publish, "upload_pacman", side_effect=ValueError("partial")), \
             patch.object(publish, "urlopen") as upload:
            with self.assertRaisesRegex(ValueError, "partial"):
                publish.finish(self.work)
            upload.assert_not_called()
        with patch.object(publish.catalog, "write_token", return_value="token"), \
             patch.object(publish.catalog, "inventory", return_value=inventory), \
             patch.object(publish, "verify_remote") as verify, \
             patch.object(publish, "verify_database"), \
             patch.object(publish, "upload_pacman"), \
             patch.object(publish, "urlopen", return_value=BytesIO(b"")) as upload:
            publish.finish(self.work)
            request = upload.call_args.args[0]
            self.assertTrue(request.full_url.endswith(publish.receipt_path(self.repository, release["tag_name"])))
            self.assertTrue(publish.receipt_valid(json.loads(request.data), self.repository, release["tag_name"]))
            self.assertEqual(verify.call_args.args[0], request.full_url)

    def test_database_waits_for_generated_metadata_and_verifies_indexed_file(self):
        release = self.release()
        with self.mocks([release]):
            item = publish.prepare(self.work, self.repository, release["tag_name"])[0]
        package = item["pacman"][0]
        fields = publish.read_pkginfo(Path(package["file"]))
        desc = (f'%NAME%\n{fields["pkgname"]}\n\n%VERSION%\n{fields["pkgver"]}\n\n'
                f'%ARCH%\n{fields["arch"]}\n\n%FILENAME%\n{package["name"]}\n\n'
                f'%SHA256SUM%\n{package["sha256"]}\n').encode()
        data = BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as archive:
            member = tarfile.TarInfo("dk2b/desc")
            member.size = len(desc)
            archive.addfile(member, BytesIO(desc))
        with patch.object(publish, "urlopen", side_effect=[HTTPError("url", 404, "pending", {}, None), BytesIO(data.getvalue())]), \
             patch.object(publish, "verify_remote") as verify:
            sleeps = []
            publish.verify_database(item, "token", clock=lambda: 0, sleep=sleeps.append)
        self.assertEqual(sleeps, [5])
        self.assertIn(package["name"], verify.call_args.args[0])

    def test_database_timeout_prevents_completion(self):
        release = self.release()
        with self.mocks([release]):
            item = publish.prepare(self.work, self.repository, release["tag_name"])[0]
        clock = iter((0, 1, 2))
        with patch.object(publish, "urlopen", side_effect=HTTPError("url", 404, "pending", {}, None)), self.assertRaises(TimeoutError):
            publish.verify_database(item, "token", timeout=2, clock=lambda: next(clock), sleep=lambda _: None)

    def test_database_version_order_and_newer_entries(self):
        self.assertLess(publish.version_key("0.1.0_rc.2-1"), publish.version_key("0.1.0_rc.10-1"))
        self.assertLess(publish.version_key("1:0.1.0_rc.38-1"), publish.version_key("1:1.0.0-1"))
        self.assertLess(publish.version_key("0.1.0_rc.38-1"), publish.version_key("0.1.0-1"))
        self.assertLess(publish.version_key("0.1.0rc.2-1"), publish.version_key("0.1.0rc.10-1"))
        self.assertLess(publish.version_key("0.1.0rc1-1"), publish.version_key("0.1.0-1"))
        self.assertLess(publish.version_key("99.0.0-1"), publish.version_key("1:1.0.0-1"))


class WingetOnlyTests(Fixtures):
    """Real registry mode plus the current release's split-package shape."""

    def test_rc3_discovery_and_prepare_require_only_the_installer(self):
        tag = "v0.1.1-rc3"
        release = self.release(tag, release_id=3)
        installer = "dk2b-setup-0.1.1-rc3-x86_64.exe"
        self.assertEqual(publish.publication_formats(self.projects[self.repository]), ("winget",))
        self.assertEqual(set(publish.requirements(self.repository, tag,
                             self.projects[self.repository], self.templates[self.repository])), {installer})
        for package in ("dk2b-buddy", "dk2b-dota2", "dk2b-ravenswatch"):
            name = package + "-0.1.1rc3-1-x86_64.pkg.tar.zst"
            release["assets"].append({
                "name": name, "state": "uploaded", "size": 1,
                "browser_download_url": f"https://github.com/{self.repository}/releases/download/{tag}/{name}",
            })
        with self.mocks([release]), patch.object(publish, "read_pkginfo") as pkginfo:
            self.assertEqual(len(publish.discover(self.repository, tag)), 1)
            plan = publish.prepare(self.work, self.repository, tag)
            pkginfo.assert_not_called()
        self.assertEqual(len(plan), 1)
        self.assertEqual(set(plan[0]["assets"]), {installer})
        self.assertEqual(plan[0]["pacman"], [])
        self.assertIsNone(plan[0]["pacman_repository"])
        manifest = json.loads((self.work / "manifests" / "Hexor.Dk2b_0.1.1-rc3.yaml").read_bytes())
        self.assertEqual(manifest["Installers"][0]["InstallerSha256"],
                         release["assets"][0]["digest"][7:].upper())
        self.assertTrue(manifest["Installers"][0]["InstallerUrl"].endswith(installer))

    def test_legacy_receipt_remains_immutable_after_producer_transition(self):
        release = self.release("v0.1.0", release_id=2)
        receipt = self.receipt(release)
        receipt["assets"]["dk2b-0.1.0-1-x86_64.pkg.tar.zst"] = {"size": 1, "sha256": "a" * 64}
        name = publish.receipt_path(self.repository, release["tag_name"])
        checksum = hashlib.sha256((json.dumps(receipt, sort_keys=True) + "\n").encode()).hexdigest()
        with self.mocks([release], {name: checksum}), patch.object(publish, "read_json", return_value=receipt):
            self.assertEqual(publish.discover(self.repository, release["tag_name"]), [])

    def test_finish_verifies_signed_indexes_and_only_winget_then_receipt(self):
        release = self.release("v0.1.1-rc3", release_id=3)
        with self.mocks([release]):
            publish.prepare(self.work, self.repository, release["tag_name"])
        (self.work / "cache").mkdir()
        inventory = {}
        for index in publish.catalog.INDEXES:
            (self.work / "cache" / index).write_bytes(b"signed")
            inventory[index] = publish.catalog.digest(self.work / "cache" / index)
        with patch.object(publish.catalog, "write_token", return_value="token"), \
             patch.object(publish.catalog, "inventory", return_value=inventory), \
             patch.object(publish, "verify_remote") as verify, \
             patch.object(publish, "verify_database") as database, \
             patch.object(publish, "upload_pacman") as pacman, \
             patch.object(publish, "urlopen", return_value=BytesIO(b"")) as upload:
            publish.finish(self.work)
        database.assert_not_called()
        pacman.assert_not_called()
        upload.assert_called_once()
        request = upload.call_args.args[0]
        self.assertTrue(request.full_url.endswith(publish.receipt_path(self.repository, release["tag_name"])))
        receipt = json.loads(request.data)
        self.assertEqual(set(receipt["formats"]), {"winget"})
        self.assertTrue(publish.receipt_valid(receipt, self.repository, release["tag_name"],
                                              required_formats=("winget",)))
        self.assertFalse(publish.receipt_valid(receipt, self.repository, release["tag_name"]))
        self.assertTrue(publish.receipt_valid(receipt, self.repository, release["tag_name"],
                                              {"id": release["id"], "assets": {a["name"]: a for a in release["assets"]},
                                               "package": "Hexor.Dk2b"}, ("winget",)))
        self.assertEqual(verify.call_args.args[0], request.full_url)
        self.assertTrue(any("source2.msix" in call.args[0] for call in verify.call_args_list))
        self.assertEqual(wait.wait(self.repository, release["tag_name"], fetch=lambda url: receipt,
                                   required_formats=("winget",), release_id=3), receipt)
        with self.assertRaises(TimeoutError), patch("builtins.print"):
            wait.wait(self.repository, release["tag_name"], fetch=lambda url: receipt,
                      timeout=1, clock=iter((0, 1)).__next__)
        checksum = hashlib.sha256((json.dumps(receipt, sort_keys=True) + "\n").encode()).hexdigest()
        with self.mocks([release], {publish.receipt_path(self.repository, release["tag_name"]): checksum}), \
             patch.object(publish, "read_json", return_value=receipt):
            self.assertEqual(publish.discover(self.repository, release["tag_name"]), [])

    def test_mixed_batch_keeps_legacy_combined_publication(self):
        tsunagi = "house-of-vanity/tsunagi"
        releases = {self.repository: [self.release("v0.1.1-rc3", release_id=1)],
                    tsunagi: [self.release("v1.0.3", release_id=2, repository=tsunagi, epoch=1)]}
        with self.mocks([]), patch.object(publish, "releases", side_effect=lambda repo, tag=None: releases.get(repo, [])):
            plan = publish.prepare(self.work)
        self.assertEqual([len(x["pacman"]) for x in plan], [0, 4])
        self.assertTrue((self.work / "manifests" / "Hexor.Tsunagi_1.0.3.yaml").exists())
        self.assertTrue((self.work / "manifests" / "Hexor.Dk2b_0.1.1-rc3.yaml").exists())

    def test_registry_rejects_ambiguous_or_malformed_modes(self):
        for config in ({"winget_only": "yes"},
                       {"winget_only": True, "pacman": [{"asset": "ignored"}]},
                       {"winget_only": False}, {"winget_only": True, "pacman_repository": "hexor-pacman"}):
            with self.subTest(config=config):
                registry = self.root / "projects.json"
                registry.write_text(json.dumps({self.repository: config}))
                with patch.object(publish, "REGISTRY", registry), self.assertRaises(ValueError):
                    publish.registry()


class WaitTests(LegacyFixtures):
    def test_wait_retries_wrong_repository_release_id_and_incomplete_receipt(self):
        receipt = self.receipt(self.release())
        wrong = {**receipt, "repository": "someone/else"}
        old = {**receipt, "release_id": 99}
        clock = iter(range(10))
        with patch("builtins.print"), patch.object(wait.time, "sleep") as sleep:
            fetch = unittest.mock.Mock(side_effect=[wrong, old, {}, receipt])
            result = wait.wait(self.repository, receipt["tag"], timeout=10, interval=1, fetch=fetch,
                               clock=lambda: next(clock), sleep=sleep, release_id=1)
        self.assertEqual(result, receipt)
        self.assertEqual(sleep.call_count, 3)

    def test_wait_missing_and_malformed_timeout_without_real_sleeps(self):
        clock = iter((0, 1, 2, 3))
        fetch = unittest.mock.Mock(side_effect=[HTTPError("url", 404, "missing", {}, None),
                                               json.JSONDecodeError("invalid", "", 0), {}])
        with self.assertRaises(TimeoutError), patch("builtins.print"):
            wait.wait(self.repository, "v0.1.0", timeout=3, interval=1, fetch=fetch,
                      clock=lambda: next(clock), sleep=lambda _: None)

    def test_receipt_requires_both_formats_and_valid_hashes(self):
        receipt = self.receipt(self.release())
        for altered in ({}, {**receipt, "assets": {}}, {**receipt, "formats": {}}, {**receipt, "assets": []}, {**receipt, "formats": []},
                        {**receipt, "schema": 2}, {**receipt, "assets": {"file": {"sha256": "bad", "size": 1}}}):
            self.assertFalse(publish.receipt_valid(altered, self.repository, receipt["tag"]))


if __name__ == "__main__":
    unittest.main()


"""Verify ChemLab's genuine stable/RC Windows-only publisher registration."""
import unittest
import publish

class ChemLabRegistrationTests(unittest.TestCase):
    def test_exact_package_and_both_tag_channels(self):
        repo = 'house-of-vanity/ChemLab'
        projects, templates = publish.registry()
        self.assertEqual(publish.publication_formats(projects[repo]), ('winget',))
        template = templates[repo]
        self.assertEqual(template['PackageIdentifier'], 'Hexor.ChemLab')
        self.assertEqual(template['PackageName'], 'ChemLab')
        self.assertEqual(template['Scope'], 'user')
        self.assertEqual(template['Installers'][0]['ProductCode'], '{AA3A7758-B7EA-468C-BCBB-2BFCB05D7D57}_is1')
        for version in ('0.1.1', '0.1.1-rc1', '0.1.1-rc.2'):
            with self.subTest(version=version):
                required = publish.requirements(repo, 'v'+version, projects[repo], template)
                self.assertEqual(set(required), {f'chemlab-setup-{version}-x86_64.exe'})
                self.assertEqual(next(iter(required.values()))['format'], 'winget')

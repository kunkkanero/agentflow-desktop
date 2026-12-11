"""Offline smoke tests & strict zero-leak privacy audit for agentflow-desktop-oss."""
from __future__ import annotations
import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))


class OssPackageSmokeTests(unittest.TestCase):
    def test_all_python_files_compile(self):
        for p in sorted(ROOT.rglob('*.py')):
            py_compile.compile(str(p), doraise=True)

    def test_all_templates_parse_as_json(self):
        templates = list((ROOT / 'templates').glob('*.json'))
        self.assertGreaterEqual(len(templates), 4)
        for p in templates:
            json.loads(p.read_text(encoding='utf-8'))

    def test_all_three_skills_have_frontmatter(self):
        for name in ('original-session-collaboration', 'agentflow-original-receiver', 'goal-driven-delivery'):
            skill = ROOT / 'skills' / name / 'SKILL.md'
            self.assertTrue(skill.is_file(), f'Missing skill: {name}')
            txt = skill.read_text(encoding='utf-8')
            self.assertTrue(txt.startswith('---'), f'Missing YAML frontmatter in {name}')
            self.assertIn(f'name: {name}', txt)

    def test_privacy_zero_leak_audit(self):
        # Strictly verify zero secrets, real UUIDs, emails, or real local user paths.
        forbidden = re.compile(
            r'(sk-[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|'
            r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|'
            r'C:\\\\Users\\\\[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|'
            r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})',
            re.I,
        )
        hits = []
        for p in sorted(ROOT.rglob('*')):
            if not p.is_file() or p.name == 'test_oss_smoke.py' or '__pycache__' in p.parts or '.git' in p.parts:
                continue
            txt = p.read_text(encoding='utf-8', errors='replace')
            for m in forbidden.finditer(txt):
                hits.append((str(p.relative_to(ROOT)), m.group(0)))
        self.assertEqual(hits, [], f'Privacy leak detected: {hits}')

    def test_file_mailbox_atomic_write_and_exclusive(self):
        import file_mailbox as mailbox
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'msg.json'
            mailbox.write(p, {'ok': True, 'v': 1}, exclusive=True)
            with self.assertRaises(FileExistsError):
                mailbox.write(p, {'ok': True, 'v': 2}, exclusive=True)
            mailbox.write(p, {'ok': True, 'v': 3}, exclusive=False)
            self.assertEqual(json.loads(p.read_text(encoding='utf-8'))['v'], 3)

    def test_native_desktop_optional_proxy_defaults_cleanly(self):
        import native_desktop as nd
        old_env = {k: os.environ.get(k) for k in ('AF_AGY_PROXY', 'AF_AGY_REQUIRE_PROXY', 'AF_AGY_LAUNCHER')}
        old_launcher = nd.AGY_LAUNCHER
        try:
            os.environ.pop('AF_AGY_PROXY', None)
            os.environ.pop('AF_AGY_REQUIRE_PROXY', None)
            with tempfile.TemporaryDirectory() as td:
                nd.AGY_LAUNCHER = Path(td) / 'missing.cmd'
                self.assertIsNone(nd.agy_proxy())
                os.environ['AF_AGY_PROXY'] = 'http://127.0.0.1:8080'
                p = nd.agy_proxy()
                self.assertEqual(p['port'], 8080)
                os.environ['AF_AGY_PROXY'] = ''
                os.environ['AF_AGY_REQUIRE_PROXY'] = '1'
                with self.assertRaises(nd.AgyProxyError):
                    nd.agy_proxy()
        finally:
            nd.AGY_LAUNCHER = old_launcher
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_setup_doctor_and_dry_run(self):
        r1 = subprocess.run([sys.executable, '-X', 'utf8', '-B', str(ROOT / 'setup.py'), 'doctor'],
                            capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        data = json.loads(r1.stdout)
        self.assertIn('environment', data)
        r2 = subprocess.run([sys.executable, '-X', 'utf8', '-B', str(ROOT / 'setup.py'), 'install', '--dry-run'],
                            capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        ins = json.loads(r2.stdout)
        self.assertTrue(ins['dry_run'])


if __name__ == '__main__':
    unittest.main(verbosity=2)

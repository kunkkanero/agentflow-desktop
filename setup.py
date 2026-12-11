#!/usr/bin/env python3
"""One-click installer and environment doctor for AgentFlow Desktop.

Commands:
  python setup.py doctor                   Check installed apps, Python/Node, MCP & skills
  python setup.py install [--dry-run]      Install MCP entries, 3 skills, and clean configs
  python setup.py init-project --id <id> --root <dir> [--rules <file>]
                                           Register a formal project cleanly
"""
from __future__ import annotations
import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
ENGINE_DIR = REPO_ROOT / 'engine'
SKILLS_DIR = REPO_ROOT / 'skills'
TEMPLATES_DIR = REPO_ROOT / 'templates'

HOME = Path.home()
CODEX_HOME = HOME / '.codex'
WB_HOME = HOME / '.workbuddy'
AGY_CFG_DIR = HOME / '.gemini' / 'config'


def backup_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    bak = path.with_name(f'{path.name}.bak-{stamp}')
    shutil.copy2(path, bak)
    return bak


def detect_env() -> dict:
    python_exe = Path(sys.executable).resolve()
    node_exe = shutil.which('node') or ''
    if not node_exe:
        wb_node = list((WB_HOME / 'binaries' / 'node').glob('**/node.exe')) if WB_HOME.exists() else []
        if wb_node:
            node_exe = str(wb_node[0])
    return {
        'platform': sys.platform,
        'python': str(python_exe),
        'node': node_exe,
        'codex_installed': CODEX_HOME.exists(),
        'workbuddy_installed': WB_HOME.exists(),
        'antigravity_installed': (HOME / '.gemini').exists(),
        'mcp_server': str(ENGINE_DIR / 'mcp_server.py'),
    }


def upsert_codex_toml(python_exe: str, mcp_script: str, dry_run: bool = False) -> str:
    cfg = CODEX_HOME / 'config.toml'
    block = (
        '\n# === agentflow-desktop:start ===\n'
        '[mcp_servers.agentflow]\n'
        f'command = "{python_exe.replace(chr(92), "/")}"\n'
        f'args = ["{mcp_script.replace(chr(92), "/")}"]\n\n'
        '[mcp_servers.agentflow.env]\n'
        'AF_CONTROLLER = "codex"\n'
        '# === agentflow-desktop:end ===\n'
    )
    existing = cfg.read_text(encoding='utf-8') if cfg.exists() else ''
    if '[mcp_servers.agentflow]' in existing:
        return 'SKIPPED_ALREADY_CONFIGURED'
    if dry_run:
        return 'WOULD_APPEND'
    cfg.parent.mkdir(parents=True, exist_ok=True)
    backup_file(cfg)
    cfg.write_text(existing.rstrip() + '\n' + block, encoding='utf-8')
    return 'INSTALLED'


def upsert_json_mcp(cfg: Path, root_key: str, server_name: str, entry: dict, dry_run: bool = False) -> str:
    data = {}
    if cfg.exists():
        data = json.loads(cfg.read_text(encoding='utf-8-sig'))
    servers = data.setdefault(root_key, {})
    if server_name in servers:
        return 'SKIPPED_ALREADY_CONFIGURED'
    if dry_run:
        return 'WOULD_WRITE'
    cfg.parent.mkdir(parents=True, exist_ok=True)
    backup_file(cfg)
    servers[server_name] = entry
    cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 'INSTALLED'


def install_skills(target_dir: Path, skill_names: list[str], dry_run: bool = False) -> dict:
    results = {}
    for name in skill_names:
        src = SKILLS_DIR / name
        dst = target_dir / name
        if not src.exists():
            results[name] = 'MISSING_SOURCE'
            continue
        if dry_run:
            results[name] = 'WOULD_COPY'
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            backup_file(dst / 'SKILL.md')
        shutil.copytree(src, dst, dirs_exist_ok=True)
        results[name] = 'INSTALLED'
    return results


def ensure_runtime_configs(dry_run: bool = False) -> dict:
    created = {}
    defaults = {
        ENGINE_DIR / 'projects.json': {'projects': []},
        ENGINE_DIR / 'sync_routes.json': {'routes': []},
        ENGINE_DIR / 'workbuddy_peers.json': {'schema_version': 1, 'projects': {}},
        ENGINE_DIR / 'agents.json': json.loads((TEMPLATES_DIR / 'agents.example.json').read_text(encoding='utf-8')),
    }
    for path, content in defaults.items():
        if path.exists():
            created[path.name] = 'EXISTS_PRESERVED'
        elif dry_run:
            created[path.name] = 'WOULD_CREATE'
        else:
            path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            created[path.name] = 'CREATED'
    return created


def cmd_doctor() -> int:
    env = detect_env()
    report = {
        'environment': env,
        'windows_supported': sys.platform == 'win32',
        'runtime_configs': {
            name: (ENGINE_DIR / name).exists()
            for name in ('projects.json', 'sync_routes.json', 'workbuddy_peers.json', 'agents.json')
        },
        'installed_skills': {
            'codex': sorted(p.name for p in (CODEX_HOME / 'skills').iterdir() if p.is_dir()) if (CODEX_HOME / 'skills').exists() else [],
            'workbuddy': [n for n in ('agentflow-original-receiver', 'goal-driven-delivery') if (WB_HOME / 'skills' / n / 'SKILL.md').exists()],
            'antigravity': [n for n in ('goal-driven-delivery', 'original-session-collaboration') if (AGY_CFG_DIR / 'skills' / n / 'SKILL.md').exists()],
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if sys.platform != 'win32':
        print('\n[NOTE] Original desktop adapters are currently verified on Windows only.', file=sys.stderr)
    return 0


def cmd_install(dry_run: bool = False) -> int:
    env = detect_env()
    py = env['python'].replace('\\', '/')
    mcp = env['mcp_server'].replace('\\', '/')
    summary = {'dry_run': dry_run, 'runtime_configs': ensure_runtime_configs(dry_run), 'apps': {}}

    if env['codex_installed']:
        summary['apps']['codex'] = {
            'mcp': upsert_codex_toml(py, mcp, dry_run),
            'skills': install_skills(CODEX_HOME / 'skills', ['original-session-collaboration', 'goal-driven-delivery'], dry_run),
        }
    if env['antigravity_installed']:
        summary['apps']['antigravity'] = {
            'mcp': upsert_json_mcp(
                AGY_CFG_DIR / 'mcp_config.json', 'mcpServers', 'agentflow',
                {'command': py, 'args': [mcp], 'disabled': False, 'env': {'AF_CONTROLLER': 'antigravity'}},
                dry_run,
            ),
            'skills': install_skills(AGY_CFG_DIR / 'skills', ['original-session-collaboration', 'goal-driven-delivery'], dry_run),
        }
    if env['workbuddy_installed']:
        summary['apps']['workbuddy'] = {
            'mcp': upsert_json_mcp(
                WB_HOME / 'mcp.json', 'mcpServers', 'agentflow-sync',
                {'command': py, 'args': [mcp], 'env': {'AF_CONTROLLER': 'workbuddy', 'AF_SYNC_ONLY': '1'}},
                dry_run,
            ),
            'skills': install_skills(WB_HOME / 'skills', ['agentflow-original-receiver', 'goal-driven-delivery'], dry_run),
        }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_init_project(project_id: str, project_root: str, rules_entry: str = '') -> int:
    sys.path.insert(0, str(ENGINE_DIR))
    import agentflow as af
    ensure_runtime_configs(dry_run=False)
    res = af.register_project(project_id, project_root, rules_entry=rules_entry)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='AgentFlow Desktop installer & doctor')
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('doctor', help='Inspect local desktop apps and configuration status')
    ins = sub.add_parser('install', help='Install MCP configs, skills, and clean runtime files')
    ins.add_argument('--dry-run', action='store_true', help='Show planned actions without modifying any files')
    prj = sub.add_parser('init-project', help='Register a formal project root cleanly')
    prj.add_argument('--id', required=True, help='Short unique project ID')
    prj.add_argument('--root', required=True, help='Absolute path to existing formal project directory')
    prj.add_argument('--rules', default='', help='Optional path to project rules file (e.g. AGENTS.md)')
    args = parser.parse_args()
    if args.cmd == 'doctor':
        return cmd_doctor()
    if args.cmd == 'install':
        return cmd_install(dry_run=args.dry_run)
    return cmd_init_project(args.id, args.root, args.rules)


if __name__ == '__main__':
    raise SystemExit(main())

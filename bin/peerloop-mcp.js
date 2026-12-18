#!/usr/bin/env node
'use strict';
// Peerloop MCP launcher.
//
//   peerloop-mcp                 start the server (Python, installed once into ~/.peerloop-mcp)
//   peerloop-mcp init [--url U]  write a ./.env with a fresh encryption key (never overwrites)
//   peerloop-mcp keygen          print a new PEERLOOP_TOKEN_ENCRYPTION_KEY
//   peerloop-mcp --version | --help
//
// The npm package ships the Python source (src/, pyproject.toml, uv.lock). The first start installs its dependencies
// into a per-version environment under the home folder, then runs `peerloop-mcp`. Needs Python >= 3.11 and either
// `uv` (preferred) or `python -m venv` with pip. Settings are environment variables or a `.env` in the current folder.
const { spawnSync, spawn } = require('node:child_process');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const version = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8')).version;
const home = process.env.PEERLOOP_MCP_HOME || path.join(os.homedir(), '.peerloop-mcp');
const envDir = path.join(home, `env-${version}`);
const isWin = process.platform === 'win32';
const args = process.argv.slice(2);

function fail(msg) {
  console.error(`peerloop-mcp: ${msg}`);
  process.exit(1);
}

// A Fernet key is 32 random bytes in URL-safe base64 (44 characters, with the "=" padding).
function fernetKey() {
  return crypto.randomBytes(32).toString('base64').replace(/\+/g, '-').replace(/\//g, '_');
}

function help() {
  console.log(`peerloop-mcp ${version}

Usage
  peerloop-mcp                 start the MCP server (reads ./.env and the environment)
  peerloop-mcp init [options]  create ./.env from the template, with a fresh encryption key
      --url <https://...>      the public address of this server (PEERLOOP_PUBLIC_URL)
      --force                  overwrite an existing .env
  peerloop-mcp keygen          print a new PEERLOOP_TOKEN_ENCRYPTION_KEY
  peerloop-mcp --version

Docs: https://github.com/khoadev109/ai-peerloop-mcp#readme`);
}

function init() {
  const target = path.resolve(process.cwd(), '.env');
  const force = args.includes('--force');
  const i = args.indexOf('--url');
  const url = i >= 0 ? String(args[i + 1] || '').replace(/\/+$/, '') : '';
  if (i >= 0 && !/^https?:\/\/[^\s/]+/.test(url)) fail('--url needs an address such as https://mcp.example.com');
  if (fs.existsSync(target) && !force) fail(`${target} already exists (use --force to overwrite it)`);
  let text = fs.readFileSync(path.join(root, '.env.example'), 'utf8');
  if (url) text = text.replace(/^PEERLOOP_PUBLIC_URL=.*$/m, () => `PEERLOOP_PUBLIC_URL=${url}`);
  text = text.replace(/^PEERLOOP_TOKEN_ENCRYPTION_KEY=.*$/m, () => `PEERLOOP_TOKEN_ENCRYPTION_KEY=${fernetKey()}`);
  fs.writeFileSync(target, text, { mode: 0o600 });
  console.log(`Created ${target}`);
  console.log('A new PEERLOOP_TOKEN_ENCRYPTION_KEY is in it: keep a copy in a password manager (losing it signs every user out).');
  console.log('Next: fill in PEERLOOP_PUBLIC_URL and at least one platform (GitHub, GitLab or Bitbucket), then run: peerloop-mcp');
  process.exit(0);
}

if (args.includes('--version') || args.includes('-v')) {
  console.log(version);
  process.exit(0);
}
if (args.includes('--help') || args.includes('-h') || args[0] === 'help') {
  help();
  process.exit(0);
}
if (args[0] === 'keygen') {
  console.log(fernetKey());
  process.exit(0);
}
if (args[0] === 'init') init();
if (args.length && !args[0].startsWith('-')) fail(`unknown command "${args[0]}" (try --help)`);

function has(cmd, cmdArgs) {
  const r = spawnSync(cmd, cmdArgs, { stdio: 'ignore' });
  return !r.error && r.status === 0;
}

function run(cmd, cmdArgs, env) {
  const child = spawn(cmd, cmdArgs, { stdio: 'inherit', env: env || process.env });
  for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => child.kill(sig));
  child.on('error', (e) => fail(`cannot start ${cmd}: ${e.message}`));
  child.on('exit', (code, signal) => process.exit(signal ? 1 : code ?? 0));
}

fs.mkdirSync(home, { recursive: true });

// 1) uv: reproducible install from uv.lock into our own environment (the package folder may be read-only).
if (has('uv', ['--version'])) {
  run('uv', ['run', '--frozen', '--no-dev', '--no-editable', '--project', root, 'peerloop-mcp'], {
    ...process.env,
    UV_PROJECT_ENVIRONMENT: envDir,
  });
} else {
  // 2) python + venv + pip
  const py = ['python3', 'python', 'py'].find((c) => has(c, ['-c', 'import sys; sys.exit(sys.version_info < (3, 11))']));
  if (!py) fail('Python 3.11 or newer is required (or install uv: https://docs.astral.sh/uv/). Neither was found on PATH.');
  const bin = path.join(envDir, isWin ? 'Scripts' : 'bin');
  const exe = path.join(bin, isWin ? 'peerloop-mcp.exe' : 'peerloop-mcp');
  if (!fs.existsSync(exe)) {
    console.error('peerloop-mcp: first start, installing the Python dependencies (once) ...');
    const steps = [
      [py, ['-m', 'venv', envDir]],
      [path.join(bin, isWin ? 'python.exe' : 'python'), ['-m', 'pip', 'install', '--quiet', root]],
    ];
    for (const [c, a] of steps) {
      const r = spawnSync(c, a, { stdio: ['ignore', 2, 2] });
      if (r.status !== 0) {
        fs.rmSync(envDir, { recursive: true, force: true });
        fail(`install failed: ${c} ${a.join(' ')}`);
      }
    }
  }
  run(exe, []);
}

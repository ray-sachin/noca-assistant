import { execFileSync } from 'node:child_process';
import path from 'node:path';

const git = (...args) => execFileSync('git', args, { maxBuffer: 20 * 1024 * 1024 });
const staged = process.argv.includes('--staged');
const files = git('ls-files', '-z').toString().split('\0').filter(Boolean);
const errors = [];
const publicRoots = new Set(['src', 'tests', 'scripts', '.github', 'licenses']);
const publicFiles = new Set([
  '.gitignore', '.gitattributes', '.env.example', 'README.md', 'LICENSE',
  'THIRD-PARTY-NOTICES.md', 'pyproject.toml', 'uv.lock', 'package.json',
  'config.example.json', 'upstreams.lock.json', 'requirements.lock',
]);
const forbiddenName = /(^|\/)(?:docs|vault|\.local|\.upstream|\.obsidian|\.agents?|node_modules|\.venv|screenshots|recordings|logs)(\/|$)|(?:^|\/)(?:COMMUNICATION|AGENTS|GEMINI|CLAUDE|MEMORY|PRD|SECURITY[^/]*)\.md$|(?:^|\/)\.env(?!\.example$)(?:\.|$)|(?:^|\/)(?:config\.local|credentials[^/]*|secrets[^/]*)\.json$|\.(?:pem|key|pfx|p12|sqlite3?|db|wav|mp3|mp4)$/i;
const patterns = [
  ['private key', /-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----/],
  ['GitHub token', /\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b/],
  ['Google API key', /\bAIza[A-Za-z0-9_-]{30,}\b/],
  ['provider key', /\b(?:nvapi-|gsk_|sk-proj-|sk-ant-api)[A-Za-z0-9_-]{20,}\b/],
  ['private local path', /(?:[A-Z]:[\\/]Users[\\/][^\s"'<>]+|\/home\/[a-z][^\s"'<>]*|\/Users\/[a-z][^\s"'<>]*)/],
  ['private record heading', /^# (?:NOCA agent communication|Project memory|Product requirements)/m],
];
for (const file of files) {
  const normalized = file.replaceAll('\\', '/');
  if (forbiddenName.test(normalized) || (!publicFiles.has(normalized) && !publicRoots.has(normalized.split('/')[0]))) {
    errors.push(`${file}: not allowed in the public repository`);
    continue;
  }
  let data;
  try { data = staged ? git('show', `:${file}`) : git('show', `HEAD:${file}`); }
  catch { errors.push(`${file}: cannot inspect ${staged ? 'index' : 'HEAD'}`); continue; }
  if (data.length > 1024 * 1024 || data.includes(0)) {
    errors.push(`${file}: binary or oversized public file requires review`);
    continue;
  }
  const content = data.toString('utf8');
  for (const [name, pattern] of patterns) if (pattern.test(content)) errors.push(`${file}: potential ${name}`);
  // Example secrets must be empty; actual configuration refers to environment names.
  if (path.basename(file) === '.env.example') {
    for (const line of content.split(/\r?\n/)) {
      if (/^[A-Z0-9_]*(?:KEY|TOKEN|SECRET)\s*=\s*[^\s#]+/.test(line)) errors.push(`${file}: non-empty example credential`);
    }
  }
}
if (errors.length) {
  console.error(errors.join('\n'));
  process.exit(1);
}
console.log(`Public-file privacy check passed (${files.length} files; ${staged ? 'index' : 'HEAD'}).`);

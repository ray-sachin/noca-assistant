import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';

const log = 'COMMUNICATION.md';
const checkpoint = '.local/communication-checkpoint.json';
if (!existsSync(log)) {
  if (process.env.CI) {
    console.log('Local log is intentionally absent from public checkout.');
    process.exit(0);
  }
  throw new Error('Local communication log missing.');
}
const current = readFileSync(log);
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
if (!existsSync(checkpoint) && !process.argv.includes('--initialize')) {
  throw new Error('Initialize the append-only checkpoint once with --initialize.');
}
if (existsSync(checkpoint)) {
  const previous = JSON.parse(readFileSync(checkpoint, 'utf8'));
  if (current.length < previous.bytes || digest(current.subarray(0, previous.bytes)) !== previous.sha256) {
    throw new Error('Log history changed. Only the owner may rewrite history. Append corrections.');
  }
}
mkdirSync('.local', { recursive: true });
writeFileSync(checkpoint, JSON.stringify({ bytes: current.length, sha256: digest(current) }) + '\n');
console.log('Append-only log integrity verified.');

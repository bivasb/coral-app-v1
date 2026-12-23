"""Manual, repository-scoped backup and credential history cleanup."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ALLOWED = {'bivasb/medguard-ai', 'bivasb/coral-app-v1'}
MODE = os.environ.get('CLEANUP_MODE', 'backup')
REPOSITORY = os.environ['GITHUB_REPOSITORY']
if REPOSITORY not in ALLOWED or MODE not in {'backup', 'purge'}:
    raise SystemExit('Unsupported repository or operation')
ROOT = Path(os.environ['RUNNER_TEMP']) / 'credential-cleanup'
ROOT.mkdir(mode=0o700, exist_ok=True)
BARE = ROOT / 'mirror.git'
BACKUPS = Path(os.environ['RUNNER_TEMP']) / 'security-backup'
BACKUPS.mkdir(mode=0o700, exist_ok=True)
GIT_ENV = dict(os.environ)
GIT_ENV.update({
    'GIT_CONFIG_COUNT': '1',
    'GIT_CONFIG_KEY_0': 'http.https://github.com/.extraheader',
    'GIT_CONFIG_VALUE_0': 'AUTHORIZATION: basic ' + base64.b64encode(
        ('x-access-token:' + os.environ['CLEANUP_GITHUB_TOKEN']).encode()).decode(),
    'GIT_TERMINAL_PROMPT': '0',
})

def run(args, cwd=None, data=None):
    result = subprocess.run(args, cwd=cwd, env=GIT_ENV, input=data,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        # Never echo command arguments, source text, credentials or tool output.
        print('Command failed:', args[0], 'exit', result.returncode, file=sys.stderr)
        raise RuntimeError('A cleanup command failed; no remote fallback was attempted.')
    return result.stdout


def git(*args):
    return run(['git', *args], cwd=BARE)


def encrypt_backup(bundle, destination):
    public = serialization.load_pem_public_key(
        Path(__file__).with_name('backup-public-key.pem').read_bytes())
    key = os.urandom(32)
    nonce = os.urandom(12)
    wrapped = public.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                             algorithm=hashes.SHA256(), label=None))
    header = json.dumps({'version': 1, 'repository': REPOSITORY,
                         'wrapped_key': base64.b64encode(wrapped).decode(),
                         'nonce': base64.b64encode(nonce).decode()}).encode() + b'\n'
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    with bundle.open('rb') as source, destination.open('wb') as target:
        target.write(header)
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            target.write(encryptor.update(chunk))
        target.write(encryptor.finalize())
        target.write(encryptor.tag)
    bundle.unlink()


def publish_encrypted_backup(path):
    encoded = base64.b64encode(path.read_bytes()) + b'\n'
    blob = run(['git', 'hash-object', '-w', '--stdin'], cwd=BARE, data=encoded).decode().strip()
    record = ('100644 blob ' + blob + '\t' + path.name + '.b64\n').encode()
    tree = run(['git', 'mktree'], cwd=BARE, data=record).decode().strip()
    commit = run(['git', '-c', 'user.name=Credential Backup', '-c',
                  'user.email=credential-backup@users.noreply.github.com',
                  'commit-tree', tree, '-m', 'Encrypted recovery backup'], cwd=BARE).decode().strip()
    branch = 'refs/heads/credential-backup-' + os.environ['GITHUB_RUN_ID']
    git('-c', 'remote.origin.mirror=false', 'push', '--force-with-lease=' + branch + ':', 'origin', commit + ':' + branch)
    print(json.dumps({'encrypted_backup_branch': branch, 'encrypted_file': path.name + '.b64'}))


PATTERNS = [
    re.compile(r'sk-[A-Za-z0-9_-]{20,}'),
    re.compile(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'),
    re.compile(r'(?:AKIA|ASIA)[A-Z0-9]{16}'),
    re.compile(r'gh[pousr]_[A-Za-z0-9_]{20,}'),
]
NESTED = re.compile(r'\b(?:[A-Z][A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD)|QDRANT_URL)'
                    r'\s*:\s*\{\s*type:\s*["\x27]string["\x27]\s*,\s*value:\s*["\x27]([^"\x27\n]+)["\x27]')
ENV_LINE = re.compile(r'(?m)^\s*(?:export\s+)?[A-Z][A-Z0-9_]*(?:API_KEY|SECRET_ACCESS_KEY|ACCESS_TOKEN|PASSWORD|TOKEN|SECRET)'
                      r'\s*=\s*["\x27]?([^\s"\x27#]+)')
PLACEHOLDERS = ('your_', 'your-', 'example', 'placeholder', 'redacted', 'process.env', '${', '<')


def scan():
    objects = git('rev-list', '--objects', '--all').decode().splitlines()
    ids = sorted({line.split(' ', 1)[0] for line in objects})
    details = run(['git', 'cat-file', '--batch-check=%(objectname) %(objecttype) %(objectsize)'],
                  cwd=BARE, data=('\n'.join(ids)+'\n').encode()).decode().splitlines()
    secrets = set()
    skipped = 0
    for entry in details:
        oid, kind, size = entry.split()
        if kind != 'blob':
            continue
        if int(size) > 10 * 1024 * 1024:
            skipped += 1
            continue
        raw = git('cat-file', 'blob', oid)
        if b'\x00' in raw:
            continue
        text = raw.decode('utf8', errors='replace')
        for pattern in PATTERNS:
            secrets.update(pattern.findall(text))
        for value in NESTED.findall(text) + ENV_LINE.findall(text):
            if len(value) >= 16 and not any(s in value.lower() for s in PLACEHOLDERS):
                secrets.add(value)
    secrets = {s for s in secrets if not any(p in s.lower() for p in PLACEHOLDERS)}
    return secrets, skipped


def main():
    run(['git', 'clone', '--mirror', 'https://github.com/' + REPOSITORY + '.git', str(BARE)])
    old_refs = {}
    for row in git('for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads', 'refs/tags').decode().splitlines():
        ref, sha = row.split()
        old_refs[ref] = sha
    bundle = ROOT / 'before-cleanup.bundle'
    git('bundle', 'create', str(bundle), '--all')
    encrypted = BACKUPS / (REPOSITORY.split('/')[1] + '-before-cleanup.enc')
    encrypt_backup(bundle, encrypted)
    publish_encrypted_backup(encrypted)
    secrets, skipped = scan()
    print(json.dumps({'repository': REPOSITORY, 'mode': MODE,
                      'detected_values': len(secrets), 'large_blobs_skipped': skipped,
                      'encrypted_backup': encrypted.name}))
    if MODE == 'backup':
        return
    expressions = ROOT / 'replacement-expressions.txt'
    expressions.write_text(''.join('literal:' + s + '==>[REDACTED]\n' for s in sorted(secrets)))
    expressions.chmod(0o600)
    command = ['git', 'filter-repo', '--force', '--sensitive-data-removal',
               '--replace-text', str(expressions)]
    if REPOSITORY == 'bivasb/medguard-ai':
        command += ['--invert-paths', '--path', 'backend/.env.example']
    run(command, cwd=BARE)
    expressions.unlink()
    remaining, skipped = scan()
    if remaining:
        raise RuntimeError('Credential patterns remain after filtering; nothing was pushed.')
    refs = git('remote').decode().split()
    if 'origin' in refs:
        git('remote', 'remove', 'origin')
    git('remote', 'add', 'origin', 'https://github.com/' + REPOSITORY + '.git')
    new_refs = {line.split(' ', 1)[0] for line in git(
        'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads', 'refs/tags').decode().splitlines()}
    leases = ['--force-with-lease=' + ref + ':' + old for ref, old in old_refs.items()]
    updates = [ref + ':' + ref if ref in new_refs else ':' + ref for ref in old_refs]
    git('push', '--atomic', *leases, 'origin', *updates)
    print(json.dumps({'repository': REPOSITORY, 'purged': True,
                      'updated_refs': len(updates), 'remaining_detected_values': 0,
                      'large_blobs_skipped': skipped,
                      'note': 'GitHub cached commits, pull-request refs, forks and clones may need separate removal.'}))

if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Cleanup stopped safely. Review the job and repository rules; no credential values are logged.', file=sys.stderr)
        raise SystemExit(1)

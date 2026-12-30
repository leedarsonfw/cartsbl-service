#!/usr/bin/env python3
"""Local-only CartSBL updater. Requires Python >=3.9, git, OpenSSL and Docker Compose v2."""
import argparse
import copy
import datetime as dt
import fcntl
import hashlib
import http.server
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import socketserver
import stat
import subprocess
import tempfile
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REPO_URL = 'https://github.com/leedarsonfw/cartsbl-service.git'
HEALTH_URL = 'http://127.0.0.1:8080/api/system-update/running'
COMPOSE = 'docker-compose.yml'
HEX = r'[0-9a-f]{64}'
IMAGE = r'sha256:' + HEX
COMMIT = r'[0-9a-f]{40}'
MAX_ARCHIVE = 16 * 1024 ** 3
TAG_ARCH = {'amd64': 'x86_64', 'arm64': 'aarch64'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def version(value):
    match = re.fullmatch(r'(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?', value or '')
    require(match is not None, 'invalid semantic version')
    pre = match[4]
    for part in (pre or '').split('.') if pre else []:
        require(part and not (part.isdigit() and len(part) > 1 and part.startswith('0')), 'invalid prerelease')
    if match[5]:
        require(all(match[5].split('.')), 'invalid build metadata')
    return tuple(int(match[i]) for i in (1, 2, 3)) + (1 if pre is None else 0, tuple((0, int(p)) if p.isdigit() else (1, p) for p in pre.split('.')) if pre else ())


def architecture(machine=None):
    names = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}
    require((machine or platform.machine()) in names, 'unsupported architecture')
    return names[machine or platform.machine()]


def relative_path(value):
    require(isinstance(value, str) and value and not value.startswith('-') and '\\' not in value, 'invalid relative path')
    path = PurePosixPath(value)
    require(not path.is_absolute() and '..' not in path.parts and '.' not in value.split('/'), 'path boundary rejected')
    return path


def safe_file(root, name):
    path = Path(root) / relative_path(name)
    require(path.resolve().is_relative_to(Path(root).resolve()), 'path escapes root')
    cursor = Path(root)
    for part in relative_path(name).parts:
        cursor = cursor / part
        require(not cursor.is_symlink(), 'symlink rejected')
    require(path.is_file(), 'missing regular file: ' + name)
    return path


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def verify_archive(root, entry):
    require(type(entry.get('size')) is int and 0 < entry['size'] <= MAX_ARCHIVE, 'invalid archive size')
    require(re.fullmatch(HEX, entry.get('sha256', '')), 'invalid archive sha256')
    path = safe_file(root, entry['path'])
    require(path.stat().st_size == entry['size'], 'archive size mismatch')
    require(digest(path) == entry['sha256'], 'archive sha256 mismatch')
    return path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('redirects are forbidden')


def read_url(url, limit):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(url, timeout=10) as response:
        data = response.read(limit + 1)
    require(len(data) <= limit, 'response too large')
    return data


def load_config(path):
    cfg = json.loads(Path(path).read_text())
    require(set(cfg) == {'branch', 'repo_url', 'state_dir', 'socket_path', 'public_key'}, 'unexpected deployment settings')
    port = os.environ.get('CHIRPSTACK_PORT', '')
    require(port.isdigit() and 1 <= int(port) <= 65535, 'invalid Compose application port')
    cfg.update(repo_dir=os.environ.get('CARTSBL_REPO_DIR', ''),
               compose_project=os.environ.get('COMPOSE_PROJECT_NAME', ''),
               current_version=None,
               health_url='http://127.0.0.1:' + port + '/api/system-update/running')
    validate_config(cfg)
    return cfg


def validate_config(cfg):
    fields = {'repo_dir', 'branch', 'repo_url', 'state_dir', 'socket_path', 'public_key', 'current_version', 'health_url', 'compose_project'}
    require(set(cfg) == fields, 'configuration must contain exactly the documented fields')
    require(cfg['repo_url'] == REPO_URL, 'repository not allowed')
    require(isinstance(cfg['branch'], str) and cfg['branch'] and not cfg['branch'].startswith('-'), 'invalid release branch')
    require(subprocess.run(['git', 'check-ref-format', 'refs/heads/' + cfg['branch']], capture_output=True).returncode == 0, 'invalid release branch')
    if cfg['current_version'] is not None:
        version(cfg['current_version'])
        require(cfg['current_version'] != '0.0.0', 'placeholder current_version rejected')
    require(re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}', cfg['compose_project']), 'invalid compose project')
    for field in ('repo_dir', 'state_dir', 'socket_path', 'public_key'):
        require(Path(cfg[field]).is_absolute() and not any(x in cfg[field].lower() for x in ('change_me', 'placeholder', 'example')), 'absolute explicit paths required')
    repo = Path(cfg['repo_dir']).resolve()
    require(repo.is_dir(), 'repo_dir missing')
    for field in ('state_dir', 'socket_path', 'public_key'):
        require(not Path(cfg[field]).resolve().is_relative_to(repo), field + ' must be outside Git')
    require(Path(cfg['public_key']).is_file(), 'explicit public key required')
    url = urllib.parse.urlsplit(cfg['health_url'])
    require(url.scheme == 'http' and url.hostname in ('127.0.0.1', '::1') and not url.username and not url.password and not url.fragment, 'health URL must be literal loopback HTTP')


def check_due(last, now=None):
    now = now or dt.datetime.now().astimezone()
    return (now.hour, now.minute) >= (0, 10) and (not last or dt.datetime.fromisoformat(last).date() < now.date())


def timestamp():
    return dt.datetime.now().astimezone().isoformat(timespec='seconds')


class Updater:
    def __init__(self, config):
        validate_config(config)
        self.cfg = config
        self.repo = Path(config['repo_dir']).resolve()
        self.service = self.repo
        self.home = Path(config['state_dir'])
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.git_cache = self.home / 'git-cache.git'
        self.operation = threading.Lock()
        self.lock = threading.RLock()
        self.manifest = None
        self.entry = None
        self.state = dict(current_version=None, latest_version=None, update_available=False,
                          can_upgrade=False, last_check=None, error=None, release_notes='',
                          target_commit=None, task=None, history=[], block_reason='尚未验证运行身份')
        statefile = self.home / 'state.json'
        if statefile.exists():
            self.state.update(json.loads(statefile.read_text()))
        task = self.state['task']
        if task and task['status'] in ('running', 'queued'):
            task.update(status='needs_attention', stage=task.get('stage', 'interrupted'),
                        message='守护进程重启，需人工核对快照、镜像及数据库状态；不会自动重跑',
                        error='interrupted', logs=task.get('logs', []))
        self.state.update(current_version=None, can_upgrade=False, update_available=False, available_sources=[])
        try:
            self.state['current_version'] = self.verify_current()
        except Exception:
            self.state['block_reason'] = '运行版本/镜像身份未核实'
        self.save()

    def run(self, argv, binary=False):
        env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
               'HOME': '/root', 'LANG': 'C.UTF-8', 'GIT_TERMINAL_PROMPT': '0',
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
               'CARTSBL_REPO_DIR': str(self.repo), 'PWD': str(self.repo),
               'COMPOSE_PROJECT_NAME': self.cfg['compose_project'],
               'CHIRPSTACK_PORT': str(urllib.parse.urlsplit(self.cfg['health_url']).port or 80),
               'COMPOSE_PROFILES': 'updater'}
        result = subprocess.run(argv, cwd=self.repo, env=env, capture_output=True, timeout=900)
        if result.returncode:
            # Do not expose compose config, env, registry credentials or command output.
            raise RuntimeError(argv[0] + ' operation failed (exit ' + str(result.returncode) + ')')
        return result.stdout if binary else result.stdout.decode().strip()

    def git(self, *args, binary=False):
        return self.run(['git', '--git-dir=' + str(self.git_cache), '-c', 'safe.directory=' + str(self.git_cache), '-c', 'core.hooksPath=/dev/null', '-c', 'protocol.file.allow=never', '-c', 'core.fsmonitor=false', *args], binary=binary)

    def checkout_git(self, *args):
        return self.run(['git', '-c', 'safe.directory=' + str(self.repo),
                         '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
                         '-c', 'protocol.file.allow=never', *args])

    def pull_release(self, commit):
        require(self.checkout_git('branch', '--show-current') == self.cfg['branch'], 'deployment branch mismatch')
        for attempt in range(3):
            try:
                self.checkout_git('pull', '--ff-only', '--no-rebase', '--no-tags', REPO_URL, self.cfg['branch'])
                break
            except RuntimeError:
                if attempt == 2:
                    raise
                time.sleep(2)
        require(self.checkout_git('rev-parse', 'HEAD') == commit, 'remote changed since check; check again')

    def save(self):
        with self.lock:
            target = self.home / 'state.json'
            temporary = self.home / 'state.json.tmp'
            with temporary.open('w') as stream:
                os.chmod(temporary, 0o600)
                json.dump(self.state, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            fd = os.open(self.home, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def status(self):
        with self.lock:
            result = copy.deepcopy(self.state)
        task = result['task']
        if task and task['status'] in ('running', 'queued', 'needs_attention'):
            result.update(can_upgrade=False, block_reason='任务进行中或需人工确认')
        return result

    def compose(self, compose, env, args):
        return self.run(['docker', 'compose', '--project-name', self.cfg['compose_project'],
                         '--project-directory', str(self.service), '--env-file', str(env), '-f', str(compose), *args])

    def identity(self):
        ids = self.run(['docker', 'ps', '-q', '--filter', 'label=com.docker.compose.project=' + self.cfg['compose_project'], '--filter', 'label=com.docker.compose.service=chirpstack']).split()
        require(len(ids) == 1, 'expected one running chirpstack container')
        info = json.loads(self.run(['docker', 'inspect', ids[0]]))[0]
        require(info['State']['Running'] and re.fullmatch(IMAGE, info['Image']), 'container not running or invalid image identity')
        labels = info['Config'].get('Labels') or {}
        require(Path(labels.get('com.docker.compose.project.working_dir', '')).resolve() == self.service, 'container project directory mismatch')
        return info

    def check_health(self):
        url = urllib.parse.urlsplit(self.cfg['health_url'])
        read_url(urllib.parse.urlunsplit((url.scheme, url.netloc, '/', '', '')), 16384)

    def verify_current(self):
        info = self.identity()
        image = json.loads(self.run(['docker', 'image', 'inspect', info['Image']]))[0]
        require(image['Id'] == info['Image'], 'running image identity mismatch')
        tags = image.get('RepoTags') or []
        ref = info['Config']['Image']
        refs = [ref] if ref in tags else tags
        versions = set()
        for ref in refs:
            match = re.fullmatch(r'leedarson/cartsbl:' + TAG_ARCH[architecture()] + r'-v(.+)', ref)
            if match:
                version(match[1])
                require(match[1] != '0.0.0', 'placeholder runtime version rejected')
                versions.add(match[1])
        require(len(versions) == 1, 'running image version missing or ambiguous')
        return versions.pop()

    def verify_signature(self, data, signature):
        with tempfile.TemporaryDirectory(dir=self.home) as directory:
            manifest = Path(directory) / 'version.json'
            sig = Path(directory) / 'version.json.sig'
            manifest.write_bytes(data)
            sig.write_bytes(signature)
            self.run(['openssl', 'dgst', '-sha256', '-verify', self.cfg['public_key'], '-signature', str(sig), str(manifest)])

    def accept_manifest(self, manifest, commit, arch):
        require(re.fullmatch(COMMIT, commit), 'invalid target commit')
        version(manifest.get('version'))
        require(manifest['version'] != '0.0.0', 'example version is not publishable')
        require(type(manifest.get('previous_app_compatible', True)) is bool, 'invalid database compatibility flag')
        entry = manifest.get('architectures', {}).get(arch)
        require(isinstance(entry, dict), 'release architecture unavailable')
        require(re.fullmatch(IMAGE, entry.get('image_id', '')) and entry['image_id'] != 'sha256:' + '0' * 64, 'invalid image_id')
        require(entry.get('reference') == 'leedarson/cartsbl:' + TAG_ARCH[arch] + '-v' + manifest['version'], 'image reference not allowed')
        if 'registry' in entry:
            require(isinstance(entry['registry'], str) and re.fullmatch(r'docker\.io/leedarson/cartsbl@sha256:' + HEX, entry['registry']), 'fixed registry digest required')
        archive = entry.get('archive', {})
        relative_path(archive.get('path'))
        require(type(archive.get('size')) is int and 0 < archive['size'] <= MAX_ARCHIVE and re.fullmatch(HEX, archive.get('sha256', '')), 'invalid archive metadata')
        require(isinstance(manifest.get('compatibility_from', []), list) and all(isinstance(x, str) for x in manifest.get('compatibility_from', [])), 'invalid compatibility_from versions')
        self.manifest, self.entry = copy.deepcopy(manifest), copy.deepcopy(entry)
        current = self.state['current_version']
        reason = None
        if not manifest.get('previous_app_compatible', True):
            reason = '数据库不兼容恢复尚不支持，拒绝升级；没有自动数据库备份/恢复承诺'
        elif not current:
            reason = '运行版本/镜像身份未核实'
        available = bool(current and version(current) < version(manifest['version']))
        notes = manifest.get('release_notes', '')
        require(isinstance(notes, str) or isinstance(notes, list) and all(isinstance(x, str) for x in notes), 'invalid release_notes')
        notes = '\n'.join(notes) if isinstance(notes, list) else notes
        self.state.update(available_sources=['archive', 'registry'] if 'registry' in entry else ['archive'],
                          latest_version=manifest['version'], target_commit=commit, release_notes=notes,
                          update_available=available, can_upgrade=available and not reason,
                          error=reason, block_reason=reason or (None if available else '没有更高版本'))
        self.save()

    def check(self):
        require(self.operation.acquire(blocking=False), 'another operation is active')
        try:
            self.state.update(can_upgrade=False, error=None, current_version=None, available_sources=[])
            self.state['current_version'] = self.verify_current()
            ref = 'refs/heads/' + self.cfg['branch']
            remote = self.git('ls-remote', REPO_URL, ref).split()
            require(len(remote) == 2 and remote[1] == ref and re.fullmatch(COMMIT, remote[0]), 'invalid remote branch commit')
            self.git_preflight(remote[0])
            data = self.git('show', remote[0] + ':upgrade/version.json', binary=True)
            signature = self.git('show', remote[0] + ':upgrade/version.json.sig', binary=True)
            require(len(data) <= 1024 * 1024 and len(signature) <= 1024 * 1024, 'response too large')
            self.verify_signature(data, signature)
            self.accept_manifest(json.loads(data), remote[0], architecture())
        except Exception as exc:
            self.manifest = self.entry = None
            self.state.update(can_upgrade=False, error=str(exc), block_reason=str(exc), available_sources=[])
        finally:
            self.state['last_check'] = timestamp()
            self.save()
            self.operation.release()
        return self.status()

    def git_preflight(self, commit):
        require(not self.git_cache.is_symlink(), 'Git cache cannot be symlink')
        self.git('init', '--bare', str(self.git_cache))
        self.git('fetch', '--no-tags', REPO_URL, 'refs/heads/' + self.cfg['branch'])
        require(self.git('rev-parse', 'FETCH_HEAD') == commit, 'remote changed since check; check again')

    def snapshot(self, task_id):
        destination = self.home / 'snapshots' / task_id
        destination.mkdir(parents=True, mode=0o700)
        for name in ('docker-compose.yml', '.env', 'configuration', 'scripts'):
            source = self.service / name
            if not source.exists():
                require(name in ('.env', 'scripts'), 'missing snapshot source: ' + name)
                if name == '.env':
                    (destination / name).write_text('')
                continue
            paths = [source, *source.rglob('*')] if source.is_dir() else [source]
            require(not any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in paths), 'snapshot symlink/special file rejected')
            if source.is_dir():
                shutil.copytree(source, destination / name)
            else:
                shutil.copy2(source, destination / name)
        return destination

    def restore_snapshot(self, snap):
        for name in (COMPOSE, '.env', 'configuration', 'scripts'):
            source = snap / name
            target = self.service / name
            if source.is_dir():
                for path in sorted(target.rglob('*'), key=lambda p: len(p.parts), reverse=True):
                    if not (source / path.relative_to(target)).exists():
                        path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
                for path in [source, *source.rglob('*')]:
                    destination = target / path.relative_to(source)
                    exists = destination.exists()
                    if path.is_dir():
                        destination.mkdir(exist_ok=True)
                    else:
                        shutil.copyfile(path, destination)
                    if not exists:
                        destination.chmod(stat.S_IMODE(path.stat().st_mode))
            elif source.is_file():
                shutil.copyfile(source, target)
            elif target.exists() and name == 'scripts':
                shutil.rmtree(target)

    def event(self, stage, message, **values):
        with self.lock:
            task = self.state['task']
            task.update(stage=stage, message=message, **values)
            task['logs'].append(timestamp() + ' ' + stage + ' ' + message)
            task['logs'] = task['logs'][-200:]
            self.save()
            with (self.home / (task['id'] + '.log')).open('a') as stream:
                stream.write(timestamp() + ' ' + stage + ' ' + message + '\n')

    def start_upgrade(self, request):
        require(isinstance(request, dict) and set(request) == {'target_commit', 'source', 'operator'}, 'invalid upgrade request')
        require(request['source'] in ('archive', 'registry') and re.fullmatch(COMMIT, request['target_commit'] or ''), 'invalid upgrade source/commit')
        require(isinstance(request['operator'], str) and re.fullmatch(r'[\w@.:-]{1,100}', request['operator']), 'invalid operator')
        require(self.operation.acquire(blocking=False), 'another operation is active')
        try:
            status = self.status()
            require(status['can_upgrade'] and self.manifest and request['target_commit'] == status['target_commit'], status['block_reason'] or 'check first')
            require(request['source'] in (['archive', 'registry'] if 'registry' in self.entry else ['archive']), 'source unavailable for this release')
            self.state['task'] = dict(id=uuid.uuid4().hex, status='queued', stage='queued', message='升级已排队', error=None, logs=[], **request)
            self.save()
            threading.Thread(target=self.upgrade, daemon=True).start()
            return self.status()['task']
        except Exception:
            self.operation.release()
            raise

    def rendered(self, compose, env):
        # External Compose inclusion is deliberately unsupported in this minimal updater.
        raw = compose.read_text()
        require(not re.search(r'(?m)^\s*(include|extends|provider|hooks|post_start|pre_stop|develop)\s*:', raw), 'unsupported compose execution/inclusion feature')
        config = json.loads(self.compose(compose, env, ['config', '--format', 'json']))
        service = config['services']['chirpstack']
        require(not any(k in service for k in ('build', 'develop', 'post_start', 'pre_stop', 'provider', 'extends')), 'unsupported chirpstack hooks/build/provider')
        require(not any(mount['target'] in ('/usr', '/usr/bin', '/usr/bin/chirpstack') for mount in service.get('volumes', [])), 'application program override mount rejected')
        require(not service.get('env_file') and not config.get('include'), 'external compose inputs unsupported')
        require(not config.get('configs') and not config.get('secrets'), 'external configs/secrets unsupported')
        return config

    def archive_image_id(self, archive):
        actual = self.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', self.entry['reference']])
        require(re.fullmatch(IMAGE, actual), 'invalid loaded image identity')
        if actual == self.entry['image_id']:
            return actual
        # Docker's containerd store can expose the OCI manifest digest as .Id.
        with tarfile.open(archive, 'r:*') as saved:
            def blob(image_id):
                name = 'blobs/sha256/' + image_id[7:]
                members = [member for member in saved.getmembers() if member.name == name]
                require(len(members) == 1 and members[0].isfile() and members[0].size <= 1024 * 1024,
                        'missing or invalid image identity blob')
                with saved.extractfile(members[0]) as stream:
                    data = stream.read()
                require('sha256:' + hashlib.sha256(data).hexdigest() == image_id, 'image identity blob digest mismatch')
                return data
            manifest = json.loads(blob(actual))
            require(manifest.get('schemaVersion') == 2 and
                    manifest.get('mediaType') in ('application/vnd.oci.image.manifest.v1+json',
                                                  'application/vnd.docker.distribution.manifest.v2+json') and
                    manifest.get('config', {}).get('digest') == self.entry['image_id'],
                    'loaded image config identity mismatch')
            blob(self.entry['image_id'])
        return actual

    def remove_added_services(self, target, previous, compose, env):
        added = sorted(set(target['services']) - set(previous['services']) - {'cartsbl-updater'})
        if added:
            self.compose(compose, env, ['rm', '--stop', '--force', *added])

    def rollback_images(self, config):
        frozen = copy.deepcopy(config)
        frozen['services'].pop('cartsbl-updater', None)
        ids = self.compose(self.service / COMPOSE, self.service / '.env', ['ps', '--all', '--quiet', *frozen['services']]).split()
        require(ids, 'rollback containers missing')
        infos = json.loads(self.run(['docker', 'inspect', *ids]))
        for name, service in frozen['services'].items():
            images = {info['Image'] for info in infos if info['Config'].get('Labels', {}).get('com.docker.compose.service') == name}
            require(len(images) == 1 and re.fullmatch(IMAGE, next(iter(images))), 'rollback image unavailable: ' + name)
            service['image'] = images.pop()
        return frozen

    def pin_images(self, config):
        frozen = copy.deepcopy(config)
        frozen['services'].pop('cartsbl-updater', None)
        for service in frozen['services'].values():
            require('image' in service and not service.get('build'), 'all business services require preloaded images')
            image_id = self.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', service['image']])
            require(re.fullmatch(IMAGE, image_id), 'invalid service image identity')
            service['image'] = image_id
        return frozen

    def stack_healthy(self, config, compose, env):
        ids = self.compose(compose, env, ['ps', '--all', '--quiet', *config['services']]).split()
        require(ids, 'business containers missing')
        infos = json.loads(self.run(['docker', 'inspect', *ids]))
        for name, service in config['services'].items():
            containers = [info for info in infos if info['Config'].get('Labels', {}).get('com.docker.compose.service') == name]
            require(containers, 'missing service: ' + name)
            for info in containers:
                state = info['State']
                require(info['Image'] == service['image'], 'service image mismatch: ' + name)
                require(state.get('Health', {}).get('Status', 'healthy') == 'healthy', 'service unhealthy: ' + name)
                require(state['Running'] or service.get('restart') == 'no' and state.get('ExitCode') == 0,
                        'service not running: ' + name)

    def wait_healthy(self, image_id, expected_version):
        for attempt in range(30):
            try:
                require(self.identity()['Image'] == image_id and self.verify_current() == expected_version, 'health image/version mismatch')
                self.check_health()
                return
            except Exception:
                if attempt == 29:
                    raise RuntimeError('health image/version verification timed out')
                time.sleep(2)

    def upgrade(self):
        snap = None
        changed = False
        old_info = None
        old_version = None
        pulled = False
        try:
            self.event('preflight', '验证运行身份与已确认的镜像发布提交', status='running')
            old_version = self.verify_current()
            require(old_version == self.state['current_version'], 'running version changed; check again')
            task = self.state['task']
            commit = task['target_commit']
            self.git_preflight(commit)
            old_info = self.identity()
            snap = self.snapshot(task['id'])
            old_config = self.rollback_images(self.rendered(snap / 'docker-compose.yml', snap / '.env'))
            old_config['services']['chirpstack']['image'] = old_info['Image']
            (snap / 'rollback.json').write_text(json.dumps(old_config))
            (snap / 'identity.json').write_text(json.dumps(dict(image_id=old_info['Image'], version=old_version)))
            self.run(['docker', 'tag', old_info['Image'], 'cartsbl-updater-rollback:' + task['id']])
            self.event('snapshot', '配置与旧镜像身份已保存；不包含数据库备份')
            env = snap / '.env'
            self.event('pull', 'git pull --ff-only 更新部署仓库，失败最多重试两次')
            pulled = True
            self.pull_release(commit)
            self.event('image', '导入或拉取固定镜像并核实 image_id')
            if task['source'] == 'archive':
                require(relative_path(self.entry['archive']['path']).parts[:2] == ('upgrade', 'images'), 'archive must be under upgrade/images')
                archive = verify_archive(self.repo, self.entry['archive'])
                self.run(['docker', 'load', '--input', str(archive)])
                image_id = self.archive_image_id(archive)
            else:
                self.run(['docker', 'pull', '--platform', 'linux/' + architecture(), self.entry['registry']])
                require(self.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', self.entry['registry']]) == self.entry['image_id'], 'registry image_id mismatch')
                image_id = self.entry['image_id']
            require(self.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image_id]) == image_id, 'loaded image_id mismatch')
            self.run(['docker', 'tag', image_id, self.entry['reference']])
            new_config = self.pin_images(self.rendered(self.service / COMPOSE, self.service / '.env'))
            new_config['services']['chirpstack']['image'] = image_id
            frozen = snap / 'target.json'
            frozen.write_text(json.dumps(new_config))
            self.compose(frozen, env, ['config', '--quiet'])
            self.event('activate', '整体重建业务服务，保留数据卷并排除升级器自身')
            changed = True
            self.compose(frozen, env, ['up', '-d', '--force-recreate', '--pull', 'never', *new_config['services']])
            self.wait_healthy(image_id, self.manifest['version'])
            self.stack_healthy(new_config, frozen, env)
            (self.home / 'runtime-identity.json').write_text(json.dumps({'version': self.manifest['version'], 'image_id': image_id}))
            self.state.update(current_version=self.manifest['version'], can_upgrade=False, update_available=False, error=None, block_reason='没有更高版本')
            self.event('done', '升级成功，运行版本和镜像已验证', status='succeeded')
        except Exception as exc:
            error = str(exc)
            self.state.update(can_upgrade=False, error=error, block_reason='升级失败，需检查任务记录')
            restore_error = None
            if pulled and snap:
                try:
                    self.restore_snapshot(snap)
                except Exception as restore_exc:
                    restore_error = str(restore_exc)
                    if not changed:
                        self.event('done', '配置恢复失败，必须人工处理快照及 Git 状态：' + restore_error, status='needs_attention', error=error)
                        return
            if changed and snap and old_info:
                try:
                    self.event('rollback', '恢复旧配置与镜像；不进行数据库恢复')
                    self.remove_added_services(new_config, old_config, frozen, env)
                    self.compose(snap / 'rollback.json', snap / '.env', ['config', '--quiet'])
                    self.compose(snap / 'rollback.json', snap / '.env', ['up', '-d', '--force-recreate', '--pull', 'never', *old_config['services']])
                    self.wait_healthy(old_info['Image'], old_version)
                    self.stack_healthy(old_config, snap / 'rollback.json', snap / '.env')
                    self.state['current_version'] = old_version
                    if restore_error:
                        self.event('done', '旧镜像已恢复，配置恢复失败需人工处理：' + restore_error, status='needs_attention', error=error)
                    else:
                        self.event('done', '升级失败，旧配置与镜像已恢复；Git 提交未回退，不回滚数据库', status='rolled_back', error=error)
                except Exception:
                    self.state['current_version'] = None
                    self.event('done', '自动恢复失败，必须人工处理快照及运行状态', status='needs_attention', error=error)
            else:
                self.event('done', '升级未激活；请人工核对 Git/配置状态后重新检查', status='failed', error=error)
        finally:
            with self.lock:
                self.state['history'].append(copy.deepcopy(self.state['task']))
                self.state['history'] = self.state['history'][-20:]
                self.save()
            self.operation.release()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass

    def reply(self, code, value):
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Connection', 'close')
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def do_GET(self):
        self.reply(200, self.server.app.status()) if self.path == '/status' else self.reply(404, {'error': 'not found'})

    def do_POST(self):
        if self.path not in ('/check', '/upgrade'):
            self.reply(404, {'error': 'not found'})
            return
        try:
            require(not self.headers.get('Transfer-Encoding'), 'chunked requests unsupported')
            require(len(self.headers.get_all('Content-Length', [])) <= 1, 'duplicate content length')
            size = int(self.headers.get('Content-Length', '0'))
            if size > 4096:
                self.reply(413, {'error': 'request too large'})
                return
            require(size >= 0, 'invalid content length')
            payload = self.rfile.read(size)
            require(len(payload) == size, 'incomplete request')
            request = json.loads(payload or b'{}')
            if self.path == '/check':
                require(isinstance(request, dict) and set(request) <= {'operator'}, 'check only accepts operator')
                if 'operator' in request:
                    require(isinstance(request['operator'], str) and re.fullmatch(r'[\w@.:-]{1,100}', request['operator']), 'invalid operator')
                result = self.server.app.check()
            else:
                self.server.app.start_upgrade(request)
                result = self.server.app.status()
            self.reply(202 if self.path == '/upgrade' else 200, result)
        except (ValueError, KeyError, TypeError) as exc:
            self.reply(409, {'error': str(exc)})
        except Exception:
            self.reply(500, {'error': 'local updater operation failed'})


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path, app):
        self.app = app
        super().__init__(path, Handler)


def trusted_path(path, directory=False, deployment_owner=None):
    path = Path(path)
    for candidate in [path, *path.parents]:
        info = candidate.lstat()
        require(not stat.S_ISLNK(info.st_mode), 'trusted path cannot be symlink: ' + str(candidate))
        owner_allowed = info.st_uid == 0 or (deployment_owner is not None and info.st_uid == deployment_owner[0])
        group_allowed = not info.st_mode & 0o020 or (deployment_owner is not None and info.st_gid == deployment_owner[1])
        require(owner_allowed and group_allowed and not info.st_mode & 0o002,
                'trusted path has untrusted owner or group/world write permissions: ' + str(candidate))
    require(path.is_dir() if directory else path.is_file(), 'invalid trusted path type')


def validate_checkout_permissions(repo):
    info = repo.lstat()
    deployment_owner = (info.st_uid, info.st_gid)
    trusted_path(repo, directory=True, deployment_owner=deployment_owner)
    git_dir = repo / '.git'
    trusted_path(git_dir, directory=True, deployment_owner=deployment_owner)
    for root, dirs, files in os.walk(git_dir, followlinks=False):
        for name in dirs + files:
            trusted_path(Path(root) / name, directory=(Path(root) / name).is_dir(), deployment_owner=deployment_owner)
    result = subprocess.run(['git', '-c', 'safe.directory=' + str(repo.resolve()), '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-C', str(repo), 'ls-files', '-z'], check=True, capture_output=True, timeout=30)
    for name in result.stdout.decode().split('\0'):
        if not name or name in ('upgrade/version.json', 'upgrade/version.json.sig'):
            continue
        path = safe_file(repo, name)
        # Runtime data/config are never executed by the updater. A tracked edit
        # still blocks git preflight; all release files remain signed.
        if name.startswith(('configuration/', 'data/', 'storage/')):
            continue
        trusted_path(path, deployment_owner=deployment_owner)
    for path in repo.iterdir():
        if path.name not in ('.git', 'configuration', 'data', 'storage'):
            trusted_path(path, directory=path.is_dir(), deployment_owner=deployment_owner)


def prepare_socket_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o755)
    os.chmod(path, 0o755)
    trusted_path(path, directory=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--preflight', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0, 'daemon requires root')
    os.umask(0o077)
    trusted_path(args.config)
    cfg = load_config(args.config)
    trusted_path(cfg['public_key'])
    validate_checkout_permissions(Path(cfg['repo_dir']))
    home = Path(cfg['state_dir'])
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    trusted_path(home, directory=True)
    singleton = (home / 'daemon.lock').open('a')
    fcntl.flock(singleton, fcntl.LOCK_EX | fcntl.LOCK_NB)
    app = Updater(cfg)
    app.run(['openssl', 'pkey', '-pubin', '-in', cfg['public_key'], '-noout'])
    if args.preflight:
        require(app.state['current_version'] is not None, 'running identity not verified')
        return
    socket_path = Path(cfg['socket_path'])
    require(socket_path.parent == Path('/run/cartsbl-updater'), 'socket directory must be /run/cartsbl-updater')
    prepare_socket_directory(socket_path.parent)
    if socket_path.exists():
        require(stat.S_ISSOCK(socket_path.lstat().st_mode), 'refusing to replace non-socket')
        socket_path.unlink()
    server = UnixHTTPServer(str(socket_path), app)
    os.chown(socket_path, 0, 1000)
    os.chmod(socket_path, 0o660)

    def scheduler():
        while True:
            if check_due(app.state['last_check']) and not app.operation.locked():
                try:
                    app.check()
                except Exception:
                    pass
            time.sleep(30)

    threading.Thread(target=scheduler, daemon=True).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        socket_path.unlink(missing_ok=True)


if __name__ == '__main__':
    main()

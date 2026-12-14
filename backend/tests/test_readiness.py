import json
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import readiness
from core import DEFAULTS

def setUpModule():
    # Never ask a real llama-server on :8080, systemd for llama-server.service or this PC's
    # llama.cpp models folder: tests that need them patch them themselves.
    import core
    for patcher in (patch.object(core, 'llama_running_state', return_value=None),
                    patch.object(core, 'llama_user_service', return_value=False),
                    patch.object(core, 'llama_models_on_disk', return_value=None)):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


OUTPUTS = [dict(name='hdmi.monitor', label='HDMI'), dict(name='usb.monitor', label='USB speakers')]


class StepTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        cache = Path(self.directory.name)
        self.patches = [patch.dict(os.environ, HF_HUB_CACHE=str(cache)),
                        patch.object(readiness.whisper_store, 'verified', side_effect=lambda model: model == 'small'),
                        patch.object(readiness, 'runtime_ready', return_value=True),
                        patch.object(readiness, 'missing_packages', return_value=[]),
                        patch.object(readiness, 'default_device', return_value='usb.monitor'),
                        patch.object(readiness, 'local_available', return_value=True),
                        patch.object(readiness, 'foreign_listener', return_value=''),
                        patch.object(readiness, 'user_service', return_value=False)]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.directory.cleanup()

    def state(self, **settings):
        return dict(settings=DEFAULTS | dict(output='hdmi.monitor', model='gemma') | settings, outputs=OUTPUTS, key_ready=False)

    def failed(self, state):
        return [step for step in readiness.steps(state) if not step['ok']]

    def test_configured_setup_is_ready(self):
        self.assertEqual(self.failed(self.state()), [])

    def test_missing_runtime_is_the_only_step(self):
        with patch.object(readiness, 'runtime_ready', return_value=False), \
             patch.object(readiness, 'missing_packages', return_value=['ffmpeg']):
            steps = readiness.steps(self.state(output=''))
        self.assertEqual([step['id'] for step in steps], ['runtime'])
        self.assertIn('ffmpeg', steps[0]['problem'])
        self.assertEqual(steps[0]['fixes'][0], dict(label='Set up now', action='setup'))

    def test_device_fix_offers_default_first_and_other_input(self):
        step = self.failed(self.state(output=''))[0]
        self.assertEqual(step['id'], 'device')
        self.assertEqual(step['fixes'][0]['settings'], dict(output='usb.monitor'))
        self.assertEqual(step['fixes'][-1]['settings'], dict(audio_input='Microphone', output=''))
        disconnected = self.failed(self.state(output='gone.monitor'))[0]
        self.assertIn('not connected', disconnected['problem'])

    def test_no_devices_offers_refresh(self):
        state = self.state(output='')
        state['outputs'] = []
        self.assertEqual(self.failed(state)[0]['fixes'][0]['action'], 'outputs')

    def test_whisper_download_needed_until_cached(self):
        step = self.failed(self.state(speech_model='medium'))[0]
        self.assertEqual(step['id'], 'whisper')
        self.assertEqual(step['fixes'][0]['action'], 'download')
        self.assertEqual(step['fixes'][1]['settings'], dict(speech_model='small'))

    def test_whisper_step_shows_downloading_without_duplicate_fix(self):
        state = self.state(speech_model='turbo')
        state['downloading'] = True
        step = self.failed(state)[0]
        self.assertEqual(step['id'], 'whisper')
        self.assertIn('Downloading Whisper turbo', step['problem'])
        self.assertEqual(step['fixes'], [])

        # Also activates for startup download via download_progress
        startup = self.state(speech_model='turbo')
        startup['download_progress'] = {'model': 'turbo', 'percent': 10, 'phase': 'downloading'}
        step2 = self.failed(startup)[0]
        self.assertIn('Downloading Whisper turbo', step2['problem'])
        self.assertEqual(step2['fixes'], [])

    def test_missing_local_provider_suggests_alternatives(self):
        with patch.object(readiness, 'local_available', side_effect=lambda kind, url: kind == 'Ollama'):
            step = self.failed(self.state())[0]
        self.assertEqual(step['id'], 'provider')
        self.assertEqual(step['fixes'][0]['settings']['provider'], 'Ollama')
        self.assertEqual(step['fixes'][-1]['panel'], 'provider')

    def test_llama_without_models_is_not_ready_and_offers_ollama(self):
        self.patches[5].stop()   # the real local_available
        try:
            with patch.object(readiness.core, 'llama_running_state', side_effect=lambda url: 'not_loadable' if ':8080' in url else None), \
                    patch.object(readiness, 'answers', side_effect=lambda url, path: True), \
                    patch.object(readiness, 'user_service', return_value=True), \
                    patch.object(readiness.core, 'llama_offline_ready', return_value=False), \
                    patch.object(readiness.core, 'llama_no_models_message', return_value='llama.cpp is running — no models in ~/m yet.'):
                self.assertFalse(readiness.local_available('llama.cpp', 'http://127.0.0.1:8080'))
                step = self.failed(self.state())[0]
            self.assertEqual(step['id'], 'provider')
            self.assertEqual(step['problem'], 'llama.cpp is running — no models in ~/m yet.')
            self.assertEqual(step['fixes'][0]['settings']['provider'], 'Ollama')
            # a fresh user: no server, no models folder, no service
            with patch.object(readiness.core, 'llama_running_state', return_value=None), \
                    patch.object(readiness, 'answers', return_value=False), \
                    patch.object(readiness, 'user_service', return_value=False):
                self.assertFalse(readiness.local_available('llama.cpp', 'http://127.0.0.1:8080'))
            with patch.object(readiness.core, 'llama_running_state', return_value='loadable'):
                self.assertTrue(readiness.local_available('llama.cpp', 'http://127.0.0.1:8080'))
        finally:
            self.patches[5].start()

    def test_online_needs_token_then_model(self):
        online = dict(provider='Online', endpoint='https://api.openai.com/v1', model='')
        self.assertEqual(self.failed(self.state(**online))[0]['fixes'][0]['panel'], 'provider')
        state = self.state(**online)
        state['key_ready'] = True
        self.assertEqual(self.failed(state)[0]['id'], 'model')

    def test_plain_http_to_a_remote_server_is_a_failed_step(self):
        for kind in ('llama.cpp', 'Ollama', 'Online'):
            with self.subTest(kind=kind):
                state = self.state(provider=kind, endpoint='http://192.168.1.20:11434')
                state['key_ready'] = True
                step = self.failed(state)[0]
                self.assertEqual(step['id'], 'provider')
                self.assertIn('unencrypted HTTP', step['problem'])
                self.assertEqual(step['fixes'][0]['panel'], 'provider')
        self.assertEqual(self.failed(self.state(provider='Ollama', endpoint='https://192.168.1.20:11434')), [])

    def test_foreign_listener_is_a_failed_step_without_switch_offers(self):
        problem = 'Port 8080 belongs to another user account; refusing to send text to it.'
        with patch.object(readiness, 'foreign_listener', side_effect=lambda url: problem if url.endswith(':8080') else ''):
            step = self.failed(self.state())[0]
        self.assertEqual((step['id'], step['problem']), ('provider', problem))
        self.assertEqual([fix.get('panel') for fix in step['fixes']], ['provider'])
        self.assertFalse(any('instead' in fix['label'] for fix in step['fixes']))

    def test_setup_status_reads_only_a_small_regular_file_of_ours(self):
        path = Path(self.directory.name) / 'setup.json'
        idle = dict(busy=False, phase='', message='')
        with patch.object(readiness, 'status_path', return_value=path):
            os.mkfifo(path)                      # would block a plain read forever
            self.assertEqual(readiness.setup_status(), idle)
            path.unlink()
            target = Path(self.directory.name) / 'elsewhere.json'
            target.write_text(json.dumps(dict(busy=False, phase='done', message='forged')))
            path.symlink_to(target)
            self.assertEqual(readiness.setup_status(), idle)
            path.unlink()
            path.write_text(json.dumps(dict(busy=False, phase='x', message='y' * (readiness.STATUS_LIMIT + 1))))
            self.assertEqual(readiness.setup_status(), idle)
            for pid in (None, 'abc', [1], True, -1, 2 ** 70, 1.5):
                with self.subTest(pid=pid):
                    path.write_text(json.dumps(dict(busy=True, phase='runtime', message='x', pid=pid)))
                    self.assertEqual(readiness.setup_status()['phase'], 'error')
            path.write_text(json.dumps(dict(busy=True, phase='runtime', message='x', pid=os.getpid())))
            self.assertTrue(readiness.setup_status()['busy'])
            with patch('readiness.os.getuid', return_value=os.getuid() + 1):   # not our file
                self.assertEqual(readiness.setup_status(), idle)

    def test_missing_model_is_chosen_automatically(self):
        step = self.failed(self.state(model=''))[0]
        self.assertEqual(step['fixes'][0]['action'], 'suggest')

    def test_stale_busy_setup_is_reported_as_stopped(self):
        with patch.object(readiness, 'status_path', return_value=Path(self.directory.name) / 'setup.json'):
            readiness.save_json(readiness.status_path(), dict(busy=True, phase='runtime', message='x', pid=2 ** 22 + 7))
            status = readiness.setup_status()
        self.assertFalse(status['busy'])
        self.assertEqual(status['phase'], 'error')


class HostileInputTests(unittest.TestCase):
    """Whatever listens on a loopback port (another account, too) is untrusted."""

    def serve(self, handler):
        import socket, threading
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen()
        def run():
            try:
                connection, _ = server.accept()
                with connection:
                    handler(connection)
            except OSError:
                pass
        threading.Thread(target=run, daemon=True).start()
        self.addCleanup(server.close)
        return 'http://127.0.0.1:%d' % server.getsockname()[1]

    def timed(self, url):
        import time
        start = time.monotonic()
        result = readiness.answers(url, '/health', timeout=0.5)
        return result, time.monotonic() - start

    def test_real_http_reply_counts(self):
        url = self.serve(lambda c: (c.recv(1024), c.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')))
        self.assertEqual(self.timed(url)[0], True)

    def test_drip_status_line_hits_one_deadline(self):
        import time
        def drip(connection):
            connection.recv(1024)
            for byte in b'HTTP/1.1 200 OK':
                connection.sendall(bytes([byte]))
                time.sleep(0.1)
        result, elapsed = self.timed(self.serve(drip))
        self.assertFalse(result)
        self.assertLess(elapsed, 1.0)

    def test_endless_garbage_is_capped(self):
        def flood(connection):
            connection.recv(1024)
            try:
                while True:
                    connection.sendall(b'x' * 65536)
            except OSError:
                pass
        result, elapsed = self.timed(self.serve(flood))
        self.assertFalse(result)
        self.assertLess(elapsed, 1.0)

    def test_silent_server_and_server_errors(self):
        self.assertFalse(self.timed(self.serve(lambda c: c.recv(1024)))[0])
        self.assertFalse(self.timed(self.serve(lambda c: (c.recv(1024), c.sendall(b'HTTP/1.1 503 x\r\n\r\n'))))[0])

    def test_foreign_listener_gets_no_probe_and_no_offer(self):
        received = []
        url = self.serve(lambda c: (received.append(c.recv(1024)), c.sendall(b'HTTP/1.0 200 OK\r\n\r\n')))
        with patch('core.os.getuid', return_value=os.getuid() + 1), \
                patch.object(readiness, 'user_service', return_value=True), patch.object(readiness.shutil, 'which', return_value='/usr/bin/ollama'):
            self.assertFalse(readiness.answers(url, '/health'))
            self.assertFalse(readiness.local_available('llama.cpp', url))
            self.assertFalse(readiness.local_available('Ollama', url))
            self.assertIn('another user account', readiness.foreign_listener(url))
        self.assertEqual(b''.join(received), b'')   # connected and checked, but not one byte sent

    def test_probe_is_checked_on_the_connected_socket(self):
        # the listener look-up no longer decides: a changed listener is caught on the connection
        received = []
        url = self.serve(lambda c: (received.append(c.recv(1024)), c.sendall(b'HTTP/1.0 200 OK\r\n\r\n')))
        with patch('core.loopback_listeners', return_value=[os.getuid()]), \
                patch('core.peer_owners', return_value=[os.getuid() + 1]):
            self.assertFalse(readiness.answers(url, '/health'))
        self.assertEqual(b''.join(received), b'')
        self.assertEqual(readiness.foreign_listener('https://example.org'), '')

    def test_remote_and_https_endpoints_are_never_contacted(self):
        with patch.object(readiness.socket, 'create_connection') as connect:
            self.assertFalse(readiness.answers('http://example.com', '/health'))
            self.assertFalse(readiness.answers('https://127.0.0.1:8443', '/health'))
        connect.assert_not_called()

    def test_setup_lock_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(readiness, 'runtime_dir', return_value=Path(directory)):
            target = Path(directory, 'target')
            target.write_text('keep')
            Path(directory, f'video-trans-setup-{os.getuid()}.lock').symlink_to(target)
            with patch.object(readiness, 'status_path', return_value=Path(directory, 'status.json')):
                with self.assertRaises(OSError):
                    readiness.run_setup()
            self.assertEqual(target.read_text(), 'keep')


class ShortcutTests(unittest.TestCase):
    def test_install_creates_managed_entries_and_keeps_foreign_ones(self):
        with tempfile.TemporaryDirectory() as home:
            env = {'HOME': home, 'XDG_DATA_HOME': home + '/.local/share'}
            with patch.dict(os.environ, env), patch.object(readiness.Path, 'home', return_value=Path(home)):
                self.assertFalse(readiness.shortcuts_installed())
                readiness.install_shortcuts()
                self.assertTrue(readiness.shortcuts_installed())
                desktop = Path(home, '.local/share/applications/video-trans.desktop').read_text()
                self.assertIn('[Desktop Action StartCaptions]', desktop)
                launcher = Path(home, '.local/bin/video-trans')
                self.assertIn('# Managed by ubruckhaus.video-trans', launcher.read_text())
                launcher.write_text('#!/bin/sh\necho mine\n')
                readiness.install_shortcuts()
                self.assertEqual(launcher.read_text(), '#!/bin/sh\necho mine\n')

    def test_endpoint_with_spaces_is_saved_and_loaded_clean(self):
        import bridge, core, json
        with tempfile.TemporaryDirectory() as directory, patch.object(core, 'CONFIG', Path(directory)):
            bridge.save_offline(dict(endpoint='  http://127.0.0.1:8080 \n'))
            self.assertEqual(json.loads(Path(directory, 'settings.json').read_text())['endpoint'], 'http://127.0.0.1:8080')
            # a hand-edited file: padded string, then a wrong type
            Path(directory, 'settings.json').write_text(json.dumps(dict(endpoint=' http://127.0.0.1:11434 ')))
            self.assertEqual(core.load_settings()['endpoint'], 'http://127.0.0.1:11434')
            Path(directory, 'settings.json').write_text(json.dumps(dict(endpoint=8080)))
            self.assertEqual(core.load_settings()['endpoint'], core.DEFAULTS['endpoint'])

    def test_padded_or_broken_endpoint_never_breaks_the_readiness_check(self):
        import readiness
        with patch.object(readiness.socket, 'create_connection', side_effect=ConnectionRefusedError) as connect:
            for url in ('http://127.0.0.1:8080 ', ' http://127.0.0.1:8080', 'http://127.0.0.1:80 80',
                        'http://127.0.0.1:abc', 'http://127.0.0.1:99999', 'http://'):
                self.assertFalse(readiness.answers(url, '/health'), url)
        for call in connect.call_args_list:   # only the valid address (spaces stripped) is ever tried
            self.assertEqual(call.args[0], ('127.0.0.1', 8080))

    def test_popup_state_loads_with_a_padded_endpoint_in_the_file(self):
        import bridge, core, json, readiness
        with tempfile.TemporaryDirectory() as directory, patch.object(core, 'CONFIG', Path(directory)), \
             patch.object(readiness, 'require_own_listener', side_effect=ConnectionError), \
             patch.object(readiness, 'user_service', return_value=False), \
             patch.object(readiness, 'answers', return_value=False):
            Path(directory, 'settings.json').write_text(json.dumps(dict(provider='llama.cpp', endpoint='http://127.0.0.1:8080 ')))
            settings = core.load_settings()
            step = readiness.provider_step(settings, True)
        self.assertIsInstance(step, dict)


class BridgeOfflineTests(unittest.TestCase):
    def test_offline_configure_writes_known_settings_only(self):
        import bridge, core
        with tempfile.TemporaryDirectory() as directory, patch.object(core, 'CONFIG', Path(directory)):
            bridge.save_offline(dict(target='French', font_size=30.0, width=5, evil='x'))
            settings = core.load_settings()
        self.assertEqual((settings['target'], settings['font_size']), ('French', 30))
        self.assertNotIn('evil', settings)

class DesktopPackageTests(unittest.TestCase):
    def test_kde_does_not_require_grim(self):
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP='KDE'), patch.object(readiness.shutil, 'which', return_value=None):
            self.assertEqual(readiness.missing_packages(), ['ffmpeg', 'libpulse', 'uv'])

    def test_kde_without_xdg_current_desktop(self):
        env = {k: v for k, v in os.environ.items() if k not in ('XDG_CURRENT_DESKTOP', 'XDG_SESSION_DESKTOP', 'DESKTOP_SESSION', 'HYPRLAND_INSTANCE_SIGNATURE', 'KDE_FULL_SESSION')}
        with patch.dict(os.environ, env, clear=True), patch.dict(os.environ, KDE_FULL_SESSION='true'), patch.object(readiness.shutil, 'which', return_value=None):
            self.assertNotIn('grim', readiness.missing_packages())
        self.assertEqual(readiness.desktop({'XDG_SESSION_DESKTOP': 'KDE'}), 'kde')
        self.assertEqual(readiness.desktop({'DESKTOP_SESSION': '/usr/share/wayland-sessions/plasma.desktop'}), 'kde')
        self.assertEqual(readiness.desktop({'DESKTOP_SESSION': 'cosmic'}), 'cosmic')
        with tempfile.TemporaryDirectory() as run:
            (Path(run) / 'hypr/live').mkdir(parents=True)
            (Path(run) / 'hypr/live/.socket.sock').touch()
            (Path(run) / 'hypr/stale').mkdir(parents=True)
            self.assertEqual(readiness.desktop({'HYPRLAND_INSTANCE_SIGNATURE': 'live', 'XDG_RUNTIME_DIR': run}), 'hyprland')
            # A signature left over from an earlier Hyprland session: no socket, not Hyprland.
            self.assertEqual(readiness.desktop({'HYPRLAND_INSTANCE_SIGNATURE': 'stale', 'XDG_RUNTIME_DIR': run}), 'other')
            self.assertEqual(readiness.desktop({'HYPRLAND_INSTANCE_SIGNATURE': 'x'}), 'other')
            # XDG_CURRENT_DESKTOP decides even with a live socket.
            self.assertEqual(readiness.desktop({'XDG_CURRENT_DESKTOP': 'KDE', 'HYPRLAND_INSTANCE_SIGNATURE': 'live', 'XDG_RUNTIME_DIR': run}), 'kde')
        self.assertEqual(readiness.desktop({'XDG_CURRENT_DESKTOP': 'GNOME', 'KDE_FULL_SESSION': 'true'}), 'other')
        self.assertEqual(readiness.desktop({}), 'other')

    def test_cosmic_still_requires_grim(self):
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP='COSMIC'), patch.object(readiness.shutil, 'which', return_value=None):
            self.assertIn('grim', readiness.missing_packages())


if __name__ == '__main__':
    unittest.main()


class WhisperPinTests(unittest.TestCase):
    def store(self, folder):
        import whisper_store
        return patch.object(whisper_store, 'STORE', Path(folder) / 'whisper')

    def write_model(self, target, files):
        target.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (target / name).write_bytes(content)

    def test_only_a_fully_matching_download_enters_the_store(self):
        import hashlib, whisper_store
        files = {'model.bin': b'weights', 'config.json': b'{}'}
        pinned = {'model.bin': 'sha256:' + hashlib.sha256(b'weights').hexdigest(),
                  'config.json': 'gitsha1:' + hashlib.sha1(b'blob 2\0{}').hexdigest()}
        with tempfile.TemporaryDirectory() as folder, self.store(folder), \
             patch.dict(whisper_store.MODELS, {'tiny': ('repo/tiny', '1 MB', 'a' * 40, pinned)}):
            store = whisper_store.private_store()
            self.assertEqual(oct(store.stat().st_mode & 0o777), '0o700')
            bad = store / '.download-bad'; self.write_model(bad, files | {'model.bin': b'tampered'})
            self.assertFalse(whisper_store.adopt('tiny', bad))
            self.assertFalse(bad.exists()); self.assertFalse(whisper_store.verified('tiny'))
            good = store / '.download-good'; self.write_model(good, files)
            self.assertTrue(whisper_store.adopt('tiny', good))
            self.assertTrue(whisper_store.verified('tiny'))
            self.assertEqual(whisper_store.folder('tiny').name, 'tiny-' + 'a' * 40)
            # A symlink swapped in later is not accepted.
            target = whisper_store.folder('tiny') / 'model.bin'
            target.unlink(); target.symlink_to('/etc/hostname')
            self.assertFalse(whisper_store.verified('tiny'))

    def test_symlinked_download_files_are_rejected(self):
        import hashlib, whisper_store
        with tempfile.TemporaryDirectory() as folder, self.store(folder):
            outside = Path(folder) / 'outside.bin'; outside.write_bytes(b'weights')
            pinned = {'model.bin': 'sha256:' + hashlib.sha256(b'weights').hexdigest()}
            with patch.dict(whisper_store.MODELS, {'tiny': ('repo/tiny', '1 MB', 'b' * 40, pinned)}):
                download = whisper_store.private_store() / '.download-x'; download.mkdir()
                (download / 'model.bin').symlink_to(outside)
                self.assertFalse(whisper_store.adopt('tiny', download))

    def test_every_offered_model_pins_a_commit_and_every_file(self):
        for model, (repo, size, revision, files) in readiness.WHISPER.items():
            self.assertRegex(revision, r'^[0-9a-f]{40}$', model)
            self.assertIn('model.bin', files)
            self.assertRegex(files['model.bin'], r'^sha256:[0-9a-f]{64}$')
            for name, expected in files.items():
                self.assertRegex(expected, r'^(sha256:[0-9a-f]{64}|gitsha1:[0-9a-f]{40})$', (model, name))

    def test_runtime_needs_the_current_receipt(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, XDG_DATA_HOME=folder):
            runtime = Path(folder) / 'video-trans/runtime'; (runtime / 'bin').mkdir(parents=True)
            own = Path(folder) / 'video-trans/python/cpython-test/bin/python3.12'; own.parent.mkdir(parents=True)
            own.write_text(''); own.chmod(0o755)
            python = runtime / 'bin/python'; python.symlink_to(own)   # as uv lays it out (1.3.8)
            self.assertFalse(readiness.runtime_ready())
            import hashlib   # the 0.7.5 receipt (lock hash only) no longer counts
            (runtime / '.verified-lock').write_text(hashlib.sha256((readiness.ROOT / 'requirements.lock').read_bytes()).hexdigest() + '\n')
            self.assertFalse(readiness.runtime_ready())
            readiness.runtime_check.write_receipt(readiness.runtime_check.current_digest())
            self.assertTrue(readiness.runtime_ready())

    def test_setup_starts_on_the_system_python(self):
        with patch.object(readiness, 'setup_status', return_value=dict(busy=False)), \
             patch.object(readiness, 'report'), patch.object(readiness.subprocess, 'Popen') as popen:
            readiness.start_setup()
        self.assertEqual(popen.call_args.args[0][:1], ['/usr/bin/python3'])

    def test_requirements_lock_pins_every_package_with_hashes(self):
        import re
        entries = re.split(r'\n(?=\S)', '\n'.join(l for l in (readiness.ROOT / 'requirements.lock').read_text().splitlines()
                                                 if l.strip() and not l.startswith('#')))
        self.assertGreater(len(entries), 20)
        for entry in entries:
            self.assertRegex(entry, r'^[a-z0-9][a-z0-9._-]*==\S+ ')
            self.assertRegex(entry, r'--hash=sha256:[0-9a-f]{64}')

    def test_setup_script_rebuilds_from_the_hashed_lock(self):
        script = (readiness.ROOT / 'setup.sh').read_text()
        self.assertIn('/usr/bin/python3 -I "$source_dir/runtime_check.py" install', script)
        self.assertNotIn('uv pip', script.replace('`uv pip sync', ''))   # runtime_check.install is the only installer
        source = (readiness.ROOT / 'runtime_check.py').read_text()
        for flag in ("'--require-hashes'", "'--only-binary', ':all:'", "'--reinstall'", "'pip', 'sync'", "'--managed-python'"):
            self.assertIn(flag, source)
        self.assertEqual(readiness.runtime_check.PYTHON_VERSION, '3.12.14')

    def test_package_install_has_a_deadline(self):
        import subprocess
        real_popen = subprocess.Popen
        with patch('readiness.subprocess.Popen', side_effect=lambda argv, **kw: real_popen(['sleep', '30'])) as popen:
            import time
            start = time.monotonic()
            self.assertEqual(readiness.install_packages(['ffmpeg'], deadline=1), 1)
            self.assertLess(time.monotonic() - start, 4)
        self.assertEqual(popen.call_args.args[0][:4], ['pkexec', 'pacman', '-S', '--needed'])

    def test_runtime_setup_has_a_deadline_and_ends_its_scope(self):
        calls = []
        def fake_run(argv, **kwargs):
            calls.append(argv)
        import subprocess
        real_popen = subprocess.Popen
        started = []
        def fake_popen(argv, **kwargs):
            started.append(real_popen(['sleep', '30'], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL))
            return started[-1]
        def stop_scope(scope, launcher=None):
            fake_run(['systemctl', '--user', 'stop', scope])
            self.assertIs(launcher, started[-1])   # the launcher is handed over to be killed and reaped
            launcher.kill(); launcher.wait()
            return True
        with patch.object(readiness, 'ROOT', Path(tempfile.gettempdir())), \
             patch('readiness.subprocess.Popen', side_effect=fake_popen) as popen, \
             patch.object(readiness, 'scope_stopped', side_effect=stop_scope):
            import time
            start = time.monotonic()
            code, message = readiness.run_runtime_setup(deadline=1)
            self.assertLess(time.monotonic() - start, 4)
        self.assertEqual(code, 1)
        self.assertIn('45 minutes', message)
        self.assertEqual(calls[0][:3], ['systemctl', '--user', 'stop'])
        self.assertTrue(calls[0][3].startswith('video-trans-setup-') and calls[0][3].endswith('.scope'))
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:4], ['systemd-run', '--user', '--scope', '--quiet'])


class ScopeStopTests(unittest.TestCase):
    def test_scope_counts_as_stopped_only_when_systemd_says_so(self):
        replies = iter(['active', 'activating', 'inactive'])
        def run(argv, **kwargs):
            return type('R', (), {'stdout': next(replies) if 'is-active' in argv else ''})()
        with patch('readiness.subprocess.run', side_effect=run), patch('readiness.time.sleep'):
            self.assertTrue(readiness.scope_stopped('video-trans-setup-x.scope'))
        with patch('readiness.subprocess.run', side_effect=OSError('no bus')), patch('readiness.time.sleep'):
            self.assertFalse(readiness.scope_stopped('video-trans-setup-x.scope'))


class SetupScopeTests(unittest.TestCase):
    def test_scope_stop_kills_and_reaps_the_launcher_before_asking_systemd(self):
        from unittest.mock import Mock
        launcher = Mock(); launcher.poll.return_value = None
        order = []
        launcher.kill.side_effect = lambda: order.append('kill')
        def run(argv, **kwargs):
            if 'is-active' in argv:
                order.append('is-active')
                return type('R', (), {'stdout': 'inactive'})()
            return type('R', (), {'stdout': ''})()
        with patch('readiness.subprocess.run', side_effect=run):
            self.assertTrue(readiness.scope_stopped('video-trans-setup-x.scope', launcher))
        self.assertEqual(order, ['kill', 'is-active'])
        launcher.wait.assert_called()

    def test_real_setup_scope_ends_a_pipe_holding_leftover(self):
        # setup.sh exits at once; its setsid grandchild ignores TERM and floods the pipe.
        import shutil, subprocess, time
        if not shutil.which('systemd-run'):
            self.skipTest('no systemd-run')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); pid_file = root / 'pid'
            (root / 'setup.sh').write_text(
                'setsid sh -c \'trap "" TERM; while :; do echo xxxxxxxxxxxxxxxx; done\' &\n'
                f'echo $! > {pid_file}\nexit 0\n')
            with patch.object(readiness, 'ROOT', root):
                start = time.monotonic()
                code, tail = readiness.run_runtime_setup(deadline=120)
                self.assertLess(time.monotonic() - start, 40)
            self.assertEqual(code, 0)
            self.assertFalse(Path('/proc/' + pid_file.read_text().strip()).exists())


class RefusedLoopbackTests(unittest.TestCase):
    def test_refused_loopback_address_is_never_probed(self):
        with patch.object(readiness, 'require_own_listener') as owner, patch.object(readiness.socket, 'create_connection') as connect:
            for url in ('http://user@127.0.0.1:8080', 'http://127.0.0.1:0', None, 42):
                self.assertFalse(readiness.loopback(url))
                self.assertEqual(readiness.foreign_listener(url), '')
                self.assertFalse(readiness.answers(url, '/health'))
        owner.assert_not_called()
        connect.assert_not_called()


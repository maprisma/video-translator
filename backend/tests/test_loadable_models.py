"""Only loadable llama.cpp models count (mirrors Maprisma Kit 0.4.3 loadable_models_test.dart).
No real llama-server is asked: requests, systemctl and the config folder are all faked."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core
from core import (DEFAULTS, Provider, local_provider_choice, local_server_model_loadable,
                  loadable_local_server_models, local_server_models_state, llama_models_dir,
                  llama_models_on_disk, llama_no_models_message, home_short)

BASE = ['llama-server', '--host', '127.0.0.1', '--port', '41000']


def router(source, args, value='unloaded'):
    return {'id': 'm', 'object': 'model', 'source': source, 'status': {'value': value, 'args': args}}


class LoadableRuleTests(unittest.TestCase):
    def test_preset_without_a_model_file_is_not_loadable(self):
        self.assertFalse(local_server_model_loadable(router('preset', BASE + ['--alias', 'qwen3-8b', '--ctx-size', '8192'])))

    def test_models_dir_row_is_loadable(self):
        self.assertTrue(local_server_model_loadable(router('models_dir', BASE + ['--model', '/m/q.gguf'])))
        self.assertTrue(local_server_model_loadable(router('models_dir', BASE)))

    def test_preset_that_names_a_model_is_loadable(self):
        for a in (['-m', '/m/a.gguf'], ['--model', '/m/a.gguf'], ['--model=/m/a.gguf'], ['-m=/m/a.gguf'],
                  ['-hf', 'org/repo:Q4_K_M'], ['--hf-repo', 'org/repo'], ['--hf-repo=org/repo'],
                  ['-mu', 'https://x/a.gguf'], ['--model-url=https://x/a.gguf'], ['-dr', 'ai/gemma3'],
                  ['--docker-repo', 'ai/gemma3:Q4'], ['--docker-repo=ai/gemma3'], ['--gpt-oss-20b-default'],
                  ['--fim-qwen-1.5b-default'], ['--alias', 'x', '--model', '/m/a.gguf']):
            self.assertTrue(local_server_model_loadable(router('preset', BASE + a)), a)

    def test_look_alike_flags_and_empty_values_do_not_count(self):
        for a in (['--models-dir', '/m'], ['--models-preset', '/m/models.ini'], ['--model='], ['--model', ''],
                  ['--model'], ['--alias', '--model'], ['--alias', '--model', '/m/a.gguf'], ['-a', '-m', '/m/a.gguf'],
                  ['--alias', '--gpt-oss-20b-default'], ['--model', '   '], ['--model=  '],
                  ['--model', '--ctx-size', '8192'], ['--model=-x'], ['--spec-default']):
            self.assertFalse(local_server_model_loadable(router('preset', BASE + a)), a)

    def test_status_value_decides_live_and_missing_models(self):
        for v in ('loaded', 'loading', 'sleeping'):
            self.assertTrue(local_server_model_loadable(router('preset', BASE, v)), v)
        for v in ('incomplete', 'downloading', 'download_failed', 'failed'):
            self.assertFalse(local_server_model_loadable(router('cache', BASE + ['--hf-repo', 'org/repo'], v)), v)
        self.assertFalse(local_server_model_loadable(router('preset', BASE)))
        self.assertTrue(local_server_model_loadable(router('cache', BASE)))
        self.assertTrue(local_server_model_loadable(router('preset', BASE + ['-m', '/m/a.gguf'], 'odd')))
        self.assertFalse(local_server_model_loadable({'id': 'x', 'source': 'preset', 'status': {'args': BASE}}))

    def test_rows_without_status_are_loadable(self):
        self.assertTrue(local_server_model_loadable({'id': 'qwen.gguf', 'object': 'model', 'owned_by': 'llamacpp', 'meta': {}}))
        self.assertTrue(local_server_model_loadable({'id': 'qwen3-8b', 'object': 'model', 'owned_by': 'organization_owner'}))
        self.assertTrue(local_server_model_loadable({'id': 'llama3:8b', 'object': 'model', 'created': 1, 'owned_by': 'library'}))

    def test_malformed_rows(self):
        self.assertTrue(local_server_model_loadable({'id': 'x', 'status': 'loaded'}))
        self.assertFalse(local_server_model_loadable({'id': 'x', 'status': {}}))
        self.assertFalse(local_server_model_loadable({'id': 'x', 'status': {'args': 'llama-server -m a.gguf'}}))
        self.assertFalse(local_server_model_loadable({'id': 'x', 'status': {'args': [1, None, '-m', 2]}}))
        self.assertFalse(local_server_model_loadable({'id': 'x', 'source': 7, 'status': {'args': []}}))
        self.assertFalse(local_server_model_loadable({'id': 'x', 'source': '', 'status': {'args': []}}))
        self.assertFalse(local_server_model_loadable({'id': 'x', 'status': {'value': ['odd'], 'args': []}}))

    def test_list_and_state(self):
        preset = router('preset', BASE + ['--alias', 'a'])
        found = router('models_dir', BASE + ['--model', '/m/b.gguf'])
        rows = [preset, 'junk', None, 3, found]
        self.assertEqual(loadable_local_server_models(rows), [found])
        self.assertEqual(local_server_models_state(rows), 'loadable')
        self.assertEqual(local_server_models_state([preset, 'junk']), 'not_loadable')
        self.assertEqual(loadable_local_server_models([preset]), [])
        self.assertEqual(local_server_models_state([]), 'none')
        self.assertEqual(local_server_models_state(['junk']), 'none')

    def test_shortcut_and_value_edge_cases(self):
        row = lambda args: {'source': 'preset', 'status': {'value': 'unloaded', 'args': args}}
        self.assertTrue(local_server_model_loadable(row(['llama-server', '--fim-qwen-7b-spec'])))
        self.assertFalse(local_server_model_loadable(row(['llama-server', '--default'])))
        self.assertFalse(local_server_model_loadable(row(['llama-server', '---default'])))
        self.assertFalse(local_server_model_loadable(row(['llama-server', '--model', ' --ctx-size'])))
        self.assertFalse(local_server_model_loadable(row(['llama-server', '--model= -x'])))


class ModelsDirTests(unittest.TestCase):
    HOME = '/home/u'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def read(self, text, env=None):
        os.makedirs(self.dir + '/llama.cpp', exist_ok=True)
        Path(self.dir + '/llama.cpp/server.env').write_text(text)
        return llama_models_dir(config_home=self.dir, env={'HOME': self.HOME} if env is None else env)

    def test_missing_file_is_none(self):
        self.assertIsNone(llama_models_dir(config_home=self.dir, env={'HOME': self.HOME}))

    def test_default_path_from_xdg_config_home(self):
        self.read('LLAMA_ARG_MODELS_DIR=/x\n')
        self.assertEqual(llama_models_dir(env={'HOME': self.HOME, 'XDG_CONFIG_HOME': self.dir}), '/x')
        self.assertIsNone(llama_models_dir(env={'HOME': self.dir, 'XDG_CONFIG_HOME': 'rel'}))
        self.assertIsNone(llama_models_dir(env={'XDG_CONFIG_HOME': self.dir}))
        self.assertIsNone(llama_models_dir(env={'HOME': '', 'XDG_CONFIG_HOME': self.dir}))

    def test_symlink_oversized_and_non_utf8(self):
        real = Path(self.dir + '/real.env')
        real.write_text('LLAMA_ARG_MODELS_DIR=/s\n')
        os.makedirs(self.dir + '/llama.cpp')
        os.symlink(real, self.dir + '/llama.cpp/server.env')
        self.assertEqual(llama_models_dir(config_home=self.dir, env={'HOME': self.HOME}), '/s')
        os.remove(self.dir + '/llama.cpp/server.env')
        self.assertIsNone(self.read('LLAMA_ARG_MODELS_DIR=/a\n' + '#' * 70000 + '\n'))
        Path(self.dir + '/llama.cpp/server.env').write_bytes(b'\xff\xfe\n')
        self.assertIsNone(llama_models_dir(config_home=self.dir, env={'HOME': self.HOME}))

    def test_plain_quoted_export_last_wins(self):
        self.assertEqual(self.read('LLAMA_ARG_HOST=127.0.0.1\nLLAMA_ARG_MODELS_DIR=/mnt/Data/Ai/Models\n'), '/mnt/Data/Ai/Models')
        self.assertEqual(self.read('# c\nexport LLAMA_ARG_MODELS_DIR="/a b"\nLLAMA_ARG_MODELS_DIR=\'/c\'\n'), '/c')
        self.assertEqual(self.read('export\tLLAMA_ARG_MODELS_DIR=/t\n'), '/t')
        self.assertEqual(self.read('export   LLAMA_ARG_MODELS_DIR="/q" \n'), '/q')
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=/m # my models\n'), '/m')
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR="/a #b" # c\n'), '/a #b')
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=/x#y\n'), '/x#y')

    def test_expands_home_outside_single_quotes(self):
        h = self.HOME
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=~/models\n'), h + '/models')
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=$HOME/m\n'), h + '/m')
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR="${HOME}/m"\n'), h + '/m')
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=~\n'), h)
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=$HOME\n'), h)
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=${HOME}\n'), h)
        self.assertEqual(self.read("LLAMA_ARG_MODELS_DIR='$HOME/m'\n"), '$HOME/m')
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=$HOMEX/m\n'), '$HOMEX/m')
        self.assertIsNone(self.read('LLAMA_ARG_MODELS_DIR=~/m\n', env={}))
        self.assertEqual(self.read('LLAMA_ARG_MODELS_DIR=/p\n', env={}), '/p')

    def test_empty_blank_or_absent_value_is_none(self):
        for text in ('LLAMA_ARG_MODELS_DIR=\nLLAMA_ARG_PORT=1\n', 'LLAMA_ARG_MODELS_DIR=   \n',
                     'LLAMA_ARG_MODELS_DIR="  "\n', 'LLAMA_ARG_MODELS_DIR= # none\n', 'LLAMA_ARG_PORT=1\n'):
            self.assertIsNone(self.read(text), text)

    def test_models_on_disk_and_message(self):
        env = {'HOME': self.dir, 'XDG_CONFIG_HOME': self.dir + '/config'}
        self.assertIsNone(llama_models_on_disk(env=env))   # no folder configured
        self.assertEqual(llama_no_models_message(env=env), 'llama.cpp is running — no models in its model folder yet.')
        os.makedirs(self.dir + '/config/llama.cpp')
        Path(self.dir + '/config/llama.cpp/server.env').write_text('LLAMA_ARG_MODELS_DIR=~/models\n')
        self.assertFalse(llama_models_on_disk(env=env))    # fresh user: folder not even there
        self.assertEqual(llama_no_models_message(env=env), 'llama.cpp is running — no models in ~/models yet.')
        self.assertEqual(llama_no_models_message(running=False, env=env), 'llama.cpp has no models in ~/models yet.')
        os.makedirs(self.dir + '/models/sub')
        Path(self.dir + '/models/sub/mmproj-x.gguf').write_bytes(b'')
        self.assertFalse(llama_models_on_disk(env=env))
        Path(self.dir + '/models/sub/qwen.gguf').write_bytes(b'')
        self.assertTrue(llama_models_on_disk(env=env))
        self.assertEqual(home_short('/home/u/m', {'HOME': '/home/u'}), '~/m')
        self.assertEqual(home_short('/home/user', {'HOME': '/home/u'}), '/home/user')


class ProviderTests(unittest.TestCase):
    def provider(self):
        return Provider(DEFAULTS | dict(provider='llama.cpp', model=''))

    def test_preset_only_router_offers_no_models_but_says_why(self):
        provider = self.provider()
        rows = [router('preset', BASE + ['--alias', 'qwen3-8b']), router('preset', BASE + ['--alias', 'gemma'])]
        with patch.object(provider, 'request', return_value={'data': rows}), patch.object(provider, 'ensure_service'), \
                patch('core.llama_no_models_message', return_value='llama.cpp is running — no models in ~/models yet.'):
            with self.assertRaises(ValueError) as caught:
                provider.models()
        self.assertEqual(str(caught.exception), 'llama.cpp is running — no models in ~/models yet.')

    def test_only_loadable_rows_become_models(self):
        provider = self.provider()
        rows = [dict(router('preset', BASE + ['--alias', 'ghost']), id='ghost'),
                dict(router('models_dir', BASE + ['--model', '/m/gemma.gguf']), id='gemma-3-4b-it')]
        with patch.object(provider, 'request', return_value={'data': rows}), patch.object(provider, 'ensure_service'):
            self.assertEqual(provider.models(), ['gemma-3-4b-it'])

    def test_no_service_start_without_models(self):
        provider = self.provider()
        with patch.object(provider, 'request', side_effect=RuntimeError('offline')), \
                patch('core.llama_models_on_disk', return_value=False), patch('core.subprocess.run') as run:
            with self.assertRaises(ValueError) as caught:
                provider.ensure_service()
        run.assert_not_called()
        self.assertIsNone(provider.started_service)
        self.assertIn('no models', str(caught.exception))

    def test_service_starts_when_models_exist(self):
        provider = self.provider()
        with patch.object(provider, 'request', side_effect=[RuntimeError('offline'), {'status': 'ok'}]), \
                patch('core.llama_models_on_disk', return_value=True), \
                patch('core.subprocess.run', return_value=Mock(returncode=0)) as run:
            provider.ensure_service()
        self.assertIn(['systemctl', '--user', 'start', 'llama-server.service'], [c.args[0] for c in run.call_args_list])


class AutomaticTests(unittest.TestCase):
    def which(self, *names):
        return lambda name: '/bin/' + name if name in names else None

    def test_llama_without_models_is_skipped_for_ollama(self):
        with patch('core.shutil.which', side_effect=self.which('llama-server', 'ollama')):
            self.assertEqual(local_provider_choice('Online', llama_ready=lambda: False), 'Ollama')
            self.assertEqual(local_provider_choice('llama.cpp', llama_ready=lambda: False), 'Ollama')
            self.assertEqual(local_provider_choice('Online', llama_ready=lambda: True), 'llama.cpp')
            self.assertEqual(local_provider_choice('llama.cpp', llama_ready=lambda: True), 'llama.cpp')
            self.assertEqual(local_provider_choice('Ollama', llama_ready=lambda: True), 'Ollama')

    def test_llama_only_without_models_is_not_picked(self):
        with patch('core.shutil.which', side_effect=self.which('llama-server')), \
                patch('core.llama_no_models_message', return_value='llama.cpp has no models in ~/m yet.'):
            with self.assertRaises(ValueError) as caught:
                local_provider_choice('Online', llama_ready=lambda: False)
            self.assertIn('no models', str(caught.exception))
            # an explicit llama.cpp choice stays when there is nothing else to pick
            self.assertEqual(local_provider_choice('llama.cpp', llama_ready=lambda: False), 'llama.cpp')

    def test_default_readiness_reads_the_models_folder(self):
        which = patch('core.shutil.which', side_effect=self.which('llama-server', 'ollama'))
        offline = patch('core.llama_running_state', return_value=None)
        with which, offline, patch('core.llama_models_on_disk', return_value=False):
            self.assertEqual(local_provider_choice('Online'), 'Ollama')
        # no folder configured and no llama-server.service: a fresh user, Ollama is picked
        with which, offline, patch('core.llama_models_on_disk', return_value=None), \
                patch('core.llama_user_service', return_value=False):
            self.assertEqual(local_provider_choice('Online'), 'Ollama')
            self.assertEqual(local_provider_choice('llama.cpp'), 'Ollama')
        # no folder configured but a service the user set up: its models are listed once it runs
        with which, offline, patch('core.llama_models_on_disk', return_value=None), \
                patch('core.llama_user_service', return_value=True):
            self.assertEqual(local_provider_choice('Online'), 'llama.cpp')

    def test_a_running_router_decides_by_its_list(self):
        which = patch('core.shutil.which', side_effect=self.which('llama-server', 'ollama'))
        # stale presets while server.env is missing or disagrees: skipped for Ollama
        with which, patch('core.llama_running_state', return_value='not_loadable'), \
                patch('core.llama_models_on_disk', return_value=True), patch('core.llama_user_service', return_value=True):
            self.assertEqual(local_provider_choice('Online'), 'Ollama')
        with which, patch('core.llama_running_state', return_value='loadable'), \
                patch('core.llama_models_on_disk', return_value=None), patch('core.llama_user_service', return_value=False):
            self.assertEqual(local_provider_choice('Online'), 'llama.cpp')


class RunningStateTests(unittest.TestCase):
    """llama_running_state against a fake router on a free loopback port (never :8080)."""
    def serve(self, body):
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def test_states(self):
        from core import llama_running_state
        preset = router('preset', BASE + ['--alias', 'x'])
        found = router('models_dir', BASE + ['--model', '/m/a.gguf'])
        self.assertEqual(llama_running_state(self.serve({'data': [preset]})), 'not_loadable')
        self.assertEqual(llama_running_state(self.serve({'data': [preset, found]})), 'loadable')
        self.assertEqual(llama_running_state(self.serve({'data': []})), 'none')
        self.assertIsNone(llama_running_state(self.serve({'status': 'ok'})))   # no model list
        self.assertIsNone(llama_running_state('https://example.com'))           # never remote
        # padded address works; bad or zero ports are no server (never port 80, never an error)
        self.assertEqual(llama_running_state(self.serve({'data': [found]}) + ' '), 'loadable')
        self.assertIsNone(llama_running_state('http://127.0.0.1:99999'))
        self.assertIsNone(llama_running_state('http://127.0.0.1:0'))

    def test_no_proxy_and_no_redirect(self):
        from core import llama_running_state
        url = self.serve({'data': [router('models_dir', BASE + ['--model', '/m/a.gguf'])]})
        # a proxy in the environment is never used for the loopback probe
        with patch.dict(os.environ, http_proxy='http://127.0.0.1:9', HTTP_PROXY='http://127.0.0.1:9', no_proxy='', NO_PROXY=''):
            self.assertEqual(llama_running_state(url), 'loadable')
        # a redirect (to anywhere) is not followed
        import http.server
        import threading

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', url + '/v1/models')
                self.end_headers()

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertIsNone(llama_running_state(f'http://127.0.0.1:{server.server_port}'))

    def test_non_http_listener_is_no_server(self):
        """A plain TCP service on the port (no HTTP answer) is no llama.cpp, not a crash."""
        import socket
        import threading
        from core import llama_running_state
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(4)
        self.addCleanup(listener.close)

        def banner():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                with conn:
                    conn.sendall(b'NOT_HTTP_BANNER\r\n')
        threading.Thread(target=banner, daemon=True).start()
        self.assertIsNone(llama_running_state(f'http://127.0.0.1:{listener.getsockname()[1]}'))

    def test_no_service_start_for_a_fresh_user(self):
        provider = Provider(DEFAULTS | dict(provider='llama.cpp', model=''))
        with patch.object(provider, 'request', side_effect=RuntimeError('offline')), \
                patch('core.llama_models_on_disk', return_value=None), patch('core.llama_user_service', return_value=False), \
                patch('core.subprocess.run') as run:
            with self.assertRaises(ValueError) as caught:
                provider.ensure_service()
        run.assert_not_called()
        self.assertIn('no models', str(caught.exception))


if __name__ == '__main__':
    unittest.main()

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import auto_bright, caption_colors, backdrop_for, next_text_color, DEFAULTS as CORE_DEFAULTS
from core import Provider, capture_command, playback_outputs, microphone_inputs, clean_translation, save_json, DEFAULTS, suggest_model, read_theme, local_provider_choice


def setUpModule():
    # Never read the real llama.cpp models folder: provider tests must not depend on this PC.
    # Nor ask a real llama-server or systemd: no server answers, a user service is set up.
    for patcher in (patch('core.llama_models_on_disk', return_value=None),
                    patch('core.llama_running_state', return_value=None),
                    patch('core.llama_user_service', return_value=True)):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class PlaybackTests(unittest.TestCase):
    def test_only_sink_monitors_are_discovered(self):
        sinks = [dict(name='speakers', description='Speakers', monitor_source='speakers.monitor'),
                 dict(name='bad', monitor_source=42)]
        with patch('core.subprocess.run', return_value=Mock(stdout=json.dumps(sinks))) as run:
            self.assertEqual(playback_outputs(), [dict(name='speakers.monitor', label='Speakers')])
            self.assertEqual(run.call_args.args[0], ['pactl', '--format=json', 'list', 'sinks'])

    def test_microphone_and_stale_monitor_rejected(self):
        with patch('core.playback_outputs', return_value=[dict(name='speakers.monitor')]):
            for source in ('default', 'alsa_input.microphone', 'stale.monitor', ''):
                with self.assertRaises(ValueError):
                    capture_command(source)

    def test_filters_are_on_capture_and_can_be_disabled(self):
        with patch('core.playback_outputs', return_value=[dict(name='speakers.monitor')]):
            command = capture_command('speakers.monitor')
            self.assertEqual(command[command.index('-i') + 1], 'speakers.monitor')
            self.assertIn('afftdn', command[command.index('-af') + 1])
            command = capture_command('speakers.monitor', False)
            self.assertNotIn('afftdn', command[command.index('-af') + 1])

    def test_microphone_requires_explicit_mode(self):
        with patch('core.microphone_inputs', return_value=[dict(name='alsa_input.mic')]), patch('core.playback_outputs', return_value=[dict(name='speakers.monitor')]):
            with self.assertRaises(ValueError):
                capture_command('alsa_input.mic')
            command = capture_command('alsa_input.mic', input_kind='Microphone')
            self.assertEqual(command[command.index('-i') + 1], 'alsa_input.mic')
            with self.assertRaises(ValueError):
                capture_command('speakers.monitor', input_kind='Microphone')

    def test_microphone_list_excludes_monitors(self):
        sources = [dict(name='mic', monitor_of_sink=None), dict(name='sink.monitor', monitor_of_sink=1),
                   dict(name='renamed-monitor', monitor_of_sink=2)]
        with patch('core.subprocess.run', return_value=Mock(stdout=json.dumps(sources))):
            self.assertEqual(microphone_inputs(), [dict(name='mic', label='mic')])


class ProviderTests(unittest.TestCase):
    def provider(self, kind='llama.cpp'):
        return Provider(DEFAULTS | dict(provider=kind, model='translator'))

    def test_llama_translation_and_owned_model_unload(self):
        provider = self.provider()
        responses = [{'data': [{'id': 'translator', 'status': {'value': 'unloaded'}},
                               {'id': 'shared', 'status': {'value': 'loaded'}}]},
                     {'choices': [{'message': {'content': '<think>hidden</think> Guten Tag.'}}]},
                     {'success': True}]
        with patch.object(provider, 'request', side_effect=responses) as request, patch.object(provider, 'ensure_service'):
            self.assertEqual(provider.translate('Hello.', 'en'), 'Guten Tag.')
            provider.close()
            self.assertEqual(request.call_args.args, ('/models/unload', {'model': 'translator'}))
            body = request.call_args_list[1].args[1]
            self.assertEqual(body['messages'][1]['content'], 'Hello.')
            self.assertIn('German', body['messages'][0]['content'])

    def test_preloaded_model_is_not_unloaded(self):
        provider = self.provider()
        provider.snapshot_known = True
        provider.preloaded = {'translator'}
        provider.used_models = {'translator'}
        with patch.object(provider, 'request') as request:
            provider.close()
            request.assert_not_called()

    def test_ollama_unload_protocol(self):
        provider = self.provider('Ollama')
        provider.used_models = {'translator'}
        with patch.object(provider, 'request') as request:
            provider.close()
            self.assertEqual(request.call_args.args, ('/api/generate', dict(model='translator', keep_alive=0, stream=False)))

    def test_online_never_unloads_or_starts_local_service(self):
        provider = self.provider('Online')
        provider.used_models = {'translator'}
        with patch.object(provider, 'request') as request, patch('core.subprocess.run') as run:
            provider.ensure_service()
            provider.close()
            request.assert_not_called()
            run.assert_not_called()

    def test_owned_service_stops_even_when_unload_fails(self):
        provider = self.provider()
        provider.started_service = 'llama-server.service'
        provider.used_models = {'translator'}
        with patch.object(provider, 'request', side_effect=RuntimeError('offline')), patch('core.subprocess.run', return_value=Mock(returncode=0)) as run:
            self.assertTrue(provider.close())
            self.assertEqual(run.call_args.args[0], ['systemctl', '--user', 'stop', 'llama-server.service'])

    def test_existing_unhealthy_service_not_claimed(self):
        provider = self.provider()
        with patch.object(provider, 'request', side_effect=[RuntimeError(), {'status': 'ok'}]), patch('core.subprocess.run', return_value=Mock(returncode=0)):
            provider.ensure_service()
            self.assertIsNone(provider.started_service)
        provider.close()

    def test_remote_credentials_require_tls(self):
        with self.assertRaises(ValueError):
            Provider(DEFAULTS | dict(provider='Online', endpoint='http://example.org'), 'secret')

    def test_credentials_file_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'credentials.json'
            save_json(path, {'token': 'secret'})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text()), {'token': 'secret'})

    def test_credentials_ignore_predictable_temp_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'credentials.json'
            victim = Path(directory) / 'other.json'
            victim.write_text('unchanged')
            path.with_suffix('.tmp').symlink_to(victim)
            save_json(path, {'token': 'secret'})
            self.assertEqual(victim.read_text(), 'unchanged')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text()), {'token': 'secret'})

    def test_credentials_ignore_permissive_temp_and_replace_old_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'credentials.json'
            old_temp = path.with_suffix('.tmp')
            old_temp.write_text('unchanged')
            old_temp.chmod(0o666)
            path.write_text('old credentials')
            path.chmod(0o644)
            save_json(path, {'token': 'secret'})
            self.assertEqual(old_temp.read_text(), 'unchanged')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text()), {'token': 'secret'})
            self.assertEqual(list(Path(directory).glob('.credentials.json.*.tmp')), [])

    def test_failed_credentials_save_preserves_old_file_and_removes_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'credentials.json'
            save_json(path, {'token': 'old'})
            with patch('core.json.dump', side_effect=RuntimeError('write failed')):
                with self.assertRaises(RuntimeError):
                    save_json(path, {'token': 'new'})
            self.assertEqual(json.loads(path.read_text()), {'token': 'old'})
            self.assertEqual(list(Path(directory).glob('.credentials.json.*.tmp')), [])

    def test_unfinished_reasoning_not_shown(self):
        with self.assertRaises(ValueError):
            clean_translation('<think>still thinking')

    def test_no_think_prompt_not_sent_and_echoed_instructions_stripped(self):
        from core import translation_chat_template_kwargs, translation_messages
        standard = translation_messages('Hello.', 'en', 'German', model='qwen2.5:7b')
        self.assertEqual(len(standard), 2)
        self.assertEqual(standard[0]['role'], 'system')
        self.assertNotIn('/no_think', standard[0]['content'])

        # TranslateGemma on llama.cpp: raw user text + language codes in chat_template_kwargs
        # (llama-server renders the official GGUF template itself; manual prompt causes double wrapping).
        tg_llama = translation_messages('こんにちは。', 'ja', 'German', model='translategemma-4b-it.Q4_K_M', provider='llama.cpp')
        self.assertEqual(tg_llama, [{'role': 'user', 'content': 'こんにちは。'}])
        self.assertEqual(
            translation_chat_template_kwargs('ja', 'German', model='translategemma-4b-it.Q4_K_M', provider='llama.cpp'),
            {'enable_thinking': False, 'source_lang_code': 'ja', 'target_lang_code': 'de'},
        )
        self.assertEqual(
            translation_chat_template_kwargs('auto', 'German', model='translategemma-4b-it.Q4_K_M', provider='llama.cpp'),
            {'enable_thinking': False, 'source_lang_code': 'en', 'target_lang_code': 'de'},
        )
        self.assertEqual(
            translation_chat_template_kwargs('ja', 'German', model='qwen2.5:7b', provider='llama.cpp'),
            {'enable_thinking': False},
        )
        self.assertEqual(
            translation_chat_template_kwargs('ja', 'German', model='translategemma-4b-it.Q4_K_M', provider='Ollama'),
            {},
        )

        # TranslateGemma on Ollama / Online still uses the single-user official prompt format.
        tg = translation_messages('Hello.', 'en', 'German', model='translategemma-4b-it.Q4_K_M', provider='Ollama')
        self.assertEqual(len(tg), 1)
        self.assertEqual(tg[0]['role'], 'user')
        self.assertIsInstance(tg[0]['content'], str)
        self.assertIn('English (en) to German (de)', tg[0]['content'])
        self.assertTrue(tg[0]['content'].endswith('\n\n\nHello.'))
        self.assertNotIn('/no_think', tg[0]['content'])

        leaked = (
            'Übersetze den bereitgestellten Text ins Deutsche. /no_think\n\n'
            'Guten Abend, willkommen.'
        )
        self.assertEqual(clean_translation(leaked), 'Guten Abend, willkommen.')
        self.assertEqual(
            clean_translation('Bitte übersetzen Sie diesen Text ins Deutsche:\n\nGuten Abend.'),
            'Guten Abend.',
        )
        self.assertEqual(
            clean_translation('Bitte übersetzen Sie folgenden Text ins Deutsche:\n\nGuten Abend.'),
            'Guten Abend.',
        )
        self.assertEqual(
            clean_translation('Bitte übersetzen Sie folgenden Text ins Deutsche: Guten Abend.'),
            'Guten Abend.',
        )
        self.assertEqual(
            clean_translation(
                'Ich bin ein professioneller Japanisch-Deutsch-Übersetzer. '
                'Mein Ziel ist es, die Bedeutung genau wiederzugeben.\n'
                'Bitte übersetzen Sie folgenden Text ins Deutsche:\n\nGuten Abend.'
            ),
            'Guten Abend.',
        )
        self.assertEqual(
            clean_translation(
                'Sie sind ein professioneller Japanisch-Deutsch-Übersetzer. '
                'Geben Sie nur die deutsche Übersetzung aus.\n\nGuten Abend.'
            ),
            'Guten Abend.',
        )
        with self.assertRaises(ValueError):
            clean_translation('Only instruction text /no_think')

    def test_clean_translation_filters_internals_and_untranslated_across_models(self):
        from core import UntranslatedError
        # Gemma 4 channel thought tokens
        self.assertEqual(
            clean_translation('<|channel>thought\nLet me translate this.<channel|>Guten Tag.'),
            'Guten Tag.',
        )
        # Magistral [THINK]...[/THINK]
        self.assertEqual(
            clean_translation('[THINK]Step 1: analyze Japanese.[/THINK]\nHallo Welt.'),
            'Hallo Welt.',
        )
        # Prefilled opening tag -> only closing tag in completion
        self.assertEqual(
            clean_translation('Thinking about grammar...\n</think>\nDas ist richtig.'),
            'Das ist richtig.',
        )
        # Harmony / gpt-oss channel tokens
        self.assertEqual(
            clean_translation('<|channel|>analysis<|message|>plan<|end|><|start|>assistant<|channel|>final<|message|>Fertig.<|return|>'),
            'Fertig.',
        )
        # Unclosed reasoning from any model raises
        for broken in ('<thought>still going', '[THINK]no close', '<|channel>thought\nforever'):
            with self.assertRaises(ValueError):
                clean_translation(broken)
        # Bilingual output -> only translated line kept
        self.assertEqual(
            clean_translation('Original: Hello world\nTranslation: Hallo Welt', source_text='Hello world', source_lang='en', target_lang='German'),
            'Hallo Welt',
        )
        # Leading label, code fence, trailing note, outer quotes
        self.assertEqual(
            clean_translation('German: "Hallo Welt"\n\nNote: informal greeting.', source_text='Hello world', source_lang='en', target_lang='German'),
            'Hallo Welt',
        )
        self.assertEqual(
            clean_translation('```\nGuten Morgen.\n```', source_text='Good morning.', source_lang='en', target_lang='German'),
            'Guten Morgen.',
        )
        # Untranslated Japanese returned for German target -> rejected as UntranslatedError
        with self.assertRaises(UntranslatedError):
            clean_translation('こんにちは、今日はいい天気ですね。', source_text='こんにちは、今日はいい天気ですね。', source_lang='ja', target_lang='German')
        # Untranslated English sentence returned verbatim for German target -> rejected
        with self.assertRaises(UntranslatedError):
            clean_translation('Welcome back to the channel today.', source_text='Welcome back to the channel today.', source_lang='en', target_lang='German')
        # Refusal / meta-commentary -> rejected
        with self.assertRaises(UntranslatedError):
            clean_translation('Please provide the text you would like me to translate.')
        # Proper nouns / short borrowed phrases that stay identical are preserved
        self.assertEqual(
            clean_translation('Deutsche Bank', source_text='Deutsche Bank', source_lang='en', target_lang='German'),
            'Deutsche Bank',
        )
        self.assertEqual(
            clean_translation('New York City', source_text='New York City', source_lang='en', target_lang='German'),
            'New York City',
        )
        # Longer sentence containing "As an AI researcher..." is preserved
        self.assertEqual(
            clean_translation('As an AI researcher, I study language models.', source_text='Als KI-Forscher untersuche ich Sprachmodelle.', source_lang='de', target_lang='English'),
            'As an AI researcher, I study language models.',
        )
        # Same language (German -> German) is allowed
        self.assertEqual(
            clean_translation('Willkommen zurück auf dem Kanal.', source_text='Willkommen zurück auf dem Kanal.', source_lang='de', target_lang='German'),
            'Willkommen zurück auf dem Kanal.',
        )


class SuggestionAndThemeTests(unittest.TestCase):
    def test_target_language_changes_suggestion(self):
        models = ['gemma-4-E2B-it-Q4_K_M', 'qwen3-7b-instruct', 'qwen3-tts-0.6b', 'embedding-7b']
        self.assertEqual(suggest_model(models, 'German')[0], 'gemma-4-E2B-it-Q4_K_M')
        self.assertEqual(suggest_model(models, 'Chinese')[0], 'qwen3-7b-instruct')

    def test_no_suitable_model_is_reported(self):
        with self.assertRaises(ValueError) as caught:
            suggest_model(['tts-1b', 'embed-8b'], 'German')
        self.assertNotIn('local', str(caught.exception).lower())

    def test_local_installation_is_detected_when_switching_from_online(self):
        with patch('core.shutil.which', side_effect=lambda name: '/bin/ollama' if name == 'ollama' else None):
            self.assertEqual(local_provider_choice('Online'), 'Ollama')
        with patch('core.shutil.which', return_value=None):
            with self.assertRaises(ValueError) as caught:
                local_provider_choice('Online')
            self.assertNotIn('local', str(caught.exception).lower())

    def test_theme_is_dark_with_the_gnome_accent(self):
        self.assertEqual(read_theme('purple')['border_color'], '#9141ac')
        self.assertEqual(read_theme('unknown')['border_color'], '#3584e4')
        self.assertEqual(read_theme()['foreground'], '#ffffff')


class CaptionColourTests(unittest.TestCase):
    def test_default_is_automatic(self):
        self.assertEqual(CORE_DEFAULTS['text_color'], 'auto')

    def test_hysteresis_and_unknown_measurement(self):
        self.assertFalse(auto_bright(False, 0.55))
        self.assertTrue(auto_bright(False, 0.65))
        self.assertTrue(auto_bright(True, 0.5))
        self.assertFalse(auto_bright(True, 0.4))
        self.assertTrue(auto_bright(True, None))

    def test_colours(self):
        theme = dict(foreground='#e8eaf0', background='#15171c')
        self.assertEqual(caption_colors(theme, 'auto'), ('#ffffff', '#000000'))
        self.assertEqual(caption_colors(theme, 'auto', bright=True), ('#000000', '#ffffff'))
        self.assertEqual(caption_colors(theme, 'theme'), ('#e8eaf0', '#15171c'))
        self.assertEqual(caption_colors(theme, '<b>'), ('#e8eaf0', '#15171c'))
        self.assertEqual(backdrop_for('#ffe14d'), '#000000')
        self.assertEqual(backdrop_for('#1f4fd1'), '#ffffff')
        self.assertEqual(next_text_color('black'), 'auto')


if __name__ == '__main__':
    unittest.main()


class LoopbackOwnerTests(unittest.TestCase):
    HEADER = '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n'

    def proc(self, tcp='', tcp6=''):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        Path(directory.name, 'tcp').write_text(self.HEADER + tcp)
        Path(directory.name, 'tcp6').write_text(self.HEADER + tcp6)
        return directory.name

    @staticmethod
    def row(address, port, state, uid):
        return f'   0: {address}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000  {uid}        0 1 1 0\n'

    def test_listeners_reachable_over_loopback(self):
        from core import loopback_listeners
        proc = self.proc(
            tcp=self.row('0100007F', 8080, '0A', 1000) + self.row('00000000', 8080, '0A', 1001)
                + self.row('0100A8C0', 8080, '0A', 1002)      # 192.168.0.1: not loopback
                + self.row('0100007F', 8080, '01', 1003)      # established, not listening
                + self.row('0100007F', 11434, '0A', 1004),    # another port
            tcp6=self.row('0' * 24 + '01000000', 8080, '0A', 1005)
                 + self.row('0' * 16 + 'FFFF0000' + '0100007F', 8080, '0A', 1006)
                 + self.row('0' * 32, 8080, '0A', 1007))
        self.assertEqual(loopback_listeners(8080, proc), [1000, 1001, 1005, 1006, 1007])

    def test_require_own_listener(self):
        from core import require_own_listener
        mine, other = os.getuid(), os.getuid() + 1
        for owners, error in (([mine], None), ([], ConnectionError), ([other], PermissionError),
                              ([mine, other], PermissionError)):
            with patch('core.loopback_listeners', return_value=owners):
                if error:
                    self.assertRaises(error, require_own_listener, 8080)
                else:
                    require_own_listener(8080)

    @staticmethod
    def pair(local, local_port, remote, remote_port, state, uid):
        return (f'   0: {local}:{local_port:04X} {remote}:{remote_port:04X} {state} 00000000:00000000 '
                f'00:00000000 00000000  {uid}        0 1 1 0\n')

    @staticmethod
    def connected(ours, theirs):
        sock = Mock()
        sock.getsockname.return_value, sock.getpeername.return_value = ours, theirs
        return sock

    def test_peer_owner_is_read_for_this_exact_connection(self):
        from core import peer_owners
        mine, other = os.getuid(), os.getuid() + 1
        home, v6home, mapped = '0100007F', '0' * 24 + '01000000', '0' * 16 + 'FFFF0000' + '0100007F'
        proc = self.proc(
            tcp=self.pair(home, 8080, home, 40000, '01', other)          # another connection's server end
                + self.pair(home, 40001, home, 8080, '01', mine)         # our own client socket
                + self.pair(home, 8080, home, 40001, '06', 0)            # TIME_WAIT leftovers have no owner
                + self.pair(home, 8080, '00000000', 0, '0A', other),     # whoever listens now
            tcp6=self.pair(mapped, 8080, mapped, 40002, '01', other)     # a v6 server end of a v4 connection
                 + self.pair(v6home, 8080, v6home, 40003, '01', mine))
        self.assertEqual(peer_owners(self.connected(('127.0.0.1', 40001), ('127.0.0.1', 8080)), proc), [])
        self.assertEqual(peer_owners(self.connected(('127.0.0.1', 40000), ('127.0.0.1', 8080)), proc), [other])
        self.assertEqual(peer_owners(self.connected(('127.0.0.1', 40002), ('127.0.0.1', 8080)), proc), [other])
        self.assertEqual(peer_owners(self.connected(('::1', 40003, 0, 0), ('::1', 8080, 0, 0)), proc), [mine])
        self.assertEqual(peer_owners(self.connected(('192.168.0.2', 40000), ('192.168.0.1', 8080)), proc), [])
        self.assertEqual(peer_owners(self.connected(('127.0.0.1', 8080), ('127.0.0.1', 8080)), proc), [])

    def test_require_own_peer_fails_closed(self):
        from core import require_own_peer
        sock = self.connected(('127.0.0.1', 40000), ('127.0.0.1', 8080))
        mine, other = os.getuid(), os.getuid() + 1
        for owners, allowed in (([mine], True), ([], False), ([other], False), ([mine, other], False)):
            with self.subTest(owners=owners), patch('core.peer_owners', return_value=owners):
                if allowed:
                    require_own_peer(sock)
                else:
                    self.assertRaises(PermissionError, require_own_peer, sock)

    def test_real_connection_to_an_own_listener_is_confirmed(self):
        import socket
        from core import peer_owners
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            with socket.create_connection(listener.getsockname()) as client:
                self.assertEqual(peer_owners(client), [os.getuid()])


class HostileProviderTests(unittest.TestCase):
    """The default endpoint is an unauthenticated loopback port another local account can occupy:
    every reply must stay bounded in bytes and time, and model IDs in number and shape."""

    def serve(self, handler):
        import socket, threading
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(4)
        stop = threading.Event()

        def run():
            listener.settimeout(0.2)
            while not stop.is_set():
                try:
                    client, _ = listener.accept()
                except OSError:
                    continue
                with client:
                    client.settimeout(0.2)
                    try:
                        if client.recv(65536):   # a request arrived (a checked-and-dropped connection sends none)
                            handler(client, stop)
                    except OSError:
                        pass
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(2), listener.close()))
        provider = Provider(DEFAULTS | dict(endpoint='http://127.0.0.1:%d' % listener.getsockname()[1], model='m'))
        import httpx
        provider.client.timeout = httpx.Timeout(2)
        self.addCleanup(provider.client.close)
        return provider

    def test_port_held_by_another_account_gets_no_text(self):
        received = []

        def answer(client, stop):
            received.append(True)
            body = b'{"status": "ok"}'
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
        provider = self.serve(answer)
        provider.snapshot_known = True
        with patch('core.os.getuid', return_value=os.getuid() + 1), patch('core.subprocess.run') as run:
            with self.assertRaises(PermissionError):
                provider.ensure_service()
            with self.assertRaises(PermissionError):
                provider.translate('private microphone text', 'English')
        run.assert_not_called()   # never starts a service behind a foreign listener
        self.assertEqual(received, [])   # nothing, not even the health probe, reached it
        self.assertIsNone(provider.started_service)

    def test_listener_change_after_a_check_gets_no_text(self):
        # Whoever listened when a port look-up ran no longer matters: only the other end of the
        # connection the text would travel over counts (here: owned by another account).
        received = []

        def answer(client, stop):
            received.append(True)
            body = b'{"status": "ok"}'
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
        provider = self.serve(answer)
        provider.snapshot_known = True
        with patch('core.loopback_listeners', return_value=[os.getuid()]), \
             patch('core.peer_owners', return_value=[os.getuid() + 1]), patch('core.subprocess.run') as run:
            with self.assertRaises(PermissionError):
                provider.translate('private microphone text', 'English')
            with self.assertRaises(PermissionError):
                provider.ensure_service()
        run.assert_not_called()
        self.assertEqual(received, [])

    def test_token_goes_only_over_a_checked_connection(self):
        headers = []

        def answer(client, stop):
            headers.append(True)
            body = b'{"status": "ok"}'
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
        provider = self.serve(answer)
        provider.client.headers['Authorization'] = 'Bearer secret'
        checked = []
        import core
        real = core.require_own_peer
        with patch('core.require_own_peer', side_effect=lambda sock: (checked.append(sock.getpeername()), real(sock))):
            self.assertEqual(provider.request('/health'), {'status': 'ok'})
        self.assertEqual(len(checked), 1)
        self.assertEqual(headers, [True])

    def test_own_listener_is_accepted(self):
        def answer(client, stop):
            body = b'{"status": "ok"}'
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
        provider = self.serve(answer)
        self.assertEqual(provider.request('/health'), {'status': 'ok'})

    def test_endless_chunked_body_is_cut_at_the_cap(self):
        def endless(client, stop):
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n')
            chunk = b'x' * 65536
            while not stop.is_set():
                client.sendall(b'%x\r\n' % len(chunk) + chunk + b'\r\n')
        provider = self.serve(endless)
        with self.assertRaises(ValueError):
            provider.request('/v1/models')

    def test_dripping_body_hits_the_overall_deadline(self):
        import time as timelib
        def drip(client, stop):
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n')
            while not stop.is_set():
                client.sendall(b'x')
                timelib.sleep(0.05)
        provider = self.serve(drip)
        started = timelib.monotonic()
        with self.assertRaises(TimeoutError):
            provider.request('/v1/models')
        self.assertLess(timelib.monotonic() - started, 10)

    def test_dripping_headers_hit_the_overall_deadline_and_client_recovers(self):
        import time as timelib
        calls = []
        def drip_headers(client, stop):
            calls.append(1)
            if len(calls) > 1:
                body = b'{"ok": true}'
                client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
                return
            client.sendall(b'HTTP/1.1 200 OK\r\n')
            while not stop.is_set():
                client.sendall(b'X-Drip: 1\r\n')
                timelib.sleep(0.1)
        provider = self.serve(drip_headers)
        started = timelib.monotonic()
        with self.assertRaises(TimeoutError):
            provider.request('/v1/models')
        self.assertLess(timelib.monotonic() - started, 10)
        self.assertEqual(provider.request('/v1/models'), {'ok': True})

    def test_huge_declared_length_is_refused_before_reading(self):
        def huge(client, stop):
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 999999999999\r\n\r\n{}')
        with self.assertRaises(ValueError):
            self.serve(huge).request('/v1/models')

    def test_normal_reply_still_parses(self):
        body = json.dumps({'data': [{'id': 'qwen2.5:7b-instruct', 'status': {'value': 'loaded'}}]}).encode()
        def normal(client, stop):
            client.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
        self.assertEqual(self.serve(normal).request('/v1/models')['data'][0]['id'], 'qwen2.5:7b-instruct')

    def test_model_ids_are_capped_in_number_length_and_shape(self):
        from core import clean_model_ids, MAX_MODELS
        hostile = ['ok-model', 'x' * 100000, 'bad\nline', '<b>html</b>', 42, None, ['list'], {'d': 1},
                   'ok-model', 'hf.co/org/Model-GGUF:Q4_K_M', ''] + ['m%d' % i for i in range(100000)]
        ids = clean_model_ids(hostile)
        self.assertEqual(ids[:2], ['ok-model', 'hf.co/org/Model-GGUF:Q4_K_M'])
        self.assertEqual(len(ids), MAX_MODELS)
        self.assertTrue(all(len(m) <= 160 for m in ids))
        self.assertEqual(clean_model_ids('not a list'), [])

    def test_models_survive_hostile_rows(self):
        from core import MAX_MODELS
        provider = Provider(DEFAULTS | dict(model='m'))
        rows = [{'id': ['unhashable'], 'status': 'loaded'}, {'id': {'x': 1}}, 'row', None,
                {'id': 'good', 'status': {'value': 'loaded'}}] + [{'id': 'm%d' % i} for i in range(5000)]
        with patch.object(provider, 'request', return_value={'data': rows}), patch.object(provider, 'ensure_service'):
            models = provider.models()
        self.assertEqual(models[0], 'good')
        self.assertLessEqual(len(models), MAX_MODELS)
        self.assertIn('good', provider.preloaded)
        ollama = Provider(DEFAULTS | dict(provider='Ollama', endpoint='http://127.0.0.1:11434', model='m'))
        with patch.object(ollama, 'request', side_effect=[{'models': [{'name': ['x']}, {'name': 'llama3'}]}, {'models': 'nope'}]), \
                patch.object(ollama, 'ensure_service'):
            self.assertEqual(ollama.models(), ['llama3'])
        for reply in ([], 'text', {'data': 'text'}, {'data': None}):
            fresh = Provider(DEFAULTS | dict(model='m'))
            with patch.object(fresh, 'request', return_value=reply), patch.object(fresh, 'ensure_service'):
                self.assertEqual(fresh.models(), [])

    def test_translation_is_capped(self):
        from core import MAX_CAPTION_CHARS
        self.assertEqual(len(clean_translation('a' * 10_000_000)), MAX_CAPTION_CHARS)
        with self.assertRaises(ValueError):
            clean_translation(['not', 'text'])

    def test_redirect_is_refused_and_not_followed(self):
        def redirect(client, stop):
            client.sendall(b'HTTP/1.1 307 Temporary Redirect\r\nLocation: http://192.0.2.10/v1/chat/completions\r\nContent-Length: 0\r\n\r\n')
        provider = self.serve(redirect)
        provider.snapshot_known = True
        with patch.object(provider.client, 'send', wraps=provider.client.send) as send:
            with self.assertRaises(ValueError) as caught:
                provider.translate('private microphone text', 'English')
        self.assertIn('redirect', str(caught.exception))
        self.assertEqual(send.call_count, 1)   # only the configured loopback address was asked


class EndpointDestinationTests(unittest.TestCase):
    """A loopback endpoint may use plain HTTP (no promise that text stays there: the server may
    pass it on); anything else is remote and must use HTTPS, refused before any text is sent.
    Every destination names its host:port."""

    @staticmethod
    def resolving(*addresses):
        import socket
        return patch('core.socket.getaddrinfo', return_value=[
            (socket.AF_INET6 if ':' in a else socket.AF_INET, socket.SOCK_STREAM, 6, '', (a, 0)) for a in addresses])

    def test_loopback_classification(self):
        from core import endpoint_destination
        for url in ('http://127.0.0.1:8080', 'http://127.4.5.6:11434/', 'http://[::1]:8080/v1'):
            with self.subTest(url=url):
                destination = endpoint_destination(url)
                self.assertEqual((destination['loopback'], destination['encrypted'], destination['problem']), (True, False, ''))
        with self.resolving('127.0.0.1', '::1'):
            self.assertTrue(endpoint_destination('http://localhost:11434')['loopback'])
            self.assertTrue(endpoint_destination('http://LOCALHOST.:11434')['loopback'])
        with self.resolving('127.0.0.1', '192.168.1.20'):   # a hosts file pointing localhost elsewhere
            self.assertFalse(endpoint_destination('http://localhost:11434')['loopback'])
        with patch('core.socket.getaddrinfo', side_effect=OSError('no resolver')):
            self.assertFalse(endpoint_destination('http://localhost:11434')['loopback'])
        for url in ('http://192.168.1.20:11434', 'http://0.0.0.0:8080', 'http://10.0.0.2:8080',
                    'http://localhost.example.org:8080', 'http://[fe80::1]:8080', 'http://127.0.0.1.nip.io:8080'):
            with self.subTest(url=url):
                self.assertFalse(endpoint_destination(url)['loopback'])

    def test_remote_destination_needs_https(self):
        from core import destination_hint, endpoint_destination
        plain = endpoint_destination('http://gpu-box.lan:11434', 'Ollama')
        self.assertEqual((plain['provider'], plain['host'], plain['loopback'], plain['encrypted']), ('Ollama', 'gpu-box.lan', False, False))
        self.assertIn('unencrypted HTTP', plain['problem'])
        self.assertIn('gpu-box.lan', plain['problem'])
        tls = endpoint_destination('https://gpu-box.lan:11434/', 'Ollama')
        self.assertEqual(tls, dict(provider='Ollama', host='gpu-box.lan', address='gpu-box.lan:11434', loopback=False, encrypted=True, problem=''))
        self.assertEqual(endpoint_destination('https://api.example.com/v1')['address'], 'api.example.com:443')
        self.assertEqual(endpoint_destination('http://127.0.0.1:11434')['address'], '127.0.0.1:11434')
        self.assertEqual(endpoint_destination('http://[::1]:8080/v1')['address'], '[::1]:8080')
        self.assertIn('Recognised text goes to Ollama at 127.0.0.1:11434.', destination_hint('http://127.0.0.1:11434', 'Ollama'))
        self.assertIn('may pass it on to other services', destination_hint('http://127.0.0.1:11434', 'Ollama'))
        self.assertIn('Recognised text is sent to Online at api.example.com:443 (encrypted, HTTPS).',
                      destination_hint('https://api.example.com/v1', 'Online'))
        self.assertIn('unencrypted HTTP', destination_hint('http://gpu-box.lan:11434', 'Ollama'))
        for bad in ('ftp://gpu-box.lan', 'https://user:pw@gpu-box.lan', 'https://:pw@gpu-box.lan', 'gpu-box.lan:8080',
                    'http://127.0.0.1:99999', '', None):
            with self.subTest(url=bad):
                self.assertTrue(endpoint_destination(bad)['problem'])

    def test_plain_http_to_a_remote_host_is_refused_before_anything_is_sent(self):
        for kind in ('llama.cpp', 'Ollama', 'Online'):
            for token in ('', 'secret'):
                with self.subTest(kind=kind, token=bool(token)), patch('httpx.Client') as client:
                    with self.assertRaises(ValueError) as caught:
                        Provider(DEFAULTS | dict(provider=kind, endpoint='http://192.168.1.20:11434', model='m'), token)
                    self.assertIn('unencrypted HTTP', str(caught.exception))
                    client.assert_not_called()   # no connection object, so no request can exist

    def test_https_remote_and_http_loopback_are_accepted(self):
        remote = Provider(DEFAULTS | dict(provider='Ollama', endpoint='https://gpu-box.lan:11434', model='m'))
        self.addCleanup(remote.client.close)
        self.assertEqual((remote.host, remote.local), ('gpu-box.lan', False))
        self.assertFalse(remote.client.follow_redirects)
        with patch('core.subprocess.run') as run, patch.object(remote, 'request') as request:
            remote.ensure_service()   # never starts a service for a remote server, never probes it
        run.assert_not_called()
        request.assert_not_called()
        local = Provider(DEFAULTS | dict(provider='llama.cpp', endpoint='http://127.0.0.1:8080', model='m'))
        self.addCleanup(local.client.close)
        self.assertEqual((local.host, local.local), ('127.0.0.1', True))


class RuntimeFolderTests(unittest.TestCase):
    """The socket, setup status and locks never land in shared /tmp or the current folder."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)

    def test_private_xdg_runtime_dir_is_used(self):
        from core import runtime_dir
        run = self.base / 'run'
        run.mkdir(mode=0o700)
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(run)):
            self.assertEqual(runtime_dir(self.base), run)

    def test_unset_empty_open_or_linked_xdg_falls_back_to_a_private_folder(self):
        from core import runtime_dir
        open_run = self.base / 'open'
        open_run.mkdir()
        open_run.chmod(0o777)
        real = self.base / 'real'
        real.mkdir(mode=0o700)
        link = self.base / 'link'
        link.symlink_to(real)
        expected = self.base / f'video-trans-{os.getuid()}'
        for value in (None, '', 'relative/run', str(open_run), str(link), str(self.base / 'missing')):
            with self.subTest(value=value), patch.dict(os.environ, {}, clear=False):
                os.environ.pop('XDG_RUNTIME_DIR', None)
                if value is not None:
                    os.environ['XDG_RUNTIME_DIR'] = value
                self.assertEqual(runtime_dir(self.base), expected)
                self.assertEqual(expected.stat().st_mode & 0o777, 0o700)

    def test_unsafe_fallback_folder_is_refused(self):
        from core import runtime_dir
        fallback = self.base / f'video-trans-{os.getuid()}'
        with patch.dict(os.environ, XDG_RUNTIME_DIR=''):
            fallback.mkdir(mode=0o755)
            fallback.chmod(0o755)
            self.assertRaises(RuntimeError, runtime_dir, self.base)
            fallback.rmdir()
            elsewhere = self.base / 'elsewhere'
            elsewhere.mkdir(mode=0o700)
            fallback.symlink_to(elsewhere)
            self.assertRaises(RuntimeError, runtime_dir, self.base)
            fallback.unlink()
            fallback.mkdir(mode=0o700)
            with patch('core.os.getuid', return_value=os.getuid() + 1), patch.object(Path, 'mkdir'):
                self.assertRaises(RuntimeError, runtime_dir, self.base)

    def test_peer_credentials(self):
        import socket
        from core import peer_is_me, peer_fd_is_me
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        self.assertTrue(peer_is_me(left))
        self.assertTrue(peer_fd_is_me(left.fileno()))
        self.assertFalse(peer_fd_is_me(-1))
        with patch('core.os.getuid', return_value=os.getuid() + 1):
            self.assertFalse(peer_is_me(left))


class LowFixTests(unittest.TestCase):
    def test_port_zero_is_not_a_server_address(self):
        from core import endpoint_destination
        for url in ('http://127.0.0.1:0', 'https://example.org:0/v1'):
            self.assertEqual(endpoint_destination(url)['problem'], 'The server address is not a valid URL.')
        with self.assertRaises(ValueError):
            Provider(DEFAULTS | dict(provider='llama.cpp', endpoint='http://127.0.0.1:0'), '')

    def test_double_slash_runtime_folder_check_ends(self):
        import core
        root = os.environ.get('XDG_RUNTIME_DIR') or ''
        if not core._private_runtime(root):
            self.skipTest('no private XDG_RUNTIME_DIR here')
        self.assertEqual(core._private_runtime('/' + root), Path('/' + os.path.normpath(root)))

    def test_peer_credentials_unpack_unsigned_ids(self):
        from core import peer_is_me
        credentials = (1234).to_bytes(4, 'little', signed=True) + (2 ** 31 + 5).to_bytes(4, 'little') + (0).to_bytes(4, 'little')
        connection = Mock(getsockopt=Mock(return_value=credentials))
        with patch('core.os.getuid', return_value=2 ** 31 + 5):
            self.assertTrue(peer_is_me(connection))

    def test_broken_credentials_count_as_no_saved_key(self):
        import core
        with tempfile.TemporaryDirectory() as directory, patch.object(core, 'CONFIG', Path(directory)):
            path = Path(directory) / 'credentials.json'
            self.assertEqual(core.load_tokens(), {})
            for text in ('not json', '[1, 2]', '"text"', 'null'):
                path.write_text(text)
                self.assertEqual(core.load_tokens(), {})
            path.write_text(json.dumps({'Online https://api.example': 'secret', 'odd': 3}))
            self.assertEqual(core.load_tokens(), {'Online https://api.example': 'secret'})


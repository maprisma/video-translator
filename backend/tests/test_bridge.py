from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import os
import socket
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import core


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.config = patch.object(core, 'CONFIG', Path(self.directory.name))
        self.config.start()
        self.offline = patch.object(bridge, 'offline_state', return_value=dict(status='Ready'))
        self.offline.start()

    def tearDown(self):
        self.offline.stop()
        self.config.stop()
        self.directory.cleanup()

    def test_lifecycle_actions_reach_controller(self):
        with patch.object(bridge, 'send', return_value=dict(status='Listening')) as send:
            for name in ('toggle', 'start', 'stop', 'show', 'clear', 'download', 'cancel-download', 'models', 'suggest'):
                bridge.command([name])
                send.assert_called_with(dict(action=name))
            bridge.command(['status'])
            send.assert_called_with(dict(action='state'))

    def test_offline_actions_never_start_controller(self):
        with patch.object(bridge, 'request', side_effect=FileNotFoundError), patch.object(bridge.subprocess, 'Popen') as popen:
            for name in ('stop', 'clear', 'cancel-download', 'status'):
                bridge.command([name])
        popen.assert_not_called()

    def test_settings_saved_without_running_controller(self):
        with patch.object(bridge, 'request', side_effect=FileNotFoundError):
            bridge.command(['target', 'french'])
            bridge.command(['input', 'microphone'])
            bridge.command(['follow', 'off'])
        settings = core.load_settings()
        self.assertEqual((settings['target'], settings['audio_input'], settings['auto_scroll']),
                         ('French', 'Microphone', False))

    def test_text_color_toggles_and_validates(self):
        for current, expected in (('black', 'white'), ('white', 'black'), ('theme', 'black')):
            with patch.object(bridge, 'send', return_value=dict(settings=dict(text_color=current))), \
                 patch.object(bridge, 'change_setting', return_value={}) as change:
                bridge.command(['text-color'])
            change.assert_called_once_with('text_color', expected)
        with patch.object(bridge, 'request', side_effect=FileNotFoundError):
            bridge.command(['text-color', 'white'])
        self.assertEqual(core.load_settings()['text_color'], 'white')
        for bad in ('red', '#12345', '#gggggg', '<b>'):
            with self.assertRaises(ValueError):
                bridge.command(['text-color', bad])
        with patch.object(bridge, 'change_setting', return_value={}) as change:
            bridge.command(['text-color', '#ABCDEF'])
        change.assert_called_once_with('text_color', '#abcdef')
        for current, expected in (('auto', 'theme'), ('black', 'auto'), ('#123456', 'auto')):
            with patch.object(bridge, 'send', return_value=dict(settings=dict(text_color=current))), \
                 patch.object(bridge, 'change_setting', return_value={}) as change:
                bridge.command(['text-color', 'next'])
            change.assert_called_once_with('text_color', expected)
        with self.assertRaises(ValueError):
            bridge.save_offline(dict(text_color='nonsense'))

    def test_font_steps_and_clamps(self):
        for current, word, expected in ((24, 'bigger', 28), (24, 'smaller', 20), (62, 'bigger', 64), (14, 'smaller', 12)):
            with patch.object(bridge, 'send', return_value=dict(settings=dict(font_size=current))), \
                 patch.object(bridge, 'change_setting', return_value={}) as change:
                bridge.command(['font', word])
            change.assert_called_once_with('font_size', expected)
        with patch.object(bridge, 'change_setting', return_value={}) as change:
            bridge.command(['font', '99'])
        change.assert_called_once_with('font_size', 64)
        for bad in ('huge', '-4', '1e3', ''):
            with self.assertRaises(ValueError):
                bridge.command(['font', bad] if bad else ['font'])

    def test_font_saved_without_running_controller(self):
        with patch.object(bridge, 'request', side_effect=FileNotFoundError):
            bridge.command(['font', 'bigger'])
        self.assertEqual(core.load_settings()['font_size'], core.DEFAULTS['font_size'] + 4)

    def test_follow_toggles_current_value(self):
        with patch.object(bridge, 'send', return_value=dict(settings=dict(auto_scroll=True))), \
             patch.object(bridge, 'change_setting', return_value={}) as change:
            bridge.command(['follow'])
        change.assert_called_once_with('auto_scroll', False)

    def test_refused_change_while_translating_is_an_error(self):
        import runtime_check
        with patch.object(bridge, 'request', return_value=dict(running=True, settings=dict(target='German'),
                                                               code=runtime_check.code_fingerprint())):
            result = bridge.command(['target', 'French'])
        self.assertIn('stop captions', result['error'])

    def controller(self, **brief):
        """A stand-in for the controller socket: records every request, answers brief with BRIEF."""
        sent = []

        def answer(payload):
            sent.append(payload)
            return dict(brief) if payload.get('action') == 'brief' else dict(status='done')
        return sent, patch.object(bridge, 'request', side_effect=answer)

    def test_current_controller_gets_every_request(self):
        import runtime_check
        sent, stub = self.controller(running=False, starting=False, code=runtime_check.code_fingerprint())
        with stub:
            bridge.send(dict(action='start'))
            bridge.send(dict(action='configure', settings=dict(target='French')))
        self.assertEqual([p['action'] for p in sent], ['brief', 'start', 'brief', 'configure'])

    def test_controller_from_before_an_update_gets_only_read_and_teardown_requests(self):
        # its brief names other code than the installed one, or none at all (1.3.8 and earlier)
        for code in ('0' * 64, None):
            brief = dict(running=False, starting=False) | ({} if code is None else dict(code=code))
            sent, stub = self.controller(**brief)
            with stub, patch.object(bridge.subprocess, 'Popen') as popen:
                for action in ('start', 'toggle', 'models', 'suggest', 'download', 'outputs', 'show'):
                    with self.subTest(code=code, action=action), self.assertRaisesRegex(RuntimeError, 'updated while it was running'):
                        bridge.send(dict(action=action))
                with self.assertRaisesRegex(RuntimeError, 'updated while it was running'):
                    bridge.send(dict(action='configure', settings=dict(target='French'), token='secret'))
                for action in ('state', 'brief', 'stop', 'close', 'release', 'clear', 'cancel-download', 'overlay-state'):
                    bridge.send(dict(action=action))
            popen.assert_not_called()
            self.assertEqual({p['action'] for p in sent} - {'brief'},
                             {'state', 'stop', 'close', 'release', 'clear', 'cancel-download', 'overlay-state'})
            self.assertFalse(any('token' in p or 'settings' in p for p in sent))

    def test_toggle_stops_an_open_session_of_a_controller_from_before_an_update(self):
        for flags in (dict(running=True, starting=False), dict(running=False, starting=True)):
            sent, stub = self.controller(code='0' * 64, **flags)
            with stub:
                bridge.send(dict(action='toggle'))
            self.assertEqual(sent, [dict(action='brief'), dict(action='stop')])

    def test_rejects_unknown_actions_and_values(self):
        for argv in (['dance'], ['target', 'Klingon'], ['input', 'Line in'], ['follow', 'maybe'], ['stop', 'now']):
            with self.assertRaises(ValueError):
                bridge.command(argv)

    def test_settings_opens_the_settings_window(self):
        with patch.object(bridge.subprocess, 'Popen') as popen:
            bridge.command(['settings'])
        self.assertEqual(popen.call_args.args[0], [bridge.app_command()])

    def test_cli_exit_codes(self):
        with patch('builtins.print'):
            self.assertEqual(bridge.cli(['help']), 0)
            self.assertEqual(bridge.cli(['dance']), 2)
            with patch.object(bridge, 'send', return_value=dict(error='Maprisma Video Translator: failed')):
                self.assertEqual(bridge.cli(['start']), 1)

    def test_offline_state_destination_names_provider_and_address(self):
        self.offline.stop()
        try:
            with patch('core.audio_devices', return_value=[]):
                state = bridge.offline_state()
        finally:
            self.offline.start()
        self.assertEqual(state['destination']['provider'], core.DEFAULTS['provider'])
        self.assertEqual(state['destination']['address'], '127.0.0.1:8080')
        self.assertNotIn('local', bridge.COMMANDS['suggest'].lower())


if __name__ == '__main__':
    unittest.main()


class SocketOwnerTests(unittest.TestCase):
    def test_request_sends_nothing_to_another_accounts_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'video-trans.sock')
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)
            self.addCleanup(server.close)
            received = []

            def run():
                connection, _ = server.accept()
                with connection:
                    connection.settimeout(1)
                    try:
                        received.append(connection.recv(4096))
                    except OSError:
                        pass
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            with patch.object(bridge, 'socket_path', return_value=path), patch('core.peer_is_me', return_value=False):
                with self.assertRaises(PermissionError):
                    bridge.request(dict(action='configure', token='private-token'))
            thread.join(2)
            self.assertEqual(received, [b''])

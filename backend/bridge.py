"""Owner-only Unix socket bridge for native QML controls. Never prints tokens."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time


def socket_path():
    from core import runtime_dir   # a private folder of this user, never shared /tmp
    return str(runtime_dir() / ('video-trans-' + str(os.getuid()) + '.sock'))


def request(payload):
    from core import peer_is_me
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(4)
        client.connect(socket_path())
        if not peer_is_me(client):   # checked before anything (settings, a token) is sent
            raise PermissionError('The Maprisma Video Translator socket belongs to another user account; refusing to use it.')
        client.sendall((json.dumps(payload) + '\n').encode())
        response = bytearray()
        while b'\n' not in response:
            data = client.recv(8192)
            if not data:
                raise RuntimeError('Caption controller disconnected')
            response.extend(data)
            if len(response) > 1024 * 1024:
                raise ValueError('Controller response too large')
        return json.loads(response.split(b'\n', 1)[0])


def offline_state():
    from core import load_settings, load_tokens, audio_devices, text_color_options, endpoint_destination
    settings = load_settings()
    try:
        outputs = audio_devices(settings['audio_input'])
        status = 'Ready'
    except Exception:
        outputs = []
        status = 'Audio device discovery unavailable'
    tokens = load_tokens()
    key = settings['provider'] + ' ' + settings['endpoint'].strip().rstrip('/')
    return dict(settings=settings, models=[], outputs=outputs, checks=[], running=False, starting=False, downloading=False, stopping=False,
                overlay=False, status=status, key_ready=bool(tokens.get(key)), remember_token=bool(tokens.get(key)),
                destination=endpoint_destination(settings['endpoint'], settings.get('provider', '')),
                text_colors=text_color_options(settings.get('text_color', 'auto')))


def save_offline(values):
    """Settings changes while Maprisma Video Translator is off go straight to the settings file."""
    from core import CONFIG, DEFAULTS, load_settings, save_json
    if not isinstance(values, dict):
        raise ValueError('Settings must be an object')
    settings = load_settings()
    from core import valid_text_color
    if 'text_color' in values and not valid_text_color(values['text_color']):
        raise ValueError('Caption text colour must be a preset name or #rrggbb')
    for key, value in values.items():
        if key in DEFAULTS and key not in ('width', 'height'):
            settings[key] = type(DEFAULTS[key])(value)
    if isinstance(settings.get('endpoint'), str):
        settings['endpoint'] = settings['endpoint'].strip()
    save_json(CONFIG / 'settings.json', settings)


# Read and teardown requests: also sent to a controller left running through an app update.
UPDATE_SAFE_ACTIONS = ('state', 'brief', 'overlay-state', 'overlay-geometry', 'release', 'stop', 'close',
                       'clear', 'cancel-download')


def for_current_controller(payload):
    """PAYLOAD as it may go to the running controller. Its brief reply names the installed code it
    started with (gui.STARTED_CODE); when that differs from the code installed now
    (runtime_check.code_fingerprint(), this bridge's fresh copy), or is missing (a controller of
    1.3.8 or earlier), the controller predates an app update: toggle becomes stop while its session
    is open, anything else is refused, so it never gets a new start, model, download, output or
    settings request. Raises FileNotFoundError/ConnectionRefusedError when no controller runs."""
    import runtime_check
    brief = request(dict(action='brief'))
    installed = runtime_check.code_fingerprint()
    if installed is not None and isinstance(brief, dict) and brief.get('code') == installed:
        return payload
    if payload.get('action') == 'toggle' and isinstance(brief, dict) and (brief.get('running') is True or brief.get('starting') is True):
        return dict(action='stop')
    raise RuntimeError(runtime_check.UPDATED_WHILE_RUNNING)


def send(payload):
    """Send to the running controller; start it only for actions that need one."""
    import readiness
    action = payload.get('action')
    if action == 'setup':
        readiness.start_setup()
        return offline_state()
    if action == 'install-shortcuts':
        readiness.install_shortcuts()
        payload, action = dict(action='state'), 'state'
    try:
        if action not in UPDATE_SAFE_ACTIONS:
            payload = for_current_controller(payload)
        return request(payload)
    except (FileNotFoundError, ConnectionRefusedError):
        if action in OFFLINE_ACTIONS:
            return offline_state()
        if action == 'configure' and set(payload) <= {'action', 'settings'}:
            save_offline(payload.get('settings', {}))
            return offline_state()
        # The controller runs on the private runtime only when its receipt matches the current
        # lock; the bridge itself runs on the system Python (bridge.sh). verified() here only
        # gives the message; the controller is started through a fresh `runtime_check.py exec`
        # (runtime_check.command), which checks the receipt again as it is on disk at that moment.
        import runtime_check
        if not runtime_check.verified():
            raise RuntimeError(runtime_check.NEEDS_SETUP)
        subprocess.Popen(runtime_check.command(Path(__file__).with_name('gui.py'), '--controller'),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        deadline = time.monotonic() + 8
        while True:
            try:
                return request(payload)
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() > deadline:
                    raise RuntimeError('Caption controller did not start. Press Set up now in the Maprisma Video Translator panel menu.')
                time.sleep(0.1)


# Nothing to stop, clear or cancel without a controller; never start one for these.
OFFLINE_ACTIONS = ('state', 'release', 'stop', 'close', 'clear', 'cancel-download', 'outputs')
# Command-line actions: the menu's buttons and the desktop actions (for keyboard shortcuts).
COMMANDS = {
    'toggle': 'Start captions, or stop them when running',
    'start': 'Start captions and open the caption overlay',
    'stop': 'Stop captions and free models',
    'show': 'Show the caption overlay without capturing',
    'clear': 'Clear captions',
    'follow': 'Follow new captions: on, off or toggle (default)',
    'target': 'Translate into LANGUAGE, e.g. target German',
    'input': 'Capture "Audio output" or "Microphone"',
    'text-color': 'Caption text colour: auto (default), a preset (theme, white, yellow, cyan, green, orange, pink, blue, black), #rrggbb, next, or toggle (black ↔ white)',
    'font': 'Caption text size: bigger, smaller (steps of 4) or a size from 12 to 64',
    'download': 'Download the selected Whisper model',
    'cancel-download': 'Cancel the Whisper download',
    'models': 'Start the provider and refresh its models',
    'suggest': 'Choose a translation model automatically for the target language',
    'settings': 'Open the Maprisma Video Translator settings window',
    'setup': 'Install missing packages, the private runtime and the shortcut entries',
    'status': 'Print the current state as JSON',
}
INPUTS = ('Audio output', 'Microphone')
FONT_SIZES, FONT_STEP = (12, 64), 4  # the settings window's caption font size range


def usage():
    width = max(map(len, COMMANDS))
    return 'usage: video-trans <action> [value]\n\n' + '\n'.join(
        f'  {name.ljust(width)}  {text}' for name, text in COMMANDS.items())


def change_setting(key, value):
    """Apply one setting to the running controller, or to the settings file when off."""
    result = send(dict(action='configure', settings={key: value}))
    if result.get('error') or result.get('settings', {}).get(key) == value:
        return result
    return dict(result, error='Maprisma Video Translator: stop captions before changing ' +
                {'target': 'the target language', 'audio_input': 'the input'}.get(key, key))


def app_command():
    """The Maprisma Video Translator window (Flutter): installed next to the video-trans command."""
    installed = Path.home() / '.local/bin/maprisma-video-translator'
    return str(installed) if installed.is_file() else 'maprisma-video-translator'


def command(argv):
    """Run one command-line action and return the controller's answer."""
    name, value = argv[0], (argv[1] if len(argv) > 1 else '')
    if name not in COMMANDS or len(argv) > 2:
        raise ValueError(usage())
    if name == 'settings':
        subprocess.Popen([app_command()],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return dict(status='Opened the Maprisma Video Translator settings')
    if name == 'setup':
        import readiness
        readiness.run_setup(print)
        return dict(status='')
    if name == 'follow':
        if value not in ('', 'toggle', 'on', 'off'):
            raise ValueError('follow takes on, off or toggle')
        if value in ('', 'toggle'):
            current = send(dict(action='state')).get('settings', {}).get('auto_scroll', True)
            value = 'off' if current else 'on'
        return change_setting('auto_scroll', value == 'on')
    if name == 'text-color':
        from core import TEXT_COLORS, next_text_color, valid_text_color
        if value in ('', 'toggle', 'next'):
            current = send(dict(action='state')).get('settings', {}).get('text_color', 'auto')
            value = next_text_color(current) if value == 'next' else ('white' if current == 'black' else 'black')
        elif not valid_text_color(value.lower() if value.startswith('#') else value):
            raise ValueError('text-color takes ' + ', '.join(TEXT_COLORS) + ', #rrggbb, next or toggle')
        return change_setting('text_color', value.lower() if value.startswith('#') else value)
    if name == 'font':
        if value in ('bigger', 'smaller'):
            current = int(send(dict(action='state')).get('settings', {}).get('font_size', 24))
            size = current + (FONT_STEP if value == 'bigger' else -FONT_STEP)
        elif value.isdigit():
            size = int(value)
        else:
            raise ValueError('font takes bigger, smaller or a size from 12 to 64')
        return change_setting('font_size', max(FONT_SIZES[0], min(FONT_SIZES[1], size)))
    if name == 'target':
        from core import LANGUAGES
        match = next((item for item in LANGUAGES if item.casefold() == value.strip().casefold()), None)
        if not match:
            raise ValueError('target takes one of: ' + ', '.join(LANGUAGES))
        return change_setting('target', match)
    if name == 'input':
        match = next((item for item in INPUTS if item.casefold() == value.strip().casefold()), None)
        if not match:
            raise ValueError('input takes "Audio output" or "Microphone"')
        return change_setting('audio_input', match)
    if value:
        raise ValueError(usage())
    result = send(dict(action='state' if name == 'status' else name))
    return with_steps(result) if name == 'status' else result


def with_steps(result):
    """Attach the setup steps and guided-setup progress the menu and settings window show."""
    import readiness
    if 'settings' in result:
        result['steps'] = readiness.steps(result)
        result['setup'] = readiness.setup_status()
        result['shortcuts'] = readiness.shortcuts_installed()
    return result


def cli(argv):
    if argv[0] in ('help', '-h', '--help'):
        print(usage())
        return 0
    try:
        result = command(argv)
    except Exception as exc:
        print(str(exc) if isinstance(exc, ValueError) else 'Maprisma Video Translator: ' + str(exc), file=sys.stderr)
        return 2 if isinstance(exc, ValueError) else 1
    if result.get('error'):
        print(result['error'], file=sys.stderr)
        return 1
    print(json.dumps(result) if argv[0] == 'status' else result.get('status', ''))
    return 0


def main():
    if sys.argv[1:] == ['--socket-path']:   # the same checked folder, for scripts and checks
        print(socket_path())
        return 0
    if len(sys.argv) > 1:
        return cli(sys.argv[1:])
    try:
        result = with_steps(send(json.loads(sys.stdin.readline())))
        print(json.dumps(result), flush=True)
    except Exception as exc:
        print(json.dumps(dict(error='Maprisma Video Translator: ' + str(exc))), flush=True)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

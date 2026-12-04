import 'package:flutter_test/flutter_test.dart';
import 'package:maprisma_video_translator/bridge.dart';
import 'package:maprisma_video_translator/i18n.dart';

void main() {
  test('bridge script path', () {
    expect(resolveBridgeScript({'VIDEO_TRANSLATOR_BACKEND': '/dev/backend/'}), '/dev/backend/bridge.sh');
    expect(resolveBridgeScript({'HOME': '/home/u'}), '/home/u/.local/share/maprisma-video-translator/backend/bridge.sh');
    expect(resolveBridgeScript({'HOME': '/home/u', 'XDG_DATA_HOME': '/data'}),
        '/data/maprisma-video-translator/backend/bridge.sh');
  });

  test('bridge output: the last line, errors as {error}', () {
    expect(parseBridgeOutput('noise\n{"status": "Ready"}\n'), {'status': 'Ready'});
    expect(parseBridgeOutput('not json').containsKey('error'), isTrue);
    expect(parseBridgeOutput('[1]').containsKey('error'), isTrue);
  });

  test('destination note: names the provider, address and that the server may pass it on; a problem as is', () {
    final language = interfaceLanguage;
    interfaceLanguage = 'en';
    addTearDown(() => interfaceLanguage = language);
    expect(destinationNote(null), '');
    const further = ' The server there may pass it on to other services (for example a cloud model); '
        'Maprisma Video Translator cannot check this.';
    expect(destinationNote({'provider': 'Ollama', 'host': '127.0.0.1', 'address': '127.0.0.1:11434', 'loopback': true, 'encrypted': false, 'problem': ''}),
        'Recognised text goes to Ollama at 127.0.0.1:11434.$further');
    expect(destinationNote({'provider': 'Online', 'host': 'api.example.com', 'address': 'api.example.com:443', 'loopback': false, 'encrypted': true, 'problem': ''}),
        'Recognised text is sent to Online at api.example.com:443 (encrypted, HTTPS).$further');
    // Falls back to explicit provider argument when destination omits provider.
    expect(destinationNote({'host': '127.0.0.1', 'address': '127.0.0.1:8080', 'loopback': true, 'encrypted': false, 'problem': ''}, provider: 'llama.cpp'),
        'Recognised text goes to llama.cpp at 127.0.0.1:8080.$further');
    // An older state without provider or address still names the host.
    expect(destinationNote({'host': '127.0.0.1', 'loopback': true, 'encrypted': false, 'problem': ''}),
        'Recognised text goes to 127.0.0.1.$further');
    expect(destinationNote({'host': '127.0.0.1', 'loopback': true, 'encrypted': false, 'problem': ''}),
        isNot(contains('stays')));
    expect(destinationNote({'provider': 'llama.cpp', 'host': '', 'address': '', 'loopback': true, 'encrypted': false, 'problem': ''}), '');
    const refused = 'Refusing to send recognised text to 192.168.1.5 over unencrypted HTTP. Use https:// for a '
        'remote server, or a loopback address (127.0.0.1, ::1, localhost) for one on this computer.';
    expect(destinationNote({'host': '192.168.1.5', 'loopback': false, 'encrypted': false, 'problem': refused}), refused);
    expect(destinationNote({'host': 'x', 'loopback': false, 'encrypted': false, 'problem': ''}), '');
    expect(providers.map((p) => p.$2).take(2), ['llama.cpp', 'Ollama']);
  });

  test('fix requests', () {
    expect(fixRequests({'label': 'Set up now', 'action': 'setup'}), [
      {'action': 'setup'}
    ]);
    expect(fixRequests({'settings': {'audio_input': 'Microphone', 'output': ''}}), [
      {'action': 'configure', 'settings': {'audio_input': 'Microphone', 'output': ''}},
      {'action': 'outputs'},
    ]);
  });

  test('next step', () {
    expect(nextStep({'setup': {'busy': true, 'message': ''}})!.text, 'Setting up…');
    expect(nextStep({'steps': [{'id': 'runtime', 'ok': true}]}), isNull);
    final step = nextStep({
      'setup': {'phase': 'error', 'message': 'uv failed.'},
      'steps': [
        {'id': 'runtime', 'ok': false, 'problem': 'Needs setup.', 'fixes': [{'label': 'Set up now', 'action': 'setup'}]}
      ],
    })!;
    expect(step.text, 'uv failed. Needs setup.');
    expect(step.fixes.single.label, 'Set up now');
    final provider = nextStep({
      'steps': [
        {'id': 'provider', 'ok': false, 'problem': 'Key?', 'fixes': [{'label': 'Enter API key…', 'panel': 'provider'}]}
      ],
    })!;
    expect(provider.fixes.single.panel, isTrue);
  });
}

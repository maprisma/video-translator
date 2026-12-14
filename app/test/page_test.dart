import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:maprisma_video_translator/bridge.dart';
import 'package:maprisma_video_translator/translator_page.dart';

class FakeBridge extends Bridge {
  FakeBridge(this.state) : super(script: '/nonexistent');

  Json state;
  final sent = <Json>[];

  @override
  Future<Json> request(Json payload) async {
    sent.add(payload);
    return state;
  }
}

Json readyState({bool running = false}) => {
      'settings': {
        'audio_input': 'Audio output', 'output': 'hdmi', 'speech_model': 'small', 'source': 'auto',
        'target': 'German', 'provider': 'llama.cpp', 'model': 'gemma', 'endpoint': 'http://127.0.0.1:8080',
        'noise_filter': true, 'chunk_seconds': 5, 'auto_scroll': true, 'text_color': 'auto', 'caption_seconds': 5,
        'font_size': 24, 'background_transparency': -1, 'border_width': -1, 'history_lines': 500,
      },
      'outputs': [{'name': 'hdmi', 'label': 'HDMI'}],
      'models': ['gemma'],
      'steps': [{'id': 'runtime', 'ok': true}, {'id': 'device', 'ok': true}],
      'setup': {'busy': false},
      'checks': [],
      'text_colors': [{'value': 'auto', 'label': 'Automatic'}],
      'running': running,
      'overlay': running,
      'status': running ? 'Listening' : 'Ready',
      'destination': {
        'provider': 'llama.cpp', 'host': '127.0.0.1', 'address': '127.0.0.1:8080',
        'loopback': true, 'encrypted': false, 'problem': '',
      },
      'shortcuts': true,
    };

Future<void> pump(WidgetTester tester, FakeBridge bridge) async {
  tester.view.physicalSize = const Size(1000, 3000);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(MaterialApp(home: TranslatorPage(bridge: bridge, pollInterval: const Duration(hours: 1))));
  await tester.pumpAndSettle();
}

void main() {
  test('keyboard shortcut hints follow the desktop', () {
    final cosmic = shortcutsHint({'XDG_CURRENT_DESKTOP': 'COSMIC', 'HOME': '/h'});
    expect(cosmic, contains('COSMIC Settings'));
    final kde = shortcutsHint({'XDG_CURRENT_DESKTOP': 'KDE', 'HOME': '/h'});
    expect(kde, contains('System Settings'));
    expect(kde, contains('/h/.local/bin/video-trans toggle'));
    expect(kde, isNot(contains('COSMIC')));
    expect(shortcutsHint({'XDG_CURRENT_DESKTOP': 'Hyprland', 'HOME': '/h'}), contains('Hyprland configuration'));
    expect(shortcutsHint({'XDG_CURRENT_DESKTOP': 'GNOME', 'HOME': '/h'}), isNot(contains('COSMIC')));
  });

  testWidgets('the controller does not answer: the error and Try again, no endless spinner', (tester) async {
    final bridge = FakeBridge({'error': 'Maprisma Video Translator: the caption controller did not answer.'});
    await pump(tester, bridge);
    expect(find.byType(CircularProgressIndicator), findsNothing);
    expect(find.text('The caption controller could not be reached'), findsOneWidget);
    expect(find.text('Maprisma Video Translator: the caption controller did not answer.'), findsOneWidget);
    bridge.state = readyState();
    await tester.tap(find.text('Try again'));
    await tester.pumpAndSettle();
    expect(find.text('The caption controller could not be reached'), findsNothing);
    expect(find.text('Start'), findsOneWidget);
  });

  testWidgets('ready: Start sends start', (tester) async {
    final bridge = FakeBridge(readyState());
    await pump(tester, bridge);
    expect(find.text('Ready'), findsOneWidget);
    expect(find.text('Not ready yet'), findsNothing);
    expect(find.text('Corners'), findsOneWidget);
    expect(find.text('F12 saves a screenshot'), findsOneWidget);
    await tester.tap(find.text('Start'));
    await tester.pumpAndSettle();
    expect(bridge.sent.last, {'action': 'start'});
  });

  testWidgets('a setup step shows its fixes', (tester) async {
    final state = readyState()
      ..['steps'] = [
        {'id': 'runtime', 'ok': false, 'problem': 'Maprisma Video Translator needs a one-time setup.',
         'fixes': [{'label': 'Set up now', 'action': 'setup'}]}
      ];
    final bridge = FakeBridge(state);
    await pump(tester, bridge);
    expect(find.text('Not ready yet'), findsOneWidget);
    await tester.tap(find.text('Set up now'));
    await tester.pumpAndSettle();
    expect(bridge.sent.last, {'action': 'setup'});
  });

  testWidgets('while running, only live settings are enabled', (tester) async {
    final bridge = FakeBridge(readyState(running: true));
    await pump(tester, bridge);
    expect(find.text('Listening'), findsWidgets);
    final start = tester.widget<FilledButton>(find.ancestor(of: find.text('Start'), matching: find.byWidgetPredicate((w) => w is FilledButton)));
    expect(start.onPressed, isNull);
    await tester.tap(find.text('Stop'));
    await tester.pumpAndSettle();
    expect(bridge.sent.last, {'action': 'stop'});
  });

  testWidgets('destination note with provider, address and forwarding warning appears next to Start and in Translation server', (tester) async {
    final bridge = FakeBridge(readyState());
    // Default window size (680x860): Start and the destination note must both be visible without scrolling.
    tester.view.physicalSize = const Size(680, 860);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MaterialApp(home: TranslatorPage(bridge: bridge, pollInterval: const Duration(hours: 1))));
    await tester.pumpAndSettle();
    const expected = 'Recognised text goes to llama.cpp at 127.0.0.1:8080. '
        'The server there may pass it on to other services (for example a cloud model); '
        'Maprisma Video Translator cannot check this.';
    final startPos = tester.getTopLeft(find.text('Start'));
    final notePos = tester.getTopLeft(find.text(expected).first);
    expect(startPos.dy, lessThan(860));
    expect(notePos.dy, lessThan(860));
    expect((notePos.dy - startPos.dy).abs(), lessThan(120));
  });

  testWidgets('downloading Whisper shows progress and Cancel download instead of Download', (tester) async {
    final state = readyState()
      ..['downloading'] = true
      ..['download_progress'] = {
        'model': 'turbo',
        'downloaded': 800000000,
        'total': 1600000000,
        'percent': 50,
        'phase': 'downloading',
      }
      ..['status'] = 'Downloading Whisper turbo… 50%'
      ..['steps'] = [
        {'id': 'runtime', 'ok': true},
        {'id': 'device', 'ok': true},
        {
          'id': 'whisper',
          'ok': false,
          'problem': 'Downloading Whisper turbo (1.6 GB)…',
          'fixes': [],
        },
      ];
    final bridge = FakeBridge(state);
    await pump(tester, bridge);
    expect(find.text('Not ready yet'), findsOneWidget);
    expect(find.text('Downloading Whisper turbo (1.6 GB)…'), findsOneWidget);
    expect(find.text('50% · 800 MB / 1.6 GB'), findsOneWidget);
    expect(find.byType(LinearProgressIndicator), findsOneWidget);
    expect(find.text('Download Whisper turbo (1.6 GB)'), findsNothing);
    await tester.tap(find.text('Cancel download'));
    await tester.pumpAndSettle();
    expect(bridge.sent.last, {'action': 'cancel-download'});
  });
}

import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:maprisma_video_translator/ask_ai.dart';
import 'package:maprisma_video_translator/bridge.dart';
import 'package:maprisma_video_translator/translator_page.dart';
import 'package:maprisma_video_translator/widgets.dart';

class _FakeBridge extends Bridge {
  _FakeBridge(this.state) : super(script: '/nonexistent');

  Json state;
  final sent = <Json>[];

  @override
  Future<Json> request(Json payload) async {
    sent.add(payload);
    return state;
  }
}

class _FakeAskClient implements TranslatorAskClient {
  _FakeAskClient({
    this.helpers = const [],
    this.sharedHelperId = 'auto',
    this.answer,
    this.error,
    this.pending,
  });

  final List<TranslatorAiHelper> helpers;
  final String? sharedHelperId;
  final TranslatorAiAnswer? answer;
  final Object? error;
  Completer<TranslatorAiAnswer>? pending;
  final prompts = <String>[];
  final installed = <(String, String)>[];
  bool cancelled = false;

  @override
  Future<TranslatorAiDiscovery> discover() async =>
      TranslatorAiDiscovery(helpers: helpers, sharedHelperId: sharedHelperId);

  @override
  Future<TranslatorAiAnswer> ask({
    required TranslatorAiHelper helper,
    required String userPrompt,
    required Json state,
    required String languageCode,
  }) async {
    prompts.add(userPrompt);
    if (pending != null) return pending!.future;
    if (error != null) throw error!;
    return answer ??
        TranslatorAiAnswer(text: 'Use small Whisper and gemma.', actions: const [], helperName: helper.name);
  }

  @override
  Future<String> installTranslationModel({
    required LocalTranslationModelSpec spec,
    required String provider,
    required void Function(ModelInstallProgress progress) onProgress,
    required bool Function() isCancelled,
  }) async {
    installed.add((provider, spec.id));
    onProgress(const ModelInstallProgress(status: 'Installed', fraction: 1.0));
    return 'qwen2.5-7b-instruct-q4_k_m';
  }

  @override
  void cancel() => cancelled = true;
}

Json _readyState() => {
      'settings': {
        'audio_input': 'Audio output',
        'output': 'alsa_output.pci-0000_03_00.1.hdmi-surround71-extra1.monitor',
        'speech_model': 'medium',
        'source': 'auto',
        'target': 'German',
        'provider': 'llama.cpp',
        'model': 'Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002',
        'endpoint': 'http://127.0.0.1:8080',
        'noise_filter': true,
        'chunk_seconds': 5,
        'auto_scroll': true,
        'text_color': 'auto',
        'caption_seconds': 5,
        'font_size': 24,
        'background_transparency': -1,
        'border_width': -1,
        'history_lines': 500,
      },
      'outputs': [
        {
          'name': 'alsa_output.pci-0000_03_00.1.hdmi-surround71-extra1.monitor',
          'label': 'Navi 31 HDMI/DP Audio Digital Surround 7.1 (HDMI 2) [LG TV SSCR2]',
        }
      ],
      'models': ['Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002'],
      'steps': [
        {'id': 'runtime', 'ok': true},
        {'id': 'device', 'ok': true},
      ],
      'setup': {'busy': false},
      'checks': [
        {'id': 'whisper', 'label': 'Whisper', 'status': 'ok', 'detail': 'medium · downloaded and verified'},
      ],
      'text_colors': [
        {'value': 'auto', 'label': 'Automatic'},
      ],
      'running': false,
      'overlay': false,
      'status': 'Ready',
      'destination': {
        'provider': 'llama.cpp',
        'host': '127.0.0.1',
        'address': '127.0.0.1:8080',
        'loopback': true,
        'encrypted': false,
        'problem': '',
      },
      'shortcuts': true,
    };

void main() {
  group('ChoiceButton adaptive width', () {
    testWidgets('widens for long labels while keeping short labels at 240px and no overflow at 680px', (tester) async {
      tester.view.physicalSize = const Size(680, 900);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: ListView(
            padding: const EdgeInsets.all(20),
            children: [
              PrefGroup(title: 'Test', children: [
                PrefRow(title: 'Short', suffixes: [
                  ChoiceButton(
                    key: const ValueKey('short-choice'),
                    options: const [('de', 'German')],
                    value: 'de',
                    onPick: (_) {},
                  ),
                ]),
                PrefRow(title: 'Model', suffixes: [
                  ChoiceButton(
                    key: const ValueKey('model-choice'),
                    options: const [
                      ('Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002', 'Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002'),
                    ],
                    value: 'Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002',
                    onPick: (_) {},
                  ),
                ]),
                PrefRow(title: 'Device', suffixes: [
                  TextButton(onPressed: () {}, child: const Text('Refresh')),
                  ChoiceButton(
                    key: const ValueKey('device-choice'),
                    options: const [
                      ('hdmi', 'Navi 31 HDMI/DP Audio Digital Surround 7.1 (HDMI 2) [LG TV SSCR2]'),
                    ],
                    value: 'hdmi',
                    onPick: (_) {},
                  ),
                ]),
              ]),
            ],
          ),
        ),
      ));
      await tester.pumpAndSettle();

      final shortSize = tester.getSize(find.byKey(const ValueKey('short-choice')));
      final modelSize = tester.getSize(find.byKey(const ValueKey('model-choice')));
      final deviceSize = tester.getSize(find.byKey(const ValueKey('device-choice')));

      expect(shortSize.width, ChoiceButton.width);
      expect(modelSize.width, greaterThan(ChoiceButton.width));
      expect(deviceSize.width, greaterThan(ChoiceButton.width));
      expect(deviceSize.width, lessThanOrEqualTo(ChoiceButton.maxWidth));
      expect(tester.takeException(), isNull);
    });
  });

  group('parseTranslatorAiAnswer', () {
    test('derives deterministic labels from validated actions and ignores misleading AI labels', () {
      const raw = '''
For German captions, Whisper small is fast and Qwen4 is already installed.
```json
{
  "actions": [
    {"type": "select_model", "value": "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002", "label": "Spoofed label"},
    {"type": "download_whisper", "value": "small", "label": "Totally not a download"},
    {"type": "select_provider", "value": "Online", "label": "Keep translation local"},
    {"type": "load_models", "value": "", "label": "Anything"}
  ]
}
```
''';
      final parsed = parseTranslatorAiAnswer(
        raw,
        helperName: 'Pi',
        availableModels: {'Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002'},
        provider: 'llama.cpp',
        endpoint: 'http://127.0.0.1:8080',
      );
      expect(parsed.text, 'For German captions, Whisper small is fast and Qwen4 is already installed.');
      expect(parsed.actions.length, 4);
      expect(parsed.actions[0].label, 'Use Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002');
      expect(parsed.actions[1].label, 'Download Whisper small');
      expect(parsed.actions[2].label, 'Switch to Online');
      expect(parsed.actions[3].label, 'Load model list');
    });

    test('rejects unknown types, invalid whisper models, and local models when availableModels is empty', () {
      const raw = '''
Advice text.
```json
{
  "actions": [
    {"type": "run_shell", "value": "rm -rf /", "label": "Bad"},
    {"type": "download_whisper", "value": "evil-model", "label": "Bad whisper"},
    {"type": "select_model", "value": "arbitrary-model", "label": "Hallucinated"},
    {"type": "select_model", "value": "https://evil.example/model", "label": "URL"}
  ]
}
```
''';
      final parsed = parseTranslatorAiAnswer(
        raw,
        helperName: 'Pi',
        availableModels: const {},
        provider: 'llama.cpp',
      );
      expect(parsed.text, 'Advice text.');
      expect(parsed.actions, isEmpty);
    });

    test('parses install_translation_model for llama.cpp with deterministic label', () {
      const raw = '''
For Japanese to German on llama.cpp, install Qwen 2.5 7B.
```json
{"actions": [{"type": "install_translation_model", "value": "qwen2.5:7b", "label": "Spoofed"}]}
```
''';
      final parsed = parseTranslatorAiAnswer(
        raw,
        helperName: 'Antigravity',
        availableModels: const {},
        provider: 'llama.cpp',
      );
      expect(parsed.actions.length, 1);
      expect(parsed.actions.first.type, TranslatorAiActionType.installTranslationModel);
      expect(parsed.actions.first.value, 'qwen2.5:7b');
      expect(parsed.actions.first.label, 'Install Qwen 2.5 7B (4.7 GB)');
    });
  });

  group('effectiveHelperEnvironment', () {
    test('reads PATH entries from systemd environment.d/*.conf while preserving inherited PATH', () {
      final tmp = Directory.systemTemp.createTempSync('vt-envd-');
      addTearDown(() => tmp.deleteSync(recursive: true));
      final envDir = Directory('${tmp.path}/environment.d')..createSync();
      File('${envDir.path}/90-shared-ai.conf').writeAsStringSync('PATH=/mnt/Data/Ai/bin:\$PATH\n');

      final enriched = effectiveHelperEnvironment(
        {'HOME': tmp.path, 'PATH': '/usr/local/bin:/usr/bin'},
        homeOverride: tmp.path,
        configHome: tmp.path,
      );
      expect(enriched['PATH'], '/mnt/Data/Ai/bin:/usr/local/bin:/usr/bin');
    });
  });

  group('TranslatorAiDiscovery fail-closed', () {
    test('does not fall back to another helper when an explicit shared helper is unavailable', () {
      const discovery = TranslatorAiDiscovery(
        helpers: [
          TranslatorAiHelper(id: 'claude', name: 'Claude', destination: 'Claude', forwardingWarning: 'warn'),
        ],
        sharedHelperId: 'llama:qwen',
      );
      expect(discovery.resolve(), isNull);
      expect(discovery.explicitChoiceUnavailable, isTrue);
    });
  });

  group('TranslatorPage Ask AI integration', () {
    testWidgets('hides Ask AI button when no AI helper is installed', (tester) async {
      tester.view.physicalSize = const Size(680, 2600);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final bridge = _FakeBridge(_readyState());
      final askClient = _FakeAskClient(helpers: const []);
      await tester.pumpWidget(MaterialApp(
        home: TranslatorPage(
          bridge: bridge,
          pollInterval: const Duration(hours: 1),
          askClient: askClient,
        ),
      ));
      await tester.pumpAndSettle();

      expect(find.byKey(const ValueKey('video-trans-ask-ai-button')), findsNothing);
      expect(find.text('Choose automatically'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('opens panel before sending, then runs atomic download_whisper and validated select_model',
        (tester) async {
      tester.view.physicalSize = const Size(680, 2600);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final bridge = _FakeBridge(_readyState());
      final askClient = _FakeAskClient(
        helpers: const [
          TranslatorAiHelper(
            id: 'pi',
            name: 'Pi',
            destination: 'Pi',
            forwardingWarning: 'Pi may pass your question on to other services.',
          ),
        ],
        answer: const TranslatorAiAnswer(
          text: 'Install Whisper small and use Qwen4 for German.',
          helperName: 'Pi',
          provider: 'llama.cpp',
          endpoint: 'http://127.0.0.1:8080',
          actions: [
            TranslatorAiAction(
              type: TranslatorAiActionType.downloadWhisper,
              label: 'Download Whisper small',
              value: 'small',
            ),
            TranslatorAiAction(
              type: TranslatorAiActionType.selectModel,
              label: 'Use Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002',
              value: 'Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002',
            ),
          ],
        ),
      );
      await tester.pumpWidget(MaterialApp(
        home: TranslatorPage(
          bridge: bridge,
          pollInterval: const Duration(hours: 1),
          askClient: askClient,
        ),
      ));
      await tester.pumpAndSettle();

      // First click opens the panel so destination + forwarding warning are visible without sending yet.
      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-button')));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('video-trans-ask-ai-panel')), findsOneWidget);
      expect(askClient.prompts, isEmpty);

      // Explicit Ask submits the request.
      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-submit')));
      await tester.pumpAndSettle();
      expect(askClient.prompts.length, 1);
      expect(find.text('Install Whisper small and use Qwen4 for German.'), findsOneWidget);

      // Atomic download carries speech_model in one request.
      await tester.tap(find.text('Download Whisper small'));
      await tester.pumpAndSettle();
      expect(bridge.sent.last, {'action': 'download', 'speech_model': 'small'});

      await tester.tap(find.text('Use Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002'));
      await tester.pumpAndSettle();
      expect(
        bridge.sent.last,
        {'action': 'configure', 'settings': {'model': 'Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002'}},
      );
      expect(tester.takeException(), isNull);
    });

    testWidgets('cancel keeps Ask disabled until runner settles and ignores late error', (tester) async {
      tester.view.physicalSize = const Size(680, 2600);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final pending = Completer<TranslatorAiAnswer>();
      final bridge = _FakeBridge(_readyState());
      final askClient = _FakeAskClient(
        helpers: const [
          TranslatorAiHelper(
            id: 'pi',
            name: 'Pi',
            destination: 'Pi',
            forwardingWarning: 'Pi may pass your question on to other services.',
          ),
        ],
        pending: pending,
      );
      await tester.pumpWidget(MaterialApp(
        home: TranslatorPage(
          bridge: bridge,
          pollInterval: const Duration(hours: 1),
          askClient: askClient,
        ),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-submit')));
      await tester.pump();

      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-cancel')));
      await tester.pump();
      expect(askClient.cancelled, isTrue);
      // Submit is still not re-enabled while cancellation is settling.
      expect(find.byKey(const ValueKey('video-trans-ask-ai-submit')), findsNothing);

      pending.completeError('cancelled');
      await tester.pumpAndSettle();
      // Late error from the cancelled request is ignored and Ask is ready again.
      expect(find.text('cancelled'), findsNothing);
      expect(find.byKey(const ValueKey('video-trans-ask-ai-submit')), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('shows error message when Ask AI fails', (tester) async {
      tester.view.physicalSize = const Size(680, 2600);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final bridge = _FakeBridge(_readyState());
      final askClient = _FakeAskClient(
        helpers: const [
          TranslatorAiHelper(
            id: 'pi',
            name: 'Pi',
            destination: 'Pi',
            forwardingWarning: 'Pi may pass your question on to other services.',
          ),
        ],
        error: 'helper timed out',
      );
      await tester.pumpWidget(MaterialApp(
        home: TranslatorPage(
          bridge: bridge,
          pollInterval: const Duration(hours: 1),
          askClient: askClient,
        ),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-submit')));
      await tester.pumpAndSettle();

      expect(find.text('helper timed out'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('shows unavailable notice and disables Ask when explicit shared helper is missing', (tester) async {
      tester.view.physicalSize = const Size(680, 2600);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final bridge = _FakeBridge(_readyState());
      final askClient = _FakeAskClient(
        sharedHelperId: 'llama:qwen',
        helpers: const [
          TranslatorAiHelper(
            id: 'claude',
            name: 'Claude',
            destination: 'Claude',
            forwardingWarning: 'Claude may pass your question on to other services.',
          ),
        ],
      );
      await tester.pumpWidget(MaterialApp(
        home: TranslatorPage(
          bridge: bridge,
          pollInterval: const Duration(hours: 1),
          askClient: askClient,
        ),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const ValueKey('video-trans-ask-ai-button')));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('video-trans-ask-ai-unavailable')), findsOneWidget);
      final submit = tester.widget<FilledButton>(find.byKey(const ValueKey('video-trans-ask-ai-submit')));
      expect(submit.onPressed, isNull);
      expect(tester.takeException(), isNull);
    });
  });
}

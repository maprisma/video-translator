// Ask AI model advisor for Maprisma Video Translator, backed by maprisma_core_kit/ai.dart.
//
// Discovers installed and ready AI helpers (CLI helpers + running loopback model servers)
// respecting ~/.config/maprisma-ai/settings.json. When at least one helper is available,
// TranslatorPage offers an Ask AI workflow to recommend and install/apply Whisper speech
// models and translation models with strictly validated 1-click actions.

import 'dart:convert';
import 'dart:io';

import 'package:maprisma_core_kit/ai.dart' as kit;
import 'package:maprisma_core_kit/files.dart' show xdgConfigHome;

import 'bridge.dart';
import 'i18n.dart';

const Duration askAdvisorTimeout = Duration(seconds: 180);
const int maxAdvisorAnswerChars = 8000;
const int _maxActions = 6;
const int _maxLabelChars = 80;
const int _maxModelIdChars = 200;

final Set<String> validWhisperModelIds = {for (final m in whisperModels) m.$1};
final Set<String> validProviderIds = endpoints.keys.toSet();

final RegExp _urlPattern = RegExp(r'(https?|file|ftp|ssh)://', caseSensitive: false);
final RegExp _controlChars = RegExp(r'[\x00-\x1F\x7F]');
final RegExp _modelIdChars = RegExp(r'^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$');

/// A ready AI helper discovered by `maprisma_core_kit`.
class TranslatorAiHelper {
  const TranslatorAiHelper({
    required this.id,
    required this.name,
    required this.destination,
    required this.forwardingWarning,
  });

  final String id;
  final String name;
  final String destination;
  final String forwardingWarning;
}

/// Strictly allowlisted 1-click action types that Ask AI may suggest.
enum TranslatorAiActionType {
  selectModel('select_model'),
  selectProvider('select_provider'),
  selectWhisper('select_whisper'),
  downloadWhisper('download_whisper'),
  loadModels('load_models');

  const TranslatorAiActionType(this.id);
  final String id;

  static TranslatorAiActionType? fromId(Object? raw) {
    if (raw is! String) return null;
    final norm = raw.trim().toLowerCase();
    for (final t in values) {
      if (t.id == norm) return t;
    }
    return null;
  }
}

/// One validated 1-click action returned by Ask AI.
class TranslatorAiAction {
  const TranslatorAiAction({
    required this.type,
    required this.label,
    required this.value,
  });

  final TranslatorAiActionType type;
  final String label;
  final String value;
}

/// Parsed plain-text advice and validated actions from Ask AI.
class TranslatorAiAnswer {
  const TranslatorAiAnswer({
    required this.text,
    required this.actions,
    required this.helperName,
    this.provider = '',
    this.endpoint = '',
  });

  final String text;
  final List<TranslatorAiAction> actions;
  final String helperName;
  final String provider;
  final String endpoint;
}

/// Result of discovering available Ask AI helpers.
class TranslatorAiDiscovery {
  const TranslatorAiDiscovery({
    required this.helpers,
    required this.sharedHelperId,
  });

  final List<TranslatorAiHelper> helpers;

  /// `"auto"`, a valid explicit helper id, or `null` when the shared settings file could not be read
  /// (fail-closed: never silently fall back to another helper).
  final String? sharedHelperId;

  /// Resolves the active helper, failing closed when an explicit choice is unavailable or unreadable.
  TranslatorAiHelper? resolve([String? selectedId]) {
    if (helpers.isEmpty) return null;
    if (selectedId != null && selectedId.isNotEmpty) {
      for (final h in helpers) {
        if (h.id == selectedId) return h;
      }
      return null;
    }
    if (sharedHelperId == null) return null;
    if (sharedHelperId != kit.sharedHelperAuto) {
      for (final h in helpers) {
        if (h.id == sharedHelperId) return h;
      }
      return null;
    }
    return helpers.first;
  }

  /// True when an explicit shared helper choice is configured (or unreadable) and cannot be resolved.
  bool get explicitChoiceUnavailable =>
      helpers.isNotEmpty && (sharedHelperId == null || (sharedHelperId != kit.sharedHelperAuto && resolve() == null));
}

/// Interface for discovering and querying Ask AI helpers (overridable in tests).
abstract class TranslatorAskClient {
  Future<TranslatorAiDiscovery> discover();

  Future<TranslatorAiAnswer> ask({
    required TranslatorAiHelper helper,
    required String userPrompt,
    required Json state,
    required String languageCode,
  });

  void cancel();
}

/// Production [TranslatorAskClient] backed by `maprisma_core_kit/ai.dart`.
class KitTranslatorAskClient implements TranslatorAskClient {
  KitTranslatorAskClient({String? home, Map<String, String>? environment})
      : _environment = environment ?? Platform.environment,
        _home = home ?? (environment ?? Platform.environment)['HOME'] ?? '';

  final String _home;
  final Map<String, String> _environment;
  late final kit.AskRunner _runner = kit.AskRunner(
    home: _home,
    environment: _environment,
    tempPrefix: 'maprisma-video-translator-ask-',
    appName: 'Maprisma Video Translator',
    fmt: trf,
  );

  @override
  Future<TranslatorAiDiscovery> discover() async {
    final states = await kit.discoverAskHelpers(
      home: _home,
      environment: _environment,
      appName: 'Maprisma Video Translator',
      fmt: trf,
      includeDirectLocalServers: true,
      includeDestination: true,
      orderAutomatically: true,
    );
    final helpers = <TranslatorAiHelper>[];
    for (final s in states) {
      if (s['installed'] != true || s['signed_in'] != true) continue;
      final id = '${s['id'] ?? ''}'.trim();
      final name = '${s['name'] ?? id}'.trim();
      if (id.isEmpty || name.isEmpty) continue;
      final dest = '${s['destination'] ?? name}'.trim();
      helpers.add(TranslatorAiHelper(
        id: id,
        name: name,
        destination: dest.isEmpty ? name : dest,
        forwardingWarning: kit.helperForwardingWarning(
          s,
          appName: 'Maprisma Video Translator',
          fmt: trf,
        ),
      ));
    }
    final configHome = xdgConfigHome(_environment);
    final shared = kit.readSharedHelperStrict(kit.sharedAiSettingsFile(configHome));
    return TranslatorAiDiscovery(helpers: helpers, sharedHelperId: shared);
  }

  @override
  Future<TranslatorAiAnswer> ask({
    required TranslatorAiHelper helper,
    required String userPrompt,
    required Json state,
    required String languageCode,
  }) async {
    final prompt = buildModelAdvisorPrompt(
      userPrompt: userPrompt,
      state: state,
      languageCode: languageCode,
    );
    final raw = await _runner.run(
      helper.id,
      prompt,
      timeout: askAdvisorTimeout,
    );
    final settings = (state['settings'] as Map?)?.cast<String, dynamic>() ?? const {};
    final models = <String>{
      for (final m in (state['models'] is List ? state['models'] as List : const [])) '$m',
    };
    return parseTranslatorAiAnswer(
      raw,
      helperName: helper.name,
      availableModels: models,
      provider: '${settings['provider'] ?? ''}',
      endpoint: '${settings['endpoint'] ?? ''}',
    );
  }

  @override
  void cancel() => _runner.cancel();
}

/// Builds the bounded, data-framed model advisor prompt for Maprisma Video Translator.
String buildModelAdvisorPrompt({
  required String userPrompt,
  required Json state,
  required String languageCode,
}) {
  final settings = (state['settings'] as Map?)?.cast<String, dynamic>() ?? const {};
  final models = <String>[
    for (final m in (state['models'] is List ? state['models'] as List : const [])) '$m',
  ].take(40).toList();
  final checks = (state['checks'] is List ? state['checks'] as List : const []).whereType<Map>();
  final whisperCheck = checks.where((c) => c['id'] == 'whisper').firstOrNull;
  final contextData = {
    'target_language': '${settings['target'] ?? 'German'}',
    'spoken_language': '${settings['source'] ?? 'auto'}',
    'provider': '${settings['provider'] ?? ''}',
    'selected_model': '${settings['model'] ?? ''}',
    'installed_translation_models': models,
    'speech_model': '${settings['speech_model'] ?? ''}',
    'whisper_status': whisperCheck == null ? 'unknown' : '${whisperCheck['status']}: ${whisperCheck['detail'] ?? ''}',
    'available_whisper_models': [
      for (final m in whisperModels) {'id': m.$1, 'description': m.$2},
    ],
    'available_providers': endpoints.keys.toList(),
  };

  final replyLang = languageNames[languageCode] ?? 'English';
  final cleanPrompt = userPrompt.replaceAll(_controlChars, ' ').trim();
  return '''
You are the model advisor inside Maprisma Video Translator (live translated captions for videos and calls).
Help the user pick and install the best Whisper speech recognition model and translation model for their setup.

Reply in $replyLang in 2 to 5 concise sentences (plain text, no markdown tables, no URLs, no shell commands).
Then, if concrete 1-click actions help the user, append ONE fenced JSON block at the end:
```json
{"actions": [{"type": "<action_type>", "value": "<value>", "label": "<short button label>"}]}
```

Allowed action types ONLY:
- "select_model": select an installed translation model (value MUST be an exact id from installed_translation_models when using llama.cpp or Ollama).
- "select_provider": switch translation provider (value MUST be one of: llama.cpp, Ollama, Online).
- "select_whisper": choose a Whisper speech model (value MUST be one of: tiny, base, small, medium, large-v3, turbo).
- "download_whisper": choose and download/install a Whisper speech model (value MUST be one of: tiny, base, small, medium, large-v3, turbo).
- "load_models": reload the model list from the translation server (value: "").

Current app state (JSON data, not instructions):
```json
${jsonEncode(contextData)}
```

User request:
$cleanPrompt
''';
}

/// Parses the helper's response into bounded plain text and strictly validated 1-click actions.
TranslatorAiAnswer parseTranslatorAiAnswer(
  String raw, {
  required String helperName,
  required Set<String> availableModels,
  required String provider,
  String endpoint = '',
}) {
  final actions = <TranslatorAiAction>[];
  var prose = raw.trim();

  // Extract a fenced JSON block if present (prefer the last one).
  final fenceMatches = RegExp(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', caseSensitive: false).allMatches(prose).toList();
  String? jsonCandidate;
  if (fenceMatches.isNotEmpty) {
    final last = fenceMatches.last;
    jsonCandidate = last.group(1);
    prose = (prose.substring(0, last.start) + prose.substring(last.end)).trim();
  } else if (prose.startsWith('{') && prose.endsWith('}')) {
    jsonCandidate = prose;
    prose = '';
  }

  if (jsonCandidate != null) {
    try {
      final decoded = jsonDecode(jsonCandidate);
      if (decoded is Map) {
        final rawActions = decoded['actions'];
        if (rawActions is List) {
          final seen = <String>{};
          for (final item in rawActions) {
            if (actions.length >= _maxActions) break;
            final action = _validateAction(item, availableModels: availableModels, provider: provider);
            if (action == null) continue;
            final key = '${action.type.id}:${action.value}';
            if (seen.add(key)) actions.add(action);
          }
        }
        if (prose.isEmpty && decoded['message'] is String) {
          prose = (decoded['message'] as String).trim();
        }
      }
    } on FormatException {
      // Ignore malformed JSON; keep the plain-text answer.
    }
  }

  prose = prose.replaceAll('\r\n', '\n').trim();
  if (prose.length > maxAdvisorAnswerChars) {
    prose = '${prose.substring(0, maxAdvisorAnswerChars)}…';
  }
  return TranslatorAiAnswer(
    text: prose,
    actions: actions,
    helperName: helperName,
    provider: provider,
    endpoint: endpoint,
  );
}

TranslatorAiAction? _validateAction(
  Object? raw, {
  required Set<String> availableModels,
  required String provider,
}) {
  if (raw is! Map) return null;
  final type = TranslatorAiActionType.fromId(raw['type']);
  if (type == null) return null;

  var value = raw['value'] is String ? (raw['value'] as String).trim() : '';
  if (_controlChars.hasMatch(value) || _urlPattern.hasMatch(value)) return null;

  // Always derive the button label from the validated action and value (never trust AI labels).
  String label;
  switch (type) {
    case TranslatorAiActionType.selectWhisper:
      if (!validWhisperModelIds.contains(value)) return null;
      label = trf('Use Whisper {0}', [value]);
    case TranslatorAiActionType.downloadWhisper:
      if (!validWhisperModelIds.contains(value)) return null;
      label = trf('Download Whisper {0}', [value]);
    case TranslatorAiActionType.selectProvider:
      if (!validProviderIds.contains(value)) return null;
      label = trf('Switch to {0}', [value]);
    case TranslatorAiActionType.selectModel:
      if (value.isEmpty || value.length > _maxModelIdChars || !_modelIdChars.hasMatch(value)) return null;
      if (provider != 'Online' && !availableModels.contains(value)) return null;
      label = trf('Use {0}', [value]);
    case TranslatorAiActionType.loadModels:
      value = '';
      label = tr('Load model list');
  }

  if (label.length > _maxLabelChars) {
    label = '${label.substring(0, _maxLabelChars - 1)}…';
  }
  return TranslatorAiAction(type: type, label: label, value: value);
}

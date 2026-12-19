// The Maprisma Video Translator window: the controls (Start / Stop / Captions), what needs setting up,
// then Listening, Translation, Translation server and Captions (the groups of the Omarchy popup
// and the GNOME settings window). Every change goes to the controller at once through the
// bridge, or straight to the settings file while Maprisma Video Translator is off. The state is polled
// every 1.5 s while the window is open.

import 'dart:async';
import 'dart:io' show Platform;
import 'dart:ui' show AppExitResponse;

import 'package:flutter/material.dart';
import 'package:maprisma_ui/update.dart';

import 'app_look.dart';
import 'app_theme.dart';
import 'ask_ai.dart';
import 'bridge.dart';
import 'desktop_look.dart' show desktopName;
import 'i18n.dart';
import 'look.dart';
import 'skin.dart';
import 'widgets.dart';

/// A number as JavaScript prints it (800, not 800.0).
String jsNumber(Object? value) {
  if (value is num && value == value.roundToDouble() && value.isFinite) return value.toInt().toString();
  return '$value';
}

/// The choices, with the current value added when the list does not know it.
List<Option> withCurrent(List<Option> options, String? value, [String Function(String)? label]) {
  if (value == null || value.isEmpty || options.any((o) => o.$1 == value)) return options;
  return [...options, (value, label?.call(value) ?? value)];
}

class TranslatorPage extends StatefulWidget {
  const TranslatorPage({
    super.key,
    required this.bridge,
    this.pollInterval = const Duration(milliseconds: 1500),
    this.updater,
    this.askClient,
  });

  final Bridge bridge;
  final Duration pollInterval;
  final Updater? updater;
  final TranslatorAskClient? askClient;

  @override
  State<TranslatorPage> createState() => _TranslatorPageState();
}

class _TranslatorPageState extends State<TranslatorPage> {
  Json _state = {};
  Timer? _timer;
  bool _polling = false;
  // Why the first state didn't come (the helper's socket or bridge failed): shown instead of an
  // endless spinner, with Try again; null while waiting or once a state came.
  String? _loadError;
  late final AppLifecycleListener _lifecycle;

  final _endpoint = TextEditingController();
  final _modelId = TextEditingController();
  final _token = TextEditingController();
  final _askPrompt = TextEditingController();
  final _endpointFocus = FocusNode();
  final _modelFocus = FocusNode();
  final _serverKey = GlobalKey();
  final _updatesKey = GlobalKey();
  final _scroll = ScrollController();

  // Ask AI model advisor (shown only when an Ask AI client is provided and at least one helper is ready).
  List<TranslatorAiHelper> _aiHelpers = const [];
  String? _sharedAiHelperId = 'auto';
  String? _selectedAiHelperId;
  bool _askOpen = false;
  bool _askBusy = false;
  bool _askCancelling = false;
  int _askRequestId = 0;
  TranslatorAiAnswer? _askAnswer;
  String? _askError;

  // Local translation model install state (llama.cpp GGUF / Ollama pull).
  String? _installingModelId;
  String _installModelStatus = '';
  double? _installModelProgress;
  bool _cancelModelInstall = false;
  String? _installModelError;

  // Number fields wait 400 ms after the last change before they are saved.
  final Map<String, double> _pending = {};
  final Map<String, Timer> _saveTimers = {};

  @override
  void initState() {
    super.initState();
    _refresh();
    if (widget.askClient != null) unawaited(_discoverAi());
    _timer = Timer.periodic(widget.pollInterval, (_) => _refresh());
    // Closing the window: a controller without captions on screen exits, as when the Omarchy
    // popup closed. Resuming refreshes Ask AI helpers (e.g. if a local model server started).
    _lifecycle = AppLifecycleListener(
      onResume: () {
        if (widget.askClient != null) unawaited(_discoverAi());
      },
      onExitRequested: () async {
        await widget.bridge.request({'action': 'release'}).timeout(const Duration(seconds: 3), onTimeout: () => {});
        return AppExitResponse.exit;
      },
    );
  }

  @override
  void dispose() {
    _cancelModelInstall = true;
    _timer?.cancel();
    for (final timer in _saveTimers.values) {
      timer.cancel();
    }
    widget.askClient?.cancel();
    _lifecycle.dispose();
    for (final c in [_endpoint, _modelId, _token, _askPrompt]) {
      c.dispose();
    }
    _endpointFocus.dispose();
    _modelFocus.dispose();
    _scroll.dispose();
    super.dispose();
  }

  Future<void> _discoverAi() async {
    final client = widget.askClient;
    if (client == null) return;
    try {
      final result = await client.discover();
      if (!mounted) return;
      setState(() {
        _aiHelpers = result.helpers;
        _sharedAiHelperId = result.sharedHelperId;
      });
    } catch (_) {
      // Discovery failure simply leaves Ask AI hidden.
    }
  }

  TranslatorAiDiscovery get _aiDiscovery =>
      TranslatorAiDiscovery(helpers: _aiHelpers, sharedHelperId: _sharedAiHelperId);

  TranslatorAiHelper? get _activeAiHelper => _aiDiscovery.resolve(_selectedAiHelperId);

  bool get _askAvailable => _aiHelpers.isNotEmpty;

  void _cancelAskAi({bool closePanel = false}) {
    if (_askBusy) {
      _askRequestId++;
      widget.askClient?.cancel();
      setState(() {
        _askCancelling = true;
        if (closePanel) _askOpen = false;
      });
    } else if (closePanel) {
      setState(() => _askOpen = false);
    }
  }

  Future<void> _runAskAi([String? customPrompt]) async {
    final client = widget.askClient;
    final helper = _activeAiHelper;
    if (client == null || helper == null || _askBusy || _askCancelling) return;
    final target = '${_settings['target'] ?? 'German'}';
    final source = '${_settings['source'] ?? 'auto'}';
    final prompt = (customPrompt ?? _askPrompt.text).trim();
    final effectivePrompt = prompt.isNotEmpty
        ? prompt
        : trf(
            'Recommend and set up the best Whisper speech recognition model and translation model for {0} (spoken: {1}).',
            [target, source],
          );
    final requestId = ++_askRequestId;
    setState(() {
      _askOpen = true;
      _askBusy = true;
      _askCancelling = false;
      _askError = null;
    });
    try {
      final answer = await client.ask(
        helper: helper,
        userPrompt: effectivePrompt,
        state: _state,
        languageCode: _activeLanguage,
      );
      if (!mounted) return;
      if (requestId != _askRequestId) {
        setState(() {
          _askBusy = false;
          _askCancelling = false;
        });
        return;
      }
      setState(() {
        _askAnswer = answer;
        _askBusy = false;
        _askCancelling = false;
      });
    } catch (error) {
      if (!mounted) return;
      if (requestId != _askRequestId) {
        setState(() {
          _askBusy = false;
          _askCancelling = false;
        });
        return;
      }
      setState(() {
        _askError = '$error';
        _askBusy = false;
        _askCancelling = false;
      });
    }
  }

  Future<void> _applyAiAction(TranslatorAiAction action) async {
    switch (action.type) {
      case TranslatorAiActionType.selectModel:
        final currentProvider = '${_settings['provider'] ?? ''}';
        final currentEndpoint = '${_settings['endpoint'] ?? ''}';
        final answer = _askAnswer;
        final currentModels = <String>{
          for (final m in (_state['models'] is List ? _state['models'] as List : const [])) '$m',
        };
        final providerChanged = answer != null &&
            ((answer.provider.isNotEmpty && answer.provider != currentProvider) ||
                (answer.endpoint.isNotEmpty && answer.endpoint != currentEndpoint));
        final missingLocal = currentProvider != 'Online' && !currentModels.contains(action.value);
        if (providerChanged || missingLocal) {
          if (!mounted) return;
          ScaffoldMessenger.of(context)
            ..hideCurrentSnackBar()
            ..showSnackBar(SnackBar(
              content: Text(tr('That model is not available on the current translation server. Reload the model list first.')),
              duration: const Duration(seconds: 5),
            ));
          return;
        }
        await _send({'action': 'configure', 'settings': {'model': action.value}});
      case TranslatorAiActionType.installTranslationModel:
        final spec = findLocalTranslationSpec(action.value);
        if (spec != null) {
          await _installLocalTranslationModel(spec);
        }
      case TranslatorAiActionType.selectProvider:
        await _send({
          'action': 'configure',
          'settings': {'provider': action.value, 'model': '', 'endpoint': endpoints[action.value]},
        });
        await _send({'action': 'models'});
      case TranslatorAiActionType.selectWhisper:
        await _send({'action': 'configure', 'settings': {'speech_model': action.value}});
      case TranslatorAiActionType.downloadWhisper:
        if (_runtimeReady && !_locked) {
          await _send({'action': 'download', 'speech_model': action.value});
        }
      case TranslatorAiActionType.loadModels:
        await _send({'action': 'models'});
    }
  }

  Future<void> _installLocalTranslationModel(LocalTranslationModelSpec spec) async {
    final client = widget.askClient;
    if (client == null || _installingModelId != null) return;
    final provider = '${_settings['provider'] ?? ''}';
    setState(() {
      _installingModelId = spec.id;
      _installModelStatus = trf('Preparing {0}…', [spec.label]);
      _installModelProgress = null;
      _cancelModelInstall = false;
      _installModelError = null;
    });
    try {
      final installedModel = await client.installTranslationModel(
        spec: spec,
        provider: provider,
        onProgress: (p) {
          if (!mounted) return;
          setState(() {
            _installModelStatus = p.status;
            _installModelProgress = p.fraction;
          });
        },
        isCancelled: () => _cancelModelInstall || !mounted,
      );
      if (!mounted) return;
      await _send({'action': 'models'});
      if (!mounted) return;
      if (installedModel.isNotEmpty) {
        await _send({'action': 'configure', 'settings': {'model': installedModel}});
      }
      if (!mounted) return;
      setState(() {
        _installingModelId = null;
        _installModelStatus = '';
        _installModelProgress = null;
      });
    } catch (error) {
      if (!mounted) return;
      setState(() {
        _installingModelId = null;
        _installModelStatus = '';
        _installModelProgress = null;
        _installModelError = _cancelModelInstall ? null : '$error'.replaceFirst('Bad state: ', '');
      });
    }
  }

  Json get _settings => (_state['settings'] as Map?)?.cast<String, dynamic>() ?? {};

  Future<void> _send(Json payload) async {
    final state = await widget.bridge.request(payload);
    if (!mounted) return;
    if (state['error'] != null) {
      ScaffoldMessenger.of(context)
        ..hideCurrentSnackBar()
        ..showSnackBar(SnackBar(content: Text(tr('${state['error']}')), duration: const Duration(seconds: 6)));
    } else {
      _update(state);
    }
  }

  void _configure(Json settings) => _send({'action': 'configure', 'settings': settings});

  Future<void> _refresh() async {
    // Skip a poll while one is still on its way, so the controls do not jump back.
    if (_polling) return;
    _polling = true;
    // hold: the controller stays while this window is open, even when the panel menu closes.
    final state = await widget.bridge.request({'action': 'state', 'hold': true});
    _polling = false;
    if (!mounted) return;
    if (state['error'] == null && state['settings'] is Map) {
      _loadError = null;
      _update(state);
    } else if (!_loaded) {
      final error = state['error'];
      setState(() => _loadError = error == null ? tr('Maprisma Video Translator: unexpected answer from the caption controller') : tr('$error'));
    }
  }

  void _update(Json state) {
    if (state['settings'] is! Map) return;
    setState(() {
      _state = state;
      final settings = _settings;
      // Refreshes leave a field alone while the cursor is in it.
      if (!_endpointFocus.hasFocus) _endpoint.text = '${settings['endpoint'] ?? ''}';
      if (!_modelFocus.hasFocus) _modelId.text = '${settings['model'] ?? ''}';
    });
  }

  void _applyFix(Fix fix) {
    for (final request in fix.requests) {
      _send(request);
    }
    if (fix.panel) {
      final target = _serverKey.currentContext;
      if (target != null) Scrollable.ensureVisible(target, duration: const Duration(milliseconds: 300));
      (_settings['provider'] == 'Online' && '${_settings['endpoint']}'.isNotEmpty ? _modelFocus : _endpointFocus)
          .requestFocus();
    }
  }

  void _number(String key, double value) {
    setState(() => _pending[key] = value);
    _saveTimers[key]?.cancel();
    _saveTimers[key] = Timer(const Duration(milliseconds: 400), () {
      _saveTimers.remove(key);
      _pending.remove(key);
      _configure({key: value.round()});
    });
  }

  // ------------------------------------------------------------------- state

  List<Map> get _steps => (_state['steps'] is List ? _state['steps'] as List : const []).whereType<Map>().toList();
  bool get _loaded => _state['settings'] is Map;
  bool get _runtimeReady => _loaded && !_steps.any((s) => s['id'] == 'runtime' && s['ok'] != true);
  bool get _ready => _loaded && _steps.isNotEmpty && _steps.every((s) => s['ok'] == true);
  bool get _running => _state['running'] == true;
  bool get _locked =>
      _running || _state['starting'] == true || _state['downloading'] == true || _state['stopping'] == true;

  bool _enabled(String key) => !_locked || liveSettings.contains(key);

  // ------------------------------------------------------------------- build

  /// The first state didn't come: what went wrong and one action (layout rule: never a blank
  /// area or an endless spinner).
  Widget _loadFailed(String error) {
    final theme = Theme.of(context);
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(AppSpace.lg),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(tr('The caption controller could not be reached'), style: theme.textTheme.bodyMedium, textAlign: TextAlign.center),
            const SizedBox(height: AppSpace.xs),
            SelectableText(error, style: theme.textTheme.bodySmall?.copyWith(fontFamily: monoFont(context), color: theme.colorScheme.onSurfaceVariant), textAlign: TextAlign.center),
            const SizedBox(height: AppSpace.md),
            FilledButton(
              onPressed: () {
                setState(() => _loadError = null);
                _refresh();
              },
              child: Text(tr('Try again')),
            ),
          ],
        ),
      ),
    );
  }

  String get _activeLanguage => interfaceLanguage == 'auto' ? systemLanguage() : interfaceLanguage;

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: !_loaded
          ? (_loadError == null ? const Center(child: CircularProgressIndicator()) : _loadFailed(_loadError!))
          : Scrollbar(
              controller: _scroll,
              child: ListView(
                controller: _scroll,
                padding: const EdgeInsets.all(AppSpace.lg),
                children: [
                  if (widget.updater case final updater?)
                    Align(
                      alignment: Alignment.centerRight,
                      child: UpdateHeaderButton(
                        updater: updater,
                        language: _activeLanguage,
                        onOpenSettings: () {
                          final target = _updatesKey.currentContext;
                          if (target != null) {
                            unawaited(Scrollable.ensureVisible(target, duration: const Duration(milliseconds: 250)));
                          }
                        },
                      ),
                    ),
                  _languageGroup(),
                  _statusGroup(),
                  ?_stepGroup(),
                  _listeningGroup(),
                  _translationGroup(),
                  _serverGroup(),
                  _captionsGroup(),
                  _appearanceGroup(),
                  _shortcutsGroup(),
                  if (widget.updater case final updater?)
                    KeyedSubtree(
                      key: _updatesKey,
                      child: UpdateSettingsSection(updater: updater, language: _activeLanguage),
                    ),
                ],
              ),
            ),
    );
  }

  Widget _languageGroup() => PrefGroup(children: [
    PrefRow(title: tr('Language'), suffixes: [ChoiceButton(
      options: [('auto', trf('System ({0})', [languageNames[systemLanguage()]])),
        ...languageNames.entries.map((e) => (e.key, e.value))],
      value: interfaceLanguage,
      onPick: (value) {
        try { setInterfaceLanguage(value); setState(() {}); }
        catch (error) { ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(trf('Could not save language setting: {0}', [error])))); }
      },
    )]),
    ..._lookRows(),
  ]);

  /// Settings › Corners and F12 saves a screenshot (look.dart; the applet and tray read them too).
  List<Widget> _lookRows() {
    final desktop = desktopLook.value.rounding;
    void save(void Function() write) {
      try {
        write();
        setState(() {});
      } catch (error) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('$error')));
      }
    }

    return [
      PrefRow(title: tr('Corners'), suffixes: [ChoiceButton(
        title: tr('Corners'),
        options: [for (final choice in cornerChoices) (choice, cornerLabel(choice, desktop))],
        value: look.value.corners,
        onPick: (value) => save(() => saveLook(corners: value)),
      )]),
      PrefRow(
        title: tr('App skin'),
        subtitle: tr('Visual accent for cards and borders; Native keeps your desktop theme untouched.'),
        suffixes: [ChoiceButton(
          title: tr('App skin'),
          options: [for (final choice in perAppSkins) (choice, skinLabel(choice, tr))],
          value: look.value.skin,
          optionColor: (choice) => skinStyle(choice)?.accent,
          onPick: (value) => save(() => saveLook(skin: value)),
        )],
      ),
      SwitchPrefRow(
        title: tr('F12 saves a screenshot'),
        value: look.value.screenshotKey,
        onChanged: (on) => save(() => saveLook(screenshotKey: on)),
      ),
    ];
  }

  Widget _statusGroup() {
    final theme = Theme.of(context);
    final setup = _state['setup'] is Map ? _state['setup'] as Map : const {};
    final setupMessage = setup['busy'] == true || setup['phase'] == 'error' ? '${setup['message'] ?? ''}' : '';
    final status = setupMessage.isNotEmpty ? setupMessage : '${_state['status'] ?? ''}';
    final stopping = _state['stopping'] == true;
    final checks = (_state['checks'] is List ? _state['checks'] as List : const []).whereType<Map>().toList();
    final anyError = checks.any((c) => c['status'] == 'error');
    final destination = destinationNote(_state['destination'], provider: _settings['provider'] as String?);
    return PrefGroup(children: [
      Padding(
        padding: const EdgeInsets.all(AppSpace.md),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Icon(Icons.subtitles_outlined, color: _running ? stateColors(context).ok : theme.colorScheme.primary),
                const SizedBox(width: AppSpace.sm),
                Expanded(child: Text(tr('Maprisma Video Translator'), style: theme.textTheme.titleSmall)),
                FilledButton.icon(
                  onPressed: _ready && !_running && !stopping && _state['downloading'] != true && setup['busy'] != true
                      ? () => _send({'action': 'start'})
                      : null,
                  icon: const Icon(Icons.play_arrow),
                  label: Text(tr('Start')),
                ),
                const SizedBox(width: AppSpace.sm),
                OutlinedButton.icon(
                  onPressed: (_running || _state['overlay'] == true) && !stopping ? () => _send({'action': 'stop'}) : null,
                  icon: const Icon(Icons.stop),
                  label: Text(tr('Stop')),
                ),
                const SizedBox(width: AppSpace.sm),
                OutlinedButton(
                  onPressed: _runtimeReady ? () => _send({'action': 'show'}) : null,
                  child: Text(tr('Captions')),
                ),
              ],
            ),
            if (status.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(top: AppSpace.sm),
                child: Text(tr(status),
                    style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
              ),
            if ((_state['downloading'] == true || _state['download_progress'] is Map) && nextStep(_state) == null)
              Padding(
                padding: const EdgeInsets.only(top: AppSpace.sm),
                child: LinearProgressIndicator(value: _downloadProgressValue()),
              ),
            if (destination.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(top: AppSpace.xs),
                child: Text(destination,
                    style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
              ),
          ],
        ),
      ),
      for (final check in checks)
        if (check['status'] != 'ok' || anyError)
          PrefRow(
            title: '${{'ok': '✓', 'error': '✕'}[check['status']] ?? '…'} ${tr('${check['label'] ?? ''}')}',
            subtitle: checkDetail(check, _settings),
            error: check['status'] == 'error',
          ),
    ]);
  }

  double? _downloadProgressValue() {
    final progress = _state['download_progress'];
    if (progress is! Map) return null;
    if (progress['phase'] == 'verifying') return null;
    final pct = progress['percent'];
    if (pct is num) return (pct / 100.0).clamp(0.0, 1.0);
    return null;
  }

  String _downloadProgressLabel() {
    final progress = _state['download_progress'];
    if (progress is! Map) return '';
    if (progress['phase'] == 'verifying') return tr('Verifying checksums…');
    final pct = progress['percent'];
    final downloaded = progress['downloaded'];
    final total = progress['total'];
    if (pct is num && downloaded is num && total is num && total > 0) {
      return '${pct.round()}% · ${_formatBytes(downloaded.toInt())} / ${_formatBytes(total.toInt())}';
    }
    if (pct is num) return '${pct.round()}%';
    return '';
  }

  static String _formatBytes(int bytes) {
    if (bytes >= 1000000000) return '${(bytes / 1000000000).toStringAsFixed(1)} GB';
    return '${(bytes / 1000000).round()} MB';
  }

  Widget? _stepGroup() {
    final step = nextStep(_state);
    if (step == null) return null;
    final downloading = _state['downloading'] == true || _state['download_progress'] is Map;
    final progressLabel = downloading ? _downloadProgressLabel() : '';
    final cancelAction = _state['downloading'] == true ? 'cancel-download' : 'stop';
    return PrefGroup(title: tr('Not ready yet'), children: [
      PrefRow(title: step.text, subtitle: progressLabel.isNotEmpty ? progressLabel : null),
      if (downloading)
        Padding(
          padding: const EdgeInsets.fromLTRB(AppSpace.md, 0, AppSpace.md, AppSpace.sm),
          child: LinearProgressIndicator(value: _downloadProgressValue()),
        ),
      if (downloading && step.fixes.isEmpty)
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: AppSpace.md, vertical: AppSpace.xs),
          child: OutlinedButton(
            onPressed: () => _send({'action': cancelAction}),
            child: Text(tr('Cancel download')),
          ),
        ),
      for (final (index, fix) in step.fixes.indexed)
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: AppSpace.md, vertical: AppSpace.xs),
          child: index == 0 && !fix.requests.any((r) => r['action'] == 'cancel-download')
              ? FilledButton(onPressed: () => _applyFix(fix), child: Text(fix.label))
              : OutlinedButton(onPressed: () => _applyFix(fix), child: Text(fix.label)),
        ),
    ]);
  }

  Widget _listeningGroup() {
    final settings = _settings;
    final devices = <Option>[
      for (final d in (_state['outputs'] is List ? _state['outputs'] as List : const []).whereType<Map>())
        ('${d['name']}', '${d['label']}'),
    ];
    final output = '${settings['output'] ?? ''}';
    final downloading = _state['downloading'] == true;
    return PrefGroup(title: tr('Listening'), children: [
      PrefRow(title: tr('Capture'), enabled: !_locked, suffixes: [
        ChoiceButton(
          options: inputs,
          value: settings['audio_input'] as String?,
          onPick: (value) {
            _configure({'audio_input': value, 'output': ''});
            _send({'action': 'outputs'});
          },
        ),
      ]),
      PrefRow(title: tr('Device'), enabled: !_locked, suffixes: [
        TextButton(onPressed: () => _send({'action': 'outputs'}), child: Text(tr('Refresh'))),
        ChoiceButton(
          options: withCurrent(devices, output, (name) => trf('{0} (not connected)', [name])),
          value: output,
          onPick: (value) => _configure({'output': value}),
        ),
      ]),
      PrefRow(
        title: tr('Speech recognition'),
        subtitle: tr('Whisper model, runs on the CPU'),
        enabled: !_locked || downloading,
        suffixes: [
          OutlinedButton(
            onPressed: _runtimeReady && (downloading || !_locked)
                ? () => _send({'action': downloading ? 'cancel-download' : 'download'})
                : null,
            child: Text(downloading ? tr('Cancel') : tr('Download')),
          ),
          Sensitive(
            enabled: !_locked,
            child: ChoiceButton(
              options: withCurrent(whisperModels, settings['speech_model'] as String?),
              value: settings['speech_model'] as String?,
              maxButtonWidth: 320,
              onPick: (value) => _configure({'speech_model': value}),
            ),
          ),
        ],
      ),
      PrefRow(title: tr('Spoken language'), subtitle: tr('Override when detection guesses wrong'), enabled: !_locked, suffixes: [
        ChoiceButton(
          options: withCurrent(sources, settings['source'] as String?),
          value: settings['source'] as String?,
          onPick: (value) => _configure({'source': value}),
        ),
      ]),
      _switch('noise_filter', tr('Noise suppression'), tr('Speech-band filter and adaptive noise reduction')),
      _spin('chunk_seconds', tr('Audio chunk (seconds)'), 3, 15, 1,
          tr('Shorter chunks show captions sooner; longer ones give Whisper more context')),
    ]);
  }

  Widget _translationGroup() {
    final settings = _settings;
    final model = '${settings['model'] ?? ''}';
    final models = <String>{
      for (final m in (_state['models'] is List ? _state['models'] as List : const [])) '$m',
      if (model.isNotEmpty) model,
    };
    final canFind = _runtimeReady && !_locked;
    return PrefGroup(title: tr('Translation'), children: [
      PrefRow(title: tr('Translate into'), enabled: !_locked, suffixes: [
        ChoiceButton(
          title: tr('Translate into'),
          searchable: true,
          options: [for (final l in languages) (l, tr(l))],
          value: settings['target'] as String?,
          onPick: (value) => _configure({'target': value}),
        ),
      ]),
      PrefRow(title: tr('Translator'), enabled: !_locked, suffixes: [
        ChoiceButton(
          options: providers,
          value: settings['provider'] as String?,
          onPick: (value) => _configure({'provider': value, 'model': '', 'endpoint': endpoints[value]}),
        ),
      ]),
      PrefRow(title: tr('Model'), enabled: !_locked, suffixes: [
        ChoiceButton(
          title: tr('Model'),
          searchable: true,
          options: [for (final m in models) (m, m)],
          value: model,
          onPick: (value) => _configure({'model': value}),
        ),
      ]),
      Sensitive(
        enabled: canFind,
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: AppSpace.md, vertical: AppSpace.sm),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(tr('Find a model'), style: Theme.of(context).textTheme.bodyMedium),
              Text(
                _askAvailable
                    ? tr('Ask AI recommends and installs Whisper and translation models for your language; Choose automatically picks by name.')
                    : tr('Choose automatically picks an installed text model for the target language (by name, not a benchmark)'),
                style: Theme.of(context)
                    .textTheme
                    .bodySmall
                    ?.copyWith(color: Theme.of(context).colorScheme.onSurfaceVariant),
              ),
              const SizedBox(height: AppSpace.sm),
              Wrap(
                spacing: AppSpace.sm,
                runSpacing: AppSpace.xs,
                children: [
                  if (_askAvailable)
                    FilledButton.tonalIcon(
                      key: const ValueKey('video-trans-ask-ai-button'),
                      onPressed: canFind ? () => setState(() => _askOpen = !_askOpen) : null,
                      icon: const Icon(Icons.auto_awesome, size: 18),
                      label: Text(tr('Ask AI')),
                    ),
                  if (settings['provider'] != 'Online')
                    OutlinedButton(
                        onPressed: canFind ? () => _send({'action': 'suggest'}) : null,
                        child: Text(tr('Choose automatically'))),
                  OutlinedButton(
                      onPressed: canFind ? () => _send({'action': 'models'}) : null,
                      child: Text(tr('Load model list'))),
                ],
              ),
            ],
          ),
        ),
      ),
      if (_askAvailable && _askOpen) _askAiPanel(),
    ]);
  }

  Widget _askAiPanel() {
    final theme = Theme.of(context);
    final helper = _activeAiHelper;
    final canApply = _runtimeReady && !_locked;
    final busy = _askBusy || _askCancelling;
    return Padding(
      key: const ValueKey('video-trans-ask-ai-panel'),
      padding: const EdgeInsets.all(AppSpace.md),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Icon(Icons.auto_awesome, size: 18, color: theme.colorScheme.primary),
              const SizedBox(width: AppSpace.sm),
              Expanded(
                child: Text(
                  helper != null ? trf('Ask AI · {0}', [helper.destination]) : tr('Ask AI'),
                  style: theme.textTheme.titleSmall,
                  overflow: TextOverflow.ellipsis,
                ),
              ),
              if (_aiHelpers.length > 1 || helper == null)
                ChoiceButton(
                  options: [for (final h in _aiHelpers) (h.id, h.name)],
                  value: helper?.id,
                  maxButtonWidth: 260,
                  onPick: (id) => setState(() => _selectedAiHelperId = id),
                ),
              const SizedBox(width: AppSpace.xs),
              IconButton(
                tooltip: tr('Close'),
                icon: const Icon(Icons.close, size: 18),
                onPressed: () => _cancelAskAi(closePanel: true),
              ),
            ],
          ),
          const SizedBox(height: AppSpace.xs),
          if (helper != null)
            Text(
              helper.forwardingWarning,
              style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant),
            )
          else
            Text(
              _sharedAiHelperId == null
                  ? tr('Your shared AI helper setting could not be read. Choose a helper above to continue.')
                  : trf('Your configured AI helper ({0}) is not available right now. Choose another helper above to continue.',
                      [_sharedAiHelperId]),
              key: const ValueKey('video-trans-ask-ai-unavailable'),
              style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.error),
            ),
          const SizedBox(height: AppSpace.sm),
          Row(
            children: [
              Expanded(
                child: TextField(
                  key: const ValueKey('video-trans-ask-ai-input'),
                  controller: _askPrompt,
                  enabled: helper != null && !busy,
                  decoration: InputDecoration(
                    hintText: tr('Ask for faster, smaller, or more accurate models…'),
                    isDense: true,
                    border: const OutlineInputBorder(),
                  ),
                  onSubmitted: (_) => _runAskAi(),
                ),
              ),
              const SizedBox(width: AppSpace.sm),
              if (busy)
                OutlinedButton(
                  key: const ValueKey('video-trans-ask-ai-cancel'),
                  onPressed: _askCancelling ? null : () => _cancelAskAi(),
                  child: Text(_askCancelling ? tr('Cancelling…') : tr('Cancel')),
                )
              else
                FilledButton(
                  key: const ValueKey('video-trans-ask-ai-submit'),
                  onPressed: helper != null ? _runAskAi : null,
                  child: Text(tr('Ask')),
                ),
            ],
          ),
          if (busy) ...[
            const SizedBox(height: AppSpace.sm),
            const LinearProgressIndicator(),
          ],
          if (_askError case final error?) ...[
            const SizedBox(height: AppSpace.sm),
            Text(error, style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.error)),
          ],
          if (_askAnswer case final answer?) ...[
            if (answer.text.isNotEmpty) ...[
              const SizedBox(height: AppSpace.sm),
              SelectableText(
                answer.text,
                key: const ValueKey('video-trans-ask-ai-answer'),
                style: theme.textTheme.bodyMedium,
              ),
            ],
            if (answer.actions.isNotEmpty) ...[
              const SizedBox(height: AppSpace.sm),
              Wrap(
                spacing: AppSpace.sm,
                runSpacing: AppSpace.xs,
                children: [
                  for (final action in answer.actions)
                    OutlinedButton.icon(
                      onPressed: canApply && _installingModelId == null ? () => _applyAiAction(action) : null,
                      icon: Icon(
                        action.type == TranslatorAiActionType.downloadWhisper ||
                                action.type == TranslatorAiActionType.installTranslationModel
                            ? Icons.download_outlined
                            : Icons.check_circle_outline,
                        size: 16,
                      ),
                      label: Text(action.label),
                    ),
                ],
              ),
            ],
          ],
          if (_installingModelId != null) ...[
            const SizedBox(height: AppSpace.sm),
            Row(
              children: [
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        _installModelStatus,
                        style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant),
                        overflow: TextOverflow.ellipsis,
                      ),
                      const SizedBox(height: 4),
                      LinearProgressIndicator(value: _installModelProgress),
                    ],
                  ),
                ),
                const SizedBox(width: AppSpace.sm),
                OutlinedButton(
                  key: const ValueKey('video-trans-install-cancel'),
                  onPressed: () => setState(() => _cancelModelInstall = true),
                  child: Text(tr('Cancel')),
                ),
              ],
            ),
          ],
          if (_installModelError case final err?) ...[
            const SizedBox(height: AppSpace.sm),
            Text(err, style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.error)),
          ],
        ],
      ),
    );
  }

  Widget _serverGroup() {
    final keyReady = _state['key_ready'] == true;
    void saveToken() {
      if (_token.text.isEmpty) return;
      _send({'action': 'configure', 'token': _token.text, 'remember_token': _state['remember_token'] == true});
      _token.clear();
    }

    return KeyedSubtree(
      key: _serverKey,
      child: PrefGroup(
        title: tr('Translation server'),
        description: [
          destinationNote(_state['destination'], provider: _settings['provider'] as String?),
          tr('Only recognised text is sent to it, never audio. Online providers may charge your account.'),
        ].where((line) => line.isNotEmpty).join('\n'),
        children: [
          _entry(tr('Server address'), _endpoint, _endpointFocus, () => _configure({'endpoint': _endpoint.text.trim()})),
          _entry(tr('Model ID'), _modelId, _modelFocus, () => _configure({'model': _modelId.text.trim()})),
          EntryPrefRow(
            title: keyReady ? tr('API key or bearer token · set') : tr('API key or bearer token'),
            controller: _token,
            password: true,
            onSubmitted: (_) => saveToken(),
            suffixes: [TextButton(onPressed: saveToken, child: Text(tr('Apply')))],
          ),
          SwitchPrefRow(
            title: tr('Save token on this device'),
            subtitle: tr('An owner-only file, not a keychain'),
            value: _state['remember_token'] == true,
            onChanged: (on) => _send({'action': 'configure', 'remember_token': on}),
          ),
        ],
      ),
    );
  }

  Widget _entry(String title, TextEditingController controller, FocusNode focus, VoidCallback apply) {
    return Sensitive(
      enabled: !_locked,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: AppSpace.md, vertical: AppSpace.xs),
        child: Row(children: [
          Expanded(
            child: TextField(
              controller: controller,
              focusNode: focus,
              autocorrect: false,
              onSubmitted: (_) => apply(),
              decoration: InputDecoration(labelText: title, border: InputBorder.none, isDense: true),
            ),
          ),
          TextButton(onPressed: apply, child: Text(tr('Apply'))),
        ]),
      ),
    );
  }

  Widget _captionsGroup() {
    final settings = _settings;
    final colors = <Option>[
      for (final o in (_state['text_colors'] is List ? _state['text_colors'] as List : const []).whereType<Map>())
        ('${o['value']}', tr('${o['label']}')),
    ];
    return PrefGroup(title: tr('Captions'), children: [
      _switch('auto_scroll', tr('Follow new captions'), tr('Scroll to each new caption')),
      PrefRow(title: tr('Caption text colour'), subtitle: tr('The backdrop adapts for contrast'), suffixes: [
        ChoiceButton(
          options: colors,
          value: settings['text_color'] as String?,
          onPick: (value) => _configure({'text_color': value}),
        ),
      ]),
      _spin('caption_seconds', tr('Show each caption for (seconds)'), 1, 120, 1),
      _spin('font_size', tr('Caption font size'), 12, 64, 1),
      PrefRow(
        title: tr('Caption window'),
        subtitle: tr('Drag it with the mouse; resize it with the handle at its bottom-right corner'),
        suffixes: [
          OutlinedButton(
              onPressed: _runtimeReady ? () => _send({'action': 'clear'}) : null, child: Text(tr('Clear captions'))),
          OutlinedButton(
              onPressed: _state['overlay'] == true ? () => _send({'action': 'close'}) : null, child: Text(tr('Close'))),
        ],
      ),
    ]);
  }

  Widget _appearanceGroup() {
    return PrefGroup(
      title: tr('Caption window appearance'),
      description: tr('Only the caption window is affected. −1 uses the theme default. Lower the transparency so the backdrop behind black or white text shows.'),
      children: [
        _spin('background_transparency', tr('Background transparency (%)'), -1, 100, 5),
        _spin('border_width', tr('Border thickness (px)'), -1, 16, 1),
        _spin('history_lines', tr('Retained caption paragraphs'), 50, 5000, 50),
      ],
    );
  }

  Widget _shortcutsGroup() {
    return PrefGroup(
      title: tr('Keyboard shortcuts'),
      description: shortcutsHint(Platform.environment),
      children: [
        if (_state['shortcuts'] == false && _runtimeReady)
          Padding(
            padding: const EdgeInsets.all(AppSpace.md),
            child: OutlinedButton(
              onPressed: () => _send({'action': 'install-shortcuts'}),
              child: Text(tr('Add the video-trans command')),
            ),
          )
        else
          PrefRow(title: tr('The video-trans command is installed')),
      ],
    );
  }

  Widget _switch(String key, String title, [String subtitle = '']) {
    return SwitchPrefRow(
      title: title,
      subtitle: subtitle,
      value: _settings[key] == true,
      enabled: _enabled(key),
      onChanged: (on) => _configure({key: on}),
    );
  }

  Widget _spin(String key, String title, double lower, double upper, double step, [String subtitle = '']) {
    final value = _pending[key] ?? (_settings[key] is num ? (_settings[key] as num).toDouble() : lower);
    return PrefRow(title: title, subtitle: subtitle, enabled: _enabled(key), suffixes: [
      SpinField(
        value: value.clamp(lower, upper).toDouble(),
        lower: lower,
        upper: upper,
        step: step,
        digits: 0,
        onChanged: (v) => _number(key, v),
      ),
    ]);
  }
}

/// Where this desktop's own shortcut settings are, for the Keyboard shortcuts card. Each key
/// press runs the command once (no hold/release). KDE and the others get the full path: their
/// command shortcuts don't always have ~/.local/bin in PATH.
String shortcutsHint(Map<String, String> env) {
  final command = '${env['HOME'] ?? '~'}/.local/bin/video-trans';
  switch (desktopName(env)) {
    case 'cosmic':
      return tr('In COSMIC Settings → Input Devices → Keyboard → Keyboard shortcuts → Custom shortcuts, add a shortcut with a command such as “video-trans toggle”, “video-trans font bigger” or “video-trans text-color next”. “video-trans help” in a terminal lists every action.');
    case 'kde':
      return trf('In System Settings → Keyboard → Shortcuts, choose Add New → Command or Script and enter a command such as “{0} toggle”, “{0} font bigger” or “{0} text-color next”. Each key press runs it once. “video-trans help” in a terminal lists every action.', [command]);
    case 'hyprland':
      return trf('Add a key binding to your Hyprland configuration that runs a command such as “{0} toggle”, “{0} font bigger” or “{0} text-color next”. Each key press runs it once. “video-trans help” in a terminal lists every action.', [command]);
    default:
      return trf('In your desktop’s keyboard shortcut settings, add a custom shortcut with a command such as “{0} toggle”, “{0} font bigger” or “{0} text-color next”. Each key press runs it once. “video-trans help” in a terminal lists every action.', [command]);
  }
}

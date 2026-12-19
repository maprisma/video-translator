// Maprisma Video Translator for the COSMIC desktop: the window with the controls and all settings, a
// Flutter port of the GNOME extension's settings window. It talks only to the backend's
// bridge.sh; the panel applet starts it ("Open Maprisma Video Translator…").

import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:maprisma_ui/update.dart';
import 'package:maprisma_ui/window_style.dart';
import 'package:maprisma_ui/errors.dart' show installMaprismaErrorHandlers;

import 'app_theme.dart';
import 'ask_ai.dart';
import 'bridge.dart';
import 'desktop_look.dart';
import 'desktop_theme.dart';
import 'i18n.dart';
import 'look.dart';
import 'shot.dart';
import 'skin.dart';
import 'translator_page.dart';
import 'window.dart';

/// The window (GTK runner): Esc closes it, its size is kept next to the interface settings.
final appWindow = AppWindow(
  channel: const MethodChannel('maprisma_video_translator/window'),
  file: () => File('${interfaceSettingsFile.parent.path}/window.json'),
  defaultSize: const Size(680, 860),
  // Maprisma Tiling on KDE sizes the window without GTK knowing; Hyprland: only floating counts.
  notUsers: () async => tiledByMaprismaTiling('com.maprisma.VideoTranslator') || await hyprlandSizeNotUsers(),
);

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  installMaprismaErrorHandlers(appId: 'maprisma-video-translator');
  // The desktop's palette before the first frame: no flash of Material's colours.
  final watcher = DesktopLookWatcher();
  desktopLook.value = await watcher.read();
  // The saved size before the window shows (it shows with the first frame).
  await appWindow.restore();
  runApp(TranslatorApp(
    bridge: Bridge(),
    lookWatcher: watcher,
    startUpdater: true,
    askClient: KitTranslatorAskClient(),
  ));
}

String _readInstalledVersion() {
  const fallback = '1.3.23';
  try {
    final exeDir = File(Platform.resolvedExecutable).parent.path;
    final file = File('$exeDir/data/flutter_assets/version.json');
    if (!file.existsSync()) return fallback;
    final data = jsonDecode(file.readAsStringSync());
    final raw = data is Map ? '${data['version'] ?? ''}'.trim() : '';
    final clean = raw.split('+').first.trim();
    return clean.isNotEmpty ? clean : fallback;
  } catch (_) {
    return fallback;
  }
}

class TranslatorApp extends StatefulWidget {
  const TranslatorApp({
    super.key,
    required this.bridge,
    this.desktopTheme,
    this.lookWatcher,
    this.onClose,
    this.updater,
    this.startUpdater = false,
    this.askClient,
  });

  final Bridge bridge;
  final DesktopTheme? desktopTheme;

  /// Re-reads the desktop's look every 5 s and when the window gets the focus; null (tests):
  /// [desktopLook] stays as it is set.
  final DesktopLookWatcher? lookWatcher;

  /// Esc with nothing open: closes the window like its close button (which releases the
  /// controller; captions on screen go on). Null: [appWindow]'s close.
  final VoidCallback? onClose;

  /// Injectable self-update controller (tests pass a fake [Updater]).
  final Updater? updater;

  /// Starts scheduled update checks on mount (false by default so widget tests
  /// never leak timers or perform network requests).
  final bool startUpdater;

  /// Injectable Ask AI client (null in widget tests that don't exercise Ask AI).
  final TranslatorAskClient? askClient;

  @override
  State<TranslatorApp> createState() => _TranslatorAppState();
}

class _TranslatorAppState extends State<TranslatorApp> with WidgetsBindingObserver {
  late final DesktopTheme _desktop = widget.desktopTheme ?? DesktopTheme();
  late final Updater _updater;
  late final bool _ownsUpdater;
  Timer? _lookTimer;
  /// Maprisma Settings › App windows: see-through windows for all Maprisma apps (window_style.dart).
  WindowStyleWatcher? _windowStyle;
  /// Maprisma Settings › All Maprisma apps: global App Skin for apps set to Follow Maprisma.
  GlobalSkinWatcher? _globalSkin;

  /// Hyprland: the window's place, kept next to its size and put back each time it shows
  /// (window.dart); null in tests.
  WindowPlaceKeeper? _windowPlace;

  @override
  void initState() {
    super.initState();
    _ownsUpdater = widget.updater == null;
    _updater = widget.updater ??
        Updater(
          UpdateApp(
            id: 'video',
            repo: 'maprisma/video-translator',
            assetPrefix: 'Maprisma-Video-Translator',
            version: _readInstalledVersion(),
          ),
          language: interfaceLanguage == 'auto' ? systemLanguage() : interfaceLanguage,
        );
    if (widget.startUpdater) {
      unawaited(_updater.start());
    }
    _desktop.start();
    if (widget.lookWatcher != null) {
      WidgetsBinding.instance.addObserver(this);
      _lookTimer = Timer.periodic(DesktopLookWatcher.filesEvery, (_) => _reloadLook());
      _windowStyle = WindowStyleWatcher();
      _globalSkin = GlobalSkinWatcher();
      _windowPlace = WindowPlaceKeeper(saved: appWindow.readPlace(), save: (x, y) async => appWindow.savePlace(x, y))..start();
    }
  }

  @override
  void dispose() {
    _lookTimer?.cancel();
    _windowStyle?.dispose();
    _globalSkin?.dispose();
    _windowPlace?.dispose();
    if (_ownsUpdater) _updater.dispose();
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    _windowPlace?.lifecycle(placeLifecycle(state));
    if (state == AppLifecycleState.resumed) _reloadLook();
  }

  Future<void> _reloadLook() async {
    final fresh = await widget.lookWatcher!.read();
    // Only a change rebuilds the window.
    if (mounted && fresh != desktopLook.value) desktopLook.value = fresh;
  }

  @override
  Widget build(BuildContext context) {
    final listenables = <Listenable>[?_windowStyle, ?_globalSkin];
    if (listenables.isEmpty) return _app(1);
    return ListenableBuilder(
      listenable: Listenable.merge(listenables),
      builder: (context, _) => _app(_windowStyle?.value ?? 1),
    );
  }

  Widget _app(double alpha) {
    return ValueListenableBuilder<LookSettings>(
      valueListenable: look,
      builder: (context, settings, _) => ValueListenableBuilder<DesktopLook>(
        valueListenable: desktopLook,
        builder: (context, desktop, _) => ValueListenableBuilder<Color?>(
          valueListenable: _desktop.accent,
          builder: (context, accent, _) {
            // The portal's accent only where the desktop's palette has none.
            final colors = {
              if (accent != null) 'accent': colorHex(accent),
              ...desktop.colors,
            };
            final radius = cornerRadius(settings.corners, desktop.rounding);
            final effectiveSkin = resolveAppSkin(settings.skin, globalSkin: _globalSkin?.value);
            return MaterialApp(
              title: tr('Maprisma Video Translator'),
              debugShowCheckedModeBanner: false,
              navigatorKey: shotNavigator,
              scaffoldMessengerKey: shotMessenger,
              themeMode: effectiveSkin == 'native' ? appThemeMode(colors) : ThemeMode.dark,
              theme: withWindowAlpha(applySkinToTheme(appTheme(Brightness.light, colors, radius, fonts: desktop.fonts), effectiveSkin, radius: radius), alpha),
              darkTheme: withWindowAlpha(applySkinToTheme(appTheme(Brightness.dark, colors, radius, fonts: desktop.fonts), effectiveSkin, radius: radius), alpha),
              builder: (context, child) {
                _desktop.syncHeader(Theme.of(context));
                return ShotScope(child: child!);
              },
              home: EscapeCloses(
                onClose: widget.onClose ?? appWindow.close,
                child: TranslatorPage(bridge: widget.bridge, updater: _updater, askClient: widget.askClient),
              ),
            );
          },
        ),
      ),
    );
  }
}

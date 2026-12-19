import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:maprisma_video_translator/app_theme.dart';
import 'package:maprisma_video_translator/bridge.dart';
import 'package:maprisma_video_translator/i18n.dart';
import 'package:maprisma_video_translator/look.dart';
import 'package:maprisma_video_translator/main.dart';
import 'package:maprisma_video_translator/skin.dart';
import 'package:maprisma_video_translator/translator_page.dart';
import 'package:maprisma_ui/window_style.dart';

class _Bridge extends Bridge {
  _Bridge() : super(script: '/nonexistent');
  @override
  Future<Json> request(Json payload) async => {
    'settings': {},
    'steps': [],
    'setup': {},
    'checks': [],
    'status': 'Ready',
  };
}

void main() {
  // The skins themselves (ids, colours, recipes) are tested in maprisma-kit; here only the
  // app's wrapper: the kit's videoTranslator recipe with the app's corner radius.
  test('applySkinToTheme is the kit applySkin with the videoTranslator recipe and the app corners', () {
    final base = appTheme(Brightness.dark, const {}, 10);
    expect(identical(applySkinToTheme(base, 'native'), base), isTrue);
    expect(identical(applySkinToTheme(base, null), base), isTrue);
    const tweaks = SkinTweaks(recipe: SkinRecipe.videoTranslator);
    for (final name in appSkins.skip(1)) {
      expect(applySkinToTheme(base, name) == applySkin(base, name, radius: 10, tweaks: tweaks), isTrue, reason: name);
      expect(applySkinToTheme(base, name, radius: 4) == applySkin(base, name, radius: 4, tweaks: tweaks), isTrue, reason: name);
    }
    // The recipe matters: the kit's default (classic) builds another theme.
    expect(applySkinToTheme(base, 'zen') == applySkin(base, 'zen', radius: 10), isFalse);
    expect((applySkinToTheme(base, 'zen').cardTheme.shape! as RoundedRectangleBorder).borderRadius, BorderRadius.circular(10));
    expect((applySkinToTheme(ThemeData(), 'zen').cardTheme.shape! as RoundedRectangleBorder).borderRadius, BorderRadius.circular(12));
    expect(applySkinToTheme(base, 'disco').extension<AppSkin>()!.skin, 'disco');
  });

  test('a saved skin is read leniently (trimmed, any case); labels go through the app catalog', () {
    expect(LookSettings.fromJson({'skin': ' Disco '}).skin, 'disco');
    expect(LookSettings.fromJson({'skin': 'ZEN'}).skin, 'zen');
    expect(LookSettings.fromJson({'skin': 'neon'}).skin, 'native');
    // The applet reads the file strictly: a lenient value is stored as its id.
    final dir = Directory.systemTemp.createTempSync('skin-id-');
    addTearDown(() {
      look.value = const LookSettings();
      dir.deleteSync(recursive: true);
    });
    final file = File('${dir.path}/interface.json');
    saveLook(skin: ' Disco ', file: file);
    expect(jsonDecode(file.readAsStringSync()), {'skin': 'disco'});
    saveLook(skin: ' NATIVE', file: file);
    expect(jsonDecode(file.readAsStringSync()), {'skin': 'native'});
    saveLook(skin: ' FOLLOW', file: file);
    expect(jsonDecode(file.readAsStringSync()), <String, dynamic>{});
    final language = interfaceLanguage;
    addTearDown(() => interfaceLanguage = language);
    interfaceLanguage = 'de';
    expect(skinLabel('native', tr), 'Nativ');
    expect(skinLabel('zen', tr), 'Zen');
  });

  test('skin theme keeps extensions and composes with window transparency', () {
    final base = appTheme(
      Brightness.light,
      const {},
      6,
      fonts: {'ui': 'Inter', 'mono': 'Hack'},
    );
    expect(identical(applySkinToTheme(base, 'native'), base), isTrue);
    final st = skinStyle('synthwave')!;
    final themed = applySkinToTheme(base, 'synthwave', radius: 6);
    expect(themed.colorScheme.brightness, Brightness.dark);
    expect(themed.colorScheme.primary, st.accent);
    expect(themed.scaffoldBackgroundColor, st.windowBg);
    expect(
      themed.cardTheme.color,
      Color.alphaBlend(st.bgTint.withValues(alpha: .28), st.windowBg),
    );
    expect((themed.cardTheme.shape as RoundedRectangleBorder).side.width, 1.5);
    expect(themed.extension<Corners>()!.radius, 6);
    expect(themed.extension<AppFonts>()!.mono, 'Hack');
    expect(themed.extension<StateColors>(), isNotNull);
    final glass = withWindowAlpha(themed, .6);
    expect(glass.scaffoldBackgroundColor.a, closeTo(.6, .001));
    expect(glass.colorScheme.surfaceContainerLow.a, closeTo(.8, .001));
    expect(glass.dialogTheme.backgroundColor!.a, 1);
    expect(glass.popupMenuTheme.color!.a, 1);
    expect(glass.menuTheme.style!.backgroundColor!.resolve({})!.a, 1);
  });

  test('persistence omits follow and preserves other settings', () {
    final dir = Directory.systemTemp.createTempSync('skin-test-');
    addTearDown(() => dir.deleteSync(recursive: true));
    final file = File('${dir.path}/interface.json')
      ..writeAsStringSync(
        '{"language":"de","corners":"square","skin":"invalid"}',
      );
    expect(readLook(file).skin, 'native');
    saveLook(skin: 'disco', file: file);
    expect(readLook(file).skin, 'disco');
    expect(jsonDecode(file.readAsStringSync()), {
      'language': 'de',
      'corners': 'square',
      'skin': 'disco',
    });
    saveLook(skin: 'follow', file: file);
    expect(jsonDecode(file.readAsStringSync()), {
      'language': 'de',
      'corners': 'square',
    });
    expect(LookSettings.fromJson({}).skin, 'follow');
  });

  testWidgets('settings selection saves and applies skin immediately', (
    tester,
  ) async {
    final dir = Directory.systemTemp.createTempSync('skin-ui-');
    final file = File('${dir.path}/interface.json');
    final previous = lookSettingsFile;
    lookSettingsFile = () => file;
    look.value = const LookSettings();
    addTearDown(() {
      lookSettingsFile = previous;
      look.value = const LookSettings();
      dir.deleteSync(recursive: true);
    });
    tester.view.physicalSize = const Size(1000, 3000);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(TranslatorApp(bridge: _Bridge(), onClose: () {}));
    await tester.pumpAndSettle();
    await tester.ensureVisible(find.text('App skin').first);
    await tester.tap(find.text('Follow Maprisma').first);
    await tester.pumpAndSettle();
    expect(find.text('Disco'), findsWidgets);
    await tester.tap(find.text('Disco').last);
    await tester.pumpAndSettle();
    expect(look.value.skin, 'disco');
    expect(jsonDecode(file.readAsStringSync())['skin'], 'disco');
    expect(Theme.of(tester.element(find.byType(TranslatorPage))).colorScheme.primary, skinStyle('disco')!.accent);
  });
}

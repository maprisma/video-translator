import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:maprisma_video_translator/i18n.dart';

void main() {
  test('settings are written through a fresh exclusive temporary file', () {
    final folder = Directory.systemTemp.createTempSync('vt-atomic-');
    addTearDown(() => folder.deleteSync(recursive: true));
    final target = File('${folder.path}/interface.json');
    // A fixed name another writer (or a link) left there is neither used nor followed.
    final fixed = File('${target.path}.tmp')..writeAsStringSync('other');
    writeFileAtomically(target, '{"language":"de"}');
    writeFileAtomically(target, '{"language":"fr"}');
    expect(target.readAsStringSync(), '{"language":"fr"}');
    expect(fixed.readAsStringSync(), 'other');
    expect(folder.listSync().length, 2, reason: 'no temporary file left behind');
  });
}

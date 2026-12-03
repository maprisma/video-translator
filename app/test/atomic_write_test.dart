import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:maprisma_video_translator/private_files.dart';

void main() {
  test('settings are written through a fresh exclusive 0600 temporary file', () {
    final folder = Directory.systemTemp.createTempSync('vt-atomic-');
    addTearDown(() => folder.deleteSync(recursive: true));
    final target = File('${folder.path}/interface.json');
    // A fixed name another writer (or a link) left there is neither used nor followed.
    final fixed = File('${target.path}.tmp')..writeAsStringSync('other');
    replaceFileAtomically(target, '{"language":"de"}');
    replaceFileAtomically(target, '{"language":"fr"}');
    expect(target.readAsStringSync(), '{"language":"fr"}');
    expect(target.statSync().mode & 0x1ff, 0x180);
    expect(fixed.readAsStringSync(), 'other');
    expect(folder.listSync().length, 2, reason: 'no temporary file left behind');
  });
}

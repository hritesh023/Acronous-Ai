import 'dart:async';
import 'dart:convert';
import 'dart:js_interop';
import 'dart:typed_data';

import 'package:web/web.dart' as web;

import '../models/message.dart';
import '../utils/web_download.dart';

const _perFileLimit = 256 * 1024;
const _skipDirs = {'node_modules', '__pycache__', '.git', 'build', '.dart_tool', 'venv', 'dist'};

final _textExt = RegExp(
  r'\.(?:txt|md|markdown|json|ya?ml|toml|ini|cfg|conf|env|csv|tsv|html?|css|scss|less|js|mjs|cjs|jsx|ts|tsx|py|rb|go|rs|java|kt|kts|swift|c|h|cc|cpp|hpp|cs|php|sql|sh|bash|zsh|ps1|bat|vue|svelte|dart|lua|pl|r|scala|gradle|xml|svg|gitignore|editorconfig|lock)$',
  caseSensitive: false,
);
const _textNames = {
  'dockerfile', 'makefile', 'readme', 'license', 'procfile', 'gemfile',
  'rakefile', 'cmakelists.txt',
};

/// In-memory capture of files selected in the browser: browsers intentionally
/// do not expose real filesystem paths to web apps, so the list is snapshotted
/// at pick time and keyed by a synthetic attachment path.
final Map<String, List<Map<String, dynamic>>> _pickedFiles = {};

Future<MessageAttachment?> platformPickFolder() async {
  final input = web.HTMLInputElement()
    ..type = 'file'
    ..multiple = true;
  input.setAttribute('webkitdirectory', '');
  input.setAttribute('directory', '');
  input.style.display = 'none';

  final done = Completer<void>();
  void onChange(web.Event _) {
    if (!done.isCompleted) done.complete();
  }
  void onCancel(web.Event _) {
    if (!done.isCompleted) done.completeError('cancelled');
  }
  void onFocus(web.Event _) {
    Future.delayed(const Duration(seconds: 1), () {
      if (!done.isCompleted) done.completeError('cancelled');
    });
  }

  input.addEventListener('change', onChange.toJS);
  input.addEventListener('cancel', onCancel.toJS);
  web.window.addEventListener('focus', onFocus.toJS);
  web.document.body?.appendChild(input);
  input.click();
  input.remove();

  try {
    await done.future.timeout(const Duration(minutes: 10));
  } catch (_) {
    return null;
  } finally {
    input.removeEventListener('change', onChange.toJS);
    input.removeEventListener('cancel', onCancel.toJS);
    web.window.removeEventListener('focus', onFocus.toJS);
  }

  final fileList = input.files;
  if (fileList == null || fileList.length == 0) return null;

  final key = 'web_folder_${DateTime.now().microsecondsSinceEpoch}';
  final collected = <Map<String, dynamic>>[];
  var total = 0;
  String? folderName;
  for (var i = 0; i < fileList.length && collected.length < 100; i++) {
    final file = fileList.item(i);
    if (file == null) continue;
    var rel = file.webkitRelativePath.replaceAll(r'\', '/');
    if (rel.isEmpty) rel = file.name;
    final segments = rel.split('/').where((s) => s.isNotEmpty).toList();
    if (segments.isEmpty) continue;
    folderName ??= segments.first;
    if (segments.any((s) => s.startsWith('.') || _skipDirs.contains(s.toLowerCase()))) {
      continue;
    }
    final lower = rel.toLowerCase();
    final base = segments.last.toLowerCase();
    final textOk = _textExt.hasMatch(lower) ||
        _textNames.contains(base) ||
        !base.contains('.');
    if (!textOk || file.size > _perFileLimit || total + file.size > 1500000) {
      continue;
    }
    try {
      final text = (await file.text().toDart).toDart;
      if (_looksBinary(text)) continue;
      total += text.length;
      collected.add({
        'path': segments.join('/'),
        'name': segments.last,
        'size': text.length,
        'content': text,
      });
    } catch (_) {}
  }
  if (collected.isEmpty) return null;
  _pickedFiles[key] = collected;
  return MessageAttachment(
    type: AttachmentType.folder,
    name: folderName ?? 'folder',
    path: key,
  );
}

Future<List<Map<String, dynamic>>> platformCollectFiles(
  MessageAttachment att, {
  int maxFiles = 100,
  int maxTotalBytes = 1500000,
}) async {
  final stored = _pickedFiles[att.path];
  if (stored == null) return [];
  final out = <Map<String, dynamic>>[];
  var total = 0;
  for (final f in stored) {
    if (out.length >= maxFiles || total >= maxTotalBytes) break;
    final content = (f['content'] as String?) ?? '';
    if (total + content.length > maxTotalBytes) break;
    total += content.length;
    out.add(f);
  }
  return out;
}

int _crc32(List<int> data) {
  var crc = 0xFFFFFFFF;
  for (final b in data) {
    crc ^= b;
    for (var k = 0; k < 8; k++) {
      crc = (crc >>> 1) ^ (0xEDB88320 & -(crc & 1));
    }
  }
  return (crc ^ 0xFFFFFFFF) & 0xFFFFFFFF;
}

void _u16(List<int> out, int offset, int v) {
  out[offset] = v & 0xFF;
  out[offset + 1] = (v >> 8) & 0xFF;
}

void _u32(List<int> out, int offset, int v) {
  out[offset] = v & 0xFF;
  out[offset + 1] = (v >> 8) & 0xFF;
  out[offset + 2] = (v >> 16) & 0xFF;
  out[offset + 3] = (v >> 24) & 0xFF;
}

/// Minimal uncompressed ZIP writer so web users get the whole created folder
/// in one download (browsers cannot write arbitrary local directories).
List<int> _buildZip(List<Map<String, dynamic>> entries) {
  final local = <int>[];
  final central = <int>[];
  var offset = 0;
  for (final e in entries) {
    final name = utf8.encode(e['path'] as String);
    final data = utf8.encode(e['content'] as String);
    final crc = _crc32(data);
    final header = List<int>.filled(30, 0);
    _u32(header, 0, 0x04034b50);
    _u16(header, 4, 20);
    _u16(header, 6, 0);
    _u16(header, 8, 0); // stored
    _u32(header, 14, crc);
    _u32(header, 18, data.length);
    _u32(header, 22, data.length);
    _u16(header, 26, name.length);
    local.addAll(header);
    local.addAll(name);
    local.addAll(data);

    final cd = List<int>.filled(46, 0);
    _u32(cd, 0, 0x02014b50);
    _u16(cd, 4, 20);
    _u16(cd, 6, 20);
    _u16(cd, 10, 0);
    _u32(cd, 16, crc);
    _u32(cd, 20, data.length);
    _u32(cd, 24, data.length);
    _u16(cd, 28, name.length);
    _u32(cd, 42, offset);
    central.addAll(cd);
    central.addAll(name);
    offset += header.length + name.length + data.length;
  }
  final eocd = List<int>.filled(22, 0);
  _u32(eocd, 0, 0x06054b50);
  _u16(eocd, 8, entries.length);
  _u16(eocd, 10, entries.length);
  _u32(eocd, 12, central.length);
  _u32(eocd, 16, offset);
  return [...local, ...central, ...eocd];
}

/// Web browsers cannot write directly to local folders: downloads a ZIP of the
/// generated project so the user can extract it on their own device.
Future<String> platformCreateLocalFolder(String prompt, Map<String, dynamic> plan) async {
  try {
    final name = (plan['folder_name'] ?? 'new_project').toString();
    final rawFiles = (plan['files'] as List?) ?? const <dynamic>[];
    final entries = <Map<String, dynamic>>[];
    for (final f in rawFiles) {
      if (f is! Map) continue;
      final rel = (f['path'] ?? '').toString().replaceAll(r'\', '/');
      if (rel.isEmpty || rel.startsWith('/') || rel.split('/').any((s) => s == '..')) continue;
      entries.add({'path': '$name/$rel', 'content': (f['content'] ?? '').toString()});
    }
    if (entries.isEmpty) return 'Could not prepare the local folder.';
    downloadOnWeb(Uint8List.fromList(_buildZip(entries)), '$name.zip');
    return 'Downloaded $name.zip with ${entries.length} files — extract it on your device.';
  } catch (e) {
    return 'Could not create the folder on this device: $e';
  }
}

bool _looksBinary(String text) {
  final n = text.length < 8000 ? text.length : 8000;
  var bad = 0;
  for (var i = 0; i < n; i++) {
    final c = text.codeUnitAt(i);
    if (c == 0) return true;
    if (c < 9 || (c > 13 && c < 32)) bad++;
  }
  return n > 0 && bad / n > 0.05;
}

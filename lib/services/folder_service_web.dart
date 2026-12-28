import 'dart:async';
import 'dart:js_interop';

import 'package:web/web.dart' as web;

import '../models/message.dart';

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
  if (att.path.startsWith('vps://')) return [];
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

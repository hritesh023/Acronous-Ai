import 'dart:convert';
import 'dart:io';

import 'package:file_picker/file_picker.dart';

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

Future<MessageAttachment?> platformPickFolder() async {
  try {
    final path = await FilePicker.platform.getDirectoryPath(
      dialogTitle: 'Choose a folder to analyze',
    );
    if (path == null || path.trim().isEmpty) return null;
    final segments = path.split(RegExp(r'[\\/]')).where((s) => s.isNotEmpty).toList();
    final name = segments.isEmpty ? 'folder' : segments.last;
    return MessageAttachment(
      type: AttachmentType.folder,
      name: name,
      path: path,
    );
  } catch (_) {
    return null;
  }
}

Future<List<Map<String, dynamic>>> platformCollectFiles(
  MessageAttachment att, {
  int maxFiles = 100,
  int maxTotalBytes = 1500000,
}) async {
  if (att.type == AttachmentType.folder && att.path.startsWith('vps://')) {
    return [];
  }
  final root = Directory(att.path);
  if (!await root.exists()) return [];
  final rootPath = root.absolute.path.replaceAll(r'\', '/');
  final out = <Map<String, dynamic>>[];
  var total = 0;
  try {
    await for (final entity in root.list(recursive: true, followLinks: false)) {
      if (out.length >= maxFiles || total >= maxTotalBytes) break;
      if (entity is! File) continue;
      final abs = entity.absolute.path.replaceAll(r'\', '/');
      if (!abs.startsWith(rootPath)) continue;
      var rel = abs.substring(rootPath.length).replaceFirst(RegExp(r'^/+'), '');
      if (rel.isEmpty) continue;
      final segments = rel.split('/');
      if (segments.any((s) => s.startsWith('.') || _skipDirs.contains(s.toLowerCase()))) {
        continue;
      }
      final lower = rel.toLowerCase();
      final base = segments.last.toLowerCase();
      final textOk = _textExt.hasMatch(lower) ||
          _textNames.contains(base) ||
          !base.contains('.');
      if (!textOk) continue;
      final stat = await entity.stat();
      if (stat.size > _perFileLimit || total + stat.size > maxTotalBytes) continue;
      final bytes = await entity.readAsBytes();
      final text = utf8.decode(bytes, allowMalformed: true);
      if (_looksBinary(text)) continue;
      total += bytes.length;
      out.add({
        'path': rel,
        'name': segments.last,
        'size': bytes.length,
        'content': text,
      });
    }
  } catch (_) {}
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

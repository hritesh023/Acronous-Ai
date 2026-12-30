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

String _safeName(String raw) {
  final s = raw.replaceAll(RegExp(r'[^A-Za-z0-9._-]+'), '-').replaceAll(RegExp(r'^-+|-+$'), '');
  return s.isEmpty ? 'new_project' : s.substring(0, s.length > 60 ? 60 : s.length);
}

String _safeRel(String raw) {
  final p = raw.replaceAll(r'\', '/').trim();
  if (p.isEmpty || p.startsWith('/') || RegExp(r'^[A-Za-z]:').hasMatch(p)) return '';
  final parts = p.split('/').where((s) => s.isNotEmpty && s != '.').toList();
  if (parts.isEmpty || parts.any((s) => s == '..' || s.startsWith('.'))) return '';
  return parts.map(_safeName).join('/');
}

/// Creates a real folder with generated files on the user's own device.
Future<String> platformCreateLocalFolder(String prompt, Map<String, dynamic> plan) async {
  try {
    final parent = await FilePicker.platform.getDirectoryPath(
      dialogTitle: 'Choose where to create the folder',
    );
    if (parent == null || parent.trim().isEmpty) return 'Folder creation cancelled.';
    final baseName = _safeName((plan['folder_name'] ?? 'new_project').toString());
    var target = Directory('${parent}${Platform.pathSeparator}$baseName');
    var suffix = 1;
    while (await target.exists()) {
      target = Directory('${parent}${Platform.pathSeparator}${baseName}_$suffix');
      suffix++;
    }
    final files = (plan['files'] as List?) ?? const <dynamic>[];
    var written = 0;
    for (final f in files) {
      if (f is! Map) continue;
      final rel = _safeRel((f['path'] ?? '').toString());
      if (rel.isEmpty) continue;
      final out = File('${target.path}${Platform.pathSeparator}${rel.replaceAll('/', Platform.pathSeparator)}');
      if (!out.absolute.path.startsWith(target.absolute.path + Platform.pathSeparator)) continue;
      await out.parent.create(recursive: true);
      await out.writeAsString((f['content'] ?? '').toString());
      written++;
    }
    final shortName = target.path.split(RegExp(r'[\\/]')).last;
    return 'Created local folder "$shortName" with $written file${written == 1 ? '' : 's'} at ${target.path}';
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

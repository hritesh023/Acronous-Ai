import 'folder_service_io.dart'
    if (dart.library.html) 'folder_service_web.dart' as platform;

import '../models/message.dart';

/// On-device folder reading and creation for every Acronous AI plan (including Free).
/// Nothing is created or stored on the Contabo VPS.
class FolderService {
  /// Select a local folder (read-only) and upload its text files inline for analysis.
  static Future<MessageAttachment?> pickFolder() => platform.platformPickFolder();

  /// Collect bounded text/code files from a locally selected folder.
  static Future<List<Map<String, dynamic>>> collectFiles(
    MessageAttachment folderAtt, {
    int maxFiles = 100,
    int maxTotalBytes = 1500000,
  }) =>
      platform.platformCollectFiles(
        folderAtt,
        maxFiles: maxFiles,
        maxTotalBytes: maxTotalBytes,
      );

  /// Create a real folder with starter files on the user's own device.
  /// Returns a short human-readable status message.
  static Future<String> createLocalFolder(String prompt) =>
      platform.platformCreateLocalFolder(prompt, localFolderPlan(prompt));

  /// Deterministic, offline project plan derived from the user's request.
  /// Fast and reliable on CPU / free tier; files are written locally, never to the VPS.
  static Map<String, dynamic> localFolderPlan(String prompt) {
    final p = prompt.trim();
    final lower = p.toLowerCase();
    var name = p
        .replaceAll(RegExp(r'(?i)\b(?:create|make|build|generate|new|folder|project|app|for|with|a|an|the|on|in|my|please)\b'), ' ')
        .replaceAll(RegExp(r'[^A-Za-z0-9]+'), ' ')
        .trim()
        .split(RegExp(r'\s+'))
        .where((w) => w.isNotEmpty)
        .take(3)
        .join('_')
        .toLowerCase();
    if (name.isEmpty) name = 'new_project';
    if (name.length > 40) name = name.substring(0, 40);

    final files = <String, String>{
      'README.md': '# $name\n\nCreated from your request: ${p.isEmpty ? 'New local project' : p}\n\nAll files live on your device. Nothing is uploaded or stored on a server.\n',
    };

    if (RegExp(r'\b(flutter|dart)\b').hasMatch(lower)) {
      files['pubspec.yaml'] = 'name: $name\ndescription: Created locally from your request\nenvironment:\n  sdk: ">=3.10.0 <4.0.0"\ndependencies:\n  flutter:\n    sdk: flutter\n';
      files['lib/main.dart'] = "import 'package:flutter/material.dart';\n\nvoid main() => runApp(const App());\n\nclass App extends StatelessWidget {\n  const App({super.key});\n  @override\n  Widget build(BuildContext context) => MaterialApp(\n    home: Scaffold(\n      appBar: AppBar(title: const Text('$name')),\n      body: const Center(child: Text('Ready to build')),\n    ),\n  );\n}\n";
      files['test/widget_test.dart'] = "import 'package:flutter_test/flutter_test.dart';\n\nvoid main() {\n  test('placeholder', () => expect(1 + 1, 2));\n}\n";
    } else if (RegExp(r'\b(react|next|web|html|website|frontend|ui)\b').hasMatch(lower)) {
      files['index.html'] = '<!doctype html>\n<html lang="en">\n<head><meta charset="utf-8"><title>$name</title></head>\n<body><main id="app"><h1>$name</h1></main></body>\n</html>\n';
      files['styles.css'] = 'body { font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 48rem; }\n';
      files['app.js'] = "document.querySelector('#app p')?.textContent = 'Ready to build';\n";
      files['README.md'] = '${files['README.md']}\nOpen `index.html` in a browser to preview.\n';
    } else if (RegExp(r'\b(python|py|flask|fastapi|ml|data)\b').hasMatch(lower)) {
      files['main.py'] = 'def main():\n    print("$name is ready")\n\n\nif __name__ == "__main__":\n    main()\n';
      files['requirements.txt'] = '# Add Python dependencies here\n';
    } else if (RegExp(r'\b(node|express|api|backend|server|javascript|js)\b').hasMatch(lower)) {
      files['package.json'] = '{\n  "name": "$name",\n  "version": "1.0.0",\n  "private": true,\n  "scripts": { "start": "node index.js" }\n}\n';
      files['index.js'] = "console.log('$name is ready');\n";
    } else {
      files['main.txt'] = 'Project: $name\nRequest: ${p.isEmpty ? 'New local project' : p}\n';
      files['notes.md'] = '## Next steps\n- Add your implementation files here.\n';
    }

    return {
      'folder_name': name,
      'files': files.entries
          .map((e) => {'path': e.key, 'content': e.value})
          .toList(growable: false),
    };
  }
}

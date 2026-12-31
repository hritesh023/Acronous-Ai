/// Utilities for keeping markdown code fences reserved for actual code.
///
/// Small language models occasionally wrap ordinary answers (facts, lists,
/// explanations, steps) inside ``` fences. The app then renders a "copy code"
/// block for a non-coding reply. [unwrapProseCodeBlocks] detects those fences
/// and returns their contents as normal prose while leaving real code blocks
/// byte-for-byte untouched.
library;

// Matches closed fences and also an unclosed opening fence at end of text.
final _fencePattern = RegExp(r'```([^\n`]*)\n([\s\S]*?)(?:```|$)');

/// Regex for a single line that is clearly source code / markup / SQL.
final _strongCodePatterns = <RegExp>[
  // Structural operators and markup tags
  RegExp(r'=>|->|::|===|!==|==|!=|&&|\|\||\+=|-=|\*=|/=|\+\+|--'),
  RegExp(r'</?[A-Za-z][\w-]*(?:\s[^>]*)?/?>'),
  // Braces / statement terminators / JSON keys
  RegExp(r'[{}]'),
  RegExp(r';\s*$'),
  RegExp(r'^\s*"[^"]+"\s*:'),
  // Assignment / declaration
  RegExp(
    r'''^\s*(?:(?:const|let|var|final|val|my|local|auto|int|float|double|String|char|bool|boolean|long|short|byte)\s+)?[A-Za-z_$][\w$.[\]<>]*\s*(?:=|\+=|-=|\*=|\/=|:=)\s*\S''',
  ),
  // Function / method definitions
  RegExp(r'^\s*(?:async\s+)?def\s+[A-Za-z_]\w*\s*\('),
  RegExp(r'^\s*(?:public|private|protected|static|final|abstract|\s)*(?:class|interface|enum|record)\s+[A-Za-z_]\w*'),
  RegExp(r'^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*[A-Za-z_$]*\s*\('),
  RegExp(r'^\s*(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*='),
  // Imports / package declarations
  RegExp(r'''^\s*import\s+[A-Za-z_{*'"]'''),
  RegExp(r'^\s*from\s+[\w.]+\s+import\b'),
  RegExp(r'^\s*export\s+(?:default|const|let|var|function|class|async|\{)'),
  RegExp(r'^\s*package\s+[a-z][\w.]*\s*;?\s*$'),
  RegExp(r'^\s*using\s+[A-Z][\w.:]*\s*;?\s*$'),
  RegExp(r'^\s*namespace\s+[\w.]'),
  RegExp(r'^\s*#(?:include|define|pragma|ifdef|ifndef|endif)\b'),
  // Standalone function/method calls: print("x"), console.log(x), obj.run();
  RegExp(
    r'^\s*(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*\s*\(.*\)\s*;?\s*$',
  ),
  // Indented return statement (Python/JS/etc. inside a function body)
  RegExp(r'^\s{2,}return\b'),
  RegExp(r'^\s*(?:print|println|printf|scanf|echo|puts)\b'),
  RegExp(r'^\s*(?:console|System)\.\w+'),
  // C-style control / declaration headers
  RegExp(r'^\s*(?:if|for|while|switch|catch|else\s+if)\s*\(.*\)\s*\{?\s*$'),
  RegExp(r'^\s*(?:else|try|finally|do)\s*\{?\s*$'),
  // Python control headers / else
  RegExp(r'^\s*(?:if|elif|for|while|with|else|try|except|finally)\b.*:\s*$'),
  RegExp(r'^\s*(?:public|private|protected|static|final|abstract|void)\b.*(?:\{|\()'),
  RegExp(r'^\s*(?:int|float|double|char|long|short|byte|bool|boolean|String)\s+\w+\s*[=(;]'),
  RegExp(r'^\s*return\b.*[;)\]}]\s*$'),
  RegExp(
    r'^\s*return\s+(?:[\w$.[\]()]+\s*[+\-*/%<>=!&|]+\s*[\w$.[\]()]+|[\w$.[\]()]+)\s*;?\s*$',
  ),
  // SQL
  RegExp(
    r'\b(?:SELECT\s+.+\s+FROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|CREATE\s+(?:TABLE|DATABASE|INDEX|VIEW)|ALTER\s+TABLE|DROP\s+(?:TABLE|DATABASE|INDEX))\b',
    caseSensitive: false,
  ),
  // Comments / shebang
  RegExp(r'^\s*(?://|/\*|\*/|<!--|#!)'),
  // CSS rule
  RegExp(r'^\s*[.#]?[A-Za-z][\w-]*\s*\{'),
  RegExp(r'^\s*[a-z-]+\s*:\s*[^;]+;\s*$'),
  // Shell commands
  RegExp(
    r'^\s*(?:npm|npx|pnpm|yarn|pip3?|python3?|node|git|cd|ls|mkdir|rm|cp|mv|curl|wget|docker|sudo|apt(?:-get)?|brew|flutter|dart|javac?|gcc|g\+\+|cargo|rustc|echo|export|source|chmod|chown|ssh|scp|kubectl|terraform|aws|gcloud|go\s+(?:build|run|test|mod|get|install|version))\b\s+\S',
  ),
];

/// Lines that are clearly natural language rather than code.
final _proseSentencePattern = RegExp(r'[.!?:]\s*$');
final _bulletPattern = RegExp(r'^(?:[-*•]\s+|\d+[.)]\s+)');
final _wordPattern = RegExp(r"[A-Za-z][A-Za-z'’\-]*");

bool _looksLikeCodeLine(String raw) {
  // Indented return statements are code even though trim() removes the indent.
  if (RegExp(r'^\s{2,}return\b').hasMatch(raw)) return true;
  final t = raw.trim();
  if (t.isEmpty) return false;
  // A markdown list/bullet item is prose unless it carries code syntax.
  if (_bulletPattern.hasMatch(t) &&
      !RegExp(r'[{};]|=>|==|!=|\w+\([^)]*\)\s*;?\s*$').hasMatch(t)) {
    return false;
  }
  for (final p in _strongCodePatterns) {
    if (p.hasMatch(t)) return true;
  }
  return false;
}

bool _looksLikeProseLine(String raw) {
  final t = raw.trim();
  if (t.isEmpty) return false;
  if (_looksLikeCodeLine(t)) return false;
  if (_bulletPattern.hasMatch(t)) return true;
  if (RegExp(r'^#{1,6}\s+\S').hasMatch(t)) return true;
  final words = _wordPattern.allMatches(t).length;
  if (words < 3) return false;
  // Natural sentences / headings rarely contain code punctuation.
  if (RegExp(r'[{};=<>]|\(\)|\[\]').hasMatch(t)) return false;
  if (_proseSentencePattern.hasMatch(t)) return true;
  return words >= 3 && !RegExp(r'[_$]|\w+\(|\w+\.\w+\(').hasMatch(t);
}

/// True when the fenced block is ordinary prose / a list, not code.
bool isProseCodeFence(String lang, String body) {
  final lines =
      body.split('\n').where((l) => l.trim().isNotEmpty).toList(growable: false);
  if (lines.isEmpty) return false;

  var codeLines = 0;
  var proseLines = 0;
  for (final line in lines) {
    if (_looksLikeCodeLine(line)) {
      codeLines++;
    } else if (_looksLikeProseLine(line)) {
      proseLines++;
    }
  }

  // Zero code syntax anywhere in the block → it can only be prose.
  if (codeLines == 0) return true;
  final total = lines.length;
  // Majority prose → unwrap even when a stray code-like line exists.
  if (proseLines > codeLines) return true;
  // Mostly unstructured text with a little syntax is still an answer, not code.
  if (proseLines > 0 && codeLines / total < 0.4) return true;
  return false;
}

/// Unwraps fenced blocks that contain prose instead of code. Real code blocks
/// are returned unchanged.
String unwrapProseCodeBlocks(String text) {
  if (!text.contains('```')) return text;
  return text.replaceAllMapped(_fencePattern, (m) {
    final lang = (m.group(1) ?? '').trim();
    final body = m.group(2) ?? '';
    if (body.trim().isEmpty) return m.group(0)!;
    if (isProseCodeFence(lang, body)) {
      return '\n${body.trim()}\n';
    }
    return m.group(0)!;
  });
}

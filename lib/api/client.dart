import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'package:http/http.dart' as http;

class ChatStreamEvent {
  final String content;
  final bool done;
  final String sessionId;
  final String type;
  final String fileData;
  final String fileName;
  final String fileType;
  final String imageData;
  final String filePoster;

  const ChatStreamEvent({
    this.content = '',
    this.done = false,
    this.sessionId = '',
    this.type = 'chat',
    this.fileData = '',
    this.fileName = '',
    this.fileType = '',
    this.imageData = '',
    this.filePoster = '',
  });
}

class ApiException implements Exception {
  final int statusCode;
  final String message;
  final Map<String, dynamic>? body;

  ApiException(this.statusCode, this.message, [this.body]);

  @override
  String toString() => 'ApiException($statusCode): $message';
}

class ChatRequest {
  final String query;
  final String? sessionId;
  final Map<String, dynamic>? context;
  final List<Map<String, String>>? messages;
  final bool? webSearchEnabled;
  final String? model;

  ChatRequest({
    required this.query,
    this.sessionId,
    this.context,
    this.messages,
    this.webSearchEnabled,
    this.model,
  });

  Map<String, dynamic> toJson() => {
    // Send both keys: /v1/chat expects `message`, legacy /api/chat reads `query`.
    'query': query,
    'message': query,
    if (sessionId != null) 'session_id': sessionId,
    if (context != null) 'context': context,
    if (messages != null) 'messages': messages,
    if (webSearchEnabled != null) 'web_search_enabled': webSearchEnabled,
    if (model != null) 'model': model,
  };
}

class Source {
  final String title;
  final String? url;

  Source({required this.title, this.url});
}

class ChatResponse {
  final String content;
  final String type;
  final List<Source> sources;
  final Map<String, dynamic>? analysis;
  final String sessionId;
  final String? imageUrl;
  final String? imageBase64;
  final String? videoUrl;
  final String? audioUrl;
  final String? fileData;
  final String? fileName;
  final String? fileType;
  final String? filePoster;
  final int complexity;
  final String complexityLabel;

  ChatResponse({
    required this.content,
    this.type = 'chat',
    this.sources = const [],
    this.analysis,
    required this.sessionId,
    this.imageUrl,
    this.imageBase64,
    this.videoUrl,
    this.audioUrl,
    this.fileData,
    this.fileName,
    this.fileType,
    this.filePoster,
    this.complexity = 0,
    this.complexityLabel = 'simple',
  });

  factory ChatResponse.fromJson(Map<String, dynamic> json) => ChatResponse(
    // Worker returns `response`; legacy paths return `content`. Accept both.
    content: (json['response'] as String?) ?? (json['content'] as String?) ?? '',
    type: json['type'] as String? ?? 'chat',
    sources: json['sources'] != null
        ? (json['sources'] as List)
              .map(
                (s) => Source(
                  title: s['title'] as String? ?? '',
                  url: s['url'] as String?,
                ),
              )
              .toList()
        : [],
    analysis: json['analysis'] as Map<String, dynamic>?,
    sessionId: json['session_id'] as String? ?? '',
    imageUrl: json['image_url'] as String?,
    imageBase64:
        (json['image_base64'] as String?) ?? (json['image_data'] as String?),
    videoUrl: json['video_url'] as String?,
    audioUrl: json['audio_url'] as String?,
    fileData: json['file_data'] as String?,
    fileName: json['file_name'] as String?,
    fileType: json['file_type'] as String?,
    filePoster: json['file_poster'] as String?,
    complexity: json['complexity'] as int? ?? 0,
    complexityLabel: json['complexity_label'] as String? ?? 'simple',
  );
}

class ApiClient {
  String _baseUrl;
  String? _authToken;
  http.Client _client = http.Client();
  // Effectively unbounded timeouts — long image/video/code generations must
  // never be cut off mid-flight. Tokens stream in continuously for chat, so
  // this only guards against a truly dead server.
  static const _defaultTimeout = Duration(minutes: 30);
  static const _chatStreamPath = '/v1/chat/stream';

  ApiClient({String baseUrl = '', this.httpClient}) : _baseUrl = baseUrl {
    if (httpClient != null) _client = httpClient!;
  }

  http.Client? httpClient;

  String get baseUrl => _baseUrl;
  void updateBaseUrl(String url) => _baseUrl = url;

  static String get _currentOrigin {
    final uri = Uri.base;
    if (uri.scheme != 'http' && uri.scheme != 'https') return '';
    if (uri.host.isEmpty) return '';
    final port = uri.port;
    if (port <= 0 || port == 80 || port == 443) {
      return '${uri.scheme}://${uri.host}';
    }
    return '${uri.scheme}://${uri.host}:$port';
  }

  static String _normalizeBaseUrl(String url) {
    final trimmed = url.trim();
    if (trimmed.isEmpty) return '';
    return trimmed.endsWith('/')
        ? trimmed.substring(0, trimmed.length - 1)
        : trimmed;
  }

  static Future<bool> _checkHealth(
    String url, {
    Duration timeout = const Duration(seconds: 5),
  }) async {
    final client = http.Client();
    try {
      final response = await client
          .get(Uri.parse('$url/health'))
          .timeout(timeout);
      try {
        final body = jsonDecode(response.body);
        // Server returns 200 ok when Ollama is up, 503 degraded when it is
        // warming. Both mean the Worker is reachable — degraded just needs a
        // /v1/wakeup first (done by detectBaseUrl/_discoverServer).
        if (body is Map) {
          final status = body['status']?.toString();
          if (status == 'ok' || status == 'degraded') return true;
        }
      } catch (_) {}
      // Fallback: any 2xx with a body counts as reachable.
      return response.statusCode >= 200 && response.statusCode < 300;
    } catch (_) {
      return false;
    } finally {
      client.close();
    }
  }

  static Future<String> detectBaseUrl({
    String? configuredUrl,
    String? savedUrl,
  }) async {
    final currentOrigin = _normalizeBaseUrl(_currentOrigin);
    final candidates = <String>[
      if (currentOrigin.isNotEmpty) currentOrigin,
      ?configuredUrl,
      ?savedUrl,
      if (currentOrigin.isEmpty || currentOrigin.startsWith('http://')) ...[
        'http://127.0.0.1:8000',
        'http://localhost:8000',
      ],
    ];
    final checked = <String>{};

    for (final candidate in candidates) {
      final url = _normalizeBaseUrl(candidate);
      if (url.isEmpty || !checked.add(url)) continue;

      final isRemote = url.startsWith('https://');
      await _wake(url);
      final timeout = isRemote
          ? const Duration(seconds: 45)
          : const Duration(seconds: 12);
      final healthy = await _checkHealth(url, timeout: timeout);
      if (healthy) {
        return url;
      }
    }

    return '';
  }

  static Future<void> _wake(String url) async {
    final client = http.Client();
    try {
      await client
          .get(Uri.parse('$url/v1/wakeup'))
          .timeout(const Duration(seconds: 5));
    } catch (_) {
    } finally {
      client.close();
    }
  }

  void setAuthToken(String? token) => _authToken = token;

  void cancelCurrentRequest() {
    try {
      _client.close();
    } catch (_) {}
    _client = http.Client();
  }

  Map<String, String> get _headers => {
    'Content-Type': 'application/json',
    if (_authToken != null) 'Authorization': 'Bearer $_authToken',
  };

  Map<String, dynamic> _checkResponse(http.Response response) {
    final body = response.body;
    Map<String, dynamic> json;
    try {
      json = jsonDecode(body) as Map<String, dynamic>;
    } catch (e) {
      final status = response.statusCode;
      // HTML fallback (SPA index.html) for a billing/API miss used to open
      // Razorpay with empty order_id. Surface a clear checkout error instead.
      final isHtml = body.trimLeft().startsWith('<') ||
          (response.headers['content-type'] ?? '').contains('text/html');
      throw ApiException(
        status == 200 ? 502 : status,
        isHtml
            ? 'Payment service returned a page instead of an order. Please retry — if it persists use acronous.com/pricing.html.'
            : _friendlyStatusMessage(status),
        <String, dynamic>{'response': body},
      );
    }
    if (response.statusCode < 200 || response.statusCode >= 300) {
      final errMsg =
          json['error'] as String? ??
          json['detail'] as String? ??
          json['message'] as String? ??
          json['response'] as String? ??
          '';
      throw ApiException(
        response.statusCode,
        errMsg.isNotEmpty ? errMsg : _friendlyStatusMessage(response.statusCode),
        json,
      );
    }
    return json;
  }

  static String _friendlyStatusMessage(int status) {
    switch (status) {
      case 400:
        return 'Invalid request. Please try again.';
      case 401:
        return 'Your session expired. Please sign in again.';
      case 402:
        return 'Quota exceeded. Please upgrade your plan.';
      case 403:
        return 'You do not have permission to do this.';
      case 404:
        return 'Service not found. Please try again later.';
      case 429:
        return 'Too many requests. Please wait a moment.';
      case 500:
        return 'Service error. Please try again later.';
      case 502:
        return 'Bad gateway. Please try again in a moment.';
      case 503:
        return 'Service temporarily unavailable. Please try again later.';
      default:
        return 'Request failed. Please try again.';
    }
  }

  Future<Map<String, dynamic>> _get(String path, {Duration? timeout}) async {
    var future = _client.get(Uri.parse('$_baseUrl$path'), headers: _headers);
    if (timeout != null) future = future.timeout(timeout);
    return _checkResponse(await future);
  }

  Future<Map<String, dynamic>> _post(
    String path,
    Map<String, dynamic> body, {
    Duration? timeout,
  }) async {
    var future = _client.post(
      Uri.parse('$_baseUrl$path'),
      headers: _headers,
      body: jsonEncode(body),
    );
    if (timeout != null) future = future.timeout(timeout);
    return _checkResponse(await future);
  }

  Future<Map<String, dynamic>> _delete(String path, {Duration? timeout}) async {
    var future = _client.delete(Uri.parse('$_baseUrl$path'), headers: _headers);
    if (timeout != null) future = future.timeout(timeout);
    final response = await future;
    if (response.body.isEmpty && response.statusCode == 200) return {};
    return _checkResponse(response);
  }

  Future<Map<String, dynamic>> _put(
    String path,
    Map<String, dynamic> body, {
    Duration? timeout,
  }) async {
    var future = _client.put(
      Uri.parse('$_baseUrl$path'),
      headers: _headers,
      body: jsonEncode(body),
    );
    if (timeout != null) future = future.timeout(timeout);
    return _checkResponse(await future);
  }

  Future<Map<String, dynamic>> _uploadFile(
    String path,
    File file,
    Map<String, String> fields, {
    Duration? timeout,
  }) async {
    final request = http.MultipartRequest('POST', Uri.parse('$_baseUrl$path'));
    if (_authToken != null) {
      request.headers['Authorization'] = 'Bearer $_authToken';
    }
    request.fields.addAll(fields);
    request.files.add(await http.MultipartFile.fromPath('file', file.path));
    var future = request.send();
    if (timeout != null) future = future.timeout(timeout);
    final streamedResponse = await future;
    final response = await http.Response.fromStream(streamedResponse);
    return _checkResponse(response);
  }

  Future<Map<String, dynamic>> _multipartPost(
    String path,
    Map<String, String> fields,
    Uint8List fileBytes,
    String fileName, {
    Duration? timeout,
  }) async {
    final uri = Uri.parse('$_baseUrl$path');
    final request = http.MultipartRequest('POST', uri);
    if (_authToken != null) {
      request.headers['Authorization'] = 'Bearer $_authToken';
    }
    request.fields.addAll(fields);
    request.files.add(
      http.MultipartFile.fromBytes('file', fileBytes, filename: fileName),
    );
    var future = request.send();
    if (timeout != null) future = future.timeout(timeout);
    final streamed = await future;
    final response = await http.Response.fromStream(streamed);
    return _checkResponse(response);
  }

  Future<ChatResponse> chatRequest(ChatRequest request) async {
    final resp = await _post('/api/chat', request.toJson());
    return ChatResponse.fromJson(resp);
  }

  Future<ChatResponse> chat({
    required String message,
    String? sessionId,
    String? timezone,
    String? location,
    String? gpsCoords,
    List<Map<String, String>>? messages,
  }) async {
    final body = <String, dynamic>{
      'message': message,
      'session_id': sessionId ?? 'default',
    };
    if (timezone != null && timezone.isNotEmpty) {
      body['timezone'] = timezone;
    }
    if (location != null && location.isNotEmpty) {
      body['location'] = location;
    }
    if (gpsCoords != null && gpsCoords.isNotEmpty) {
      body['gps_coords'] = gpsCoords;
    }
    if (messages != null && messages.isNotEmpty) {
      body['messages'] = messages;
    }
    final resp = await _post('/v1/chat', body, timeout: const Duration(minutes: 30));
    return ChatResponse(
      content: resp['response'] as String? ?? '',
      sessionId: resp['session_id'] as String? ?? sessionId ?? '',
      type: resp['type'] as String? ?? 'chat',
      imageBase64: resp['image_data'] as String?,
      fileData: resp['file_data'] as String?,
      fileName: resp['file_name'] as String?,
      fileType: resp['file_type'] as String?,
      filePoster: resp['file_poster'] as String?,
    );
  }

  /// SSE streaming chat — yields [ChatStreamEvent] as tokens arrive.
  Stream<ChatStreamEvent> chatStream({
    required String message,
    String? sessionId,
    String? timezone,
    String? location,
    String? gpsCoords,
    List<Map<String, String>>? messages,
  }) async* {
    final body = <String, dynamic>{
      'message': message,
      'session_id': sessionId ?? 'default',
    };
    if (timezone != null && timezone.isNotEmpty) body['timezone'] = timezone;
    if (location != null && location.isNotEmpty) body['location'] = location;
    if (gpsCoords != null && gpsCoords.isNotEmpty) body['gps_coords'] = gpsCoords;
    if (messages != null && messages.isNotEmpty) body['messages'] = messages;

    final uri = Uri.parse('$_baseUrl$_chatStreamPath');
    final request = http.Request('POST', uri);
    request.headers['Content-Type'] = 'application/json';
    request.headers['Accept'] = 'text/event-stream';
    // Auth was never sent on the stream path, so signed-in users burned the
    // shared IP quota (HTTP 402 after 20 chats). Send it when available.
    if (_authToken != null) {
      request.headers['Authorization'] = 'Bearer $_authToken';
    }
    request.body = jsonEncode(body);

    final client = http.Client();
    try {
      final response = await client.send(request).timeout(_defaultTimeout);
      if (response.statusCode != 200) {
        final body = await response.stream.bytesToString();
        Map<String, dynamic>? parsed;
        try {
          parsed = jsonDecode(body) as Map<String, dynamic>;
        } catch (_) {}
        throw ApiException(response.statusCode, 'Stream failed: $body', parsed);
      }

      String buffer = '';
      await for (final chunk in response.stream.transform(utf8.decoder)) {
        buffer += chunk;
        // Process complete SSE lines
        while (buffer.contains('\n\n')) {
          final idx = buffer.indexOf('\n\n');
          final sseBlock = buffer.substring(0, idx);
          buffer = buffer.substring(idx + 2);

          // Parse the data field
          final dataLine = sseBlock.split('\n').firstWhere(
            (l) => l.startsWith('data: '),
            orElse: () => '',
          );
          if (dataLine.isEmpty) continue;
          final jsonStr = dataLine.substring(6); // strip "data: "
          try {
            final parsed = jsonDecode(jsonStr);
            if (parsed is Map<String, dynamic>) {
              if (parsed['done'] == true) {
                yield ChatStreamEvent(
                  done: true,
                  sessionId: parsed['session_id'] as String? ?? sessionId ?? '',
                  type: parsed['type'] as String? ?? 'chat',
                  fileData: parsed['file_data'] as String? ?? '',
                  fileName: parsed['file_name'] as String? ?? '',
                  fileType: parsed['file_type'] as String? ?? '',
                  imageData: parsed['image_data'] as String? ?? '',
                  filePoster: parsed['file_poster'] as String? ?? '',
                );
                return;
              }
              final content = parsed['content'] as String?;
              if (content != null && content.isNotEmpty) {
                yield ChatStreamEvent(content: content);
              }
            }
          } catch (_) {}
        }
      }
      // If we exit the loop without a done event, emit one
      yield const ChatStreamEvent(done: true);
    } finally {
      client.close();
    }
  }

  Future<ChatResponse> chatWithImage({
    required String message,
    required Uint8List imageBytes,
    required String fileName,
    String? sessionId,
    String? timezone,
    String? location,
    List<Map<String, String>>? messages,
    Duration? timeout,
  }) async {
    final fields = <String, String>{'message': message};
    if (sessionId != null) fields['session_id'] = sessionId;
    if (timezone != null && timezone.isNotEmpty) fields['timezone'] = timezone;
    if (location != null && location.isNotEmpty) fields['location'] = location;
    if (messages != null && messages.isNotEmpty) {
      fields['messages'] = jsonEncode(messages);
    }
    final resp = await _multipartPost(
      '/v1/chat/image',
      fields,
      imageBytes,
      fileName,
      timeout: timeout,
    );
    return ChatResponse(
      content: resp['response'] as String? ?? '',
      sessionId: resp['session_id'] as String? ?? sessionId ?? '',
      type: resp['type'] as String? ?? 'chat',
      imageBase64: resp['image_data'] as String?,
      fileData: resp['file_data'] as String?,
      fileName: resp['file_name'] as String?,
      fileType: resp['file_type'] as String?,
      filePoster: resp['file_poster'] as String?,
    );
  }

  Future<ChatResponse> uploadFile({
    required Uint8List fileBytes,
    required String fileName,
    String message = '',
    String? sessionId,
    String? timezone,
    String? location,
    Duration? timeout,
  }) async {
    final fields = <String, String>{'message': message};
    if (sessionId != null) fields['session_id'] = sessionId;
    if (timezone != null && timezone.isNotEmpty) fields['timezone'] = timezone;
    if (location != null && location.isNotEmpty) fields['location'] = location;
    final resp = await _multipartPost(
      '/v1/chat/file',
      fields,
      fileBytes,
      fileName,
      timeout: timeout,
    );
    return ChatResponse(
      content: resp['response'] as String? ?? '',
      sessionId: resp['session_id'] as String? ?? sessionId ?? '',
      type: resp['type'] as String? ?? 'chat',
    );
  }

  // ── Pro/Ultra VPS folder intelligence ────────────────────────────────
  // All folders are created and stored on the Contabo VPS (brain container),
  // isolated by a server-derived user_key. HTTP 402 (plan gate) is preserved
  // verbatim by `_checkResponse` so PaywallBus can route to PricingPage; 507
  // (VPS storage quota) surfaces its clean message to the user.
  Future<Map<String, dynamic>> analyzeFolder({
    required String folderName,
    required List<Map<String, dynamic>> files,
    String message = '',
    String? sessionId,
  }) {
    final body = <String, dynamic>{
      'folder_name': folderName,
      'files': files,
      'message': message,
    };
    if (sessionId != null) body['session_id'] = sessionId;
    return _post('/v1/folder/analyze', body, timeout: const Duration(minutes: 10));
  }

  /// Asks the VPS to create a real folder with generated files and returns the
  /// full response map including `folder`, `plan`, `type` and `usage`.
  Future<Map<String, dynamic>> createFolder({
    required String prompt,
    String? folderName,
    List<String>? existingFiles,
    List<Map<String, dynamic>>? files,
    String? sessionId,
  }) {
    final body = <String, dynamic>{'prompt': prompt};
    if (folderName != null && folderName.isNotEmpty) body['folder_name'] = folderName;
    if (existingFiles != null) body['existing_files'] = existingFiles;
    if (files != null) body['files'] = files;
    if (sessionId != null) body['session_id'] = sessionId;
    return _post('/v1/folder/create', body, timeout: const Duration(minutes: 10));
  }

  Future<Map<String, dynamic>> listVpsFolders() =>
      _get('/v1/folder/list', timeout: const Duration(minutes: 2));

  Future<Map<String, dynamic>> getVpsFolderFile(
    String folderName,
    String path,
  ) =>
      _get(
        '/v1/folder/file?folder_name=${Uri.encodeQueryComponent(folderName)}'
        '&path=${Uri.encodeQueryComponent(path)}',
        timeout: const Duration(minutes: 2),
      );

  /// Direct download URL for a VPS folder ZIP stream.
  String folderZipUrl(String folderName) =>
      '$_baseUrl/v1/folder/zip?folder_name=${Uri.encodeQueryComponent(folderName)}';

  Future<Map<String, dynamic>> generateImage({
    required String prompt,
    String? sessionId,
    String? style,
  }) async {
    final body = <String, dynamic>{'prompt': prompt};
    if (style != null) body['style'] = style;
    if (sessionId != null) body['session_id'] = sessionId;
    return _post('/v1/image/generate', body);
  }

  Future<Map<String, dynamic>> generateQRCode({
    required String data,
    int? size,
  }) async {
    final body = <String, dynamic>{'data': data};
    if (size != null) body['size'] = size;
    return _post('/api/image/qr-code', body);
  }

  Future<Map<String, dynamic>> editImage({
    required Uint8List imageBytes,
    required String fileName,
    required String prompt,
    String? sessionId,
    Duration? timeout,
  }) async {
    final fields = <String, String>{'message': prompt};
    if (sessionId != null) fields['session_id'] = sessionId;
    return _multipartPost('/v1/image/edit', fields, imageBytes, fileName, timeout: timeout);
  }

  /// Uses LLM-based intent classification to intelligently route:
  /// edit → editing tools, generate → image gen, analyze/chat → vision
  Future<Map<String, dynamic>> smartEditImage({
    required Uint8List imageBytes,
    required String fileName,
    required String message,
    String? sessionId,
    String? timezone,
    String? location,
    List<Map<String, String>>? messages,
    Duration? timeout,
  }) async {
    final fields = <String, String>{'message': message};
    if (sessionId != null) fields['session_id'] = sessionId;
    if (timezone != null && timezone.isNotEmpty) fields['timezone'] = timezone;
    if (location != null && location.isNotEmpty) fields['location'] = location;
    if (messages != null && messages.isNotEmpty) {
      fields['messages'] = jsonEncode(messages);
    }
    return _multipartPost('/v1/image/smart-edit', fields, imageBytes, fileName, timeout: timeout);
  }

  Future<Map<String, dynamic>> ultraEditImage({
    required Uint8List imageBytes,
    required String fileName,
    required String editPrompt,
    String? sessionId,
  }) async {
    final fields = <String, String>{'prompt': editPrompt};
    if (sessionId != null) fields['session_id'] = sessionId;
    final resp = await _multipartPost(
      '/v1/image/ultra-edit',
      fields,
      imageBytes,
      fileName,
    );
    return resp;
  }

  Future<Map<String, dynamic>> redesignImage(
    File file,
    String prompt, {
    Duration? timeout,
  }) async {
    return _uploadFile('/api/image/redesign', file, {
      'prompt': prompt,
    }, timeout: timeout);
  }

  Future<Map<String, dynamic>> redesignImageBytes({
    required Uint8List imageBytes,
    required String fileName,
    required String prompt,
    Duration? timeout,
  }) async {
    return _multipartPost(
      '/api/image/redesign',
      {'prompt': prompt},
      imageBytes,
      fileName,
      timeout: timeout,
    );
  }

  Future<ChatResponse> analyzeImage(
    File file, {
    String? sessionId,
    List<Map<String, String>>? messages,
    String? analysisType,
    Duration? timeout,
  }) async {
    final request = http.MultipartRequest(
      'POST',
      Uri.parse('$_baseUrl/api/image/analyze'),
    );
    if (_authToken != null) {
      request.headers['Authorization'] = 'Bearer $_authToken';
    }
    request.files.add(await http.MultipartFile.fromPath('file', file.path));
    if (sessionId != null) request.fields['session_id'] = sessionId;
    if (messages != null) {
      request.fields['messages'] = jsonEncode(messages);
    }
    if (analysisType != null) request.fields['analysis_type'] = analysisType;
    var analyzeFuture = request.send();
    if (timeout != null) analyzeFuture = analyzeFuture.timeout(timeout);
    final streamedResponse = await analyzeFuture;
    final response = await http.Response.fromStream(streamedResponse);
    return ChatResponse.fromJson(
      jsonDecode(response.body) as Map<String, dynamic>,
    );
  }

  Future<ChatResponse> analyzeImageBytes({
    required Uint8List imageBytes,
    required String fileName,
    String? sessionId,
    String? analysisType,
    Duration? timeout,
  }) async {
    final fields = <String, String>{};
    if (sessionId != null) fields['session_id'] = sessionId;
    if (analysisType != null) fields['analysis_type'] = analysisType;
    final resp = await _multipartPost(
      '/api/image/analyze',
      fields,
      imageBytes,
      fileName,
      timeout: timeout,
    );
    return ChatResponse.fromJson(resp);
  }

  Future<Map<String, dynamic>> webSearch(
    String query, {
    int maxResults = 5,
  }) async {
    return _post('/api/tools/search', {
      'query': query,
      'max_results': maxResults,
    });
  }

  Future<Map<String, dynamic>> generateNaturalResponse(String prompt) async {
    return _post('/v1/chat/generate-natural-response', {'prompt': prompt});
  }

  Future<Map<String, dynamic>> generateFriendlyMessage(String prompt) async {
    return _post('/v1/chat/generate-friendly-message', {'prompt': prompt});
  }

  Future<Map<String, dynamic>> transcribeAudio(File file) async {
    final request = http.MultipartRequest(
      'POST',
      Uri.parse('$_baseUrl/api/voice/transcribe'),
    );
    if (_authToken != null) {
      request.headers['Authorization'] = 'Bearer $_authToken';
    }
    request.files.add(await http.MultipartFile.fromPath('file', file.path));
    final streamedResponse = await request.send();
    final response = await http.Response.fromStream(streamedResponse);
    return jsonDecode(response.body) as Map<String, dynamic>;
  }

  Future<Map<String, dynamic>> processDocument(File file) async {
    final request = http.MultipartRequest(
      'POST',
      Uri.parse('$_baseUrl/api/tools/process-document'),
    );
    if (_authToken != null) {
      request.headers['Authorization'] = 'Bearer $_authToken';
    }
    request.files.add(await http.MultipartFile.fromPath('file', file.path));
    final streamedResponse = await request.send();
    final response = await http.Response.fromStream(streamedResponse);
    return jsonDecode(response.body) as Map<String, dynamic>;
  }

  Future<List<Map<String, dynamic>>> listModels() async {
    final resp = await _get('/api/models/list');
    return (resp['models'] as List? ?? resp as List?)
            ?.cast<Map<String, dynamic>>() ??
        [];
  }

  Future<Map<String, dynamic>> getStatus() => _get('/api/status');

  Future<Map<String, dynamic>> healthCheck() => _get('/health');

  // ── Billing (Razorpay paywall) ──────────────────────────────────────
  // Worker returns HTTP 402 with {type:'paywall',...} when the daily
  // allowance for the user's tier is exhausted; ApiException carries it
  // (statusCode 402, body = json). Every 402 funnels to PaywallBus which
  // pushes the PricingPage — see lib/billing/paywall.dart.
  static bool isPaywall(Object e) =>
      e is ApiException &&
      (e.statusCode == 402 || (e.body?['type'] as String?) == 'paywall');

  static String paywallUpgradeUrl(Object e, {String product = 'acronous_ai'}) {
    if (e is ApiException) {
      final u = e.body?['upgrade_url'] as String?;
      if (u != null && u.isNotEmpty) return u;
    }
    const map = {
      'acronous_ai': 'https://acronous.com/pricing.html#ai',
      'navigwiz': 'https://acronous.com/pricing.html#nav',
      'equyvo': 'https://acronous.com/pricing.html#eq',
      'bundle': 'https://acronous.com/pricing.html#one',
      'api': 'https://acronous.com/api.html#packs',
    };
    return map[product] ?? map['acronous_ai']!;
  }

  static String paywallMessage(Object e, {String fallback = ''}) {
    if (e is ApiException) {
      final m = e.body?['response'] as String?;
      if (m != null && m.isNotEmpty) return m;
      if (e.message.isNotEmpty) return e.message;
    }
    return fallback.isNotEmpty
        ? fallback
        : 'You have used your free limit for today. Go Pro for unlimited access.';
  }

  Future<Map<String, dynamic>> getBillingStatus() => _get('/v1/billing/status');

  Future<Map<String, dynamic>> createBillingOrder({String plan = 'pro_monthly'}) =>
      _post('/v1/billing/order', {'plan': plan});

  /// Links a guest-paid plan (same email) to the signed-in account. No-op
  /// when nothing is waiting. Best-effort — never throws.
  Future<Map<String, dynamic>> claimBilling() => _post('/v1/billing/claim', {});

  Future<Map<String, dynamic>> verifyBillingPayment({
    required String orderId,
    required String paymentId,
    required String signature,
    String? plan,
  }) =>
      _post('/v1/billing/verify', {
        'razorpay_order_id': orderId,
        'razorpay_payment_id': paymentId,
        'razorpay_signature': signature,
        // The worker binds this against the Razorpay order notes; omitting it
        // used to silently grant legacy Pro regardless of what was paid.
        if (plan != null && plan.isNotEmpty) 'plan': plan,
      });

  Future<Map<String, dynamic>> getConfig() async {
    return _get('/api/config');
  }

  Future<Map<String, dynamic>> wakeup({Duration? timeout}) async {
    try {
      return await _get(
        '/v1/wakeup',
        timeout: timeout ?? const Duration(seconds: 30),
      );
    } catch (_) {
      return {'status': 'ok'};
    }
  }

  Future<bool> waitForReady({
    Duration timeout = const Duration(seconds: 10),
  }) async {
    final deadline = DateTime.now().add(timeout);
    while (DateTime.now().isBefore(deadline)) {
      try {
        final resp = await _get(
          '/v1/wakeup',
          timeout: const Duration(seconds: 5),
        );
        if (resp['status'] == 'ok') return true;
      } catch (_) {}
      await Future.delayed(const Duration(seconds: 3));
    }
    return false;
  }

  Future<Map<String, dynamic>> getMe() => _get('/api/auth/me');

  Future<List<Map<String, dynamic>>> listConversations() async {
    final resp = await _get('/api/conversations');
    return (resp['conversations'] as List? ?? resp as List?)
            ?.cast<Map<String, dynamic>>() ??
        [];
  }

  Future<Map<String, dynamic>> createConversation({
    String title = 'New Conversation',
  }) async {
    return _post('/api/conversations', {'title': title});
  }

  Future<void> deleteConversation(String convId) async {
    await _delete('/api/conversations/$convId');
  }

  Future<Map<String, dynamic>> exportConversation(
    String convId, {
    String format = 'markdown',
  }) async {
    final response = await _client.get(
      Uri.parse('$_baseUrl/api/conversations/$convId/export?fmt=$format'),
      headers: _headers,
    );
    return {'content': response.body};
  }

  Future<Map<String, dynamic>> updateConversation(
    String convId,
    String title,
  ) async {
    return _put('/api/conversations/$convId', {'title': title});
  }

  Future<List<Map<String, dynamic>>> listMessages(String convId) async {
    final resp = await _get('/api/conversations/$convId/messages');
    return (resp['messages'] as List? ?? resp as List?)
            ?.cast<Map<String, dynamic>>() ??
        [];
  }

  Future<Map<String, dynamic>> addMessage(
    String convId, {
    required String role,
    required String content,
    String msgType = 'text',
    String? sources,
    String? label,
    String? image,
    String? mediaUrl,
    String? videoUrl,
    String? audioUrl,
  }) async {
    final body = <String, dynamic>{
      'role': role,
      'content': content,
      'msg_type': msgType,
    };
    if (sources != null) body['sources'] = sources;
    if (label != null) body['label'] = label;
    if (image != null) body['image'] = image;
    if (mediaUrl != null) body['media_url'] = mediaUrl;
    if (videoUrl != null) body['video_url'] = videoUrl;
    if (audioUrl != null) body['audio_url'] = audioUrl;
    return _post('/api/conversations/$convId/messages', body);
  }

  Future<Map<String, dynamic>> syncConversations(
    List<Map<String, dynamic>> conversations,
  ) async {
    return _post('/api/conversations/sync', {'conversations': conversations});
  }

  Future<Map<String, dynamic>> generateFile({
    required String content,
    required String format,
    String? filename,
  }) async {
    return _post('/api/tools/generate-file', {
      'content': content,
      'format': format,
      'filename': ?filename,
    });
  }

  Future<Map<String, dynamic>> updateLLMConfig({
    String? provider,
    String? apiKey,
    String? model,
    String? apiUrl,
  }) async {
    final body = <String, dynamic>{};
    if (provider != null) body['provider'] = provider;
    if (apiKey != null) body['api_key'] = apiKey;
    if (model != null) body['model'] = model;
    if (apiUrl != null) body['api_url'] = apiUrl;
    return _post('/api/config/llm', body);
  }

  Future<Map<String, dynamic>> getLLMConfig() => _get('/api/config/llm');
}

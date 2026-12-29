import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../providers/auth_provider.dart';
import '../providers/chat_provider.dart';
import '../models/message.dart';
import '../models/suggestion.dart';
import '../constants/app_constants.dart';

import '../widgets/chat_input.dart';
import '../widgets/chat_message.dart';
import '../widgets/sidebar.dart';
import '../widgets/app_logo.dart';
import '../widgets/ai_loading_bubble.dart';
import 'auth_page.dart';

class ChatPage extends StatefulWidget {
  final ChatProvider chatProvider;
  final AuthProvider authProvider;

  const ChatPage({
    super.key,
    required this.chatProvider,
    required this.authProvider,
  });

  @override
  State<ChatPage> createState() => _ChatPageState();
}

class _ChatPageState extends State<ChatPage> {
  bool _sidebarOpen = false;
  final _scrollController = ScrollController();
  List<Suggestion> _suggestions = [];

  @override
  void initState() {
    super.initState();
    _loadConfig();
    WidgetsBinding.instance.addPostFrameCallback((_) {
      widget.chatProvider.loadTheme();
      if (widget.authProvider.status == AuthStatus.authenticated) {
        widget.chatProvider.loadServerConversations();
      }
    });
    widget.authProvider.addListener(_onAuthChanged);
  }

  @override
  void dispose() {
    widget.authProvider.removeListener(_onAuthChanged);
    _scrollController.dispose();
    super.dispose();
  }

  void _onAuthChanged() {
    if (widget.authProvider.status == AuthStatus.unauthenticated && mounted) {
      Navigator.of(context).pushAndRemoveUntil(
        MaterialPageRoute(builder: (_) => const AuthPage()),
        (route) => false,
      );
    }
  }

  Future<void> _loadConfig() async {
    _setDefaultSuggestions();
    try {
      final config = await widget.chatProvider.apiClient.getConfig();
      final list = config['suggestions'] as List? ?? [];
      if (list.isNotEmpty) {
        setState(() => _suggestions = list.map((e) => Suggestion.fromJson(e as Map<String, dynamic>)).toList());
      }
    } catch (_) {}
  }

  void _setDefaultSuggestions() {
    if (_suggestions.isNotEmpty) return;
    setState(() => _suggestions = [
      Suggestion(icon: 'book', title: 'Learn Something', desc: 'Tell me a fun fact', query: 'Tell me an interesting fun fact about anything'),
      Suggestion(icon: 'code', title: 'Write Recipe', desc: 'Give me a cookie recipe', query: 'Write a simple recipe for chocolate chip cookies'),
      Suggestion(icon: 'image', title: 'Generate Art', desc: 'Draw a landscape', query: 'Draw a serene mountain landscape at sunset'),
      Suggestion(icon: 'search', title: 'Plan a Trip', desc: 'Plan a weekend trip', query: 'Suggest a simple weekend trip itinerary for a family of 4'),
    ]);
  }

  @override
  Widget build(BuildContext context) {
    // Theme is supplied once by AppTheme.light / AppTheme.dark in main.dart.
    // No competing local ThemeData wrapper — every widget reads the same
    // ColorScheme and typography scale.
    return Scaffold(
        body: SafeArea(
          top: true,
          bottom: false,
          child: Stack(
            clipBehavior: Clip.hardEdge,
            children: [
              Column(
                children: [
                  _buildTopBar(context),
                Expanded(
                  child: Consumer<ChatProvider>(
                    builder: (context, chat, _) {
                      final msgs = chat.currentMessages;
                      // Auto-scroll intentionally removed: it fought the user's
                      // manual scroll position and snapped back to the bottom
                      // while reading older messages.
                      return msgs.isEmpty
                          ? _buildWelcomeScreen(context)
                          : _buildMessagesList(context, msgs, chat);
                    },
                  ),
                ),
                _buildInputArea(context),
              ],
            ),
            if (_sidebarOpen)
              GestureDetector(
                onTap: () => setState(() => _sidebarOpen = false),
                child: Container(color: Colors.black54),
              ),
            if (_sidebarOpen)
              Positioned(
                left: 0,
                top: 0,
                bottom: 0,
                child: SidebarWidget(
                  chatProvider: widget.chatProvider,
                  authProvider: widget.authProvider,
                  topics: _suggestions,
                  onClose: () => setState(() => _sidebarOpen = false),
                ),
              ),
          ],
        ),
      ),
    );
  }

  Widget _buildTopBar(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      child: Row(
        children: [
          Material(
            color: Colors.transparent,
            child: InkWell(
              onTap: () => setState(() => _sidebarOpen = !_sidebarOpen),
              borderRadius: BorderRadius.circular(12),
              child: SizedBox(
                width: 40,
                height: 40,
                child: Icon(Icons.menu_rounded, size: 21, color: cs.onSurfaceVariant),
              ),
            ),
          ),
          const SizedBox(width: 4),
          const Spacer(),
          Material(
            color: Colors.transparent,
            child: InkWell(
              onTap: () => widget.chatProvider.toggleTheme(),
              borderRadius: BorderRadius.circular(12),
              child: SizedBox(
                width: 40,
                height: 40,
                child: Icon(
                  widget.chatProvider.themeMode == ThemeMode.dark
                      ? Icons.light_mode_outlined
                      : Icons.dark_mode_outlined,
                  size: 20,
                  color: cs.onSurfaceVariant,
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildWelcomeScreen(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final textTheme = Theme.of(context).textTheme;
    return Center(
      child: SingleChildScrollView(
        padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 24),
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 720),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Container(
                padding: const EdgeInsets.all(10),
                decoration: BoxDecoration(
                  color: cs.surfaceContainerLow,
                  borderRadius: BorderRadius.circular(18),
                  border: Border.all(color: cs.outlineVariant),
                ),
                child: ClipRRect(
                  borderRadius: BorderRadius.circular(12),
                  child: Image.asset(
                    AppLogo.assetFor(context),
                    width: 44,
                    height: 44,
                    errorBuilder: (_, _, _) => Container(
                      width: 44,
                      height: 44,
                      decoration: BoxDecoration(
                        color: cs.primary,
                        borderRadius: BorderRadius.circular(12),
                      ),
                    ),
                  ),
                ),
              ),
              const SizedBox(height: 22),
              Text(
                AppStrings.welcomeTitle,
                style: textTheme.headlineSmall?.copyWith(fontSize: 28),
                textAlign: TextAlign.center,
              ),
              const SizedBox(height: 8),
              Text(
                AppStrings.welcomeSubtitle,
                style: textTheme.bodyMedium?.copyWith(color: cs.onSurfaceVariant),
                textAlign: TextAlign.center,
              ),
              const SizedBox(height: 32),
              if (_suggestions.isNotEmpty)
                LayoutBuilder(
                  builder: (context, constraints) {
                    final crossCount = constraints.maxWidth >= 520 ? 2 : 1;
                    return Wrap(
                      spacing: 12,
                      runSpacing: 12,
                      alignment: WrapAlignment.center,
                      children: _suggestions.map((s) {
                        final cardWidth = crossCount == 2
                            ? (constraints.maxWidth - 12) / 2
                            : constraints.maxWidth;
                        return SizedBox(
                          width: cardWidth.clamp(0.0, 260.0),
                          child: Material(
                            color: cs.surfaceContainerLow,
                            borderRadius: BorderRadius.circular(AppDimens.cardRadius),
                            child: InkWell(
                              onTap: () => widget.chatProvider.handleSendMessage(s.query),
                              borderRadius: BorderRadius.circular(AppDimens.cardRadius),
                              child: Container(
                                padding: const EdgeInsets.all(16),
                                decoration: BoxDecoration(
                                  borderRadius: BorderRadius.circular(AppDimens.cardRadius),
                                  border: Border.all(color: cs.outlineVariant),
                                ),
                                child: Row(
                                  crossAxisAlignment: CrossAxisAlignment.start,
                                  children: [
                                    Icon(_iconFor(s.icon), size: 20, color: cs.primary),
                                    const SizedBox(width: 12),
                                    Expanded(
                                      child: Column(
                                        crossAxisAlignment: CrossAxisAlignment.start,
                                        children: [
                                          Text(s.title, style: textTheme.titleSmall),
                                          const SizedBox(height: 4),
                                          Text(s.desc, style: textTheme.bodySmall),
                                        ],
                                      ),
                                    ),
                                  ],
                                ),
                              ),
                            ),
                          ),
                        );
                      }).toList(),
                    );
                  },
                ),
            ],
          ),
        ),
      ),
    );
  }

    Widget _buildMessagesList(
       BuildContext context, List<ChatMessage> messages, ChatProvider chat) {
      // Single loading state: the provider already inserts a live placeholder
      // message (AiLoadingBubble for chat, GenerationSkeleton for media)
      // while work is in flight — including WHILE tokens stream in
      // (isStreaming stays true until the reply completes). The trailing
      // fallback slot below renders ONLY when no streaming message exists
      // at all (e.g. the beat before the placeholder lands) — never stacked
      // on top of live content.
      final hasLiveBubble = messages.any(
        (m) => m.role == 'assistant' && m.isStreaming,
      );
      final showFallbackSlot = chat.isLoading && !hasLiveBubble;
      return ListView.builder(
        key: const ValueKey('messages_list'),
        controller: _scrollController,
        padding: const EdgeInsets.fromLTRB(16, 16, 16, 24),
        itemCount: messages.length + (showFallbackSlot ? 1 : 0),
        itemBuilder: (context, index) {
          if (showFallbackSlot && index == messages.length) {
            return Padding(
              padding: const EdgeInsets.all(12),
              child: Row(
                children: [
                  Flexible(
                    child: _TypingIndicator(isTakingLong: chat.isTakingLong),
                  ),
                ],
              ),
            );
          }
          String? promptHint;
          for (var j = index - 1; j >= 0; j--) {
            if (messages[j].role == 'user' && messages[j].content.trim().isNotEmpty) {
              promptHint = messages[j].content.trim();
              break;
            }
          }
          return ChatMessageWidget(
            message: messages[index],
            promptHint: promptHint,
          );
        },
      );
    }

  Widget _buildInputArea(BuildContext context) {
    return Align(
      alignment: Alignment.bottomCenter,
      key: const ValueKey('input_area'),
      child: Container(
        width: double.infinity,
        constraints: const BoxConstraints(maxWidth: 720),
        padding: const EdgeInsets.fromLTRB(16, 0, 16, 20),
        child: const ChatInput(key: ValueKey('chat_input')),
      ),
    );
  }

  IconData _iconFor(String icon) {
    switch (icon) {
      case 'book':
        return Icons.book;
      case 'code':
        return Icons.code;
      case 'image':
        return Icons.image;
      default:
        return Icons.search;
    }
  }
}

/// Fallback loading bubble, rendered only when no live placeholder message
/// exists yet (the provider's streaming/progress message is the primary
/// loading state). One widget, one loading state — layout-flexible via the
/// Flexible wrapper at the call site so it never overflows narrow screens.
class _TypingIndicator extends StatefulWidget {
  final bool isTakingLong;

  const _TypingIndicator({this.isTakingLong = false});

  @override
  State<_TypingIndicator> createState() => _TypingIndicatorState();
}

class _TypingIndicatorState extends State<_TypingIndicator> {
  @override
  Widget build(BuildContext context) {
    return AiLoadingBubble(
      label: widget.isTakingLong
          ? 'Still putting the answer together — thanks for waiting…'
          : 'Let me think this through…',
      phases: const [
        'Let me think this through…',
        'Gathering my thoughts…',
        'Writing a clear, thoughtful answer…',
      ],
    );
  }
}


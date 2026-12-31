import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import 'package:image_picker/image_picker.dart';
import '../constants/app_constants.dart';
import '../models/message.dart';
import '../providers/chat_provider.dart';

class ChatInput extends StatefulWidget {
  const ChatInput({super.key});

  @override
  State<ChatInput> createState() => _ChatInputState();
}

class _ChatInputState extends State<ChatInput> with WidgetsBindingObserver {
  final _controller = TextEditingController();
  final _focusNode = FocusNode();
  bool _isComposing = false;
  bool _showExtras = false;
  bool _isSyncingVoice = false;
  String _lastSyncedVoiceText = '';
  bool _disposed = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _focusNode.addListener(_onFocusChanged);
  }

  void _onFocusChanged() {
    if (mounted) setState(() {});
  }

  @override
  void dispose() {
    _disposed = true;
    WidgetsBinding.instance.removeObserver(this);
    _focusNode.removeListener(_onFocusChanged);
    FocusManager.instance.primaryFocus?.unfocus();
    _focusNode.unfocus();
    _controller.dispose();
    _focusNode.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.paused || state == AppLifecycleState.inactive) {
      _focusNode.unfocus();
    }
  }

  void _sendText([String? text]) {
    if (_disposed) return;
    final chat = context.read<ChatProvider>();
    final msg = (text ?? _controller.text).trim();
    if (msg.isEmpty && chat.pendingAttachments.isEmpty) {
      return;
    }
    _controller.clear();
    setState(() {
      _isComposing = false;
      _showExtras = false;
    });
    chat.sendMessage(msg);
    if (!_disposed && mounted) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!_disposed && mounted) {
          _focusNode.requestFocus();
        }
      });
    }
  }

  void _onChanged(String v) {
    setState(() => _isComposing = v.trim().isNotEmpty);
  }

  @override
  Widget build(BuildContext context) {
    final chat = context.watch<ChatProvider>();
    final cs = Theme.of(context).colorScheme;
    final hasContent = _isComposing || chat.pendingAttachments.isNotEmpty;
    final focused = _focusNode.hasFocus;

    if (chat.voiceText.isNotEmpty &&
        !_isSyncingVoice &&
        _controller.text == _lastSyncedVoiceText) {
      _isSyncingVoice = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!_disposed && mounted) {
          if (chat.voiceText.isNotEmpty &&
              _controller.text == _lastSyncedVoiceText) {
            _controller.text = chat.voiceText;
            _lastSyncedVoiceText = chat.voiceText;
            _controller.selection = TextSelection.fromPosition(
              TextPosition(offset: _controller.text.length),
            );
            setState(() => _isComposing = true);
          }
          _isSyncingVoice = false;
        }
      });
    }

    return Container(
      padding: EdgeInsets.only(
        left: AppDimens.inputPaddingH,
        right: AppDimens.inputPaddingH,
        bottom: MediaQuery.of(context).padding.bottom + AppDimens.inputPaddingB,
        top: AppDimens.gapSM,
      ),
      color: Theme.of(context).scaffoldBackgroundColor,
      child: SafeArea(
        top: false,
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            if (chat.pendingAttachments.isNotEmpty)
              _buildAttachmentChips(chat, cs),
            if (_showExtras && !chat.isLoading)
              _buildExtrasRow(chat, cs),
            AnimatedContainer(
              duration: const Duration(milliseconds: 160),
              decoration: BoxDecoration(
                color: cs.surfaceContainerLowest,
                borderRadius: BorderRadius.circular(24),
                border: Border.all(
                  color: focused
                      ? cs.primary.withValues(alpha: 0.55)
                      : cs.outlineVariant,
                  width: focused ? 1.4 : 1,
                ),
                boxShadow: [
                  BoxShadow(
                    color: Theme.of(context).brightness == Brightness.dark
                        ? Colors.black.withValues(alpha: 0.22)
                        : cs.onSurface.withValues(alpha: 0.05),
                    blurRadius: focused ? 16 : 8,
                    offset: const Offset(0, 2),
                  ),
                ],
              ),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.center,
                children: [
                  _composerIconButton(
                    icon: _showExtras ? Icons.close_rounded : Icons.add_rounded,
                    color: _showExtras ? cs.primary : cs.onSurfaceVariant,
                    tooltip: _showExtras ? 'Close attachments' : 'Attach',
                    onTap: () => setState(() => _showExtras = !_showExtras),
                  ),
                  const SizedBox(width: AppDimens.gapXS),
                  Expanded(
                    child: RepaintBoundary(
                      child: TextField(
                        key: const ValueKey('chat_text_field'),
                        controller: _controller,
                        focusNode: _focusNode,
                        maxLines: 5,
                        minLines: 1,
                        textInputAction: TextInputAction.send,
                        onChanged: _onChanged,
                        onSubmitted: (v) => _sendText(v.trim()),
                        style: TextStyle(color: cs.onSurface, fontSize: 15),
                        decoration: InputDecoration(
                          hintText: AppStrings.messageHint,
                          hintStyle: TextStyle(
                              color: cs.onSurfaceVariant.withValues(alpha: 0.75)),
                          border: InputBorder.none,
                          filled: false,
                          contentPadding: const EdgeInsets.symmetric(
                            horizontal: 4,
                            vertical: 12,
                          ),
                        ),
                      ),
                    ),
                  ),
                  if (chat.isListening)
                    _buildMicActiveButton(cs, chat)
                  else
                    Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        _composerIconButton(
                          icon: Icons.mic_none_rounded,
                          color: cs.onSurfaceVariant,
                          tooltip: 'Voice input',
                          onTap: () => chat.startVoiceInput(),
                        ),
                        _composerIconButton(
                          icon: Icons.camera_alt_outlined,
                          color: cs.onSurfaceVariant,
                          tooltip: 'Camera',
                          // Fire on pointer-down: on mobile web, tapping
                          // outside the focused TextField dismisses the
                          // keyboard and shifts the layout, which used to
                          // cancel the first tap on this button.
                          fireOnTapDown: true,
                          onTap: () => chat.analyzeWithCamera(context),
                        ),
                        Padding(
                          padding: const EdgeInsets.only(right: 5, left: 2),
                          child: Material(
                            color: chat.isLoading
                                ? cs.error.withValues(alpha: 0.14)
                                : (hasContent
                                    ? cs.primary
                                    : cs.surfaceContainerHighest),
                            borderRadius: BorderRadius.circular(20),
                            child: InkWell(
                              borderRadius: BorderRadius.circular(20),
                              onTap: chat.isLoading
                                  ? () => chat.cancelGeneration()
                                  : _sendText,
                              child: SizedBox(
                                width: 40,
                                height: 40,
                                child: chat.isLoading
                                    ? Icon(Icons.stop_rounded, size: 19, color: cs.error)
                                    : Icon(
                                        Icons.arrow_upward_rounded,
                                        size: 20,
                                        color: hasContent
                                            ? cs.onPrimary
                                            : cs.onSurfaceVariant.withValues(alpha: 0.6),
                                      ),
                              ),
                            ),
                          ),
                        ),
                      ],
                    ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _composerIconButton({
    required IconData icon,
    required Color color,
    required VoidCallback onTap,
    String? tooltip,
    bool fireOnTapDown = false,
  }) {
    return Tooltip(
      message: tooltip ?? '',
      child: InkWell(
        borderRadius: BorderRadius.circular(20),
        onTapDown: fireOnTapDown ? (_) => onTap() : null,
        onTap: fireOnTapDown ? () {} : onTap,
        child: SizedBox(
          width: 40,
          height: 40,
          child: Icon(icon, size: 21, color: color),
        ),
      ),
    );
  }

  Widget _buildAttachmentChips(ChatProvider chat, ColorScheme cs) {
    return Container(
      padding: const EdgeInsets.only(bottom: 8, left: 4),
      child: SingleChildScrollView(
        scrollDirection: Axis.horizontal,
        child: Row(
          children: [
            ...List.generate(chat.pendingAttachments.length, (i) {
              final att = chat.pendingAttachments[i];
              final isImage = att.type == AttachmentType.image && att.bytes != null;
              return Padding(
                padding: const EdgeInsets.only(right: 8),
                child: isImage
                    ? _buildImagePreviewChip(att, i, chat, cs)
                    : Chip(
                        avatar: Text(att.iconLabel,
                            style: const TextStyle(fontSize: AppDimens.fontSizeMD)),
                        label: Text(
                          att.name.length > 20
                              ? '${att.name.substring(0, 17)}...'
                              : att.name,
                          style: const TextStyle(fontSize: 12),
                        ),
                        deleteIcon: const Icon(Icons.close_rounded,
                            size: AppDimens.iconSmall),
                        onDeleted: () => chat.removePendingAttachment(i),
                        visualDensity: VisualDensity.compact,
                        materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
                        labelPadding: const EdgeInsets.only(left: AppDimens.gapXS),
                        padding: const EdgeInsets.symmetric(
                            horizontal: AppDimens.paddingSM),
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(16),
                        ),
                      ),
              );
            }),
            ActionChip(
              avatar: Icon(Icons.auto_awesome_outlined, size: 16,
                  color: chat.isLoading ? cs.onSurfaceVariant.withValues(alpha: 0.3) : cs.primary),
              label: Text(
                AppStrings.analyzeImage,
                style: TextStyle(
                  fontSize: 12,
                  fontWeight: FontWeight.w600,
                  color: chat.isLoading ? cs.onSurfaceVariant.withValues(alpha: 0.3) : cs.primary,
                ),
              ),
              onPressed: chat.isLoading ? null : () => chat.sendPendingAnalysis(),
              visualDensity: VisualDensity.compact,
              materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
              padding: const EdgeInsets.symmetric(horizontal: 8),
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(16),
                side: BorderSide(
                  color: chat.isLoading
                      ? cs.outlineVariant
                      : cs.primary.withValues(alpha: 0.35),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildImagePreviewChip(MessageAttachment att, int index, ChatProvider chat, ColorScheme cs) {
    return Stack(
      clipBehavior: Clip.none,
      children: [
        ClipRRect(
          borderRadius: BorderRadius.circular(10),
          child: Image.memory(
            att.bytes!,
            width: 64,
            height: 64,
            fit: BoxFit.cover,
            cacheWidth: 192,
            gaplessPlayback: true,
            errorBuilder: (_, _, _) => Container(
              width: 64,
              height: 64,
              color: cs.surfaceContainerHighest,
              child: Icon(Icons.broken_image_outlined,
                  size: 24, color: cs.onSurfaceVariant),
            ),
          ),
        ),
        Positioned(
          top: -4,
          right: -4,
          child: GestureDetector(
            onTap: () => chat.removePendingAttachment(index),
            child: Container(
              width: 20,
              height: 20,
              decoration: BoxDecoration(
                color: cs.error,
                shape: BoxShape.circle,
              ),
              child: Icon(Icons.close_rounded, size: 14, color: cs.onError),
            ),
          ),
        ),
      ],
    );
  }

  /// Attachments available in the plus menu — free for every plan.
  /// Folder reading and folder creation happen on the user's own device;
  /// VPS folder storage is removed entirely.
  Widget _buildExtrasRow(ChatProvider chat, ColorScheme cs) {
    return Container(
      padding: const EdgeInsets.only(bottom: 10),
      child: Wrap(
        alignment: WrapAlignment.center,
        spacing: 10,
        runSpacing: 8,
        children: [
          _ExtrasButton(
            icon: Icons.photo_library_outlined,
            label: AppStrings.galleryBtn,
            color: cs.primary,
            onTap: () => chat.pickImage(ImageSource.gallery),
          ),
          _ExtrasButton(
            icon: Icons.attach_file_rounded,
            label: AppStrings.filesBtn,
            color: cs.tertiary,
            onTap: () => chat.pickFile(),
          ),
          _ExtrasButton(
            icon: Icons.folder_open_outlined,
            label: 'Read Folder',
            color: cs.secondary,
            tooltip: 'Read a local folder on your device (Free)',
            onTap: () => chat.pickFolder(),
          ),
          _ExtrasButton(
            icon: Icons.create_new_folder_outlined,
            label: 'Create Folder',
            color: cs.primary,
            tooltip: 'Create a folder on your device from your message (Free)',
            onTap: () async {
              final prompt = _controller.text.trim();
              if (prompt.isEmpty) {
                if (!mounted) return;
                ScaffoldMessenger.of(context).showSnackBar(
                  const SnackBar(
                    content: Text('Type what you want to create, then tap Create Folder.'),
                  ),
                );
                return;
              }
              final status = await chat.createLocalFolder(prompt);
              if (!mounted || status.isEmpty) return;
              ScaffoldMessenger.of(context).showSnackBar(
                SnackBar(content: Text(status)),
              );
            },
          ),
        ],
      ),
    );
  }

  Widget _buildMicActiveButton(ColorScheme cs, ChatProvider chat) {
    return Padding(
      padding: const EdgeInsets.only(right: 5),
      child: Material(
        color: cs.error,
        borderRadius: BorderRadius.circular(20),
        child: InkWell(
          borderRadius: BorderRadius.circular(20),
          onTap: () {
            final text = chat.voiceText;
            chat.stopVoiceInput();
            if (text.trim().isNotEmpty) {
              WidgetsBinding.instance.addPostFrameCallback((_) {
                if (mounted) {
                  _controller.text = text;
                  _controller.selection = TextSelection.fromPosition(
                    TextPosition(offset: _controller.text.length),
                  );
                  setState(() => _isComposing = true);
                }
              });
            }
          },
          child: const SizedBox(
            width: 40,
            height: 40,
            child: Icon(Icons.stop_rounded, size: 19, color: Colors.white),
          ),
        ),
      ),
    );
  }
}

class _ExtrasButton extends StatelessWidget {
  final IconData icon;
  final String label;
  final Color color;
  final String? tooltip;
  final VoidCallback onTap;

  const _ExtrasButton({
    required this.icon,
    required this.label,
    required this.color,
    this.tooltip,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    Widget button = Material(
      color: cs.surfaceContainerLowest,
      borderRadius: BorderRadius.circular(12),
      child: InkWell(
        borderRadius: BorderRadius.circular(12),
        onTap: onTap,
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: cs.outlineVariant),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Icon(icon, size: 18, color: color),
              const SizedBox(width: 8),
              Text(
                label,
                style: TextStyle(
                  color: cs.onSurface,
                  fontWeight: FontWeight.w500,
                  fontSize: 13,
                ),
              ),
            ],
          ),
        ),
      ),
    );
    if (tooltip != null) {
      button = Tooltip(message: tooltip!, child: button);
    }
    return button;
  }
}

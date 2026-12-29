import 'package:flutter/material.dart';
import '../providers/auth_provider.dart';
import '../providers/chat_provider.dart';
import '../models/message.dart';
import '../models/suggestion.dart';
import '../constants/app_constants.dart';
import '../api/client.dart' show ApiClient;
import 'app_logo.dart';

class SidebarWidget extends StatefulWidget {
  final ChatProvider chatProvider;
  final AuthProvider authProvider;
  final List<Suggestion> topics;
  final VoidCallback onClose;

  const SidebarWidget({
    super.key,
    required this.chatProvider,
    required this.authProvider,
    required this.topics,
    required this.onClose,
  });

  @override
  State<SidebarWidget> createState() => _SidebarWidgetState();
}

class _SidebarWidgetState extends State<SidebarWidget> {
  bool _showSearch = false;
  final _searchController = TextEditingController();
  final _searchFocusNode = FocusNode();

  @override
  void initState() {
    super.initState();
    _searchFocusNode.addListener(() {
      if (!_searchFocusNode.hasFocus && _searchController.text.isEmpty) {
        setState(() => _showSearch = false);
      }
    });
  }

  @override
  void dispose() {
    _searchController.dispose();
    _searchFocusNode.dispose();
    super.dispose();
  }

  String _truncateTitle(String title, {int max = 28}) {
    return title.length > max ? '${title.substring(0, max)}...' : title;
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      width: 280,
      decoration: BoxDecoration(
        color: cs.surfaceContainerLow,
        border: Border(
          right: BorderSide(color: cs.outlineVariant),
        ),
      ),
      child: Column(
        children: [
          _buildHeader(context),
          _buildSearch(context),
          _buildConversationList(context),
          _buildFooter(context),
        ],
      ),
    );
  }

  Widget _buildHeader(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      padding: const EdgeInsets.fromLTRB(14, 12, 12, 10),
      decoration: BoxDecoration(
        border: Border(bottom: BorderSide(color: cs.outlineVariant)),
      ),
      child: Row(
        children: [
          ClipRRect(
            borderRadius: BorderRadius.circular(8),
            child: Image.asset(
              AppLogo.assetFor(context),
              width: 24,
              height: 24,
              errorBuilder: (_, _, _) => Container(
                width: 24,
                height: 24,
                decoration: BoxDecoration(
                  color: cs.primary,
                  borderRadius: BorderRadius.circular(8),
                ),
              ),
            ),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              AppStrings.appName,
              style: Theme.of(context).textTheme.titleMedium?.copyWith(fontSize: 17),
            ),
          ),
          Material(
            color: cs.primary,
            borderRadius: BorderRadius.circular(10),
            child: InkWell(
              onTap: widget.chatProvider.newChat,
              borderRadius: BorderRadius.circular(10),
              child: SizedBox(
                width: 36,
                height: 36,
                child: Icon(Icons.add_rounded, size: 20, color: cs.onPrimary),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildSearch(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final hintColor = cs.onSurfaceVariant.withValues(alpha: 0.8);
    return Container(
      padding: const EdgeInsets.fromLTRB(10, 10, 10, 4),
      child: _showSearch
          ? Container(
              padding: const EdgeInsets.symmetric(horizontal: 10),
              decoration: BoxDecoration(
                color: cs.surfaceContainerHigh,
                borderRadius: BorderRadius.circular(10),
                border: Border.all(color: cs.outlineVariant),
              ),
              child: Row(
                children: [
                  Icon(Icons.search_rounded, size: 17, color: hintColor),
                  const SizedBox(width: 8),
                  Expanded(
                    child: TextField(
                      controller: _searchController,
                      focusNode: _searchFocusNode,
                      style: TextStyle(fontSize: 13, color: cs.onSurface),
                      decoration: InputDecoration(
                        hintText: AppStrings.searchHistory,
                        hintStyle: TextStyle(color: hintColor),
                        border: InputBorder.none,
                        enabledBorder: InputBorder.none,
                        focusedBorder: InputBorder.none,
                        contentPadding: const EdgeInsets.symmetric(vertical: 9),
                        isDense: true,
                      ),
                      onChanged: (_) => setState(() {}),
                    ),
                  ),
                  if (_searchController.text.isNotEmpty)
                    InkWell(
                      onTap: () {
                        _searchController.clear();
                        setState(() {});
                      },
                      borderRadius: BorderRadius.circular(10),
                      child: Container(
                        width: 22,
                        height: 22,
                        decoration: BoxDecoration(
                          color: cs.surfaceContainerHighest,
                          shape: BoxShape.circle,
                        ),
                        child: Icon(Icons.close_rounded, size: 13, color: cs.onSurfaceVariant),
                      ),
                    ),
                ],
              ),
            )
          : InkWell(
              onTap: () => setState(() => _showSearch = true),
              borderRadius: BorderRadius.circular(10),
              child: Padding(
                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 9),
                child: Row(
                  children: [
                    Icon(Icons.search_rounded, size: 17, color: hintColor),
                    const SizedBox(width: 10),
                    Text(
                      'Search',
                      style: TextStyle(fontSize: 13, color: hintColor),
                    ),
                  ],
                ),
              ),
            ),
    );
  }

  Widget _buildConversationList(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final convs = widget.chatProvider.conversations;
    final searchText = _searchController.text.toLowerCase();
    final filtered = searchText.isNotEmpty
        ? convs.where((c) => c.displayTitle.toLowerCase().contains(searchText)).toList()
        : convs;

    return Expanded(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(16, 10, 14, 6),
            child: Text(
              'Conversations',
              style: Theme.of(context).textTheme.labelSmall?.copyWith(
                    letterSpacing: 0.7,
                    fontWeight: FontWeight.w600,
                  ),
            ),
          ),
          Expanded(
            child: filtered.isEmpty
                ? Center(
                    child: Padding(
                      padding: const EdgeInsets.all(24),
                      child: Text(
                        searchText.isNotEmpty
                            ? AppStrings.noMatching
                            : AppStrings.noConversations,
                        style: TextStyle(fontSize: 13, color: cs.onSurfaceVariant),
                      ),
                    ),
                  )
                : ListView.builder(
                    padding: const EdgeInsets.symmetric(horizontal: 8),
                    itemCount: filtered.length,
                    itemBuilder: (context, index) {
                      final conv = filtered[index];
                      final isActive = conv.id == widget.chatProvider.currentConversationId;
                      return _buildConversationItem(context, conv.id, conv, isActive);
                    },
                  ),
          ),
        ],
      ),
    );
  }

  Widget _buildConversationItem(BuildContext context, String id, Conversation conv, bool isActive) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      margin: const EdgeInsets.symmetric(vertical: 1),
      decoration: BoxDecoration(
        color: isActive ? cs.secondaryContainer.withValues(alpha: 0.65) : Colors.transparent,
        borderRadius: BorderRadius.circular(10),
      ),
      child: InkWell(
        onTap: () {
          widget.chatProvider.switchConversation(id);
          widget.onClose();
        },
        borderRadius: BorderRadius.circular(10),
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
          child: Row(
            children: [
              Expanded(
                child: Padding(
                  padding: const EdgeInsets.symmetric(vertical: 8),
                  child: Row(
                    children: [
                      Icon(
                        Icons.chat_bubble_outline_rounded,
                        size: 16,
                        color: isActive ? cs.onSecondaryContainer : cs.onSurfaceVariant,
                      ),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Text(
                          _truncateTitle(conv.displayTitle),
                          style: TextStyle(
                            fontSize: 13,
                            fontWeight: isActive ? FontWeight.w600 : FontWeight.w400,
                            color: isActive ? cs.onSecondaryContainer : cs.onSurface,
                          ),
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                    ],
                  ),
                ),
              ),
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  _buildSmallIconBtn(
                    Icons.download_outlined,
                    () => _exportConversation(id),
                    cs.onSurfaceVariant,
                  ),
                  if (id != 'default')
                    _buildSmallIconBtn(
                      Icons.delete_outline_rounded,
                      () => widget.chatProvider.deleteConversation(id),
                      cs.onSurfaceVariant,
                      hoverColor: cs.error,
                    ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildSmallIconBtn(IconData icon, VoidCallback onTap, Color color, {Color? hoverColor}) {
    return MouseRegion(
      cursor: SystemMouseCursors.click,
      child: Material(
        color: Colors.transparent,
        child: InkWell(
          onTap: onTap,
          hoverColor: (hoverColor ?? color).withValues(alpha: 0.10),
          borderRadius: BorderRadius.circular(8),
          child: SizedBox(
            width: 30,
            height: 30,
            child: Icon(icon, size: 16, color: color),
          ),
        ),
      ),
    );
  }

  void _exportConversation(String id) async {
    try {
      final client = ApiClient(baseUrl: widget.chatProvider.apiClient.baseUrl);
      await client.exportConversation(id);
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Conversation exported'), duration: Duration(seconds: 2)),
        );
      }
    } catch (_) {}
  }

  Widget _buildFooter(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      padding: const EdgeInsets.all(10),
      decoration: BoxDecoration(
        border: Border(top: BorderSide(color: cs.outlineVariant)),
      ),
      child: Column(
        children: [
          if (widget.authProvider.userEmail != null)
            Padding(
              padding: const EdgeInsets.fromLTRB(12, 2, 12, 6),
              child: Text(
                widget.authProvider.userEmail ?? '',
                style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant),
                overflow: TextOverflow.ellipsis,
              ),
            ),
          _footerItem(
            context,
            isDark: Theme.of(context).brightness == Brightness.dark,
            icon: Theme.of(context).brightness == Brightness.dark
                ? Icons.light_mode_outlined
                : Icons.dark_mode_outlined,
            label: Theme.of(context).brightness == Brightness.dark ? 'Light mode' : 'Dark mode',
            onTap: widget.chatProvider.toggleTheme,
          ),
          _footerItem(
            context,
            icon: Icons.settings_outlined,
            label: AppStrings.settings,
            onTap: () => Navigator.pushNamed(context, '/settings'),
          ),
          _footerItem(
            context,
            icon: Icons.logout_rounded,
            label: 'Sign out',
            color: cs.error,
            onTap: widget.authProvider.signOut,
          ),
        ],
      ),
    );
  }

  Widget _footerItem(
    BuildContext context, {
    required IconData icon,
    required String label,
    required VoidCallback onTap,
    bool isDark = false,
    Color? color,
  }) {
    final cs = Theme.of(context).colorScheme;
    final itemColor = color ?? cs.onSurfaceVariant;
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(10),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
        child: Row(
          children: [
            Icon(icon, size: 18, color: itemColor),
            const SizedBox(width: 12),
            Expanded(
              child: Text(
                label,
                style: TextStyle(fontSize: 13, color: itemColor),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

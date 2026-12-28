import 'folder_service_io.dart'
    if (dart.library.html) 'folder_service_web.dart' as platform;

import '../models/message.dart';

/// Read-only local folder helper for Pro/Ultra folder intelligence.
///
/// Nothing is ever written to the user's device: local folders are only
/// selected and read to upload text files to the Contabo VPS for analysis.
/// Created folders live exclusively on the VPS and are browsed/downloaded
/// through `/v1/folder/list`, `/v1/folder/file` and `/v1/folder/zip`.
class FolderService {
  /// Prefix marking a [MessageAttachment] that refers to a VPS folder instead
  /// of a directory on the user's device.
  static const String vpsPrefix = 'vps://';

  /// Select a local folder (read-only) to upload its text files for analysis.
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

  static bool isVpsFolder(MessageAttachment att) =>
      att.type == AttachmentType.folder && att.path.startsWith(vpsPrefix);

  static String vpsFolderName(MessageAttachment att) =>
      att.path.substring(vpsPrefix.length);
}

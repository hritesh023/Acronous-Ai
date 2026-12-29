import 'folder_service_io.dart'
    if (dart.library.html) 'folder_service_web.dart' as platform;

import '../models/message.dart';

/// Read-only local folder helper for Pro/Ultra folder analysis.
///
/// Only text/code files from a locally selected folder are read and sent
/// inline for analysis. Nothing is created or stored on the Contabo VPS and
/// nothing is written to the user's device.
class FolderService {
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
}

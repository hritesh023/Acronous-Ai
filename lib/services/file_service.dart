import 'dart:io';
import 'dart:typed_data';
import 'package:flutter/foundation.dart' show kIsWeb;
import 'package:http/http.dart' as http;
import 'package:image_picker/image_picker.dart';
import 'package:file_picker/file_picker.dart';
import '../config/app_config.dart';
import '../models/message.dart';

class FileService {
  final ImagePicker _picker;

  FileService({ImagePicker? picker}) : _picker = picker ?? ImagePicker();

  Future<MessageAttachment?> pickImageFromCamera({
    double? maxWidth,
    double? maxHeight,
    int? quality,
  }) async {
    final config = AppConfig.instance;
    final XFile? image = await _picker.pickImage(
      source: ImageSource.camera,
      maxWidth: maxWidth ?? config.imagePickerMaxWidth,
      maxHeight: maxHeight ?? config.imagePickerMaxHeight,
      imageQuality: quality ?? config.imagePickerQuality,
    );
    if (image == null) return null;
    final bytes = await image.readAsBytes();
    return MessageAttachment(
      name: image.name,
      path: image.path,
      type: AttachmentType.image,
      bytes: bytes,
    );
  }

  Future<MessageAttachment?> pickImageFromGallery({
    double? maxWidth,
    double? maxHeight,
    int? quality,
  }) async {
    final config = AppConfig.instance;
    final XFile? image = await _picker.pickImage(
      source: ImageSource.gallery,
      maxWidth: maxWidth ?? config.imagePickerMaxWidth,
      maxHeight: maxHeight ?? config.imagePickerMaxHeight,
      imageQuality: quality ?? config.imagePickerQuality,
    );
    if (image == null) return null;
    final bytes = await image.readAsBytes();
    return MessageAttachment(
      name: image.name,
      path: image.path,
      type: AttachmentType.image,
      bytes: bytes,
    );
  }

  Future<MessageAttachment?> pickFile({
    List<String>? allowedExtensions,
  }) async {
    final config = AppConfig.instance;
    // file_picker >= 13 exposes static pickers that return PlatformFile
    // objects directly (no FilePicker.platform / result.files wrapper).
    final files = await FilePicker.pickFiles(
      type: FileType.custom,
      allowedExtensions: allowedExtensions ?? config.allowedFileExtensions,
    );
    if (files.isEmpty) return null;
    final file = files.first;
    final ext = file.extension?.toLowerCase() ?? '';
    final type = _inferType(ext);
    final path = file.path;
    Uint8List? bytes;
    // Web and content-URI files have no usable filesystem path — load bytes
    // eagerly. Images always load bytes so a thumbnail can be shown at once.
    if (kIsWeb || path == null || type == AttachmentType.image) {
      try {
        bytes = await file.readAsBytes();
      } catch (_) {
        if (path != null && type == AttachmentType.image) {
          bytes = await File(path).readAsBytes();
        }
      }
    }
    if (kIsWeb && bytes != null) {
      return MessageAttachment(
        name: file.name,
        path: file.name,
        type: type,
        bytes: bytes,
      );
    }
    if (path == null) {
      if (bytes == null) return null;
      return MessageAttachment(
        name: file.name,
        path: file.name,
        type: type,
        bytes: bytes,
      );
    }
    return MessageAttachment(
      name: file.name,
      path: path,
      type: type,
      bytes: bytes,
    );
  }

  static Future<Uint8List> readAttachmentBytes(MessageAttachment att) async {
    if (att.bytes != null) return att.bytes!;
    if (kIsWeb) {
      final resp = await http.get(Uri.parse(att.path));
      return resp.bodyBytes;
    }
    return File(att.path).readAsBytes();
  }

  static AttachmentType _inferType(String ext) {
    switch (ext) {
      case 'png':
      case 'jpg':
      case 'jpeg':
      case 'gif':
      case 'bmp':
      case 'webp':
        return AttachmentType.image;
      case 'mp3':
      case 'wav':
      case 'ogg':
      case 'aac':
      case 'flac':
        return AttachmentType.audio;
      case 'mp4':
      case 'avi':
      case 'mkv':
      case 'mov':
      case 'webm':
        return AttachmentType.video;
      case 'txt':
      case 'md':
      case 'csv':
      case 'json':
      case 'xml':
      case 'log':
        return AttachmentType.text;
      case 'pdf':
        return AttachmentType.pdf;
      default:
        return AttachmentType.other;
    }
  }
}

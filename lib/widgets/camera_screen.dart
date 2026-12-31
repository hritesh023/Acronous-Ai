import 'dart:typed_data';

import 'package:camera/camera.dart';
import 'package:flutter/foundation.dart'
    show TargetPlatform, defaultTargetPlatform, kIsWeb;
import 'package:flutter/material.dart';
import 'package:permission_handler/permission_handler.dart';

enum CameraResult { success, error, noCamera, cancelled }

/// Result returned by [CameraScreen] when a photo is captured.
///
/// [bytes] is populated at capture time so callers can show an instant
/// thumbnail and send the image without re-reading the temp file.
class CameraCaptureResult {
  final String? path;
  final Uint8List? bytes;
  final CameraResult status;

  const CameraCaptureResult({
    this.path,
    this.bytes,
    this.status = CameraResult.success,
  });
}

class CameraScreen extends StatefulWidget {
  const CameraScreen({super.key});

  @override
  State<CameraScreen> createState() => _CameraScreenState();
}

class _CameraScreenState extends State<CameraScreen>
    with WidgetsBindingObserver {
  CameraController? _controller;
  bool _isInitialized = false;
  bool _isCapturing = false;
  bool _isInitializing = false;
  bool _hasError = false;
  bool _permissionDenied = false;
  String? _errorMessage;
  List<CameraDescription> _cameras = [];
  int _currentCameraIndex = 0;

  static bool get _isMobileNative =>
      !kIsWeb &&
      (defaultTargetPlatform == TargetPlatform.android ||
          defaultTargetPlatform == TargetPlatform.iOS);

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _initCamera();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _controller?.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (!mounted) return;
    if (state == AppLifecycleState.paused ||
        state == AppLifecycleState.hidden) {
      // Release the camera only when the app really goes to the background.
      // 'inactive' also fires for permission dialogs, the notification shade
      // and browser prompts — disposing there aborted the very first camera
      // open and made the second attempt succeed.
      if (!_isInitializing) {
        _releaseController();
      }
    } else if (state == AppLifecycleState.resumed) {
      if (!_isInitializing && _controller == null) {
        _hasError = false;
        _errorMessage = null;
        _permissionDenied = false;
        _initCamera();
      }
    }
  }

  void _releaseController() {
    final old = _controller;
    _controller = null;
    _isInitialized = false;
    old?.dispose();
    if (mounted) {
      setState(() {
        _hasError = false;
        _errorMessage = null;
      });
    }
  }

  /// On mobile, ask for camera permission BEFORE touching the camera plugin so
  /// the OS dialog never interrupts a controller that is still starting.
  /// On the web the browser itself prompts during getUserMedia.
  Future<bool> _ensureCameraPermission() async {
    if (!_isMobileNative) return true;
    try {
      var status = await Permission.camera.status;
      if (status.isGranted) return true;
      status = await Permission.camera.request();
      if (status.isGranted) return true;
      _permissionDenied = status.isPermanentlyDenied || status.isRestricted;
      return false;
    } catch (_) {
      // If the permission plugin is unavailable, let the camera plugin try
      // its own permission request instead of blocking the user.
      return true;
    }
  }

  bool _isPermissionError(Object e) {
    if (e is CameraException) {
      final c = e.code.toLowerCase();
      if (c.contains('accessdenied') ||
          c.contains('accessrestricted') ||
          c.contains('notallowed') ||
          c.contains('permission') ||
          c.contains('security')) {
        return true;
      }
    }
    final s = e.toString().toLowerCase();
    return s.contains('permission') ||
        s.contains('notallowed') ||
        s.contains('access denied');
  }

  String _friendlyError(Object e) {
    final raw = e is CameraException
        ? '${e.code} ${e.description ?? ''}'.toLowerCase()
        : e.toString().toLowerCase();
    if (_isPermissionError(e)) {
      if (kIsWeb) {
        return 'Camera permission is needed. Allow camera access in your browser and tap Retry.';
      }
      return _permissionDenied
          ? 'Camera access is blocked. Enable it in Settings and try again.'
          : 'Camera permission is needed to take photos. Tap Retry and allow access.';
    }
    if (raw.contains('notfound') ||
        raw.contains('no camera') ||
        raw.contains('devices not found')) {
      return 'No camera found on this device';
    }
    if (raw.contains('notreadable') ||
        raw.contains('in use') ||
        raw.contains('busy')) {
      return 'Camera is busy. Close other apps using it and try again.';
    }
    return 'Could not access camera';
  }

  Future<void> _initCamera() async {
    if (_isInitializing) return;
    _isInitializing = true;
    _permissionDenied = false;
    if (mounted) {
      setState(() {
        _hasError = false;
        _errorMessage = null;
      });
    }
    try {
      final granted = await _ensureCameraPermission();
      if (!mounted) return;
      if (!granted) {
        setState(() {
          _hasError = true;
          _errorMessage = _permissionDenied
              ? 'Camera access is blocked. Enable it in Settings and try again.'
              : 'Camera permission is needed to take photos. Tap Retry and allow access.';
        });
        return;
      }

      // Discover cameras. On a first open the browser/device can transiently
      // fail while the permission-probe stream is being released, so retry a
      // couple of times with a short backoff before surfacing an error.
      List<CameraDescription> cameras = const [];
      Object? lastError;
      for (var attempt = 0; attempt < 3; attempt++) {
        try {
          cameras = await availableCameras();
          if (cameras.isNotEmpty) break;
        } catch (e) {
          lastError = e;
          if (_isPermissionError(e)) break;
        }
        if (attempt < 2) {
          await Future<void>.delayed(
            Duration(milliseconds: 300 * (attempt + 1)),
          );
        }
      }
      if (!mounted) return;
      if (cameras.isEmpty) {
        setState(() {
          _hasError = true;
          _errorMessage = lastError != null
              ? _friendlyError(lastError)
              : 'No camera found on this device';
          if (lastError != null && _isPermissionError(lastError)) {
            _permissionDenied = true;
          }
        });
        return;
      }
      _cameras = cameras;
      if (_currentCameraIndex >= _cameras.length) _currentCameraIndex = 0;

      // camera_web's availableCameras() opens and stops a probe stream; give
      // the device a moment to release it before opening the preview stream.
      if (kIsWeb) {
        await Future<void>.delayed(const Duration(milliseconds: 250));
      }

      // Try progressively smaller presets: some devices reject veryHigh,
      // which previously looked like "camera does not open" on the first try.
      CameraController? controller;
      for (final preset in const [
        ResolutionPreset.veryHigh,
        ResolutionPreset.high,
        ResolutionPreset.medium,
      ]) {
        final candidate = CameraController(
          _cameras[_currentCameraIndex],
          preset,
          enableAudio: false,
        );
        try {
          await candidate.initialize();
          controller = candidate;
          lastError = null;
          break;
        } catch (e) {
          lastError = e;
          try {
            await candidate.dispose();
          } catch (_) {}
          if (!mounted) return;
          if (_isPermissionError(e)) break;
          await Future<void>.delayed(const Duration(milliseconds: 250));
        }
      }
      if (!mounted) {
        await controller?.dispose();
        return;
      }
      if (controller == null) {
        final error = lastError ?? 'Could not access camera';
        setState(() {
          _hasError = true;
          _errorMessage = _friendlyError(error);
          if (_isPermissionError(error)) _permissionDenied = true;
        });
        return;
      }
      _controller = controller;
      setState(() {
        _isInitialized = true;
        _hasError = false;
        _errorMessage = null;
      });
    } catch (e) {
      if (!mounted) return;
      if (_isPermissionError(e)) _permissionDenied = true;
      setState(() {
        _hasError = true;
        _errorMessage = _friendlyError(e);
      });
    } finally {
      _isInitializing = false;
    }
  }

  Future<void> _switchCamera() async {
    if (_cameras.length < 2 || _isInitializing || _isCapturing) return;
    final newIndex = (_currentCameraIndex + 1) % _cameras.length;
    final old = _controller;
    _isInitializing = true;
    try {
      CameraController? candidate;
      for (final preset in const [ResolutionPreset.high, ResolutionPreset.medium]) {
        final c = CameraController(
          _cameras[newIndex],
          preset,
          enableAudio: false,
        );
        try {
          await c.initialize();
          candidate = c;
          break;
        } catch (_) {
          try {
            await c.dispose();
          } catch (_) {}
        }
      }
      if (candidate == null) return; // keep the working previous camera
      if (!mounted) {
        await candidate.dispose();
        return;
      }
      _controller = candidate;
      _currentCameraIndex = newIndex;
      setState(() => _isInitialized = true);
      try {
        await old?.dispose();
      } catch (_) {}
    } finally {
      _isInitializing = false;
    }
  }

  Future<void> _capture() async {
    if (_controller == null || !_isInitialized || _isCapturing) return;
    _isCapturing = true;
    try {
      final image = await _controller!.takePicture();
      Uint8List? bytes;
      try {
        bytes = await image.readAsBytes();
      } catch (_) {}
      if (!mounted) return;
      FocusManager.instance.primaryFocus?.unfocus();
      Navigator.pop(
        context,
        CameraCaptureResult(
          path: image.path,
          bytes: bytes,
          status: CameraResult.success,
        ),
      );
    } catch (_) {
      if (!mounted) return;
      FocusManager.instance.primaryFocus?.unfocus();
      Navigator.pop(
        context,
        const CameraCaptureResult(status: CameraResult.error),
      );
    } finally {
      _isCapturing = false;
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: Colors.black,
      body: Stack(
        fit: StackFit.expand,
        children: [
          if (_isInitialized && _controller != null)
            ClipRect(
              child: GestureDetector(
                onTap: () async {
                  try {
                    await _controller?.setFocusPoint(null);
                  } catch (_) {}
                },
                child: CameraPreview(_controller!),
              ),
            )
          else if (_hasError)
            _buildErrorState()
          else
            const Center(child: CircularProgressIndicator()),
          Positioned(
            top: 48,
            left: 8,
            child: SafeArea(
              child: IconButton(
                tooltip: 'Close camera',
                icon: const Icon(Icons.close, color: Colors.white, size: 28),
                onPressed: () {
                  if (!mounted) return;
                  FocusManager.instance.primaryFocus?.unfocus();
                  Navigator.pop(
                    context,
                    const CameraCaptureResult(status: CameraResult.cancelled),
                  );
                },
              ),
            ),
          ),
          if (_isInitialized && _cameras.length > 1)
            Positioned(
              top: 48,
              right: 8,
              child: SafeArea(
                child: IconButton(
                  tooltip: 'Switch camera',
                  icon: const Icon(Icons.flip_camera_ios_rounded,
                      color: Colors.white, size: 28),
                  onPressed: _switchCamera,
                ),
              ),
            ),
          Positioned(
            bottom: 50,
            left: 0,
            right: 0,
            child: Row(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                if (_isInitialized)
                  GestureDetector(
                    onTap: _capture,
                    child: Container(
                      width: 72,
                      height: 72,
                      decoration: BoxDecoration(
                        shape: BoxShape.circle,
                        color: Colors.white,
                        border: Border.all(color: Colors.white70, width: 4),
                      ),
                      child: Container(
                        margin: const EdgeInsets.all(6),
                        decoration: const BoxDecoration(
                          shape: BoxShape.circle,
                          color: Colors.white,
                        ),
                      ),
                    ),
                  )
                else
                  const SizedBox(height: 72),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildErrorState() {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(32),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              _permissionDenied
                  ? Icons.no_photography_rounded
                  : Icons.videocam_off_rounded,
              color: Colors.white54,
              size: 64,
            ),
            const SizedBox(height: 16),
            Text(
              _errorMessage ?? 'Could not access camera',
              style: const TextStyle(color: Colors.white70, fontSize: 16),
              textAlign: TextAlign.center,
            ),
            const SizedBox(height: 24),
            Wrap(
              spacing: 12,
              runSpacing: 12,
              alignment: WrapAlignment.center,
              children: [
                FilledButton.icon(
                  onPressed: _isInitializing
                      ? null
                      : () {
                          _initCamera();
                        },
                  icon: const Icon(Icons.refresh_rounded),
                  label: const Text('Retry'),
                ),
                if (_permissionDenied && _isMobileNative)
                  OutlinedButton.icon(
                    onPressed: openAppSettings,
                    icon: const Icon(Icons.settings_rounded),
                    label: const Text('Open Settings'),
                    style: OutlinedButton.styleFrom(
                      foregroundColor: Colors.white,
                      side: const BorderSide(color: Colors.white54),
                    ),
                  ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}

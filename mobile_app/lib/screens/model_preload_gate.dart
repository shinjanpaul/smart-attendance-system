import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import '../constants/theme.dart';
import '../services/insightface_service.dart';

class ModelPreloadGate extends StatefulWidget {
  final Widget child;
  final bool skipPreload;

  const ModelPreloadGate({
    super.key,
    required this.child,
    this.skipPreload = false,
  });

  @override
  State<ModelPreloadGate> createState() => _ModelPreloadGateState();
}

class _ModelPreloadGateState extends State<ModelPreloadGate> {
  final _insightFace = InsightFaceService();
  bool _ready = false;
  String? _error;
  InsightFaceLoadProgress _progress = const InsightFaceLoadProgress(
    stepLabel: 'Checking Cache',
    statusText: 'Initializing local InsightFace buffalo_l runtime...',
    loadedBytes: 0,
    totalBytes: 191307687,
  );

  @override
  void initState() {
    super.initState();
    if (widget.skipPreload || _insightFace.isReady) {
      _ready = true;
    } else {
      _bootModel();
    }
  }

  Future<void> _bootModel() async {
    setState(() {
      _error = null;
      _progress = const InsightFaceLoadProgress(
        stepLabel: 'Checking Cache',
        statusText: 'Checking device storage for cached buffalo_l weights...',
        loadedBytes: 0,
        totalBytes: 191307687,
      );
    });

    try {
      await _insightFace.ensureReady(
        onProgress: (prog) {
          if (!mounted) return;
          setState(() => _progress = prog);
        },
      );
      if (mounted) {
        setState(() => _ready = true);
      }
    } catch (e) {
      if (mounted) {
        setState(() => _error = e.toString());
      }
    }
  }

  String _formatMb(int bytes) => (bytes / (1024 * 1024)).toStringAsFixed(1);

  @override
  Widget build(BuildContext context) {
    if (_ready) {
      return widget.child;
    }

    return Scaffold(
      backgroundColor: AppTheme.surface,
      body: SafeArea(
        child: Center(
          child: SingleChildScrollView(
            padding: const EdgeInsets.all(24),
            child: Container(
              constraints: const BoxConstraints(maxWidth: 420),
              padding: const EdgeInsets.all(24),
              decoration: BoxDecoration(
                color: Colors.white,
                borderRadius: BorderRadius.circular(24),
                border:
                    Border.all(color: AppTheme.outlineVariant.withOpacity(0.4)),
                boxShadow: [
                  BoxShadow(
                    color: Colors.black.withOpacity(0.05),
                    blurRadius: 20,
                    offset: const Offset(0, 8),
                  ),
                ],
              ),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Container(
                    padding:
                        const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                    decoration: BoxDecoration(
                      color: AppTheme.primaryFixed,
                      borderRadius: BorderRadius.circular(999),
                    ),
                    child: Text(
                      'On-Device InsightFace • buffalo_l',
                      style: GoogleFonts.inter(
                        fontSize: 11,
                        fontWeight: FontWeight.w700,
                        color: AppTheme.primary,
                      ),
                    ),
                  ),
                  const SizedBox(height: 18),
                  Container(
                    width: 64,
                    height: 64,
                    decoration: BoxDecoration(
                      color: AppTheme.primary.withOpacity(0.1),
                      borderRadius: BorderRadius.circular(20),
                    ),
                    child: const Icon(
                      Icons.memory_rounded,
                      color: AppTheme.primary,
                      size: 34,
                    ),
                  ),
                  const SizedBox(height: 16),
                  Text(
                    'Preparing Local Face AI Model',
                    textAlign: TextAlign.center,
                    style: GoogleFonts.plusJakartaSans(
                      fontSize: 19,
                      fontWeight: FontWeight.bold,
                      color: AppTheme.onSurface,
                    ),
                  ),
                  const SizedBox(height: 8),
                  Text(
                    _progress.statusText,
                    textAlign: TextAlign.center,
                    style: GoogleFonts.inter(
                      fontSize: 12,
                      color: AppTheme.secondary,
                      height: 1.4,
                    ),
                  ),
                  const SizedBox(height: 22),
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      Expanded(
                        child: Text(
                          _progress.stepLabel,
                          overflow: TextOverflow.ellipsis,
                          style: GoogleFonts.plusJakartaSans(
                            fontSize: 12,
                            fontWeight: FontWeight.w700,
                            color: AppTheme.primary,
                          ),
                        ),
                      ),
                      Text(
                        '${_progress.percent}%',
                        style: GoogleFonts.plusJakartaSans(
                          fontSize: 12,
                          fontWeight: FontWeight.bold,
                          color: AppTheme.onSurface,
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  ClipRRect(
                    borderRadius: BorderRadius.circular(999),
                    child: LinearProgressIndicator(
                      value: _progress.totalBytes > 1
                          ? _progress.fraction
                          : null,
                      minHeight: 10,
                      backgroundColor: AppTheme.surfaceContainerLow,
                      color: AppTheme.primary,
                    ),
                  ),
                  const SizedBox(height: 8),
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      Text(
                        _progress.totalBytes > 1
                            ? '${_formatMb(_progress.loadedBytes)} / ${_formatMb(_progress.totalBytes)} MB'
                            : 'Loading ONNX sessions...',
                        style: GoogleFonts.inter(
                          fontSize: 11,
                          color: AppTheme.secondary,
                        ),
                      ),
                      Text(
                        'Cached offline once',
                        style: GoogleFonts.inter(
                          fontSize: 11,
                          fontWeight: FontWeight.w600,
                          color: AppTheme.success,
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 16),
                  Container(
                    padding: const EdgeInsets.all(12),
                    decoration: BoxDecoration(
                      color: AppTheme.surfaceContainerLow,
                      borderRadius: BorderRadius.circular(14),
                    ),
                    child: Text(
                      'All face detection & 512-D recognition runs in your phone\'s RAM — zero AI load on Render.',
                      textAlign: TextAlign.center,
                      style: GoogleFonts.inter(
                        fontSize: 11,
                        color: AppTheme.secondary,
                      ),
                    ),
                  ),
                  if (_error != null) ...[
                    const SizedBox(height: 16),
                    Container(
                      width: double.infinity,
                      padding: const EdgeInsets.all(12),
                      decoration: BoxDecoration(
                        color: AppTheme.errorBg,
                        borderRadius: BorderRadius.circular(12),
                      ),
                      child: Text(
                        'Model setup failed: $_error',
                        style: GoogleFonts.inter(
                          fontSize: 11,
                          color: AppTheme.error,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                    ),
                    const SizedBox(height: 12),
                    SizedBox(
                      width: double.infinity,
                      child: ElevatedButton.icon(
                        onPressed: _bootModel,
                        icon: const Icon(Icons.refresh_rounded, size: 18),
                        label: const Text('Retry Model Download'),
                      ),
                    ),
                  ],
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

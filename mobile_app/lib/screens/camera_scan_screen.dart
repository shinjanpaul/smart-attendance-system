import 'dart:io';
import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:image_picker/image_picker.dart';
import '../constants/theme.dart';
import '../services/api_service.dart';
import '../services/insightface_service.dart';
import 'attendance_review_screen.dart';

class CameraScanScreen extends StatefulWidget {
  final int classId;
  final int? subjectId;
  final String subjectName;
  final String className;
  final String sessionSlot;

  const CameraScanScreen({
    super.key,
    this.classId = 1,
    this.subjectId,
    this.subjectName = 'Classroom Attendance',
    this.className = 'B.Tech IT 4th Yr - Sec A',
    this.sessionSlot = 'SESSION_1',
  });

  @override
  State<CameraScanScreen> createState() => _CameraScanScreenState();
}

class _CameraScanScreenState extends State<CameraScanScreen> {
  final ImagePicker _picker = ImagePicker();
  final _insightFace = InsightFaceService();
  final _api = ApiService();

  final List<XFile> _stagedPhotos = [];
  bool _isProcessing = false;
  String _progressLabel = '';

  Future<void> _takePhoto() async {
    try {
      final photo = await _picker.pickImage(
        source: ImageSource.camera,
        imageQuality: 92,
      );
      if (photo != null && mounted) {
        setState(() {
          _stagedPhotos.add(photo);
        });
      }
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text('Camera error: $e. You can also pick from gallery.'),
        ),
      );
    }
  }

  Future<void> _pickFromGallery() async {
    try {
      final photos = await _picker.pickMultiImage(imageQuality: 95);
      if (photos.isNotEmpty && mounted) {
        setState(() {
          _stagedPhotos.addAll(photos);
        });
      }
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('Gallery error: $e')),
      );
    }
  }

  Future<void> _proceedToReview() async {
    if (_stagedPhotos.isEmpty) return;

    setState(() {
      _isProcessing = true;
      _progressLabel = 'Preparing on-device buffalo_l...';
    });

    try {
      await _insightFace.ensureReady();
      final extractedPayloads = <Map<String, dynamic>>[];

      for (var idx = 0; idx < _stagedPhotos.length; idx++) {
        final photo = _stagedPhotos[idx];
        if (!mounted) return;
        setState(() {
          _progressLabel =
              'Detecting faces on phone (${idx + 1}/${_stagedPhotos.length})...';
        });

        final bytes = await File(photo.path).readAsBytes();
        final sha = await _insightFace.sha256Hex(bytes);
        final faces = await _insightFace.analyzeImageBytes(
          bytes,
          fastMode: false,
          strictQuality: false,
        );

        for (final face in faces) {
          extractedPayloads.add(
            face.toApiPayload(
              photoIndex: idx + 1,
              imageSha256: sha,
              sourcePath: photo.name,
            ),
          );
        }
      }

      if (!mounted) return;

      if (extractedPayloads.isEmpty) {
        setState(() {
          _isProcessing = false;
          _progressLabel = '';
        });
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            backgroundColor: AppTheme.warning,
            content: Text(
              'No clear faces detected in selected photo(s). Try clearer lighting or closer framing.',
            ),
          ),
        );
        return;
      }

      setState(() {
        _progressLabel =
            'Matching ${extractedPayloads.length} 512-D embeddings via Django...';
      });

      final draftResult = await _api.processAttendanceEmbeddings(
        classId: widget.classId,
        subjectId: widget.subjectId,
        sessionSlot: widget.sessionSlot,
        embeddings: extractedPayloads,
        totalPhotosProcessed: _stagedPhotos.length,
      );

      if (!mounted) return;
      setState(() {
        _isProcessing = false;
        _progressLabel = '';
      });

      Navigator.push(
        context,
        MaterialPageRoute(
          builder: (_) => AttendanceReviewScreen(
            classId: widget.classId,
            subjectId: widget.subjectId,
            subjectName: widget.subjectName,
            sessionSlot: widget.sessionSlot,
            draftResult: draftResult,
          ),
        ),
      );
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isProcessing = false;
        _progressLabel = '';
      });
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          backgroundColor: AppTheme.error,
          content: Text('Face analysis failed: $e'),
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: AppTheme.surface,
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                'Classroom Camera Scanner',
                style: GoogleFonts.plusJakartaSans(
                  fontSize: 18,
                  fontWeight: FontWeight.bold,
                  color: AppTheme.onSurface,
                ),
              ),
              const SizedBox(height: 4),
              Text(
                '${widget.className} • ${widget.sessionSlot.replaceAll('_', ' ')} • Runs buffalo_l 512-D locally',
                style: GoogleFonts.inter(fontSize: 11, color: AppTheme.secondary),
              ),
              const SizedBox(height: 16),

              Row(
                children: [
                  Expanded(
                    child: ElevatedButton.icon(
                      onPressed: _isProcessing ? null : _takePhoto,
                      icon: const Icon(Icons.camera_alt_rounded, size: 18),
                      label: const Text('Open Camera'),
                      style: ElevatedButton.styleFrom(
                        padding: const EdgeInsets.symmetric(vertical: 14),
                      ),
                    ),
                  ),
                  const SizedBox(width: 10),
                  Expanded(
                    child: OutlinedButton.icon(
                      onPressed: _isProcessing ? null : _pickFromGallery,
                      icon: const Icon(Icons.photo_library_outlined,
                          size: 18, color: AppTheme.primary),
                      label: Text(
                        'Gallery',
                        style: GoogleFonts.plusJakartaSans(
                          fontWeight: FontWeight.bold,
                          color: AppTheme.primary,
                        ),
                      ),
                      style: OutlinedButton.styleFrom(
                        padding: const EdgeInsets.symmetric(vertical: 14),
                        side: const BorderSide(
                            color: AppTheme.primary, width: 1.5),
                        shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(16),
                        ),
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 18),

              Row(
                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                children: [
                  Text(
                    'Staged Photos (${_stagedPhotos.length})',
                    style: GoogleFonts.plusJakartaSans(
                      fontSize: 13,
                      fontWeight: FontWeight.bold,
                      color: AppTheme.onSurface,
                    ),
                  ),
                  if (_stagedPhotos.isNotEmpty && !_isProcessing)
                    TextButton(
                      onPressed: () => setState(() => _stagedPhotos.clear()),
                      child: Text(
                        'Clear All',
                        style: GoogleFonts.inter(
                          fontSize: 11,
                          color: AppTheme.error,
                          fontWeight: FontWeight.bold,
                        ),
                      ),
                    ),
                ],
              ),
              const SizedBox(height: 8),

              Expanded(
                child: _stagedPhotos.isEmpty
                    ? Center(
                        child: Column(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            Container(
                              width: 80,
                              height: 80,
                              decoration: const BoxDecoration(
                                color: AppTheme.surfaceContainerLow,
                                shape: BoxShape.circle,
                              ),
                              child: const Icon(Icons.camera_alt_outlined,
                                  color: AppTheme.secondary, size: 36),
                            ),
                            const SizedBox(height: 14),
                            Text(
                              'No photos staged yet',
                              style: GoogleFonts.plusJakartaSans(
                                fontSize: 14,
                                fontWeight: FontWeight.bold,
                                color: AppTheme.onSurface,
                              ),
                            ),
                            const SizedBox(height: 4),
                            Text(
                              'Snap or pick classroom group photos — AI runs inside phone RAM',
                              textAlign: TextAlign.center,
                              style: GoogleFonts.inter(
                                fontSize: 11,
                                color: AppTheme.secondary,
                              ),
                            ),
                          ],
                        ),
                      )
                    : GridView.builder(
                        gridDelegate:
                            const SliverGridDelegateWithFixedCrossAxisCount(
                          crossAxisCount: 2,
                          crossAxisSpacing: 10,
                          mainAxisSpacing: 10,
                          childAspectRatio: 1,
                        ),
                        itemCount: _stagedPhotos.length,
                        itemBuilder: (context, index) {
                          final file = _stagedPhotos[index];
                          return Stack(
                            fit: StackFit.expand,
                            children: [
                              ClipRRect(
                                borderRadius: BorderRadius.circular(16),
                                child: Image.file(File(file.path),
                                    fit: BoxFit.cover),
                              ),
                              if (!_isProcessing)
                                Positioned(
                                  top: 6,
                                  right: 6,
                                  child: GestureDetector(
                                    onTap: () => setState(
                                        () => _stagedPhotos.removeAt(index)),
                                    child: Container(
                                      padding: const EdgeInsets.all(4),
                                      decoration: const BoxDecoration(
                                        color: Colors.black54,
                                        shape: BoxShape.circle,
                                      ),
                                      child: const Icon(Icons.close,
                                          color: Colors.white, size: 14),
                                    ),
                                  ),
                                ),
                              Positioned(
                                bottom: 6,
                                left: 6,
                                child: Container(
                                  padding: const EdgeInsets.symmetric(
                                      horizontal: 6, vertical: 2),
                                  decoration: BoxDecoration(
                                    color: Colors.black54,
                                    borderRadius: BorderRadius.circular(6),
                                  ),
                                  child: Text(
                                    'Photo #${index + 1}',
                                    style: const TextStyle(
                                      color: Colors.white,
                                      fontSize: 9,
                                      fontWeight: FontWeight.bold,
                                    ),
                                  ),
                                ),
                              ),
                            ],
                          );
                        },
                      ),
              ),

              if (_stagedPhotos.isNotEmpty) ...[
                const SizedBox(height: 12),
                SizedBox(
                  width: double.infinity,
                  height: 52,
                  child: ElevatedButton(
                    onPressed: _isProcessing ? null : _proceedToReview,
                    child: _isProcessing
                        ? Row(
                            mainAxisAlignment: MainAxisAlignment.center,
                            children: [
                              const SizedBox(
                                width: 18,
                                height: 18,
                                child: CircularProgressIndicator(
                                    color: Colors.white, strokeWidth: 2),
                              ),
                              const SizedBox(width: 10),
                              Flexible(
                                child: Text(
                                  _progressLabel.isNotEmpty
                                      ? _progressLabel
                                      : 'Running buffalo_l 512-D...',
                                  overflow: TextOverflow.ellipsis,
                                ),
                              ),
                            ],
                          )
                        : const Row(
                            mainAxisAlignment: MainAxisAlignment.center,
                            children: [
                              Icon(Icons.auto_awesome, size: 18),
                              SizedBox(width: 8),
                              Text('Detect & Match Faces (On-Device)'),
                            ],
                          ),
                  ),
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}

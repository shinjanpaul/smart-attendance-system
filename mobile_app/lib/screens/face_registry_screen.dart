import 'dart:io';
import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:cached_network_image/cached_network_image.dart';
import 'package:image_picker/image_picker.dart';
import '../constants/theme.dart';
import '../models/models.dart';
import '../services/api_service.dart';
import '../services/insightface_service.dart';
import '../services/supabase_service.dart';

class FaceRegistryScreen extends StatefulWidget {
  final int classId;

  const FaceRegistryScreen({super.key, this.classId = 1});

  @override
  State<FaceRegistryScreen> createState() => _FaceRegistryScreenState();
}

class _FaceRegistryScreenState extends State<FaceRegistryScreen> {
  final _api = ApiService();
  final _supabase = SupabaseService();
  final _insightFace = InsightFaceService();
  final _picker = ImagePicker();

  List<UserProfile> _students = [];
  bool _isLoading = true;
  int? _enrollingStudentId;

  @override
  void initState() {
    super.initState();
    _loadStudents();
  }

  @override
  void didUpdateWidget(covariant FaceRegistryScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.classId != widget.classId) {
      _loadStudents();
    }
  }

  Future<void> _loadStudents() async {
    setState(() => _isLoading = true);
    List<UserProfile> list;
    try {
      list = await _api.getStudents(classId: widget.classId);
    } catch (_) {
      list = await _supabase.getStudents();
    }
    if (!mounted) return;
    setState(() {
      _students = list;
      _isLoading = false;
    });
  }

  Future<void> _enrollFace(UserProfile student) async {
    final source = await showModalBottomSheet<String>(
      context: context,
      builder: (ctx) => SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            ListTile(
              leading: const Icon(Icons.camera_alt_rounded,
                  color: AppTheme.primary),
              title: const Text('Take Solo Photo (Camera)'),
              onTap: () => Navigator.pop(ctx, 'camera'),
            ),
            ListTile(
              leading: const Icon(Icons.photo_library_outlined,
                  color: AppTheme.primary),
              title: const Text('Select Up to 3 Photos (Gallery)'),
              onTap: () => Navigator.pop(ctx, 'gallery'),
            ),
          ],
        ),
      ),
    );
    if (source == null || !mounted) return;

    final selectedPhotos = <XFile>[];
    try {
      if (source == 'camera') {
        final photo = await _picker.pickImage(
          source: ImageSource.camera,
          imageQuality: 95,
        );
        if (photo != null) selectedPhotos.add(photo);
      } else {
        final picked = await _picker.pickMultiImage(imageQuality: 95);
        selectedPhotos.addAll(picked.take(3));
      }
      if (selectedPhotos.isEmpty || !mounted) return;

      setState(() => _enrollingStudentId = student.id);
      await _insightFace.ensureReady();

      final payloads = <Map<String, dynamic>>[];
      for (var i = 0; i < selectedPhotos.length; i++) {
        final file = selectedPhotos[i];
        final bytes = await File(file.path).readAsBytes();
        final sha = await _insightFace.sha256Hex(bytes);
        final faces = await _insightFace.analyzeImageBytes(
          bytes,
          fastMode: false,
          strictQuality: true,
        );

        if (faces.isEmpty) continue;
        if (faces.length > 1) {
          if (mounted) {
            ScaffoldMessenger.of(context).showSnackBar(
              SnackBar(
                backgroundColor: AppTheme.warning,
                content: Text(
                  'Skipped photo #${i + 1}: multiple faces found (solo face required for enrollment).',
                ),
              ),
            );
          }
          continue;
        }

        payloads.add(
          faces.first.toApiPayload(
            photoIndex: i + 1,
            imageSha256: sha,
            sourcePath: file.name,
          ),
        );
      }

      if (!mounted) return;
      if (payloads.isEmpty) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            backgroundColor: AppTheme.error,
            content: Text(
              'No usable single-face photo found (check focus/lighting/solo framing).',
            ),
          ),
        );
        return;
      }

      final resp = await _api.registerFaceEmbeddings(
        studentId: student.id,
        embeddings: payloads,
      );
      final angles = resp['angles_enrolled'] ?? payloads.length;
      if (!mounted) return;

      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          backgroundColor: AppTheme.success,
          content: Text(
            'Enrolled $angles 512-D buffalo_l angle(s) for ${student.fullName}!',
          ),
        ),
      );
      await _loadStudents();
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          backgroundColor: AppTheme.error,
          content: Text('Enrollment error: $e'),
        ),
      );
    } finally {
      if (mounted) {
        setState(() => _enrollingStudentId = null);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    if (_isLoading) {
      return const Scaffold(
        body: Center(child: CircularProgressIndicator(color: AppTheme.primary)),
      );
    }

    return Scaffold(
      backgroundColor: AppTheme.surface,
      appBar: AppBar(
        title: Text(
          'Face ID Biometric Registry',
          style: GoogleFonts.plusJakartaSans(
              fontWeight: FontWeight.bold, fontSize: 16),
        ),
      ),
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 14),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                'InsightFace buffalo_l (512-D)',
                style: GoogleFonts.plusJakartaSans(
                  fontSize: 16,
                  fontWeight: FontWeight.bold,
                  color: AppTheme.onSurface,
                ),
              ),
              const SizedBox(height: 2),
              Text(
                '512-D embeddings extracted locally on this device and synced to backend',
                style:
                    GoogleFonts.inter(fontSize: 11, color: AppTheme.secondary),
              ),
              const SizedBox(height: 16),
              Expanded(
                child: ListView.separated(
                  itemCount: _students.length,
                  separatorBuilder: (_, __) => const SizedBox(height: 10),
                  itemBuilder: (context, index) {
                    final s = _students[index];
                    final isBusy = _enrollingStudentId == s.id;
                    return Container(
                      padding: const EdgeInsets.all(12),
                      decoration: BoxDecoration(
                        color: Colors.white,
                        borderRadius: BorderRadius.circular(16),
                        border: Border.all(
                            color: AppTheme.outlineVariant.withOpacity(0.3)),
                      ),
                      child: Row(
                        children: [
                          _buildAvatar(s.profilePictureUrl, s.initials),
                          const SizedBox(width: 12),
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  s.fullName,
                                  style: GoogleFonts.plusJakartaSans(
                                    fontSize: 13,
                                    fontWeight: FontWeight.bold,
                                    color: AppTheme.onSurface,
                                  ),
                                ),
                                Text(
                                  s.hasRegisteredFace
                                      ? 'InsightFace 512-D enrolled'
                                      : 'No 512-D face embeddings',
                                  style: GoogleFonts.inter(
                                    fontSize: 10,
                                    color: s.hasRegisteredFace
                                        ? AppTheme.secondary
                                        : AppTheme.warning,
                                    fontWeight: s.hasRegisteredFace
                                        ? FontWeight.normal
                                        : FontWeight.bold,
                                  ),
                                ),
                              ],
                            ),
                          ),
                          if (isBusy)
                            const SizedBox(
                              width: 22,
                              height: 22,
                              child: CircularProgressIndicator(
                                strokeWidth: 2,
                                color: AppTheme.primary,
                              ),
                            )
                          else if (s.hasRegisteredFace)
                            Row(
                              mainAxisSize: MainAxisSize.min,
                              children: [
                                Container(
                                  padding: const EdgeInsets.symmetric(
                                      horizontal: 8, vertical: 4),
                                  decoration: BoxDecoration(
                                    color: AppTheme.successBg,
                                    borderRadius: BorderRadius.circular(10),
                                  ),
                                  child: Text(
                                    'Registered',
                                    style: GoogleFonts.inter(
                                      fontSize: 10,
                                      fontWeight: FontWeight.bold,
                                      color: AppTheme.success,
                                    ),
                                  ),
                                ),
                                IconButton(
                                  tooltip: 'Add Angle',
                                  icon: const Icon(Icons.add_a_photo_outlined,
                                      size: 18, color: AppTheme.primary),
                                  onPressed: () => _enrollFace(s),
                                ),
                              ],
                            )
                          else
                            ElevatedButton(
                              onPressed: () => _enrollFace(s),
                              style: ElevatedButton.styleFrom(
                                padding: const EdgeInsets.symmetric(
                                    horizontal: 12, vertical: 8),
                              ),
                              child: const Text('+ Enroll Face',
                                  style: TextStyle(fontSize: 10)),
                            ),
                        ],
                      ),
                    );
                  },
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildAvatar(String? url, String initials) {
    if (url != null && url.isNotEmpty) {
      return ClipRRect(
        borderRadius: BorderRadius.circular(20),
        child: CachedNetworkImage(
          imageUrl: url,
          width: 40,
          height: 40,
          fit: BoxFit.cover,
          placeholder: (_, __) => CircleAvatar(
              backgroundColor: AppTheme.primaryFixed,
              child: Text(initials,
                  style: const TextStyle(color: AppTheme.primary))),
          errorWidget: (_, __, ___) => CircleAvatar(
              backgroundColor: AppTheme.primaryFixed,
              child: Text(initials,
                  style: const TextStyle(color: AppTheme.primary))),
        ),
      );
    }
    return CircleAvatar(
      radius: 20,
      backgroundColor: AppTheme.primaryFixed,
      child: Text(
        initials,
        style: GoogleFonts.plusJakartaSans(
            fontSize: 12,
            fontWeight: FontWeight.bold,
            color: AppTheme.primary),
      ),
    );
  }
}

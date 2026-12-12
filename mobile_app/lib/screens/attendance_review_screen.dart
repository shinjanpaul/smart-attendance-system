import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:cached_network_image/cached_network_image.dart';
import 'package:intl/intl.dart';
import '../constants/theme.dart';
import '../models/models.dart';
import '../services/api_service.dart';
import '../services/supabase_service.dart';

class AttendanceReviewScreen extends StatefulWidget {
  final int classId;
  final int? subjectId;
  final String subjectName;
  final String sessionSlot;
  final AttendanceDraftResult? draftResult;

  const AttendanceReviewScreen({
    super.key,
    this.classId = 1,
    this.subjectId,
    this.subjectName = 'Classroom Attendance',
    this.sessionSlot = 'SESSION_1',
    this.draftResult,
  });

  @override
  State<AttendanceReviewScreen> createState() => _AttendanceReviewScreenState();
}

class _AttendanceReviewScreenState extends State<AttendanceReviewScreen> {
  final _api = ApiService();
  final _supabase = SupabaseService();
  bool _isLoading = true;
  bool _isSubmitting = false;
  List<Map<String, dynamic>> _draftRecords = [];

  @override
  void initState() {
    super.initState();
    _loadDraft();
  }

  Future<void> _loadDraft() async {
    final draft = widget.draftResult;
    if (draft != null) {
      final confidenceByStudent = <int, double>{};
      for (final m in draft.matchDetails) {
        if (m.status == 'MATCHED' && m.studentId != null) {
          final prev = confidenceByStudent[m.studentId!] ?? 0.0;
          if (m.similarity > prev) {
            confidenceByStudent[m.studentId!] = m.similarity;
          }
        }
      }

      final records = <Map<String, dynamic>>[];
      for (final s in draft.presentStudents) {
        records.add({
          'student_id': s.id,
          'student_name': s.name,
          'roll_number': s.rollNumber ?? 'IT2026',
          'profile_picture_url': s.profilePictureUrl,
          'initials': s.initials,
          'status': 'PRESENT',
          'confidence': confidenceByStudent[s.id] ?? 0.90,
        });
      }
      for (final s in draft.absentStudents) {
        records.add({
          'student_id': s.id,
          'student_name': s.name,
          'roll_number': s.rollNumber ?? 'IT2026',
          'profile_picture_url': s.profilePictureUrl,
          'initials': s.initials,
          'status': 'ABSENT',
          'confidence': 0.0,
        });
      }

      if (mounted) {
        setState(() {
          _draftRecords = records;
          _isLoading = false;
        });
      }
      return;
    }

    List<UserProfile> students;
    try {
      students = await _api.getStudents(classId: widget.classId);
    } catch (_) {
      students = await _supabase.getStudents();
    }

    if (!mounted) return;
    setState(() {
      _draftRecords = students
          .map((s) => {
                'student_id': s.id,
                'student_name': s.fullName,
                'roll_number': s.rollNumber ?? 'IT2026',
                'profile_picture_url': s.profilePictureUrl,
                'initials': s.initials,
                'status': 'ABSENT',
                'confidence': 0.0,
              })
          .toList();
      _isLoading = false;
    });
  }

  void _toggleStatus(int index) {
    setState(() {
      final current = _draftRecords[index]['status'];
      _draftRecords[index]['status'] =
          current == 'PRESENT' ? 'ABSENT' : 'PRESENT';
    });
  }

  Future<void> _commitAttendance() async {
    setState(() => _isSubmitting = true);
    final todayStr = widget.draftResult?.date.isNotEmpty == true
        ? widget.draftResult!.date
        : DateFormat('yyyy-MM-dd').format(DateTime.now());

    final payloadRecords = _draftRecords
        .map((r) => {
              'student_id': r['student_id'],
              'status': r['status'],
              'confidence': r['confidence'] ?? 1.0,
            })
        .toList();

    var success = false;
    String errorNote = 'Failed to save attendance.';

    try {
      await _api.confirmAttendance(
        classId: widget.draftResult?.classId ?? widget.classId,
        subjectId: widget.draftResult?.subjectId ?? widget.subjectId,
        sessionSlot: widget.draftResult?.sessionSlot ?? widget.sessionSlot,
        date: todayStr,
        records: payloadRecords,
      );
      success = true;
    } catch (e) {
      errorNote = e.toString();
      // Fallback to direct Supabase upsert when running offline/without Django token
      if (!_api.isAuthenticated) {
        success = await _supabase.submitAttendance(
          classId: widget.classId,
          subjectId: widget.subjectId ?? 1,
          date: todayStr,
          records: _draftRecords,
        );
      }
    }

    if (!mounted) return;
    setState(() => _isSubmitting = false);

    if (success) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          backgroundColor: AppTheme.success,
          content: Row(
            children: [
              const Icon(Icons.check_circle, color: Colors.white, size: 20),
              const SizedBox(width: 8),
              Expanded(
                child: Text(
                  'Attendance confirmed (${widget.sessionSlot.replaceAll('_', ' ')})!',
                  style: GoogleFonts.inter(fontWeight: FontWeight.bold),
                ),
              ),
            ],
          ),
        ),
      );
      if (Navigator.canPop(context)) {
        Navigator.pop(context);
      }
    } else {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          backgroundColor: AppTheme.error,
          content: Text(errorNote),
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    if (_isLoading) {
      return const Scaffold(
        body: Center(child: CircularProgressIndicator(color: AppTheme.primary)),
      );
    }

    final presentCount =
        _draftRecords.where((r) => r['status'] == 'PRESENT').length;
    final totalCount = _draftRecords.length;
    final draft = widget.draftResult;

    return Scaffold(
      backgroundColor: AppTheme.surface,
      appBar: AppBar(
        title: Text(
          'Review Attendance Draft',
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
              Container(
                padding: const EdgeInsets.all(16),
                decoration: BoxDecoration(
                  color: Colors.white,
                  borderRadius: BorderRadius.circular(20),
                  border: Border.all(
                      color: AppTheme.outlineVariant.withOpacity(0.3)),
                ),
                child: Column(
                  children: [
                    Row(
                      mainAxisAlignment: MainAxisAlignment.spaceBetween,
                      children: [
                        Expanded(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text(
                                widget.subjectName,
                                maxLines: 1,
                                overflow: TextOverflow.ellipsis,
                                style: GoogleFonts.plusJakartaSans(
                                  fontSize: 14,
                                  fontWeight: FontWeight.bold,
                                  color: AppTheme.onSurface,
                                ),
                              ),
                              const SizedBox(height: 2),
                              Text(
                                '${DateFormat('MMM d, yyyy').format(DateTime.now())} • ${widget.sessionSlot.replaceAll('_', ' ')}',
                                style: GoogleFonts.inter(
                                    fontSize: 11, color: AppTheme.secondary),
                              ),
                            ],
                          ),
                        ),
                        const SizedBox(width: 8),
                        Container(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 10, vertical: 4),
                          decoration: BoxDecoration(
                            color: AppTheme.primary.withOpacity(0.1),
                            borderRadius: BorderRadius.circular(12),
                          ),
                          child: Text(
                            '$presentCount / $totalCount Present',
                            style: GoogleFonts.plusJakartaSans(
                              fontSize: 12,
                              fontWeight: FontWeight.bold,
                              color: AppTheme.primary,
                            ),
                          ),
                        ),
                      ],
                    ),
                    if (draft != null) ...[
                      const SizedBox(height: 12),
                      Row(
                        mainAxisAlignment: MainAxisAlignment.spaceAround,
                        children: [
                          _statChip('Photos', '${draft.totalPhotosProcessed}'),
                          _statChip('Faces', '${draft.totalFacesDetected}'),
                          _statChip('Matched', '${draft.presentCount}',
                              color: AppTheme.success),
                          _statChip(
                              'Rejected',
                              '${draft.unmatchedFacesCount}',
                              color: draft.unmatchedFacesCount > 0
                                  ? AppTheme.warning
                                  : AppTheme.secondary),
                        ],
                      ),
                    ],
                  ],
                ),
              ),
              const SizedBox(height: 12),
              Text(
                'Tap status pill to manually override any student',
                style:
                    GoogleFonts.inter(fontSize: 11, color: AppTheme.secondary),
              ),
              const SizedBox(height: 10),
              Expanded(
                child: ListView.separated(
                  itemCount: _draftRecords.length,
                  separatorBuilder: (_, __) => const SizedBox(height: 10),
                  itemBuilder: (context, index) {
                    final item = _draftRecords[index];
                    final isPresent = item['status'] == 'PRESENT';
                    final confPct =
                        (((item['confidence'] as num?)?.toDouble() ?? 0.0) *
                                100)
                            .round();

                    return Container(
                      padding: const EdgeInsets.all(12),
                      decoration: BoxDecoration(
                        color: Colors.white,
                        borderRadius: BorderRadius.circular(16),
                        border: Border.all(
                          color: isPresent
                              ? AppTheme.success.withOpacity(0.3)
                              : AppTheme.error.withOpacity(0.3),
                          width: 1.5,
                        ),
                      ),
                      child: Row(
                        children: [
                          _buildAvatar(
                              item['profile_picture_url'], item['initials']),
                          const SizedBox(width: 12),
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  item['student_name'],
                                  style: GoogleFonts.plusJakartaSans(
                                    fontSize: 13,
                                    fontWeight: FontWeight.bold,
                                    color: AppTheme.onSurface,
                                  ),
                                ),
                                Text(
                                  confPct > 0
                                      ? 'Roll: ${item['roll_number']} • $confPct% cosine similarity'
                                      : 'Roll: ${item['roll_number']} • Not matched',
                                  style: GoogleFonts.inter(
                                      fontSize: 10, color: AppTheme.secondary),
                                ),
                              ],
                            ),
                          ),
                          GestureDetector(
                            onTap: () => _toggleStatus(index),
                            child: AnimatedContainer(
                              duration: const Duration(milliseconds: 200),
                              padding: const EdgeInsets.symmetric(
                                  horizontal: 12, vertical: 6),
                              decoration: BoxDecoration(
                                color: isPresent
                                    ? AppTheme.successBg
                                    : AppTheme.errorBg,
                                borderRadius: BorderRadius.circular(12),
                              ),
                              child: Text(
                                item['status'],
                                style: GoogleFonts.inter(
                                  fontSize: 11,
                                  fontWeight: FontWeight.bold,
                                  color: isPresent
                                      ? AppTheme.success
                                      : AppTheme.error,
                                ),
                              ),
                            ),
                          ),
                        ],
                      ),
                    );
                  },
                ),
              ),
              const SizedBox(height: 12),
              SizedBox(
                width: double.infinity,
                height: 52,
                child: ElevatedButton(
                  onPressed: _isSubmitting ? null : _commitAttendance,
                  style: ElevatedButton.styleFrom(
                      backgroundColor: AppTheme.success),
                  child: _isSubmitting
                      ? const Row(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            SizedBox(
                              width: 18,
                              height: 18,
                              child: CircularProgressIndicator(
                                  color: Colors.white, strokeWidth: 2),
                            ),
                            SizedBox(width: 10),
                            Text('Saving Attendance...'),
                          ],
                        )
                      : const Row(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            Icon(Icons.cloud_upload_outlined, size: 18),
                            SizedBox(width: 8),
                            Text('Confirm & Save Attendance'),
                          ],
                        ),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _statChip(String label, String value, {Color color = AppTheme.onSurface}) {
    return Column(
      children: [
        Text(
          value,
          style: GoogleFonts.plusJakartaSans(
            fontSize: 14,
            fontWeight: FontWeight.bold,
            color: color,
          ),
        ),
        Text(
          label,
          style: GoogleFonts.inter(fontSize: 10, color: AppTheme.secondary),
        ),
      ],
    );
  }

  Widget _buildAvatar(String? url, String initials) {
    if (url != null && url.isNotEmpty) {
      return ClipRRect(
        borderRadius: BorderRadius.circular(18),
        child: CachedNetworkImage(
          imageUrl: url,
          width: 36,
          height: 36,
          fit: BoxFit.cover,
          placeholder: (_, __) => CircleAvatar(
              radius: 18,
              backgroundColor: AppTheme.primaryFixed,
              child: Text(initials,
                  style: const TextStyle(
                      fontSize: 11, color: AppTheme.primary))),
          errorWidget: (_, __, ___) => CircleAvatar(
              radius: 18,
              backgroundColor: AppTheme.primaryFixed,
              child: Text(initials,
                  style: const TextStyle(
                      fontSize: 11, color: AppTheme.primary))),
        ),
      );
    }
    return CircleAvatar(
      radius: 18,
      backgroundColor: AppTheme.primaryFixed,
      child: Text(
        initials,
        style: GoogleFonts.plusJakartaSans(
            fontSize: 11,
            fontWeight: FontWeight.bold,
            color: AppTheme.primary),
      ),
    );
  }
}

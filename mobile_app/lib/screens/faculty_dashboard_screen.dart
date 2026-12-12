import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import '../constants/theme.dart';
import '../models/models.dart';
import '../services/api_service.dart';
import '../services/insightface_service.dart';
import '../services/supabase_service.dart';
import 'camera_scan_screen.dart';
import 'attendance_review_screen.dart';
import 'face_registry_screen.dart';
import 'login_screen.dart';

class FacultyDashboardScreen extends StatefulWidget {
  final UserProfile teacher;

  const FacultyDashboardScreen({super.key, required this.teacher});

  @override
  State<FacultyDashboardScreen> createState() => _FacultyDashboardScreenState();
}

class _FacultyDashboardScreenState extends State<FacultyDashboardScreen> {
  final _api = ApiService();
  final _supabase = SupabaseService();
  int _currentIndex = 0;

  List<StudentClass> _classes = [];
  List<Subject> _subjects = [];
  int _selectedClassId = 1;
  int? _selectedSubjectId;
  String _sessionSlot = 'SESSION_1';
  int _enrolledStudentCount = 0;
  int _registeredFaceCount = 0;

  static const List<String> _sessionSlots = [
    'SESSION_1',
    'SESSION_2',
    'SESSION_3',
    'SESSION_4',
  ];

  @override
  void initState() {
    super.initState();
    _loadAcademicScope();
  }

  Future<void> _loadAcademicScope() async {
    try {
      final classes = await _api.getClasses();
      final subjects = await _api.getSubjects();
      final students = await _api.getStudents(
          classId: classes.isNotEmpty ? classes.first.id : 1);

      if (!mounted) return;
      setState(() {
        _classes = classes;
        if (classes.isNotEmpty) {
          _selectedClassId = classes.first.id;
        }
        _subjects = subjects;
        final matchingSubs =
            subjects.where((s) => s.studentClassId == _selectedClassId).toList();
        _selectedSubjectId = matchingSubs.isNotEmpty
            ? matchingSubs.first.id
            : (subjects.isNotEmpty ? subjects.first.id : null);
        _enrolledStudentCount = students.length;
        _registeredFaceCount =
            students.where((s) => s.hasRegisteredFace).length;
      });
    } catch (_) {
      final fallback = await _supabase.getStudents();
      if (!mounted) return;
      setState(() {
        _enrolledStudentCount = fallback.length;
        _registeredFaceCount =
            fallback.where((s) => s.hasRegisteredFace).length;
      });
    }
  }

  Future<void> _onClassChanged(int classId) async {
    setState(() {
      _selectedClassId = classId;
      final subs =
          _subjects.where((s) => s.studentClassId == classId).toList();
      _selectedSubjectId = subs.isNotEmpty ? subs.first.id : null;
    });
    try {
      final students = await _api.getStudents(classId: classId);
      if (!mounted) return;
      setState(() {
        _enrolledStudentCount = students.length;
        _registeredFaceCount =
            students.where((s) => s.hasRegisteredFace).length;
      });
    } catch (_) {}
  }

  String get _activeSubjectLabel {
    if (_selectedSubjectId != null) {
      for (final s in _subjects) {
        if (s.id == _selectedSubjectId) {
          return s.code.isNotEmpty ? '${s.name} (${s.code})' : s.name;
        }
      }
    }
    return _getSubjectForTeacher(widget.teacher.username);
  }

  String get _activeClassLabel {
    for (final c in _classes) {
      if (c.id == _selectedClassId) return c.name;
    }
    return 'B.Tech IT 4th Yr - Sec A';
  }

  @override
  Widget build(BuildContext context) {
    final screens = [
      _buildDashboardHome(),
      CameraScanScreen(
        classId: _selectedClassId,
        subjectId: _selectedSubjectId,
        subjectName: _activeSubjectLabel,
        className: _activeClassLabel,
        sessionSlot: _sessionSlot,
      ),
      AttendanceReviewScreen(
        classId: _selectedClassId,
        subjectId: _selectedSubjectId,
        subjectName: _activeSubjectLabel,
        sessionSlot: _sessionSlot,
      ),
      FaceRegistryScreen(classId: _selectedClassId),
    ];

    return Scaffold(
      backgroundColor: AppTheme.surface,
      appBar: AppBar(
        title: Row(
          children: [
            Container(
              padding: const EdgeInsets.all(6),
              decoration: BoxDecoration(
                color: AppTheme.primary,
                borderRadius: BorderRadius.circular(10),
              ),
              child: const Icon(Icons.school, color: Colors.white, size: 18),
            ),
            const SizedBox(width: 8),
            Text('Faculty Portal',
                style: GoogleFonts.plusJakartaSans(
                    fontWeight: FontWeight.bold, fontSize: 16)),
          ],
        ),
        actions: [
          IconButton(
            icon: const Icon(Icons.logout_rounded, size: 20),
            onPressed: () async {
              await _api.logout();
              if (!context.mounted) return;
              Navigator.pushReplacement(
                context,
                MaterialPageRoute(builder: (_) => const LoginScreen()),
              );
            },
          ),
        ],
      ),
      body: screens[_currentIndex],
      bottomNavigationBar: Container(
        decoration: BoxDecoration(
          color: Colors.white,
          boxShadow: [
            BoxShadow(
                color: Colors.black.withOpacity(0.04),
                blurRadius: 12,
                offset: const Offset(0, -2)),
          ],
        ),
        child: BottomNavigationBar(
          currentIndex: _currentIndex,
          onTap: (idx) => setState(() => _currentIndex = idx),
          type: BottomNavigationBarType.fixed,
          backgroundColor: Colors.white,
          selectedItemColor: AppTheme.primary,
          unselectedItemColor: AppTheme.secondary,
          selectedLabelStyle: GoogleFonts.plusJakartaSans(
              fontSize: 10, fontWeight: FontWeight.bold),
          unselectedLabelStyle: GoogleFonts.inter(fontSize: 10),
          items: const [
            BottomNavigationBarItem(
                icon: Icon(Icons.dashboard_outlined),
                activeIcon: Icon(Icons.dashboard),
                label: 'Dashboard'),
            BottomNavigationBarItem(
                icon: Icon(Icons.center_focus_strong_outlined),
                activeIcon: Icon(Icons.center_focus_strong),
                label: 'Scan'),
            BottomNavigationBarItem(
                icon: Icon(Icons.fact_check_outlined),
                activeIcon: Icon(Icons.fact_check),
                label: 'Review'),
            BottomNavigationBarItem(
                icon: Icon(Icons.person_search_outlined),
                activeIcon: Icon(Icons.person_search),
                label: 'Face ID'),
          ],
        ),
      ),
    );
  }

  Widget _buildDashboardHome() {
    final classSubjects = _subjects
        .where((s) => s.studentClassId == _selectedClassId)
        .toList();
    final facePct = _enrolledStudentCount > 0
        ? ((_registeredFaceCount / _enrolledStudentCount) * 100).round()
        : 0;

    return SingleChildScrollView(
      padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // Faculty Profile Header
          Container(
            padding: const EdgeInsets.all(16),
            decoration: BoxDecoration(
              color: Colors.white,
              borderRadius: BorderRadius.circular(20),
              border: Border.all(
                  color: AppTheme.outlineVariant.withOpacity(0.3)),
            ),
            child: Row(
              children: [
                CircleAvatar(
                  radius: 22,
                  backgroundColor: AppTheme.primaryFixed,
                  child: Text(
                    widget.teacher.initials,
                    style: GoogleFonts.plusJakartaSans(
                        fontSize: 14,
                        fontWeight: FontWeight.bold,
                        color: AppTheme.primary),
                  ),
                ),
                const SizedBox(width: 14),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        'Prof. ${widget.teacher.fullName}',
                        style: GoogleFonts.plusJakartaSans(
                            fontSize: 16,
                            fontWeight: FontWeight.bold,
                            color: AppTheme.onSurface),
                      ),
                      const SizedBox(height: 2),
                      Text(
                        widget.teacher.department,
                        style: GoogleFonts.inter(
                            fontSize: 11, color: AppTheme.secondary),
                      ),
                    ],
                  ),
                ),
                Container(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                  decoration: BoxDecoration(
                      color: AppTheme.successBg,
                      borderRadius: BorderRadius.circular(10)),
                  child: Text(
                    InsightFaceService().activeProvidersLabel,
                    style: GoogleFonts.inter(
                        fontSize: 10,
                        fontWeight: FontWeight.bold,
                        color: AppTheme.success),
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(height: 16),

          // Active Class / Subject / Session Slot Card
          Container(
            padding: const EdgeInsets.all(20),
            decoration: BoxDecoration(
              gradient: const LinearGradient(
                colors: [AppTheme.primary, AppTheme.primaryContainer],
                begin: Alignment.topLeft,
                end: Alignment.bottomRight,
              ),
              borderRadius: BorderRadius.circular(24),
              boxShadow: [
                BoxShadow(
                    color: AppTheme.primary.withOpacity(0.25),
                    blurRadius: 16,
                    offset: const Offset(0, 8)),
              ],
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    Container(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 8, vertical: 3),
                      decoration: BoxDecoration(
                          color: Colors.white.withOpacity(0.2),
                          borderRadius: BorderRadius.circular(10)),
                      child: Text('Active Session • $_sessionSlot',
                          style: GoogleFonts.inter(
                              color: Colors.white,
                              fontSize: 10,
                              fontWeight: FontWeight.bold)),
                    ),
                    const Icon(Icons.memory_rounded,
                        color: Colors.white, size: 18),
                  ],
                ),
                const SizedBox(height: 12),
                Text(
                  _activeSubjectLabel,
                  style: GoogleFonts.plusJakartaSans(
                      fontSize: 17,
                      fontWeight: FontWeight.bold,
                      color: Colors.white),
                ),
                const SizedBox(height: 4),
                Text(
                  _activeClassLabel,
                  style: GoogleFonts.inter(
                      fontSize: 12, color: Colors.white.withOpacity(0.85)),
                ),
                const SizedBox(height: 14),
                const Divider(color: Colors.white24, height: 1),
                const SizedBox(height: 12),
                Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    Text('$_enrolledStudentCount Enrolled Students',
                        style: GoogleFonts.inter(
                            fontSize: 11, color: Colors.white70)),
                    Text(
                      '$facePct% 512-D Enrolled ($_registeredFaceCount/$_enrolledStudentCount)',
                      style: GoogleFonts.inter(
                          fontSize: 11,
                          fontWeight: FontWeight.bold,
                          color: const Color(0xFF6EE7B7)),
                    ),
                  ],
                ),
              ],
            ),
          ),
          const SizedBox(height: 16),

          // Class, Subject & Slot Pickers
          Container(
            padding: const EdgeInsets.all(14),
            decoration: BoxDecoration(
              color: Colors.white,
              borderRadius: BorderRadius.circular(18),
              border: Border.all(
                  color: AppTheme.outlineVariant.withOpacity(0.3)),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('Session Configuration',
                    style: GoogleFonts.plusJakartaSans(
                        fontSize: 12,
                        fontWeight: FontWeight.bold,
                        color: AppTheme.onSurface)),
                const SizedBox(height: 10),
                if (_classes.isNotEmpty)
                  DropdownButtonFormField<int>(
                    value: _classes.any((c) => c.id == _selectedClassId)
                        ? _selectedClassId
                        : _classes.first.id,
                    decoration: const InputDecoration(
                      labelText: 'Class / Section',
                      border: OutlineInputBorder(),
                      isDense: true,
                    ),
                    items: _classes
                        .map((c) => DropdownMenuItem(
                              value: c.id,
                              child: Text(c.name,
                                  overflow: TextOverflow.ellipsis,
                                  style: const TextStyle(fontSize: 12)),
                            ))
                        .toList(),
                    onChanged: (v) {
                      if (v != null) _onClassChanged(v);
                    },
                  ),
                if (classSubjects.isNotEmpty) ...[
                  const SizedBox(height: 10),
                  DropdownButtonFormField<int>(
                    value: classSubjects.any((s) => s.id == _selectedSubjectId)
                        ? _selectedSubjectId
                        : classSubjects.first.id,
                    decoration: const InputDecoration(
                      labelText: 'Subject',
                      border: OutlineInputBorder(),
                      isDense: true,
                    ),
                    items: classSubjects
                        .map((s) => DropdownMenuItem(
                              value: s.id,
                              child: Text(
                                s.code.isNotEmpty
                                    ? '${s.name} (${s.code})'
                                    : s.name,
                                overflow: TextOverflow.ellipsis,
                                style: const TextStyle(fontSize: 12),
                              ),
                            ))
                        .toList(),
                    onChanged: (v) => setState(() => _selectedSubjectId = v),
                  ),
                ],
                const SizedBox(height: 10),
                Wrap(
                  spacing: 8,
                  children: _sessionSlots.map((slot) {
                    final active = _sessionSlot == slot;
                    return ChoiceChip(
                      label: Text(slot.replaceAll('_', ' '),
                          style: TextStyle(
                              fontSize: 11,
                              fontWeight: FontWeight.bold,
                              color:
                                  active ? Colors.white : AppTheme.onSurface)),
                      selected: active,
                      selectedColor: AppTheme.primary,
                      onSelected: (_) => setState(() => _sessionSlot = slot),
                    );
                  }).toList(),
                ),
              ],
            ),
          ),
          const SizedBox(height: 18),

          // Big Call-to-Action: Start Multi-Angle Camera Scan
          GestureDetector(
            onTap: () => setState(() => _currentIndex = 1),
            child: Container(
              padding: const EdgeInsets.all(20),
              decoration: BoxDecoration(
                color: Colors.white,
                borderRadius: BorderRadius.circular(20),
                border: Border.all(
                    color: AppTheme.primary.withOpacity(0.3), width: 1.5),
                boxShadow: [
                  BoxShadow(
                      color: AppTheme.primary.withOpacity(0.08),
                      blurRadius: 12,
                      offset: const Offset(0, 4)),
                ],
              ),
              child: Row(
                children: [
                  Container(
                    width: 52,
                    height: 52,
                    decoration: BoxDecoration(
                      color: AppTheme.primary,
                      borderRadius: BorderRadius.circular(16),
                    ),
                    child: const Icon(Icons.center_focus_strong,
                        color: Colors.white, size: 26),
                  ),
                  const SizedBox(width: 14),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text('Start Classroom Attendance Scan',
                            style: GoogleFonts.plusJakartaSans(
                                fontSize: 14,
                                fontWeight: FontWeight.bold,
                                color: AppTheme.onSurface)),
                        const SizedBox(height: 2),
                        Text(
                            'Runs buffalo_l 512-D AI directly on this phone',
                            style: GoogleFonts.inter(
                                fontSize: 11, color: AppTheme.secondary)),
                      ],
                    ),
                  ),
                  const Icon(Icons.arrow_forward_ios_rounded,
                      color: AppTheme.primary, size: 16),
                ],
              ),
            ),
          ),
          const SizedBox(height: 16),

          // Quick Links: Review Draft & Face ID
          Row(
            children: [
              Expanded(
                child: _buildQuickActionCard(
                  title: 'Review Roster',
                  subtitle: 'Manual override',
                  icon: Icons.fact_check_outlined,
                  onTap: () => setState(() => _currentIndex = 2),
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: _buildQuickActionCard(
                  title: 'Face ID Matrix',
                  subtitle: '512-D Enrollment',
                  icon: Icons.person_search_outlined,
                  onTap: () => setState(() => _currentIndex = 3),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _buildQuickActionCard({
    required String title,
    required String subtitle,
    required IconData icon,
    required VoidCallback onTap,
  }) {
    return GestureDetector(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.all(16),
        decoration: BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.circular(18),
          border: Border.all(
              color: AppTheme.outlineVariant.withOpacity(0.3)),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Icon(icon, color: AppTheme.primary, size: 22),
            const SizedBox(height: 10),
            Text(title,
                style: GoogleFonts.plusJakartaSans(
                    fontSize: 12,
                    fontWeight: FontWeight.bold,
                    color: AppTheme.onSurface)),
            const SizedBox(height: 2),
            Text(subtitle,
                style: GoogleFonts.inter(
                    fontSize: 10, color: AppTheme.secondary)),
          ],
        ),
      ),
    );
  }

  String _getSubjectForTeacher(String username) {
    if (username.contains('rituparna')) {
      return 'Machine Learning & Pattern Recognition (IT802)';
    }
    if (username.contains('sudipta')) {
      return 'Cloud Computing & Distributed Systems (IT801)';
    }
    if (username.contains('ananya')) {
      return 'Cyber & Information Security (IT803)';
    }
    if (username.contains('rajesh')) {
      return 'Deep Learning & Vision (AD401)';
    }
    return 'Computer Networks (CS601)';
  }
}

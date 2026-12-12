import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';
import 'package:cached_network_image/cached_network_image.dart';
import 'package:image_picker/image_picker.dart';
import '../constants/theme.dart';
import '../models/models.dart';
import '../services/api_service.dart';
import '../services/insightface_service.dart';
import '../services/supabase_service.dart';
import 'student_dashboard_screen.dart';
import 'faculty_dashboard_screen.dart';

class LoginScreen extends StatefulWidget {
  const LoginScreen({super.key});

  @override
  State<LoginScreen> createState() => _LoginScreenState();
}

class _LoginScreenState extends State<LoginScreen> {
  final _supabase = SupabaseService();
  final _api = ApiService();
  final _insightFace = InsightFaceService();
  final _picker = ImagePicker();

  String _selectedRole = 'teacher';
  List<UserProfile> _teachers = [];
  List<UserProfile> _students = [];
  UserProfile? _selectedTeacher;
  UserProfile? _selectedStudent;
  final TextEditingController _passwordController = TextEditingController();
  bool _obscurePassword = true;
  bool _isLoading = false;
  bool _isAuthenticating = false;
  String? _errorMessage;
  String? _statusMessage;

  @override
  void initState() {
    super.initState();
    _loadProfiles();
  }

  @override
  void dispose() {
    _passwordController.dispose();
    super.dispose();
  }

  Future<void> _loadProfiles() async {
    setState(() => _isLoading = true);
    final t = await _supabase.getTeachers();
    final s = await _supabase.getStudents();
    if (!mounted) return;
    setState(() {
      _teachers = t;
      _students = s;
      _selectedTeacher = t.isNotEmpty ? t.first : null;
      _selectedStudent = s.isNotEmpty
          ? s.firstWhere(
              (st) => st.username.toLowerCase().contains('ayush'),
              orElse: () => s.first,
            )
          : null;
      _isLoading = false;
    });
  }

  Future<void> _handleLogin() async {
    setState(() {
      _errorMessage = null;
      _statusMessage = null;
    });

    if (_selectedRole == 'student') {
      if (_selectedStudent == null) {
        setState(() => _errorMessage = 'Please select a student profile.');
        return;
      }
      Navigator.pushReplacement(
        context,
        MaterialPageRoute(
          builder: (_) => StudentDashboardScreen(student: _selectedStudent!),
        ),
      );
      return;
    }

    if (_selectedTeacher == null) {
      setState(() => _errorMessage = 'Please select a faculty profile.');
      return;
    }

    final password = _passwordController.text;
    if (password.trim().isEmpty) {
      setState(() {
        _errorMessage = 'Enter your faculty password to connect to Django API.';
      });
      return;
    }

    setState(() {
      _isAuthenticating = true;
      _statusMessage = 'Authenticating with VeriFace backend...';
    });

    try {
      final user = await _api.login(
        username: _selectedTeacher!.username,
        password: password,
      );
      if (!mounted) return;
      Navigator.pushReplacement(
        context,
        MaterialPageRoute(
          builder: (_) => FacultyDashboardScreen(teacher: user),
        ),
      );
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _errorMessage = e.toString();
      });
    } finally {
      if (mounted) {
        setState(() {
          _isAuthenticating = false;
          _statusMessage = null;
        });
      }
    }
  }

  Future<void> _handleStudentBiometricLogin(ImageSource source) async {
    if (_selectedStudent == null) {
      setState(() => _errorMessage = 'Please select a student profile first.');
      return;
    }

    setState(() {
      _errorMessage = null;
      _statusMessage = null;
    });

    try {
      final photo = await _picker.pickImage(
        source: source,
        preferredCameraDevice: CameraDevice.front,
        imageQuality: 90,
      );
      if (photo == null || !mounted) return;

      setState(() {
        _isAuthenticating = true;
        _statusMessage =
            'Running InsightFace buffalo_l (512-D) on your device...';
      });

      final faces = await _insightFace.analyzeImageFile(
        photo.path,
        fastMode: true,
        strictQuality: false,
      );
      if (!mounted) return;

      if (faces.isEmpty) {
        setState(() {
          _isAuthenticating = false;
          _statusMessage = null;
          _errorMessage = 'No clear face detected. Please try again.';
        });
        return;
      }

      // Pick largest face in selfie
      faces.sort((a, b) {
        final areaA = a.faceWidth * a.faceHeight;
        final areaB = b.faceWidth * b.faceHeight;
        return areaB.compareTo(areaA);
      });

      setState(() {
        _statusMessage = 'Verifying 512-D embedding with backend...';
      });

      final authedStudent = await _api.studentBiometricLogin(
        username: _selectedStudent!.username,
        rollNumber: _selectedStudent!.rollNumber,
        embedding: faces.first.embedding,
      );
      if (!mounted) return;

      Navigator.pushReplacement(
        context,
        MaterialPageRoute(
          builder: (_) => StudentDashboardScreen(student: authedStudent),
        ),
      );
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _errorMessage = 'Biometric login failed: $e';
      });
    } finally {
      if (mounted) {
        setState(() {
          _isAuthenticating = false;
          _statusMessage = null;
        });
      }
    }
  }

  Future<void> _showServerConfigDialog() async {
    final ctrl = TextEditingController(text: _api.baseUrl);
    await showDialog<void>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text(
          'Backend API & AI Engine',
          style: GoogleFonts.plusJakartaSans(
              fontWeight: FontWeight.bold, fontSize: 16),
        ),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              'On-Device AI: InsightFace buffalo_l (${_insightFace.activeProvidersLabel})',
              style: GoogleFonts.inter(
                fontSize: 11,
                fontWeight: FontWeight.w600,
                color: AppTheme.success,
              ),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: ctrl,
              decoration: const InputDecoration(
                labelText: 'Django API Base URL',
                hintText: 'https://veriface-backend-0408.onrender.com/api',
                border: OutlineInputBorder(),
              ),
            ),
            const SizedBox(height: 8),
            Text(
              'Use Render URL for cloud, or http://YOUR_PC_IP:8000/api on the same Wi-Fi.',
              style: GoogleFonts.inter(fontSize: 10, color: AppTheme.secondary),
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () async {
              await _api.resetBaseUrl();
              if (ctx.mounted) Navigator.pop(ctx);
              if (mounted) setState(() {});
            },
            child: const Text('Reset Default'),
          ),
          ElevatedButton(
            onPressed: () async {
              await _api.setBaseUrl(ctrl.text);
              if (ctx.mounted) Navigator.pop(ctx);
              if (mounted) setState(() {});
            },
            child: const Text('Save URL'),
          ),
        ],
      ),
    );
    ctrl.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: SafeArea(
        child: _isLoading
            ? const Center(
                child: CircularProgressIndicator(color: AppTheme.primary))
            : SingleChildScrollView(
                padding:
                    const EdgeInsets.symmetric(horizontal: 24, vertical: 16),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.center,
                  children: [
                    Align(
                      alignment: Alignment.centerRight,
                      child: IconButton(
                        tooltip: 'Backend Server Settings',
                        icon: const Icon(Icons.settings_outlined,
                            color: AppTheme.secondary),
                        onPressed: _showServerConfigDialog,
                      ),
                    ),
                    Container(
                      width: 56,
                      height: 56,
                      decoration: BoxDecoration(
                        color: AppTheme.primary,
                        borderRadius: BorderRadius.circular(18),
                        boxShadow: [
                          BoxShadow(
                            color: AppTheme.primary.withOpacity(0.3),
                            blurRadius: 16,
                            offset: const Offset(0, 8),
                          ),
                        ],
                      ),
                      child: const Icon(Icons.fingerprint_rounded,
                          color: Colors.white, size: 32),
                    ),
                    const SizedBox(height: 16),
                    Text(
                      'VeriFace AI',
                      style: GoogleFonts.plusJakartaSans(
                        fontSize: 24,
                        fontWeight: FontWeight.bold,
                        color: AppTheme.onSurface,
                      ),
                    ),
                    const SizedBox(height: 4),
                    Text(
                      'On-Device InsightFace buffalo_l (512-D)',
                      style: GoogleFonts.inter(
                        fontSize: 12,
                        color: AppTheme.secondary,
                      ),
                    ),
                    const SizedBox(height: 24),

                    // Role Switcher Pill
                    Container(
                      padding: const EdgeInsets.all(4),
                      decoration: BoxDecoration(
                        color: AppTheme.surfaceContainerLow,
                        borderRadius: BorderRadius.circular(16),
                        border: Border.all(
                            color: AppTheme.outlineVariant.withOpacity(0.3)),
                      ),
                      child: Row(
                        children: [
                          Expanded(
                            child: _buildRoleButton('teacher',
                                'Faculty Portal', Icons.school_outlined),
                          ),
                          Expanded(
                            child: _buildRoleButton('student',
                                'Student Portal', Icons.person_outline),
                          ),
                        ],
                      ),
                    ),
                    const SizedBox(height: 20),

                    if (_errorMessage != null)
                      Container(
                        padding: const EdgeInsets.all(12),
                        margin: const EdgeInsets.only(bottom: 14),
                        decoration: BoxDecoration(
                          color: AppTheme.errorBg,
                          borderRadius: BorderRadius.circular(12),
                          border: Border.all(
                              color: AppTheme.error.withOpacity(0.2)),
                        ),
                        child: Row(
                          children: [
                            const Icon(Icons.error_outline,
                                color: AppTheme.error, size: 18),
                            const SizedBox(width: 8),
                            Expanded(
                              child: Text(
                                _errorMessage!,
                                style: GoogleFonts.inter(
                                  fontSize: 12,
                                  color: AppTheme.error,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                            ),
                          ],
                        ),
                      ),

                    if (_statusMessage != null)
                      Container(
                        padding: const EdgeInsets.all(12),
                        margin: const EdgeInsets.only(bottom: 14),
                        decoration: BoxDecoration(
                          color: AppTheme.surfaceContainerLow,
                          borderRadius: BorderRadius.circular(12),
                        ),
                        child: Row(
                          children: [
                            const SizedBox(
                              width: 16,
                              height: 16,
                              child: CircularProgressIndicator(
                                strokeWidth: 2,
                                color: AppTheme.primary,
                              ),
                            ),
                            const SizedBox(width: 10),
                            Expanded(
                              child: Text(
                                _statusMessage!,
                                style: GoogleFonts.inter(
                                  fontSize: 12,
                                  color: AppTheme.primary,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                            ),
                          ],
                        ),
                      ),

                    if (_selectedRole == 'student')
                      _buildStudentLogin()
                    else
                      _buildTeacherLogin(),

                    const SizedBox(height: 20),

                    if (_selectedRole == 'student') ...[
                      Row(
                        children: [
                          Expanded(
                            child: SizedBox(
                              height: 50,
                              child: OutlinedButton.icon(
                                onPressed: _isAuthenticating
                                    ? null
                                    : () => _handleStudentBiometricLogin(
                                        ImageSource.camera),
                                icon: const Icon(Icons.face_retouching_natural,
                                    size: 18, color: AppTheme.primary),
                                label: Text(
                                  'Face ID Selfie',
                                  style: GoogleFonts.plusJakartaSans(
                                      fontSize: 12,
                                      fontWeight: FontWeight.bold,
                                      color: AppTheme.primary),
                                ),
                                style: OutlinedButton.styleFrom(
                                  side: const BorderSide(
                                      color: AppTheme.primary, width: 1.5),
                                  shape: RoundedRectangleBorder(
                                      borderRadius: BorderRadius.circular(16)),
                                ),
                              ),
                            ),
                          ),
                          const SizedBox(width: 10),
                          Expanded(
                            child: SizedBox(
                              height: 50,
                              child: OutlinedButton.icon(
                                onPressed: _isAuthenticating
                                    ? null
                                    : () => _handleStudentBiometricLogin(
                                        ImageSource.gallery),
                                icon: const Icon(Icons.photo_library_outlined,
                                    size: 18, color: AppTheme.primary),
                                label: Text(
                                  'Face Gallery',
                                  style: GoogleFonts.plusJakartaSans(
                                      fontSize: 12,
                                      fontWeight: FontWeight.bold,
                                      color: AppTheme.primary),
                                ),
                                style: OutlinedButton.styleFrom(
                                  side: const BorderSide(
                                      color: AppTheme.primary, width: 1.5),
                                  shape: RoundedRectangleBorder(
                                      borderRadius: BorderRadius.circular(16)),
                                ),
                              ),
                            ),
                          ),
                        ],
                      ),
                      const SizedBox(height: 10),
                    ],

                    SizedBox(
                      width: double.infinity,
                      height: 52,
                      child: ElevatedButton(
                        onPressed: _isAuthenticating ? null : _handleLogin,
                        child: _isAuthenticating
                            ? const SizedBox(
                                width: 20,
                                height: 20,
                                child: CircularProgressIndicator(
                                    color: Colors.white, strokeWidth: 2),
                              )
                            : Row(
                                mainAxisAlignment: MainAxisAlignment.center,
                                children: [
                                  Text(_selectedRole == 'student'
                                      ? 'Enter Student Portal'
                                      : 'Login to Faculty Portal'),
                                  const SizedBox(width: 8),
                                  Icon(
                                    _selectedRole == 'student'
                                        ? Icons.arrow_forward_rounded
                                        : Icons.lock_open_rounded,
                                    size: 18,
                                  ),
                                ],
                              ),
                      ),
                    ),
                    const SizedBox(height: 14),
                    Row(
                      mainAxisAlignment: MainAxisAlignment.center,
                      children: [
                        Container(
                          width: 8,
                          height: 8,
                          decoration: const BoxDecoration(
                            color: AppTheme.success,
                            shape: BoxShape.circle,
                          ),
                        ),
                        const SizedBox(width: 6),
                        Flexible(
                          child: Text(
                            'Device AI Active (${_insightFace.activeProvidersLabel}) • Zero Server ML RAM',
                            overflow: TextOverflow.ellipsis,
                            style: GoogleFonts.inter(
                              fontSize: 10,
                              fontWeight: FontWeight.w600,
                              color: AppTheme.secondary,
                            ),
                          ),
                        ),
                      ],
                    ),
                  ],
                ),
              ),
      ),
    );
  }

  Widget _buildRoleButton(String role, String label, IconData icon) {
    final isSelected = _selectedRole == role;
    return GestureDetector(
      onTap: () => setState(() {
        _selectedRole = role;
        _errorMessage = null;
      }),
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 200),
        padding: const EdgeInsets.symmetric(vertical: 10),
        decoration: BoxDecoration(
          color: isSelected ? Colors.white : Colors.transparent,
          borderRadius: BorderRadius.circular(12),
          boxShadow: isSelected
              ? [
                  BoxShadow(
                      color: Colors.black.withOpacity(0.06),
                      blurRadius: 8,
                      offset: const Offset(0, 2))
                ]
              : null,
        ),
        child: Row(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            Icon(icon,
                size: 16,
                color: isSelected ? AppTheme.primary : AppTheme.secondary),
            const SizedBox(width: 6),
            Text(
              label,
              style: GoogleFonts.plusJakartaSans(
                fontSize: 12,
                fontWeight: isSelected ? FontWeight.bold : FontWeight.w600,
                color: isSelected ? AppTheme.primary : AppTheme.secondary,
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildStudentLogin() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Row(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            Text('Select Student Profile',
                style: GoogleFonts.plusJakartaSans(
                    fontSize: 12,
                    fontWeight: FontWeight.bold,
                    color: AppTheme.onSurface)),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
              decoration: BoxDecoration(
                  color: AppTheme.successBg,
                  borderRadius: BorderRadius.circular(12)),
              child: Text('512-D Face ID Ready',
                  style: GoogleFonts.inter(
                      fontSize: 10,
                      fontWeight: FontWeight.bold,
                      color: AppTheme.success)),
            ),
          ],
        ),
        const SizedBox(height: 12),
        ListView.separated(
          shrinkWrap: true,
          physics: const NeverScrollableScrollPhysics(),
          itemCount: _students.length,
          separatorBuilder: (_, __) => const SizedBox(height: 8),
          itemBuilder: (context, index) {
            final s = _students[index];
            final isSelected = _selectedStudent?.id == s.id;
            return GestureDetector(
              onTap: () => setState(() => _selectedStudent = s),
              child: Container(
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: isSelected
                      ? AppTheme.primary.withOpacity(0.06)
                      : Colors.white,
                  borderRadius: BorderRadius.circular(16),
                  border: Border.all(
                    color: isSelected
                        ? AppTheme.primary
                        : AppTheme.outlineVariant.withOpacity(0.3),
                    width: isSelected ? 2 : 1,
                  ),
                ),
                child: Row(
                  children: [
                    _buildAvatar(s.profilePictureUrl, s.initials),
                    const SizedBox(width: 12),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(s.fullName,
                              style: GoogleFonts.plusJakartaSans(
                                  fontSize: 13,
                                  fontWeight: FontWeight.bold,
                                  color: AppTheme.onSurface)),
                          Text(
                              'Roll: ${s.rollNumber ?? 'IT2026'} • ${s.department}',
                              style: GoogleFonts.inter(
                                  fontSize: 11, color: AppTheme.secondary)),
                        ],
                      ),
                    ),
                    Icon(
                      isSelected
                          ? Icons.check_circle
                          : Icons.radio_button_off,
                      color: isSelected ? AppTheme.primary : AppTheme.secondary,
                      size: 20,
                    ),
                  ],
                ),
              ),
            );
          },
        ),
      ],
    );
  }

  Widget _buildTeacherLogin() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('Select Faculty Member',
            style: GoogleFonts.plusJakartaSans(
                fontSize: 12,
                fontWeight: FontWeight.bold,
                color: AppTheme.onSurface)),
        const SizedBox(height: 12),
        ListView.separated(
          shrinkWrap: true,
          physics: const NeverScrollableScrollPhysics(),
          itemCount: _teachers.length,
          separatorBuilder: (_, __) => const SizedBox(height: 8),
          itemBuilder: (context, index) {
            final t = _teachers[index];
            final isSelected = _selectedTeacher?.id == t.id;
            return GestureDetector(
              onTap: () => setState(() => _selectedTeacher = t),
              child: Container(
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: isSelected
                      ? AppTheme.primary.withOpacity(0.06)
                      : Colors.white,
                  borderRadius: BorderRadius.circular(16),
                  border: Border.all(
                    color: isSelected
                        ? AppTheme.primary
                        : AppTheme.outlineVariant.withOpacity(0.3),
                    width: isSelected ? 2 : 1,
                  ),
                ),
                child: Row(
                  children: [
                    CircleAvatar(
                      radius: 18,
                      backgroundColor: AppTheme.primaryFixed,
                      child: Text(t.initials,
                          style: GoogleFonts.plusJakartaSans(
                              fontSize: 11,
                              fontWeight: FontWeight.bold,
                              color: AppTheme.primary)),
                    ),
                    const SizedBox(width: 12),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text('Prof. ${t.fullName}',
                              style: GoogleFonts.plusJakartaSans(
                                  fontSize: 13,
                                  fontWeight: FontWeight.bold,
                                  color: AppTheme.onSurface)),
                          Text(t.department,
                              style: GoogleFonts.inter(
                                  fontSize: 11, color: AppTheme.secondary)),
                        ],
                      ),
                    ),
                    if (isSelected)
                      const Icon(Icons.check_circle,
                          color: AppTheme.primary, size: 20),
                  ],
                ),
              ),
            );
          },
        ),
        const SizedBox(height: 16),
        TextField(
          controller: _passwordController,
          obscureText: _obscurePassword,
          decoration: InputDecoration(
            labelText: 'Faculty Password',
            hintText: 'Enter faculty password for Django API',
            filled: true,
            fillColor: Colors.white,
            border: OutlineInputBorder(
                borderRadius: BorderRadius.circular(16),
                borderSide: BorderSide(
                    color: AppTheme.outlineVariant.withOpacity(0.3))),
            suffixIcon: IconButton(
              icon: Icon(
                  _obscurePassword ? Icons.visibility_off : Icons.visibility,
                  color: AppTheme.secondary),
              onPressed: () =>
                  setState(() => _obscurePassword = !_obscurePassword),
            ),
          ),
        ),
      ],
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
      child: Text(initials,
          style: GoogleFonts.plusJakartaSans(
              fontSize: 12,
              fontWeight: FontWeight.bold,
              color: AppTheme.primary)),
    );
  }
}

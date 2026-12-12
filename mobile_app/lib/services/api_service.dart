import 'dart:convert';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import '../models/models.dart';

class ApiException implements Exception {
  final int statusCode;
  final String message;

  ApiException(this.statusCode, this.message);

  @override
  String toString() => message;
}

class ApiService {
  static final ApiService _instance = ApiService._internal();
  factory ApiService() => _instance;
  ApiService._internal();

  static const String defaultBaseUrl =
      'https://veriface-backend-0408.onrender.com/api';

  static const String _prefBaseUrlKey = 'veriface_api_base_url';
  static const String _prefTokenKey = 'veriface_auth_token';
  static const String _prefUserKey = 'veriface_auth_user';

  String _baseUrl = defaultBaseUrl;
  String? _authToken;
  UserProfile? _currentUser;

  String get baseUrl => _baseUrl;
  String? get authToken => _authToken;
  UserProfile? get currentUser => _currentUser;
  bool get isAuthenticated => _authToken != null && _authToken!.isNotEmpty;

  Future<void> initialize() async {
    final prefs = await SharedPreferences.getInstance();
    final savedUrl = prefs.getString(_prefBaseUrlKey);
    if (savedUrl != null && savedUrl.trim().isNotEmpty) {
      _baseUrl = _normalizeBaseUrl(savedUrl);
    }
    _authToken = prefs.getString(_prefTokenKey);
    final rawUser = prefs.getString(_prefUserKey);
    if (rawUser != null && rawUser.isNotEmpty) {
      try {
        _currentUser =
            UserProfile.fromJson(jsonDecode(rawUser) as Map<String, dynamic>);
      } catch (_) {
        _currentUser = null;
      }
    }
  }

  Future<void> setBaseUrl(String rawUrl) async {
    final normalized = _normalizeBaseUrl(rawUrl);
    _baseUrl = normalized;
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_prefBaseUrlKey, normalized);
  }

  Future<void> resetBaseUrl() async {
    await setBaseUrl(defaultBaseUrl);
  }

  String _normalizeBaseUrl(String raw) {
    var trimmed = raw.trim();
    if (trimmed.isEmpty) return defaultBaseUrl;
    while (trimmed.endsWith('/')) {
      trimmed = trimmed.substring(0, trimmed.length - 1);
    }
    if (!trimmed.endsWith('/api')) {
      trimmed = '$trimmed/api';
    }
    return trimmed;
  }

  Map<String, String> _headers({bool jsonBody = true, bool includeAuth = true}) {
    final headers = <String, String>{};
    if (jsonBody) headers['Content-Type'] = 'application/json';
    if (includeAuth && _authToken != null && _authToken!.isNotEmpty) {
      headers['Authorization'] = 'Token $_authToken';
    }
    return headers;
  }

  Future<void> _saveSession(String token, UserProfile user) async {
    _authToken = token;
    _currentUser = user;
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_prefTokenKey, token);
    await prefs.setString(_prefUserKey, jsonEncode(user.toJson()));
  }

  Future<void> logout() async {
    _authToken = null;
    _currentUser = null;
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove(_prefTokenKey);
    await prefs.remove(_prefUserKey);
  }

  String _extractErrorMessage(http.Response resp) {
    try {
      final decoded = jsonDecode(resp.body);
      if (decoded is Map<String, dynamic>) {
        if (decoded['error'] != null) return decoded['error'].toString();
        if (decoded['detail'] != null) return decoded['detail'].toString();
      }
    } catch (_) {}
    return 'Server returned HTTP ${resp.statusCode}';
  }

  List<dynamic> _unwrapList(dynamic decoded) {
    if (decoded is List) return decoded;
    if (decoded is Map<String, dynamic> && decoded['results'] is List) {
      return decoded['results'] as List;
    }
    return const [];
  }

  /// Password login against Django `/api/users/login/`
  Future<UserProfile> login({
    required String username,
    required String password,
  }) async {
    final resp = await http
        .post(
          Uri.parse('$_baseUrl/users/login/'),
          headers: _headers(includeAuth: false),
          body: jsonEncode({
            'username': username.trim(),
            'password': password,
          }),
        )
        .timeout(const Duration(seconds: 25));

    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }

    final data = jsonDecode(resp.body) as Map<String, dynamic>;
    final token = data['token'] as String? ?? '';
    final user =
        UserProfile.fromJson(Map<String, dynamic>.from(data['user'] as Map));
    await _saveSession(token, user);
    return user;
  }

  /// Student Face ID login sending only on-device extracted 512-D embedding
  Future<UserProfile> studentBiometricLogin({
    String? username,
    String? rollNumber,
    required List<double> embedding,
  }) async {
    final resp = await http
        .post(
          Uri.parse('$_baseUrl/users/student-biometric-login/'),
          headers: _headers(includeAuth: false),
          body: jsonEncode({
            if (username != null && username.isNotEmpty) 'username': username,
            if (rollNumber != null && rollNumber.isNotEmpty)
              'roll_number': rollNumber,
            'embedding': embedding,
          }),
        )
        .timeout(const Duration(seconds: 25));

    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }

    final data = jsonDecode(resp.body) as Map<String, dynamic>;
    final token = data['token'] as String? ?? '';
    final user =
        UserProfile.fromJson(Map<String, dynamic>.from(data['user'] as Map));
    await _saveSession(token, user);
    return user;
  }

  Future<List<StudentClass>> getClasses() async {
    final resp = await http
        .get(Uri.parse('$_baseUrl/classes/'), headers: _headers(jsonBody: false))
        .timeout(const Duration(seconds: 20));
    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    return _unwrapList(jsonDecode(resp.body))
        .map((e) => StudentClass.fromJson(Map<String, dynamic>.from(e)))
        .toList();
  }

  Future<List<Subject>> getSubjects({int? classId}) async {
    final query = classId != null ? '?class_id=$classId' : '';
    final resp = await http
        .get(
          Uri.parse('$_baseUrl/subjects/$query'),
          headers: _headers(jsonBody: false),
        )
        .timeout(const Duration(seconds: 20));
    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    return _unwrapList(jsonDecode(resp.body))
        .map((e) => Subject.fromJson(Map<String, dynamic>.from(e)))
        .toList();
  }

  Future<List<UserProfile>> getStudents({int? classId}) async {
    final query = classId != null ? '?class_id=$classId' : '';
    final resp = await http
        .get(
          Uri.parse('$_baseUrl/users/students/$query'),
          headers: _headers(jsonBody: false),
        )
        .timeout(const Duration(seconds: 20));
    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    final list = _unwrapList(jsonDecode(resp.body))
        .map((e) => UserProfile.fromJson(Map<String, dynamic>.from(e)))
        .toList();
    if (classId != null) {
      return list.where((s) => s.studentClassId == classId).toList();
    }
    return list;
  }

  Future<List<AttendanceLog>> getAttendanceLogs({int? studentId}) async {
    final query = studentId != null ? '?student=$studentId' : '';
    final resp = await http
        .get(
          Uri.parse('$_baseUrl/attendance/$query'),
          headers: _headers(jsonBody: false),
        )
        .timeout(const Duration(seconds: 20));
    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    return _unwrapList(jsonDecode(resp.body))
        .map((e) => AttendanceLog.fromJson(Map<String, dynamic>.from(e)))
        .toList();
  }

  /// Sends device-extracted 512-D embeddings ONLY (zero photos/RAM AI on Render)
  Future<AttendanceDraftResult> processAttendanceEmbeddings({
    required int classId,
    int? subjectId,
    required String sessionSlot,
    required List<Map<String, dynamic>> embeddings,
    required int totalPhotosProcessed,
  }) async {
    final resp = await http
        .post(
          Uri.parse('$_baseUrl/attendance/process-photos/'),
          headers: _headers(),
          body: jsonEncode({
            'class_id': classId,
            if (subjectId != null) 'subject_id': subjectId,
            'session_slot': sessionSlot,
            'total_photos_processed': totalPhotosProcessed,
            'embeddings': embeddings,
          }),
        )
        .timeout(const Duration(seconds: 30));

    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    return AttendanceDraftResult.fromJson(
      jsonDecode(resp.body) as Map<String, dynamic>,
    );
  }

  /// Confirms and persists faculty-reviewed attendance records via Django
  Future<Map<String, dynamic>> confirmAttendance({
    required int classId,
    int? subjectId,
    required String sessionSlot,
    required String date,
    required List<Map<String, dynamic>> records,
  }) async {
    final resp = await http
        .post(
          Uri.parse('$_baseUrl/attendance/confirm/'),
          headers: _headers(),
          body: jsonEncode({
            'class_id': classId,
            if (subjectId != null) 'subject_id': subjectId,
            'session_slot': sessionSlot,
            'date': date,
            'records': records,
          }),
        )
        .timeout(const Duration(seconds: 25));

    if (resp.statusCode != 200 && resp.statusCode != 201) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    return jsonDecode(resp.body) as Map<String, dynamic>;
  }

  /// Walk-up single-frame check-in using device-extracted 512-D embedding(s)
  Future<Map<String, dynamic>> kioskCheckIn({
    required int classId,
    int? subjectId,
    required String sessionSlot,
    required List<Map<String, dynamic>> embeddings,
  }) async {
    final resp = await http
        .post(
          Uri.parse('$_baseUrl/attendance/kiosk-check-in/'),
          headers: _headers(),
          body: jsonEncode({
            'class_id': classId,
            if (subjectId != null) 'subject_id': subjectId,
            'session_slot': sessionSlot,
            'embeddings': embeddings,
          }),
        )
        .timeout(const Duration(seconds: 20));

    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    return jsonDecode(resp.body) as Map<String, dynamic>;
  }

  /// Enrolls multi-angle 512-D InsightFace embeddings extracted on the phone
  Future<Map<String, dynamic>> registerFaceEmbeddings({
    required int studentId,
    required List<Map<String, dynamic>> embeddings,
  }) async {
    final resp = await http
        .post(
          Uri.parse('$_baseUrl/users/$studentId/register-face/'),
          headers: _headers(),
          body: jsonEncode({
            'embeddings': embeddings,
          }),
        )
        .timeout(const Duration(seconds: 25));

    if (resp.statusCode != 200) {
      throw ApiException(resp.statusCode, _extractErrorMessage(resp));
    }
    return jsonDecode(resp.body) as Map<String, dynamic>;
  }
}

class StudentClass {
  final int id;
  final String name;
  final String department;

  StudentClass({
    required this.id,
    required this.name,
    required this.department,
  });

  factory StudentClass.fromJson(Map<String, dynamic> json) => StudentClass(
        id: (json['id'] as num).toInt(),
        name: json['name'] as String? ?? 'Class',
        department: json['department'] as String? ?? 'Information Technology',
      );
}

class UserProfile {
  final int id;
  final String username;
  final String firstName;
  final String lastName;
  final String role; // 'TEACHER', 'STUDENT', 'ADMIN'
  final String department;
  final String? rollNumber;
  final int? studentClassId;
  final String? studentClassName;
  final String? profilePictureUrl;
  final bool hasRegisteredFace;

  UserProfile({
    required this.id,
    required this.username,
    required this.firstName,
    required this.lastName,
    required this.role,
    required this.department,
    this.rollNumber,
    this.studentClassId,
    this.studentClassName,
    this.profilePictureUrl,
    this.hasRegisteredFace = true,
  });

  String get fullName => '$firstName $lastName'.trim().isEmpty
      ? username
      : '$firstName $lastName'.trim();

  String get initials {
    if (firstName.isNotEmpty && lastName.isNotEmpty) {
      return '${firstName[0]}${lastName[0]}'.toUpperCase();
    }
    return username.isNotEmpty ? username.substring(0, 1).toUpperCase() : 'VF';
  }

  factory UserProfile.fromJson(Map<String, dynamic> json) {
    final classId = (json['student_class_id'] as num?)?.toInt() ??
        (json['student_class'] as num?)?.toInt();
    final picUrl = (json['profile_picture_url'] as String?) ??
        (json['profile_picture'] as String?);
    final hasFace = json['has_registered_face'] as bool? ??
        (json['face_embedding'] is List &&
            (json['face_embedding'] as List).isNotEmpty);

    return UserProfile(
      id: (json['id'] as num).toInt(),
      username: json['username'] as String? ?? '',
      firstName: json['first_name'] as String? ?? '',
      lastName: json['last_name'] as String? ?? '',
      role: json['role'] as String? ?? 'STUDENT',
      department: json['department'] as String? ?? 'Information Technology',
      rollNumber: json['roll_number'] as String?,
      studentClassId: classId,
      studentClassName: json['student_class_name'] as String?,
      profilePictureUrl: picUrl,
      hasRegisteredFace: hasFace,
    );
  }

  Map<String, dynamic> toJson() => {
        'id': id,
        'username': username,
        'first_name': firstName,
        'last_name': lastName,
        'role': role,
        'department': department,
        'roll_number': rollNumber,
        'student_class_id': studentClassId,
        'student_class_name': studentClassName,
        'profile_picture_url': profilePictureUrl,
        'has_registered_face': hasRegisteredFace,
      };
}

class Subject {
  final int id;
  final String code;
  final String name;
  final int studentClassId;
  final int? teacherId;
  final String? teacherName;

  Subject({
    required this.id,
    required this.code,
    required this.name,
    required this.studentClassId,
    this.teacherId,
    this.teacherName,
  });

  factory Subject.fromJson(Map<String, dynamic> json) => Subject(
        id: (json['id'] as num).toInt(),
        code: json['code'] as String? ?? '',
        name: json['name'] as String? ?? '',
        studentClassId: (json['student_class_id'] as num?)?.toInt() ??
            (json['student_class'] as num?)?.toInt() ??
            1,
        teacherId: (json['teacher'] as num?)?.toInt(),
        teacherName: json['teacher_name'] as String?,
      );
}

class FaceMatchDetail {
  final int photoIndex;
  final String status; // 'MATCHED', 'UNKNOWN', 'AMBIGUOUS'
  final int? studentId;
  final String studentName;
  final String? rollNumber;
  final double similarity;
  final double distance;
  final double confidence;
  final double margin;
  final double detScore;
  final String? closestCandidate;

  FaceMatchDetail({
    required this.photoIndex,
    required this.status,
    this.studentId,
    required this.studentName,
    this.rollNumber,
    required this.similarity,
    required this.distance,
    required this.confidence,
    required this.margin,
    required this.detScore,
    this.closestCandidate,
  });

  factory FaceMatchDetail.fromJson(Map<String, dynamic> json) =>
      FaceMatchDetail(
        photoIndex: (json['photo_index'] as num?)?.toInt() ?? 1,
        status: json['status'] as String? ?? 'UNKNOWN',
        studentId: (json['student_id'] as num?)?.toInt(),
        studentName: json['student_name'] as String? ?? 'Unknown Face',
        rollNumber: json['roll_number'] as String?,
        similarity: (json['similarity'] as num?)?.toDouble() ?? 0.0,
        distance: (json['distance'] as num?)?.toDouble() ?? 1.0,
        confidence: (json['confidence'] as num?)?.toDouble() ?? 0.0,
        margin: (json['margin'] as num?)?.toDouble() ?? 0.0,
        detScore: (json['det_score'] as num?)?.toDouble() ?? 0.0,
        closestCandidate: json['closest_candidate'] as String?,
      );
}

class DraftStudentEntry {
  final int id;
  final String username;
  final String name;
  final String? rollNumber;
  final String? profilePictureUrl;
  final bool hasRegisteredFace;

  DraftStudentEntry({
    required this.id,
    required this.username,
    required this.name,
    this.rollNumber,
    this.profilePictureUrl,
    this.hasRegisteredFace = false,
  });

  String get initials {
    final parts = name.trim().split(RegExp(r'\s+'));
    if (parts.length >= 2 && parts[0].isNotEmpty && parts[1].isNotEmpty) {
      return '${parts[0][0]}${parts[1][0]}'.toUpperCase();
    }
    return name.isNotEmpty ? name.substring(0, 1).toUpperCase() : 'ST';
  }

  factory DraftStudentEntry.fromJson(Map<String, dynamic> json) =>
      DraftStudentEntry(
        id: (json['id'] as num).toInt(),
        username: json['username'] as String? ?? '',
        name: json['name'] as String? ?? json['username'] as String? ?? 'Student',
        rollNumber: json['roll_number'] as String?,
        profilePictureUrl: json['profile_picture'] as String? ??
            json['profile_picture_url'] as String?,
        hasRegisteredFace: json['has_registered_face'] as bool? ?? false,
      );
}

class AttendanceDraftResult {
  final int totalPhotosProcessed;
  final int totalFacesDetected;
  final int unmatchedFacesCount;
  final int ambiguousFacesCount;
  final int presentCount;
  final int absentCount;
  final int classId;
  final int? subjectId;
  final String sessionSlot;
  final String date;
  final List<DraftStudentEntry> presentStudents;
  final List<DraftStudentEntry> absentStudents;
  final List<FaceMatchDetail> matchDetails;

  AttendanceDraftResult({
    required this.totalPhotosProcessed,
    required this.totalFacesDetected,
    required this.unmatchedFacesCount,
    required this.ambiguousFacesCount,
    required this.presentCount,
    required this.absentCount,
    required this.classId,
    this.subjectId,
    required this.sessionSlot,
    required this.date,
    required this.presentStudents,
    required this.absentStudents,
    required this.matchDetails,
  });

  factory AttendanceDraftResult.fromJson(Map<String, dynamic> json) {
    final presentRaw = (json['present_students'] as List?) ?? const [];
    final absentRaw = (json['absent_students'] as List?) ?? const [];
    final detailsRaw = (json['match_details'] as List?) ?? const [];

    return AttendanceDraftResult(
      totalPhotosProcessed:
          (json['total_photos_processed'] as num?)?.toInt() ?? 1,
      totalFacesDetected: (json['total_faces_detected'] as num?)?.toInt() ?? 0,
      unmatchedFacesCount:
          (json['unmatched_faces_count'] as num?)?.toInt() ?? 0,
      ambiguousFacesCount:
          (json['ambiguous_faces_count'] as num?)?.toInt() ?? 0,
      presentCount: (json['present_count'] as num?)?.toInt() ?? presentRaw.length,
      absentCount: (json['absent_count'] as num?)?.toInt() ?? absentRaw.length,
      classId: (json['class_id'] as num?)?.toInt() ?? 1,
      subjectId: (json['subject_id'] as num?)?.toInt(),
      sessionSlot: json['session_slot'] as String? ?? 'SESSION_1',
      date: json['date'] as String? ?? '',
      presentStudents: presentRaw
          .map((e) => DraftStudentEntry.fromJson(Map<String, dynamic>.from(e)))
          .toList(),
      absentStudents: absentRaw
          .map((e) => DraftStudentEntry.fromJson(Map<String, dynamic>.from(e)))
          .toList(),
      matchDetails: detailsRaw
          .map((e) => FaceMatchDetail.fromJson(Map<String, dynamic>.from(e)))
          .toList(),
    );
  }
}

class AttendanceLog {
  final int id;
  final int studentId;
  final int studentClassId;
  final int subjectId;
  final String date;
  final String status; // 'PRESENT', 'ABSENT', 'LATE'
  final String verificationMethod;
  final double confidenceScore;

  AttendanceLog({
    required this.id,
    required this.studentId,
    required this.studentClassId,
    required this.subjectId,
    required this.date,
    required this.status,
    this.verificationMethod = 'FACE_RECOGNITION',
    this.confidenceScore = 0.95,
  });

  factory AttendanceLog.fromJson(Map<String, dynamic> json) => AttendanceLog(
        id: (json['id'] as num).toInt(),
        studentId: (json['student_id'] as num?)?.toInt() ??
            (json['student'] as num?)?.toInt() ??
            0,
        studentClassId: (json['student_class_id'] as num?)?.toInt() ??
            (json['student_class'] as num?)?.toInt() ??
            1,
        subjectId: (json['subject_id'] as num?)?.toInt() ??
            (json['subject'] as num?)?.toInt() ??
            1,
        date: json['date'] as String? ?? '',
        status: json['status'] as String? ?? 'PRESENT',
        verificationMethod:
            json['verification_method'] as String? ?? 'FACE_RECOGNITION',
        confidenceScore:
            (json['confidence_score'] as num?)?.toDouble() ?? 0.95,
      );
}

class SubjectAttendance {
  final String code;
  final String name;
  final String profName;
  final int total;
  final int present;
  final double percentage;

  SubjectAttendance({
    required this.code,
    required this.name,
    required this.profName,
    required this.total,
    required this.present,
    required this.percentage,
  });
}

class StudentAttendanceStats {
  final int totalDays;
  final int presentDays;
  final int absentDays;
  final double percentage;
  final Map<String, SubjectAttendance> bySubject;

  StudentAttendanceStats({
    required this.totalDays,
    required this.presentDays,
    required this.absentDays,
    required this.percentage,
    required this.bySubject,
  });

  bool get isGoodStanding => percentage >= 75.0;
  double get safetyMargin => (percentage - 75.0).abs();
}

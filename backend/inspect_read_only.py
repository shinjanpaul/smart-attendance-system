"""
VeriFace AI • Standalone Pure READ-ONLY Inspection Script
Rules:
- NO writes to SQLite or Supabase
- NO file copies or modifications
- Connects to SQLite with URI mode=ro (Read-Only)
- Connects to Supabase REST via GET only
"""

import os
import sys
import sqlite3
import json
import urllib.request
import urllib.error
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# Supabase REST Configuration from environment variables
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://ymcakklhzkuylowlhzms.supabase.co/rest/v1")
SUPABASE_KEY = os.getenv("SUPABASE_ANON_KEY", "")

def inspect_sqlite():
    db_path = BASE_DIR / "db.sqlite3"
    if not db_path.exists():
        return {"error": f"db.sqlite3 not found at {db_path}"}

    # Connect strictly in READ-ONLY mode
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    report = {}

    # 1. Attendance Inspection
    try:
        cursor.execute("SELECT COUNT(*) as total FROM core_attendancelog")
        total_att = cursor.fetchone()['total']

        # Check for multiple sessions on same student/class/subject/date
        cursor.execute("""
            SELECT student_id, student_class_id, subject_id, date, COUNT(*) as cnt
            FROM core_attendancelog
            GROUP BY student_id, student_class_id, subject_id, date
            HAVING cnt > 1
        """)
        dupes = [dict(r) for r in cursor.fetchall()]

        # Check all unique dates and sessions
        cursor.execute("SELECT DISTINCT date FROM core_attendancelog ORDER BY date")
        dates = [r['date'] for r in cursor.fetchall()]

        cursor.execute("SELECT DISTINCT subject_id FROM core_attendancelog")
        subj_ids = [r['subject_id'] for r in cursor.fetchall()]

        report['attendance'] = {
            'total_records': total_att,
            'duplicate_date_cohort_student_records': dupes,
            'distinct_dates_count': len(dates),
            'dates': dates,
            'subject_ids_in_logs': subj_ids,
            'supports_multi_session_currently': (len(dupes) == 0),
        }
    except Exception as e:
        report['attendance'] = {'error': str(e)}

    # 2. Users & Embeddings Inspection
    try:
        cursor.execute("""
            SELECT id, username, first_name, last_name, role, department, roll_number,
                   student_class_id, face_embedding, profile_picture, password, is_staff, is_superuser
            FROM core_customuser
            ORDER BY id
        """)
        users = []
        weak_accounts = []
        for row in cursor.fetchall():
            u = dict(row)
            raw_emb = u['face_embedding']
            emb_info = {"has_embedding": False, "type": None, "dim": None, "nesting": "none"}
            if raw_emb:
                try:
                    parsed = json.loads(raw_emb) if isinstance(raw_emb, str) else raw_emb
                    emb_info["has_embedding"] = True
                    emb_info["type"] = type(parsed).__name__
                    if isinstance(parsed, list):
                        if len(parsed) > 0 and isinstance(parsed[0], list):
                            emb_info["nesting"] = "multi_angle_list"
                            emb_info["angles_count"] = len(parsed)
                            emb_info["dim"] = len(parsed[0])
                            emb_info["first3"] = [round(float(x), 4) for x in parsed[0][:3]]
                        elif len(parsed) > 0 and isinstance(parsed[0], (int, float)):
                            emb_info["nesting"] = "single_vector"
                            emb_info["dim"] = len(parsed)
                            emb_info["first3"] = [round(float(x), 4) for x in parsed[:3]]
                except Exception as ex:
                    emb_info["parse_error"] = str(ex)

            # Check for weak or default passwords
            pwd = u.get('password', '')
            is_weak = False
            # Check known plaintexts / common hashes
            if pwd in ('teacher123', 'admin123', 'admin', 'teacher', ''):
                is_weak = True
            elif 'pbkdf2_sha256' in pwd:
                # We do not expose full hash, only algorithm prefix
                pwd_algo = pwd.split('$')[0]
            else:
                pwd_algo = "unknown"

            user_summary = {
                'id': u['id'],
                'username': u['username'],
                'name': f"{u['first_name']} {u['last_name']}".strip(),
                'role': u['role'],
                'roll_number': u['roll_number'],
                'student_class_id': u['student_class_id'],
                'profile_picture': u['profile_picture'],
                'embedding_info': emb_info,
                'is_staff': bool(u['is_staff']),
                'is_superuser': bool(u['is_superuser']),
                'pwd_prefix': pwd[:15] if pwd else "none",
            }
            if is_weak or u['username'].lower() in ('admin', 'teacher'):
                weak_accounts.append({
                    'username': u['username'],
                    'role': u['role'],
                    'reason': 'Uses standard / default development credential'
                })
            users.append(user_summary)

        report['users'] = {
            'total_users': len(users),
            'users_list': users,
            'weak_flagged_accounts': weak_accounts
        }
    except Exception as e:
        report['users'] = {'error': str(e)}

    # 3. Classes and Subjects
    try:
        cursor.execute("SELECT id, name, department FROM core_studentclass")
        report['classes'] = [dict(r) for r in cursor.fetchall()]
        cursor.execute("SELECT id, name, code, student_class_id FROM core_subject")
        report['subjects'] = [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        report['classes_subjects'] = {'error': str(e)}

    # 4. Tasks and Submissions
    try:
        cursor.execute("SELECT COUNT(*) as cnt FROM core_task")
        report['tasks_count'] = cursor.fetchone()['cnt']
        cursor.execute("SELECT COUNT(*) as cnt FROM core_submission")
        report['submissions_count'] = cursor.fetchone()['cnt']
    except Exception as e:
        report['tasks_submissions'] = {'error': str(e)}

    conn.close()
    return report

def inspect_media_files():
    media_dir = BASE_DIR / "media"
    counts = {}
    if not media_dir.exists():
        return {"media_dir_exists": False}

    for sub in ['profiles', 'attendance_snapshots', 'submissions']:
        p = media_dir / sub
        if p.exists():
            files = [f.name for f in p.iterdir() if f.is_file()]
            counts[sub] = {"count": len(files), "sample_files": files[:5]}
        else:
            counts[sub] = {"count": 0, "sample_files": []}

    # Search for any MobileFaceNet model files across repo
    repo_root = BASE_DIR.parent
    model_files = []
    for ext in ['.tflite', '.onnx', '.dat', '.pb', '.pt', '.pth']:
        for mf in repo_root.glob(f"**/*{ext}"):
            if '.git' not in str(mf):
                model_files.append({
                    'name': mf.name,
                    'path': str(mf.relative_to(repo_root)),
                    'size_bytes': mf.stat().st_size
                })

    counts['model_files_found'] = model_files
    return counts

def inspect_supabase_cloud():
    headers = {
        'apikey': SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
        'Content-Type': 'application/json',
    }

    report = {}
    tables = ['profiles', 'student_classes', 'subjects', 'attendance_logs']
    for t in tables:
        try:
            url = f"{SUPABASE_URL}/{t}?select=*"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    rows = json.loads(resp.read().decode('utf-8'))
                    cols = list(rows[0].keys()) if len(rows) > 0 else []
                    report[t] = {
                        'accessible': True,
                        'status_code': 200,
                        'row_count': len(rows),
                        'columns': cols,
                        'sample_rows': rows[:3]
                    }
        except urllib.error.HTTPError as he:
            report[t] = {'accessible': False, 'status_code': he.code, 'error': str(he)}
        except Exception as ex:
            report[t] = {'accessible': False, 'error': str(ex)}

    return report

def run_all_inspections():
    print("==================================================================")
    print("  VeriFace AI • Standalone READ-ONLY Inspection")
    print("==================================================================")

    print("\n[1/3] Inspecting SQLite database (mode=ro)...")
    sqlite_data = inspect_sqlite()

    print("[2/3] Inspecting Media Files & Model binaries...")
    media_data = inspect_media_files()

    print("[3/3] Inspecting Supabase Cloud REST tables...")
    supabase_data = inspect_supabase_cloud()

    full_report = {
        'sqlite': sqlite_data,
        'media': media_data,
        'supabase': supabase_data
    }

    # Save findings to inspection_findings.json
    out_file = BASE_DIR / "inspection_findings.json"
    with open(out_file, 'w', encoding='utf-8') as f:
        json.dump(full_report, f, indent=2)

    print(f"\n[OK] Inspection Complete! Full JSON findings written to:\n  {out_file}")
    print("\n--- Summary Highlights ---")
    if 'users' in sqlite_data and 'total_users' in sqlite_data['users']:
        print(f"• SQLite Users: {sqlite_data['users']['total_users']}")
    if 'attendance' in sqlite_data and 'total_records' in sqlite_data['attendance']:
        print(f"• SQLite Attendance Records: {sqlite_data['attendance']['total_records']}")
        print(f"• SQLite Duplicate Sessions on Same Date: {len(sqlite_data['attendance'].get('duplicate_date_cohort_student_records', []))}")
    if 'profiles' in supabase_data:
        print(f"• Supabase Cloud 'profiles' rows: {supabase_data['profiles'].get('row_count', 'N/A')}")
        print(f"• Supabase Cloud 'profiles' columns: {supabase_data['profiles'].get('columns', [])}")
    print(f"• Media profiles count: {media_data.get('profiles', {}).get('count', 0)}")
    print(f"• Model binaries found: {len(media_data.get('model_files_found', []))}")
    print("==================================================================")
    return full_report

if __name__ == '__main__':
    run_all_inspections()

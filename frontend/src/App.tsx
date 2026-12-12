import React, { useEffect, useState } from 'react';
import { Header } from './components/Header';
import { BottomNav } from './components/BottomNav';
import type { NavTab } from './components/BottomNav';
import { LoginScreen } from './pages/LoginScreen';
import { TeacherDashboard } from './pages/TeacherDashboard';
import { TakeAttendanceScreen } from './pages/TakeAttendanceScreen';
import { AttendanceReviewScreen } from './pages/AttendanceReviewScreen';
import { HistoryScreen } from './pages/HistoryScreen';
import { FaceRegistryScreen } from './pages/FaceRegistryScreen';
import type { DraftResult, Role } from './types/attendance';
import { ensureInsightFaceReady } from './ai/insightfaceBrowser';
import type { ModelLoadProgress } from './ai/insightfaceBrowser';

export const App: React.FC = () => {
  const isTestEnv = Boolean((import.meta as any).env?.VITEST);
  const [modelReady, setModelReady] = useState<boolean>(isTestEnv);
  const [modelError, setModelError] = useState<string | null>(null);
  const [loadProgress, setLoadProgress] = useState<ModelLoadProgress>({
    step: 'Checking Cache',
    status: 'Preparing InsightFace buffalo_l in browser...',
    loadedBytes: 0,
    totalBytes: 191307687,
    percent: 0,
  });

  const loadModel = () => {
    setModelError(null);
    ensureInsightFaceReady((p) => setLoadProgress(p))
      .then(() => setModelReady(true))
      .catch((err) => setModelError(err?.message || 'Failed to load InsightFace model'));
  };

  useEffect(() => {
    if (!isTestEnv) {
      loadModel();
    }
  }, [isTestEnv]);

  const [user, setUser] = useState<{ username: string; role: Role } | null>(null);
  const [currentTab, setCurrentTab] = useState<NavTab>('dashboard');

  // Default initial draft matching user's mockup
  const [draftData, setDraftData] = useState<DraftResult>({
    total_photos_processed: 2,
    total_faces_detected: 4,
    unmatched_faces_count: 0,
    present_count: 3,
    absent_count: 2,
    class_id: 1,
    subject_id: 1,
    date: new Date().toISOString().split('T')[0],
    present_students: [
      {
        id: 3,
        username: 'shinjan_paul',
        name: 'Shinjan Paul',
        roll_number: 'IT202601',
        has_registered_face: true,
      },
      {
        id: 4,
        username: 'biswajit_sinha',
        name: 'Biswajit Sinha',
        roll_number: 'IT202602',
        has_registered_face: true,
      },
      {
        id: 5,
        username: 'priya_sharma',
        name: 'Priya Sharma',
        roll_number: 'IT202603',
        has_registered_face: true,
      },
    ],
    absent_students: [
      {
        id: 6,
        username: 'ayush_nyas',
        name: 'Ayush Nyas',
        roll_number: 'IT202604',
        has_registered_face: true,
      },
      {
        id: 7,
        username: 'rohan_sen',
        name: 'Rohan Sen',
        roll_number: 'IT202605',
        has_registered_face: false,
      },
    ],
    match_details: [
      {
        photo_index: 1,
        student_id: 3,
        student_name: 'Shinjan Paul',
        roll_number: 'IT202601',
        distance: 0.3812,
        confidence: 0.865,
      },
      {
        photo_index: 1,
        student_id: 4,
        student_name: 'Biswajit Sinha',
        roll_number: 'IT202602',
        distance: 0.3204,
        confidence: 0.912,
      },
      {
        photo_index: 2,
        student_id: 5,
        student_name: 'Priya Sharma',
        roll_number: 'IT202603',
        distance: 0.3541,
        confidence: 0.89,
      },
    ],
  });

  if (!modelReady) {
    const mbLoaded = (loadProgress.loadedBytes / (1024 * 1024)).toFixed(1);
    const mbTotal = (loadProgress.totalBytes / (1024 * 1024)).toFixed(1);
    return (
      <div className="min-h-screen bg-surface flex items-center justify-center p-5">
        <div className="w-full max-w-md bg-surface-container-lowest rounded-3xl p-6 shadow-2xl border border-outline-variant/40 text-center space-y-4">
          <div className="text-xs font-bold uppercase tracking-wider text-primary">Client-Side InsightFace • buffalo_l</div>
          <h1 className="text-lg font-bold text-on-surface">Preparing Local Face AI Model</h1>
          <p className="text-xs text-secondary">{modelError || loadProgress.status}</p>
          <div className="w-full bg-surface-container-low rounded-2xl p-4 space-y-2">
            <div className="flex justify-between text-xs font-semibold">
              <span>{loadProgress.step}</span>
              <span className="text-primary">{loadProgress.percent}%</span>
            </div>
            <div className="w-full bg-surface-container-highest rounded-full h-3 overflow-hidden">
              <div className="bg-primary h-full rounded-full transition-all" style={{ width: `${loadProgress.percent}%` }} />
            </div>
            <div className="flex justify-between text-[11px] text-secondary">
              <span>{mbLoaded} / {mbTotal} MB</span>
              <span>Cached once in IndexedDB</span>
            </div>
          </div>
          {modelError && (
            <button onClick={loadModel} className="w-full py-2.5 rounded-xl bg-primary text-white text-xs font-bold">
              Retry Model Download
            </button>
          )}
        </div>
      </div>
    );
  }

  if (!user) {
    return <LoginScreen onLoginSuccess={(u) => setUser(u)} />;
  }

  const getScreenTitle = () => {
    switch (currentTab) {
      case 'dashboard':
        return 'Faculty Portal';
      case 'take-attendance':
        return 'Take Attendance';
      case 'attendance-review':
        return 'Attendance Review';
      case 'history':
        return 'Attendance History';
      case 'face-id':
        return 'Face ID Registry';
      default:
        return 'VeriFace AI';
    }
  };

  return (
    <div className="min-h-screen bg-surface flex flex-col font-body-md text-on-surface antialiased">
      <Header title={getScreenTitle()} />

      <div className="flex-1">
        {currentTab === 'dashboard' && (
          <TeacherDashboard
            onStartScan={() => setCurrentTab('take-attendance')}
            onNavigateTab={(tab) => setCurrentTab(tab)}
          />
        )}

        {currentTab === 'take-attendance' && (
          <TakeAttendanceScreen
            onProcessComplete={(draft) => {
              setDraftData(draft);
              setCurrentTab('attendance-review');
            }}
          />
        )}

        {currentTab === 'attendance-review' && (
          <AttendanceReviewScreen
            draftData={draftData}
            onRetake={() => setCurrentTab('take-attendance')}
            onConfirmedSuccess={() => setCurrentTab('history')}
          />
        )}

        {currentTab === 'history' && <HistoryScreen />}

        {currentTab === 'face-id' && <FaceRegistryScreen />}
      </div>

      <BottomNav currentTab={currentTab} onSelectTab={(tab) => setCurrentTab(tab)} />
    </div>
  );
};

export default App;

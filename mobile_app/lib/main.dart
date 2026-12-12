import 'package:flutter/material.dart';
import 'constants/theme.dart';
import 'services/api_service.dart';
import 'services/supabase_service.dart';
import 'screens/login_screen.dart';
import 'screens/model_preload_gate.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();

  try {
    await ApiService().initialize();
  } catch (e) {
    debugPrint('[ApiService] Init notice: $e');
  }

  // Initialize Supabase Cloud Service (guaranteed never to block UI startup)
  try {
    await SupabaseService.initialize().timeout(
      const Duration(seconds: 4),
      onTimeout: () {
        debugPrint(
          '[SupabaseService] Fast init timeout reached; starting UI with instant cache',
        );
      },
    );
  } catch (e) {
    debugPrint('[Main] Supabase init notice: $e');
  }

  runApp(const VeriFaceApp());
}

class VeriFaceApp extends StatelessWidget {
  final bool skipModelPreload;

  const VeriFaceApp({super.key, this.skipModelPreload = false});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'VeriFace AI • Smart Attendance',
      debugShowCheckedModeBanner: false,
      theme: AppTheme.lightTheme,
      home: ModelPreloadGate(
        skipPreload: skipModelPreload,
        child: const LoginScreen(),
      ),
    );
  }
}

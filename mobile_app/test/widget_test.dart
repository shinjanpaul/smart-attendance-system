import 'package:flutter_test/flutter_test.dart';
import 'package:veriface_smart_attendance/main.dart';

void main() {
  testWidgets('VeriFaceApp renders portal smoke test', (WidgetTester tester) async {
    await tester.pumpWidget(const VeriFaceApp(skipModelPreload: true));
    await tester.pump();
    expect(find.byType(VeriFaceApp), findsOneWidget);
  });
}

import 'package:flutter/cupertino.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';

import 'package:flutter_hello/main.dart' as app;
import 'package:flutter_hello/mobile_runtime_harness.dart';

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();

  testWidgets('iOS & Android simulated profiles, text input, scroll, and navigation',
      (WidgetTester tester) async {
    addTearDown(() {
      debugDefaultTargetPlatformOverride = null;
      MobileRuntimeController.profileNotifier.value =
          kMobileProfiles['iphone15']!;
    });

    app.main();
    await tester.pumpAndSettle();

    // Verify simulated iPhone 15 profile
    expect(defaultTargetPlatform, TargetPlatform.iOS);
    expect(find.text('Hello, world!'), findsOneWidget);
    expect(find.text('Taps: 0'), findsOneWidget);

    // Enter text & tap increment
    await tester.enterText(find.byKey(const Key('nameInput')), 'Agent');
    await tester.pumpAndSettle();
    expect(find.text('Hello, Agent!'), findsOneWidget);

    await tester.tap(find.byKey(const Key('incrementButton')));
    await tester.pumpAndSettle();
    expect(find.text('Taps: 1'), findsOneWidget);

    // Scroll to Item 18
    await tester.drag(find.byKey(const Key('mainScrollView')), const Offset(0, -600));
    await tester.pumpAndSettle();
    expect(find.text('Item 18'), findsOneWidget);

    // Switch live to simulated Android Pixel 9 profile
    MobileRuntimeController.setProfileById('pixel9');
    await tester.pumpAndSettle();
    expect(defaultTargetPlatform, TargetPlatform.android);
    expect(find.textContaining('Profile: pixel9 (android)'), findsOneWidget);

    // Navigate to Details on Android profile
    await tester.tap(find.byKey(const Key('openDetailsButton')));
    await tester.pumpAndSettle();
    expect(find.text('Details — Taps: 0'), findsOneWidget);
  });
}

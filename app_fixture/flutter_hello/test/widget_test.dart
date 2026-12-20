import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_hello/main.dart';

void main() {
  testWidgets('HelloWorldApp smoke test', (WidgetTester tester) async {
    await tester.pumpWidget(const HelloWorldApp());
    expect(find.text('Hello, world!'), findsOneWidget);
    expect(find.text('Taps: 0'), findsOneWidget);
  });
}

import 'package:flutter/cupertino.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

import 'mobile_runtime_harness.dart';

void main() {
  if (kDebugMode) {
    debugDefaultTargetPlatformOverride =
        MobileRuntimeController.currentProfile.platform;
  }
  runApp(const HelloWorldApp());
}

class HelloWorldApp extends StatelessWidget {
  const HelloWorldApp({super.key});

  @override
  Widget build(BuildContext context) {
    return ValueListenableBuilder<MobileDeviceProfile>(
      valueListenable: MobileRuntimeController.profileNotifier,
      builder: (context, profile, _) {
        final Widget app = profile.isIOS
            ? CupertinoApp(
                key: ValueKey('app_${profile.id}'),
                title: 'HelloWorld',
                debugShowCheckedModeBanner: false,
                theme: const CupertinoThemeData(
                  primaryColor: CupertinoColors.activeBlue,
                  brightness: Brightness.light,
                ),
                home: HomePage(profile: profile),
              )
            : MaterialApp(
                key: ValueKey('app_${profile.id}'),
                title: 'HelloWorld',
                debugShowCheckedModeBanner: false,
                theme: ThemeData(
                  platform: TargetPlatform.android,
                  colorSchemeSeed: Colors.indigo,
                  useMaterial3: true,
                ),
                home: HomePage(profile: profile),
              );

        return SimulatedMobileFrame(profile: profile, child: app);
      },
    );
  }
}

class HomePage extends StatefulWidget {
  const HomePage({super.key, required this.profile});

  final MobileDeviceProfile profile;

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  int _tapCount = 0;
  String _name = 'world';
  final TextEditingController _nameController = TextEditingController();

  @override
  void dispose() {
    _nameController.dispose();
    super.dispose();
  }

  void _increment() {
    setState(() => _tapCount++);
    debugPrint('HelloWorld: incrementButton tapped -> tapCount=$_tapCount');
  }

  void _openDetails() {
    final route = widget.profile.isIOS
        ? CupertinoPageRoute<void>(
            builder: (_) => DetailsPage(
              profile: widget.profile,
              tapCount: _tapCount,
              name: _name,
            ),
          )
        : MaterialPageRoute<void>(
            builder: (_) => DetailsPage(
              profile: widget.profile,
              tapCount: _tapCount,
              name: _name,
            ),
          );
    Navigator.of(context).push(route);
  }

  void _triggerTestException() {
    debugPrint('HelloWorld: reporting simulated test exception');
    FlutterError.reportError(
      FlutterErrorDetails(
        exception: StateError('SimulatedRuntimeException: triggered by agent test'),
        library: 'flutter_hello',
        context: ErrorDescription('during agent exception retrieval verification'),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final profile = widget.profile;
    final mq = MediaQuery.of(context);

    final content = SafeArea(
      child: ListView(
        key: const Key('mainScrollView'),
        padding: const EdgeInsets.fromLTRB(20, 12, 20, 24),
        children: [
          Center(
            child: Icon(
              _tapCount == 0
                  ? (profile.isIOS ? CupertinoIcons.globe : Icons.public)
                  : (profile.isIOS
                      ? CupertinoIcons.checkmark_circle_fill
                      : Icons.check_circle),
              size: 44,
              color: _tapCount == 0
                  ? (profile.isIOS ? CupertinoColors.activeBlue : Colors.indigo)
                  : (profile.isIOS ? CupertinoColors.activeGreen : Colors.green),
            ),
          ),
          const SizedBox(height: 10),
          Center(
            child: Semantics(
              identifier: 'acc_greeting_label',
              child: Text(
                'Hello, $_name!',
                key: const Key('greetingLabel'),
                style: const TextStyle(
                  fontSize: 28,
                  fontWeight: FontWeight.bold,
                ),
              ),
            ),
          ),
          const SizedBox(height: 6),
          Center(
            child: Semantics(
              identifier: 'acc_counter_label',
              child: Text(
                'Taps: $_tapCount',
                key: const Key('counterLabel'),
                style: TextStyle(
                  fontSize: 20,
                  color: profile.isIOS
                      ? CupertinoColors.secondaryLabel
                      : Colors.black54,
                ),
              ),
            ),
          ),
          const SizedBox(height: 4),
          Center(
            child: Text(
              'Profile: ${profile.id} (${defaultTargetPlatform.name}) | ${mq.size.width.toInt()}×${mq.size.height.toInt()} pt',
              key: const Key('platformMetricsLabel'),
              style: TextStyle(
                fontSize: 12,
                color: profile.isIOS
                    ? CupertinoColors.tertiaryLabel
                    : Colors.black45,
              ),
            ),
          ),
          const SizedBox(height: 16),
          Semantics(
            identifier: 'acc_name_input',
            label: 'Name Input',
            child: profile.isIOS
                ? CupertinoTextField(
                    key: const Key('nameInput'),
                    controller: _nameController,
                    placeholder: 'Enter name',
                    padding: const EdgeInsets.all(12),
                    onChanged: (v) =>
                        setState(() => _name = v.isEmpty ? 'world' : v),
                  )
                : TextField(
                    key: const Key('nameInput'),
                    controller: _nameController,
                    decoration: const InputDecoration(
                      labelText: 'Enter name',
                      border: OutlineInputBorder(),
                    ),
                    onChanged: (v) =>
                        setState(() => _name = v.isEmpty ? 'world' : v),
                  ),
          ),
          const SizedBox(height: 14),
          Row(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              Semantics(
                identifier: 'acc_increment_btn',
                label: 'Increment Counter',
                button: true,
                child: profile.isIOS
                    ? CupertinoButton.filled(
                        key: const Key('incrementButton'),
                        padding: const EdgeInsets.symmetric(
                            horizontal: 20, vertical: 10),
                        onPressed: _increment,
                        child: const Text('Tap Me'),
                      )
                    : FilledButton(
                        key: const Key('incrementButton'),
                        onPressed: _increment,
                        child: const Text('Tap Me'),
                      ),
              ),
              const SizedBox(width: 12),
              Semantics(
                identifier: 'acc_details_btn',
                label: 'Open Details',
                button: true,
                child: profile.isIOS
                    ? CupertinoButton(
                        key: const Key('openDetailsButton'),
                        padding: const EdgeInsets.symmetric(
                            horizontal: 14, vertical: 10),
                        onPressed: _openDetails,
                        child: const Text('Details →'),
                      )
                    : OutlinedButton(
                        key: const Key('openDetailsButton'),
                        onPressed: _openDetails,
                        child: const Text('Details →'),
                      ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          Center(
            child: Semantics(
              identifier: 'acc_trigger_error_btn',
              label: 'Trigger Test Error',
              button: true,
              child: profile.isIOS
                  ? CupertinoButton(
                      key: const Key('triggerErrorButton'),
                      padding: const EdgeInsets.symmetric(
                          horizontal: 12, vertical: 4),
                      onPressed: _triggerTestException,
                      child: const Text(
                        'Trigger Test Error',
                        style: TextStyle(
                          fontSize: 13,
                          color: CupertinoColors.systemRed,
                        ),
                      ),
                    )
                  : TextButton(
                      key: const Key('triggerErrorButton'),
                      onPressed: _triggerTestException,
                      child: const Text(
                        'Trigger Test Error',
                        style: TextStyle(color: Colors.red),
                      ),
                    ),
            ),
          ),
          const SizedBox(height: 12),
          const Text(
            'Scrollable Items',
            style: TextStyle(fontSize: 14, fontWeight: FontWeight.w600),
          ),
          const SizedBox(height: 8),
          for (var i = 0; i < 25; i++)
            Container(
              key: Key('item_$i'),
              margin: const EdgeInsets.only(bottom: 8),
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
              decoration: BoxDecoration(
                color: profile.isIOS
                    ? CupertinoColors.systemGrey6
                    : Colors.indigo.withValues(alpha: 0.06),
                borderRadius: BorderRadius.circular(10),
              ),
              child: Text('Item $i'),
            ),
        ],
      ),
    );

    if (profile.isIOS) {
      return CupertinoPageScaffold(
        navigationBar: const CupertinoNavigationBar(
          middle: Text('HelloWorld'),
        ),
        child: content,
      );
    }
    return Scaffold(
      appBar: AppBar(title: const Text('HelloWorld')),
      body: content,
    );
  }
}

class DetailsPage extends StatefulWidget {
  const DetailsPage({
    super.key,
    required this.profile,
    required this.tapCount,
    required this.name,
  });

  final MobileDeviceProfile profile;
  final int tapCount;
  final String name;

  @override
  State<DetailsPage> createState() => _DetailsPageState();
}

class _DetailsPageState extends State<DetailsPage> {
  bool _notificationsEnabled = false;

  @override
  Widget build(BuildContext context) {
    final profile = widget.profile;
    final body = SafeArea(
      child: Padding(
        padding: const EdgeInsets.all(24),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              'Details — Taps: ${widget.tapCount}',
              key: const Key('detailsCounterLabel'),
              style: const TextStyle(fontSize: 22, fontWeight: FontWeight.w600),
            ),
            const SizedBox(height: 8),
            Text(
              'Greeting: Hello, ${widget.name}! (${defaultTargetPlatform.name})',
              key: const Key('detailsPlatformLabel'),
              style: const TextStyle(fontSize: 14),
            ),
            const SizedBox(height: 20),
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                Text(
                  'Notifications: ${_notificationsEnabled ? "ON" : "OFF"}',
                  key: const Key('switchStatusLabel'),
                  style: const TextStyle(fontSize: 16),
                ),
                Semantics(
                  identifier: 'acc_notifications_switch',
                  label: 'Notifications Switch',
                  child: profile.isIOS
                      ? CupertinoSwitch(
                          key: const Key('iosSwitch'),
                          value: _notificationsEnabled,
                          onChanged: (v) =>
                              setState(() => _notificationsEnabled = v),
                        )
                      : Switch(
                          key: const Key('iosSwitch'),
                          value: _notificationsEnabled,
                          onChanged: (v) =>
                              setState(() => _notificationsEnabled = v),
                        ),
                ),
              ],
            ),
          ],
        ),
      ),
    );

    if (profile.isIOS) {
      return CupertinoPageScaffold(
        navigationBar: const CupertinoNavigationBar(
          middle: Text('Details'),
          previousPageTitle: 'HelloWorld',
        ),
        child: body,
      );
    }
    return Scaffold(
      appBar: AppBar(title: const Text('Details')),
      body: body,
    );
  }
}

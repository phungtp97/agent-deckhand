import 'package:flutter/foundation.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_driver/driver_extension.dart';

import 'package:flutter_hello/main.dart' as app;
import 'package:flutter_hello/mobile_runtime_harness.dart';

/// Debug-only entrypoint enabling official Flutter Driver + mobile runtime
/// VM Service extensions (lives in test_driver/ so lib/ never imports flutter_driver).
void main() {
  enableFlutterDriverExtension();
  const initialProfile =
      String.fromEnvironment('MOBILE_PROFILE', defaultValue: 'iphone15');
  if (kMobileProfiles.containsKey(initialProfile)) {
    MobileRuntimeController.profileNotifier.value =
        kMobileProfiles[initialProfile]!;
  }
  if (kDebugMode) {
    debugDefaultTargetPlatformOverride =
        MobileRuntimeController.currentProfile.platform;
  }
  MobileRuntimeController.registerVmServiceExtensions();
  runApp(const app.HelloWorldApp());
}

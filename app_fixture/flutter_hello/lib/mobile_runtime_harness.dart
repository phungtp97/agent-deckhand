import 'dart:convert';
import 'dart:developer' as developer;
import 'dart:ui' as ui;

import 'package:flutter/cupertino.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';

/// Supported simulated mobile display profiles (Flutter-level simulation only;
/// NOT actual iOS or Android OS runtimes).
class MobileDeviceProfile {
  const MobileDeviceProfile({
    required this.id,
    required this.name,
    required this.platform,
    required this.logicalSize,
    required this.devicePixelRatio,
    required this.safeAreaPadding,
  });

  final String id;
  final String name;
  final TargetPlatform platform;
  final Size logicalSize;
  final double devicePixelRatio;
  final EdgeInsets safeAreaPadding;

  bool get isIOS => platform == TargetPlatform.iOS;

  Map<String, Object?> toJson() => {
        'id': id,
        'name': name,
        'targetPlatform': platform.name,
        'width': logicalSize.width,
        'height': logicalSize.height,
        'devicePixelRatio': devicePixelRatio,
        'safeTop': safeAreaPadding.top,
        'safeBottom': safeAreaPadding.bottom,
      };
}

const Map<String, MobileDeviceProfile> kMobileProfiles = {
  'iphone15': MobileDeviceProfile(
    id: 'iphone15',
    name: 'iPhone 15 (Simulated)',
    platform: TargetPlatform.iOS,
    logicalSize: Size(393, 852),
    devicePixelRatio: 2.0,
    safeAreaPadding: EdgeInsets.only(top: 59, bottom: 34),
  ),
  'iphone16pro': MobileDeviceProfile(
    id: 'iphone16pro',
    name: 'iPhone 16 Pro (Simulated)',
    platform: TargetPlatform.iOS,
    logicalSize: Size(402, 874),
    devicePixelRatio: 2.0,
    safeAreaPadding: EdgeInsets.only(top: 62, bottom: 34),
  ),
  'pixel9': MobileDeviceProfile(
    id: 'pixel9',
    name: 'Pixel 9 (Simulated)',
    platform: TargetPlatform.android,
    logicalSize: Size(412, 915),
    devicePixelRatio: 2.0,
    safeAreaPadding: EdgeInsets.only(top: 42, bottom: 24),
  ),
  'pixel8a': MobileDeviceProfile(
    id: 'pixel8a',
    name: 'Pixel 8a (Simulated)',
    platform: TargetPlatform.android,
    logicalSize: Size(412, 892),
    devicePixelRatio: 2.0,
    safeAreaPadding: EdgeInsets.only(top: 40, bottom: 24),
  ),
};

/// Global controller & VM Service extension adapter for the mobile test runtime.
class MobileRuntimeController {
  static final GlobalKey rootScreenshotKey = GlobalKey();
  static final ValueNotifier<MobileDeviceProfile> profileNotifier =
      ValueNotifier<MobileDeviceProfile>(kMobileProfiles['iphone15']!);

  static bool _extensionsRegistered = false;
  static SemanticsHandle? _semanticsHandle;

  static MobileDeviceProfile get currentProfile => profileNotifier.value;

  static void setProfileById(String profileId) {
    final profile = kMobileProfiles[profileId];
    if (profile == null) {
      throw ArgumentError(
        'Unknown profile "$profileId". Available: ${kMobileProfiles.keys.join(", ")}',
      );
    }
    if (kDebugMode) {
      debugDefaultTargetPlatformOverride = profile.platform;
    }
    profileNotifier.value = profile;
    // Trigger full widget tree reassemble so platform-adaptive widgets update.
    WidgetsBinding.instance.reassembleApplication();
  }

  /// Registers minimal debug-only VM Service extensions to complement the
  /// official Dart MCP Server + Flutter Driver.
  static void registerVmServiceExtensions() {
    if (_extensionsRegistered || !kDebugMode) return;
    _extensionsRegistered = true;

    // Ensure semantics tree is active so agents can query accessibility IDs.
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _semanticsHandle ??= SemanticsBinding.instance.ensureSemantics();
    });

    // 1. Switch simulated iOS / Android display profile at runtime.
    developer.registerExtension('ext.mobile_runtime.setProfile',
        (String method, Map<String, String> params) async {
      final id = params['profile'] ?? 'iphone15';
      try {
        setProfileById(id);
        return developer.ServiceExtensionResponse.result(jsonEncode({
          'ok': true,
          'profile': currentProfile.toJson(),
          'availableProfiles': kMobileProfiles.keys.toList(),
        }));
      } catch (e) {
        return developer.ServiceExtensionResponse.error(
          developer.ServiceExtensionResponse.invalidParams,
          e.toString(),
        );
      }
    });

    // 2. Get current simulated display profile.
    developer.registerExtension('ext.mobile_runtime.getProfile',
        (String method, Map<String, String> params) async {
      return developer.ServiceExtensionResponse.result(jsonEncode({
        'profile': currentProfile.toJson(),
        'availableProfiles': kMobileProfiles.keys.toList(),
      }));
    });

    // 3. Return structured JSON of the live SemanticsNode tree (including
    //    accessibility identifiers, labels, global rects, flags, and actions).
    developer.registerExtension('ext.mobile_runtime.getSemanticsTree',
        (String method, Map<String, String> params) async {
      _semanticsHandle ??= SemanticsBinding.instance.ensureSemantics();
      final views = RendererBinding.instance.renderViews;
      final trees = <Map<String, Object?>>[];
      for (final rv in views) {
        final root = rv.owner?.semanticsOwner?.rootSemanticsNode;
        if (root != null) {
          trees.add(_serializeSemanticsNode(root, Matrix4.identity()));
        }
      }
      return developer.ServiceExtensionResponse.result(jsonEncode({
        'profile': currentProfile.toJson(),
        'trees': trees,
      }));
    });

    // 4. Capture exact simulated device viewport screenshot as base64 PNG.
    developer.registerExtension('ext.mobile_runtime.screenshot',
        (String method, Map<String, String> params) async {
      final pixelRatio =
          double.tryParse(params['pixelRatio'] ?? '') ?? currentProfile.devicePixelRatio;
      final ctx = rootScreenshotKey.currentContext;
      if (ctx == null) {
        return developer.ServiceExtensionResponse.error(
          developer.ServiceExtensionResponse.extensionError,
          'rootScreenshotKey is not mounted',
        );
      }
      final boundary = ctx.findRenderObject()! as RenderRepaintBoundary;
      final ui.Image image = await boundary.toImage(pixelRatio: pixelRatio);
      final byteData = await image.toByteData(format: ui.ImageByteFormat.png);
      final bytes = byteData!.buffer.asUint8List();
      final width = image.width;
      final height = image.height;
      image.dispose();
      return developer.ServiceExtensionResponse.result(jsonEncode({
        'width': width,
        'height': height,
        'pixelRatio': pixelRatio,
        'profile': currentProfile.id,
        'pngBase64': base64Encode(bytes),
      }));
    });

    // 5. Dispatch pointer tap at global logical coordinates (used when tapping
    //    by Semantics.identifier resolved from the semantics tree).
    developer.registerExtension('ext.mobile_runtime.tapAt',
        (String method, Map<String, String> params) async {
      final x = double.tryParse(params['x'] ?? '');
      final y = double.tryParse(params['y'] ?? '');
      if (x == null || y == null) {
        return developer.ServiceExtensionResponse.error(
          developer.ServiceExtensionResponse.invalidParams,
          'Missing numeric x and y',
        );
      }
      final pos = Offset(x, y);
      final binding = WidgetsBinding.instance;
      final now = Duration(microseconds: DateTime.now().microsecondsSinceEpoch);
      const pointer = 9001;
      binding.handlePointerEvent(PointerAddedEvent(position: pos, timeStamp: now));
      binding.handlePointerEvent(
        PointerDownEvent(pointer: pointer, position: pos, timeStamp: now),
      );
      binding.handlePointerEvent(
        PointerUpEvent(
          pointer: pointer,
          position: pos,
          timeStamp: now + const Duration(milliseconds: 25),
        ),
      );
      return developer.ServiceExtensionResponse.result(jsonEncode({
        'ok': true,
        'x': x,
        'y': y,
      }));
    });
  }

  static Map<String, Object?> _serializeSemanticsNode(
    SemanticsNode node,
    Matrix4 parentTransform,
  ) {
    final transform = parentTransform.clone();
    if (node.transform != null) {
      transform.multiply(node.transform!);
    }
    final globalRect = MatrixUtils.transformRect(transform, node.rect);
    final data = node.getSemanticsData();

    final children = <Map<String, Object?>>[];
    node.visitChildren((SemanticsNode child) {
      children.add(_serializeSemanticsNode(child, transform));
      return true;
    });

    return {
      'id': node.id,
      'identifier': data.identifier,
      'label': data.label,
      'value': data.value,
      'hint': data.hint,
      'tooltip': data.tooltip,
      'rect': {
        'left': double.parse(globalRect.left.toStringAsFixed(1)),
        'top': double.parse(globalRect.top.toStringAsFixed(1)),
        'width': double.parse(globalRect.width.toStringAsFixed(1)),
        'height': double.parse(globalRect.height.toStringAsFixed(1)),
        'centerX': double.parse(globalRect.center.dx.toStringAsFixed(1)),
        'centerY': double.parse(globalRect.center.dy.toStringAsFixed(1)),
      },
      'isClickable': data.hasAction(SemanticsAction.tap),
      'isTextField': data.flagsCollection.isTextField,
      'isToggled': data.flagsCollection.isToggled.name,
      'children': children,
    };
  }
}

/// Renders a simulated iOS or Android device viewport & chrome around [child].
class SimulatedMobileFrame extends StatelessWidget {
  const SimulatedMobileFrame({
    super.key,
    required this.profile,
    required this.child,
  });

  final MobileDeviceProfile profile;
  final Widget child;

  @override
  Widget build(BuildContext context) {
    final base = MediaQuery.of(context);
    return ColoredBox(
      color: const Color(0xFF111111),
      child: Center(
        child: RepaintBoundary(
          key: MobileRuntimeController.rootScreenshotKey,
          child: SizedBox(
            width: profile.logicalSize.width,
            height: profile.logicalSize.height,
            child: ClipRect(
              child: MediaQuery(
                data: base.copyWith(
                  size: profile.logicalSize,
                  devicePixelRatio: profile.devicePixelRatio,
                  padding: profile.safeAreaPadding,
                  viewPadding: profile.safeAreaPadding,
                ),
                child: Directionality(
                  textDirection: TextDirection.ltr,
                  child: Stack(
                    children: [
                      Positioned.fill(child: child),
                      // Top status bar chrome
                      Positioned(
                        top: 0,
                        left: 0,
                        right: 0,
                        height: profile.safeAreaPadding.top - 4,
                        child: IgnorePointer(
                          child: profile.isIOS
                              ? _buildIOSStatusBar()
                              : _buildAndroidStatusBar(),
                        ),
                      ),
                      // Bottom gesture / home indicator bar
                      Positioned(
                        bottom: 8,
                        left: 0,
                        right: 0,
                        child: IgnorePointer(
                          child: Center(
                            child: Container(
                              width: profile.isIOS ? 134 : 108,
                              height: profile.isIOS ? 5 : 4,
                              decoration: BoxDecoration(
                                color: Colors.black87,
                                borderRadius: BorderRadius.circular(3),
                              ),
                            ),
                          ),
                        ),
                      ),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildIOSStatusBar() {
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 24),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.spaceBetween,
        children: [
          const Text(
            '9:41',
            style: TextStyle(
              fontSize: 15,
              fontWeight: FontWeight.w600,
              color: CupertinoColors.label,
              decoration: TextDecoration.none,
            ),
          ),
          Container(
            width: 120,
            height: 34,
            decoration: BoxDecoration(
              color: CupertinoColors.black,
              borderRadius: BorderRadius.circular(18),
            ),
          ),
          const Row(
            children: [
              Icon(CupertinoIcons.wifi, size: 16, color: CupertinoColors.label),
              SizedBox(width: 6),
              Icon(CupertinoIcons.battery_100, size: 18, color: CupertinoColors.label),
            ],
          ),
        ],
      ),
    );
  }

  Widget _buildAndroidStatusBar() {
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 20),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.spaceBetween,
        children: [
          const Text(
            '12:00',
            style: TextStyle(
              fontSize: 14,
              fontWeight: FontWeight.w500,
              color: Colors.black87,
              decoration: TextDecoration.none,
            ),
          ),
          Container(
            width: 16,
            height: 16,
            decoration: const BoxDecoration(
              color: Colors.black,
              shape: BoxShape.circle,
            ),
          ),
          const Row(
            children: [
              Icon(Icons.wifi, size: 16, color: Colors.black87),
              SizedBox(width: 4),
              Icon(Icons.battery_full, size: 16, color: Colors.black87),
            ],
          ),
        ],
      ),
    );
  }
}

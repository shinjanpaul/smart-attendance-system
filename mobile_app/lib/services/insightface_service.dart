import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:isolate';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_onnxruntime/flutter_onnxruntime.dart';
import 'package:http/http.dart' as http;
import 'package:image/image.dart' as img;
import 'package:path_provider/path_provider.dart';

class InsightFaceLoadProgress {
  final String stepLabel;
  final String statusText;
  final int loadedBytes;
  final int totalBytes;

  const InsightFaceLoadProgress({
    required this.stepLabel,
    required this.statusText,
    required this.loadedBytes,
    required this.totalBytes,
  });

  double get fraction =>
      totalBytes > 0 ? (loadedBytes / totalBytes).clamp(0.0, 1.0) : 0.0;

  int get percent => (fraction * 100).round();
}

class DetectedFaceEmbedding {
  final List<double> embedding; // 512-D L2-normalized vector
  final double detScore;
  final List<double> bbox; // [x1, y1, x2, y2] in upright image coords
  final List<List<double>> landmarks; // 5 x [x, y]
  final double blurVar;
  final double luma;
  final int rotDeg;
  final int faceWidth;
  final int faceHeight;

  const DetectedFaceEmbedding({
    required this.embedding,
    required this.detScore,
    required this.bbox,
    required this.landmarks,
    required this.blurVar,
    required this.luma,
    required this.rotDeg,
    required this.faceWidth,
    required this.faceHeight,
  });

  double get qualityScore {
    final areaScore =
        math.min(1.0, (faceWidth * faceHeight) / (160.0 * 160.0));
    final blurNorm = math.min(1.0, blurVar / 180.0);
    return (0.45 * detScore + 0.35 * blurNorm + 0.20 * areaScore)
        .clamp(0.0, 1.0);
  }

  Map<String, dynamic> toApiPayload({
    required int photoIndex,
    String? imageSha256,
    String? sourcePath,
  }) =>
      {
        'photo_index': photoIndex,
        'embedding': embedding,
        'det_score': detScore,
        'blur_score': blurVar,
        'face_width': faceWidth,
        'face_height': faceHeight,
        'quality_score': qualityScore,
        if (imageSha256 != null) 'image_sha256': imageSha256,
        if (sourcePath != null) 'source_path': sourcePath,
      };
}

class _RawScrfdFace {
  final double score;
  final List<double> bbox; // [x1, y1, x2, y2]
  final List<List<double>> kps; // 5 x [x, y]

  const _RawScrfdFace({
    required this.score,
    required this.bbox,
    required this.kps,
  });
}

class _PreparedDetFrame {
  final Uint8List rgbBytes;
  final int width;
  final int height;
  final Float32List detBlob; // [1, 3, 640, 640] CHW
  final double detScale;

  const _PreparedDetFrame({
    required this.rgbBytes,
    required this.width,
    required this.height,
    required this.detBlob,
    required this.detScale,
  });
}

class _CropPreparation {
  final Float32List recBlob; // [1, 3, 112, 112] CHW
  final double blurVar;
  final double luma;
  final bool qualityOk;
  final int faceWidth;
  final int faceHeight;

  const _CropPreparation({
    required this.recBlob,
    required this.blurVar,
    required this.luma,
    required this.qualityOk,
    required this.faceWidth,
    required this.faceHeight,
  });
}

class InsightFaceService {
  static final InsightFaceService _instance = InsightFaceService._internal();
  factory InsightFaceService() => _instance;
  InsightFaceService._internal();

  static const String modelBaseUrl =
      'https://ymcakklhzkuylowlhzms.supabase.co/storage/v1/object/public/insightface-models/';
  static const String manifestUrl = '${modelBaseUrl}buffalo_l/manifest.json';

  static const int detInputSize = 640;
  static const double detThreshold = 0.50;
  static const double nmsIouThreshold = 0.40;
  static const int minFaceSize = 40;
  static const double minBlurVariance = 25.0;
  static const double minLuminance = 18.0;
  static const double maxLuminance = 245.0;

  static const List<List<double>> arcfaceDst = [
    [38.2946, 51.6963],
    [73.5318, 51.5014],
    [56.0252, 71.7366],
    [41.5493, 92.3655],
    [70.7299, 92.2041],
  ];

  final OnnxRuntime _ort = OnnxRuntime();
  OrtSession? _detSession;
  OrtSession? _recSession;
  Future<void>? _initFuture;
  bool _isReady = false;
  String _activeProvidersLabel = 'CPU';

  bool get isReady => _isReady;
  String get activeProvidersLabel => _activeProvidersLabel;

  Future<Directory> _getModelDir() async {
    final base = await getApplicationSupportDirectory();
    final dir = Directory('${base.path}${Platform.pathSeparator}insightface_models${Platform.pathSeparator}buffalo_l');
    if (!await dir.exists()) {
      await dir.create(recursive: true);
    }
    return dir;
  }

  Future<bool> hasCachedModels() async {
    try {
      final dir = await _getModelDir();
      final detFile = File('${dir.path}${Platform.pathSeparator}det_10g.onnx');
      final recFile = File('${dir.path}${Platform.pathSeparator}w600k_r50.onnx');
      final marker = File('${dir.path}${Platform.pathSeparator}cache_verified.json');
      return await detFile.exists() &&
          await recFile.exists() &&
          await marker.exists() &&
          await detFile.length() > 1000000 &&
          await recFile.length() > 10000000;
    } catch (_) {
      return false;
    }
  }

  Future<void> clearCachedModels() async {
    _isReady = false;
    await _detSession?.close();
    await _recSession?.close();
    _detSession = null;
    _recSession = null;
    _initFuture = null;
    final dir = await _getModelDir();
    if (await dir.exists()) {
      await dir.delete(recursive: true);
    }
  }

  Future<void> ensureReady({
    void Function(InsightFaceLoadProgress progress)? onProgress,
  }) {
    if (_isReady && _detSession != null && _recSession != null) {
      onProgress?.call(
        const InsightFaceLoadProgress(
          stepLabel: 'Cached Ready',
          statusText: 'InsightFace buffalo_l ready in device RAM',
          loadedBytes: 1,
          totalBytes: 1,
        ),
      );
      return Future.value();
    }
    _initFuture ??= _initInternal(onProgress: onProgress).catchError((Object e) {
      _initFuture = null;
      throw e;
    });
    return _initFuture!;
  }

  Future<void> _initInternal({
    void Function(InsightFaceLoadProgress progress)? onProgress,
  }) async {
    final modelDir = await _getModelDir();
    final detFile = File('${modelDir.path}${Platform.pathSeparator}det_10g.onnx');
    final recFile = File('${modelDir.path}${Platform.pathSeparator}w600k_r50.onnx');
    final markerFile = File('${modelDir.path}${Platform.pathSeparator}cache_verified.json');

    bool cacheValid = false;
    if (await detFile.exists() &&
        await recFile.exists() &&
        await markerFile.exists()) {
      try {
        onProgress?.call(
          const InsightFaceLoadProgress(
            stepLabel: 'Checking Cache',
            statusText: 'Found cached buffalo_l weights on device storage...',
            loadedBytes: 0,
            totalBytes: 191307687,
          ),
        );
        final meta = jsonDecode(await markerFile.readAsString()) as Map<String, dynamic>;
        final detSize = await detFile.length();
        final recSize = await recFile.length();
        if (detSize == meta['det_size'] && recSize == meta['rec_size']) {
          cacheValid = true;
        }
      } catch (_) {
        cacheValid = false;
      }
    }

    if (!cacheValid) {
      await _downloadAndVerifyModels(
        detFile: detFile,
        recFile: recFile,
        markerFile: markerFile,
        onProgress: onProgress,
      );
    }

    onProgress?.call(
      const InsightFaceLoadProgress(
        stepLabel: 'Initializing ONNX',
        statusText: 'Loading buffalo_l ONNX Runtime sessions into device RAM...',
        loadedBytes: 1,
        totalBytes: 1,
      ),
    );

    _detSession = await _createSessionWithFallback(detFile.path);
    _recSession = await _createSessionWithFallback(recFile.path);
    _isReady = true;

    onProgress?.call(
      InsightFaceLoadProgress(
        stepLabel: 'Ready ($_activeProvidersLabel)',
        statusText: 'InsightFace buffalo_l active on device RAM',
        loadedBytes: 1,
        totalBytes: 1,
      ),
    );
  }

  Future<OrtSession> _createSessionWithFallback(String modelPath) async {
    // Prefer XNNPACK / CPU on mobile for dynamic-shape SCRFD compatibility,
    // falling back cleanly to pure CPU if an EP fails on a specific device.
    final candidates = <List<OrtProvider>>[
      [OrtProvider.XNNPACK, OrtProvider.CPU],
      [OrtProvider.CPU],
    ];
    Object? lastErr;
    for (final providers in candidates) {
      try {
        final session = await _ort.createSession(
          modelPath,
          options: OrtSessionOptions(
            providers: providers,
            intraOpNumThreads: 2,
          ),
        );
        _activeProvidersLabel = providers.first == OrtProvider.XNNPACK
            ? 'XNNPACK+CPU'
            : 'CPU';
        return session;
      } catch (e) {
        lastErr = e;
      }
    }
    try {
      _activeProvidersLabel = 'DefaultCPU';
      return await _ort.createSession(modelPath);
    } catch (e) {
      throw StateError('Failed to initialize ONNX session ($modelPath): ${lastErr ?? e}');
    }
  }

  Future<void> _downloadAndVerifyModels({
    required File detFile,
    required File recFile,
    required File markerFile,
    void Function(InsightFaceLoadProgress progress)? onProgress,
  }) async {
    onProgress?.call(
      const InsightFaceLoadProgress(
        stepLabel: 'Fetching Manifest',
        statusText: 'Connecting to Supabase model CDN...',
        loadedBytes: 0,
        totalBytes: 191307687,
      ),
    );

    final client = http.Client();
    try {
      final manifestResp = await client
          .get(Uri.parse(manifestUrl))
          .timeout(const Duration(seconds: 30));
      if (manifestResp.statusCode != 200) {
        throw HttpException(
          'HTTP ${manifestResp.statusCode} fetching buffalo_l manifest',
        );
      }

      final manifest = jsonDecode(manifestResp.body) as Map<String, dynamic>;
      final detMeta = Map<String, dynamic>.from(manifest['det_10g'] as Map);
      final recMeta = Map<String, dynamic>.from(manifest['w600k_r50'] as Map);
      final parts = (recMeta['parts'] as List)
          .map((e) => Map<String, dynamic>.from(e as Map))
          .toList();

      final totalBytes = (detMeta['size'] as num).toInt() +
          (recMeta['size'] as num).toInt();
      var completedBytes = 0;

      // 1. Download det_10g.onnx atomically with streaming progress
      final detTmp = File('${detFile.path}.tmp');
      if (await detTmp.exists()) await detTmp.delete();
      await _downloadFileAtomic(
        client: client,
        url: '$modelBaseUrl${detMeta['path']}',
        targetFile: detFile,
        expectedSize: (detMeta['size'] as num).toInt(),
        expectedSha256: detMeta['sha256'] as String,
        onChunkBytes: (delta) {
          completedBytes += delta;
          onProgress?.call(
            InsightFaceLoadProgress(
              stepLabel: 'Downloading Detector (det_10g)',
              statusText:
                  'Downloading SCRFD face detector into device cache (one-time)...',
              loadedBytes: completedBytes,
              totalBytes: totalBytes,
            ),
          );
        },
      );

      // 2. Stream w600k_r50.onnx parts sequentially directly to disk to keep
      // peak download heap under ~15 MB on mobile devices.
      final recTmp = File('${recFile.path}.tmp');
      if (await recTmp.exists()) await recTmp.delete();
      final sink = recTmp.openWrite();
      try {
        for (var i = 0; i < parts.length; i++) {
          final part = parts[i];
          final partBytes = await _downloadBytesWithRetry(
            client: client,
            url: '$modelBaseUrl${part['path']}',
            expectedSha256: part['sha256'] as String?,
            onChunkBytes: (delta) {
              completedBytes += delta;
              onProgress?.call(
                InsightFaceLoadProgress(
                  stepLabel: 'Downloading Recognizer (${i + 1}/${parts.length})',
                  statusText:
                      'Downloading ArcFace w600k_r50 weights for offline device AI...',
                  loadedBytes: completedBytes,
                  totalBytes: totalBytes,
                ),
              );
            },
          );
          sink.add(partBytes);
        }
        await sink.flush();
      } finally {
        await sink.close();
      }

      onProgress?.call(
        InsightFaceLoadProgress(
          stepLabel: 'Verifying SHA-256',
          statusText: 'Verifying assembled w600k_r50.onnx checksum...',
          loadedBytes: totalBytes,
          totalBytes: totalBytes,
        ),
      );

      final actualRecSize = await recTmp.length();
      final expectedRecSize = (recMeta['size'] as num).toInt();
      if (actualRecSize != expectedRecSize) {
        await recTmp.delete();
        throw StateError(
          'w600k_r50.onnx size mismatch: got $actualRecSize, expected $expectedRecSize',
        );
      }

      final recDigest = await sha256.bind(recTmp.openRead()).first;
      final expectedRecHash = recMeta['sha256'] as String;
      if (recDigest.toString().toLowerCase() != expectedRecHash.toLowerCase()) {
        await recTmp.delete();
        throw StateError(
          'w600k_r50.onnx SHA-256 verification failed',
        );
      }

      if (await recFile.exists()) await recFile.delete();
      await recTmp.rename(recFile.path);

      await markerFile.writeAsString(
        jsonEncode({
          'model': 'buffalo_l',
          'det_size': (detMeta['size'] as num).toInt(),
          'det_sha256': detMeta['sha256'],
          'rec_size': expectedRecSize,
          'rec_sha256': expectedRecHash,
          'verified_at': DateTime.now().toUtc().toIso8601String(),
        }),
      );
    } finally {
      client.close();
    }
  }

  Future<void> _downloadFileAtomic({
    required http.Client client,
    required String url,
    required File targetFile,
    required int expectedSize,
    required String expectedSha256,
    required void Function(int deltaBytes) onChunkBytes,
  }) async {
    final bytes = await _downloadBytesWithRetry(
      client: client,
      url: url,
      expectedSha256: expectedSha256,
      onChunkBytes: onChunkBytes,
    );
    if (bytes.length != expectedSize) {
      throw StateError(
        'Downloaded size mismatch for $url: ${bytes.length} vs $expectedSize',
      );
    }
    final tmp = File('${targetFile.path}.tmp');
    await tmp.writeAsBytes(bytes, flush: true);
    if (await targetFile.exists()) await targetFile.delete();
    await tmp.rename(targetFile.path);
  }

  Future<Uint8List> _downloadBytesWithRetry({
    required http.Client client,
    required String url,
    String? expectedSha256,
    required void Function(int deltaBytes) onChunkBytes,
  }) async {
    Object? lastErr;
    for (var attempt = 0; attempt < 3; attempt++) {
      var reported = 0;
      try {
        final req = http.Request('GET', Uri.parse(url));
        final streamed =
            await client.send(req).timeout(const Duration(seconds: 60));
        if (streamed.statusCode != 200) {
          throw HttpException('HTTP ${streamed.statusCode} fetching $url');
        }
        final builder = BytesBuilder(copy: false);
        await for (final chunk in streamed.stream) {
          builder.add(chunk);
          reported += chunk.length;
          onChunkBytes(chunk.length);
        }
        final data = builder.takeBytes();
        if (expectedSha256 != null) {
          final actual = sha256.convert(data).toString().toLowerCase();
          if (actual != expectedSha256.toLowerCase()) {
            throw StateError('SHA-256 mismatch on $url');
          }
        }
        return data;
      } catch (e) {
        lastErr = e;
        if (reported > 0) onChunkBytes(-reported);
        if (attempt < 2) {
          await Future.delayed(Duration(milliseconds: 500 * (attempt + 1)));
        }
      }
    }
    throw StateError('Failed downloading $url: $lastErr');
  }

  Future<String> sha256Hex(Uint8List bytes) async {
    return sha256.convert(bytes).toString();
  }

  /// Decodes an image file, runs SCRFD (`det_10g.onnx`) + orientation check +
  /// 5-point SimilarityTransform alignment (`112x112`) + ArcFace (`w600k_r50.onnx`)
  /// natively inside the device's RAM.
  Future<List<DetectedFaceEmbedding>> analyzeImageFile(
    String filePath, {
    bool fastMode = false,
    bool strictQuality = true,
  }) async {
    final bytes = await File(filePath).readAsBytes();
    return analyzeImageBytes(
      bytes,
      fastMode: fastMode,
      strictQuality: strictQuality,
    );
  }

  Future<List<DetectedFaceEmbedding>> analyzeImageBytes(
    Uint8List imageBytes, {
    bool fastMode = false,
    bool strictQuality = true,
  }) async {
    await ensureReady();
    if (imageBytes.isEmpty) return [];

    // Decode & apply EXIF orientation in a worker isolate.
    final initialFrame = await Isolate.run(() => _prepareDetFrame(imageBytes, 0));
    if (initialFrame == null) return [];
    _PreparedDetFrame activeFrame = initialFrame;

    final baseRgb = activeFrame.rgbBytes;
    final baseW = activeFrame.width;
    final baseH = activeFrame.height;

    var bestRotDeg = 0;
    var rawFaces = await _runScrfdDetector(activeFrame);

    if (rawFaces.isNotEmpty) {
      final uprightRot = _detectUprightRotationDeg(rawFaces);
      if (uprightRot != 0) {
        final rotatedFrame = await Isolate.run(
          () => _prepareDetFrame(
            null,
            uprightRot,
            srcRgb: baseRgb,
            srcW: baseW,
            srcH: baseH,
          ),
        );
        if (rotatedFrame != null) {
          final rotatedFaces = await _runScrfdDetector(rotatedFrame);
          if (rotatedFaces.isNotEmpty) {
            activeFrame = rotatedFrame;
            rawFaces = rotatedFaces;
            bestRotDeg = uprightRot;
          }
        }
      }
    } else if (!fastMode) {
      for (final rot in const [90, 270, 180]) {
        final rotatedFrame = await Isolate.run(
          () => _prepareDetFrame(
            null,
            rot,
            srcRgb: baseRgb,
            srcW: baseW,
            srcH: baseH,
          ),
        );
        if (rotatedFrame == null) continue;
        final rotatedFaces = await _runScrfdDetector(rotatedFrame);
        if (rotatedFaces.isNotEmpty) {
          activeFrame = rotatedFrame;
          rawFaces = rotatedFaces;
          bestRotDeg = rot;
          break;
        }
      }
    }

    if (rawFaces.isEmpty) return [];

    final recSession = _recSession!;
    final recInputName = recSession.inputNames.first;
    final recOutputName = recSession.outputNames.first;

    final frameRgb = activeFrame.rgbBytes;
    final frameW = activeFrame.width;
    final frameH = activeFrame.height;

    final results = <DetectedFaceEmbedding>[];
    for (final face in rawFaces) {
      final prep = await Isolate.run(
        () => _prepareAlignedCrop(
          rgb: frameRgb,
          imgW: frameW,
          imgH: frameH,
          bbox: face.bbox,
          kps: face.kps,
          score: face.score,
          strictQuality: strictQuality,
        ),
      );
      if (!prep.qualityOk) continue;

      OrtValue? inputTensor;
      Map<String, OrtValue>? outputs;
      try {
        inputTensor = await OrtValue.fromList(prep.recBlob, const [1, 3, 112, 112]);
        outputs = await recSession.run({recInputName: inputTensor});
        final outTensor = outputs[recOutputName] ?? outputs.values.first;
        final rawEmb = await outTensor.asFlattenedList();
        final normed = _l2Normalize(rawEmb);
        if (normed.length != 512) continue;

        results.add(
          DetectedFaceEmbedding(
            embedding: normed,
            detScore: face.score,
            bbox: face.bbox,
            landmarks: face.kps,
            blurVar: prep.blurVar,
            luma: prep.luma,
            rotDeg: bestRotDeg,
            faceWidth: prep.faceWidth,
            faceHeight: prep.faceHeight,
          ),
        );
      } finally {
        await inputTensor?.dispose();
        if (outputs != null) {
          for (final v in outputs.values) {
            await v.dispose();
          }
        }
      }
    }

    return results;
  }

  Future<List<_RawScrfdFace>> _runScrfdDetector(_PreparedDetFrame frame) async {
    final detSession = _detSession!;
    final inputName = detSession.inputNames.first;
    OrtValue? inputTensor;
    Map<String, OrtValue>? outputs;

    try {
      inputTensor = await OrtValue.fromList(
        frame.detBlob,
        const [1, 3, detInputSize, detInputSize],
      );
      outputs = await detSession.run({inputName: inputTensor});

      // Map outputs safely by tensor shape (N, cols):
      // N=12800 (stride 8), N=3200 (stride 16), N=800 (stride 32)
      const strides = [8, 16, 32];
      const numAnchors = 2;
      final scoresByStride = <int, List<double>>{};
      final bboxesByStride = <int, List<double>>{};
      final kpsByStride = <int, List<double>>{};

      for (final val in outputs.values) {
        final shape = val.shape;
        if (shape.length != 2) continue;
        final n = shape[0];
        final cols = shape[1];
        int? matchedStride;
        for (final s in strides) {
          final grid = detInputSize ~/ s;
          if (grid * grid * numAnchors == n) {
            matchedStride = s;
            break;
          }
        }
        if (matchedStride == null) continue;
        final flat = (await val.asFlattenedList())
            .map((e) => (e as num).toDouble())
            .toList(growable: false);
        if (cols == 1) {
          scoresByStride[matchedStride] = flat;
        } else if (cols == 4) {
          bboxesByStride[matchedStride] = flat;
        } else if (cols == 10) {
          kpsByStride[matchedStride] = flat;
        }
      }

      // Positional fallback if runtime did not populate 2D shapes as expected.
      if (scoresByStride.length < 3 ||
          bboxesByStride.length < 3 ||
          kpsByStride.length < 3) {
        final names = detSession.outputNames;
        if (names.length >= 9) {
          for (var sIdx = 0; sIdx < 3; sIdx++) {
            final s = strides[sIdx];
            scoresByStride[s] = (await outputs[names[sIdx]]!.asFlattenedList())
                .map((e) => (e as num).toDouble())
                .toList(growable: false);
            bboxesByStride[s] =
                (await outputs[names[sIdx + 3]]!.asFlattenedList())
                    .map((e) => (e as num).toDouble())
                    .toList(growable: false);
            kpsByStride[s] =
                (await outputs[names[sIdx + 6]]!.asFlattenedList())
                    .map((e) => (e as num).toDouble())
                    .toList(growable: false);
          }
        }
      }

      final rawDets = <_RawScrfdFace>[];
      for (final stride in strides) {
        final scores = scoresByStride[stride];
        final bboxPreds = bboxesByStride[stride];
        final kpsPreds = kpsByStride[stride];
        if (scores == null || bboxPreds == null || kpsPreds == null) continue;

        final gridW = detInputSize ~/ stride;
        for (var i = 0; i < scores.length; i++) {
          final score = scores[i];
          if (score < detThreshold) continue;
          final cellIdx = i ~/ numAnchors;
          final gy = cellIdx ~/ gridW;
          final gx = cellIdx % gridW;
          final cx = gx * stride;
          final cy = gy * stride;
          final bOff = i * 4;
          final kOff = i * 10;

          final kps = <List<double>>[];
          for (var k = 0; k < 5; k++) {
            kps.add([
              (cx + kpsPreds[kOff + 2 * k] * stride) / frame.detScale,
              (cy + kpsPreds[kOff + 2 * k + 1] * stride) / frame.detScale,
            ]);
          }
          rawDets.add(
            _RawScrfdFace(
              score: score,
              bbox: [
                (cx - bboxPreds[bOff] * stride) / frame.detScale,
                (cy - bboxPreds[bOff + 1] * stride) / frame.detScale,
                (cx + bboxPreds[bOff + 2] * stride) / frame.detScale,
                (cy + bboxPreds[bOff + 3] * stride) / frame.detScale,
              ],
              kps: kps,
            ),
          );
        }
      }

      return _nms(rawDets, nmsIouThreshold);
    } finally {
      await inputTensor?.dispose();
      if (outputs != null) {
        for (final v in outputs.values) {
          await v.dispose();
        }
      }
    }
  }

  static List<_RawScrfdFace> _nms(List<_RawScrfdFace> dets, double iouThresh) {
    final sorted = List<_RawScrfdFace>.from(dets)
      ..sort((a, b) => b.score.compareTo(a.score));
    final suppressed = List<bool>.filled(sorted.length, false);
    final kept = <_RawScrfdFace>[];

    for (var i = 0; i < sorted.length; i++) {
      if (suppressed[i]) continue;
      final a = sorted[i];
      kept.add(a);
      final ax1 = a.bbox[0], ay1 = a.bbox[1], ax2 = a.bbox[2], ay2 = a.bbox[3];
      final areaA = math.max(0.0, ax2 - ax1 + 1.0) * math.max(0.0, ay2 - ay1 + 1.0);
      for (var j = i + 1; j < sorted.length; j++) {
        if (suppressed[j]) continue;
        final b = sorted[j].bbox;
        final xx1 = math.max(ax1, b[0]);
        final yy1 = math.max(ay1, b[1]);
        final xx2 = math.min(ax2, b[2]);
        final yy2 = math.min(ay2, b[3]);
        final inter = math.max(0.0, xx2 - xx1 + 1.0) * math.max(0.0, yy2 - yy1 + 1.0);
        final areaB = math.max(0.0, b[2] - b[0] + 1.0) * math.max(0.0, b[3] - b[1] + 1.0);
        final denom = areaA + areaB - inter;
        if (denom > 0 && (inter / denom) > iouThresh) {
          suppressed[j] = true;
        }
      }
    }
    return kept;
  }

  static int _detectUprightRotationDeg(List<_RawScrfdFace> faces) {
    if (faces.isEmpty) return 0;
    var best = faces.first;
    var bestArea = -1.0;
    for (final f in faces) {
      final area = math.max(0.0, f.bbox[2] - f.bbox[0]) *
          math.max(0.0, f.bbox[3] - f.bbox[1]);
      if (area > bestArea) {
        bestArea = area;
        best = f;
      }
    }
    final kps = best.kps;
    final eyeX = (kps[0][0] + kps[1][0]) * 0.5;
    final eyeY = (kps[0][1] + kps[1][1]) * 0.5;
    final mouthX = (kps[3][0] + kps[4][0]) * 0.5;
    final mouthY = (kps[3][1] + kps[4][1]) * 0.5;
    final dx = mouthX - eyeX;
    final dy = mouthY - eyeY;

    if (dy > 0 && dy >= dx.abs()) return 0;
    if (dy < 0 && dy.abs() >= dx.abs()) return 180;
    if (dx < 0 && dx.abs() > dy.abs()) return 270;
    if (dx > 0 && dx.abs() > dy.abs()) return 90;
    return 0;
  }

  static List<double> _l2Normalize(List<dynamic> raw) {
    var sumSq = 0.0;
    final out = List<double>.filled(raw.length, 0.0);
    for (var i = 0; i < raw.length; i++) {
      final v = (raw[i] as num).toDouble();
      out[i] = v;
      sumSq += v * v;
    }
    final norm = math.sqrt(sumSq);
    if (norm <= 1e-12) return const [];
    for (var i = 0; i < out.length; i++) {
      out[i] /= norm;
    }
    return out;
  }

  // Isolate-safe frame decoder & SCRFD tensor builder.
  static _PreparedDetFrame? _prepareDetFrame(
    Uint8List? encodedBytes,
    int rotDeg, {
    Uint8List? srcRgb,
    int? srcW,
    int? srcH,
  }) {
    img.Image? image;
    if (encodedBytes != null) {
      final decoded = img.decodeImage(encodedBytes);
      if (decoded == null) return null;
      image = img.bakeOrientation(decoded);
      // Cap huge mobile photos (e.g. 4000x3000) to max 1600px on longest side
      // matching Python backend to save device RAM while keeping crisp small faces.
      final maxSide = math.max(image.width, image.height);
      if (maxSide > 1600) {
        final scale = 1600.0 / maxSide;
        image = img.copyResize(
          image,
          width: (image.width * scale).round(),
          height: (image.height * scale).round(),
          interpolation: img.Interpolation.linear,
        );
      }
    } else if (srcRgb != null && srcW != null && srcH != null) {
      image = img.Image.fromBytes(
        width: srcW,
        height: srcH,
        bytes: srcRgb.buffer,
        bytesOffset: srcRgb.offsetInBytes,
        numChannels: 3,
        order: img.ChannelOrder.rgb,
      );
    }
    if (image == null) return null;

    if (rotDeg == 90 || rotDeg == 180 || rotDeg == 270) {
      image = img.copyRotate(image, angle: rotDeg);
    }

    final rgbBytes = image.getBytes(order: img.ChannelOrder.rgb);
    final w = image.width;
    final h = image.height;
    final imRatio = h / w;
    final int newW;
    final int newH;
    if (imRatio > 1.0) {
      newH = detInputSize;
      newW = (newH / imRatio).floor();
    } else {
      newW = detInputSize;
      newH = (newW * imRatio).floor();
    }
    final detScale = newH / h;

    final resized = img.copyResize(
      image,
      width: newW,
      height: newH,
      interpolation: img.Interpolation.linear,
    );
    final resizedRgb = resized.getBytes(order: img.ChannelOrder.rgb);

    // Build CHW [1, 3, 640, 640] tensor padded with black (0 -> -127.5/128.0).
    const plane = detInputSize * detInputSize;
    final padVal = -127.5 / 128.0;
    final blob = Float32List(3 * plane);
    blob.fillRange(0, blob.length, padVal);

    for (var y = 0; y < newH; y++) {
      final srcRowOff = y * newW * 3;
      final dstRowOff = y * detInputSize;
      for (var x = 0; x < newW; x++) {
        final sIdx = srcRowOff + x * 3;
        final dIdx = dstRowOff + x;
        blob[dIdx] = (resizedRgb[sIdx] - 127.5) / 128.0;
        blob[plane + dIdx] = (resizedRgb[sIdx + 1] - 127.5) / 128.0;
        blob[2 * plane + dIdx] = (resizedRgb[sIdx + 2] - 127.5) / 128.0;
      }
    }

    return _PreparedDetFrame(
      rgbBytes: rgbBytes,
      width: w,
      height: h,
      detBlob: blob,
      detScale: detScale,
    );
  }

  static _CropPreparation _prepareAlignedCrop({
    required Uint8List rgb,
    required int imgW,
    required int imgH,
    required List<double> bbox,
    required List<List<double>> kps,
    required double score,
    required bool strictQuality,
  }) {
    final x1 = bbox[0].round().clamp(0, imgW);
    final y1 = bbox[1].round().clamp(0, imgH);
    final x2 = bbox[2].round().clamp(x1, imgW);
    final y2 = bbox[3].round().clamp(y1, imgH);
    final bw = x2 - x1;
    final bh = y2 - y1;

    if (score < detThreshold || bw < minFaceSize || bh < minFaceSize) {
      return _CropPreparation(
        recBlob: Float32List(0),
        blurVar: 0.0,
        luma: 0.0,
        qualityOk: false,
        faceWidth: bw,
        faceHeight: bh,
      );
    }

    // Quality check (luminance & Laplacian blur variance on 112x112 box)
    final gray = Float32List(112 * 112);
    var sumLum = 0.0;
    for (var v = 0; v < 112; v++) {
      final sy = math.min(imgH - 1, (y1 + (v + 0.5) * (bh / 112.0)).floor());
      for (var u = 0; u < 112; u++) {
        final sx = math.min(imgW - 1, (x1 + (u + 0.5) * (bw / 112.0)).floor());
        final p = (sy * imgW + sx) * 3;
        final lum = 0.299 * rgb[p] + 0.587 * rgb[p + 1] + 0.114 * rgb[p + 2];
        gray[v * 112 + u] = lum;
        sumLum += lum;
      }
    }
    final meanLum = sumLum / (112 * 112);

    var lapSum = 0.0;
    var lapSqSum = 0.0;
    var lapN = 0;
    for (var y = 1; y < 111; y++) {
      for (var x = 1; x < 111; x++) {
        final p = y * 112 + x;
        final lap = gray[p - 112] + gray[p + 112] + gray[p - 1] + gray[p + 1] - 4.0 * gray[p];
        lapSum += lap;
        lapSqSum += lap * lap;
        lapN++;
      }
    }
    final lapMean = lapSum / lapN;
    final blurVar = (lapSqSum / lapN) - (lapMean * lapMean);

    if (meanLum < minLuminance || meanLum > maxLuminance) {
      return _CropPreparation(
        recBlob: Float32List(0),
        blurVar: blurVar,
        luma: meanLum,
        qualityOk: false,
        faceWidth: bw,
        faceHeight: bh,
      );
    }
    if (strictQuality && blurVar < minBlurVariance) {
      return _CropPreparation(
        recBlob: Float32List(0),
        blurVar: blurVar,
        luma: meanLum,
        qualityOk: false,
        faceWidth: bw,
        faceHeight: bh,
      );
    }

    // Closed-form 2D SimilarityTransform (Umeyama) from 5 landmarks to ARCFACE_DST
    const n = 5;
    var sxm = 0.0, sym = 0.0, dxm = 0.0, dym = 0.0;
    for (var i = 0; i < n; i++) {
      sxm += kps[i][0];
      sym += kps[i][1];
      dxm += arcfaceDst[i][0];
      dym += arcfaceDst[i][1];
    }
    sxm /= n;
    sym /= n;
    dxm /= n;
    dym /= n;

    var denom = 0.0, numA = 0.0, numB = 0.0;
    for (var i = 0; i < n; i++) {
      final sx = kps[i][0] - sxm;
      final sy = kps[i][1] - sym;
      final dx = arcfaceDst[i][0] - dxm;
      final dy = arcfaceDst[i][1] - dym;
      denom += sx * sx + sy * sy;
      numA += sx * dx + sy * dy;
      numB += sx * dy - sy * dx;
    }

    if (denom <= 1e-12) {
      return _CropPreparation(
        recBlob: Float32List(0),
        blurVar: blurVar,
        luma: meanLum,
        qualityOk: false,
        faceWidth: bw,
        faceHeight: bh,
      );
    }

    final a = numA / denom;
    final b = numB / denom;
    final tx = dxm - (a * sxm - b * sym);
    final ty = dym - (b * sxm + a * sym);
    final det = a * a + b * b;

    if (det <= 1e-12) {
      return _CropPreparation(
        recBlob: Float32List(0),
        blurVar: blurVar,
        luma: meanLum,
        qualityOk: false,
        faceWidth: bw,
        faceHeight: bh,
      );
    }

    // Bilinear warp into [1, 3, 112, 112] normalized with (v - 127.5)/128.0
    const dstSize = 112;
    const plane = dstSize * dstSize;
    final recBlob = Float32List(3 * plane);

    for (var v = 0; v < dstSize; v++) {
      for (var u = 0; u < dstSize; u++) {
        final ux = u - tx;
        final vy = v - ty;
        final sx = (a * ux + b * vy) / det;
        final sy = (-b * ux + a * vy) / det;
        final x0 = sx.floor();
        final y0 = sy.floor();
        final x1 = x0 + 1;
        final y1 = y0 + 1;
        final wx = sx - x0;
        final wy = sy - y0;
        final outIdx = v * dstSize + u;

        for (var c = 0; c < 3; c++) {
          final p00 = (x0 >= 0 && x0 < imgW && y0 >= 0 && y0 < imgH)
              ? rgb[(y0 * imgW + x0) * 3 + c].toDouble()
              : 0.0;
          final p10 = (x1 >= 0 && x1 < imgW && y0 >= 0 && y0 < imgH)
              ? rgb[(y0 * imgW + x1) * 3 + c].toDouble()
              : 0.0;
          final p01 = (x0 >= 0 && x0 < imgW && y1 >= 0 && y1 < imgH)
              ? rgb[(y1 * imgW + x0) * 3 + c].toDouble()
              : 0.0;
          final p11 = (x1 >= 0 && x1 < imgW && y1 >= 0 && y1 < imgH)
              ? rgb[(y1 * imgW + x1) * 3 + c].toDouble()
              : 0.0;
          final val = ((1.0 - wy) * ((1.0 - wx) * p00 + wx * p10) +
                  wy * ((1.0 - wx) * p01 + wx * p11))
              .round()
              .clamp(0, 255);
          recBlob[c * plane + outIdx] = (val - 127.5) / 128.0;
        }
      }
    }

    return _CropPreparation(
      recBlob: recBlob,
      blurVar: blurVar,
      luma: meanLum,
      qualityOk: true,
      faceWidth: bw,
      faceHeight: bh,
    );
  }
}

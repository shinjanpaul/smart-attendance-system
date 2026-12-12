import * as ort from 'onnxruntime-web';

export interface BrowserFaceResult {
  bbox: [number, number, number, number];
  det_score: number;
  blur_score: number;
  luminance: number;
  face_width: number;
  face_height: number;
  quality_score: number;
  embedding: number[];
}

export interface ModelLoadProgress {
  step: string;
  status: string;
  loadedBytes: number;
  totalBytes: number;
  percent: number;
}

const MODEL_BASE_URL = 'https://ymcakklhzkuylowlhzms.supabase.co/storage/v1/object/public/insightface-models/';
const MANIFEST_URL = `${MODEL_BASE_URL}buffalo_l/manifest.json`;
const ORT_WASM_PATHS = 'https://cdn.jsdelivr.net/npm/onnxruntime-web@1.20.1/dist/';
const IDB_NAME = 'veriface_insightface_cache_v1';
const IDB_STORE = 'models';
const IDB_KEY = 'buffalo_l_v1';

const DET_THRESH = 0.5;
const MIN_FACE_SIZE = 40;
const MIN_BLUR_VAR = 25.0;
const MIN_LUM = 18.0;
const MAX_LUM = 245.0;
const ARCFACE_DST: [number, number][] = [
  [38.2946, 51.6963],
  [73.5318, 51.5014],
  [56.0252, 71.7366],
  [41.5493, 92.3655],
  [70.7299, 92.2041],
];

let detSession: ort.InferenceSession | null = null;
let recSession: ort.InferenceSession | null = null;
let initPromise: Promise<void> | null = null;

interface CachedRecord {
  det_10g: ArrayBuffer;
  w600k_r50: ArrayBuffer;
  det_sha256?: string;
  w_sha256?: string;
  cachedAt: number;
}

function openModelDB(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    if (!window.indexedDB) {
      reject(new Error('IndexedDB unavailable'));
      return;
    }
    const req = indexedDB.open(IDB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(IDB_STORE)) {
        db.createObjectStore(IDB_STORE);
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error || new Error('IndexedDB open failed'));
  });
}

async function getCachedModels(): Promise<CachedRecord | null> {
  try {
    const db = await openModelDB();
    return await new Promise((resolve) => {
      const tx = db.transaction(IDB_STORE, 'readonly');
      const req = tx.objectStore(IDB_STORE).get(IDB_KEY);
      req.onsuccess = () => resolve((req.result as CachedRecord) || null);
      req.onerror = () => resolve(null);
    });
  } catch {
    return null;
  }
}

async function saveCachedModels(record: CachedRecord): Promise<void> {
  try {
    const db = await openModelDB();
    await new Promise<void>((resolve) => {
      const tx = db.transaction(IDB_STORE, 'readwrite');
      tx.objectStore(IDB_STORE).put(record, IDB_KEY);
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
  } catch {
    // Ignore storage quota errors
  }
}

async function sha256Hex(uint8Arr: Uint8Array): Promise<string | null> {
  if (!window.crypto?.subtle) return null;
  const copy = new Uint8Array(uint8Arr);
  const buf = await window.crypto.subtle.digest('SHA-256', copy.buffer);
  return Array.from(new Uint8Array(buf))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

async function fetchWithProgress(url: string, onBytes: (n: number) => void): Promise<Uint8Array> {
  const res = await fetch(url, { mode: 'cors', cache: 'force-cache' });
  if (!res.ok) throw new Error(`HTTP ${res.status} fetching ${url}`);
  if (!res.body?.getReader) {
    const arr = new Uint8Array(await res.arrayBuffer());
    onBytes(arr.length);
    return arr;
  }
  const reader = res.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    total += value.length;
    onBytes(value.length);
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    merged.set(c, offset);
    offset += c.length;
  }
  return merged;
}

export async function ensureInsightFaceReady(
  onProgress?: (p: ModelLoadProgress) => void
): Promise<void> {
  if (detSession && recSession) return;
  if (!initPromise) {
    initPromise = (async () => {
      ort.env.wasm.wasmPaths = ORT_WASM_PATHS;
      ort.env.wasm.simd = true;
      ort.env.wasm.numThreads = self.crossOriginIsolated ? Math.min(4, navigator.hardwareConcurrency || 2) : 1;

      const emit = (step: string, status: string, loaded: number, total: number) => {
        onProgress?.({
          step,
          status,
          loadedBytes: loaded,
          totalBytes: total,
          percent: total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0,
        });
      };

      emit('Checking Cache', 'Looking for cached buffalo_l model in IndexedDB...', 0, 191307687);
      let cached = await getCachedModels();
      if (!cached?.det_10g || !cached?.w600k_r50) {
        const manRes = await fetch(MANIFEST_URL, { mode: 'cors', cache: 'no-cache' });
        if (!manRes.ok) throw new Error(`Manifest fetch failed (${manRes.status})`);
        const manifest = await manRes.json();
        const totalBytes = (manifest.det_10g.size || 0) + (manifest.w600k_r50.size || 0);
        let downloaded = 0;

        const detBytes = await fetchWithProgress(`${MODEL_BASE_URL}${manifest.det_10g.path}`, (n) => {
          downloaded += n;
          emit('Downloading Detector (det_10g.onnx)', 'Downloading buffalo_l once for browser cache...', downloaded, totalBytes);
        });
        const detHash = await sha256Hex(detBytes);
        if (detHash && detHash !== manifest.det_10g.sha256) {
          throw new Error('det_10g.onnx checksum mismatch');
        }

        const parts = manifest.w600k_r50.parts as Array<{ path: string; size: number; sha256: string }>;
        const partBuffers: Uint8Array[] = new Array(parts.length);
        let nextIdx = 0;
        const worker = async () => {
          while (nextIdx < parts.length) {
            const idx = nextIdx++;
            const p = parts[idx];
            const buf = await fetchWithProgress(`${MODEL_BASE_URL}${p.path}`, (n) => {
              downloaded += n;
              emit(`Downloading Recognizer (${idx + 1}/${parts.length})`, 'Downloading buffalo_l once for browser cache...', downloaded, totalBytes);
            });
            const h = await sha256Hex(buf);
            if (h && h !== p.sha256) throw new Error(`Chunk ${p.path} checksum mismatch`);
            partBuffers[idx] = buf;
          }
        };
        await Promise.all([worker(), worker(), worker()]);

        const recBytes = new Uint8Array(manifest.w600k_r50.size);
        let off = 0;
        for (const pb of partBuffers) {
          recBytes.set(pb, off);
          off += pb.length;
        }
        const recHash = await sha256Hex(recBytes);
        if (recHash && recHash !== manifest.w600k_r50.sha256) {
          throw new Error('w600k_r50.onnx checksum mismatch');
        }

        cached = {
          det_10g: detBytes.buffer.slice(detBytes.byteOffset, detBytes.byteOffset + detBytes.byteLength) as ArrayBuffer,
          w600k_r50: recBytes.buffer.slice(recBytes.byteOffset, recBytes.byteOffset + recBytes.byteLength) as ArrayBuffer,
          det_sha256: manifest.det_10g.sha256,
          w_sha256: manifest.w600k_r50.sha256,
          cachedAt: Date.now(),
        };
        await saveCachedModels(cached);
      }

      emit('Compiling Sessions', 'Initializing SCRFD & ArcFace ONNX sessions...', 1, 1);
      const opts: ort.InferenceSession.SessionOptions = { executionProviders: ['wasm'], graphOptimizationLevel: 'all' };
      detSession = await ort.InferenceSession.create(new Uint8Array(cached.det_10g), opts);
      recSession = await ort.InferenceSession.create(new Uint8Array(cached.w600k_r50), opts);
      emit('Ready', 'InsightFace buffalo_l ready in browser!', 1, 1);
    })().catch((err) => {
      initPromise = null;
      detSession = null;
      recSession = null;
      throw err;
    });
  }
  await initPromise;
}

async function sourceToCanvas(source: File | Blob | HTMLVideoElement | HTMLCanvasElement, maxDim = 1280): Promise<HTMLCanvasElement | null> {
  if (source instanceof HTMLCanvasElement) return source;
  if (source instanceof HTMLVideoElement) {
    let w = source.videoWidth;
    let h = source.videoHeight;
    if (!w || !h) return null;
    if (Math.max(w, h) > maxDim) {
      const s = maxDim / Math.max(w, h);
      w = Math.max(1, Math.round(w * s));
      h = Math.max(1, Math.round(h * s));
    }
    const c = document.createElement('canvas');
    c.width = w;
    c.height = h;
    c.getContext('2d')?.drawImage(source, 0, 0, w, h);
    return c;
  }
  const bmp = await createImageBitmap(source, { imageOrientation: 'from-image' });
  let w = bmp.width;
  let h = bmp.height;
  if (Math.max(w, h) > maxDim) {
    const s = maxDim / Math.max(w, h);
    w = Math.max(1, Math.round(w * s));
    h = Math.max(1, Math.round(h * s));
  }
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  c.getContext('2d')?.drawImage(bmp, 0, 0, w, h);
  bmp.close();
  return c;
}

interface RawDet {
  score: number;
  bbox: [number, number, number, number];
  kps: [number, number][];
}

function nms(dets: RawDet[], iouThresh = 0.4): RawDet[] {
  const order = dets.map((_, i) => i).sort((a, b) => dets[b].score - dets[a].score);
  const keep: RawDet[] = [];
  const suppressed = new Uint8Array(dets.length);
  for (let i = 0; i < order.length; i++) {
    const idx = order[i];
    if (suppressed[idx]) continue;
    keep.push(dets[idx]);
    const a = dets[idx].bbox;
    const areaA = Math.max(0, a[2] - a[0] + 1) * Math.max(0, a[3] - a[1] + 1);
    for (let j = i + 1; j < order.length; j++) {
      const idx2 = order[j];
      if (suppressed[idx2]) continue;
      const b = dets[idx2].bbox;
      const inter = Math.max(0, Math.min(a[2], b[2]) - Math.max(a[0], b[0]) + 1) *
        Math.max(0, Math.min(a[3], b[3]) - Math.max(a[1], b[1]) + 1);
      const areaB = Math.max(0, b[2] - b[0] + 1) * Math.max(0, b[3] - b[1] + 1);
      if (inter / (areaA + areaB - inter) > iouThresh) suppressed[idx2] = 1;
    }
  }
  return keep;
}

async function detectSCRFD(canvas: HTMLCanvasElement): Promise<RawDet[]> {
  if (!detSession) throw new Error('Detector session not ready');
  const target = 640;
  const imRatio = canvas.height / canvas.width;
  const newH = imRatio > 1.0 ? target : Math.floor(target * imRatio);
  const newW = imRatio > 1.0 ? Math.floor(target / imRatio) : target;
  const detScale = newH / canvas.height;

  const detCanvas = document.createElement('canvas');
  detCanvas.width = target;
  detCanvas.height = target;
  const ctx = detCanvas.getContext('2d', { willReadFrequently: true })!;
  ctx.fillStyle = '#000000';
  ctx.fillRect(0, 0, target, target);
  ctx.drawImage(canvas, 0, 0, newW, newH);
  const rgba = ctx.getImageData(0, 0, target, target).data;

  const blob = new Float32Array(3 * target * target);
  const plane = target * target;
  for (let i = 0; i < plane; i++) {
    const p = i * 4;
    blob[i] = (rgba[p] - 127.5) / 128.0;
    blob[plane + i] = (rgba[p + 1] - 127.5) / 128.0;
    blob[2 * plane + i] = (rgba[p + 2] - 127.5) / 128.0;
  }

  const tensor = new ort.Tensor('float32', blob, [1, 3, target, target]);
  const results = await detSession.run({ [detSession.inputNames[0]]: tensor });
  const outNames = detSession.outputNames;
  const strides = [8, 16, 32];
  const fmc = 3;
  const numAnchors = 2;
  const dets: RawDet[] = [];

  for (let sIdx = 0; sIdx < fmc; sIdx++) {
    const stride = strides[sIdx];
    const scores = results[outNames[sIdx]].data as Float32Array;
    const bboxPreds = results[outNames[sIdx + fmc]].data as Float32Array;
    const kpsPreds = results[outNames[sIdx + fmc * 2]].data as Float32Array;
    const gridW = Math.floor(target / stride);
    for (let i = 0; i < scores.length; i++) {
      const score = scores[i];
      if (score < DET_THRESH) continue;
      const cellIdx = Math.floor(i / numAnchors);
      const gy = Math.floor(cellIdx / gridW);
      const gx = cellIdx % gridW;
      const cx = gx * stride;
      const cy = gy * stride;
      const bOff = i * 4;
      const kOff = i * 10;
      const kps: [number, number][] = [];
      for (let k = 0; k < 5; k++) {
        kps.push([(cx + kpsPreds[kOff + 2 * k] * stride) / detScale, (cy + kpsPreds[kOff + 2 * k + 1] * stride) / detScale]);
      }
      dets.push({
        score,
        bbox: [
          (cx - bboxPreds[bOff] * stride) / detScale,
          (cy - bboxPreds[bOff + 1] * stride) / detScale,
          (cx + bboxPreds[bOff + 2] * stride) / detScale,
          (cy + bboxPreds[bOff + 3] * stride) / detScale,
        ],
        kps,
      });
    }
  }
  return nms(dets, 0.4);
}

function estimateSimilarity(srcPts: [number, number][], dstPts: [number, number][]) {
  const n = srcPts.length;
  let sxm = 0, sym = 0, dxm = 0, dym = 0;
  for (let i = 0; i < n; i++) {
    sxm += srcPts[i][0]; sym += srcPts[i][1];
    dxm += dstPts[i][0]; dym += dstPts[i][1];
  }
  sxm /= n; sym /= n; dxm /= n; dym /= n;
  let denom = 0, numA = 0, numB = 0;
  for (let i = 0; i < n; i++) {
    const sx = srcPts[i][0] - sxm;
    const sy = srcPts[i][1] - sym;
    const dx = dstPts[i][0] - dxm;
    const dy = dstPts[i][1] - dym;
    denom += sx * sx + sy * sy;
    numA += sx * dx + sy * dy;
    numB += sx * dy - sy * dx;
  }
  const a = numA / denom;
  const b = numB / denom;
  return { a, b, tx: dxm - (a * sxm - b * sym), ty: dym - (b * sxm + a * sym) };
}

function warpAffine112(rgba: Uint8ClampedArray, srcW: number, srcH: number, tform: { a: number; b: number; tx: number; ty: number }) {
  const dstSize = 112;
  const out = new Uint8Array(dstSize * dstSize * 3);
  const { a, b, tx, ty } = tform;
  const det = a * a + b * b;
  if (det <= 1e-12) return out;
  for (let v = 0; v < dstSize; v++) {
    for (let u = 0; u < dstSize; u++) {
      const ux = u - tx;
      const vy = v - ty;
      const sx = (a * ux + b * vy) / det;
      const sy = (-b * ux + a * vy) / det;
      const x0 = Math.floor(sx), y0 = Math.floor(sy);
      const x1 = x0 + 1, y1 = y0 + 1;
      const wx = sx - x0, wy = sy - y0;
      const outIdx = (v * dstSize + u) * 3;
      for (let c = 0; c < 3; c++) {
        const p00 = x0 >= 0 && x0 < srcW && y0 >= 0 && y0 < srcH ? rgba[(y0 * srcW + x0) * 4 + c] : 0;
        const p10 = x1 >= 0 && x1 < srcW && y0 >= 0 && y0 < srcH ? rgba[(y0 * srcW + x1) * 4 + c] : 0;
        const p01 = x0 >= 0 && x0 < srcW && y1 >= 0 && y1 < srcH ? rgba[(y1 * srcW + x0) * 4 + c] : 0;
        const p11 = x1 >= 0 && x1 < srcW && y1 >= 0 && y1 < srcH ? rgba[(y1 * srcW + x1) * 4 + c] : 0;
        out[outIdx + c] = Math.max(0, Math.min(255, Math.round((1 - wy) * ((1 - wx) * p00 + wx * p10) + wy * ((1 - wx) * p01 + wx * p11))));
      }
    }
  }
  return out;
}

export async function analyzeImageInBrowser(
  source: File | Blob | HTMLVideoElement | HTMLCanvasElement,
  options: { fastMode?: boolean; strictQuality?: boolean } = {}
): Promise<BrowserFaceResult[]> {
  await ensureInsightFaceReady();
  if (!recSession) throw new Error('Recognition session not ready');
  const canvas = await sourceToCanvas(source, options.fastMode ? 800 : 1280);
  if (!canvas) return [];
  const faces = await detectSCRFD(canvas);
  if (!faces.length) return [];

  const rgba = canvas.getContext('2d', { willReadFrequently: true })!.getImageData(0, 0, canvas.width, canvas.height).data;
  const results: BrowserFaceResult[] = [];

  for (const f of faces) {
    const x1 = Math.max(0, Math.min(canvas.width, Math.round(f.bbox[0])));
    const y1 = Math.max(0, Math.min(canvas.height, Math.round(f.bbox[1])));
    const x2 = Math.max(x1, Math.min(canvas.width, Math.round(f.bbox[2])));
    const y2 = Math.max(y1, Math.min(canvas.height, Math.round(f.bbox[3])));
    const bw = x2 - x1;
    const bh = y2 - y1;
    if (f.score < DET_THRESH || bw < MIN_FACE_SIZE || bh < MIN_FACE_SIZE) continue;

    const gray = new Float32Array(112 * 112);
    let sumLum = 0;
    for (let v = 0; v < 112; v++) {
      const sy = Math.min(canvas.height - 1, Math.floor(y1 + (v + 0.5) * (bh / 112)));
      for (let u = 0; u < 112; u++) {
        const sx = Math.min(canvas.width - 1, Math.floor(x1 + (u + 0.5) * (bw / 112)));
        const idx = (sy * canvas.width + sx) * 4;
        const lum = 0.299 * rgba[idx] + 0.587 * rgba[idx + 1] + 0.114 * rgba[idx + 2];
        gray[v * 112 + u] = lum;
        sumLum += lum;
      }
    }
    const meanLum = sumLum / (112 * 112);
    if (meanLum < MIN_LUM || meanLum > MAX_LUM) continue;

    let lapSum = 0, lapSqSum = 0, lapN = 0;
    for (let y = 1; y < 111; y++) {
      for (let x = 1; x < 111; x++) {
        const p = y * 112 + x;
        const lap = gray[p - 112] + gray[p + 112] + gray[p - 1] + gray[p + 1] - 4 * gray[p];
        lapSum += lap;
        lapSqSum += lap * lap;
        lapN++;
      }
    }
    const lapMean = lapSum / lapN;
    const blurVar = Math.max(0, lapSqSum / lapN - lapMean * lapMean);
    if (options.strictQuality && blurVar < MIN_BLUR_VAR) continue;

    const tform = estimateSimilarity(f.kps, ARCFACE_DST);
    const crop112 = warpAffine112(rgba, canvas.width, canvas.height, tform);
    const recBlob = new Float32Array(3 * 112 * 112);
    const pSize = 112 * 112;
    for (let i = 0; i < pSize; i++) {
      recBlob[i] = (crop112[i * 3] - 127.5) / 127.5;
      recBlob[pSize + i] = (crop112[i * 3 + 1] - 127.5) / 127.5;
      recBlob[2 * pSize + i] = (crop112[i * 3 + 2] - 127.5) / 127.5;
    }
    const recTensor = new ort.Tensor('float32', recBlob, [1, 3, 112, 112]);
    const recOut = await recSession.run({ [recSession.inputNames[0]]: recTensor });
    const rawEmb = recOut[recSession.outputNames[0]].data as Float32Array;
    let sumSq = 0;
    for (let i = 0; i < rawEmb.length; i++) sumSq += rawEmb[i] * rawEmb[i];
    const norm = Math.sqrt(sumSq);
    if (norm <= 1e-8) continue;
    const embedding = Array.from(rawEmb, (v) => Number((v / norm).toFixed(6)));

    results.push({
      bbox: [x1, y1, bw, bh],
      det_score: Number(f.score.toFixed(4)),
      blur_score: Number(blurVar.toFixed(2)),
      luminance: Number(meanLum.toFixed(2)),
      face_width: bw,
      face_height: bh,
      quality_score: Number((0.5 * f.score + 0.3 * Math.min(1, Math.min(bw, bh) / 220) + 0.2 * Math.min(1, blurVar / 300)).toFixed(4)),
      embedding,
    });
  }
  return results;
}

package com.flashassistant.core

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.Path
import android.graphics.PointF
import android.graphics.Rect
import android.graphics.RectF
import android.util.Base64
import com.google.mediapipe.framework.image.BitmapImageBuilder
import com.google.mediapipe.framework.image.ByteBufferExtractor
import com.google.mediapipe.tasks.core.BaseOptions
import com.google.mediapipe.tasks.vision.core.RunningMode
import com.google.mediapipe.tasks.vision.facelandmarker.FaceLandmarker
import com.google.mediapipe.tasks.vision.imagesegmenter.ImageSegmenter
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.hypot
import kotlin.math.ln
import kotlin.math.log2
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.sqrt

/**
 * 安卓纯离线视觉 ROI 管线（与 src/vision.py 1:1 对齐）：
 * - 同源线性解码图 + 0°/90°/270° 侧躺旋转自检与坐标逆映射
 * - 双图微晃平移对齐（人脸中心优先 + 降采样灰度块匹配兜底）
 * - selfie_multiclass 剔除头发(1)/饰品(5) + 亮度双端截尾净化抗刘海油光
 * - 轮廓光向内安全缩进防背景冲光渗边 + 增量优先采样 + 支持 same_as_key
 * - 全身景别上亮下暗均匀度诊断
 * - 手动 4 区归一化圆形 ROI 毫秒级重采样
 */
class VisionPipeline(private val context: Context) {

    data class PairExtractResult(
        val measurement: LightingSolver.MeasurementInput,
        val overlayUrl: String,
        val zoomUrl: String,
        val cleanPreviewUrl: String,
        val rois: JSONObject,
        val shiftDx: Int,
        val shiftDy: Int
    )

    data class SingleExtractResult(
        val data: JSONObject,
        val overlayUrl: String,
        val zoomUrl: String,
        val cleanPreviewUrl: String,
        val rois: JSONObject
    )

    private data class SegResult(
        val fg: BooleanArray,
        val catMask: ByteArray
    )

    private data class FaceROIs(
        val leftPoly: List<PointF>,
        val rightPoly: List<PointF>,
        val center: PointF,
        val bbox: RectF,
        val detected: Boolean
    )

    private var faceLandmarker: FaceLandmarker? = null
    private var segmenter: ImageSegmenter? = null

    private val cheekAIdx = intArrayOf(50, 117, 118, 101, 205, 187, 123)
    private val cheekBIdx = intArrayOf(280, 346, 347, 330, 425, 411, 352)
    private val faceOvalIdx = intArrayOf(
        10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288,
        397, 365, 379, 378, 400, 377, 152, 148, 176, 149, 150, 136,
        172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109
    )

    private val colBg = Color.rgb(0, 200, 255)
    private val colKey = Color.rgb(61, 220, 132)
    private val colShadow = Color.rgb(255, 138, 61)
    private val colRim = Color.rgb(255, 77, 255)

    private fun getFaceLandmarker(): FaceLandmarker {
        faceLandmarker?.let { return it }
        val opts = FaceLandmarker.FaceLandmarkerOptions.builder()
            .setBaseOptions(BaseOptions.builder().setModelAssetPath("models/face_landmarker.task").build())
            .setRunningMode(RunningMode.IMAGE)
            .setNumFaces(3)
            .setMinFaceDetectionConfidence(0.20f)
            .setMinFacePresenceConfidence(0.20f)
            .build()
        return FaceLandmarker.createFromOptions(context, opts).also { faceLandmarker = it }
    }

    private fun getSegmenter(): ImageSegmenter {
        segmenter?.let { return it }
        val opts = ImageSegmenter.ImageSegmenterOptions.builder()
            .setBaseOptions(BaseOptions.builder().setModelAssetPath("models/selfie_multiclass_256x256.tflite").build())
            .setRunningMode(RunningMode.IMAGE)
            .setOutputCategoryMask(true)
            .build()
        return ImageSegmenter.createFromOptions(context, opts).also { segmenter = it }
    }

    private fun makeLiftedCopy(bmp: Bitmap): Bitmap {
        val w = bmp.width
        val h = bmp.height
        val pixels = IntArray(w * h)
        bmp.getPixels(pixels, 0, w, 0, 0, w, h)
        val samples = IntArray((w * h + 15) / 16)
        var si = 0
        for (i in pixels.indices step 16) {
            val p = pixels[i]
            samples[si++] = ((Color.red(p) * 21 + Color.green(p) * 72 + Color.blue(p) * 7) / 100)
        }
        val med = samples.copyOf(si).sortedArray().let { it[it.size / 2].toDouble() }
        if (med >= 85.0) return bmp
        val gamma = (ln(0.45) / ln(max(med / 255.0, 0.02))).coerceIn(0.32, 0.85)
        val lut = IntArray(256) { i -> ((i / 255.0).pow(gamma) * 255.0).roundToInt().coerceIn(0, 255) }
        for (i in pixels.indices) {
            val p = pixels[i]
            pixels[i] = Color.rgb(lut[Color.red(p)], lut[Color.green(p)], lut[Color.blue(p)])
        }
        return Bitmap.createBitmap(pixels, w, h, Bitmap.Config.ARGB_8888)
    }

    /** 保留原始语义类别（0=背景, 1=头发, 2=身体皮肤, 3=脸部皮肤, 4=衣服, 5=其他）。 */
    private fun segmentMulticlass(bmp: Bitmap, targetW: Int, targetH: Int): SegResult {
        val mpImg = BitmapImageBuilder(bmp).build()
        val result = getSegmenter().segment(mpImg)
        val maskOpt = result.categoryMask()
        val fg = BooleanArray(targetW * targetH)
        val catOut = ByteArray(targetW * targetH)
        if (!maskOpt.isPresent) return SegResult(fg, catOut)
        val maskImg = maskOpt.get()
        val mw = maskImg.width
        val mh = maskImg.height
        val buf = ByteBufferExtractor.extract(maskImg)
        buf.rewind()
        val cat = ByteArray(mw * mh)
        buf.get(cat)
        for (y in 0 until targetH) {
            val my = (y.toLong() * mh / targetH).toInt().coerceIn(0, mh - 1)
            val mRow = my * mw
            val tRow = y * targetW
            for (x in 0 until targetW) {
                val mx = (x.toLong() * mw / targetW).toInt().coerceIn(0, mw - 1)
                val v = cat[mRow + mx].toInt() and 0xFF
                catOut[tRow + x] = v.toByte()
                fg[tRow + x] = v > 0
            }
        }
        return SegResult(fg, catOut)
    }

    private fun convexHullShrink(pts: List<PointF>, factor: Float = 0.80f): List<PointF> {
        val sorted = pts.sortedWith(compareBy({ it.x }, { it.y }))
        if (sorted.size < 3) return sorted
        fun cross(o: PointF, a: PointF, b: PointF): Float = (a.x - o.x) * (b.y - o.y) - (a.y - o.y) * (b.x - o.x)
        val lower = mutableListOf<PointF>()
        for (p in sorted) {
            while (lower.size >= 2 && cross(lower[lower.size - 2], lower[lower.size - 1], p) <= 0f) lower.removeAt(lower.lastIndex)
            lower.add(p)
        }
        val upper = mutableListOf<PointF>()
        for (p in sorted.asReversed()) {
            while (upper.size >= 2 && cross(upper[upper.size - 2], upper[upper.size - 1], p) <= 0f) upper.removeAt(upper.lastIndex)
            upper.add(p)
        }
        lower.removeAt(lower.lastIndex)
        upper.removeAt(upper.lastIndex)
        val hull = lower + upper
        val cx = hull.map { it.x }.average().toFloat()
        val cy = hull.map { it.y }.average().toFloat()
        return hull.map { PointF(cx + (it.x - cx) * factor, cy + (it.y - cy) * factor) }
    }

    private fun mapPtFromRotated(p: PointF, rotDeg: Int, origW: Int, origH: Int): PointF {
        return when (rotDeg) {
            90 -> PointF(
                p.y.coerceIn(0f, (origW - 1).toFloat()),
                (origH - 1 - p.x).coerceIn(0f, (origH - 1).toFloat())
            )
            270 -> PointF(
                (origW - 1 - p.y).coerceIn(0f, (origW - 1).toFloat()),
                p.x.coerceIn(0f, (origH - 1).toFloat())
            )
            else -> p
        }
    }

    private fun rotateMaskCw(src: BooleanArray, w: Int, h: Int, rotDeg: Int): BooleanArray {
        val out = BooleanArray(w * h)
        if (rotDeg == 90) {
            // 新图尺寸为 (h, w)：(x, y) -> (h - 1 - y, x)
            for (y in 0 until h) {
                val rRow = y * w
                for (x in 0 until w) {
                    val nx = h - 1 - y
                    out[x * h + nx] = src[rRow + x]
                }
            }
        } else {
            // 顺时针 270°：(x, y) -> (y, w - 1 - x)
            for (y in 0 until h) {
                val rRow = y * w
                for (x in 0 until w) {
                    val ny = w - 1 - x
                    out[ny * h + y] = src[rRow + x]
                }
            }
        }
        return out
    }

    private fun detectFaceOnCrop(crop: Bitmap, ox: Float, oy: Float, sx: Float, sy: Float, fullW: Int, fullH: Int): FaceROIs? {
        val mpImg = BitmapImageBuilder(crop).build()
        val res = getFaceLandmarker().detect(mpImg)
        val faces = res.faceLandmarks()
        if (faces.isNullOrEmpty()) return null
        val cw = crop.width.toFloat()
        val ch = crop.height.toFloat()
        val best = faces.maxByOrNull { lms ->
            var xMin = Float.MAX_VALUE; var xMax = -Float.MAX_VALUE
            var yMin = Float.MAX_VALUE; var yMax = -Float.MAX_VALUE
            for (lm in lms) {
                val px = lm.x() * cw; val py = lm.y() * ch
                if (px < xMin) xMin = px; if (px > xMax) xMax = px
                if (py < yMin) yMin = py; if (py > yMax) yMax = py
            }
            val area = (xMax - xMin) * (yMax - yMin)
            val cx = 0.5f * (xMin + xMax) / cw
            val cy = 0.5f * (yMin + yMax) / ch
            area * max(0.3f, 1.0f - 0.4f * hypot(cx - 0.5f, cy - 0.45f))
        } ?: return null

        fun pts(idxs: IntArray): List<PointF> = idxs.map { i ->
            PointF(
                (ox + best[i].x() * cw * sx).coerceIn(0f, (fullW - 1).toFloat()),
                (oy + best[i].y() * ch * sy).coerceIn(0f, (fullH - 1).toFloat())
            )
        }

        val pa = convexHullShrink(pts(cheekAIdx), 0.80f)
        val pb = convexHullShrink(pts(cheekBIdx), 0.80f)
        val (leftPoly, rightPoly) = if (pa.map { it.x }.average() <= pb.map { it.x }.average()) pa to pb else pb to pa
        val oval = pts(faceOvalIdx)
        val bbox = RectF(
            oval.minOf { it.x }, oval.minOf { it.y },
            oval.maxOf { it.x }, oval.maxOf { it.y }
        )
        return FaceROIs(leftPoly, rightPoly, PointF(bbox.centerX(), bbox.centerY()), bbox, true)
    }

    private fun detectFaceUpright(bmp: Bitmap, fg: BooleanArray, w: Int, h: Int): FaceROIs? {
        detectFaceOnCrop(bmp, 0f, 0f, 1f, 1f, w, h)?.let { return it }

        val boxes = mutableListOf<Rect>()
        var fx1 = w; var fx2 = 0; var fy1 = h; var fy2 = 0; var cnt = 0
        for (y in 0 until h step 2) {
            val row = y * w
            for (x in 0 until w step 2) {
                if (fg[row + x]) {
                    if (x < fx1) fx1 = x; if (x > fx2) fx2 = x
                    if (y < fy1) fy1 = y; if (y > fy2) fy2 = y
                    cnt++
                }
            }
        }
        if (cnt > 200 && fx2 > fx1 && fy2 > fy1) {
            val fw = fx2 - fx1; val fh = fy2 - fy1
            boxes.add(
                Rect(
                    max(0, fx1 - (fw * 0.1f).toInt()),
                    max(0, fy1 - (fh * 0.08f).toInt()),
                    min(w, fx2 + (fw * 0.1f).toInt()),
                    min(h, fy1 + (fh * 0.45f).toInt())
                )
            )
        }
        boxes.add(Rect((w * 0.2f).toInt(), (h * 0.1f).toInt(), (w * 0.85f).toInt(), (h * 0.5f).toInt()))

        for (r in boxes) {
            if (r.width() < 60 || r.height() < 60) continue
            val crop = Bitmap.createBitmap(bmp, r.left, r.top, r.width(), r.height())
            val scale = max(1f, 768f / max(crop.width, crop.height))
            val scaled = if (scale > 1.05f) {
                Bitmap.createScaledBitmap(crop, (crop.width * scale).roundToInt(), (crop.height * scale).roundToInt(), true)
            } else crop
            val hit = detectFaceOnCrop(
                scaled, r.left.toFloat(), r.top.toFloat(),
                r.width().toFloat() / scaled.width, r.height().toFloat() / scaled.height, w, h
            )
            if (hit != null) return hit
        }
        return null
    }

    /** 侧躺旋转自检（0° -> 90° -> 270°）并精确逆映射回原图坐标。 */
    private fun detectFaceWithRotation(bmp: Bitmap, fg: BooleanArray, w: Int, h: Int): FaceROIs? {
        detectFaceUpright(bmp, fg, w, h)?.let { return it }

        for (rotDeg in intArrayOf(90, 270)) {
            val mat = Matrix().apply { postRotate(rotDeg.toFloat()) }
            val rBmp = Bitmap.createBitmap(bmp, 0, 0, w, h, mat, true)
            val rFg = rotateMaskCw(fg, w, h, rotDeg)
            val hit = detectFaceUpright(rBmp, rFg, rBmp.width, rBmp.height)
            rBmp.recycle()
            if (hit != null) {
                val lp0 = hit.leftPoly.map { mapPtFromRotated(it, rotDeg, w, h) }
                val rp0 = hit.rightPoly.map { mapPtFromRotated(it, rotDeg, w, h) }
                val (lp, rp) = if (lp0.map { it.x }.average() <= rp0.map { it.x }.average()) lp0 to rp0 else rp0 to lp0
                val corners = listOf(
                    PointF(hit.bbox.left, hit.bbox.top),
                    PointF(hit.bbox.right, hit.bbox.top),
                    PointF(hit.bbox.right, hit.bbox.bottom),
                    PointF(hit.bbox.left, hit.bbox.bottom)
                ).map { mapPtFromRotated(it, rotDeg, w, h) }
                val box = RectF(
                    corners.minOf { it.x }, corners.minOf { it.y },
                    corners.maxOf { it.x }, corners.maxOf { it.y }
                )
                val ctr = mapPtFromRotated(hit.center, rotDeg, w, h)
                return FaceROIs(lp, rp, ctr, box, true)
            }
        }
        return null
    }

    private fun fallbackFace(w: Int, h: Int): FaceROIs {
        val cx = w * 0.5f; val cy = h * 0.30f
        val dx = w * 0.04f; val dy = h * 0.03f
        val l = listOf(PointF(cx - 2 * dx, cy - dy), PointF(cx - 0.4f * dx, cy - dy), PointF(cx - 0.4f * dx, cy + dy), PointF(cx - 2 * dx, cy + dy))
        val r = listOf(PointF(cx + 0.4f * dx, cy - dy), PointF(cx + 2 * dx, cy - dy), PointF(cx + 2 * dx, cy + dy), PointF(cx + 0.4f * dx, cy + dy))
        return FaceROIs(l, r, PointF(cx, cy), RectF(cx - 3 * dx, cy - 3 * dy, cx + 3 * dx, cy + 3 * dy), false)
    }

    private fun shiftMask(src: BooleanArray, w: Int, h: Int, dx: Int, dy: Int): BooleanArray {
        if (dx == 0 && dy == 0) return src
        val out = BooleanArray(w * h)
        for (y in 0 until h) {
            val sy = y - dy
            if (sy !in 0 until h) continue
            val sRow = sy * w
            val dRow = y * w
            for (x in 0 until w) {
                val sx = x - dx
                if (sx in 0 until w) out[dRow + x] = src[sRow + sx]
            }
        }
        return out
    }

    /** 暗图未检出脸时的轻量块匹配平移兜底（±6% 画面范围）。 */
    private fun estimateShiftBlock(refBmp: Bitmap, tgtBmp: Bitmap): Pair<Int, Int> {
        val tw = tgtBmp.width; val th = tgtBmp.height
        val sw = 96; val sh = max(32, (sw.toFloat() * th / max(tw, 1)).roundToInt())
        val rS = Bitmap.createScaledBitmap(refBmp, sw, sh, true)
        val tS = Bitmap.createScaledBitmap(tgtBmp, sw, sh, true)
        val rp = IntArray(sw * sh); val tp = IntArray(sw * sh)
        rS.getPixels(rp, 0, sw, 0, 0, sw, sh)
        tS.getPixels(tp, 0, sw, 0, 0, sw, sh)
        rS.recycle(); tS.recycle()
        fun lumaOf(p: Int) = (Color.red(p) * 21 + Color.green(p) * 72 + Color.blue(p) * 7) / 100
        val maxD = max(3, (sw * 0.06f).roundToInt())
        var bestErr = Long.MAX_VALUE; var bestDx = 0; var bestDy = 0
        val y0 = (sh * 0.18).toInt(); val y1 = (sh * 0.82).toInt()
        val x0 = (sw * 0.18).toInt(); val x1 = (sw * 0.82).toInt()
        for (dy in -maxD..maxD) {
            for (dx in -maxD..maxD) {
                var err = 0L; var cnt = 0
                for (y in y0 until y1 step 2) {
                    val sy = y - dy
                    if (sy !in 0 until sh) continue
                    for (x in x0 until x1 step 2) {
                        val sx = x - dx
                        if (sx !in 0 until sw) continue
                        err += abs(lumaOf(tp[y * sw + x]) - lumaOf(rp[sy * sw + sx]))
                        cnt++
                    }
                }
                if (cnt > 20 && err < bestErr) {
                    bestErr = err; bestDx = dx; bestDy = dy
                }
            }
        }
        return (bestDx.toFloat() * tw / sw).roundToInt() to (bestDy.toFloat() * th / sh).roundToInt()
    }

    private fun pointInPoly(px: Float, py: Float, poly: List<PointF>): Boolean {
        var inside = false
        var j = poly.lastIndex
        for (i in poly.indices) {
            val xi = poly[i].x; val yi = poly[i].y
            val xj = poly[j].x; val yj = poly[j].y
            val intersect = ((yi > py) != (yj > py)) && (px < (xj - xi) * (py - yi) / ((yj - yi).takeIf { it != 0f } ?: 1e-6f) + xi)
            if (intersect) inside = !inside
            j = i
        }
        return inside
    }

    /** 脸颊纯皮肤净化：优先用 multiclass 类别剔除头发(1)/饰品(5)，再做亮度双端截尾（去底 15% + 顶 10%）。 */
    private fun sampleCleanSkinPoly(
        yNorm: FloatArray,
        clipMask: ByteArray?,
        catMask: ByteArray?,
        w: Int,
        h: Int,
        poly: List<PointF>
    ): Pair<Double, Double> {
        val x0 = max(0, poly.minOf { it.x }.toInt())
        val x1 = min(w - 1, poly.maxOf { it.x }.toInt())
        val y0 = max(0, poly.minOf { it.y }.toInt())
        val y1 = min(h - 1, poly.maxOf { it.y }.toInt())
        val allVals = mutableListOf<Float>()
        val cleanVals = mutableListOf<Float>()
        var clipCnt = 0
        for (y in y0..y1) {
            val row = y * w
            for (x in x0..x1) {
                if (pointInPoly(x.toFloat(), y.toFloat(), poly)) {
                    val idx = row + x
                    val v = yNorm[idx]
                    allVals.add(v)
                    if (clipMask != null && clipMask[idx].toInt() != 0) clipCnt++
                    val cat = catMask?.get(idx)?.toInt()?.and(0xFF) ?: 3
                    if (cat != 1 && cat != 5) cleanVals.add(v)
                }
            }
        }
        if (allVals.isEmpty()) return 0.1 to 0.0
        val clipPct = clipCnt.toDouble() / allVals.size * 100.0
        val base = if (cleanVals.size >= 20) cleanVals else allVals
        base.sort()
        val med = if (base.size >= 20) {
            val lo = (base.size * 0.15).toInt()
            val hi = (base.size * 0.90).toInt().coerceAtLeast(lo + 1)
            base[(lo + hi) / 2].toDouble()
        } else {
            base[base.size / 2].toDouble()
        }
        return med to clipPct
    }

    private fun sampleCleanSkinCircle(yNorm: FloatArray, clipMask: ByteArray?, w: Int, h: Int, roi: JSONObject): Pair<Double, Double> {
        val cx = (roi.optDouble("x", 0.5).coerceIn(0.0, 1.0) * (w - 1)).roundToInt()
        val cy = (roi.optDouble("y", 0.5).coerceIn(0.0, 1.0) * (h - 1)).roundToInt()
        val rad = max(4, (roi.optDouble("r", 0.05).coerceIn(0.01, 0.45) * min(w, h)).roundToInt())
        val r2 = rad * rad
        val vals = mutableListOf<Float>()
        var clipCnt = 0
        for (y in max(0, cy - rad)..min(h - 1, cy + rad)) {
            val dy = y - cy; val row = y * w
            for (x in max(0, cx - rad)..min(w - 1, cx + rad)) {
                val dx = x - cx
                if (dx * dx + dy * dy <= r2) {
                    vals.add(yNorm[row + x])
                    if (clipMask != null && clipMask[row + x].toInt() != 0) clipCnt++
                }
            }
        }
        if (vals.isEmpty()) return 0.1 to 0.0
        val clipPct = clipCnt.toDouble() / vals.size * 100.0
        vals.sort()
        val med = if (vals.size >= 20) {
            val lo = (vals.size * 0.15).toInt()
            val hi = (vals.size * 0.90).toInt().coerceAtLeast(lo + 1)
            vals[(lo + hi) / 2].toDouble()
        } else vals[vals.size / 2].toDouble()
        return med to clipPct
    }

    private fun sampleBgMedian(yNorm: FloatArray, fg: BooleanArray): Double {
        val vals = mutableListOf<Float>()
        for (i in yNorm.indices step 2) {
            if (!fg[i]) vals.add(yNorm[i])
        }
        if (vals.size < 50) {
            for (i in yNorm.indices step 4) vals.add(yNorm[i])
        }
        vals.sort()
        val cut = (vals.size * 0.95).toInt().coerceIn(1, vals.size)
        return vals[cut / 2].toDouble()
    }

    private fun sampleBgCircle(yNorm: FloatArray, w: Int, h: Int, roi: JSONObject, dx: Int = 0, dy: Int = 0): Double {
        val cx = (roi.optDouble("x", 0.5).coerceIn(0.0, 1.0) * (w - 1)).roundToInt() + dx
        val cy = (roi.optDouble("y", 0.15).coerceIn(0.0, 1.0) * (h - 1)).roundToInt() + dy
        val rad = max(6, (roi.optDouble("r", 0.10).coerceIn(0.01, 0.45) * min(w, h)).roundToInt())
        val r2 = rad * rad
        val vals = mutableListOf<Float>()
        for (y in max(0, cy - rad)..min(h - 1, cy + rad)) {
            val ddy = y - cy; val row = y * w
            for (x in max(0, cx - rad)..min(w - 1, cx + rad)) {
                val ddx = x - cx
                if (ddx * ddx + ddy * ddy <= r2) vals.add(yNorm[row + x])
            }
        }
        if (vals.isEmpty()) return 0.1
        vals.sort()
        val cut = (vals.size * 0.95).toInt().coerceIn(1, vals.size)
        return vals[cut / 2].toDouble()
    }

    private fun resolveRimSide(keySide: String, shadowSide: String, rimSide: String): String = when (rimSide) {
        "same_as_key" -> keySide
        "left", "right" -> rimSide
        else -> shadowSide
    }

    /** 向内安全缩进两步腐蚀构建单边轮廓环带，避开外缘背景冲光渗边。 */
    private fun buildRimMask(
        fg: BooleanArray,
        w: Int,
        h: Int,
        faceBox: RectF,
        keySide: String,
        shadowSide: String,
        rimSide: String
    ): BooleanArray {
        val minDim = min(w, h)
        val inset = max(2, (minDim * 0.004f).roundToInt())
        val band = max(4, (minDim * 0.011f).roundToInt())
        val erodedInset = BooleanArray(w * h)
        for (y in inset until h - inset) {
            val row = y * w
            for (x in inset until w - inset) {
                if (fg[row + x] && fg[row + x - inset] && fg[row + x + inset] &&
                    fg[(y - inset) * w + x] && fg[(y + inset) * w + x]
                ) {
                    erodedInset[row + x] = true
                }
            }
        }
        val fcx = faceBox.centerX()
        val fh = max(60f, faceBox.height())
        val yTop = max(0, (faceBox.top - fh * 0.8f).toInt())
        val yBot = min(h - 1, (faceBox.bottom + fh * 1.6f).toInt())
        val targetSide = resolveRimSide(keySide, shadowSide, rimSide)
        val xStart = if (targetSide == "right") fcx.toInt().coerceIn(0, w - 1) else 0
        val xEnd = if (targetSide == "right") w - 1 else fcx.toInt().coerceIn(0, w - 1)

        val rim = BooleanArray(w * h)
        var cnt = 0
        for (y in yTop..yBot) {
            val row = y * w
            for (x in xStart..xEnd) {
                if (!erodedInset[row + x]) continue
                val isEdge =
                    (x - band < 0 || !erodedInset[row + x - band]) ||
                        (x + band >= w || !erodedInset[row + x + band]) ||
                        (y - band < 0 || !erodedInset[(y - band) * w + x]) ||
                        (y + band >= h || !erodedInset[(y + band) * w + x])
                if (isEdge) {
                    rim[row + x] = true
                    cnt++
                }
            }
        }
        // 回退：若极端小前景内缩为空，改用原前景边缘
        if (cnt < 60) {
            for (y in yTop..yBot) {
                val row = y * w
                for (x in xStart..xEnd) {
                    if (!fg[row + x]) continue
                    val isEdge =
                        (x - band < 0 || !fg[row + x - band]) ||
                            (x + band >= w || !fg[row + x + band]) ||
                            (y - band < 0 || !fg[(y - band) * w + x]) ||
                            (y + band >= h || !fg[(y + band) * w + x])
                    if (isEdge) rim[row + x] = true
                }
            }
        }
        return rim
    }

    private fun sampleRimPairRobust(
        y1: FloatArray,
        clip1: ByteArray,
        mask1: BooleanArray,
        y2: FloatArray,
        mask2: BooleanArray,
        fallbackAmb: Double,
        fallbackTot: Double
    ): Pair<Double, Double> {
        if (y1.size != y2.size || mask1.size != mask2.size) {
            return sampleMaskPct(y1, mask1, 85.0, fallbackAmb) to sampleMaskPct(y2, mask2, 85.0, fallbackTot)
        }
        val pairs = ArrayList<Triple<Float, Float, Float>>() // (v1, v2, delta)
        val v1All = ArrayList<Float>()
        for (i in mask2.indices) {
            if (mask2[i] && mask1[i]) {
                val v1 = y1[i]
                val v2 = y2[i]
                if (clip1[i].toInt() == 0) {
                    v1All.add(v1)
                    pairs.add(Triple(v1, v2, v2 - v1))
                }
            }
        }
        if (pairs.size < 20) return fallbackAmb to fallbackTot
        v1All.sort()
        val thrHi1 = v1All[(v1All.size * 0.92).toInt().coerceIn(0, v1All.lastIndex)]
        val clean = pairs.filter { (v1, _, d) -> !(v1 > thrHi1 && d < 0.05f * max(v1, 1e-4f)) }
        val pool = if (clean.size >= 15) clean else pairs
        val sortedByDelta = pool.sortedBy { it.third }
        val start = (sortedByDelta.size * 0.70).toInt().coerceIn(0, sortedByDelta.lastIndex)
        val topSlice = sortedByDelta.subList(start, sortedByDelta.size)
        val medDelta = topSlice[topSlice.size / 2].third
        val medV1Top = topSlice.map { it.first }.sorted().let { it[it.size / 2] }
        return if (topSlice.size >= 8 && medDelta > 0.02f * max(medV1Top, 1e-4f)) {
            val v2Top = topSlice.map { it.second }.sorted().let { it[it.size / 2] }
            medV1Top.toDouble() to v2Top.toDouble()
        } else {
            val s1 = pool.map { it.first }.sorted()
            val s2 = pool.map { it.second }.sorted()
            s1[(s1.size * 0.85).toInt().coerceIn(0, s1.lastIndex)].toDouble() to
                s2[(s2.size * 0.85).toInt().coerceIn(0, s2.lastIndex)].toDouble()
        }
    }

    private fun sampleMaskPct(yNorm: FloatArray, mask: BooleanArray, pct: Double, fallback: Double): Double {
        val vals = mutableListOf<Float>()
        for (i in mask.indices) if (mask[i]) vals.add(yNorm[i])
        if (vals.size < 16) return fallback
        vals.sort()
        return vals[(vals.size * pct / 100.0).toInt().coerceIn(0, vals.lastIndex)].toDouble()
    }

    private fun checkTopToBottomFalloff(fg: BooleanArray, w: Int, h: Int, yNorm: FloatArray, keyTot: Double): LightingSolver.WarningItem? {
        var fy1 = h; var fy2 = 0; var cnt = 0
        for (y in 0 until h step 2) {
            val row = y * w
            for (x in 0 until w step 2) {
                if (fg[row + x]) {
                    if (y < fy1) fy1 = y; if (y > fy2) fy2 = y; cnt++
                }
            }
        }
        val fh = fy2 - fy1
        if (cnt < 250 || fh.toFloat() / max(h, 1) < 0.50f) return null
        val ly1 = fy1 + (fh * 0.55f).toInt()
        val ly2 = fy1 + (fh * 0.82f).toInt()
        val vals = mutableListOf<Float>()
        for (y in ly1..min(h - 1, ly2) step 2) {
            val row = y * w
            for (x in 0 until w step 2) if (fg[row + x]) vals.add(yNorm[row + x])
        }
        if (vals.size < 120) return null
        vals.sort()
        val lowP75 = vals[(vals.size * 0.75).toInt().coerceIn(0, vals.lastIndex)].toDouble()
        val lowEv = log2(max(lowP75, 1e-6))
        val keyEv = log2(max(keyTot, 1e-6))
        return if (lowEv > -3.5 && (keyEv - lowEv) > 1.8) {
            LightingSolver.WarningItem(
                "UNEVEN_TOP_TO_BOTTOM", "info", "上下受光落差偏大",
                "检测到上半身亮颊明显亮于下半身（差 %.1f EV）。拍全身建议主光退远半步（约 1.4×）并加功率，同时将灯头瞄胸口羽化照脸。".format(keyEv - lowEv)
            )
        } else null
    }

    private fun maskToNormRoi(mask: BooleanArray, w: Int, h: Int, dx: Double, dy: Double, dr: Double): JSONObject {
        var sx = 0.0; var sy = 0.0; var cnt = 0
        for (y in 0 until h) {
            val row = y * w
            for (x in 0 until w) {
                if (mask[row + x]) { sx += x; sy += y; cnt++ }
            }
        }
        if (cnt == 0) return JSONObject().put("x", dx).put("y", dy).put("r", dr)
        val cx = (sx / cnt / max(w - 1, 1)).coerceIn(0.03, 0.97)
        val cy = (sy / cnt / max(h - 1, 1)).coerceIn(0.03, 0.97)
        val eqR = (sqrt(cnt / PI) / max(min(w, h), 1)).coerceIn(0.025, 0.16)
        return JSONObject()
            .put("x", kotlin.math.round(cx * 10000.0) / 10000.0)
            .put("y", kotlin.math.round(cy * 10000.0) / 10000.0)
            .put("r", kotlin.math.round(eqR * 10000.0) / 10000.0)
    }

    private fun polyMask(w: Int, h: Int, poly: List<PointF>): BooleanArray {
        val out = BooleanArray(w * h)
        if (poly.isEmpty()) return out
        val x0 = max(0, poly.minOf { it.x }.toInt())
        val x1 = min(w - 1, poly.maxOf { it.x }.toInt())
        val y0 = max(0, poly.minOf { it.y }.toInt())
        val y1 = min(h - 1, poly.maxOf { it.y }.toInt())
        for (y in y0..y1) {
            val row = y * w
            for (x in x0..x1) if (pointInPoly(x.toFloat(), y.toFloat(), poly)) out[row + x] = true
        }
        return out
    }

    private fun encodeJpegUrl(bmp: Bitmap, maxSide: Int = 1100, quality: Int = 86): String {
        val scale = min(1f, maxSide.toFloat() / max(bmp.width, bmp.height))
        val out = if (scale < 0.99f) {
            Bitmap.createScaledBitmap(bmp, (bmp.width * scale).roundToInt(), (bmp.height * scale).roundToInt(), true)
        } else bmp
        val bos = ByteArrayOutputStream()
        out.compress(Bitmap.CompressFormat.JPEG, quality, bos)
        return "data:image/jpeg;base64," + Base64.encodeToString(bos.toByteArray(), Base64.NO_WRAP)
    }

    private fun drawOverlays(
        base: Bitmap,
        fg: BooleanArray,
        keyPoly: List<PointF>,
        shdPoly: List<PointF>,
        rimMask: BooleanArray,
        bbox: RectF,
        labels: Map<String, String>
    ): Pair<String, String> {
        val w = base.width; val h = base.height
        val vis = base.copy(Bitmap.Config.ARGB_8888, true)
        val pixels = IntArray(w * h)
        vis.getPixels(pixels, 0, w, 0, 0, w, h)
        for (i in pixels.indices) {
            val p = pixels[i]
            if (rimMask[i]) {
                val r = (Color.red(p) * 0.35 + Color.red(colRim) * 0.65).toInt()
                val g = (Color.green(p) * 0.35 + Color.green(colRim) * 0.65).toInt()
                val b = (Color.blue(p) * 0.35 + Color.blue(colRim) * 0.65).toInt()
                pixels[i] = Color.rgb(r, g, b)
            } else if (!fg[i]) {
                val r = (Color.red(p) * 0.80 + Color.red(colBg) * 0.20).toInt()
                val g = (Color.green(p) * 0.80 + Color.green(colBg) * 0.20).toInt()
                val b = (Color.blue(p) * 0.80 + Color.blue(colBg) * 0.20).toInt()
                pixels[i] = Color.rgb(r, g, b)
            }
        }
        vis.setPixels(pixels, 0, w, 0, 0, w, h)

        val canvas = Canvas(vis)
        fun drawPoly(poly: List<PointF>, color: Int) {
            if (poly.isEmpty()) return
            val path = Path().apply {
                moveTo(poly[0].x, poly[0].y)
                for (i in 1 until poly.size) lineTo(poly[i].x, poly[i].y)
                close()
            }
            val fill = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                this.color = Color.argb(108, Color.red(color), Color.green(color), Color.blue(color))
                style = Paint.Style.FILL
            }
            val stroke = Paint(Paint.ANTI_ALIAS_FLAG).apply {
                this.color = color; style = Paint.Style.STROKE; strokeWidth = max(3f, min(w, h) * 0.003f)
            }
            canvas.drawPath(path, fill)
            canvas.drawPath(path, stroke)
        }
        drawPoly(keyPoly, colKey)
        drawPoly(shdPoly, colShadow)

        val padX = max(40f, bbox.width() * 0.70f)
        val padY = max(40f, bbox.height() * 0.55f)
        val cx1 = max(0, (bbox.left - padX).toInt())
        val cy1 = max(0, (bbox.top - padY).toInt())
        val cx2 = min(w, (bbox.right + padX).toInt())
        val cy2 = min(h, (bbox.bottom + padY).toInt())
        val zoom = if (cx2 > cx1 + 20 && cy2 > cy1 + 20) Bitmap.createBitmap(vis, cx1, cy1, cx2 - cx1, cy2 - cy1) else vis

        drawBadges(canvas, w, h, bbox, labels)
        return encodeJpegUrl(vis, 1100, 86) to encodeJpegUrl(zoom, 880, 88)
    }

    private fun drawCircleOverlays(base: Bitmap, rois: JSONObject, labels: Map<String, String>): Pair<String, String> {
        val w = base.width; val h = base.height; val minDim = min(w, h)
        val vis = base.copy(Bitmap.Config.ARGB_8888, true)
        val c = Canvas(vis)
        val items = listOf("bg" to colBg, "rim" to colRim, "key" to colKey, "shadow" to colShadow)
        var fx1 = w; var fy1 = h; var fx2 = 0; var fy2 = 0
        for ((k, col) in items) {
            val r = rois.optJSONObject(k) ?: continue
            val cx = (r.optDouble("x", 0.5).coerceIn(0.0, 1.0) * (w - 1)).toFloat()
            val cy = (r.optDouble("y", 0.5).coerceIn(0.0, 1.0) * (h - 1)).toFloat()
            val rad = max(6f, (r.optDouble("r", 0.05).coerceIn(0.01, 0.45) * minDim).toFloat())
            val fill = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.argb(72, Color.red(col), Color.green(col), Color.blue(col)); style = Paint.Style.FILL }
            val stroke = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = col; style = Paint.Style.STROKE; strokeWidth = max(3f, minDim * 0.003f) }
            c.drawCircle(cx, cy, rad, fill)
            c.drawCircle(cx, cy, rad, stroke)
            if (k == "key" || k == "shadow") {
                fx1 = min(fx1, (cx - rad).toInt()); fy1 = min(fy1, (cy - rad).toInt())
                fx2 = max(fx2, (cx + rad).toInt()); fy2 = max(fy2, (cy + rad).toInt())
            }
        }
        val zoom = if (fx2 > fx1 + 10) {
            val pad = max(48, ((fx2 - fx1) * 0.6f).toInt())
            Bitmap.createBitmap(vis, max(0, fx1 - pad), max(0, fy1 - pad), min(w, fx2 + pad) - max(0, fx1 - pad), min(h, fy2 + pad) - max(0, fy1 - pad))
        } else vis

        val tp = Paint(Paint.ANTI_ALIAS_FLAG).apply { textSize = max(24f, minDim / 36f); isFakeBoldText = true }
        val bp = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.rgb(15, 17, 21) }
        val bd = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeWidth = 2f }
        for ((k, col) in items) {
            val r = rois.optJSONObject(k) ?: continue
            val cx = (r.optDouble("x", 0.5).coerceIn(0.0, 1.0) * (w - 1)).toFloat()
            val cy = (r.optDouble("y", 0.5).coerceIn(0.0, 1.0) * (h - 1)).toFloat()
            val rad = max(6f, (r.optDouble("r", 0.05).coerceIn(0.01, 0.45) * minDim).toFloat())
            val txt = labels[k] ?: k.uppercase()
            val tw = tp.measureText(txt); val th = tp.textSize
            val bx = (cx - tw / 2f).coerceIn(12f, max(12f, w - tw - 28f))
            val by = (if (cy > rad + th + 24f) cy - rad - 12f else cy + rad + th + 16f).coerceIn(th + 20f, h - 16f)
            val rect = RectF(bx - 10f, by - th - 8f, bx + tw + 10f, by + 10f)
            c.drawRoundRect(rect, 6f, 6f, bp); bd.color = col; c.drawRoundRect(rect, 6f, 6f, bd)
            tp.color = col; c.drawText(txt, bx, by, tp)
        }
        return encodeJpegUrl(vis, 1100, 86) to encodeJpegUrl(zoom, 880, 88)
    }

    private fun drawBadges(canvas: Canvas, w: Int, h: Int, bbox: RectF, labels: Map<String, String>) {
        val textPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { textSize = max(24f, min(w, h) / 36f); isFakeBoldText = true }
        val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.rgb(15, 17, 21) }
        val borderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeWidth = 2f }
        fun badge(txt: String, x: Float, y: Float, color: Int) {
            val tw = textPaint.measureText(txt); val th = textPaint.textSize
            val bx = x.coerceIn(12f, max(12f, w - tw - 28f))
            val by = y.coerceIn(th + 20f, h - 16f)
            val rect = RectF(bx - 10f, by - th - 8f, bx + tw + 10f, by + 10f)
            canvas.drawRoundRect(rect, 6f, 6f, bgPaint)
            borderPaint.color = color
            canvas.drawRoundRect(rect, 6f, 6f, borderPaint)
            textPaint.color = color
            canvas.drawText(txt, bx, by, textPaint)
        }
        val fw = max(60f, bbox.width())
        badge(labels["bg"] ?: "BG", 16f, 52f, colBg)
        badge(labels["key"] ?: "KEY", bbox.left - fw * 1.15f, bbox.centerY(), colKey)
        badge(labels["shadow"] ?: "SHD", bbox.right + fw * 0.25f, bbox.centerY(), colShadow)
        badge(labels["rim"] ?: "RIM", bbox.right + fw * 0.25f, bbox.top - 16f, colRim)
    }

    private fun scaleMask(src: BooleanArray, sw: Int, sh: Int, dw: Int, dh: Int): BooleanArray {
        if (sw == dw && sh == dh) return src
        return BooleanArray(dw * dh) { idx ->
            val y = idx / dw; val x = idx % dw
            src[(y.toLong() * sh / dh).toInt().coerceIn(0, sh - 1) * sw + (x.toLong() * sw / dw).toInt().coerceIn(0, sw - 1)]
        }
    }

    private fun scaleCat(src: ByteArray, sw: Int, sh: Int, dw: Int, dh: Int): ByteArray {
        if (sw == dw && sh == dh) return src
        return ByteArray(dw * dh) { idx ->
            val y = idx / dw; val x = idx % dw
            src[(y.toLong() * sh / dh).toInt().coerceIn(0, sh - 1) * sw + (x.toLong() * sw / dw).toInt().coerceIn(0, sw - 1)]
        }
    }

    private fun scalePoly(poly: List<PointF>, sx: Float, sy: Float): List<PointF> = poly.map { PointF(it.x * sx, it.y * sy) }

    fun extractPair(shot1: DecodedImage, shot2: DecodedImage, rimSide: String = "auto_opposite"): PairExtractResult {
        val w = shot2.width; val h = shot2.height
        val w1 = shot1.width; val h1 = shot1.height
        val warnings = mutableListOf<LightingSolver.WarningItem>()

        val vis2 = makeLiftedCopy(shot2.previewBitmap)
        val seg2 = segmentMulticlass(vis2, w, h)
        var face2 = detectFaceWithRotation(shot2.previewBitmap, seg2.fg, w, h)
            ?: detectFaceWithRotation(vis2, seg2.fg, w, h)
        if (face2 == null) {
            face2 = fallbackFace(w, h)
            warnings.add(
                LightingSolver.WarningItem(
                    "FACE_FALLBACK_BOX", "warn", "未检测到清晰正脸",
                    "自动人脸识别未命中，已使用画面中上部兜底采样，建议点「手动框定」微调。"
                )
            )
        }

        val vis1 = makeLiftedCopy(shot1.previewBitmap)
        val fgFor1 = scaleMask(seg2.fg, w, h, w1, h1)
        val catFor1 = scaleCat(seg2.catMask, w, h, w1, h1)
        val face1 = detectFaceWithRotation(vis1, fgFor1, w1, h1)

        val dx: Int; val dy: Int
        if (face1 != null && face2.detected) {
            dx = (face1.center.x - face2.center.x * (w1.toFloat() / w)).roundToInt()
            dy = (face1.center.y - face2.center.y * (h1.toFloat() / h)).roundToInt()
        } else {
            val est = estimateShiftBlock(vis2, vis1)
            dx = est.first; dy = est.second
        }
        val shiftRatio = hypot(dx.toDouble() / max(w1, 1), dy.toDouble() / max(h1, 1))

        val fg1 = shiftMask(fgFor1, w1, h1, dx, dy)
        val lPoly1 = face1?.leftPoly ?: scalePoly(face2.leftPoly, w1.toFloat() / w, h1.toFloat() / h).map { PointF(it.x + dx, it.y + dy) }
        val rPoly1 = face1?.rightPoly ?: scalePoly(face2.rightPoly, w1.toFloat() / w, h1.toFloat() / h).map { PointF(it.x + dx, it.y + dy) }

        val (lAmb, _) = sampleCleanSkinPoly(shot1.yNorm, null, catFor1, w1, h1, lPoly1)
        val (rAmb, _) = sampleCleanSkinPoly(shot1.yNorm, null, catFor1, w1, h1, rPoly1)
        val (lTot, lClip) = sampleCleanSkinPoly(shot2.yNorm, shot2.clipMask, seg2.catMask, w, h, face2.leftPoly)
        val (rTot, rClip) = sampleCleanSkinPoly(shot2.yNorm, shot2.clipMask, seg2.catMask, w, h, face2.rightPoly)

        val keySide: String; val shadowSide: String
        val keyAmb: Double; val keyTot: Double; val keyClip: Double; val keyPoly: List<PointF>; val shdPoly: List<PointF>
        val shdAmb: Double; val shdTot: Double
        if ((lTot - lAmb) >= (rTot - rAmb)) {
            keySide = "left"; shadowSide = "right"
            keyAmb = lAmb; keyTot = lTot; keyClip = lClip; keyPoly = face2.leftPoly
            shdAmb = rAmb; shdTot = rTot; shdPoly = face2.rightPoly
        } else {
            keySide = "right"; shadowSide = "left"
            keyAmb = rAmb; keyTot = rTot; keyClip = rClip; keyPoly = face2.rightPoly
            shdAmb = lAmb; shdTot = lTot; shdPoly = face2.leftPoly
        }

        val bgAmb = sampleBgMedian(shot1.yNorm, fg1)
        val bgTot = sampleBgMedian(shot2.yNorm, seg2.fg)
        var bgClipCnt = 0; var bgTotal = 0
        for (i in seg2.fg.indices step 2) {
            if (!seg2.fg[i]) { bgTotal++; if (shot2.clipMask[i].toInt() != 0) bgClipCnt++ }
        }
        val bgClipPct = if (bgTotal > 0) bgClipCnt.toDouble() / bgTotal * 100.0 else 0.0

        val rimMask2 = buildRimMask(seg2.fg, w, h, face2.bbox, keySide, shadowSide, rimSide)
        val rimMask1 = shiftMask(scaleMask(rimMask2, w, h, w1, h1), w1, h1, dx, dy)
        val (rimAmb, rimTot) = sampleRimPairRobust(shot1.yNorm, shot1.clipMask, rimMask1, shot2.yNorm, rimMask2, bgAmb, bgTot)

        checkTopToBottomFalloff(seg2.fg, w, h, shot2.yNorm, keyTot)?.let { warnings.add(it) }

        fun evTxt(v: Double) = "%+.2fEV".format(log2(max(v, 1e-6)))
        val (ovUrl, zoomUrl) = drawOverlays(
            vis2, seg2.fg, keyPoly, shdPoly, rimMask2, face2.bbox,
            mapOf("bg" to "BG ${evTxt(bgAmb)}", "key" to "KEY ${evTxt(keyTot)}", "shadow" to "SHD ${evTxt(shdTot)}", "rim" to "RIM ${evTxt(rimTot)}")
        )
        val cleanUrl = encodeJpegUrl(vis2, 1100, 84)

        val rois = JSONObject()
            .put("bg", JSONObject().put("x", 0.50).put("y", 0.14).put("r", 0.10))
            .put("key", maskToNormRoi(polyMask(w, h, keyPoly), w, h, 0.42, 0.30, 0.05))
            .put("shadow", maskToNormRoi(polyMask(w, h, shdPoly), w, h, 0.58, 0.30, 0.05))
            .put("rim", maskToNormRoi(rimMask2, w, h, if (keySide == "left") 0.65 else 0.35, 0.25, 0.055))

        val meas = LightingSolver.MeasurementInput(
            bgAmb = bgAmb, shadowAmb = shdAmb, keyAmb = keyAmb, rimAmb = rimAmb,
            bgTot = bgTot, shadowTot = shdTot, keyTot = keyTot, rimTot = rimTot,
            exif = shot2.exif, exifShot1 = shot1.exif, exifShot2 = shot2.exif,
            keyClippedPct = keyClip, bgClippedPct = bgClipPct,
            motionShiftRatio = shiftRatio, sourceFormat = shot2.sourceFormat,
            keySide = keySide, extraWarnings = warnings
        )
        return PairExtractResult(meas, ovUrl, zoomUrl, cleanUrl, rois, dx, dy)
    }

    fun resamplePairManual(
        shot1: DecodedImage,
        shot2: DecodedImage,
        rois: JSONObject,
        shiftDx: Int,
        shiftDy: Int,
        keySide: String,
        motionShiftRatio: Double
    ): PairExtractResult {
        val w = shot2.width; val h = shot2.height
        val w1 = shot1.width; val h1 = shot1.height
        val bgR = rois.optJSONObject("bg") ?: JSONObject().put("x", 0.5).put("y", 0.14).put("r", 0.10)
        val keyR = rois.optJSONObject("key") ?: JSONObject().put("x", 0.42).put("y", 0.30).put("r", 0.05)
        val shdR = rois.optJSONObject("shadow") ?: JSONObject().put("x", 0.58).put("y", 0.30).put("r", 0.05)
        val rimR = rois.optJSONObject("rim") ?: JSONObject().put("x", 0.65).put("y", 0.25).put("r", 0.055)

        val bgAmb = sampleBgCircle(shot1.yNorm, w1, h1, bgR, shiftDx, shiftDy)
        val bgTot = sampleBgCircle(shot2.yNorm, w, h, bgR)
        val (keyAmb, _) = sampleCleanSkinCircle(shot1.yNorm, null, w1, h1, keyR)
        val (keyTot, keyClip) = sampleCleanSkinCircle(shot2.yNorm, shot2.clipMask, w, h, keyR)
        val (shdAmb, _) = sampleCleanSkinCircle(shot1.yNorm, null, w1, h1, shdR)
        val (shdTot, _) = sampleCleanSkinCircle(shot2.yNorm, null, w, h, shdR)
        val rimAmb = sampleBgCircle(shot1.yNorm, w1, h1, rimR, shiftDx, shiftDy)
        val rimTot = sampleBgCircle(shot2.yNorm, w, h, rimR)

        val vis2 = makeLiftedCopy(shot2.previewBitmap)
        fun evTxt(v: Double) = "%+.2fEV".format(log2(max(v, 1e-6)))
        val (ovUrl, zoomUrl) = drawCircleOverlays(
            vis2, rois,
            mapOf("bg" to "BG ${evTxt(bgAmb)}", "key" to "KEY ${evTxt(keyTot)}", "shadow" to "SHD ${evTxt(shdTot)}", "rim" to "RIM ${evTxt(rimTot)}")
        )
        val cleanUrl = encodeJpegUrl(vis2, 1100, 84)
        val meas = LightingSolver.MeasurementInput(
            bgAmb = bgAmb, shadowAmb = shdAmb, keyAmb = keyAmb, rimAmb = rimAmb,
            bgTot = bgTot, shadowTot = shdTot, keyTot = keyTot, rimTot = rimTot,
            exif = shot2.exif, exifShot1 = shot1.exif, exifShot2 = shot2.exif,
            keyClippedPct = keyClip, bgClippedPct = 0.0,
            motionShiftRatio = motionShiftRatio, sourceFormat = shot2.sourceFormat,
            keySide = keySide,
            extraWarnings = listOf(
                LightingSolver.WarningItem("MANUAL_ROI_APPLIED", "info", "已按手动框定重算", "当前结果基于你手动调整的 4 个采样区域从原始线性像素精确重算。")
            )
        )
        return PairExtractResult(meas, ovUrl, zoomUrl, cleanUrl, rois, shiftDx, shiftDy)
    }

    fun extractSingle(img: DecodedImage, rimSide: String = "auto_opposite"): SingleExtractResult {
        val w = img.width; val h = img.height
        val lifted = makeLiftedCopy(img.previewBitmap)
        val seg = segmentMulticlass(lifted, w, h)
        val warnings = JSONArray()
        var face = detectFaceWithRotation(img.previewBitmap, seg.fg, w, h)
            ?: detectFaceWithRotation(lifted, seg.fg, w, h)
        if (face == null) {
            face = fallbackFace(w, h)
            warnings.put(LightingSolver.WarningItem("FACE_FALLBACK_BOX", "warn", "未检测到清晰正脸", "自动人脸识别未命中，已使用画面中上部兜底采样，建议点「手动框定」微调。").toJson())
        }
        val (lVal, lClip) = sampleCleanSkinPoly(img.yNorm, img.clipMask, seg.catMask, w, h, face.leftPoly)
        val (rVal, rClip) = sampleCleanSkinPoly(img.yNorm, img.clipMask, seg.catMask, w, h, face.rightPoly)
        val keySide: String; val shadowSide: String
        val keyVal: Double; val shdVal: Double; val keyClip: Double; val keyPoly: List<PointF>; val shdPoly: List<PointF>
        if (lVal >= rVal) {
            keySide = "left"; shadowSide = "right"; keyVal = lVal; shdVal = rVal; keyClip = lClip; keyPoly = face.leftPoly; shdPoly = face.rightPoly
        } else {
            keySide = "right"; shadowSide = "left"; keyVal = rVal; shdVal = lVal; keyClip = rClip; keyPoly = face.rightPoly; shdPoly = face.leftPoly
        }
        val bgVal = sampleBgMedian(img.yNorm, seg.fg)
        val rimMask = buildRimMask(seg.fg, w, h, face.bbox, keySide, shadowSide, rimSide)
        val rimVal = sampleMaskPct(img.yNorm, rimMask, 88.0, bgVal)

        checkTopToBottomFalloff(seg.fg, w, h, img.yNorm, keyVal)?.let { warnings.put(it.toJson()) }

        fun evOf(v: Double) = kotlin.math.round(log2(max(v, 1e-6)) * 100.0) / 100.0
        val (ovUrl, zoomUrl) = drawOverlays(
            lifted, seg.fg, keyPoly, shdPoly, rimMask, face.bbox,
            mapOf("bg" to "BG %+.2fEV".format(evOf(bgVal)), "key" to "KEY %+.2fEV".format(evOf(keyVal)), "shadow" to "SHD %+.2fEV".format(evOf(shdVal)), "rim" to "RIM %+.2fEV".format(evOf(rimVal)))
        )
        val cleanUrl = encodeJpegUrl(lifted, 1100, 84)
        val rois = JSONObject()
            .put("bg", JSONObject().put("x", 0.50).put("y", 0.14).put("r", 0.10))
            .put("key", maskToNormRoi(polyMask(w, h, keyPoly), w, h, 0.42, 0.30, 0.05))
            .put("shadow", maskToNormRoi(polyMask(w, h, shdPoly), w, h, 0.58, 0.30, 0.05))
            .put("rim", maskToNormRoi(rimMask, w, h, if (keySide == "left") 0.65 else 0.35, 0.25, 0.055))

        val data = JSONObject()
            .put("bg_ev", evOf(bgVal)).put("shadow_ev", evOf(shdVal)).put("key_ev", evOf(keyVal)).put("rim_ev", evOf(rimVal))
            .put("face_contrast", kotlin.math.round((evOf(keyVal) - evOf(shdVal)) * 100.0) / 100.0)
            .put("key_clipped_pct", kotlin.math.round(keyClip * 100.0) / 100.0)
            .put("key_side", keySide).put("source_format", img.sourceFormat)
            .put("warnings", warnings)
            .put(
                "exif", JSONObject()
                    .put("model", img.exif.model).put("iso", img.exif.iso.roundToInt())
                    .put("shutter", img.exif.shutter).put("aperture", kotlin.math.round(img.exif.aperture * 10.0) / 10.0)
                    .put("focal_length", kotlin.math.round(img.exif.focalLength))
            )
        return SingleExtractResult(data, ovUrl, zoomUrl, cleanUrl, rois)
    }

    fun resampleSingleManual(img: DecodedImage, rois: JSONObject, keySide: String): SingleExtractResult {
        val w = img.width; val h = img.height
        val bgR = rois.optJSONObject("bg") ?: JSONObject().put("x", 0.5).put("y", 0.14).put("r", 0.10)
        val keyR = rois.optJSONObject("key") ?: JSONObject().put("x", 0.42).put("y", 0.30).put("r", 0.05)
        val shdR = rois.optJSONObject("shadow") ?: JSONObject().put("x", 0.58).put("y", 0.30).put("r", 0.05)
        val rimR = rois.optJSONObject("rim") ?: JSONObject().put("x", 0.65).put("y", 0.25).put("r", 0.055)

        val bgVal = sampleBgCircle(img.yNorm, w, h, bgR)
        val (keyVal, keyClip) = sampleCleanSkinCircle(img.yNorm, img.clipMask, w, h, keyR)
        val (shdVal, _) = sampleCleanSkinCircle(img.yNorm, null, w, h, shdR)
        val rimVal = sampleBgCircle(img.yNorm, w, h, rimR)

        val lifted = makeLiftedCopy(img.previewBitmap)
        fun evOf(v: Double) = kotlin.math.round(log2(max(v, 1e-6)) * 100.0) / 100.0
        val (ovUrl, zoomUrl) = drawCircleOverlays(
            lifted, rois,
            mapOf("bg" to "BG %+.2fEV".format(evOf(bgVal)), "key" to "KEY %+.2fEV".format(evOf(keyVal)), "shadow" to "SHD %+.2fEV".format(evOf(shdVal)), "rim" to "RIM %+.2fEV".format(evOf(rimVal)))
        )
        val cleanUrl = encodeJpegUrl(lifted, 1100, 84)
        val data = JSONObject()
            .put("bg_ev", evOf(bgVal)).put("shadow_ev", evOf(shdVal)).put("key_ev", evOf(keyVal)).put("rim_ev", evOf(rimVal))
            .put("face_contrast", kotlin.math.round((evOf(keyVal) - evOf(shdVal)) * 100.0) / 100.0)
            .put("key_clipped_pct", kotlin.math.round(keyClip * 100.0) / 100.0)
            .put("key_side", keySide).put("source_format", img.sourceFormat)
            .put("warnings", JSONArray().put(LightingSolver.WarningItem("MANUAL_ROI_APPLIED", "info", "已按手动框定重算", "当前结果基于你手动调整的 4 个采样区域精确重算。").toJson()))
            .put(
                "exif", JSONObject()
                    .put("model", img.exif.model).put("iso", img.exif.iso.roundToInt())
                    .put("shutter", img.exif.shutter).put("aperture", kotlin.math.round(img.exif.aperture * 10.0) / 10.0)
                    .put("focal_length", kotlin.math.round(img.exif.focalLength))
            )
        return SingleExtractResult(data, ovUrl, zoomUrl, cleanUrl, rois)
    }
}

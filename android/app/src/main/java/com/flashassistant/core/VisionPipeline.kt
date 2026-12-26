package com.flashassistant.core

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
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
import java.io.ByteArrayOutputStream
import kotlin.math.hypot
import kotlin.math.ln
import kotlin.math.log2
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow
import kotlin.math.roundToInt

/** 安卓纯离线视觉 ROI 管线：MediaPipe FaceLandmarker（两段式）+ ImageSegmenter（单边轮廓）。 */
class VisionPipeline(private val context: Context) {

    private var faceLandmarker: FaceLandmarker? = null
    private var segmenter: ImageSegmenter? = null

    private val cheekAIdx = intArrayOf(50, 117, 118, 101, 205, 187, 123)
    private val cheekBIdx = intArrayOf(280, 346, 347, 330, 425, 411, 352)
    private val faceOvalIdx = intArrayOf(10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152, 148, 176, 149, 150, 136, 172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109)

    private val colBg = Color.rgb(0, 200, 255)      // #00C8FF
    private val colKey = Color.rgb(61, 220, 132)    // #3DDC84
    private val colShadow = Color.rgb(255, 138, 61) // #FF8A3D
    private val colRim = Color.rgb(255, 77, 255)    // #FF4DFF

    private data class FaceROIs(
        val leftPoly: List<PointF>,
        val rightPoly: List<PointF>,
        val center: PointF,
        val bbox: RectF,
        val detected: Boolean
    )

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

    private fun segmentForeground(bmp: Bitmap, targetW: Int, targetH: Int): BooleanArray {
        val mpImg = BitmapImageBuilder(bmp).build()
        val result = getSegmenter().segment(mpImg)
        val maskOpt = result.categoryMask()
        val fg = BooleanArray(targetW * targetH)
        if (!maskOpt.isPresent) return fg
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
                fg[tRow + x] = v > 0 // 0=背景, >0=人物/发丝/衣物
            }
        }
        return fg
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

    private fun detectFaceTwoStage(bmp: Bitmap, fg: BooleanArray, w: Int, h: Int): FaceROIs? {
        detectFaceOnCrop(bmp, 0f, 0f, 1f, 1f, w, h)?.let { return it }

        // 第二段：裁切人物头肩上半身并放大检测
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

    private fun fallbackFace(w: Int, h: Int): FaceROIs {
        val cx = w * 0.5f; val cy = h * 0.30f
        val dx = w * 0.04f; val dy = h * 0.03f
        val l = listOf(PointF(cx - 2 * dx, cy - dy), PointF(cx - 0.4f * dx, cy - dy), PointF(cx - 0.4f * dx, cy + dy), PointF(cx - 2 * dx, cy + dy))
        val r = listOf(PointF(cx + 0.4f * dx, cy - dy), PointF(cx + 2 * dx, cy - dy), PointF(cx + 2 * dx, cy + dy), PointF(cx + 0.4f * dx, cy + dy))
        return FaceROIs(l, r, PointF(cx, cy), RectF(cx - 3 * dx, cy - 3 * dy, cx + 3 * dx, cy + 3 * dy), false)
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

    private fun samplePoly(yNorm: FloatArray, clipMask: ByteArray?, w: Int, h: Int, poly: List<PointF>): Pair<Double, Double> {
        val x0 = max(0, poly.minOf { it.x }.toInt())
        val x1 = min(w - 1, poly.maxOf { it.x }.toInt())
        val y0 = max(0, poly.minOf { it.y }.toInt())
        val y1 = min(h - 1, poly.maxOf { it.y }.toInt())
        val vals = mutableListOf<Float>()
        var clipCnt = 0
        for (y in y0..y1) {
            val row = y * w
            for (x in x0..x1) {
                if (pointInPoly(x.toFloat(), y.toFloat(), poly)) {
                    vals.add(yNorm[row + x])
                    if (clipMask != null && clipMask[row + x].toInt() != 0) clipCnt++
                }
            }
        }
        if (vals.isEmpty()) return 0.1 to 0.0
        vals.sort()
        val med = vals[vals.size / 2].toDouble()
        val clipPct = clipCnt.toDouble() / vals.size * 100.0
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

    /** 仅提取单边（默认背光侧，也可强制左/右）头肩上半身轮廓边缘环带。 */
    private fun buildRimMask(fg: BooleanArray, w: Int, h: Int, faceBox: RectF, shadowSide: String, rimSide: String): BooleanArray {
        val r = max(3, (min(w, h) * 0.010).roundToInt())
        val rim = BooleanArray(w * h)
        val fcx = faceBox.centerX()
        val fh = max(60f, faceBox.height())
        val yTop = max(0, (faceBox.top - fh * 0.8f).toInt())
        val yBot = min(h - 1, (faceBox.bottom + fh * 1.6f).toInt())
        val targetSide = if (rimSide == "auto_opposite") shadowSide else rimSide
        val xStart = if (targetSide == "right") fcx.toInt().coerceIn(0, w - 1) else 0
        val xEnd = if (targetSide == "right") w - 1 else fcx.toInt().coerceIn(0, w - 1)

        var count = 0
        for (y in yTop..yBot) {
            val row = y * w
            for (x in xStart..xEnd) {
                if (!fg[row + x]) continue
                // 4 方向腐蚀检测：任一方向 r 像素内存在背景即视为外缘环带
                val isEdge =
                    (x - r < 0 || !fg[row + (x - r)]) ||
                        (x + r >= w || !fg[row + (x + r)]) ||
                        (y - r < 0 || !fg[(y - r) * w + x]) ||
                        (y + r >= h || !fg[(y + r) * w + x])
                if (isEdge) {
                    rim[row + x] = true
                    count++
                }
            }
        }
        return rim
    }

    private fun sampleMaskP90(yNorm: FloatArray, mask: BooleanArray, fallback: Double): Double {
        val vals = mutableListOf<Float>()
        for (i in mask.indices) {
            if (mask[i]) vals.add(yNorm[i])
        }
        if (vals.size < 20) return fallback
        vals.sort()
        return vals[(vals.size * 0.90).toInt().coerceIn(0, vals.lastIndex)].toDouble()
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
                this.color = color
                style = Paint.Style.STROKE
                strokeWidth = max(3f, min(w, h) * 0.003f)
            }
            canvas.drawPath(path, fill)
            canvas.drawPath(path, stroke)
        }
        drawPoly(keyPoly, colKey)
        drawPoly(shdPoly, colShadow)

        // 先从无文字纯净图裁切面部放大特写
        val padX = max(40f, bbox.width() * 0.70f)
        val padY = max(40f, bbox.height() * 0.55f)
        val cx1 = max(0, (bbox.left - padX).toInt())
        val cy1 = max(0, (bbox.top - padY).toInt())
        val cx2 = min(w, (bbox.right + padX).toInt())
        val cy2 = min(h, (bbox.bottom + padY).toInt())
        val zoom = if (cx2 > cx1 + 20 && cy2 > cy1 + 20) {
            Bitmap.createBitmap(vis, cx1, cy1, cx2 - cx1, cy2 - cy1)
        } else vis

        // 在全图上绘制清晰徽章
        val textPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            textSize = max(24f, min(w, h) / 36f)
            isFakeBoldText = true
        }
        val bgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.rgb(15, 17, 21) }
        val borderPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeWidth = 2f }
        fun badge(txt: String, x: Float, y: Float, color: Int) {
            val tw = textPaint.measureText(txt)
            val th = textPaint.textSize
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

        return encodeJpegUrl(vis, 1100, 86) to encodeJpegUrl(zoom, 880, 88)
    }

    private fun scalePoly(poly: List<PointF>, sx: Float, sy: Float): List<PointF> =
        poly.map { PointF(it.x * sx, it.y * sy) }

    fun extractPair(
        shot1: DecodedImage,
        shot2: DecodedImage,
        rimSide: String = "auto_opposite"
    ): Triple<LightingSolver.MeasurementInput, String, String> {
        val w = shot2.width; val h = shot2.height
        val warnings = mutableListOf<LightingSolver.WarningItem>()
        val fg2 = segmentForeground(shot2.previewBitmap, w, h)
        var face2 = detectFaceTwoStage(shot2.previewBitmap, fg2, w, h)
            ?: detectFaceTwoStage(makeLiftedCopy(shot2.previewBitmap), fg2, w, h)
        if (face2 == null) {
            face2 = fallbackFace(w, h)
            warnings.add(
                LightingSolver.WarningItem(
                    "FACE_FALLBACK_BOX", "warn", "未检测到清晰正脸",
                    "自动人脸识别未命中，已使用画面中上部兜底采样，请核对采样校验图。"
                )
            )
        }

        val fg1 = if (shot1.width == w && shot1.height == h) fg2 else BooleanArray(shot1.width * shot1.height) { yIdx ->
            val y = yIdx / shot1.width; val x = yIdx % shot1.width
            fg2[(y.toLong() * h / shot1.height).toInt().coerceIn(0, h - 1) * w + (x.toLong() * w / shot1.width).toInt().coerceIn(0, w - 1)]
        }
        val face1 = detectFaceTwoStage(makeLiftedCopy(shot1.previewBitmap), fg1, shot1.width, shot1.height)
        val shiftRatio = if (face1 != null && face2.detected) {
            hypot(face1.center.x / shot1.width - face2.center.x / w, face1.center.y / shot1.height - face2.center.y / h).toDouble()
        } else 0.0

        val lPoly1 = face1?.leftPoly ?: scalePoly(face2.leftPoly, shot1.width.toFloat() / w, shot1.height.toFloat() / h)
        val rPoly1 = face1?.rightPoly ?: scalePoly(face2.rightPoly, shot1.width.toFloat() / w, shot1.height.toFloat() / h)

        val (lAmb, _) = samplePoly(shot1.yNorm, null, shot1.width, shot1.height, lPoly1)
        val (rAmb, _) = samplePoly(shot1.yNorm, null, shot1.width, shot1.height, rPoly1)
        val (lTot, lClip) = samplePoly(shot2.yNorm, shot2.clipMask, w, h, face2.leftPoly)
        val (rTot, rClip) = samplePoly(shot2.yNorm, shot2.clipMask, w, h, face2.rightPoly)

        val keySide: String; val shadowSide: String
        val keyAmb: Double; val keyTot: Double; val keyClip: Double; val keyPoly: List<PointF>
        val shdAmb: Double; val shdTot: Double; val shdPoly: List<PointF>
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
        val bgTot = sampleBgMedian(shot2.yNorm, fg2)
        var bgClipCnt = 0; var bgTotal = 0
        for (i in fg2.indices step 2) {
            if (!fg2[i]) { bgTotal++; if (shot2.clipMask[i].toInt() != 0) bgClipCnt++ }
        }
        val bgClipPct = if (bgTotal > 0) bgClipCnt.toDouble() / bgTotal * 100.0 else 0.0

        val rimMask2 = buildRimMask(fg2, w, h, face2.bbox, shadowSide, rimSide)
        val rimMask1 = if (shot1.width == w && shot1.height == h) rimMask2 else BooleanArray(shot1.width * shot1.height) { idx ->
            val y = idx / shot1.width; val x = idx % shot1.width
            rimMask2[(y.toLong() * h / shot1.height).toInt().coerceIn(0, h - 1) * w + (x.toLong() * w / shot1.width).toInt().coerceIn(0, w - 1)]
        }
        val rimAmb = sampleMaskP90(shot1.yNorm, rimMask1, bgAmb)
        val rimTot = sampleMaskP90(shot2.yNorm, rimMask2, bgTot)

        fun evTxt(v: Double) = "%+.2fEV".format(log2(max(v, 1e-6)))
        val (ovUrl, zoomUrl) = drawOverlays(
            shot2.previewBitmap, fg2, keyPoly, shdPoly, rimMask2, face2.bbox,
            mapOf("bg" to "BG ${evTxt(bgAmb)}", "key" to "KEY ${evTxt(keyTot)}", "shadow" to "SHD ${evTxt(shdTot)}", "rim" to "RIM ${evTxt(rimTot)}")
        )

        val meas = LightingSolver.MeasurementInput(
            bgAmb = bgAmb, shadowAmb = shdAmb, keyAmb = keyAmb, rimAmb = rimAmb,
            bgTot = bgTot, shadowTot = shdTot, keyTot = keyTot, rimTot = rimTot,
            exif = shot2.exif, exifShot1 = shot1.exif, exifShot2 = shot2.exif,
            keyClippedPct = keyClip, bgClippedPct = bgClipPct,
            motionShiftRatio = shiftRatio, sourceFormat = shot2.sourceFormat,
            keySide = keySide, extraWarnings = warnings
        )
        return Triple(meas, ovUrl, zoomUrl)
    }

    fun extractSingle(img: DecodedImage, rimSide: String = "auto_opposite"): Triple<org.json.JSONObject, String, String> {
        val w = img.width; val h = img.height
        val lifted = makeLiftedCopy(img.previewBitmap)
        val fg = segmentForeground(lifted, w, h)
        val warnings = org.json.JSONArray()
        var face = detectFaceTwoStage(img.previewBitmap, fg, w, h) ?: detectFaceTwoStage(lifted, fg, w, h)
        if (face == null) {
            face = fallbackFace(w, h)
            warnings.put(LightingSolver.WarningItem("FACE_FALLBACK_BOX", "warn", "未检测到清晰正脸", "自动人脸识别未命中，已使用画面中上部兜底采样。").toJson())
        }
        val (lVal, lClip) = samplePoly(img.yNorm, img.clipMask, w, h, face.leftPoly)
        val (rVal, rClip) = samplePoly(img.yNorm, img.clipMask, w, h, face.rightPoly)
        val keySide: String; val shadowSide: String
        val keyVal: Double; val shdVal: Double; val keyClip: Double; val keyPoly: List<PointF>; val shdPoly: List<PointF>
        if (lVal >= rVal) {
            keySide = "left"; shadowSide = "right"; keyVal = lVal; shdVal = rVal; keyClip = lClip; keyPoly = face.leftPoly; shdPoly = face.rightPoly
        } else {
            keySide = "right"; shadowSide = "left"; keyVal = rVal; shdVal = lVal; keyClip = rClip; keyPoly = face.rightPoly; shdPoly = face.leftPoly
        }
        val bgVal = sampleBgMedian(img.yNorm, fg)
        val rimMask = buildRimMask(fg, w, h, face.bbox, shadowSide, rimSide)
        val rimVal = sampleMaskP90(img.yNorm, rimMask, bgVal)

        fun evOf(v: Double) = kotlin.math.round(log2(max(v, 1e-6)) * 100.0) / 100.0
        val (ovUrl, zoomUrl) = drawOverlays(
            lifted, fg, keyPoly, shdPoly, rimMask, face.bbox,
            mapOf("bg" to "BG %+.2fEV".format(evOf(bgVal)), "key" to "KEY %+.2fEV".format(evOf(keyVal)), "shadow" to "SHD %+.2fEV".format(evOf(shdVal)), "rim" to "RIM %+.2fEV".format(evOf(rimVal)))
        )

        val data = org.json.JSONObject()
            .put("bg_ev", evOf(bgVal)).put("shadow_ev", evOf(shdVal)).put("key_ev", evOf(keyVal)).put("rim_ev", evOf(rimVal))
            .put("face_contrast", kotlin.math.round((evOf(keyVal) - evOf(shdVal)) * 100.0) / 100.0)
            .put("key_clipped_pct", kotlin.math.round(keyClip * 100.0) / 100.0)
            .put("key_side", keySide).put("source_format", img.sourceFormat)
            .put("warnings", warnings)
            .put(
                "exif", org.json.JSONObject()
                    .put("model", img.exif.model).put("iso", img.exif.iso.roundToInt())
                    .put("shutter", img.exif.shutter).put("aperture", kotlin.math.round(img.exif.aperture * 10.0) / 10.0)
                    .put("focal_length", kotlin.math.round(img.exif.focalLength))
            )
        return Triple(data, ovUrl, zoomUrl)
    }
}

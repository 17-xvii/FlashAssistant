package com.flashassistant.core

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Matrix
import android.util.Base64
import androidx.exifinterface.media.ExifInterface
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import kotlin.math.max
import kotlin.math.pow
import kotlin.math.roundToInt

data class DecodedImage(
    val filename: String,
    val sourceFormat: String,
    val width: Int,
    val height: Int,
    val yNorm: FloatArray,
    val clipMask: ByteArray,
    val previewBitmap: Bitmap,
    val exif: LightingSolver.ExifInfo,
    val anchorCwl: Double
)

object Radiometry {
    private val RAW_EXTS = setOf("arw", "cr2", "cr3", "nef", "dng", "raf", "rw2", "orf", "pef")

    fun isRaw(name: String): Boolean {
        val ext = name.substringAfterLast('.', "").lowercase()
        return ext in RAW_EXTS
    }

    private fun srgbToLinear(v: Int): Float {
        val x = (v / 255.0f).coerceIn(0f, 1f)
        return if (x <= 0.04045f) x / 12.92f else ((x + 0.055f) / 1.055f).pow(2.4f)
    }

    private fun readExifFromFile(file: File): LightingSolver.ExifInfo {
        return try {
            val ex = ExifInterface(file.absolutePath)
            val make = ex.getAttribute(ExifInterface.TAG_MAKE)?.trim().orEmpty()
            val model = ex.getAttribute(ExifInterface.TAG_MODEL)?.trim().orEmpty()
            val fullModel = when {
                model.isEmpty() -> "Sony A7C"
                make.isNotEmpty() && !model.lowercase().contains(make.lowercase()) -> "$make $model"
                else -> model
            }
            val iso = ex.getAttributeInt(ExifInterface.TAG_PHOTOGRAPHIC_SENSITIVITY, 100).toDouble()
            val shutter = ex.getAttributeDouble(ExifInterface.TAG_EXPOSURE_TIME, 0.00625)
            val aperture = ex.getAttributeDouble(ExifInterface.TAG_F_NUMBER, 1.8)
            val focal = ex.getAttributeDouble(ExifInterface.TAG_FOCAL_LENGTH, 35.0)
            LightingSolver.ExifInfo(iso, shutter, aperture, focal, fullModel)
        } catch (_: Exception) {
            LightingSolver.ExifInfo()
        }
    }

    private fun rotateBitmapIfNeeded(bmp: Bitmap, targetW: Int, targetH: Int, jpegBytes: ByteArray): Bitmap {
        var angle = 0f
        try {
            val ex = ExifInterface(ByteArrayInputStream(jpegBytes))
            angle = when (ex.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)) {
                ExifInterface.ORIENTATION_ROTATE_90 -> 90f
                ExifInterface.ORIENTATION_ROTATE_180 -> 180f
                ExifInterface.ORIENTATION_ROTATE_270 -> 270f
                else -> 0f
            }
        } catch (_: Exception) {
        }
        var out = bmp
        if (angle != 0f) {
            val m = Matrix().apply { postRotate(angle) }
            out = Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, m, true)
        }
        if ((out.width > out.height) != (targetW > targetH)) {
            val m = Matrix().apply { postRotate(270f) }
            out = Bitmap.createBitmap(out, 0, 0, out.width, out.height, m, true)
        }
        return if (out.width != targetW || out.height != targetH) {
            Bitmap.createScaledBitmap(out, targetW, targetH, true)
        } else out
    }

    fun extractThumbDataUrl(file: File): String {
        return try {
            val bytes = if (isRaw(file.name)) {
                RawNativeBridge.nativeExtractThumb(file.absolutePath)
            } else {
                file.readBytes()
            } ?: return ""
            val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
            var sample = 1
            while (max(opts.outWidth, opts.outHeight) / sample > 480) sample *= 2
            val decOpts = BitmapFactory.Options().apply { inSampleSize = sample }
            var bmp = BitmapFactory.decodeByteArray(bytes, 0, bytes.size, decOpts) ?: return ""
            try {
                val ex = ExifInterface(ByteArrayInputStream(bytes))
                val rot = when (ex.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)) {
                    ExifInterface.ORIENTATION_ROTATE_90 -> 90f
                    ExifInterface.ORIENTATION_ROTATE_180 -> 180f
                    ExifInterface.ORIENTATION_ROTATE_270 -> 270f
                    else -> 0f
                }
                if (rot != 0f) {
                    val m = Matrix().apply { postRotate(rot) }
                    bmp = Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, m, true)
                }
            } catch (_: Exception) {
            }
            val bos = ByteArrayOutputStream()
            bmp.compress(Bitmap.CompressFormat.JPEG, 76, bos)
            "data:image/jpeg;base64," + Base64.encodeToString(bos.toByteArray(), Base64.NO_WRAP)
        } catch (_: Exception) {
            ""
        }
    }

    fun decodeFile(file: File, displayName: String, presetMgr: PresetManager, maxWorkSide: Int = 1400): DecodedImage {
        if (isRaw(displayName)) {
            val exifGuess = readExifFromFile(file)
            val anchor = presetMgr.lookupAnchor(exifGuess.model)
            val rawRes = RawNativeBridge.nativeDecodeRaw(file.absolutePath, maxWorkSide, anchor)
                ?: throw IllegalStateException("LibRaw 解码失败: $displayName")
            val model = rawRes.model.ifBlank { exifGuess.model }
            // 若解码后发现机型名与 EXIF 不同，按比例重校锚点
            val realAnchor = presetMgr.lookupAnchor(model)
            val yNorm = if (kotlin.math.abs(realAnchor - anchor) > 1e-4) {
                val ratio = (anchor / realAnchor).toFloat()
                FloatArray(rawRes.yNorm.size) { rawRes.yNorm[it] * ratio }
            } else rawRes.yNorm

            val previewBmp = rawRes.thumbJpeg?.let { jb ->
                val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                BitmapFactory.decodeByteArray(jb, 0, jb.size, opts)
                var sample = 1
                while (max(opts.outWidth, opts.outHeight) / sample > maxWorkSide) sample *= 2
                val rawBmp = BitmapFactory.decodeByteArray(jb, 0, jb.size, BitmapFactory.Options().apply { inSampleSize = sample })
                rawBmp?.let { rotateBitmapIfNeeded(it, rawRes.workW, rawRes.workH, jb) }
            } ?: Bitmap.createBitmap(rawRes.previewArgb, rawRes.workW, rawRes.workH, Bitmap.Config.ARGB_8888)

            val exif = LightingSolver.ExifInfo(
                iso = rawRes.iso,
                shutter = rawRes.shutter,
                aperture = rawRes.aperture,
                focalLength = rawRes.focalLength.toDouble(),
                model = model
            )
            return DecodedImage(
                filename = displayName,
                sourceFormat = "RAW",
                width = rawRes.workW,
                height = rawRes.workH,
                yNorm = yNorm,
                clipMask = rawRes.clipMask,
                previewBitmap = previewBmp,
                exif = exif,
                anchorCwl = realAnchor
            )
        }

        // JPG / PNG 逆 sRGB 估算模式
        val exif = readExifFromFile(file)
        val rawBytes = file.readBytes()
        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(rawBytes, 0, rawBytes.size, opts)
        var sample = 1
        while (max(opts.outWidth, opts.outHeight) / sample > maxWorkSide) sample *= 2
        var bmp = BitmapFactory.decodeByteArray(rawBytes, 0, rawBytes.size, BitmapFactory.Options().apply { inSampleSize = sample })
            ?: throw IllegalStateException("图片解码失败: $displayName")
        try {
            val ex = ExifInterface(ByteArrayInputStream(rawBytes))
            val rot = when (ex.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)) {
                ExifInterface.ORIENTATION_ROTATE_90 -> 90f
                ExifInterface.ORIENTATION_ROTATE_180 -> 180f
                ExifInterface.ORIENTATION_ROTATE_270 -> 270f
                else -> 0f
            }
            if (rot != 0f) {
                bmp = Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, Matrix().apply { postRotate(rot) }, true)
            }
        } catch (_: Exception) {
        }

        val w = bmp.width
        val h = bmp.height
        val pixels = IntArray(w * h)
        bmp.getPixels(pixels, 0, w, 0, 0, w, h)
        val yNorm = FloatArray(w * h)
        val clipMask = ByteArray(w * h)
        val invAnchor = 1.0f / 0.18f
        for (i in pixels.indices) {
            val p = pixels[i]
            val r8 = Color.red(p)
            val g8 = Color.green(p)
            val b8 = Color.blue(p)
            clipMask[i] = if (r8 >= 250 || g8 >= 250 || b8 >= 250) 1 else 0
            val r = srgbToLinear(r8)
            val g = srgbToLinear(g8)
            val b = srgbToLinear(b8)
            yNorm[i] = (0.2126f * r + 0.7152f * g + 0.0722f * b) * invAnchor
        }
        val ext = displayName.substringAfterLast('.', "JPG").uppercase()
        return DecodedImage(displayName, ext, w, h, yNorm, clipMask, bmp, exif, 0.18)
    }

    fun autoOrderPair(a: DecodedImage, b: DecodedImage, swap: Boolean): Pair<DecodedImage, DecodedImage> {
        fun score(d: DecodedImage): Double {
            val vals = mutableListOf<Float>()
            val y0 = (d.height * 0.2).roundToInt()
            val y1 = (d.height * 0.8).roundToInt()
            val x0 = (d.width * 0.2).roundToInt()
            val x1 = (d.width * 0.8).roundToInt()
            for (y in y0 until y1 step 4) {
                val off = y * d.width
                for (x in x0 until x1 step 4) vals.add(d.yNorm[off + x])
            }
            if (vals.isEmpty()) return 0.0
            vals.sort()
            return vals[(vals.size * 0.75).toInt().coerceIn(0, vals.lastIndex)].toDouble()
        }
        val (s1, s2) = if (score(a) <= score(b)) a to b else b to a
        return if (swap) s2 to s1 else s1 to s2
    }
}

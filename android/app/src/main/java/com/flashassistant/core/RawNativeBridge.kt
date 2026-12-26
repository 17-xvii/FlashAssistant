package com.flashassistant.core

class RawDecodeResult(
    val workW: Int,
    val workH: Int,
    val yNorm: FloatArray,
    val clipMask: ByteArray,
    val previewArgb: IntArray,
    val thumbJpeg: ByteArray?,
    val iso: Double,
    val shutter: Double,
    val apertureTimes10: Int,
    val focalLength: Int,
    val model: String,
    val cwlScale: Double
) {
    val aperture: Double get() = apertureTimes10 / 10.0
}

object RawNativeBridge {
    init {
        System.loadLibrary("flashraw")
    }

    external fun nativeDecodeRaw(path: String, maxWorkSide: Int, anchorCwl: Double): RawDecodeResult?
    external fun nativeExtractThumb(path: String): ByteArray?
    external fun nativeCalibrateGray(path: String): DoubleArray?
}

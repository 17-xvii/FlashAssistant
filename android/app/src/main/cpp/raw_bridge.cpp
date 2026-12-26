#include <jni.h>
#include <android/log.h>
#include <libraw/libraw.h>

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <string>
#include <vector>

#define LOG_TAG "FlashRaw"
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

namespace {

inline float computeLuma(float r, float g, float b) {
    return 0.2126f * r + 0.7152f * g + 0.0722f * b;
}

inline uint8_t linearToSrgb8(float x) {
    x = std::clamp(x, 0.0f, 1.0f);
    float s = (x <= 0.0031308f) ? (x * 12.92f) : (1.055f * std::pow(x, 1.0f / 2.4f) - 0.055f);
    return static_cast<uint8_t>(std::clamp(static_cast<int>(std::lround(s * 255.0f)), 0, 255));
}

std::string jstringToStd(JNIEnv* env, jstring s) {
    if (!s) return "";
    const char* c = env->GetStringUTFChars(s, nullptr);
    std::string out(c ? c : "");
    if (c) env->ReleaseStringUTFChars(s, c);
    return out;
}

}  // namespace

extern "C" JNIEXPORT jobject JNICALL
Java_com_flashassistant_core_RawNativeBridge_nativeDecodeRaw(
        JNIEnv* env,
        jobject /*thiz*/,
        jstring jpath,
        jint maxWorkSide,
        jdouble anchorCwl) {
    std::string path = jstringToStd(env, jpath);
    LibRaw raw;

    int ret = raw.open_file(path.c_str());
    if (ret != LIBRAW_SUCCESS) {
        LOGE("open_file failed (%d): %s", ret, path.c_str());
        return nullptr;
    }

    ret = raw.unpack();
    if (ret != LIBRAW_SUCCESS) {
        LOGE("unpack failed (%d): %s", ret, path.c_str());
        return nullptr;
    }

    // 计算无裁切标称白电平比例（规避 user_sat 人为裁掉高光）
    float bl = static_cast<float>(raw.imgdata.color.black);
    float wl = static_cast<float>(raw.imgdata.color.maximum);
    float cwl = wl;
    if (raw.imgdata.color.linear_max[0] > 0) {
        cwl = static_cast<float>(raw.imgdata.color.linear_max[0]);
    }
    if (cwl <= bl + 1.0f) cwl = wl;
    float cwlScale = (cwl < wl && wl > bl + 1.0f) ? ((wl - bl) / std::max(cwl - bl, 1.0f)) : 1.0f;
    if (cwlScale < 1.0f) cwlScale = 1.0f;

    // 读取相机 EXIF 参数（与 Python radiometry.py 完全一致）
    double iso = raw.imgdata.other.iso_speed > 0 ? raw.imgdata.other.iso_speed : 100.0;
    double shutter = raw.imgdata.other.shutter > 0 ? raw.imgdata.other.shutter : 0.00625;
    double aperture = raw.imgdata.other.aperture > 0 ? raw.imgdata.other.aperture : 1.8;
    double focal = raw.imgdata.other.focal_len > 0 ? raw.imgdata.other.focal_len : 35.0;
    std::string make(raw.imgdata.idata.make);
    std::string model(raw.imgdata.idata.model);
    std::string fullModel = model.empty() ? "Sony A7C" : (make.empty() ? model : (make + " " + model));
    int thumbFlip = raw.imgdata.sizes.flip;

    // 16-bit 纯线性解码（零自动提亮、相机白平衡、sRGB 色域、高光硬切留真）
    raw.imgdata.params.output_bps = 16;
    raw.imgdata.params.no_auto_bright = 1;
    raw.imgdata.params.gamm[0] = 1.0;
    raw.imgdata.params.gamm[1] = 1.0;
    raw.imgdata.params.use_camera_wb = 1;
    raw.imgdata.params.output_color = 1; // sRGB
    raw.imgdata.params.highlight = 0;    // Clip
    raw.imgdata.params.half_size = 1;    // 移动端半分辨率去马赛克：速度快 4 倍且精度无损
    raw.imgdata.params.user_qual = 0;    // 线性插值极速模式

    ret = raw.dcraw_process();
    if (ret != LIBRAW_SUCCESS) {
        LOGE("dcraw_process failed (%d)", ret);
        return nullptr;
    }

    int errc = 0;
    libraw_processed_image_t* img = raw.dcraw_make_mem_image(&errc);
    if (!img || img->type != LIBRAW_IMAGE_BITMAP || img->colors != 3 || img->bits != 16) {
        LOGE("dcraw_make_mem_image failed (%d)", errc);
        if (img) LibRaw::dcraw_clear_mem(img);
        return nullptr;
    }

    int srcW = img->width;
    int srcH = img->height;
    float scale = 1.0f;
    int maxDim = std::max(srcW, srcH);
    if (maxWorkSide > 0 && maxDim > maxWorkSide) {
        scale = static_cast<float>(maxWorkSide) / static_cast<float>(maxDim);
    }
    int dstW = std::max(1, static_cast<int>(std::lround(srcW * scale)));
    int dstH = std::max(1, static_cast<int>(std::lround(srcH * scale)));
    int total = dstW * dstH;

    std::vector<float> yNorm(total, 0.0f);
    std::vector<jbyte> clipMask(total, 0);
    std::vector<jint> previewArgb(total, 0);

    const uint16_t* data16 = reinterpret_cast<const uint16_t*>(img->data);
    float invAnchor = 1.0f / static_cast<float>(std::max(anchorCwl, 1e-4));

    for (int y = 0; y < dstH; ++y) {
        int sy0 = static_cast<int>(static_cast<int64_t>(y) * srcH / dstH);
        int sy1 = std::max(sy0 + 1, static_cast<int>(static_cast<int64_t>(y + 1) * srcH / dstH));
        for (int x = 0; x < dstW; ++x) {
            int sx0 = static_cast<int>(static_cast<int64_t>(x) * srcW / dstW);
            int sx1 = std::max(sx0 + 1, static_cast<int>(static_cast<int64_t>(x + 1) * srcW / dstW));

            float sr = 0.0f, sg = 0.0f, sb = 0.0f;
            int cnt = 0;
            int clipCnt = 0;
            for (int sy = sy0; sy < sy1; ++sy) {
                const uint16_t* row = data16 + (sy * srcW * 3);
                for (int sx = sx0; sx < sx1; ++sx) {
                    float r = row[sx * 3 + 0] / 65535.0f;
                    float g = row[sx * 3 + 1] / 65535.0f;
                    float b = row[sx * 3 + 2] / 65535.0f;
                    sr += r;
                    sg += g;
                    sb += b;
                    if (r >= 0.985f || g >= 0.985f || b >= 0.985f) clipCnt++;
                    cnt++;
                }
            }
            float invCnt = 1.0f / std::max(cnt, 1);
            float r = sr * invCnt;
            float g = sg * invCnt;
            float b = sb * invCnt;

            float rc = r * cwlScale;
            float gc = g * cwlScale;
            float bc = b * cwlScale;

            int idx = y * dstW + x;
            yNorm[idx] = computeLuma(rc, gc, bc) * invAnchor;
            clipMask[idx] = (clipCnt > cnt * 0.25f) ? 1 : 0;

            uint8_t r8 = linearToSrgb8(rc);
            uint8_t g8 = linearToSrgb8(gc);
            uint8_t b8 = linearToSrgb8(bc);
            previewArgb[idx] = static_cast<jint>(
                    (0xFFu << 24) | (static_cast<uint32_t>(r8) << 16) |
                    (static_cast<uint32_t>(g8) << 8) | static_cast<uint32_t>(b8));
        }
    }
    LibRaw::dcraw_clear_mem(img);

    // 可选提取内嵌 JPEG 缩略图供高质量人脸检测/选图显示
    jbyteArray jThumbBytes = nullptr;
    if (raw.unpack_thumb() == LIBRAW_SUCCESS && raw.imgdata.thumbnail.tformat == LIBRAW_THUMBNAIL_JPEG) {
        int tlen = static_cast<int>(raw.imgdata.thumbnail.tlength);
        if (tlen > 0 && raw.imgdata.thumbnail.thumb != nullptr) {
            jThumbBytes = env->NewByteArray(tlen);
            env->SetByteArrayRegion(jThumbBytes, 0, tlen, reinterpret_cast<const jbyte*>(raw.imgdata.thumbnail.thumb));
        }
    }

    jclass cls = env->FindClass("com/flashassistant/core/RawDecodeResult");
    if (!cls) {
        LOGE("Cannot find RawDecodeResult class");
        return nullptr;
    }
    jmethodID ctor = env->GetMethodID(cls, "<init>", "(II[F[B[I[BDDIILjava/lang/String;D)V");
    if (!ctor) {
        LOGE("Cannot find RawDecodeResult constructor");
        return nullptr;
    }

    jfloatArray jyNorm = env->NewFloatArray(total);
    env->SetFloatArrayRegion(jyNorm, 0, total, yNorm.data());

    jbyteArray jClip = env->NewByteArray(total);
    env->SetByteArrayRegion(jClip, 0, total, clipMask.data());

    jintArray jPreview = env->NewIntArray(total);
    env->SetIntArrayRegion(jPreview, 0, total, previewArgb.data());

    jstring jModel = env->NewStringUTF(fullModel.c_str());

    return env->NewObject(
            cls, ctor,
            dstW, dstH,
            jyNorm, jClip, jPreview, jThumbBytes,
            iso, shutter,
            static_cast<jint>(std::lround(aperture * 10.0)),
            static_cast<jint>(std::lround(focal)),
            jModel,
            static_cast<jdouble>(cwlScale));
}

extern "C" JNIEXPORT jbyteArray JNICALL
Java_com_flashassistant_core_RawNativeBridge_nativeExtractThumb(
        JNIEnv* env,
        jobject /*thiz*/,
        jstring jpath) {
    std::string path = jstringToStd(env, jpath);
    LibRaw raw;
    if (raw.open_file(path.c_str()) != LIBRAW_SUCCESS) return nullptr;
    if (raw.unpack_thumb() != LIBRAW_SUCCESS) return nullptr;
    if (raw.imgdata.thumbnail.tformat != LIBRAW_THUMBNAIL_JPEG) return nullptr;
    int tlen = static_cast<int>(raw.imgdata.thumbnail.tlength);
    if (tlen <= 0 || !raw.imgdata.thumbnail.thumb) return nullptr;
    jbyteArray out = env->NewByteArray(tlen);
    env->SetByteArrayRegion(out, 0, tlen, reinterpret_cast<const jbyte*>(raw.imgdata.thumbnail.thumb));
    return out;
}

extern "C" JNIEXPORT jdoubleArray JNICALL
Java_com_flashassistant_core_RawNativeBridge_nativeCalibrateGray(
        JNIEnv* env,
        jobject /*thiz*/,
        jstring jpath) {
    std::string path = jstringToStd(env, jpath);
    LibRaw raw;
    if (raw.open_file(path.c_str()) != LIBRAW_SUCCESS) return nullptr;
    if (raw.unpack() != LIBRAW_SUCCESS) return nullptr;

    float bl = static_cast<float>(raw.imgdata.color.black);
    float wl = static_cast<float>(raw.imgdata.color.maximum);
    float cwl = raw.imgdata.color.linear_max[0] > 0 ? static_cast<float>(raw.imgdata.color.linear_max[0]) : wl;
    if (cwl <= bl + 1.0f) cwl = wl;
    float cwlScale = (cwl < wl && wl > bl + 1.0f) ? ((wl - bl) / std::max(cwl - bl, 1.0f)) : 1.0f;

    raw.imgdata.params.output_bps = 16;
    raw.imgdata.params.no_auto_bright = 1;
    raw.imgdata.params.gamm[0] = 1.0;
    raw.imgdata.params.gamm[1] = 1.0;
    raw.imgdata.params.use_camera_wb = 1;
    raw.imgdata.params.output_color = 1;
    raw.imgdata.params.highlight = 0;
    raw.imgdata.params.half_size = 1;
    if (raw.dcraw_process() != LIBRAW_SUCCESS) return nullptr;

    int errc = 0;
    libraw_processed_image_t* img = raw.dcraw_make_mem_image(&errc);
    if (!img || img->type != LIBRAW_IMAGE_BITMAP || img->colors != 3 || img->bits != 16) {
        if (img) LibRaw::dcraw_clear_mem(img);
        return nullptr;
    }

    int w = img->width, h = img->height;
    int x0 = static_cast<int>(w * 0.4), x1 = static_cast<int>(w * 0.6);
    int y0 = static_cast<int>(h * 0.4), y1 = static_cast<int>(h * 0.6);
    const uint16_t* data16 = reinterpret_cast<const uint16_t*>(img->data);
    std::vector<float> vals;
    vals.reserve((x1 - x0) * (y1 - y0));
    for (int y = y0; y < y1; ++y) {
        const uint16_t* row = data16 + (y * w * 3);
        for (int x = x0; x < x1; ++x) {
            float r = row[x * 3 + 0] / 65535.0f * cwlScale;
            float g = row[x * 3 + 1] / 65535.0f * cwlScale;
            float b = row[x * 3 + 2] / 65535.0f * cwlScale;
            vals.push_back(computeLuma(r, g, b));
        }
    }
    LibRaw::dcraw_clear_mem(img);
    if (vals.empty()) return nullptr;
    size_t mid = vals.size() / 2;
    std::nth_element(vals.begin(), vals.begin() + mid, vals.end());
    jdouble outVals[2] = {static_cast<jdouble>(vals[mid]), static_cast<jdouble>(cwlScale)};
    jdoubleArray res = env->NewDoubleArray(2);
    env->SetDoubleArrayRegion(res, 0, 2, outVals);
    return res;
}

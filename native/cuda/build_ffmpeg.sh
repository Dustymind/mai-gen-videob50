#!/usr/bin/env bash
# Build a minimal static FFmpeg SDK from FFmpeg and nv-codec-headers sources.
# Windows: run in a MinGW x64 shell.
# Linux: run from a normal shell with the same sources and build dependencies.
set -eu
ffmpeg=$(cd "$1" && pwd)
headers=$(cd "$2" && pwd)
mkdir -p "$3"
build=$(cd "$3" && pwd)
cd "$build"

case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) windows=1 ;;
    Linux*) windows=0 ;;
    *) echo "Unsupported OS: $(uname -s)" >&2; exit 1 ;;
esac

if command -v pkgconf >/dev/null 2>&1; then
    pkg_config=pkgconf
else
    pkg_config=pkg-config
fi

if [[ $windows -eq 1 ]]; then
    prefix=$(cygpath -am "$build/sdk")
    sed "s|@@PREFIX@@|$(cygpath -am "$headers")|g" "$headers/ffnvcodec.pc.in" > ffnvcodec.pc
    export PKG_CONFIG_PATH="$(cygpath -am "$build")"
    target_args=(--target-os=mingw32 --arch=x86_64)
else
    prefix="$build/sdk"
    sed "s|@@PREFIX@@|$headers|g" "$headers/ffnvcodec.pc.in" > ffnvcodec.pc
    export PKG_CONFIG_PATH="$build"
    target_args=(--target-os=linux --arch=x86_64)
fi

"$ffmpeg/configure" --prefix="$prefix" "${target_args[@]}" --pkg-config="$pkg_config" \
    --disable-autodetect --disable-everything --disable-programs --disable-doc \
    --disable-debug --disable-network --disable-avdevice --disable-avfilter \
    --disable-swscale --disable-swresample --disable-postproc --disable-x86asm \
    --enable-static --disable-shared --enable-ffnvcodec --enable-nvdec --enable-nvenc \
    --enable-protocol=file --enable-demuxer=mov,matroska --enable-muxer=mp4 \
    --enable-parser=h264,hevc,vp9,av1 --enable-hwaccel=h264_nvdec,hevc_nvdec,vp9_nvdec,av1_nvdec \
    --enable-encoder=h264_nvenc
if [[ $windows -eq 1 && ${MAKE:-make} == mingw32-make ]]; then
    native_src=$(realpath --relative-to="$build" "$ffmpeg")
    sed -i "s|$ffmpeg|$native_src|g" makefile ffbuild/config.mak
fi
"${MAKE:-make}" SHELL=sh -j"${JOBS:-8}" install

#!/bin/sh
# build_tesseract.sh - the OCR engine that reads a photographed reference certificate (macOS and Linux).
#
#   sh packaging/ocr/build_tesseract.sh OUT_DIR          (ARCH=arm64 | x86_64 on macOS, default: uname -m)
#
# Builds Tesseract with its own static zlib, libpng and Leptonica from pinned source archives (SHA-256 checked) and
# writes the folder the package build takes through OCR_DIR (packaging/companion.spec):
#   OUT_DIR/tesseract                       the engine program
#   OUT_DIR/tessdata/eng.traineddata        English LSTM model of tessdata_fast (pinned commit, SHA-256 checked)
#   OUT_DIR/tessdata/configs/               Tesseract's config files ("tsv" turns on the TSV output the program reads)
# The program runs it as `tesseract IN.png stdout --psm 6 -l eng tsv` with TESSDATA_PREFIX set to OUT_DIR/tessdata.
# Windows: build_tesseract.ps1 (same pins, MSVC).
#
# What is built, each option name read from the pinned version's CMakeLists.txt:
#   zlib 1.3.2        ZLIB_BUILD_SHARED OFF, ZLIB_BUILD_TESTING OFF                    -> lib/libz.a
#   libpng 1.6.59     PNG_SHARED OFF, PNG_TESTS OFF, PNG_TOOLS OFF, PNG_FRAMEWORK OFF  -> lib/libpng16.a
#   Leptonica 1.87.0  BUILD_SHARED_LIBS OFF, BUILD_PROG OFF, SW_BUILD OFF, PNG and zlib only (GIF, JPEG, TIFF, WebP,
#                     OpenJPEG OFF; the program hands the engine PNG files only), STRICT_CONF ON (fails when PNG or
#                     zlib is not found instead of building without them)
#   Tesseract 5.5.4   BUILD_SHARED_LIBS OFF, BUILD_TRAINING_TOOLS OFF, OPENMP_BUILD OFF, GRAPHICS_DISABLED ON,
#                     DISABLE_ARCHIVE ON, DISABLE_CURL ON, DISABLE_TIFF ON, ENABLE_CCACHE OFF
# zlib and libpng are named to FindZLIB / FindPNG by file (ZLIB_LIBRARY, PNG_LIBRARY), so no copy installed on the
# build machine (Homebrew, the distribution) is picked up.  The engine then links nothing but the system's C / C++
# runtime; the end of the script checks that (otool -L on macOS, ldd on Linux) and fails otherwise.
# macOS: built for ARCH only, deployment target 11.0 (the first macOS release for Apple silicon); the result is
# checked with lipo.  Licences of all five parts: packaging/licenses/ (packaging/third_party.py writes them into
# THIRD_PARTY_LICENSES.txt; the spec copies them into the package next to the engine).
# Needs: cmake 3.22 or later (Tesseract's minimum), a C / C++ compiler, curl, tar.
set -eu
out=${1:?usage: build_tesseract.sh OUT_DIR}

ZLIB_URL=https://github.com/madler/zlib/releases/download/v1.3.2/zlib-1.3.2.tar.gz
ZLIB_SHA=bb329a0a2cd0274d05519d61c667c062e06990d72e125ee2dfa8de64f0119d16
PNG_URL=https://github.com/pnggroup/libpng/archive/refs/tags/v1.6.59.tar.gz
PNG_SHA=2540302a1844ad2b2b501977abecfa850f265f97b78f065a712ab4074a89f5b5
LEPT_URL=https://github.com/DanBloomberg/leptonica/releases/download/1.87.0/leptonica-1.87.0.tar.gz
LEPT_SHA=c73363397f96eb1295602bf44d708a994ad42046c791bf03ea0505d829bdb6a7
TESS_URL=https://github.com/tesseract-ocr/tesseract/archive/refs/tags/5.5.4.tar.gz
TESS_SHA=a8dbf8b8c8ee427ff6ad1d99116502feaf59440af1adb893caf60a6576826cf4
ENG_URL=https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd/eng.traineddata
ENG_SHA=7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2
MACOS_MIN=11.0

os=$(uname -s)
case "$os" in
    Darwin) arch=${ARCH:-$(uname -m)} ;;
    Linux) arch=$(uname -m) ;;
    *) echo "build_tesseract: $os is not macOS or Linux (Windows: build_tesseract.ps1)" >&2; exit 1 ;;
esac
jobs=$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
prefix="$work/prefix"

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
    else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

# fetch URL FILE SHA256: download and refuse a file whose SHA-256 is not the pinned one
fetch() {
    curl -fsSL --retry 3 -o "$work/$2" "$1"
    got=$(sha256 "$work/$2")
    [ "$got" = "$3" ] || { echo "build_tesseract: $2 has SHA-256 $got, pinned $3" >&2; exit 1; }
}

# build SRC_DIR NAME CMAKE_OPTIONS...: configure, build and install into $prefix (Release, static)
build() {
    src=$1; name=$2; shift 2
    if [ "$os" = Darwin ]; then
        set -- -DCMAKE_OSX_ARCHITECTURES="$arch" -DCMAKE_OSX_DEPLOYMENT_TARGET="$MACOS_MIN" "$@"
    fi
    cmake -S "$src" -B "$work/build-$name" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$prefix" \
          -DCMAKE_INSTALL_LIBDIR=lib "$@"
    cmake --build "$work/build-$name" --parallel "$jobs"
    cmake --install "$work/build-$name"
}

fetch "$ZLIB_URL" zlib.tar.gz "$ZLIB_SHA"
fetch "$PNG_URL" libpng.tar.gz "$PNG_SHA"
fetch "$LEPT_URL" leptonica.tar.gz "$LEPT_SHA"
fetch "$TESS_URL" tesseract.tar.gz "$TESS_SHA"
fetch "$ENG_URL" eng.traineddata "$ENG_SHA"
for a in zlib libpng leptonica tesseract; do
    tar -xzf "$work/$a.tar.gz" -C "$work"
done

build "$work/zlib-1.3.2" zlib -DZLIB_BUILD_SHARED=OFF -DZLIB_BUILD_STATIC=ON -DZLIB_BUILD_TESTING=OFF
zlib_a="$prefix/lib/libz.a"
build "$work/libpng-1.6.59" libpng -DPNG_SHARED=OFF -DPNG_STATIC=ON -DPNG_TESTS=OFF -DPNG_TOOLS=OFF \
      -DPNG_FRAMEWORK=OFF -DZLIB_LIBRARY="$zlib_a" -DZLIB_INCLUDE_DIR="$prefix/include"
png_a="$prefix/lib/libpng16.a"
build "$work/leptonica-1.87.0" leptonica -DBUILD_SHARED_LIBS=OFF -DBUILD_PROG=OFF -DSW_BUILD=OFF -DSTRICT_CONF=ON \
      -DENABLE_ZLIB=ON -DENABLE_PNG=ON -DENABLE_GIF=OFF -DENABLE_JPEG=OFF -DENABLE_TIFF=OFF -DENABLE_WEBP=OFF \
      -DENABLE_OPENJPEG=OFF -DZLIB_LIBRARY="$zlib_a" -DZLIB_INCLUDE_DIR="$prefix/include" \
      -DPNG_LIBRARY="$png_a" -DPNG_PNG_INCLUDE_DIR="$prefix/include"
build "$work/tesseract-5.5.4" tesseract -DBUILD_SHARED_LIBS=OFF -DBUILD_TRAINING_TOOLS=OFF -DBUILD_TESTS=OFF \
      -DOPENMP_BUILD=OFF -DGRAPHICS_DISABLED=ON -DDISABLE_ARCHIVE=ON -DDISABLE_CURL=ON -DDISABLE_TIFF=ON \
      -DENABLE_CCACHE=OFF -DINSTALL_CONFIGS=ON -DLeptonica_DIR="$prefix/lib/cmake/leptonica"

rm -rf "$out"
mkdir -p "$out/tessdata"
cp "$prefix/bin/tesseract" "$out/tesseract"
chmod 755 "$out/tesseract"
cp "$work/eng.traineddata" "$out/tessdata/eng.traineddata"
cp -R "$prefix/share/tessdata/configs" "$out/tessdata/configs"
[ -f "$out/tessdata/configs/tsv" ] || { echo "build_tesseract: configs/tsv was not installed" >&2; exit 1; }

# the engine links only the system's C / C++ runtime
if [ "$os" = Darwin ]; then
    got=$(lipo -archs "$out/tesseract")
    [ "$got" = "$arch" ] || { echo "build_tesseract: engine built for '$got', wanted '$arch'" >&2; exit 1; }
    bad=$(otool -L "$out/tesseract" | tail -n +2 | awk '{print $1}' | grep -v -E '^/usr/lib/|^/System/Library/' || true)
else
    bad=$(ldd "$out/tesseract" | awk '{print $1}' | grep -v -E \
          '^(linux-vdso\.so\.1|libc\.so\.6|libm\.so\.6|libstdc\+\+\.so\.6|libgcc_s\.so\.1|libpthread\.so\.0|libdl\.so\.2|librt\.so\.1|/lib6?4?/ld-linux-x86-64\.so\.2|/lib/ld-linux-aarch64\.so\.1)$' || true)
fi
[ -z "$bad" ] || { echo "build_tesseract: the engine links libraries outside the C / C++ runtime:" >&2; echo "$bad" >&2; exit 1; }

TESSDATA_PREFIX="$out/tessdata" "$out/tesseract" --version
TESSDATA_PREFIX="$out/tessdata" "$out/tesseract" --list-langs | grep -qx eng || \
    { echo "build_tesseract: --list-langs does not list eng" >&2; exit 1; }
echo "build_tesseract: $out ($os $arch)"

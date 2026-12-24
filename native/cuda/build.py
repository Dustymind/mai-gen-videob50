"""Build the standalone renderer: Windows uses a static FFmpeg SDK, Linux uses system FFmpeg shared libraries."""
import argparse
import ctypes as ct
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
IS_WINDOWS = sys.platform == "win32"


def find_cuda():
    candidates = [os.environ.get("CUDA_HOME"), os.environ.get("CUDA_PATH"), "/usr/local/cuda"]
    for candidate in candidates:
        if not candidate:
            continue
        cuda = Path(candidate)
        if (cuda / "include/cuda.h").is_file():
            return cuda
    nvcc = shutil.which("nvcc")
    if nvcc:
        return Path(nvcc).resolve().parent.parent
    raise FileNotFoundError("Cannot locate CUDA toolkit; pass --cuda")


def nvrtc_paths(cuda):
    if IS_WINDOWS:
        bin_dir = cuda / "bin"
        api = next(p for p in bin_dir.rglob("nvrtc64*.dll") if "alt" not in p.name)
        builtins = next(bin_dir.rglob("nvrtc-builtins64_*.dll"))
        return api, builtins
    for lib_dir in (cuda / "lib64", cuda / "lib", cuda / "targets/x86_64-linux/lib"):
        if not lib_dir.is_dir():
            continue
        api = [p for p in lib_dir.glob("libnvrtc.so*") if p.is_file()]
        builtins = [p for p in lib_dir.glob("libnvrtc-builtins.so*") if p.is_file()]
        if api and builtins:
            api.sort(key=lambda p: (p.name != "libnvrtc.so", p.name))
            builtins.sort(key=lambda p: (p.name != "libnvrtc-builtins.so", p.name))
            return api[0], builtins[0]
    raise FileNotFoundError(f"Cannot find libnvrtc shared libraries under {cuda}")


def compile_kernel(api_path, builtins_path, arch):
    if IS_WINDOWS:
        context = os.add_dll_directory(str(api_path.parent))
    else:
        context = None
    try:
        if IS_WINDOWS:
            builtins = ct.WinDLL(str(builtins_path))
            api = ct.WinDLL(str(api_path))
        else:
            builtins = ct.CDLL(str(builtins_path), mode=ct.RTLD_GLOBAL)
            api = ct.CDLL(str(api_path))
        program = ct.c_void_p()

        def check(code):
            if code:
                raise RuntimeError(f"NVRTC error {code} for {arch}")

        check(api.nvrtcCreateProgram(ct.byref(program), (HERE / "compose.cu").read_bytes(),
                                     b"compose.cu", 0, None, None))
        try:
            flags = (ct.c_char_p * 2)(f"--gpu-architecture={arch}".encode(), b"--std=c++14")
            if api.nvrtcCompileProgram(program, len(flags), flags):
                length = ct.c_size_t()
                check(api.nvrtcGetProgramLogSize(program, ct.byref(length)))
                log = ct.create_string_buffer(length.value)
                check(api.nvrtcGetProgramLog(program, log))
                raise RuntimeError(log.value.decode(errors="replace"))
            kind = "PTX" if arch.startswith("compute_") else "CUBIN"
            size = ct.c_size_t()
            check(getattr(api, f"nvrtcGet{kind}Size")(program, ct.byref(size)))
            data = ct.create_string_buffer(size.value)
            check(getattr(api, f"nvrtcGet{kind}")(program, data))
            return data.raw
        finally:
            api.nvrtcDestroyProgram(ct.byref(program))
    finally:
        if context is not None:
            context.close()


def parse_arch(value):
    text = value.strip().lower()
    if text.startswith("compute_"):
        kind, digits = "ptx", text[len("compute_"):]
    elif text.startswith("sm_"):
        kind, digits = "cubin", text[len("sm_"):]
    elif text.isdigit():
        kind, digits = "cubin", text
    else:
        raise ValueError(f"Invalid architecture {value!r}; use sm_XY or compute_XY")
    if not digits.isdigit():
        raise ValueError(f"Invalid architecture {value!r}; use sm_XY or compute_XY")
    number = int(digits)
    if number < 10:
        raise ValueError(f"Invalid architecture {value!r}")
    return kind, number


def detected_compute_cap():
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            major, minor = line.split(".", 1)
            return int(major) * 10 + int(minor)
        except ValueError:
            continue
    return None


def resolve_arches(specs):
    """Return (sorted cubin numbers, PTX number) for the embedded kernels.h."""
    if specs:
        cubins, ptx = [], None
        for spec in specs:
            kind, number = parse_arch(spec)
            if kind == "ptx":
                if ptx is not None and ptx != number:
                    raise ValueError("Only one compute_* PTX target is supported")
                ptx = number
            elif number not in cubins:
                cubins.append(number)
        cubins.sort()
        if ptx is None:
            ptx = 52 if IS_WINDOWS else 75
        return cubins, ptx
    if IS_WINDOWS:
        # Preserve the original Windows target set for release builds.
        return [52, 60, 61, 70, 75, 80, 86], 52
    cap = detected_compute_cap()
    if cap is not None:
        return [cap], 75 if cap >= 75 else cap
    # Conservative fallback when GPU detection is unavailable.
    return [75, 80, 86, 89, 90, 120], 75


def write_header(path, cuda, cubins, ptx):
    api_path, builtins_path = nvrtc_paths(cuda)
    with path.open("w", encoding="ascii") as header:
        data = compile_kernel(api_path, builtins_path, f"compute_{ptx}")
        header.write("static const unsigned char portable_ptx[] = {\n")
        for i in range(0, len(data), 32):
            header.write(",".join(map(str, data[i:i+32])) + ",\n")
        header.write("};\n")
        for number in cubins:
            data = compile_kernel(api_path, builtins_path, f"sm_{number}")
            header.write(f"static const unsigned char sm{number}[] = {{\n")
            for i in range(0, len(data), 32):
                header.write(",".join(map(str, data[i:i+32])) + ",\n")
            header.write("};\n")
        header.write("static const struct { int major, minor; const unsigned char* data; } kernels[] = {")
        if cubins:
            for number in cubins:
                header.write(f"{{{number // 10},{number % 10},sm{number}}},")
        else:
            header.write("{-1,-1,nullptr}")
        header.write("};\n")


def link_windows(ffmpeg, cuda, output, temporary):
    env = dict(os.environ, PKG_CONFIG_LIBDIR=str(ffmpeg / "lib/pkgconfig"))
    libs = subprocess.check_output(["pkgconf", "--static", "--libs", "libavformat", "libavcodec",
                                    "libavutil"], text=True, env=env)
    subprocess.run(["g++", "-std=c++17", "-O3", "-Wall", "-Wextra", "-s", "-static",
                    "-DEMBED_CUDA_KERNEL", "-I" + temporary, "-I" + str(ffmpeg / "include"),
                    "-I" + str(cuda / "include"), str(HERE / "render.cpp"), *shlex.split(libs),
                    str(cuda / "lib/x64/cuda.lib"), "-o", str(output)], check=True)


def link_linux(cuda, output, temporary):
    pkg_config = shutil.which("pkg-config") or shutil.which("pkgconf")
    if not pkg_config:
        raise RuntimeError("pkg-config is required to locate the system FFmpeg libraries")
    packages = ["libavformat", "libavcodec", "libavutil"]
    cflags = shlex.split(subprocess.check_output(
        [pkg_config, "--cflags", *packages], text=True))
    libs = shlex.split(subprocess.check_output(
        [pkg_config, "--libs", *packages], text=True))
    driver = []
    system_libcuda = any(
        Path(p).exists() for p in ("/usr/lib/x86_64-linux-gnu/libcuda.so", "/usr/lib64/libcuda.so",
                                   "/lib/x86_64-linux-gnu/libcuda.so"))
    if not system_libcuda:
        stubs = cuda / "lib64/stubs"
        if (stubs / "libcuda.so").exists():
            driver.append("-L" + str(stubs))
    driver.append("-lcuda")
    subprocess.run(["g++", "-std=c++17", "-O3", "-Wall", "-Wextra", "-s", "-DEMBED_CUDA_KERNEL",
                    "-I" + temporary, "-I" + str(cuda / "include"), *cflags,
                    str(HERE / "render.cpp"), *libs, *driver, "-o", str(output)], check=True)
    output.chmod(output.stat().st_mode | 0o111)


def build(ffmpeg, cuda, output, arch_specs=None):
    cubins, ptx = resolve_arches(arch_specs)
    with tempfile.TemporaryDirectory() as temporary:
        write_header(Path(temporary) / "kernels.h", cuda, cubins, ptx)
        output.parent.mkdir(parents=True, exist_ok=True)
        if IS_WINDOWS:
            link_windows(ffmpeg, cuda, output, temporary)
        else:
            link_linux(cuda, output, temporary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", type=Path, required=IS_WINDOWS,
                        help="FFmpeg SDK produced by build_ffmpeg.sh (Windows only; Linux uses system FFmpeg)")
    parser.add_argument("--cuda", type=Path, default=None,
                        help="CUDA toolkit with NVRTC headers/libs (default: discover CUDA_HOME or /usr/local/cuda)")
    parser.add_argument("--output", type=Path,
                        default=HERE / ("windows-x64/render.exe" if IS_WINDOWS else "linux-x64/render"))
    parser.add_argument("--arch", action="append", default=None,
                        help="Embedded target, repeatable (e.g. --arch sm_120 --arch compute_75); "
                             "defaults to auto-detecting the GPU plus a portable PTX fallback")
    args = parser.parse_args()
    cuda = args.cuda.resolve() if args.cuda else find_cuda().resolve()
    ffmpeg = args.ffmpeg.resolve() if args.ffmpeg else None
    build(ffmpeg, cuda, args.output.resolve(), args.arch)

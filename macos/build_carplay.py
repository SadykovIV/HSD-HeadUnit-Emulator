"""Build the signed-in-bundle ScreenCaptureKit bridge for the macOS desktop."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'build' / 'mac-headunit' / 'assets'


def build(assets=ASSETS):
    assets.mkdir(parents=True, exist_ok=True)
    name = 'libhsd_carplay.dylib'
    subprocess.run([
        'xcrun', 'clang', '-dynamiclib', '-fobjc-arc', '-fblocks', '-O2', '-Wall',
        '-arch', 'arm64', '-mmacosx-version-min=14.0', '-Wl,-install_name,@rpath/' + name,
        '-fmodules-cache-path=' + str(assets.parent / 'clang-cache'),
        '-framework', 'Foundation', '-framework', 'AppKit', '-framework', 'ScreenCaptureKit',
        '-framework', 'CoreVideo', '-framework', 'CoreMedia', '-framework', 'CoreGraphics',
        '-framework', 'ApplicationServices', str(ROOT / 'macos' / 'carplay_window.m'),
        '-o', str(assets / name),
    ], check=True)


if __name__ == '__main__':
    build()

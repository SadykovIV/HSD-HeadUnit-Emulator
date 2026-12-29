# HSD HeadUnit Emulator

**Stable release 0.8.0 · 29 December 2026** · [Русский](README.ru.md) · [Downloads](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.8.0) · [Changelog](CHANGELOG.md)

Use your computer as a head unit to set up HSD at home. Connect a phone over USB or a local network to try the display, controls and audio. Choose CarLife, Android Auto, CarbitLink, WeLink A1, Huawei HiCar, Car-Link (CarAuto) or ICCOA Carlink. The CarPlay test receiver handles AirPlay after an iAP2 accessory starts the session. [Connections and limitations](docs/PROJECTION_RECEIVERS.md)

**Wired CarPlay on Mac (experimental).** Connect an unlocked iPhone, choose **CarPlay → iPhone · USB**, allow Screen Recording for video and Accessibility for input, then click **Подключить**. HSD shows and controls one [Apple simulator window](https://developer.apple.com/documentation/carplay/testing-your-app-in-carplay-simulator). Device Hub handles USB and audio. If prompted, select the physical iPhone and choose **Device → CarPlay Simulator**. Windows supports the network test receiver only.

Open **Настроить ГУ** to choose a resolution, frame rate and touch mode. Android Auto and ICCOA also support DPI settings. Select **Сохранить ГУ…** to save a preset and switch between presets in **Моё ГУ**.

The Windows ZIP includes the offline WinUSB installation kit and Zadig 2.9. Select **Драйверы USB** to open the setup for your transport. Huawei HiCar uses a CDC-NCM network adapter.

**The application interface is currently in Russian.** This is not an official Baidu or Honda product. It does not install Android components or modify device firmware.

The renamed app uses your existing CarLife settings and reports. The original project is [Carlife_on_box](https://github.com/SadykovIV/Carlife_on_box).

For **Wizcar A2** over USB, unplug and reconnect the adapter after ending a session, then refresh the USB list and connect again.

## Download and run

Choose the **0.8.0** ZIP for your computer. Python, Qt and the other runtime libraries are included.

| Download | Requirements and launch |
| --- | --- |
| [macOS arm64 ZIP](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/download/v0.8.0/HSD-HeadUnit-Emulator-0.8.0-macOS-arm64.zip) | Apple Silicon, **macOS 26+**. Extract and open `HSD HeadUnit Emulator.app`. |
| [Windows x64 ZIP](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/download/v0.8.0/HSD-HeadUnit-Emulator-0.8.0-Windows-x64.zip) | Extract the **whole folder** and run `HSDHeadUnitEmulator.exe` as a normal user. Keep it next to `runtime`. |

The macOS app has an ad hoc signature and is not notarized. The Windows app and its driver helper are not Authenticode signed.

[SHA256 checksums](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/download/v0.8.0/SHA256SUMS) · [Source ZIP](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/archive/refs/tags/v0.8.0.zip)

Choose **Демо без телефона** to try the display and controls. Select **Звук → Проверить динамики** to check your speakers. You can also launch the CarLife demo from the command line.

```sh
open "HSD HeadUnit Emulator.app" --args --demo
```

```powershell
& '.\HSDHeadUnitEmulator.exe' --demo
```

## What it does

### Instrument cluster and HUD

**The instrument cluster displays the map.** Open **Android Auto → Приборка и HUD → Разрешение приборки**. Pick a preset or choose **Свой размер** and enter even pixel dimensions such as 1024 × 600. In HSD Test, select your navigation app under **Обслуживание → Приборная панель → Android Auto** and enable its output. Use **Карта в окне** to move the read-only map to another monitor. To change the size during a session, click **Применить и переподключить**. [Sizes and setup in Russian](docs/PROJECTION_RECEIVERS.md#приборка-android-auto)

**The HUD displays the turn arrow and distance.** Enable guidance in HSD for **Android Auto** or **CarLife**, then choose **HUD в окне**. This window stays dark between routes and works with map video disabled. The sidebar displays track information and artwork separately. Try **CarLife → Приборка и HUD → Запустить демо HUD** without a phone or car.

The default is **CarLife v2 · Honda**. Under **Параметры ГУ → Протокол CarLife**, versions 2.1, 3.0, 3.1, 4.0 and 4.1 support authentication and negotiated encryption. [Configuration and compatibility (Russian)](docs/CARLIFE_AUTH.md)

### Choosing a USB phone

The picker initially shows recognized phones and Android accessories. A single phone is preselected. If several are present, choose one by port. Only **«Подключить»** (Connect) starts a session.

If the phone is missing, refresh the list or choose **«Все USB»** (All USB) to see every device with its USB ID and port. Select one manually or use **«Только телефоны»** (Phones only) to restore the filter. Disconnecting the selected phone leaves the picker unselected until that phone returns or you make another choice.

### Reconnecting over USB

If the phone is already in CarLife accessory mode, click **«Подключить»** (Connect). After a USB address change, the emulator can recognize a previously verified phone by its port and serial number. If another emulator window holds the port, click **«Отключить»** (Disconnect) in that window. The new connection waits up to a minute and continues as soon as the port becomes available.

On macOS, the emulator also shows the name of an application holding the CarLife interface when the system provides it. If it shows `livi-helperd`, quit **LIVI** with **⌘Q**. If the phone is still in an Android Auto session, open HeadSwap, reconnect the cable once to the same port and click **«Подключить»**.

### First USB connection on Windows

Select **USB**, your phone and **«Подключить»** (Connect). Switching to accessory mode (AOA) may change the USB ID. Normal connection does not install a driver. The bundled `libusb-1.0.dll` is an application library. Windows' default Android/Samsung driver may support MTP or ADB without exposing the CarLife function.

- **`18d1:2d00`** is an accessory without ADB. Use Connect; the driver wizard does not configure this ID. Android USB debugging is not required for CarLife.
- **`18d1:2d01`** has separate CarLife and ADB functions. Leave a working connection alone. Otherwise end the active session and use **«Драйверы USB» → «Настроить WinUSB…»**. Check the physical port and **`USB\VID_18D1&PID_2D01&MI_00`**. **«Зарегистрировать»** registers an access path for an existing WinUSB binding; **«Назначить WinUSB»** may replace the driver on that interface only. Only the helper requests elevation after confirmation. Click Connect manually when the setup check passes.

For manual installation open **Драйверы USB → Папка Drivers**. For 18D1:2D01 select **Interface 0 / MI_00** in Zadig. The included guide also covers the single-function 18D1:2D00 accessory. [Windows driver guide (Russian)](windows/DRIVERS.ru.txt)

### Emulator features

- USB Android Open Accessory connection to the selected device. **AOA is always enabled for USB**; scanning the device list does not switch devices into accessory mode. A separate **Wi-Fi** mode uses native six-channel CarLife, phone discovery and manual IP entry. TCP remains available for the multiplexed development stream.
- H.264 projection with requested resolution/FPS, negotiated-mode diagnostics, fit/crop, rotation, fullscreen and screenshots. The device decides which stream modes it accepts.
- Independent macOS trackpad and touchscreen contacts following the Honda Connect input model: pinch, rotation and two-finger pan. Default Legacy dual supports **two contacts**; explicit Action3 supports **up to four**. Alt + mouse and Ctrl/Cmd + wheel remain available.
- Navigation, music and received **JPEG/PNG artwork** in the sidebar. Missing or invalid artwork clears the previous cover.
- Received Media/TTS/VR audio playback, output-device selection, volume, mute and optional PCM/WAV recording. Microphone input is not implemented.
- Optional USB AOA 2.0 HID keyboard, text submission and host-to-device clipboard paste. Navigation and media commands are also available.
- Dark, light and system themes, selected at the bottom right; session logs, counters and report export. Video pixels retain their original colors.

The **Звук** tab shows whether audio packets are arriving and whether the app is sending a signal to the selected output. In CarbitLink mode, HSD plays audio over Bluetooth or through the phone speaker.

### Wireless connection

Put the computer and phone on the same network, or connect the computer to the phone hotspot. Enable Wi-Fi waiting in HeadSwap. With **HeadSwap Desktop 0.6.0**, select **«Тип подключения» → «Wi-Fi» → «Подключить»** and grant the requested permissions. In the emulator select **Wi-Fi → «Найти»**, choose the phone and connect. You can also enter its IP manually; all six ports are selected automatically.

This LAN transport requires no USB, WinUSB or ADB. Allow local network access in the firewall and ensure the network permits client-to-client traffic. Automatic automotive Bluetooth/Wi-Fi Direct pairing is outside this implementation. [Protocol, pinned sources and detailed instructions](docs/WIRELESS_PROTOCOL.md).

### Light theme

![CarLife HeadUnit Emulator, light theme](docs/images/light.png)

### Dark theme

![CarLife HeadUnit Emulator, dark theme](docs/images/dark.png)

## Keyboard, clipboard and compatibility

Enable **«Клавиатура по USB»** (USB keyboard) before connecting. This optional HID setting is separate from the always-enabled USB AOA transport. HID registration starts after the CarLife stream is established. The device must accept AOA 2.0 HID registration. Choose **US** or **RU**, select the same **physical keyboard layout on Android**, and keep **Caps Lock off**. Click the remote text field before typing or pasting.

Paste sends local clipboard text as physical key presses **from the computer to the device only**. It does not read the Android clipboard or synchronize clipboards, and it does not use ADB. Supported text is US printable ASCII or the standard Russian ЙЦУКЕН layout and its mapped punctuation; arbitrary Unicode, emoji and automatic mixed-layout input are unsupported. An unsupported character rejects the entire submission. Each submission is limited to 4,096 characters; Enter and Tab retain their usual field actions. Text is not written to session logs.

**Actual text delivery through HID has not been confirmed on physical hardware.** A prior source run with HeadSwap confirmed USB negotiation, video and HID registration/cleanup. Multitouch behavior also depends on the device. Wireless projection requires a shared network and a compatible CarLife peer.

## Run from source

Use Python 3.13 and install the desktop dependencies so video and Qt tests are available. From the repository root on macOS/Linux:

```sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-hu.txt
python -m hu_lab.desktop --demo
```

On Windows, create the environment with `py -3.13 -m venv .venv`; use `.\.venv\Scripts\python.exe` in place of `python` in the last two commands. Source runs with real USB require native libusb (1.0.30 on Windows). For the driver setup helper use the complete Windows package.

On Linux, use Python 3.13 with the pinned dependencies. The PySide6 6.12.0 Linux wheel has a signal-reference bug under Python 3.11; its minimal reproduction does not use application code. The packaged macOS runtime was verified separately. A related build-header problem is documented in the [CPython limited-ABI fix](https://github.com/python/cpython/commit/9258f3da9175134d03f2c8c7c7eed223802ad945); the wheel's build headers have not been confirmed.

## Build

On Apple Silicon with native arm64 Python, after creating the environment above:

```sh
python -m pip install -r macos/requirements-build.txt
brew install libusb
./tools/build-mac-headunit
```

Output: `dist/HSD HeadUnit Emulator.app`. The builder verifies architecture, local signature, runtime imports and native dependency paths. `HU_PYTHON=/absolute/path/to/python` selects a different interpreter; `--libusb /path/to/libusb-1.0.dylib` selects the library.

The Windows x64 builder runs on macOS or Linux with Python, Pillow and LLVM tools (`clang`, `lld-link`, `llvm-dlltool`, `llvm-rc`). On macOS, install LLVM with `brew install llvm`, then:

```sh
./tools/build-windows-headunit
```

It downloads the pinned dependencies and MinGW-w64 headers from [windows/dependencies.json](windows/dependencies.json), verifies their hashes, builds the launcher and helper, and writes the portable folder and ZIP to `dist/`. Use `--cache-dir` and `--headers-cache-dir` to select download caches; `--dist-dir` selects the output. Cross-building does not execute the Windows binaries.

## Test

With the desktop dependencies installed, run the complete suite from the repository root:

```sh
python -m unittest discover -s tests -t . -v
python -m hu_lab.desktop --demo --smoke-test 8 --data-dir /tmp/carlife-smoke
```

The tests use local loopback sockets and mocked USB/Windows APIs; without Qt/PyAV, desktop tests may be skipped. The smoke run writes `smoke-report.json` and `smoke-window.png` in the chosen directory. On Windows, choose a writable Windows path. Run the packaged `Verify.cmd` to check libraries and codecs, or `VerifyUsbRuntime.cmd` to check the bundled USB DLL and its runtime APIs. Neither check establishes that a particular phone driver can carry CarLife traffic.


Settings and session data retain the earlier directory name for compatibility: `~/Library/Application Support/CarLife HeadUnit/` on macOS and `%LOCALAPPDATA%\CarLife HeadUnit\` on Windows. Override it with `--data-dir`.

See the [detailed Russian guide](docs/MAC_HEADUNIT_APP.md) for controls, build checks and prior hardware evidence. Project code uses the [Apache-2.0 license](LICENSE). Dependency licenses and artwork attribution are listed in [NOTICE](NOTICE) and [third-party notices](THIRD_PARTY_NOTICES.md).

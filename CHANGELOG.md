# Changelog

## [0.8.0](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.8.0) · 29 December 2026

- Android Auto can show a second video stream with the map on the instrument cluster. The HUD shows turn arrows and distance for Android Auto and CarLife. Both windows can stay open independently.
- Choose one of nine cluster resolutions or enter a custom width and height in **Приборка и HUD**. Each head unit profile saves its own size. The command line also accepts `--aa-cluster 1024x600`.
- Improved USB connection setup for WeLink A1, ICCOA Carlink and Car-Link (CarAuto). Android Auto now shows the head unit certificate fingerprint in **Диагностика**.
- On macOS, the experimental **CarPlay → iPhone · USB** mode displays one Apple simulator window inside HSD. It supports clicks, drags and cropping. Apple handles USB and audio. We tested the window integration with a local AppKit application. A physical iPhone session is still unverified.
- Added separate listener port settings for the CarPlay AirPlay bench and the `--listen-port` option for Android Auto, ICCOA and AirPlay. The Android accessory picker excludes Apple devices.

## [0.7.1](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.7.1) · 16 December 2026

- The USB list shows recognized phones and Android accessories by default. A single phone is preselected. Use **«Все USB»** to choose any device by name, USB ID and port. Unplugging a phone leaves other devices unselected.
- Android Auto now tells the phone when the head unit ends the session. Reconnecting over USB can reuse accessory mode even if packets from the previous session remain in the buffer.
- Switching protocols preserves the port for each connection mode. Closing the demo restores the previous profile. Scrolling past an inactive field no longer changes its value.
- Improved the layout on smaller displays, keyboard focus and the readability of controls in both themes. Audio conversion loads before playback starts to keep short sounds from expiring during setup.

## [0.7.0](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.7.0) · 15 December 2026

- Connect Android Auto and Car-Link (CarAuto) over USB or a local network. ICCOA Carlink supports USB and a preconfigured TCP connection. The CarPlay test receiver handles AirPlay after an iAP2 accessory starts the session.
- Save head unit presets for different displays. Preview the aspect ratio and set the resolution, frame rate and touch mode. Android Auto and ICCOA also accept DPI.
- Try the controls without a phone and see connection instructions for the selected protocol. CarLife version settings are now under **Параметры ГУ**.
- Convert music and navigation audio to the format supported by the selected output, including Windows devices that use 48 kHz stereo float. Test the speakers and check incoming and outgoing audio separately.

## 0.6.0 · 24 November 2026

- The app is now **HSD HeadUnit Emulator** on macOS and Windows. Existing settings and reports open from their original location.
- Choose CarLife, CarbitLink, WeLink or Huawei HiCar in the main window. CarbitLink supports Wi-Fi discovery and the USB accessory, WeLink A1 supports USB, and wired HiCar negotiates a paired session over an existing NCM network interface.
- All three receivers display H.264 and return touch input. WeLink plays PCM and HiCar plays AAC. CarbitLink leaves audio on the phone’s Bluetooth route.
- The Windows ZIP includes Zadig 2.9 with offline WinUSB support. The driver shortcut opens the setup for the selected USB transport and explains CDC-NCM for wired HiCar.
- Select a CarLife HU protocol version under **Приборка и HUD**. The authenticated profiles wait for both the phone's challenge response and its verdict on the HU before starting video. The JSON report exposes both decisions.
- Negotiate SDK-compatible RSA/AES content encryption when required. A provisioned HU can also send its own registration and certificate for OEM activation.
- Report multitouch capability, synchronize the phone's day/night mode and connect the optional seventh Wi-Fi channel when available.
- Preserve the phone's final authorization message when another Wi-Fi channel closes at the same time.

## [0.5.1](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.5.1) — 2026-11-13, updated 2026-11-14

- Connect to a compatible phone over Wi-Fi. Put both devices on the same network or use the phone hotspot, then discover the phone or enter its IP address.
- Move, zoom and rotate maps with independent contacts on a Mac trackpad or a touchscreen. Legacy dual supports two fingers. Compatible devices can use up to four with Action3.
- Show received JPEG or PNG album covers beside the track title and artist in the instrument cluster. Switching to a track without artwork clears the previous cover.
- Keep music and voice prompts playing while the window processes gestures or redraws the projection.
- Reconnect to a phone already in CarLife accessory mode when its USB address changes. The emulator verifies the previously selected phone by port and serial number before claiming it.
- Wait up to a minute for another emulator window to release the selected USB port. On macOS, show the application holding the CarLife interface when the system identifies it, and continue once the interface is free. If the phone is still in an Android Auto session, the connection message explains how to switch back to CarLife.

## [0.4.1](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.4.1) — 2026-11-06

- Fix USB connection to Wizcar A2, which could enter accessory mode but fail protocol negotiation. Send the 8-byte channel header and message body in separate USB transfers, matching Baidu HU framing, while preserving the write deadline and protection against replay after a failed write.
- Verify connection and 1280×720 video at approximately 30 fps on a physical Wizcar A2 connected to macOS. Windows uses the same transport fix; physical Windows USB operation was not validated.
- **Known limitation:** reconnecting Wizcar A2 after ending a session still requires unplugging and reconnecting the adapter, then refreshing the USB list. Reconnection without a physical unplug is not fixed in this release.

See the [release manifest](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/download/v0.4.1/RELEASE.json) for the validation record.

## [0.4.0](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.4.0) — 2026-11-03

- Keep the phone projection visible while **«Приборка и HUD»** shows the turn arrow, distance and current track alongside it. The same panel offers a local instrument demo and access to Windows driver setup.
- Use CarLife v2 · Honda for every desktop USB, TCP and demo connection. There is no protocol selector; older v1 preferences cannot switch a session back to v1.
- On Windows, guide users through setup of the separate CarLife **MI_00** only when it is needed. A working installation and the separate ADB function are left alone.

## [0.3.2-rc.3](https://github.com/SadykovIV/HSD-HeadUnit-Emulator/releases/tag/v0.3.2-rc.3) — 2026-11-02 (prerelease)

- Add an instrument cluster showing the next maneuver, distance, track and artist from CarLife subscriptions. A local driving demo exercises the same messages without a phone or car.
- Verify the actual Windows accessory interface and bulk endpoints before exchanging data. Offer a confirmed setup helper for an eligible `18d1:2d01` CarLife `MI_00`; leave working bindings and the separate ADB interface alone.
- Keep the selected USB port when the phone re-enumerates. Diagnostics and JSON export now identify the current connection attempt and its original error, even after a previous successful session.

## 0.3.1 — 2026-10-26

First GitHub release of the standalone **CarLife HeadUnit Emulator**, extracted from the desktop application in [Carlife_on_box](https://github.com/SadykovIV/Carlife_on_box).

- Rename the 0.3.0 application from **CarLife HeadUnit** to **CarLife HeadUnit Emulator**. Package names are `CarLife HeadUnit Emulator.app` on macOS and `CarLifeHeadUnitEmulator.exe` on Windows.
- Preserve the `CarLife HeadUnit` user-data directory so existing settings and session records remain available.
- Publish a focused desktop source tree, English and Russian READMEs, build instructions, automated tests and third-party notices.
- Retain the 0.3.0 interface and features: top connection/device selection, always-enabled USB AOA transport, dark/light/system themes, video/audio diagnostics, two-contact input and optional AOA 2.0 US/RU HID keyboard with one-way host clipboard paste.
- Keep Legacy dual as the default two-contact profile and Action3 as an explicit device compatibility option.
- Use the standard Baidu/CarLife accessory identity so Android can launch HeadSwap and other applications with CarLife USB accessory filters.
- Fix USB HID registration: use Android-compatible ID 1, reuse the AOA version captured during connection, and avoid a second GET_PROTOCOL request that can clear accessory identity. Start optional HID only after CarLife reaches STREAMING.
- Do not send release/unregister after a definite registration rejection; distinguish optional keyboard errors from cleanup failures. Preserve the original USB write failure when cancellation wakes the reader first.
- Keep rapid pause/resume working when old video frames remain in flight, while retaining bounded keyframe recovery and strict initial stream validation.
- Retain the QtNetwork Python binding required by QtMultimedia in the Windows package, including dependencies loaded dynamically through Shiboken.
- Mark intentional demo shutdown before closing the client connection so Windows loopback aborts during teardown do not report a successful demo as failed.

The 0.3.1 macOS arm64 package requires macOS 26+. Both 0.3.1 packages passed native GUI demos with clean shutdown; the Windows package was checked on a Windows 2025 GitHub runner. Those tests did not cover physical Windows USB or audio output. A source run with one HeadSwap device confirmed USB negotiation, video and HID registration/cleanup; physical HID text delivery was not verified. See the [validation history and limits](docs/MAC_HEADUNIT_APP.md#проверка-готовой-сборки).

## 0.3.0 — 2026-10-25

Prior local release named **CarLife HeadUnit**, before extraction into this repository.

- Add light and system themes alongside the dark theme, and the official Baidu CarLife artwork with source attribution.
- Add live two-contact gestures through trackpad, mouse, wheel and Qt touch events, with rotation/crop mapping and contact cleanup.
- Add optional AOA 2.0 HID keyboard input for US/RU layouts, text submission and one-way paste from the host clipboard.
- Extend automated tests for desktop input, themes, keyboard reports and session lifecycle. These tests use synthetic peers and mocked USB.

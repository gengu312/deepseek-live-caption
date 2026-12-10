import Foundation
import AppKit
import WebKit
import CoreAudio
import AudioToolbox
import AVFoundation

// MARK: - CoreAudio Process Tap + Optional Mic Capture (16kHz Mono PCM16)

@available(macOS 14.2, *)
final class AudioCaptureManager {
    var onPCM16Chunk: ((Data, Float) -> Void)?
    var onError: ((String) -> Void)?

    private let audioQueue = DispatchQueue(label: "com.local.deepseek-live-caption.audio")
    private var tapID: AudioObjectID = kAudioObjectUnknown
    private var aggDeviceID: AudioObjectID = kAudioObjectUnknown
    private var ioProcID: AudioDeviceIOProcID?
    private var micEngine: AVAudioEngine?

    private let bufferLock = NSLock()
    private var resampledSys: [Float] = []
    private var resampledMic: [Float] = []
    private var captureMic = false
    private var isRunning = false

    private var sysSampleRate: Double = 48000.0
    private var sysChannels: Int = 2
    private var sysIsNonInterleaved: Bool = false
    private var phase: Double = 0.0
    private var flushTimer: DispatchSourceTimer?

    func start(includeMic: Bool) throws {
        stop()
        captureMic = includeMic
        isRunning = true
        phase = 0.0
        bufferLock.lock()
        resampledSys.removeAll()
        resampledMic.removeAll()
        bufferLock.unlock()

        try startSystemTap()
        if includeMic {
            startMicrophone()
        }
        startFlushTimer()
    }

    func stop() {
        isRunning = false
        flushTimer?.cancel()
        flushTimer = nil

        if let engine = micEngine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            micEngine = nil
        }

        if aggDeviceID != kAudioObjectUnknown {
            if let proc = ioProcID {
                AudioDeviceStop(aggDeviceID, proc)
                AudioDeviceDestroyIOProcID(aggDeviceID, proc)
                ioProcID = nil
            }
            AudioHardwareDestroyAggregateDevice(aggDeviceID)
            aggDeviceID = kAudioObjectUnknown
        }

        if tapID != kAudioObjectUnknown {
            AudioHardwareDestroyProcessTap(tapID)
            tapID = kAudioObjectUnknown
        }
    }

    private func startSystemTap() throws {
        let tapDesc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        let tapUUID = UUID()
        tapDesc.uuid = tapUUID
        tapDesc.muteBehavior = .unmuted
        tapDesc.isPrivate = true

        var createdTap: AudioObjectID = kAudioObjectUnknown
        let tapStatus = AudioHardwareCreateProcessTap(tapDesc, &createdTap)
        guard tapStatus == noErr, createdTap != kAudioObjectUnknown else {
            throw NSError(
                domain: "AudioCapture",
                code: Int(tapStatus),
                userInfo: [NSLocalizedDescriptionKey: "无法创建系统音频捕获（请确认已允许「系统音频录制」权限，错误码 \(tapStatus)）"]
            )
        }
        self.tapID = createdTap

        var tapASBD = AudioStreamBasicDescription()
        var propSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        var fmtAddr = AudioObjectPropertyAddress(
            mSelector: kAudioTapPropertyFormat,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        if AudioObjectGetPropertyData(createdTap, &fmtAddr, 0, nil, &propSize, &tapASBD) == noErr {
            if tapASBD.mSampleRate > 0 { sysSampleRate = tapASBD.mSampleRate }
            if tapASBD.mChannelsPerFrame > 0 { sysChannels = Int(tapASBD.mChannelsPerFrame) }
            sysIsNonInterleaved = (tapASBD.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0
        }

        let aggDesc: [String: Any] = [
            kAudioAggregateDeviceNameKey: "DeepSeekLiveCaptionTap",
            kAudioAggregateDeviceUIDKey: "com.local.deepseek-live-caption.agg.\(UUID().uuidString)",
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [
                [
                    kAudioSubTapUIDKey: tapUUID.uuidString,
                    kAudioSubTapDriftCompensationKey: true,
                ]
            ],
        ]

        var createdAgg: AudioObjectID = kAudioObjectUnknown
        let aggStatus = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &createdAgg)
        guard aggStatus == noErr, createdAgg != kAudioObjectUnknown else {
            AudioHardwareDestroyProcessTap(createdTap)
            self.tapID = kAudioObjectUnknown
            throw NSError(
                domain: "AudioCapture",
                code: Int(aggStatus),
                userInfo: [NSLocalizedDescriptionKey: "无法创建系统音频聚合设备（错误码 \(aggStatus)）"]
            )
        }
        self.aggDeviceID = createdAgg

        var inputASBD = AudioStreamBasicDescription()
        var inSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        var inAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamFormat,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        if AudioObjectGetPropertyData(createdAgg, &inAddr, 0, nil, &inSize, &inputASBD) == noErr {
            if inputASBD.mSampleRate > 0 { sysSampleRate = inputASBD.mSampleRate }
            if inputASBD.mChannelsPerFrame > 0 { sysChannels = Int(inputASBD.mChannelsPerFrame) }
            sysIsNonInterleaved = (inputASBD.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0
        }

        var procID: AudioDeviceIOProcID?
        let ioStatus = AudioDeviceCreateIOProcIDWithBlock(&procID, createdAgg, audioQueue) { [weak self] _, inInputData, _, _, _ in
            guard let self = self, self.isRunning else { return }
            self.handleSystemAudioBuffer(inInputData)
        }
        guard ioStatus == noErr, let validProc = procID else {
            stop()
            throw NSError(
                domain: "AudioCapture",
                code: Int(ioStatus),
                userInfo: [NSLocalizedDescriptionKey: "无法挂载音频回调（错误码 \(ioStatus)）"]
            )
        }
        self.ioProcID = validProc

        let startStatus = AudioDeviceStart(createdAgg, validProc)
        guard startStatus == noErr else {
            stop()
            throw NSError(
                domain: "AudioCapture",
                code: Int(startStatus),
                userInfo: [NSLocalizedDescriptionKey: "启动系统音频监听失败（请检查系统设置 → 隐私与安全性 → 录屏与系统录音，错误码 \(startStatus)）"]
            )
        }
    }

    private func handleSystemAudioBuffer(_ bufferListPtr: UnsafePointer<AudioBufferList>) {
        let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: bufferListPtr))
        guard !abl.isEmpty else { return }

        var mono: [Float] = []
        if abl.count > 1 || sysIsNonInterleaved {
            guard abl[0].mData != nil else { return }
            let frameCount = Int(abl[0].mDataByteSize) / MemoryLayout<Float>.size
            guard frameCount > 0 else { return }
            mono = [Float](repeating: 0, count: frameCount)
            let numBufs = abl.count
            for b in 0..<numBufs {
                guard let ptr = abl[b].mData?.assumingMemoryBound(to: Float.self) else { continue }
                let n = min(frameCount, Int(abl[b].mDataByteSize) / MemoryLayout<Float>.size)
                for i in 0..<n {
                    mono[i] += ptr[i]
                }
            }
            let inv = 1.0 / Float(max(1, numBufs))
            for i in 0..<frameCount { mono[i] *= inv }
        } else {
            let buf = abl[0]
            guard let raw = buf.mData else { return }
            let ch = max(1, Int(buf.mNumberChannels))
            let totalFloats = Int(buf.mDataByteSize) / MemoryLayout<Float>.size
            let frameCount = totalFloats / ch
            guard frameCount > 0 else { return }
            let ptr = raw.assumingMemoryBound(to: Float.self)
            mono = [Float](repeating: 0, count: frameCount)
            let inv = 1.0 / Float(ch)
            for i in 0..<frameCount {
                var sum: Float = 0
                let base = i * ch
                for c in 0..<ch { sum += ptr[base + c] }
                mono[i] = sum * inv
            }
        }

        let step = sysSampleRate / 16000.0
        var out: [Float] = []
        out.reserveCapacity(Int(Double(mono.count) / step) + 2)
        var pos = phase
        let countD = Double(mono.count)
        while pos < countD {
            let idx = Int(pos)
            let frac = Float(pos - Double(idx))
            let s0 = mono[idx]
            let s1 = (idx + 1 < mono.count) ? mono[idx + 1] : s0
            out.append(s0 + (s1 - s0) * frac)
            pos += step
        }
        phase = pos - countD

        bufferLock.lock()
        resampledSys.append(contentsOf: out)
        bufferLock.unlock()
    }

    private func startMicrophone() {
        let engine = AVAudioEngine()
        let input = engine.inputNode
        let hwFormat = input.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0,
              let targetFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16000, channels: 1, interleaved: false),
              let converter = AVAudioConverter(from: hwFormat, to: targetFormat) else {
            onError?("麦克风格式初始化失败，已降级为仅系统声音")
            return
        }

        input.installTap(onBus: 0, bufferSize: 2048, format: hwFormat) { [weak self] buf, _ in
            guard let self = self, self.isRunning else { return }
            let outFrames = AVAudioFrameCount(Double(buf.frameLength) * (16000.0 / hwFormat.sampleRate) + 32)
            guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outFrames) else { return }
            var err: NSError?
            var provided = false
            converter.convert(to: outBuf, error: &err) { _, outStatus in
                if provided {
                    outStatus.pointee = .noDataNow
                    return nil
                }
                provided = true
                outStatus.pointee = .haveData
                return buf
            }
            if err == nil, let ch = outBuf.floatChannelData?[0], outBuf.frameLength > 0 {
                let arr = Array(UnsafeBufferPointer(start: ch, count: Int(outBuf.frameLength)))
                self.bufferLock.lock()
                self.resampledMic.append(contentsOf: arr)
                self.bufferLock.unlock()
            }
        }
        do {
            try engine.start()
            self.micEngine = engine
        } catch {
            onError?("麦克风启动失败（\(error.localizedDescription)），已保持系统声音监听")
        }
    }

    private func startFlushTimer() {
        let timer = DispatchSource.makeTimerSource(queue: audioQueue)
        timer.schedule(deadline: .now() + .milliseconds(100), repeating: .milliseconds(100))
        timer.setEventHandler { [weak self] in
            self?.drain100ms()
        }
        flushTimer = timer
        timer.resume()
    }

    private func drain100ms() {
        let chunkLen = 1600
        bufferLock.lock()
        guard resampledSys.count >= chunkLen || (captureMic && resampledMic.count >= chunkLen) else {
            bufferLock.unlock()
            return
        }
        let sysPart: [Float]
        if resampledSys.count >= chunkLen {
            sysPart = Array(resampledSys.prefix(chunkLen))
            resampledSys.removeFirst(chunkLen)
        } else {
            sysPart = [Float](repeating: 0, count: chunkLen)
        }
        var micPart: [Float]? = nil
        if captureMic && resampledMic.count >= chunkLen {
            micPart = Array(resampledMic.prefix(chunkLen))
            resampledMic.removeFirst(chunkLen)
        }
        bufferLock.unlock()

        var pcm16 = [Int16](repeating: 0, count: chunkLen)
        var sumSq: Double = 0
        for i in 0..<chunkLen {
            var v = sysPart[i]
            if let m = micPart {
                v = max(-1.0, min(1.0, v + m[i] * 0.9))
            } else {
                v = max(-1.0, min(1.0, v))
            }
            sumSq += Double(v * v)
            pcm16[i] = Int16(v * 32767.0)
        }
        let rms = Float(sqrt(sumSq / Double(chunkLen)))
        let data = pcm16.withUnsafeBytes { Data($0) }
        onPCM16Chunk?(data, rms)
    }
}

// MARK: - Main Application Controller

@available(macOS 14.2, *)
final class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var workerProcess: Process?
    private var workerStdin: FileHandle?
    private let workerWriteQueue = DispatchQueue(label: "com.local.deepseek-live-caption.stdin")
    private let capture = AudioCaptureManager()
    private var currentTranscriptFile: String = ""
    private var stdoutBuffer = Data()
    private var lastReadyEvent: [String: Any]?

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()
        setupWindow()
        setupAudioCallbacks()
        startWorker()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationWillTerminate(_ notification: Notification) {
        capture.stop()
        sendWorkerJSON(["cmd": "quit"])
        workerProcess?.terminate()
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()
        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "退出 DeepSeek 实时字幕", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appMenuItem.submenu = appMenu

        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        NSApp.mainMenu = mainMenu
    }

    private func resolveResourceURL(_ filename: String) -> URL {
        if let resPath = Bundle.main.resourcePath {
            let bundled = URL(fileURLWithPath: resPath).appendingPathComponent(filename)
            if FileManager.default.fileExists(atPath: bundled.path) {
                return bundled
            }
        }
        return URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent(".local/share/deepseek-live-caption/\(filename)")
    }

    private func resolvePythonBinary() -> String {
        let fm = FileManager.default
        let env = ProcessInfo.processInfo.environment
        let home = NSHomeDirectory()
        let candidates = [
            env["DEEPSEEK_CAPTION_PYTHON"],
            "\(home)/.local/share/uv/tools/mlx-audio/bin/python",
            "\(home)/.venv/bin/python",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ].compactMap { $0 }
        for path in candidates where fm.isExecutableFile(atPath: path) {
            return path
        }
        return "/usr/bin/python3"
    }

    private func setupWindow() {
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let width: CGFloat = min(1040, screenFrame.width - 80)
        let height: CGFloat = 340
        let x = screenFrame.midX - width / 2
        let y = screenFrame.minY + 42

        let rect = NSRect(x: x, y: y, width: width, height: height)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "DeepSeek 实时同传字幕"
        window.titlebarAppearsTransparent = true
        applyWindowTheme("system")
        window.isOpaque = false
        window.level = .floating
        window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        window.sharingType = .none
        window.minSize = NSSize(width: 680, height: 220)

        let cfg = WKWebViewConfiguration()
        cfg.userContentController.add(self, name: "bridge")
        webView = WKWebView(frame: window.contentView!.bounds, configuration: cfg)
        webView.autoresizingMask = [.width, .height]
        webView.setValue(false, forKey: "drawsBackground")

        let uiURL = resolveResourceURL("ui.html")
        webView.loadFileURL(uiURL, allowingReadAccessTo: uiURL.deletingLastPathComponent())

        window.contentView?.addSubview(webView)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func applyWindowTheme(_ theme: String) {
        DispatchQueue.main.async { [weak self] in
            guard let win = self?.window else { return }
            switch theme {
            case "light":
                win.appearance = NSAppearance(named: .aqua)
                win.backgroundColor = NSColor(calibratedRed: 0.96, green: 0.97, blue: 0.99, alpha: 0.95)
            case "dark":
                win.appearance = NSAppearance(named: .darkAqua)
                win.backgroundColor = NSColor(calibratedRed: 0.06, green: 0.07, blue: 0.10, alpha: 0.94)
            default:
                win.appearance = nil
                let isDark = NSApp.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
                win.backgroundColor = isDark
                    ? NSColor(calibratedRed: 0.06, green: 0.07, blue: 0.10, alpha: 0.94)
                    : NSColor(calibratedRed: 0.96, green: 0.97, blue: 0.99, alpha: 0.95)
            }
        }
    }

    private func setupAudioCallbacks() {
        capture.onPCM16Chunk = { [weak self] data, rms in
            guard let self = self else { return }
            self.sendWorkerJSON([
                "cmd": "audio",
                "pcm16_b64": data.base64EncodedString(),
            ])
            self.pushToWeb(["type": "meter", "level": Double(rms)])
        }
        capture.onError = { [weak self] msg in
            self?.pushToWeb(["type": "error", "text": msg])
        }
    }

    private func startWorker() {
        let home = NSHomeDirectory()
        let pyPath = resolvePythonBinary()
        let scriptPath = resolveResourceURL("worker.py").path

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pyPath)
        proc.arguments = ["-u", scriptPath]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:\(home)/.local/bin"
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env

        let inPipe = Pipe()
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardInput = inPipe
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        self.workerStdin = inPipe.fileHandleForWriting
        self.workerProcess = proc

        outPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            if chunk.isEmpty { return }
            self?.handleWorkerStdout(chunk)
        }
        errPipe.fileHandleForReading.readabilityHandler = { handle in
            _ = handle.availableData
        }
        proc.terminationHandler = { [weak self] _ in
            self?.pushToWeb(["type": "error", "text": "后台语音识别进程已退出，请检查 mlx-audio 环境后重启应用"])
        }

        do {
            try proc.run()
        } catch {
            pushToWeb(["type": "error", "text": "无法启动本地语音模型进程：\(error.localizedDescription)"])
        }
    }

    private func handleWorkerStdout(_ data: Data) {
        stdoutBuffer.append(data)
        while let newlineRange = stdoutBuffer.range(of: Data([0x0A])) {
            let lineData = stdoutBuffer.subdata(in: 0..<newlineRange.lowerBound)
            stdoutBuffer.removeSubrange(0...newlineRange.lowerBound)
            guard !lineData.isEmpty,
                  let obj = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] else {
                continue
            }
            if let tf = obj["transcript_file"] as? String, !tf.isEmpty {
                currentTranscriptFile = tf
            }
            if (obj["type"] as? String) == "ready" {
                lastReadyEvent = obj
                if let cfg = obj["config_public"] as? [String: Any],
                   let theme = cfg["theme"] as? String {
                    applyWindowTheme(theme)
                }
            }
            pushToWeb(obj)
        }
    }

    private func sendWorkerJSON(_ dict: [String: Any]) {
        guard let handle = workerStdin,
              let data = try? JSONSerialization.data(withJSONObject: dict) else { return }
        workerWriteQueue.async {
            var line = data
            line.append(0x0A)
            do {
                try handle.write(contentsOf: line)
            } catch {
                // Pipe closed
            }
        }
    }

    private func pushToWeb(_ obj: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: obj),
              let json = String(data: data, encoding: .utf8) else { return }
        DispatchQueue.main.async { [weak self] in
            self?.webView?.evaluateJavaScript("window.onNativeEvent && window.onNativeEvent(\(json));", completionHandler: nil)
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any],
              let action = body["action"] as? String else { return }

        switch action {
        case "ui_ready":
            if let readyEv = lastReadyEvent {
                pushToWeb(readyEv)
            }
        case "start":
            let src = (body["source"] as? String) ?? "system"
            startListening(includeMic: src == "both")
        case "stop":
            capture.stop()
            sendWorkerJSON(["cmd": "flush"])
            pushToWeb(["type": "listening", "active": false])
        case "restart":
            let src = (body["source"] as? String) ?? "system"
            capture.stop()
            startListening(includeMic: src == "both")
        case "set_hide_share":
            let hide = (body["value"] as? Bool) ?? true
            window.sharingType = hide ? .none : .readOnly
        case "set_theme":
            let theme = (body["value"] as? String) ?? "system"
            applyWindowTheme(theme)
            sendWorkerJSON(["cmd": "set_config", "config": ["theme": theme]])
        case "test_sample":
            sendWorkerJSON(["cmd": "test_sample"])
        case "save_config":
            if let cfg = body["config"] as? [String: Any] {
                sendWorkerJSON(["cmd": "set_config", "config": cfg])
            }
        case "open_transcripts":
            if !currentTranscriptFile.isEmpty && FileManager.default.fileExists(atPath: currentTranscriptFile) {
                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: currentTranscriptFile)])
            } else {
                let dir = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Documents/MeetingTranscripts")
                NSWorkspace.shared.open(dir)
            }
        default:
            break
        }
    }

    private func startListening(includeMic: Bool) {
        do {
            try capture.start(includeMic: includeMic)
            pushToWeb(["type": "listening", "active": true])
        } catch {
            pushToWeb(["type": "listening", "active": false])
            pushToWeb(["type": "error", "text": error.localizedDescription])
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
if #available(macOS 14.2, *) {
    let delegate = AppDelegate()
    app.delegate = delegate
    app.run()
} else {
    fputs("Requires macOS 14.2 or later\n", stderr)
    exit(1)
}

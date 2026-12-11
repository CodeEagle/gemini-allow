#!/usr/bin/env swift
//
// make_live_photo.swift — Convert a seamless .mp4/.mov loop into an iPhone Lock Screen Live Photo pair.
//
// Generates:
//   <output_dir>/<name>.heic  (High-res poster frame with MakerApple["17"] = assetIdentifier)
//   <output_dir>/<name>.mov   (QuickTime container with com.apple.quicktime.content.identifier = assetIdentifier
//                              + timed metadata track com.apple.quicktime.still-image-time)
//
// Usage (macOS 13+):
//   swift scripts/make_live_photo.swift \
//     --input loops/shrine_rain_loop.mp4 \
//     --output-dir live_photos \
//     --name ShrineRain \
//     --still-time 0.0
//

import AVFoundation
import CoreGraphics
import CoreMedia
import Foundation
import ImageIO
import UniformTypeIdentifiers

struct CLIOptions {
    var inputURL: URL
    var outputDir: URL
    var baseName: String
    var posterURL: URL?
    var stillTimeSec: Double?
    var useMidpoint: Bool
    var muteAudio: Bool
    var customUUID: String?
}

enum LivePhotoError: LocalizedError {
    case invalidArguments(String)
    case missingVideoTrack(URL)
    case posterExtractionFailed(String)
    case heicWriteFailed(URL)
    case metadataFormatCreationFailed
    case assetReaderWriterFailed(String)

    var errorDescription: String? {
        switch self {
        case .invalidArguments(let msg): return "Argument error: \(msg)"
        case .missingVideoTrack(let url): return "No video track found in \(url.path)"
        case .posterExtractionFailed(let msg): return "Failed to extract poster CGImage: \(msg)"
        case .heicWriteFailed(let url): return "Failed to finalize HEIC image at \(url.path)"
        case .metadataFormatCreationFailed: return "Could not create still-image-time CMMetadataFormatDescription"
        case .assetReaderWriterFailed(let msg): return "QuickTime .mov packaging failed: \(msg)"
        }
    }
}

func parseCLI(_ args: [String]) throws -> CLIOptions {
    var inputPath: String?
    var outputDirPath = "./live_photo_out"
    var baseName: String?
    var posterPath: String?
    var stillTimeSec: Double?
    var useMidpoint = false
    var muteAudio = false
    var customUUID: String?

    var i = 1
    while i < args.count {
        let arg = args[i]
        switch arg {
        case "-i", "--input":
            i += 1
            guard i < args.count else { throw LivePhotoError.invalidArguments("Missing value for \(arg)") }
            inputPath = args[i]
        case "-o", "--output-dir":
            i += 1
            guard i < args.count else { throw LivePhotoError.invalidArguments("Missing value for \(arg)") }
            outputDirPath = args[i]
        case "-n", "--name":
            i += 1
            guard i < args.count else { throw LivePhotoError.invalidArguments("Missing value for \(arg)") }
            baseName = args[i]
        case "--poster":
            i += 1
            guard i < args.count else { throw LivePhotoError.invalidArguments("Missing value for \(arg)") }
            posterPath = args[i]
        case "--still-time":
            i += 1
            guard i < args.count, let val = Double(args[i]), val >= 0 else {
                throw LivePhotoError.invalidArguments("Invalid non-negative seconds for --still-time")
            }
            stillTimeSec = val
        case "--still-midpoint":
            useMidpoint = true
        case "--uuid":
            i += 1
            guard i < args.count else { throw LivePhotoError.invalidArguments("Missing value for \(arg)") }
            customUUID = args[i]
        case "--mute":
            muteAudio = true
        case "-h", "--help":
            print("""
            Usage: make-live-photo --input <loop.mp4> [options]
              -i, --input <path>        Input seamless .mp4 or .mov clip (required)
              -o, --output-dir <dir>    Directory for paired .heic + .mov (default: ./live_photo_out)
              -n, --name <basename>     Base filename without extension (default: input stem)
              --poster <image_path>     Optional external PNG/JPEG/HEIC poster frame
              --still-time <seconds>    Poster timestamp inside video in seconds (default: 0.0)
              --still-midpoint          Place still-image-time at 50% duration for PosterBoard Lock Screen motion
              --mute                    Strip audio tracks when writing paired .mov
              --uuid <UUID>             Explicit UUID override for deterministic testing
            """)
            exit(0)
        default:
            throw LivePhotoError.invalidArguments("Unknown flag: \(arg)")
        }
        i += 1
    }

    guard let resolvedInput = inputPath else {
        throw LivePhotoError.invalidArguments("--input <loop.mp4> is required.")
    }
    let inURL = URL(fileURLWithPath: resolvedInput)
    let outDir = URL(fileURLWithPath: outputDirPath)
    let resolvedName = baseName ?? inURL.deletingPathExtension().lastPathComponent
    let posterURL = posterPath.map { URL(fileURLWithPath: $0) }

    return CLIOptions(
        inputURL: inURL,
        outputDir: outDir,
        baseName: resolvedName,
        posterURL: posterURL,
        stillTimeSec: stillTimeSec,
        useMidpoint: useMidpoint,
        muteAudio: muteAudio,
        customUUID: customUUID
    )
}

func extractPosterWithFFmpeg(inputURL: URL, stillSec: Double) -> CGImage? {
    let candidates = ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"]
    var ffmpegPath: String? = candidates.first { FileManager.default.isExecutableFile(atPath: $0) }
    if ffmpegPath == nil {
        let envPath = ProcessInfo.processInfo.environment["PATH"] ?? ""
        for dir in envPath.split(separator: ":") {
            let p = "\(dir)/ffmpeg"
            if FileManager.default.isExecutableFile(atPath: p) {
                ffmpegPath = p
                break
            }
        }
    }
    guard let bin = ffmpegPath else { return nil }

    let tmpPNG = FileManager.default.temporaryDirectory
        .appendingPathComponent("livephoto_poster_\(UUID().uuidString).png")
    defer { try? FileManager.default.removeItem(at: tmpPNG) }

    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: bin)
    proc.arguments = [
        "-hide_banner", "-loglevel", "error", "-y",
        "-ss", String(format: "%.4f", max(0.0, stillSec)),
        "-i", inputURL.path,
        "-frames:v", "1",
        tmpPNG.path
    ]
    do {
        try proc.run()
        proc.waitUntilExit()
        guard proc.terminationStatus == 0,
              let src = CGImageSourceCreateWithURL(tmpPNG as CFURL, nil),
              let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
            return nil
        }
        return img
    } catch {
        return nil
    }
}

func loadPosterImage(asset: AVURLAsset, posterURL: URL?, stillTime: CMTime) throws -> CGImage {
    if let url = posterURL {
        guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
              let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
            throw LivePhotoError.posterExtractionFailed("Could not decode custom poster at \(url.path)")
        }
        return img
    }

    let generator = AVAssetImageGenerator(asset: asset)
    generator.appliesPreferredTrackTransform = true
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero

    var actualTime = CMTime.zero
    do {
        return try generator.copyCGImage(at: stillTime, actualTime: &actualTime)
    } catch {
        // Fallback to FFmpeg single-frame decode when running inside a Seatbelt sandbox without VTDecoderXPCService
        let sec = max(0.0, CMTimeGetSeconds(stillTime))
        if let fallbackImg = extractPosterWithFFmpeg(inputURL: asset.url, stillSec: sec) {
            return fallbackImg
        }
        throw LivePhotoError.posterExtractionFailed(error.localizedDescription)
    }
}

func writePairedHEIC(cgImage: CGImage, destinationURL: URL, assetIdentifier: String) throws {
    if FileManager.default.fileExists(atPath: destinationURL.path) {
        try FileManager.default.removeItem(at: destinationURL)
    }

    guard let dest = CGImageDestinationCreateWithURL(
        destinationURL as CFURL,
        UTType.heic.identifier as CFString,
        1,
        nil
    ) else {
        throw LivePhotoError.heicWriteFailed(destinationURL)
    }

    // Key "17" inside kCGImagePropertyMakerAppleDictionary embeds the Live Photo ContentIdentifier.
    let makerApple: [CFString: Any] = [
        "17" as CFString: assetIdentifier
    ]
    let properties: [CFString: Any] = [
        kCGImagePropertyMakerAppleDictionary: makerApple,
        kCGImageDestinationLossyCompressionQuality: 0.94
    ]

    CGImageDestinationAddImage(dest, cgImage, properties as CFDictionary)
    guard CGImageDestinationFinalize(dest) else {
        throw LivePhotoError.heicWriteFailed(destinationURL)
    }
}

func makeContentIdentifierMetadataItem(_ assetIdentifier: String) -> AVMutableMetadataItem {
    let item = AVMutableMetadataItem()
    item.keySpace = .quickTimeMetadata
    item.key = "com.apple.quicktime.content.identifier" as (NSCopying & NSObjectProtocol)
    item.dataType = kCMMetadataBaseDataType_UTF8 as String
    item.value = assetIdentifier as (NSCopying & NSObjectProtocol)
    return item
}

func makeStillImageTimeFormatDescription() throws -> CMFormatDescription {
    let spec: [String: Any] = [
        kCMMetadataFormatDescriptionMetadataSpecificationKey_Identifier as String:
            "mdta/com.apple.quicktime.still-image-time",
        kCMMetadataFormatDescriptionMetadataSpecificationKey_DataType as String:
            kCMMetadataBaseDataType_SInt8 as String
    ]
    var formatDesc: CMFormatDescription?
    let status = CMMetadataFormatDescriptionCreateWithMetadataSpecifications(
        allocator: kCFAllocatorDefault,
        metadataType: kCMMetadataFormatType_Boxed,
        metadataSpecifications: [spec] as CFArray,
        formatDescriptionOut: &formatDesc
    )
    guard status == noErr, let unwrapped = formatDesc else {
        throw LivePhotoError.metadataFormatCreationFailed
    }
    return unwrapped
}

func makeStillImageTimedMetadataGroup(timeRange: CMTimeRange) -> AVTimedMetadataGroup {
    let item = AVMutableMetadataItem()
    item.keySpace = .quickTimeMetadata
    item.key = "com.apple.quicktime.still-image-time" as (NSCopying & NSObjectProtocol)
    item.dataType = kCMMetadataBaseDataType_SInt8 as String
    item.value = NSNumber(value: Int8(0))
    return AVTimedMetadataGroup(items: [item], timeRange: timeRange)
}

func copySamples(
    from readerOutput: AVAssetReaderOutput,
    to writerInput: AVAssetWriterInput,
    queueLabel: String,
    group: DispatchGroup,
    errorBox: @escaping (Error) -> Void
) {
    group.enter()
    let queue = DispatchQueue(label: queueLabel)
    writerInput.requestMediaDataWhenReady(on: queue) {
        while writerInput.isReadyForMoreMediaData {
            if let sampleBuffer = readerOutput.copyNextSampleBuffer() {
                if !writerInput.append(sampleBuffer) {
                    writerInput.markAsFinished()
                    errorBox(LivePhotoError.assetReaderWriterFailed("Failed appending sample buffer on \(queueLabel)"))
                    group.leave()
                    return
                }
            } else {
                writerInput.markAsFinished()
                group.leave()
                return
            }
        }
    }
}

func writePairedMOV(
    asset: AVAsset,
    destinationURL: URL,
    assetIdentifier: String,
    stillTime: CMTime,
    muteAudio: Bool
) throws -> Double {
    if FileManager.default.fileExists(atPath: destinationURL.path) {
        try FileManager.default.removeItem(at: destinationURL)
    }

    guard let videoTrack = asset.tracks(withMediaType: .video).first else {
        throw LivePhotoError.missingVideoTrack(destinationURL)
    }

    let reader = try AVAssetReader(asset: asset)
    let writer = try AVAssetWriter(outputURL: destinationURL, fileType: .mov)

    // 1. Container-level QuickTime content identifier matching HEIC MakerApple["17"].
    writer.metadata = [makeContentIdentifierMetadataItem(assetIdentifier)]

    // 2. Passthrough video samples (zero quality loss for H.264 / HEVC seamless loops).
    let videoFormatHint = (videoTrack.formatDescriptions.first) as! CMFormatDescription?
    let videoReaderOutput = AVAssetReaderTrackOutput(track: videoTrack, outputSettings: nil)
    videoReaderOutput.alwaysCopiesSampleData = false
    guard reader.canAdd(videoReaderOutput) else {
        throw LivePhotoError.assetReaderWriterFailed("Cannot attach video reader output.")
    }
    reader.add(videoReaderOutput)

    let videoWriterInput = AVAssetWriterInput(
        mediaType: .video,
        outputSettings: nil,
        sourceFormatHint: videoFormatHint
    )
    videoWriterInput.expectsMediaDataInRealTime = false
    videoWriterInput.transform = videoTrack.preferredTransform
    guard writer.canAdd(videoWriterInput) else {
        throw LivePhotoError.assetReaderWriterFailed("Cannot attach passthrough video writer input.")
    }
    writer.add(videoWriterInput)

    // 3. Optional audio track passthrough.
    var audioPair: (AVAssetReaderTrackOutput, AVAssetWriterInput)?
    if !muteAudio, let audioTrack = asset.tracks(withMediaType: .audio).first {
        let audioFormatHint = (audioTrack.formatDescriptions.first) as! CMFormatDescription?
        let aOut = AVAssetReaderTrackOutput(track: audioTrack, outputSettings: nil)
        aOut.alwaysCopiesSampleData = false
        let aIn = AVAssetWriterInput(mediaType: .audio, outputSettings: nil, sourceFormatHint: audioFormatHint)
        aIn.expectsMediaDataInRealTime = false
        if reader.canAdd(aOut) && writer.canAdd(aIn) {
            reader.add(aOut)
            writer.add(aIn)
            audioPair = (aOut, aIn)
        }
    }

    // 4. Timed metadata track for com.apple.quicktime.still-image-time.
    let metaFormatDesc = try makeStillImageTimeFormatDescription()
    let metaWriterInput = AVAssetWriterInput(
        mediaType: .metadata,
        outputSettings: nil,
        sourceFormatHint: metaFormatDesc
    )
    metaWriterInput.expectsMediaDataInRealTime = false
    let metaAdaptor = AVAssetWriterInputMetadataAdaptor(assetWriterInput: metaWriterInput)
    guard writer.canAdd(metaWriterInput) else {
        throw LivePhotoError.assetReaderWriterFailed("Cannot attach still-image-time metadata track.")
    }
    writer.add(metaWriterInput)

    if videoWriterInput.canAddTrackAssociation(withTrackOf: metaWriterInput, type: AVAssetTrack.AssociationType.metadataReferent.rawValue) {
        videoWriterInput.addTrackAssociation(withTrackOf: metaWriterInput, type: AVAssetTrack.AssociationType.metadataReferent.rawValue)
    }

    guard writer.startWriting() else {
        throw LivePhotoError.assetReaderWriterFailed(writer.error?.localizedDescription ?? "writer.startWriting() failed")
    }
    guard reader.startReading() else {
        throw LivePhotoError.assetReaderWriterFailed(reader.error?.localizedDescription ?? "reader.startReading() failed")
    }

    writer.startSession(atSourceTime: .zero)

    let nominalFPS = Double(videoTrack.nominalFrameRate > 0 ? videoTrack.nominalFrameRate : 24.0)
    let frameDur = CMTime(seconds: 1.0 / nominalFPS, preferredTimescale: 600)
    let clampedStart = CMTimeMinimum(
        CMTimeMaximum(stillTime, .zero),
        CMTimeMaximum(.zero, CMTimeSubtract(asset.duration, frameDur))
    )
    let stillRange = CMTimeRange(start: clampedStart, duration: frameDur)
    let timedGroup = makeStillImageTimedMetadataGroup(timeRange: stillRange)

    if !metaAdaptor.append(timedGroup) {
        throw LivePhotoError.assetReaderWriterFailed("Failed appending com.apple.quicktime.still-image-time sample.")
    }
    metaWriterInput.markAsFinished()

    let dispatchGroup = DispatchGroup()
    let lock = NSLock()
    var streamError: Error?
    let recordError: (Error) -> Void = { err in
        lock.lock()
        if streamError == nil { streamError = err }
        lock.unlock()
    }

    copySamples(
        from: videoReaderOutput,
        to: videoWriterInput,
        queueLabel: "ambient.livephoto.video",
        group: dispatchGroup,
        errorBox: recordError
    )

    if let (aOut, aIn) = audioPair {
        copySamples(
            from: aOut,
            to: aIn,
            queueLabel: "ambient.livephoto.audio",
            group: dispatchGroup,
            errorBox: recordError
        )
    }

    dispatchGroup.wait()

    if let err = streamError {
        writer.cancelWriting()
        reader.cancelReading()
        throw err
    }

    if reader.status == .failed {
        writer.cancelWriting()
        throw LivePhotoError.assetReaderWriterFailed(reader.error?.localizedDescription ?? "AVAssetReader failed")
    }

    let finishSem = DispatchSemaphore(value: 0)
    writer.finishWriting {
        finishSem.signal()
    }
    finishSem.wait()

    guard writer.status == .completed else {
        throw LivePhotoError.assetReaderWriterFailed(writer.error?.localizedDescription ?? "AVAssetWriter failed")
    }

    return CMTimeGetSeconds(asset.duration)
}

func run() throws {
    let opts = try parseCLI(CommandLine.arguments)
    try FileManager.default.createDirectory(at: opts.outputDir, withIntermediateDirectories: true)

    let asset = AVURLAsset(url: opts.inputURL, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
    let durationSec = CMTimeGetSeconds(asset.duration)
    guard durationSec > 0 else {
        throw LivePhotoError.missingVideoTrack(opts.inputURL)
    }

    let requestedStillSec = opts.stillTimeSec ?? (opts.useMidpoint ? (durationSec * 0.5) : 0.0)
    let clampedStillSec = min(max(0.0, requestedStillSec), max(0.0, durationSec - 0.04))
    let stillCMTime = CMTime(seconds: clampedStillSec, preferredTimescale: 600)
    let assetIdentifier = (opts.customUUID ?? UUID().uuidString).uppercased()

    let heicURL = opts.outputDir.appendingPathComponent("\(opts.baseName).heic")
    let movURL = opts.outputDir.appendingPathComponent("\(opts.baseName).mov")

    let posterCGImage = try loadPosterImage(asset: asset, posterURL: opts.posterURL, stillTime: stillCMTime)
    try writePairedHEIC(cgImage: posterCGImage, destinationURL: heicURL, assetIdentifier: assetIdentifier)
    let finalDuration = try writePairedMOV(
        asset: asset,
        destinationURL: movURL,
        assetIdentifier: assetIdentifier,
        stillTime: stillCMTime,
        muteAudio: opts.muteAudio
    )

    let summary: [String: Any] = [
        "ok": true,
        "asset_identifier": assetIdentifier,
        "heic_path": heicURL.path,
        "mov_path": movURL.path,
        "poster_width": posterCGImage.width,
        "poster_height": posterCGImage.height,
        "still_time_sec": round(clampedStillSec * 1000.0) / 1000.0,
        "duration_sec": round(finalDuration * 1000.0) / 1000.0,
        "delivery_hint": "Select BOTH <name>.heic and <name>.mov together and AirDrop to iPhone (or import both into macOS Photos.app) so iOS pairs them as a Lock Screen Live Photo."
    ]

    let jsonData = try JSONSerialization.data(withJSONObject: summary, options: [.prettyPrinted, .sortedKeys])
    if let jsonStr = String(data: jsonData, encoding: .utf8) {
        print(jsonStr)
    }
}

do {
    try run()
} catch {
    fputs("ERROR: \(error.localizedDescription)\n", stderr)
    exit(1)
}

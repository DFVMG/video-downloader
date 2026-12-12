// clip_vision - on-device recognition for the Sort tab of #1 Video App.
//
// Uses Apple's built-in Vision and SoundAnalysis frameworks, so everything stays
// on the Mac (nothing is uploaded and no model has to be downloaded).
//
//   clip_vision image a.jpg b.jpg ...   -> JSON list, one entry per picture:
//        {"labels": {"dog": 0.91, ...}, "text": ["..."], "faces": 2, "people": 3,
//         "animals": {"Dog": 0.88}}
//   clip_vision sound clip.wav          -> {"sounds": {"music": 0.62, "speech": 0.2}}
//                                          (share of the clip where each sound was heard)
//   clip_vision version                 -> {"ok": true, "sound": true}

import Foundation
import Vision
import ImageIO
import SoundAnalysis

func emit(_ obj: Any) {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{}")
    }
}

func analyzeImage(_ path: String) -> [String: Any] {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return ["error": "unreadable"]
    }
    let classify = VNClassifyImageRequest()
    let text = VNRecognizeTextRequest()
    text.recognitionLevel = .accurate
    text.usesLanguageCorrection = true
    let faces = VNDetectFaceRectanglesRequest()
    let humans = VNDetectHumanRectanglesRequest()
    let animals = VNRecognizeAnimalsRequest()
    let handler = VNImageRequestHandler(cgImage: img, options: [:])
    var out: [String: Any] = [:]
    // Each request on its own, so one that isn't supported on this Mac can't stop the rest
    for req in [classify, text, faces, humans, animals] as [VNRequest] {
        do { try handler.perform([req]) } catch { }
    }
    var labels: [String: Double] = [:]
    for obs in (classify.results ?? []) where obs.confidence >= 0.1 {
        labels[obs.identifier] = Double(obs.confidence)
    }
    out["labels"] = labels
    var lines: [String] = []
    for obs in (text.results ?? []) {
        if let best = obs.topCandidates(1).first, best.confidence >= 0.4 {
            lines.append(best.string)
        }
    }
    out["text"] = lines
    out["faces"] = faces.results?.count ?? 0
    out["people"] = humans.results?.count ?? 0
    var pets: [String: Double] = [:]
    for obs in (animals.results ?? []) {
        for l in obs.labels where l.confidence >= 0.3 {
            pets[l.identifier] = max(pets[l.identifier] ?? 0, Double(l.confidence))
        }
    }
    out["animals"] = pets
    return out
}

@available(macOS 12.0, *)
final class SoundCollector: NSObject, SNResultsObserving {
    var windows = 0
    var heard: [String: Int] = [:]
    func request(_ request: SNRequest, didProduce result: SNResult) {
        guard let r = result as? SNClassificationResult else { return }
        windows += 1
        for c in r.classifications where c.confidence >= 0.5 {
            heard[c.identifier, default: 0] += 1
        }
    }
    func request(_ request: SNRequest, didFailWithError error: Error) { }
    func requestDidComplete(_ request: SNRequest) { }
}

func analyzeSound(_ path: String) -> [String: Any] {
    guard #available(macOS 12.0, *) else {
        return ["sounds": [String: Double](), "error": "needs macOS 12"]
    }
    do {
        let req = try SNClassifySoundRequest(classifierIdentifier: .version1)
        let analyzer = try SNAudioFileAnalyzer(url: URL(fileURLWithPath: path))
        let col = SoundCollector()
        try analyzer.add(req, withObserver: col)
        analyzer.analyze()
        var share: [String: Double] = [:]
        if col.windows > 0 {
            for (k, v) in col.heard {
                share[k] = Double(v) / Double(col.windows)
            }
        }
        return ["sounds": share, "windows": col.windows]
    } catch {
        return ["sounds": [String: Double](), "error": "\(error)"]
    }
}

let args = Array(CommandLine.arguments.dropFirst())
guard let mode = args.first else {
    emit(["error": "usage: clip_vision image <files> | sound <file> | version"] as [String: Any])
    exit(1)
}
switch mode {
case "image":
    emit(args.dropFirst().map { analyzeImage($0) })
case "sound":
    let noSound: [String: Any] = ["sounds": [String: Double]()]
    emit(args.count > 1 ? analyzeSound(args[1]) : noSound)
case "version":
    var soundOK = false
    if #available(macOS 12.0, *) { soundOK = true }
    emit(["ok": true, "sound": soundOK])
default:
    emit(["error": "unknown mode"])
    exit(1)
}

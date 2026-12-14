// sound-labels: Apple's built-in sound classifier over one clip's audio.
//
//   sound-labels <clip.mp4> [min-confidence]
//
// Prints a JSON array of {"label", "confidence", "t"} (t = seconds into the
// clip) for every SoundAnalysis `.version1` classification at or above
// min-confidence (default 0.3). No model to download or train: the
// classifier ships with macOS 12+. Built on first use by
// backend/src/sound_evidence.py; see that file for how hits become evidence.

import CoreMedia
import Foundation
import SoundAnalysis

final class Collector: NSObject, SNResultsObserving {
    let minConfidence: Double
    var hits: [[String: Any]] = []
    var failure: Error?

    init(minConfidence: Double) { self.minConfidence = minConfidence }

    func request(_ request: SNRequest, didProduce result: SNResult) {
        guard let result = result as? SNClassificationResult else { return }
        let t = result.timeRange.start.seconds
        for c in result.classifications where c.confidence >= minConfidence {
            hits.append(["label": c.identifier, "confidence": (c.confidence * 1000).rounded() / 1000, "t": t])
        }
    }

    func request(_ request: SNRequest, didFailWithError error: Error) { failure = error }
}

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(code)
}

let args = CommandLine.arguments
guard args.count >= 2 else { fail("usage: sound-labels <clip> [min-confidence]", code: 2) }
let minConfidence = args.count > 2 ? (Double(args[2]) ?? 0.3) : 0.3

do {
    let analyzer = try SNAudioFileAnalyzer(url: URL(fileURLWithPath: args[1]))
    let request = try SNClassifySoundRequest(classifierIdentifier: .version1)
    // A strap of bells jingles for well under a second. With the default
    // ~3 s window it was heard as glass_clink / cutlery; 1 s keeps it a bell.
    request.windowDuration = CMTime(seconds: 1.0, preferredTimescale: 48_000)
    request.overlapFactor = 0.5
    let collector = Collector(minConfidence: minConfidence)
    try analyzer.add(request, withObserver: collector)
    analyzer.analyze()
    if let error = collector.failure { fail("analysis failed: \(error)", code: 1) }
    let json = try JSONSerialization.data(withJSONObject: collector.hits)
    FileHandle.standardOutput.write(json)
} catch {
    fail("sound-labels: \(error)", code: 1)
}

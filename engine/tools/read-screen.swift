import Foundation
import Vision

let request = VNRecognizeTextRequest()
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.recognitionLevel = .accurate
let handler = VNImageRequestHandler(url: URL(fileURLWithPath: CommandLine.arguments[1]))
try handler.perform([request])
let words = (request.results ?? []).compactMap { item -> [String: Any]? in
    guard let candidate = item.topCandidates(1).first else { return nil }
    let bounds = item.boundingBox
    return ["text": candidate.string, "x": bounds.midX, "y": 1 - bounds.midY]
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: words))

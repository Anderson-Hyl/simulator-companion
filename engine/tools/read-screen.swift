import Foundation
import Vision

let rawLanguages = ProcessInfo.processInfo.environment["SCREEN_TEXT_LANGUAGES"] ?? ""
let parsedLanguages = rawLanguages.split(separator: ",").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
let request = VNRecognizeTextRequest()
request.recognitionLanguages = parsedLanguages.isEmpty ? ["en-US"] : parsedLanguages
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
let handler = VNImageRequestHandler(url: URL(fileURLWithPath: CommandLine.arguments[1]))
try handler.perform([request])
let words = (request.results ?? []).compactMap { item -> [String: Any]? in
    guard let candidate = item.topCandidates(1).first else { return nil }
    let bounds = item.boundingBox
    return ["text": candidate.string, "x": bounds.midX, "y": 1 - bounds.midY]
}
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: words))

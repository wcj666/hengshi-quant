import Foundation
import Vision

struct TextBox: Encodable {
    let text: String
    let x: Double
    let y: Double
}

do {
    let tokens = try NSRegularExpression(pattern: #"[+\-−–]\s*\d[\d,.]*%?|\S+"#)
    let documents = try CommandLine.arguments.dropFirst().map { path in
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["zh-Hans", "en-US"]
        request.usesLanguageCorrection = false
        try VNImageRequestHandler(url: URL(fileURLWithPath: path)).perform([request])
        return (request.results ?? []).flatMap { observation -> [TextBox] in
            guard let candidate = observation.topCandidates(1).first else { return [] }
            let line = candidate.string
            let whole = line.startIndex..<line.endIndex
            var boxes: [TextBox] = []
            for match in tokens.matches(in: line, range: NSRange(whole, in: line)) {
                guard let range = Range(match.range, in: line),
                      let bounds = try? candidate.boundingBox(for: range) else { continue }
                let region = bounds.boundingBox
                boxes.append(TextBox(text: String(line[range]), x: region.midX, y: 1 - region.midY))
            }
            if boxes.count <= 1 {
                let region = observation.boundingBox
                return [TextBox(text: line, x: region.midX, y: 1 - region.midY)]
            }
            return boxes
        }
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(documents))
} catch {
    FileHandle.standardError.write(Data("Apple Vision could not read these images.\n".utf8))
    exit(1)
}

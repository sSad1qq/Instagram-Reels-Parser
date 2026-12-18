// Вход и выход идут по каналам процесса. Не передаём пути и не сохраняем изображения.
import Foundation
import Vision

if #available(macOS 14.0, *) {
    do {
        while let line = readLine() {
            try autoreleasepool {
                guard let jpeg = Data(base64Encoded: line) else { exit(1) }
                let request = VNGenerateImageFeaturePrintRequest()
                request.revision = VNGenerateImageFeaturePrintRequestRevision2
                request.imageCropAndScaleOption = .scaleFit
                try VNImageRequestHandler(data: jpeg, options: [:]).perform([request])
                guard let result = request.results?.first as? VNFeaturePrintObservation,
                      result.elementType == .float else { exit(1) }
                print(result.data.base64EncodedString())
            }
        }
    } catch {
        exit(1)
    }
} else {
    exit(1)
}
